"""The context bundle's schema: :class:`AnalysisContextBundle` and every value object it carries.

All are typed sub-models so the bundle shape is validated and JSON-round-trips; none is a stored eval
doc_type (the bundle is an in-memory intermediate — only its fingerprint persists, on
``EvalAnalysis.generation.bundle_fingerprint``). The derivations that fill these models live in the
sibling modules of :mod:`threetears.evals.analysis.bundle`, and
:func:`~threetears.evals.analysis.bundle.assemble.assemble_context_bundle` composes them. This module
imports none of them.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from dataclasses import dataclass
import math
import re
from typing import Any, Final, Literal

from pydantic import Field, ValidationInfo, computed_field, field_validator, model_validator

from threetears.evals.analysis.agreement import (
    JudgeAgreement,
    JudgeSelfAgreement,
    InterJudgeAgreement,
    InterJudgeDimension,
)
from threetears.evals.kernel.evidence_tiers import (
    CALIBRATION_MIN_AGREEMENT,
    CALIBRATION_MIN_RESULTS,
    SEPARATION_MIN_AGREEMENT,
    SEPARATION_MIN_RESULTS,
    JudgedEvidenceTier,
    JudgeEvidenceTier,
)
from threetears.evals.analysis.judge_drift import JudgeDrift
from threetears.evals.analysis.checks import Check, Corrected, Looks, Rescore
from threetears.evals.schema.reading_states import ArmIdentity, AttestableCoordinate, StateOf
from threetears.evals.analysis.cells import (
    CELL_MODEL_VERSION,
    Cell,
    NextExperiment,
    RefusedMerge,
    SubjectKeyInstability,
)
from threetears.evals.analysis.aspects import AspectDeclaration
from threetears.evals.analysis.depth import Depth
from threetears.evals.kernel.numbers import format_number
from threetears.evals.analysis.style import check_names
from threetears.evals.analysis.remainder import RemainderState, remainder_state
from threetears.evals.analysis.reporting import served_model_state
from threetears.evals.analysis.measurement_windows import MeasurementWindow
from threetears.evals.analysis.lenses.comparison_sets import ComparisonSetsResult
from threetears.evals.analysis.lenses.frontier import FrontierResult
from threetears.evals.analysis.bundle.evidence import (
    EVIDENCE_FINGERPRINT_PREFIX,
    EvidenceManifest,
    manifest_fingerprint,
    unnamed_axes,
    unnamed_levels,
    unpresented,
)
from threetears.evals.analysis.shown import HeldBack
from threetears.evals.analysis.stats import (
    MIN_PAIRS_FOR_CORRELATION,
    MULTIPLE_COMPARISON_CORRECTION,
    SIGNIFICANCE_ALPHA,
    hedges_j,
)
from threetears.evals.kernel.analysis_measures import BarAdjudication, MeasureCollection
from threetears.evals.kernel.campaign import CampaignWindow, EvalInsight, VariantIndexEntry
from threetears.evals.kernel.declaration import (
    ARM_PRESENTATION_FIELDS,
    ASPECT_PRESENTATION_FIELDS,
    LEVEL_PRESENTATION_FIELDS,
    PASS_RATE_READING,
    RateDrop,
)
from threetears.evals.kernel.covariates import REASONING_RATIO_KEY
from threetears.evals.kernel.errors import RefusedInput
from threetears.evals.kernel.result_condition import ExclusionCause
from threetears.evals.schema.hashing import canonical_digest, identity_digest
from threetears.evals.kernel.host.profile import HostProfile
from threetears.evals.schema.values import PooledProductionFooting, ProductionFooting
from threetears.evals.kernel.metrics import (
    MEASURE_PRESENTATION_FIELDS,
    AttributionScope,
    goal_check_of,
    MeasureScale,
    MeritAxis,
    MetricDescriptor,
    Materiality,
)
from threetears.evals.schema.base import EvalDocumentModel
from threetears.evals.schema.models import (
    TEMPLATE_PRESENTATION_FIELDS,
    ApparatusProvenance,
    ArmSchedule,
    CaseSetRef,
    ClientRequestSettings,
    GoalCheckProof,
    RubricAxis,
    RubricScale,
    RunDisclosure,
)
from threetears.evals.kernel.surface import (
    CellFacts,
    EarlierControl,
    GuardrailReadings,
    PredictionPoweredReading,
    TimeAxis,
)


# What "could not be decided" adds to a dimension's reason. Kept whole rather than
# interpolated per dimension so the catalog stays one entry per name; the STATE itself is
# structural (``Confound.status``) and nothing has to read this to detect it.
UNDECIDED_CONFOUND_PREFIX = "not recorded on every run in this campaign, so whether it varied cannot be established"


#: How one movement between two levels reads — :func:`~threetears.evals.analysis.stats.level_difference`'s
#: verdict, in the vocabulary of the history read (#592). ``not_separated`` claims nothing about whether the
#: measure moved; only ``equivalent`` says the move is small, and only against a declared margin.
MovementDirection = Literal["improved", "regressed", "equivalent", "not_separated", "untested"]

#: How many result ids a :class:`NegativeValues` names (and its log line): the count is whole, the ids a sample, so a
#: host bug on every result cannot flood a log or a bundle.
NEGATIVE_VALUE_IDS_SHOWN: Final[int] = 10


class MeasureMovement(EvalDocumentModel):
    """How one measure moved between two levels of a lever, and whether that movement separates from noise.

    ``direction`` is the movement tested against its own noise, never the bare sign of ``delta``: the
    engine's between-level test over per-case means (paired over the cases both levels ran, Welch's
    otherwise), read against Student's t at α. A movement that does not separate is ``not_separated``,
    which says the data cannot tell it from noise — never that the measure held still. ``equivalent``
    is the one reading that claims a small move, and it needs the measure's declared margin.
    """

    name: str = Field(min_length=1, description="The measure's registry name — its key into the measure_catalog.")
    scope: AttributionScope = Field(description="The measure's attribution scope.")
    mean_a: float = Field(description="Mean of the per-case means the test read at the first level.")
    mean_b: float = Field(description="Mean of the per-case means the test read at the second level.")
    delta: float = Field(description="mean_b - mean_a, in the measure's own unit.")
    se_of_delta: float | None = Field(
        default=None,
        description=(
            "Standard error of the difference the test read: of the per-case differences when paired, each level's "
            "SEM of its case means in quadrature when not. None when no test ran, and where every case moved by one "
            "amount (the bounded test on the declared range reads that, and has no standard error)."
        ),
    )
    test: Literal["paired", "unpaired"] | None = Field(
        default=None,
        description=(
            "`paired` = over the cases both levels ran; `unpaired` = Welch's t statistic on Hsu's conservative "
            "min(n) − 1 degrees of freedom over each level's cases, when they share fewer than two. None when no "
            "test could run."
        ),
    )
    n_a: int = Field(ge=0, description="Cases read at the first level (each case's repeats averaged first).")
    n_b: int = Field(ge=0, description="Cases read at the second level.")
    direction: MovementDirection = Field(
        description=(
            "improved / regressed = the movement separates from noise at alpha (this movement's own test, not "
            "corrected across the lens). equivalent = shown inside ± the measure's declared materiality threshold by "
            "a paired equivalence test; never read without one. not_separated = the data cannot tell this movement "
            "from noise, which says nothing about whether the measure moved (`not_separated_reason` says why where no "
            "test ran). untested = too few cases to test."
        )
    )
    not_separated_reason: str | None = Field(
        default=None,
        description=(
            "Set when `direction` is not_separated with no test run: every case moved by the same amount on a measure "
            "that declares no value_range, where no test of the mean can call the move (or a value lies outside the "
            "declared range). Names the remedy. None otherwise."
        ),
    )
    materiality: Materiality = Field(
        description=(
            "The movement read against the host's declared materiality threshold for this measure: `immaterial` "
            "when the delta is smaller than the threshold — too small to act on however clearly it clears its "
            "noise — and `material` otherwise, including when no threshold is declared. A caveat on an immaterial "
            "movement belongs in no finding."
        )
    )


class Confound(EvalDocumentModel):
    """One dimension that did not hold still, and what state that fact is in.

    A comparison groups runs by one lever. Everything else that varied inside those groups
    is a rival explanation for whatever moved, so the comparison is *marginal* — averaged
    over the rest — rather than controlled. That is the honest thing a campaign of this
    size can offer, and it is only misleading when it goes unsaid.

    **Three states, and all three are structural.** A dimension varied, it held still
    (absent from the list), or it *could not be decided* because some run never recorded it.
    The third is carried by ``status`` rather than by wording inside a sentence: a consumer
    told to detect "cannot be decided" by reading prose is a consumer inferring a fact from
    an unstructured signal, which is the defect this whole surface exists to remove. The
    reason prose would also drift out from under any test that matched it.

    **The reason lives once, in the bundle's ``confound_catalog``, keyed by ``dimension``**
    — the same normalisation :class:`MeasureSummary` uses for descriptors, and for the same
    reason: a coverage map re-states its confounds for every lever, so inlining a
    multi-sentence reason repeats it N times inside a bundle that IS the paid one-shot
    prompt. The reason still travels as a **value** in the same payload, which is what
    matters — the bundle reaches the generator as JSON and field descriptions do not.

    **Disclosure qualifies; it never suppresses.** A confounded comparison is often still
    worth reporting. What it may not do is credit the movement to the named lever alone.
    """

    dimension: str = Field(
        min_length=1,
        description=(
            "What varied — a lever name, a run attribute, an observed mechanism (`observed:<covariate>`), a "
            "resolved surface folded into its knob without a check (`unverified_fold:<surface>`), or the model that "
            "answered one requested model id (`served_model:candidate`); key into confound_catalog."
        ),
    )
    kind: Literal["swept_lever", "apparatus", "observed_mechanism", "unverified_fold", "served_model"] = Field(
        description=(
            "swept_lever = another knob this campaign deliberately tuned. apparatus = the measuring rig moved "
            "under the comparison, which is the more serious of the two because nothing intended it. "
            "observed_mechanism = the comparison is across candidate models, and what the models were measured "
            "doing diverged with no setting to say so: their means of the named covariate are at least "
            "`threshold` apart, so part of the movement may belong to that difference rather than to the model. "
            "unverified_fold = a resolved surface the host records beside the knob written into it moved with "
            "that knob and is reported as the same change, but every level of the knob here was run by one arm "
            "only, so nothing in these runs could have shown the surface moving apart from the knob: the fold is "
            "an assumption these runs did not test, never a checked non-confound. "
            "served_model = the runs asked for one candidate model id and the provider's responses named more than "
            "one model as having answered it (a floating alias that moved, within an arm or between arms), so the "
            "numbers under that id are a mixture of models; undecided when some response named no model, so which "
            "model answered cannot be established."
        )
    )
    status: Literal["varied", "undecided"] = Field(
        default="varied",
        description=(
            "varied = observed at more than one value across these runs. undecided = some run never recorded it, "
            "so whether it varied cannot be established — NOT the same as holding still, which is absence from "
            "the list. Treat undecided as present until a run says otherwise. An observed_mechanism confound is "
            "always varied: one is named only where two levels' measured means diverged. An unverified_fold "
            "confound is always varied: the surface did take more than one value; what is untested is why."
        ),
    )
    level_values: dict[str, float] = Field(
        default_factory=dict,
        description=(
            "observed_mechanism only: the comparison's level -> the covariate's value there, the mean of its "
            "per-case means over the level's results that measured it (repeats of a case averaged first, as "
            "everywhere a level's value is stated). A level that measured none is absent. Empty on every other "
            "kind."
        ),
    )
    threshold: float | None = Field(
        default=None,
        description=(
            "observed_mechanism only: how far apart two levels' means must be for the divergence to be named, "
            "in the covariate's own unit. None on every other kind."
        ),
    )

    @model_validator(mode="after")
    def _observed_mechanism_carries_its_evidence(self) -> Confound:
        """An observed-mechanism confound states its values and threshold; no other kind carries either.

        :raises ValueError: The evidence fields disagree with ``kind``.
        """
        if self.kind == "observed_mechanism":
            if self.threshold is None or len(self.level_values) < 2 or self.status != "varied":
                raise ValueError(
                    "an observed_mechanism confound names the threshold it crossed and at least two levels' "
                    "values, and is always varied"
                )
        elif self.level_values or self.threshold is not None:
            raise ValueError(f"a {self.kind} confound carries no level_values or threshold")
        if self.kind == "unverified_fold" and (
            self.status != "varied" or not self.dimension.startswith(UNVERIFIED_FOLD_PREFIX)
        ):
            raise ValueError(
                f"an unverified_fold confound names its surface as {UNVERIFIED_FOLD_PREFIX}<surface>, and is always "
                "varied"
            )
        if (self.kind == "served_model") != self.dimension.startswith(SERVED_MODEL_PREFIX):
            raise ValueError(f"a served_model confound, and only one, names its role as {SERVED_MODEL_PREFIX}<role>")
        return self


#: The prefix an observed mechanism's confound dimension carries — the covariate it names follows it.
#: Prefixed for the reason world dimensions are: a covariate name and a lever name share
#: ``confound_catalog``, and a bare name meeting a lever's would let one reason overwrite the other.
OBSERVED_MECHANISM_PREFIX = "observed:"

#: The prefix an unverified fold's confound dimension carries — the resolved surface it names follows it.
#: Prefixed for the same reason: the surface is a lever name too, and where some other cohort does not fold
#: it, it is named there as a confound of its own with its own reason, which a bare name would overwrite.
UNVERIFIED_FOLD_PREFIX = "unverified_fold:"

#: The longest text of one level a bundle keeps whole (:attr:`LeverFacts.texts`): a standing prompt fits, and a corpus
#: pasted into a setting does not weigh down every read of the bundle.
LEVEL_TEXT_CHARS: Final[int] = 40_000

#: The prefix a served-model confound's dimension carries — the role whose served model it names follows it.
#: Prefixed for the reason the two above are: it shares ``confound_catalog`` with lever names, and a host
#: may name a lever anything.
SERVED_MODEL_PREFIX = "served_model:"

#: The one served-model confound the engine raises today: the candidate's. The judge's served model is
#: an apparatus input (``judge_model``) and confounds as one.
CANDIDATE_SERVED_MODEL_CONFOUND = f"{SERVED_MODEL_PREFIX}candidate"

#: Why the candidate's served model moving under one requested id clouds a comparison, in the catalog's words.
SERVED_MODEL_CONFOUNDS = (
    "the candidate was asked for one model id and the provider's responses named more than one model as having "
    "answered it — a floating alias (a 'latest' pointer) resolves on the provider's side and can move between "
    "runs or within one — so the numbers recorded under that id are a mixture of models, and a difference between "
    "arms may belong to which model answered rather than to anything the arms set"
)

#: How far apart two levels' mean reasoning share (``reasoning_ratio``, absolute) must be before a
#: comparison between them is disclosed as confounded by it. A reasoning effort is sent to a provider
#: as a word, and each vendor maps the word to its own effective budget; two model arms pinned to one
#: word observed at 0.30 and 0.70 were not held at one reasoning budget, and an arm that spends its
#: output cap reasoning truncates and is charged for it as the model's failure. A fifth of the
#: completion is the scale at which that has been seen to decide outcomes; it is stated on every
#: confound it raises, so a reader can disagree with it.
REASONING_SHARE_DIVERGENCE = 0.20


@dataclass(frozen=True)
class _ObservedMechanism:
    """One covariate read as an observed mechanism: when its divergence is named, and why it matters."""

    threshold: float
    reason: str


#: The covariates read as observed mechanisms, each with its threshold and the reason a divergence in it
#: clouds a comparison. One entry today; the check is written over the covariate name, so a second
#: is an entry here rather than a second code path.
OBSERVED_MECHANISMS: dict[str, _ObservedMechanism] = {
    REASONING_RATIO_KEY: _ObservedMechanism(
        threshold=REASONING_SHARE_DIVERGENCE,
        reason=(
            "the share of the candidate's output spent reasoning differed between these levels by at least the "
            "stated threshold. A reasoning effort is sent as a word that each vendor maps to its own budget, so a "
            "comparison of models at one effort setting does not hold reasoning constant: the level that reasons "
            "more can spend its output cap reasoning and truncate, and that cost is then charged to the level "
            "rather than to the budget it was given"
        ),
    )
}


def observed_mechanism_key(covariate: str) -> str:
    """Name an observed mechanism for the confound maps.

    :param covariate: The covariate's registered name.
    :return: The prefixed key. See :data:`OBSERVED_MECHANISM_PREFIX`.
    """
    return f"{OBSERVED_MECHANISM_PREFIX}{covariate}"


#: Why a swept lever's mechanism could not be checked: ``not_declared`` = the lever names no measure it
#: acts on; ``not_swept`` = it was observed at one level, so there is nothing to compare;
#: ``levels_unobserved`` = some level observed none of the measure, so no pair of levels separated and
#: whether it held still at every level cannot be shown; ``too_few_observations`` = every level observed
#: it, but some pair of levels has too few cases on a side for the separation test to run;
#: ``uniform_move_needs_range`` = no pair separated, and some pair shifted every case alike on a measure that
#: declares no range, where no test of the mean can call the shift (declare ``value_range`` on the measure).
MechanismUncheckedReason = Literal[
    "not_declared", "not_swept", "levels_unobserved", "too_few_observations", "uniform_move_needs_range"
]


class MechanismCheck(EvalDocumentModel):
    """Whether the measure a swept lever declares it acts on measurably moved across the lever's levels.

    A lever that did not move an outcome and a lever that never took effect read alike in every
    outcome measure, and they lead to opposite actions. The lever's own declaration
    (:attr:`~threetears.evals.kernel.host.sweepables.Sweepable.acts_on`) names the measure that
    should have moved; this records whether it did, with the per-level evidence beside the verdict.

    **Read with the engine's own separation test, never by inequality.** Each pair of levels is
    compared on the measure's per-case means exactly as a family comparison compares a contrast with
    the control (paired over shared cases, else Welch's; Holm-corrected across the lever's pairs), so
    noise does not read as a lever taking effect. A gap with no spread — every case shifted alike — is
    read by the bounded test on the measure's declared range, and with no range is never ``moved``: no
    test of the mean can call it, so the check is ``unchecked`` for ``uniform_move_needs_range`` (#597).

    **Three states, none of them a default.** ``moved``: some pair of levels separates on the measure.
    ``inert``: every level observed it, every pair could be tested, and none separates — no measurable
    evidence the lever acted on its mechanism; identical constants are the degenerate case.
    ``unchecked``: the engine could not tell, and ``reason`` says why; an unchecked lever is NOT a lever
    that took effect.
    """

    state: Literal["moved", "inert", "unchecked"] = Field(
        description=(
            "moved = some pair of levels separates on the mechanism measure. inert = every pair was tested and none "
            "separates: no measurable evidence the lever acted on its mechanism, so a null outcome on this lever is "
            "not evidence it does not matter. unchecked = it could not be established either way (see reason)."
        )
    )
    measure: str | None = Field(
        default=None, description="The measure or covariate the lever declares it acts on. None when it declares none."
    )
    level_means: dict[str, float] = Field(
        default_factory=dict,
        description=(
            "The lever's level -> the mean of `measure`'s per-case means over this row's results at that level "
            "(repeats of a case averaged first, the unit the separation test reads). A level that observed none "
            "is in `unobserved_levels` instead."
        ),
    )
    level_n: dict[str, int] = Field(
        default_factory=dict,
        description="The lever's level -> how many cases observed `measure` there: the n each mean and test rests on.",
    )
    unobserved_levels: list[str] = Field(
        default_factory=list, description="Levels at which no result observed `measure`, sorted."
    )
    reason: MechanismUncheckedReason | None = Field(
        default=None,
        description=(
            "Why the check is unchecked; None otherwise. not_declared = the lever names no mechanism. not_swept = "
            "one level only. levels_unobserved = some level observed none of it. too_few_observations = some pair "
            "of levels had fewer than two cases on a side. uniform_move_needs_range = no pair separated, and some "
            "pair shifted every case by the same amount on a measure that declares no value_range, where no test of "
            "the mean can call the shift; declare value_range on the measure for the bounded test to read it."
        ),
    )

    @model_validator(mode="after")
    def _state_carries_its_evidence(self) -> MechanismCheck:
        """Each state carries exactly the evidence that decides it.

        :raises ValueError: The fields contradict ``state``.
        """
        if (self.state == "unchecked") != (self.reason is not None):
            raise ValueError("a mechanism check is unchecked exactly when it states a reason")
        if self.measure is None and self.reason != "not_declared":
            raise ValueError("a lever declaring no mechanism can only be unchecked for that reason")
        if set(self.level_n) != set(self.level_means):
            raise ValueError("every level with a mean states the n it rests on, and no other level does")
        if self.state != "unchecked" and len(self.level_means) < 2:
            raise ValueError("moved and inert compare at least two levels")
        if self.state == "inert" and self.unobserved_levels:
            raise ValueError("inert needs the measure observed at every level")
        return self


class ArmMechanismReading(EvalDocumentModel):
    """One arm's mean of one observed-mechanism covariate, or the statement that it was not measured."""

    variant_key: str = Field(min_length=1, description="The arm, as `arms` and `design` key it.")
    covariate: str = Field(min_length=1, description="The covariate read, e.g. `reasoning_ratio`.")
    mean: float | None = Field(
        default=None,
        description=(
            "The mean of its per-case means over the arm's results that measured it (repeats of a case averaged "
            "first, as in `confounded_by`). None = no result of this arm measured it, which is not zero: a "
            "provider that reports no reasoning split leaves the share unknown."
        ),
    )
    n_measured: int = Field(ge=0, description="The arm's results that measured the covariate.")
    n_results: int = Field(ge=0, description="The arm's results in all.")


class ArmServedModel(EvalDocumentModel):
    """Which model answered one arm's candidate calls, as the provider's responses named it.

    An arm is keyed by the model id its launch ASKED for, and a floating alias is resolved on the
    provider's side, so two runs of one arm months apart can have been answered by different models under
    one key. Only the response names the model that answered (``RoleUsage.served_model``),
    so this reads that and nothing else: never the requested id standing in for a response that named
    none. It is read per ARM: the arm's cells are split on the answering model
    (:func:`~threetears.evals.analysis.cells.split_on_served_model`), so ``pooled`` here says the arm holds a cell
    per model, and its arm-level counts (the scoreboard's) are over all of them.
    """

    variant_key: str = Field(min_length=1, description="The arm, as `arms` and `design` key it.")
    served_models: list[str] = Field(
        default_factory=list,
        description=(
            "Every distinct model the provider's responses named as having answered this arm's candidate calls, "
            "sorted. Never the requested id: a call whose response named no model adds nothing here and is "
            "counted in n_unrecorded."
        ),
    )
    n_results: int = Field(ge=1, description="The arm's results whose candidate calls left a usage row.")
    n_unrecorded: int = Field(
        ge=0,
        description=(
            "Of those, the results with at least one candidate call whose response named no model. Not recorded, "
            "never a match with the requested id."
        ),
    )
    state: Literal["one", "pooled", "unrecorded"] = Field(
        description=(
            "one = every candidate call named one and the same model. pooled = the arm pooled observations "
            "answered by two or more models (served_models), so its numbers are a mixture, and every comparison "
            "involving it names the served_model confound. unrecorded = at most one model was named and some call "
            "named none, so whether the arm was answered by one model cannot be established."
        )
    )

    # Both left out of the document when nothing was stated, so an arm no host attested is stored as it was.
    n_attested: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: not value,
        description=(
            "Of the unrecorded results, those whose run's host stated afterwards which model answered: attested, "
            "not recorded. The responses still named none, so n_unrecorded and state are what was recorded; the "
            "arm's cells pool those results with the stated model's on the host's word, and a reader is told so."
        ),
    )
    attested_models: list[str] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description="The models those statements name, sorted. A host's word, never a response's.",
    )

    @model_validator(mode="after")
    def _state_follows_the_counts(self) -> ArmServedModel:
        """The state is the one the served models and the unrecorded count imply, never a second opinion.

        :raises ValueError: ``state`` disagrees with ``served_models`` and ``n_unrecorded``.
        """
        expected = served_model_state(self.served_models, self.n_unrecorded)
        if self.state != expected or self.n_unrecorded > self.n_results:
            raise ValueError(
                f"an arm with these served models and unrecorded calls is {expected!r}, not {self.state!r}"
            )
        return self


class DesignArm(EvalDocumentModel):
    """One arm of the campaign, the runs that measured it, and what it moved off the control.

    **An arm is a variant key**, and a run carries exactly one, so every run of an arm belongs to it
    whole. Several runs of one arm are that arm's repeats: they pool into it and raise its ``k``,
    never appearing as a second arm that "moved nothing". Reading runs as arms was the run-keyed
    design's mistake — a re-run of the control became a contrast, and a run carrying several models
    became one arm at a set of models.

    ``moved`` is DERIVED by diffing this arm's effective configuration against the control arm's,
    never declared: a declared lever is a second source of truth for a fact the runs already carry.
    The candidate model is an ordinary lever here. An arm that moved two things derives two, which is
    the honest reading of a design that is not one-factor-at-a-time.
    """

    variant_key: str = Field(
        min_length=1, description="The arm's variant key — the coordinate `cells` and `variant_index` use."
    )
    run_ids: list[str] = Field(
        min_length=1,
        description="Every resolved member run that measured this arm, in bundle order. Several runs are repeats of one arm.",
    )
    k: int = Field(
        ge=0,
        description=(
            "Repeats per case this arm's runs PLANNED, at the case repeated least: runs over the same cases add "
            "their `k_runs`, runs over different cases do not. What was delivered is the arm's cells' "
            "`repeats_per_case_min`/`max`, which fall below this when a run came up short. The arm's planned "
            "replication, which a coverage row's `k` floors across a lever's levels."
        ),
    )
    moved: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Lever → this arm's level, for every lever whose value differs from the control arm's; empty on the "
            "control. Empty on a non-control arm means it moved no LEVER — its key differs from the control's "
            "through something no lever names. The apparatus is not a lever, so an arm measured under a "
            "different judge or template can land here too, and apparatus_confounds is what reports that."
        ),
    )
    mechanism_confounds: list[Confound] = Field(
        default_factory=list,
        description=(
            "What was observed, not set, to differ under this arm and the control arm: each observed mechanism that "
            "diverged when they ran different candidate models (the covariate, the threshold it crossed and both "
            "models' values), and the served_model confound when one requested model id was answered by more than "
            "one model across the two. It qualifies the contrast and suppresses nothing. Empty on the control, and "
            "when neither applies."
        ),
    )
    # Left out of the document when unset, so a bundle assembled before the field existed serializes, and is
    # fingerprinted, as it did.
    identity: ArmIdentity | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Whether the arm is one thing, a state per coordinate; none where not read.",
    )


class RealizedDesign(EvalDocumentModel):
    """What kind of experiment this campaign turned out to be — INFERRED from the runs, never declared.

    **The derived twin of the declaration, and the two must not share a name.** The declaration
    (:class:`~threetears.evals.kernel.declaration.AspectDesign`, on the campaign's aspect) says what an
    operator SET OUT to learn; this says what the observations actually show. The delta between
    them is the coverage story — a declared value with no observations is NAMED, ``not_run`` in its
    axis row's ``declared_levels`` (``undetermined`` where some run's level cannot be established),
    where this one can only ever report what happened to run.

    They were briefly both called ``CampaignDesign`` (the declaration's name until the campaign rewrite), in one package, and the collision silently
    renamed a published OpenAPI component: two live classes, one schema name, and whichever the
    generator reached first won.

    A campaign is curated membership with no structure, so an analysis that wants to compare
    arms has to infer one. Inferring *factorial* is the expensive mistake: it pools every run
    sharing a level of the lever under test, which in a star design puts arms that moved a
    DIFFERENT lever inside the comparison — manufacturing a difference within it and then
    correctly reporting it as confounded. The campaign that produced this model had its one
    decision deferred on exactly that invented confound, over data that isolated the lever cleanly.

    **Keyed on arms, never on runs.** The control is the declared control VARIANT with every run
    that measured it; each other arm is one contrast however many runs measured it.
    """

    control_arm: DesignArm | None = Field(
        default=None,
        description=(
            "The arm every contrast is read against: the campaign's DECLARED control variant, with every resolved "
            "run that measured it. Null when no control resolved. Where the declared control's cells carry two "
            "keys — its stored one, stamped under an earlier identity predicate, and the one its lever map re-keys "
            "to under this build's — this is the cells under this build's predicate only, and `earlier_control` "
            "names the rest."
        ),
    )
    earlier_control: EarlierControl | None = Field(
        default=None,
        description=(
            "The declared control's cells under an earlier identity predicate, where the campaign's cells carry "
            "both of its keys: the control as it ran before the predicate changed, so in no contrast, no guardrail, "
            "no adoption check and no frontier contest (`FrontierPoint.earlier_control` marks its point) — a rival "
            "arm it is not — and not pooled into `control_arm`'s numbers, which "
            "are the current predicate's cells only. Its `disclosure` says so; say it as written. None otherwise."
        ),
    )
    control_excluded: Literal["stale", "archived", "unresolved", "unobserved"] | None = Field(
        default=None,
        description=(
            "Set only when the campaign DID declare a control and no resolved observation carries any key that "
            "names it (the stored key, and the one its lever map re-keys to under this build). Four causes, four "
            "different operator actions, and collapsing any two sends someone the wrong way. 'archived' = a member "
            "run carrying one of those keys was curated out, so the campaign gave up its design by choice — "
            "un-archive it or declare another. 'unresolved' = some member run could not be loaded at all, so "
            "whether it carried the control is UNKNOWABLE rather than false; a membership outliving its run is a "
            "recurring state in a real store, and this is the arm that keeps it from being reported as a coverage "
            "gap. 'stale' = every member resolved, none carries the stored key, and no run this build stamps can: "
            "it is a bare key (typed, with no `control_levers` beside it) computed under an identity predicate "
            "other than this build's (`declared.control.identity_version` says which) — re-address it "
            "from a run with `control_from_run_id` on campaign_update, which records the lever map a later "
            "predicate re-keys it from (`stale_control_disclosure` says so). 'unobserved' = every member "
            "resolved and none carried it, though a run of the arm launched now would, which is the only one "
            "that says the experiment was not run as designed. "
            "Null alongside a null control_arm means no control was ever declared."
        ),
    )
    stale_control_disclosure: str | None = Field(
        default=None,
        description=(
            "Set exactly when control_excluded is 'stale': that the declared control cannot be resolved, the "
            "identity predicate its key was computed under and this build's, and the remedy — say it as written."
        ),
    )
    contrasts: list[DesignArm] = Field(
        default_factory=list,
        description=(
            "Every other arm, with the levers it moved off the control, in order of its first run. One entry "
            "per arm: runs repeating an arm are listed in its `run_ids`, never as another contrast."
        ),
    )
    unplaced_run_ids: list[str] = Field(
        default_factory=list,
        description=(
            "Resolved runs none of whose observations resolved a variant key, so they belong to no arm and "
            "are in no contrast. They still count in every campaign-wide comparison."
        ),
    )
    shape: Literal["one_factor_at_a_time", "multi_factor", "undesignated"] = Field(
        default="undesignated",
        description=(
            "one_factor_at_a_time = a control resolved and every contrast moves at most one lever, so "
            "each one IS a clean contrast against it. multi_factor = a control resolved and some "
            "arm moved more than one, so its movement cannot be attributed to either. "
            "undesignated = no control resolved, and no comparison here is known to be controlled."
        ),
    )


class ScopeDivergence(EvalDocumentModel):
    """Two scopes disagreeing about what one lever change did — a finding, not a caveat.

    The whole run can move by more or less than the part under test accounts for, and a report
    that ranks on either lane alone presents that as a clean result. The concrete failure: turn
    latency roughly halved between two arms while the tuned subsystem's own elapsed time barely
    changed, so the arm was credited for a ~50s improvement that happened somewhere else entirely.

    **What is tested is the divergence itself**: whether the whole's movement and the part's differ.
    Each case's remainder — its whole minus its part — is compared between the two levels by the
    engine's between-level test (paired over shared cases, Welch's otherwise, per-case means so
    repeats are not counted as cases), and a lever's divergence tests are Holm-corrected together. A
    divergence is published only where that corrected test separates. Two movements graded apart and
    set side by side are never the test: a whole that separates beside a part that does not is no
    evidence the two differ.

    The two measures are paired by **unit**, which is what makes this subject-agnostic: an
    end-to-end and a subsystem measure in the same unit are two views of one quantity at
    different scopes, so reading their movements side by side is meaningful. Measures in
    different units are not comparable at all and are never paired, so nothing spurious
    arrives from a campaign that happens to track both money and milliseconds.

    A shared unit is what makes the two **comparable**; it is not what makes one *part of*
    the other, and the difference decides whether they may be SUBTRACTED. Milliseconds spent
    on detached background work are disjoint from the milliseconds a turn span covers, so
    their remainder describes no stretch of wall-clock. Containment is declared per measure
    (``MetricDescriptor.contained_by``) and absent by default; where it is not declared,
    both movements are still published and ``unattributed_withheld`` says why no number is.

    Containment alone is not enough: the part must also EXHAUST the whole. Where the catalog
    partitions a whole into several components, differencing one of them leaves the others'
    movement, which is attributed rather than unattributed — so that too is withheld with a
    sentence naming the components. Both movements are published in every withheld case; only
    the arithmetic between them is refused.

    **Where the whole's movement went is not here.** It is a fact about the whole and the two levels,
    not about this part, and one whole diverges from several parts at once — ``total_ms`` from
    ``tool_ms``, ``orchestration_ms``, ``async_wait_ms`` and ``judge_ms`` when the movement is all in
    model calls. Carried on each divergence, it reached the reader once per part, so it is stated
    once, in the bundle's ``whole_swings``: the entry with this divergence's lever, two levels and
    ``end_to_end.name``.
    """

    lever: str = Field(min_length=1, description="The lever whose levels are being compared.")
    level_a: str = Field(description="The first level ('—' = ran without the override).")
    level_b: str = Field(description="The second level.")
    unit: str = Field(min_length=1, description="The unit both measures share — why they are comparable.")
    end_to_end: MeasureMovement = Field(description="How the whole-run measure moved.")
    subsystem: MeasureMovement = Field(description="How the isolating measure moved.")
    test: Literal["paired", "unpaired"] = Field(
        description=(
            "The test of the divergence — of each case's whole-minus-part between the two levels: `paired` over "
            "the cases both levels ran, `unpaired` (Welch's t statistic on Hsu's min(n) − 1 degrees of freedom) when "
            "they share fewer than two."
        )
    )
    n_cases_a: int = Field(ge=2, description="Cases carrying both measures that the divergence test read at level_a.")
    n_cases_b: int = Field(ge=2, description="Cases carrying both measures that the divergence test read at level_b.")
    p_raw: float = Field(
        ge=0.0,
        le=1.0,
        description=(
            "The divergence test's own two-sided p, before correction. Kept for audit, never the figure the "
            "divergence rests on, and withheld from the analysis writer."
        ),
    )
    p_adjusted: float = Field(
        ge=0.0,
        le=1.0,
        description=(
            "The Holm-adjusted p across every divergence test of this lever (`family_size`) — the figure the "
            "divergence rests on. Always below alpha: nothing else is published."
        ),
    )
    family_size: int = Field(
        ge=1, description="How many divergence tests this lever's comparisons carried a p, corrected together."
    )
    unattributed_delta: float | None = Field(
        default=None,
        description=(
            "The whole-run movement the isolating measure does not account for (end_to_end delta minus "
            "subsystem delta), in the shared unit — the swing that happened outside the part under test. "
            "None whenever the subtraction would not be sound, in which case unattributed_withheld says "
            "which way. The DIRECTIONS above stay valid either way (each is a true statement about its "
            "own population); only the arithmetic does not."
        ),
    )
    unattributed_withheld: str | None = Field(
        default=None,
        description=(
            "Why no unattributed swing is stated, as a sentence — the two measures point in opposite "
            "better-directions, they are averaged over different populations, the part is not declared "
            "a component of the whole, or the part is only ONE of the whole's declared components, so "
            "the leftover is the other components' movement rather than anything unattributed. None "
            "when the subtraction was sound and the number is present. Carried as prose because the "
            "reader is owed the reason, not a null to interpret."
        ),
    )
    contained_by: str | None = Field(
        default=None,
        description=(
            "What the measure catalog declares `subsystem.name` to be a component OF "
            "(`MetricDescriptor.contained_by`), carried here so a consumer of this divergence has the fact "
            "that decides the subtraction without a second lookup against a catalog it may not hold. None "
            "means 'not known to be contained', which is where every measure starts. It is the SOURCE of "
            "the containment clause in `unattributed_withheld`, so the two cannot drift: where this does "
            "not name `end_to_end.name`, no swing is stated. The converse does NOT hold — naming it is "
            "necessary and not sufficient, because a part that is one of several declared components of "
            "the whole is contained and still earns no remainder (see `_unsound_subtraction`)."
        ),
    )
    confounded_by: list[Confound] = Field(
        default_factory=list,
        description=(
            "Everything NOT held fixed across the two cohorts being compared — other swept levers, "
            "run attributes that moved on their own, observed mechanisms that diverged, and a requested candidate "
            "model answered by more than one model. This is a marginal comparison, not a controlled "
            "one: some of the movement may belong to these. Empty means the comparison is clean."
        ),
    )

    @model_validator(mode="after")
    def _swing_and_its_absence_are_exclusive(self) -> ScopeDivergence:
        """Refuse a divergence that states both a swing and a reason there is none, or neither.

        The two fields are one fact in two shapes, and every reader treats them that way: a
        number present with a reason beside it reads as a qualified measurement rather than a
        refused one, and a null with no reason is the bare hole this pair exists to close.
        Enforced on the model because the pair travels to the generator as data — the single
        construction site keeping them in step is not something the JSON can be trusted on.

        A blank sentence counts as no sentence, here and in the chart's payload alike: both ask
        :func:`~threetears.evals.analysis.remainder.remainder_state`.

        :raises ValueError: If both are set, or neither is.
        """
        remainder_state(self.unattributed_delta, self.unattributed_withheld)
        return self

    @property
    def remainder(self) -> RemainderState:
        """Which of its two states the remainder is in: ``"stated"`` (a number) or ``"withheld"`` (a sentence)."""
        return remainder_state(self.unattributed_delta, self.unattributed_withheld)


class WholeSwing(EvalDocumentModel):
    """Where one whole-run measure's movement between two levels of a lever went, by its declared components.

    A whole that moved by more than a subsystem measure says only that the difference was not THERE; left
    at that, a reader sets the whole beside whatever else is in view — a disjoint phase timing, say — and
    attributes the swing to the lever. The whole's own components answer where it went: a ``total_ms``
    swing that is almost all ``llm_ms`` is time inside model calls, which a provider's load moves as
    readily as any lever.

    **One per lever, level pair and whole, never one per divergence.** The components are read from the
    same declarations the divergence lens withholds a remainder by
    (:func:`~threetears.evals.kernel.metrics.partition_components`), so the partition named here and the
    partition that withholds are one partition. Each :class:`ScopeDivergence` is one whole against one
    part, and a whole diverges from several parts at once; this was carried on each of them, and a
    model sweep's reader met "``total_ms`` moved −133184, carried by ``llm_ms``" four times a model
    pair. An entry exists for each lever, level pair and whole among the published divergences, and
    for no other.
    """

    lever: str = Field(min_length=1, description="The lever whose levels are being compared.")
    level_a: str = Field(description="The first level ('—' = ran without the override), as the divergences name it.")
    level_b: str = Field(description="The second level.")
    whole: str = Field(
        min_length=1,
        description=(
            "The whole-run measure — `end_to_end.name` of every `scope_divergences` entry at this lever and these "
            "two levels that this swing explains. Its movement is that entry's `end_to_end`."
        ),
    )
    components: list[MeasureMovement] = Field(
        default_factory=list,
        description=(
            "How each measure the catalog declares a component of `whole` moved between the same two levels, "
            "graded against its own noise. Empty when the catalog declares no partition of the whole, or no "
            "component was measured at both levels. Sorted by name."
        ),
    )
    carried_by: str | None = Field(
        default=None,
        description=(
            "The component shown to carry the whole-run movement: the one with the largest delta in the whole's "
            "direction, named only when its own movement separates that way and it is shown to move further than "
            "every other component (each case's difference between the two, tested between the levels, "
            "Holm-adjusted). None when the whole's movement does not separate from its noise, no component moved "
            "its way, or no single component is shown to carry it — read `components` then. When it "
            "is time inside model calls (llm_ms), a provider's load moves it as readily as the lever does, so "
            "read candidate_output_tokens_per_s across the two cohorts before attributing the movement to the lever."
        ),
    )
    carried_share: float | None = Field(
        default=None,
        description="`carried_by`'s delta as a fraction of the whole's delta — how much of the movement it carries. None with it.",
    )


#: Why a judged dimension sits beside the ranking surface rather than on it. One sentence for every
#: dimension, because the reason is a property of how judged scores are produced and not of any
#: one dimension: an arm that delivered nothing has nothing for a judge to score, so it is ABSENT
#: from the dimension rather than scored low, and a ranking on it can reward declining the work.
JUDGED_OFF_RANKING_REASON = (
    "judge-mediated: a judge scores only what an arm delivered, so an arm that delivered nothing is "
    "absent from this dimension rather than scored low on it, and ranking on it can reward declining "
    "the work. It is measured quality — reportable, with its posture stated — and never a ranking measure."
)


class JudgedArm(EvalDocumentModel):
    """One judged dimension's scores in one cell — the arm, measured under one rig."""

    variant_key: str = Field(
        min_length=1, description="The arm's variant — its key into variant_index, and half of its cell."
    )
    apparatus_class_id: str = Field(
        min_length=1, description="The rig it was measured under — the other half of its cell."
    )
    run_ids: list[str] = Field(
        min_length=1,
        description=(
            "The member runs whose observations this cell pooled, sorted — what a finding citing this "
            "judged score puts in `observation_refs`. The variant key is a cell coordinate, never a run id, and "
            "a citation of one is refused."
        ),
    )
    n: int = Field(ge=0, description="Scores contributing to the mean — one per scored observation.")
    n_independent: int = Field(
        ge=0,
        description=(
            "Distinct test cases behind those scores — the independent draws. Below n, the scores are repeats "
            "of the same cases, and `sem` is computed over the cases, exactly as on a telemetry measure."
        ),
    )
    n_infra_excluded: int = Field(
        default=0,
        ge=0,
        description=(
            "Scores the judge gave to observations excluded as a whole, left out of `n` and the mean: ones the "
            "harness had already faulted (a judge reading a broken transcript is not measuring the candidate), "
            "and ones another dimension's judge reply was cut off on (`truncated`); `exclusions` says which."
        ),
    )
    case_means: list[float] | None = Field(
        default=None,
        description=(
            "Each test case's mean over its observations, ascending, recorded only below 5 cases (the chart band "
            "floor): a chart draws these as points rather than an interval band there. None at 5 cases or more."
        ),
    )
    n_cannot_tell: int = Field(
        default=0,
        ge=0,
        description=(
            "Observations on which the judge answered the evidence did not let it score this dimension, "
            "left out of `n` and the mean. Not a fault: the judge worked and declined to guess."
        ),
    )
    # The counts below are claim readings' alone, and left out of the document while 0, so a bundle assembled before
    # they existed serializes, and is fingerprinted, as it did.
    n_claim_lost: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: not value,
        description=(
            "On a claim reading: cells whose claim criterion lost the reading (a reply cut short, a budget spent, the "
            "cost cap, the deadline; on the grounded and unresolved shares, its ground step alone), left out of `n` "
            "and the mean."
        ),
    )
    # A unit dimension's two counts, left out of the document while 0 as the claim counts are, so a bundle with no unit
    # dimension serializes, and is fingerprinted, as it did.
    n_unit_lost: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: not value,
        description=(
            "On a unit dimension's rate: cells a unit's failed call lost the reading on (it raised, was cut off with "
            "its cell, or the cost cap left it unasked), left out of `n` and the mean, and counted as unread by the "
            "test that withholds a reading whose arms left different shares of cells unread."
        ),
    )
    n_units: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: not value,
        description=(
            "On a unit dimension's rate: the units its judge scored over the cells counted in `n`, the rate's own n. "
            "Each cell's rate is the share of its scored units that pass, and the mean is over cells, so a cell of "
            "many units weighs as one of few."
        ),
    )
    n_claim_pending: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: not value,
        description=(
            "On a claim reading: cells whose tally still waits on its stored grade, left out of `n` and the mean "
            "and counted as no loss: not yet known. Counted as unread by the test that withholds a reading whose arms "
            "left different shares of cells unread, so an uneven backlog withholds until it settles."
        ),
    )
    n_claim_unread: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: not value,
        description=(
            "On a reading the host derives from a claim criterion: cells its claim reader could not read, left out of "
            "`n` and the mean and counted as no loss: the cell's grade stands, and a re-measure with a fixed reader "
            "reads it."
        ),
    )
    n_claim_silent: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: not value,
        description=(
            "On a claim reading: cells whose candidate said nothing (`ClaimTally.silent`), left out of `n` and the "
            "mean and counted as no loss: with no unit and no claim the cell has no denominator, so it never reads as 0 "
            "false claims. Counted as unread, beside lost cells, by the test that withholds a reading whose arms left "
            "different shares of cells unread."
        ),
    )
    n_claim_unchecked: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: not value,
        description=(
            "On a claim truth reading: cells with nothing on record as able to check their claims (no key fact, case "
            "document or web search), left out of `n` and the mean and counted as no loss: not checked, never 0 false "
            "claims. A cell stored before its tally recorded this counts only where no cell read with it shows any "
            "claim was checked. Counted as unread, beside lost cells, by the test that withholds a reading whose arms "
            "left different shares of cells unread."
        ),
    )
    n_claims_dropped: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: not value,
        description=(
            "On a claim reading that is no groundedness reading: claims (items, not cells) the extraction dropped over "
            "the arm's cells, since what the model copied could not be found in the output. None has a verdict, so an "
            "arm that lost more of them can read fewer false claims. Read off the tallies' `dropped`."
        ),
    )
    n_web_skipped: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: not value,
        description=(
            "On a claim reading: cells where the web check skipped a claim the judge doubted past its budget. Each "
            "claim skipped reads unverifiable, never false, so a cell's truth readings count fewer claims checked than "
            "its suspicion asked. A claim only a criterion's opt-in nominated is counted where the cost cap or the "
            "deadline cut it, not where it was past the budget."
        ),
    )
    n_web_unstored: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: not value,
        description=(
            "On a claim reading: cells a grade made again from what they stored (a re-grade under today's claim "
            "definition) left a claim unchecked in, since no stored web check was of it; no budget skipped it, and "
            "only a new run, which searches live, checks it. Each reads unverifiable, never false. Read off the "
            "tally's `web_unstored`."
        ),
    )
    n_web_lost: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: not value,
        description=(
            "On a claim reading: cells whose web step failed (the port, a malformed reply, a verdict with no quote), a "
            "cause apart from the budget. Its undecided claims read unverifiable, never false, and truth stands. "
            "Read off the tally's `web_loss`."
        ),
    )
    n_web_replayed: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: not value,
        description=(
            "On a claim reading: cells whose web checks read a recording, never a live search, so what the web decided "
            "there is what the recorded pages said. Read off the tally's `web_replayed`."
        ),
    )
    n_maps_dropped: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: not value,
        description=(
            "On a claim reading: cells whose hosts' text maps were dropped before the trace was stored, since with "
            "them its claims payload would have passed CLAIM_TRACE_BYTES. Provenance only: every count and reading "
            "stands, and those cells' citations cannot be followed to their sources by the map. Read off the tally's "
            "`maps_dropped`."
        ),
    )
    mean: float | None = Field(default=None, description="Mean score on the dimension's own scale. None when n is 0.")
    # Left out of the document while unset, so a bundle assembled before it existed, or with no claim unresolved,
    # serializes, and is fingerprinted, as it did.
    resolved_mean: float | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "On a grounded share (`<c>_grounded_share`) alone: the mean of `<c>_grounded_share_resolved` over the same "
            "cells, the claims the grader's reply could not place (unresolved) and the items the extraction dropped "
            "left out rather than counted as not grounded. The bracket's upper end, whose lower end is `mean`: detail "
            "beside it, never a figure in its own right. None where it reads as `mean` does (no counted cell left a "
            "claim unresolved or dropped an item that moves it) and on every other reading."
        ),
    )
    sem: float | None = Field(
        default=None,
        description=(
            "Standard error of that mean, over the test cases (cluster-robust: a case's repeats are not "
            "independent draws), read on `n_independent - 1` degrees of freedom. None below two cases, where "
            "no between-case spread is estimable."
        ),
    )
    evidence_tier: JudgedEvidenceTier = Field(
        description=(
            "What these scores can bear: the weakest `judge_evidence_tiers` tier among the judges that served the "
            "scores counted in `n` — `undetermined` when none was counted or the evidence decides no tier. "
            "Flagged, never a reason the scores are dropped."
        )
    )
    prediction_powered: PredictionPoweredReading | None = Field(
        default=None,
        description=(
            "The prediction-powered estimate (#598): `mean` corrected by people's calibration ratings of some of the "
            "counted observations — the judge's mean plus the rectifier (person minus judge over the rated ones), "
            "with its interval clustered by case. Beside `mean`, never replacing it: `mean` is what the judge said, "
            "this is what people would have said, estimated. Its `mean` is None (with the reason) below "
            "`min_labelled` rated observations. None when no person rated any counted observation here."
        ),
    )
    # Left out of the document when unset, so a bundle assembled before the field existed serializes, and is
    # fingerprinted, as it did.
    rescore: Rescore | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The judge checked against itself on this arm: how much a second scoring of one reply moves.",
    )


class ClaimQuestionCheck(EvalDocumentModel):
    """What a closed claim read's check against people decided of a claim criterion's judge on one question."""

    question: str = Field(min_length=1, description="The question the read asked people (`true`, `grounded`).")
    result: Literal["met", "not_met", "undecided", "insufficient"] = Field(
        description="As the calibration criteria decided it at the read's close: met, not met, undecided, or too "
        "little to decide."
    )
    lean_untested: list[str] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description="The arms, by variant key, the read's test of a lean across arms read no rate on: too few "
        "answered claims. Left out while empty.",
    )


class ClaimCheckReading(EvalDocumentModel):
    """The check a claim criterion's judge stands on: the latest closed claim read of it over the campaign, its
    criterion's definition the one the campaign's grades were made under (``ClaimRead.report``)."""

    criterion: str = Field(min_length=1, description="The claim criterion.")
    read_id: str = Field(min_length=1, description="The claim read whose check this is.")
    closed_at: str = Field(min_length=1, description="When the read was closed, and its check read.")
    questions: list[ClaimQuestionCheck] = Field(
        description="Each question the read checked against people, in its order; a question only people answer "
        "(`is_claim`) has no check and is left out."
    )


class JudgedMeasure(EvalDocumentModel):
    """A judged dimension, measured — carried so its exclusion from ranking is not read as its absence.

    Judged dimensions are kept off the ranking surface permanently, and that exclusion must not erase
    them: a rubric leaf reaching the measure walk as a bare ``score`` with the dimension's name already
    lost would be refused by the ranking filter and appear nowhere else, so a campaign whose judge scored
    every result would read to the generator as one that measured no quality at all. This is the surface
    they live on instead — named, per cell, with the reason they are not ranked stated once rather than
    inferred from where they are not.
    """

    name: str = Field(min_length=1, description="The dimension, spelled exactly as the judge stamped it.")
    family: str = Field(
        min_length=1,
        description="The registry family — `rubric` for a template dimension, `dual_axis` for a reserved axis.",
    )
    value_range: tuple[float, float] | None = Field(default=None, description="The scale the scores are on.")
    scale: MeasureScale | None = Field(
        default=None,
        description="`interval` for a 1-5 score (only differences mean anything), `ratio` for a pass rate.",
    )
    higher_is_better: bool = Field(default=True, description="Which end of the scale is better.")
    axis: RubricAxis = Field(
        default="capability",
        description=(
            "`boundary` when any score on it was judged as a boundary dimension: a guardrail, decided in "
            "`guardrails` and never in a comparison family or the composite. `capability` otherwise."
        ),
    )
    off_ranking_reason: str = Field(
        default=JUDGED_OFF_RANKING_REASON,
        description="Why this dimension is measured and reportable yet never a ranking measure. Absent from measure_catalog for this reason alone.",
    )
    bar_threshold: float | None = Field(
        default=None,
        description="The threshold of the declared bar naming this dimension, or None when no bar names it. Its verdicts are in bar_adjudications.",
    )
    arms: list[JudgedArm] = Field(
        default_factory=list,
        description="One entry per cell carrying a score on this dimension, ordered by (variant_key, apparatus_class_id).",
    )
    # The four below are a claim reading's alone, and left out of the document while unset, so a bundle assembled
    # before they existed serializes, and is fingerprinted, as it did.
    nonnegative: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description=(
            "True where the reading's descriptor declares it never below zero (a claim count per unit), so an "
            "interval on an arm's mean of it is drawn no lower than zero; False (left out) otherwise."
        ),
    )
    instrument: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The claim criterion this reading is one of, where it is a claim reading (a rate or a share of a cell's "
            "claims, never a score); None for a rubric dimension or a dual-score axis."
        ),
    )
    unit_dim: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The unit dimension this reading is the rate of, where it is one (the share of a cell's units its judge "
            "passed, each unit judged on its own segments); None for every other judged reading."
        ),
    )
    reader_name: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="What a reader calls a claim reading, naming its criterion's unit (`False claims per answer`).",
    )
    withheld: StateOf | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Why the reading ranks nothing, where it does not: `withheld`, `trials_lost` when its arms lost cells to "
            "the claim criterion at shares that differ beyond chance (one test across every arm, stratified by case), so what is left is not read as each "
            "arm's. None reads counted."
        ),
    )
    second_judges: list[InterJudgeDimension] = Field(
        default_factory=list,
        description=(
            "How far each second judge asked about the member runs agreed with their judge on this dimension — n, exact "
            "agreement, kappa and its bounds (`inter_judge_agreement`), beside the scores it qualifies. Empty when no "
            "second judge was asked: agreement between judges is then unmeasured, not perfect."
        ),
    )
    # Left out of the document when unset, so a bundle assembled before the field existed serializes, and is
    # fingerprinted, as it did.
    checks: list[Check] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description="The judge's checks: what it was checked against, on what sample, with what result.",
    )


class JudgeIdentityLevel(EvalDocumentModel):
    """One judge the member runs were scored by, as each run recorded it at launch, and the runs and arms under it."""

    judge_model: str = Field(
        min_length=1, description="The run's judge pin: the model every unconfigured dim was sent to."
    )
    judge_config_ids: dict[str, str] = Field(
        default_factory=dict,
        description="dim -> the versioned JudgeConfig the run pinned; absent = the built-in prompt.",
    )
    judge_temperature: float | None = Field(
        default=None, description="The temperature unconfigured dims were requested at; None = not recorded."
    )
    judge_sent_settings: list[ClientRequestSettings] | None = Field(
        default=None,
        description=(
            "The request settings the runs' scores' calls were sent with, each distinct value once in canonical order "
            "(two when a run's calls were sent two ways); None = unverified: some score's client did not report what "
            "it sent, or no score was read."
        ),
    )
    run_ids: list[str] = Field(min_length=1, description="The member runs judged this way, sorted.")
    variant_keys: list[str] = Field(default_factory=list, description="The arms those runs measured, sorted.")


class JudgeDriftLink(EvalDocumentModel):
    """A drift reading that spans a judge change: evidence of one side re-scored by the other side's judge."""

    from_level: int = Field(ge=0, description="The index in `levels` whose runs' evidence was re-scored.")
    to_level: int = Field(ge=0, description="The index in `levels` whose judge re-scored it.")
    run_ids: list[str] = Field(min_length=1, description="The runs whose stored evidence was re-scored, sorted.")
    pass_ids: list[str] = Field(min_length=1, description="The second-judge passes read, sorted.")
    drift: JudgeDrift = Field(description="How far each dimension moved between the two judges on the same evidence.")


class JudgeChange(EvalDocumentModel):
    """Whether the member runs were judged by more than one judge, which, and the drift readings that span the change."""

    levels: list[JudgeIdentityLevel] = Field(
        default_factory=list,
        description=(
            "Each judge the judged member runs recorded, ordered by model, configs and temperature. More than one is a "
            "judge change: a judged difference between arms on different levels may be the judge, not the subject."
        ),
    )
    drift_links: list[JudgeDriftLink] = Field(
        default_factory=list,
        description=(
            "Drift readings among the member runs that re-scored one level's evidence under another level's judge. "
            "Empty when none exists — then nothing measured how far the judge change alone moves the scores."
        ),
    )
    sentence: str | None = Field(
        default=None,
        description="The sentence to quote about the change; None when every judged member run had one judge.",
    )


class TokenRollup(EvalDocumentModel):
    """Summed token usage across results — visible cost of generation (§Visible Costs).

    A count a provider did not report is left out of its sum, never added as zero — the same rule
    cost follows (``n_cost_unpriced``). Each sum is ``None`` when no row reported that count at all,
    and ``n_results_tokens_unreported`` says how many results' prompt or completion counts are
    missing from the sums, so a partial sum reads as "at least this much".
    """

    prompt_tokens: int | None = Field(
        ge=0,
        description="Summed reported prompt tokens over results carrying usage; None when no row reported one.",
    )
    completion_tokens: int | None = Field(
        ge=0, description="Summed reported completion tokens; None when no row reported one."
    )
    reasoning_tokens: int | None = Field(
        ge=0,
        description="Summed reasoning tokens; None when no counted row reported a split, 0 only when one reported zero.",
    )
    n_results_tokens_unreported: int = Field(
        ge=0,
        description=(
            "Results carrying usage with at least one token-metered row (any role but external) whose prompt or "
            "completion count the provider did not report. Those counts are absent from the sums, not zero: read "
            "the sums as 'at least this much' when this is non-zero. External rows, metered in provider units, "
            "carry no token counts by design and are not counted here."
        ),
    )
    n_results_with_usage: int = Field(
        ge=0,
        description=(
            "Results carrying at least one usage row. Counted on truthiness, so it excludes both "
            "`usage=None` (no observation was made) and `usage=[]` (capture ran and attributed no roles) — "
            "read it as 'results with rows to sum', not as 'results where capture ran'."
        ),
    )


class RunApparatus(EvalDocumentModel):
    """The rig one run was measured with, as the run recorded it at launch, beside the levers it ran at.

    Copied off the run (:class:`~threetears.evals.schema.models.EvalRun`), never derived: which model each judged
    dimension was asked of, what every judge call was asked for and at what temperature, the simulated user's model,
    whether latency was under test, how the run's arm shared time with the others, how many cells ran at once, the
    scale each rubric dimension was answered on, the execution mode each result recorded, and what the launching host
    disclosed about the launch. A field the run left unset is None (or empty) here too: not recorded, never a default
    standing in for it.

    Provisional: shaped by the first host that read a report's apparatus, and kept or removed by whether a second
    host's adoption uses it (``docs/adopting-a-host.md``, "Provisional mechanisms").
    """

    effective_judges: dict[str, str] | None = Field(
        default=None,
        description=(
            "The model each judged dimension was asked of (`EvalRun.effective_judges`); None = the run recorded none: "
            "it pinned no judge, or its writer recorded no attribution."
        ),
    )
    judge_asked_settings: ClientRequestSettings | None = Field(
        default=None,
        description="What every judge call was asked for (`EvalRun.judge_asked_settings`); None = not recorded.",
    )
    judge_temperature: float | None = Field(
        default=None,
        description=(
            "The temperature judge calls with no JudgeConfig were asked at (`EvalRun.judge_temperature`); None = not "
            "recorded, or no judge was pinned."
        ),
    )
    simulator_model: str | None = Field(
        default=None,
        description="The simulated user's resolved model (`EvalRun.simulator_model`); None = none was pinned.",
    )
    measure_latency: bool | None = Field(
        default=None,
        description=(
            "Whether the launch declared latency under test (`EvalRun.measure_latency`); None = a run its host "
            "assembled without a launch, which declared nothing."
        ),
    )
    arm_schedule: ArmSchedule | None = Field(
        default=None,
        description="How the run's arm shared time with the comparison's other arms (`EvalRun.arm_schedule`); None = "
        "not recorded.",
    )
    cell_concurrency: int = Field(ge=1, description="How many of the run's cells executed at once; 1 is serial.")
    rubric_scales: dict[str, RubricScale] = Field(
        default_factory=dict,
        description="The scale each template rubric dimension was answered on (`EvalRun.rubric_scales`); empty for a "
        "template with no rubric.",
    )
    execution_modes: dict[str, int] = Field(
        default_factory=dict,
        description=(
            "The run's results by the execution mode each recorded (`serial`, `concurrent`); a result that recorded "
            "none is counted under no mode. Empty = no result recorded one."
        ),
    )
    # Left out of the document while unset, so a run whose host disclosed nothing summarises, and is fingerprinted, as
    # one did before the field existed.
    run_disclosure: RunDisclosure | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "What the launching host disclosed about the launch (`EvalRun.run_disclosure`): its machine, load and how "
            "it measures. A disclosure, never a coordinate: no cell, confound or apparatus class reads it. None = the "
            "host disclosed nothing."
        ),
    )

    @property
    def recorded(self) -> bool:
        """Whether the run recorded anything here past a serial run that pinned and declared nothing: the condition
        on which a run summary carries its apparatus at all (``RunSummary.apparatus``)."""
        return self != RunApparatus(cell_concurrency=1)


class RunSummary(EvalDocumentModel):
    """One run's compact digest — the levers it RAN at + its key telemetry.

    Feeds ``EvalAnalysis.run_index``. ``config`` carries each lever's effective value under the
    name its HOST declares — ``model``, ``retriever.top_k``, ``chunk_tokens`` — and the
    name's shape means nothing: a dot is part of a name a host chose, not a path. It names the
    same levers the campaign's coverage map does, so the two surfaces cannot disagree about which
    levers exist; ``config_provenance`` says how each was established. Not "what this run tuned":
    a run that tuned nothing still ran at values, and the arm that names no override is the
    control of every sweep — describing it as having no config is what let a report attribute an
    inner agent to the wrong model.

    **Every model this run ran at is named here, per role, or the reader supplies the missing
    one from somewhere else and gets it wrong.** Carrying the inner-agent model alone left a
    single-arm campaign's config naming a model the candidate never was, beside a ``candidate_model``
    naming the candidate — two true facts a reader with no role labels between them can
    only read as a contradiction, which is what one did.
    """

    run_id: str = Field(description="The run's id.")
    status: str = Field(description="EvalRun.status at read time.")
    created_at: str = Field(description="When the run was created (ISO-8601).")
    candidate_model: str = Field(min_length=1, description="The run's candidate model; a run is one arm.")
    k_runs: int = Field(
        ge=0,
        description=(
            "How many times this run was launched to repeat each test case — the run's own k. A property of this "
            "run alone: an arm measured by several runs holds more repeats per case than any one of them, so an "
            "arm's repeats per case are its cells' in `cell_measures`, never this."
        ),
    )
    config: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "The value each lever actually ran at, under the name its host declares — `model` is the "
            "CANDIDATE model, as distinct from a model an inner agent ran on under its own lever: "
            "different roles, never in disagreement. A key is absent for two different reasons, and "
            "`config_provenance` separates them: a lever whose value could not be established is here "
            "as `unknown` there and absent here, so 'we could not establish this' is never readable as "
            "a level; a lever the campaign never engaged with — declared by the host, never moved, never "
            "named by a launch, never recovered — is in neither, and says nothing about the experiment. "
            "The level `null` is a value the launch SET (it named the lever as null, stamped `overridden`), "
            "not a missing one."
        ),
    )
    config_provenance: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "How each lever's value was established: `overridden` (the run record names it, which for "
            "a launch-overlay lever means the launch chose it), `inherited` (nothing named it and the "
            "value was recovered from what the run observably did), or `unknown` (the lever applied but "
            "nothing pins its value). Keys are a superset of `config`'s — `unknown` levers appear here "
            "and not there."
        ),
    )
    n_results: int = Field(ge=0, description="Results the run produced.")
    n_errors: int = Field(ge=0, description="Results carrying any error (runner/judge/candidate/infra).")
    cost_usd: float = Field(
        ge=0.0,
        description=(
            "Summed cost_usd across the run's PRICED results — a FLOOR, not a reconciliation. A result whose "
            "spend went unpriced carries no cost_usd and is left out rather than counted as zero; "
            "`n_cost_unpriced` says how many. Read it as 'at least this much'."
        ),
    )
    n_cost_unpriced: int = Field(
        ge=0,
        description=(
            "Results whose spend could not be priced (a model call whose client reported no price) — real "
            "spend absent from `cost_usd`. Non-zero means `cost_usd` understates the run by an unknown amount."
        ),
    )
    prod_cost_usd: float | None = Field(
        default=None,
        ge=0.0,
        description=(
            "TOTAL production-replicating spend over the turns that measured one — candidate + "
            "inner_agent + external, with the judge and simulator measurement scaffolding excluded. A "
            "total, so it scales with how many results a run produced and is NOT comparable across runs "
            "of different size; compare `mean_prod_cost_usd`. It is also not what the configuration "
            "would cost in production: it sums dollars spent under whatever this run substituted or "
            "swept, and that gap has no reliable sign. `None` when no result measured one — unknown "
            "rather than free."
        ),
    )
    mean_prod_cost_usd: float | None = Field(
        default=None,
        ge=0.0,
        description=(
            "Production-replicating spend per MEASURED turn — the comparable figure, and the one the "
            "measure registry names the reporting default. Its denominator is `n_prod_cost_usd`, never "
            "`n_results`: a result that measured nothing is absent from this mean rather than dragging it "
            "toward a zero nobody observed, which would rank the least-measured configuration cheapest. A "
            "result the harness faulted is absent too, as from every comparison cost."
        ),
    )
    n_prod_cost_usd: int = Field(
        default=0,
        ge=0,
        description=(
            "Results contributing to `prod_cost_usd` — its denominator, and the reason the pair "
            "travels together. A result with no usage decomposition, or one carrying a substituted "
            "delivery, is ABSENT from both rather than entering the sum as a zero: averaging an "
            "unobserved zero in would rank the least-measured config the cheapest. So is a call the model "
            "refused or errored on, which took no turn (`delivered_a_turn`), and a result the harness faulted, "
            "whose cut-short spend would let the rig make an arm look cheaper: every comparison cost leaves both "
            "out, while `cost_usd` (program spend) keeps them."
        ),
    )
    production_footing: ProductionFooting | None = Field(
        default=None,
        description=(
            "Which inputs this run held away from the subject's production configuration, read off the host's "
            "declarations — what `prod_cost_usd` and `mean_prod_cost_usd` were spent under. `moved` names each "
            "input the run set off production with its level, `unchecked` each lever whose departure could not "
            "be decided, `held` the inputs checked and found at production. Only an empty `moved` AND an empty "
            "`unchecked` say the cost was measured at production's configuration; anything in either means it "
            "was not, or may not have been. None when nobody checked: a summary built from a run read without "
            "its host payload."
        ),
    )
    measures: MeasureCollection = Field(
        default_factory=MeasureCollection, description="Scope-tagged measures over the run's results."
    )
    judge_shares_candidate_model: list[str] = Field(
        default_factory=list,
        description=(
            "Each model that both judged the run's answers and produced them, sorted: a model tends to rate its own "
            "output higher, so a judged reading of this run's arm may favour it for that reason alone. Empty when none."
        ),
    )
    # Left out of the document when unset, so a run that recorded nothing past the defaults summarises, and is
    # fingerprinted, as one did before the field existed.
    apparatus: RunApparatus | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The rig the run was measured with, as it recorded it at launch (`RunApparatus`). None = it recorded "
            "nothing past running its cells one at a time with no judge or simulated user pinned, no latency "
            "declaration, no arm schedule, no rubric scale and no execution mode on any result; or the bundle was "
            "assembled before the field existed (its shape names no apparatus, so read it as not carried)."
        ),
    )
    # Left out of the document when empty, so a run no host attested summarises as one did before the field existed.
    attested_coordinates: list[AttestableCoordinate] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description=(
            "The coordinates of this run's identity its host stated after the run, which the run did not record: "
            "`measure_definition` (EvalRun.measure_attestation) and `served_model` (EvalRun.served_model_attestation)"
            ". Attested, not recorded: the run pools on the host's word, and a reading over it says so. Empty = "
            "nothing was stated of it."
        ),
    )
    # Left out of the document when unset, so a run that finished summarises, and is fingerprinted, as one did before
    # the field existed.
    ended_because: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Why a run that did not reach 'completed' ended, in its record's own words: its loss's cause, the cancel's "
            "or the budget stop's reason, or the error a failed or exhausted run recorded last. What a page opens on "
            "in place of a verdict for such a run. None = the run completed, its record gives no reason, or the "
            "bundle was assembled before the field existed."
        ),
    )
    # Left out of the document when unset, so a bundle of runs that all finished reads as it did.
    n_planned: int | None = Field(
        default=None,
        ge=0,
        exclude_if=lambda value: value is None,
        description=(
            "On an aspect a run of which did not finish: how many results this run was launched to produce. None where "
            "every run finished, or the run's record does not say."
        ),
    )
    n_missing: int | None = Field(
        default=None,
        ge=0,
        exclude_if=lambda value: value is None,
        description="Beside `n_planned`: how many of those left no usable measurement, for any cause.",
    )


class DeclaredLevelCoverage(EvalDocumentModel):
    """Whether one level the campaign DECLARED for an axis was run — the declaration's delta, by name."""

    display: str = Field(
        min_length=1,
        description=(
            "The declared level, as the declaration renders it. Presentation only (`LEVEL_PRESENTATION_FIELDS`): no "
            "part of the bundle's fingerprint, which reads the level by its `content_hash`."
        ),
    )
    content_hash: str = Field(min_length=1, description="The declared level's identity, which runs are joined on.")
    state: Literal["ran", "not_run", "undetermined"] = Field(
        description=(
            "ran = some member run sat at this level. not_run = declared and never run: every member run's "
            "level on the axis is established and none is this one, so the comparison it was declared for "
            "was not made. undetermined = no run is known to sit here, but some run's level on the axis "
            "could not be established (a run that inherited the subject's own setting may be at it), so "
            "'not run' cannot be claimed."
        )
    )


class DeclaredCellCoverage(EvalDocumentModel):
    """One combination of declared levels (a cell), and whether it ran, was skipped on purpose, or is missing."""

    levels: dict[str, str] = Field(
        description=(
            "Each declared axis's level in this cell, by its content hash: the level's identity, never how the "
            "declaration renders it, which a page reads off the declared design when it is rendered "
            "(`AnalysisContextBundle.level_name`), so renaming a level moves nothing here."
        )
    )
    state: Literal["ran", "not_run", "skipped_by_design", "undetermined"] = Field(
        description=(
            "ran = some run sat at every one of these levels. skipped_by_design = the design left it out on purpose "
            "(its crossing, or skipped_cells) and it did not run: no gap. not_run = the design meant to run it and no "
            "run did: a gap. undetermined = meant to run, no run is known to sit here, but some run's level on an "
            "axis could not be established."
        )
    )


class DeclaredCrossing(EvalDocumentModel):
    """Every cell of a design that says which combinations of its levels it meant to run."""

    crossing: Literal["full", "star"] | None = Field(
        description="The design's declared crossing; None where only skipped_cells were named (full less those)."
    )
    n_cells: int = Field(ge=0, description="Every combination of the declared levels.")
    n_ran: int = Field(ge=0)
    n_not_run: int = Field(ge=0, description="Meant to run and never did: the gaps.")
    n_skipped_by_design: int = Field(ge=0)
    n_undetermined: int = Field(ge=0)
    cells: list[DeclaredCellCoverage] = Field(description="The cells, in declaration order; capped, gaps kept first.")
    cells_omitted: int = Field(default=0, ge=0)
    sentence: str = Field(description="What the crossing comes to, gaps and skips counted apart.")


class AliasedFactors(EvalDocumentModel):
    """Factors that moved in lockstep: every one splits the runs into the same groups, so no comparison separates them.

    Facts only, by id: the one sentence naming the group is worded when a page is rendered, each factor by the name
    every page calls it (``lever_names``), so renaming a lever moves nothing here.
    """

    factors: list[str] = Field(description="The factors, by id, sorted; two or more.")
    n_runs: int = Field(
        ge=0,
        description=(
            "The runs whose levels of every one of these factors were read; every resolved run of the bundle "
            "(`run_ids`) where it equals their count."
        ),
    )
    n_levels: int = Field(ge=2, description="How many groups each of them splits those runs into.")


class UnexercisedFactor(EvalDocumentModel):
    """A lever read off what ran that the campaign never exercised, so no level and no lever: a factor whose role no arm
    ran, or only one arm did (any number of its results), so no arm ran at a level of it beside another that did too."""

    factor: str = Field(min_length=1, description="The lever, as the host names it.")
    role: str = Field(min_length=1, description="The role whose calls its level is read from.")
    results: int = Field(ge=0, description="The results that made a call in the role, across the campaign.")
    arms: list[str] = Field(
        default_factory=list,
        description="The variant key of the one arm whose results made those calls; empty for none.",
    )


class FactorPairCell(EvalDocumentModel):
    """One combination of two factors' levels, and how many runs sat at it."""

    row_level: str
    column_level: str
    n_runs: int = Field(ge=0)
    status: Literal["ran", "not_run"] = Field(
        description="ran = some run sat at both levels; not_run = none did, a hole in the design."
    )


class FactorPairPivot(EvalDocumentModel):
    """Two co-varying factors crossed: every combination of their observed levels, the unrun ones as ``not_run``."""

    row_factor: str
    column_factor: str
    row_aliases: list[str] = Field(
        default_factory=list, description="Factors in the row factor's lockstep group, which this pivot stands for too."
    )
    column_aliases: list[str] = Field(
        default_factory=list,
        description="Factors in the column factor's lockstep group, which this pivot stands for too.",
    )
    cells: list[FactorPairCell] = Field(description="The full cross of observed levels, row-major in level order.")


#: What the pair scan cannot see, stated wherever its result is.
INTERACTION_ALIASING_UNCHECKED = (
    "Only pairs of factors are checked: a factor that moved with a combination of two others (C = A⊕B, an "
    "interaction) is not detected, so it is neither grouped nor shown."
)


class FactorPairScan(EvalDocumentModel):
    """Every pair of varying factors checked for co-varying, with a pivot for each co-varying pair outside a group.

    Two factors co-vary when one never moves while the other holds still: across the runs at any one level of
    either, the other takes a single level. Every pair is checked; only the pivots are bounded, so the count says
    how complete the short list is. Facts only, by id: what was examined and what is shown, and each co-varying pair,
    are worded when a page is rendered, each factor by the name every page calls it.
    """

    factors: list[str] = Field(
        description=(
            "Every factor that varied: the swept levers and candidate model the coverage reads, and each apparatus "
            "dimension every run recorded."
        )
    )
    n_pairs_examined: int = Field(ge=0)
    n_covarying: int = Field(ge=0, description="Pairs that co-vary, inside a lockstep group or not.")
    n_covarying_in_groups: int = Field(ge=0, description="Of those, the pairs whose two factors share a group.")
    pivots: list[FactorPairPivot] = Field(default_factory=list)
    pivots_omitted: int = Field(default=0, ge=0, description="Pivots past the cap, fewest holes first.")
    interaction_aliasing: str = Field(default=INTERACTION_ALIASING_UNCHECKED)


class LeverCoverageInput(EvalDocumentModel):
    """Structural coverage of one lever, as the bundle computes it.

    The generator copies it, field for field, into the stored
    :class:`~threetears.evals.kernel.campaign.LeverCoverage`: it reports how finely a
    lever was swept (``cells`` = distinct observed levels), how many samples inform
    it (``n`` = distinct results), the repeat floor (``k``), a scored-signal spread
    (``dispersion``, the composite SEM read via the core ``stats`` helper — never a
    new statistic), and a coarse ``status``. Nothing grades these into a confidence:
    carrying them is what makes coverage the analysis's spine.
    """

    name: str = Field(description="Lever name, as the host registered it.")
    levels: list[str] = Field(
        default_factory=list,
        description="Distinct observed values ('—' = ran without the override; 'null' = the launch set it to null).",
    )
    cells: int = Field(ge=0, description="Number of distinct observed levels — how finely the lever was swept.")
    k: int = Field(
        ge=0,
        description=(
            "Repeat depth binding this lever's comparison — min over levels of the best-replicated arm at that level, "
            "where an arm's repeats per case add up across the runs that measured the same cases."
        ),
    )
    n: int = Field(ge=0, description="Distinct results informing the lever's comparison.")
    dispersion: str = Field(
        description="Within-level composite spread (±mean SEM), or 'unscored' when no composite signal exists."
    )
    status: Literal["measured", "thin", "unswept"] = Field(
        description="measured (swept + k>=3) | thin | unswept (1 level)."
    )
    cohort_scope: Literal["control_referenced", "campaign"] = Field(
        default="campaign",
        description=(
            "Which run set every number on this row was computed over. 'control_referenced' = the "
            "runs of the declared control arm plus those of the arms that moved THIS lever, so "
            "n/k/dispersion/confounded_by describe a contrast. 'campaign' = every run, so they describe a "
            "marginal comparison averaged over whatever else moved — the case when no control resolved, and also when "
            "one did but no arm moved this lever. Structural rather than inferable: the two are the same shape and differ only in "
            "what they may be read as, so a consumer left to work it out from the design will read a "
            "marginal comparison as a controlled one."
        ),
    )
    confounded_by: list[Confound] = Field(
        default_factory=list,
        description=(
            "Everything else that varied across the runs behind this lever — other swept levers, run "
            "attributes that moved on their own, observed mechanisms that diverged between its levels, and a "
            "requested candidate model answered by more than one model. A "
            "comparison on this lever is marginal, not controlled, for each of these. Empty means nothing else "
            "moved."
        ),
    )
    declared_levels: list[DeclaredLevelCoverage] = Field(
        default_factory=list,
        description=(
            "On a DECLARED axis, every level the declaration names, in its order, each marked ran / not_run / "
            "undetermined. `levels` lists only what ran, so this is where a declared level that never ran is "
            "named — a gap in the design as run, distinct from a level nobody declared. Empty on an "
            "undeclared row."
        ),
    )
    cannot_be_an_arm: str | None = Field(
        default=None,
        description=(
            "Set only on a DECLARED axis the host cannot vary on purpose — an apparatus or label input, or a name "
            "it never registered: the host's own reason, with its remedy. Such an input never enters the variant "
            "key, so every run resolves to one arm on it and this row is unswept BY CONSTRUCTION, whatever the "
            "runs did — a design that cannot be met, never a sweep that did not happen. Null on every other row."
        ),
    )
    mechanism: MechanismCheck = Field(
        description=(
            "Whether the measure this lever declares it acts on separated across its levels, over this row's "
            "cohort. inert = no measurable evidence the lever acted on its mechanism, which is a different finding "
            "from a lever that took effect and changed nothing; unchecked = nobody can say, so a null on this lever "
            "is mechanism-unverified."
        )
    )


class TelemetryRollup(EvalDocumentModel):
    """Campaign-wide descriptive telemetry — the trustworthy-signal layer.

    Cost fields come straight from ``reporting.compute_program_budget`` (the authoritative
    spend lens, which excludes nothing); measures and tokens are descriptive
    aggregates this module computes because ``reporting`` provides none.
    """

    n_runs: int = Field(ge=0, description="Runs summarised.")
    n_results: int = Field(ge=0, description="Results across all runs.")
    n_errors: int = Field(ge=0, description="Results carrying any error.")
    total_cost_usd: float = Field(ge=0.0, description="program_budget total (all statuses, nothing excluded).")
    incomplete_cost_usd: float = Field(ge=0.0, description="Spend attributed to incomplete runs (program_budget).")
    unattributed_cost_usd: float = Field(ge=0.0, description="Spend with no run attribution (program_budget).")
    measures: MeasureCollection = Field(
        default_factory=MeasureCollection, description="Campaign-wide scope-tagged measures."
    )
    tokens: TokenRollup | None = Field(
        default=None, description="Campaign-wide token sums, or None if no usage recorded."
    )


class HeldFixedReading(EvalDocumentModel):
    """What the campaign declared held still, beside what its runs say about the apparatus.

    The declaration (:class:`~threetears.evals.kernel.declaration.ControlDeclaration`) is a claim
    about every run the campaign holds, and each run records whether its apparatus was set or found
    (:attr:`~threetears.evals.schema.models.EvalRun.apparatus_provenance`). The two use the same
    words, so they are compared value for value here, once, and a writer quotes the result rather
    than reading a declaration of `commissioned` over a campaign half made of captured sessions.
    """

    declared_stimulus: Literal["controlled", "uncontrolled"] | None = Field(
        default=None,
        description="The declared stimulus control, or None when the campaign declared no design.",
    )
    stimulus_reason: str = Field(
        default="", description="What varied instead, when the stimulus was declared uncontrolled; blank otherwise."
    )
    declared_apparatus: ApparatusProvenance | None = Field(
        default=None,
        description="The declared apparatus control (commissioned | witnessed), or None when no design was declared.",
    )
    run_provenance: dict[str, ApparatusProvenance] = Field(
        default_factory=dict,
        description=(
            "Every resolved member run → the provenance it recorded. Read off the run, never the declaration; "
            "archived and unresolved members are absent because nothing here pools them."
        ),
    )
    contradicting_run_ids: list[str] = Field(
        default_factory=list,
        description=(
            "Resolved member runs whose recorded provenance is not the declared apparatus, sorted. Empty when "
            "they agree or when nothing was declared — the second is a different fact, said in `disclosure`."
        ),
    )
    disclosure: str | None = Field(
        default=None,
        description=(
            "The sentence a writer quotes when the declaration and the runs disagree, the runs mix provenances "
            "with no declaration to say which was meant, or the stimulus was declared uncontrolled. None when "
            "there is nothing a reader needs warning about."
        ),
    )


class ShortCell(EvalDocumentModel):
    """A cell holding fewer repetitions than the declaration intended — a short run, stated per cell.

    ``intended_repetitions`` is per cell, so its shortfall is too: a campaign whose runs each delivered
    their whole matrix can still leave one arm short of the repetitions the design set out to buy,
    because the arm was launched at a smaller ``k`` or measured by fewer runs than its siblings.
    """

    variant_key: str = Field(min_length=1, description="The cell's variant coordinate.")
    apparatus_class_id: str = Field(min_length=1, description="The cell's apparatus coordinate.")
    intended: int = Field(ge=1, description="The declared `intended_repetitions`.")
    observed: int = Field(
        ge=1,
        description=(
            "The fewest times any one case ran in the cell (its `repeats_per_case_min`): the cell's weakest "
            "replication, which pooling more repeats of its other cases does not repair."
        ),
    )
    sentence: str = Field(min_length=1, description="The disclosure a writer quotes about this cell.")


class CellCoordinate(EvalDocumentModel):
    """A cell named by its two coordinates and nothing else — an entry in a list of cells a fact holds for."""

    variant_key: str = Field(min_length=1, description="The cell's variant coordinate.")
    apparatus_class_id: str = Field(min_length=1, description="The cell's apparatus coordinate.")


class MeritTier(EvalDocumentModel):
    """One axis of the declared merit priority, and the bars that give verdicts on it."""

    axis: MeritAxis = Field(description="The merit axis, in the campaign's declared priority order.")
    bar_measure_ids: list[str] = Field(
        default_factory=list,
        description=(
            "The adjudicated bars on this axis, in `bar_adjudications` order. Empty is a real state: the "
            "campaign ranked this axis and holds itself to no bar on it, so no verdict can decide on it."
        ),
    )


class QuestionScope(EvalDocumentModel):
    """Which verdicts bear on the aspect's question — read off the merit axes the aspect names for it."""

    aspect: str = Field(min_length=1, description="The aspect whose question this scopes.")
    merit_axes: list[MeritAxis] = Field(
        min_length=1,
        description="The axes the aspect names, ranked by `merit_priority` first and then in the aspect's own order.",
    )
    bar_measure_ids: list[str] = Field(
        default_factory=list,
        description="The adjudicated bars on those axes, in the order of `merit_axes`.",
    )
    unbarred_axes: list[MeritAxis] = Field(
        default_factory=list,
        description=(
            "Axes the aspect names that no adjudicated bar is on, in the order of `merit_axes`. An answer on "
            "one of these rests on the cell measures alone, with no verdict to quote."
        ),
    )


class VerdictOrder(EvalDocumentModel):
    """The order verdicts are read in, as the campaign declared it — never as the writer would choose.

    ``merit_priority`` is the tie-break when no bar picks a winner, and an empty one means the campaign
    stated no preference, which the analysis must not invent. So the ranking is arithmetic over the
    declaration and the bars' own axes, done here, and a bar on an axis the priority does not name is
    listed as unranked rather than placed by guess.
    """

    merit_priority: list[MeritAxis] = Field(
        default_factory=list,
        description="The declared priority, strongest first. Empty = no stated preference.",
    )
    tiers: list[MeritTier] = Field(
        default_factory=list, description="One per axis of `merit_priority`, in that order. Empty when it is."
    )
    unranked_bar_measure_ids: list[str] = Field(
        default_factory=list,
        description=(
            "Adjudicated bars whose axis the priority does not name, or which serve no axis, in "
            "`bar_adjudications` order. Every bar when no priority was stated."
        ),
    )
    question: QuestionScope | None = Field(
        default=None,
        description=(
            "The bars on the axes the aspect's question names, where it asks one naming at least one. None for an "
            "unscoped question, or none asked."
        ),
    )


#: What one comparison in a family came to, read off its ADJUSTED p's. ``equivalent`` = shown inside the
#: measure's declared margin by an equivalence test; ``untested`` = no test could run (fewer than two cases a
#: side), which is neither a separation nor its absence.
ComparisonVerdict = Literal["improved", "regressed", "equivalent", "not_separated", "untested"]

#: The comparison verdicts that separate an arm from the control, or establish it alike: what a corrected comparison
#: settles. Every reader asking whether a comparison settled reads this one set: the writer's view and the report
#: input's trims, the report decision's modes and spine, and a quick result's verdict line. The campaign verdict's
#: line (``report.verdict``) reads only the directional two, improved and regressed, since it names the better arm and
#: an ``equivalent`` verdict names none.
SEPARATED_VERDICTS: frozenset[ComparisonVerdict] = frozenset({"improved", "regressed", "equivalent"})


#: What a family comparison reads: a measure, a judged dimension, or how each trial ended (``trial``), which is
#: neither: it conjoins every check and judged dimension a trial was graded on, so no measure or rubric names it.
ComparisonReading = Literal["measure", "judged", "trial"]

#: The ``trial`` reading's one name: whether a trial passed, read per case as the share of its usable trials that did.
TRIAL_PASS_NAME = PASS_RATE_READING


class ComparedCell(EvalDocumentModel):
    """One side of a family comparison: a cell, and the per-case values its test read."""

    variant_key: str = Field(min_length=1, description="The arm's variant — half of the cell.")
    apparatus_class_id: str = Field(min_length=1, description="The rig — the other half of the cell.")
    n_cases: int = Field(
        ge=0,
        description=(
            "The cases the test read on this side, one per-case mean each: the cases both cells ran when the test "
            "is paired, every case carrying the reading otherwise."
        ),
    )
    mean: float | None = Field(
        default=None,
        description=(
            "Mean of those per-case values — over the cases the test read, which is not the cell's own mean when "
            "`n_left_out` is above 0. None when n_cases is 0."
        ),
    )
    n_left_out: int = Field(
        default=0,
        ge=0,
        description=(
            "Cases this side carried the reading on that the test did not read, because the other side holds no value "
            "on them: a paired test reads only the cases both do. 0 when the test read every case this side has."
        ),
    )
    n_left_unread: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda count: not count,
        description="Of those left out, the cases the other side took a turn on and was not read on, rather than never ran, "
        "lost, or failed on without answering.",
    )
    n_left_failed: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda count: not count,
        description="Of those left out, the cases the other side ran and failed on without answering, on every try it was not "
        "lost on.",
    )
    n_left_waiting: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda count: not count,
        description="Of those left out, the cases both sides hold that wait on an earlier one: a quick comparison reads its "
        "cases in one order, fixed before any answer, up to the first some arm has still to run.",
    )
    n_failed_left_out: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda count: not count,
        description="Where the measure declares no range and the side `delta` favours failed some of the trials it leaves out "
        "(`unread_left_out`): how many of this side's its candidate failed. Nothing bounds what they would have read, so "
        "the comparison claims nothing. 0 everywhere else.",
    )
    n_ran: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda count: not count,
        description="The trials this side ran, stated where a side's `n_failed_left_out` is.",
    )


class PairingCorrelation(EvalDocumentModel):
    """How far the control's and the contrast's per-case results moved together, over the cases a paired test read.

    Pairing on the case helps only as far as the arms' per-case results correlate: the paired difference's
    variance is ``var(control) + var(contrast) − 2·r·sd(control)·sd(contrast)``. Near 1, pairing removed most of
    the between-case spread and bought much power; near 0 it bought nothing; below 0 the paired test is weaker
    than an unpaired one would have been.
    """

    r: float = Field(
        ge=-1.0,
        le=1.0,
        description="Pearson's r between the control's and the contrast's per-case means, over the paired cases.",
    )
    n_cases: int = Field(
        ge=MIN_PAIRS_FOR_CORRELATION,
        description="The paired cases r was computed over: the cases the paired test read.",
    )


class UnknownPasses(EvalDocumentModel):
    """The trials of a contrast that were not read on it, and its values with every one of them at each end of its scale.
    On the pass, one its arm answered whose own pass is unknown: a declared check nothing recorded, or judging the pass
    needs and the judge could not give or was never asked for (one its arm failed has failed the pass). On a check, a
    judged dimension or a score, one it applies to (its case was read on it elsewhere, or the judge was asked and could
    not tell) that holds none of it, one its arm failed included. Each would have read one way or the other and nothing
    says which, so a claim stands only where it holds both ways."""

    control: int = Field(ge=0, description="The control's unread trials.")
    contrast: int = Field(ge=0, description="The arm's.")
    control_ran: int = Field(ge=0, description="The trials the control ran.")
    contrast_ran: int = Field(ge=0, description="The trials the arm ran.")
    paired: bool = Field(description="Whether the two samples are aligned case by case.")
    at_worst: tuple[list[float], list[float]] = Field(
        description="The control's and the arm's per-case values with every unread trial of the control at the reading's "
        "best (passed) and every one of the arm at its worst (failed)."
    )
    at_best: tuple[list[float], list[float]] = Field(
        description="The same with the control's at its worst and the arm's at its best."
    )
    case_trials: tuple[list[int], list[int]] = Field(
        description="The trials each of those values is over, unread ones counted, aligned with them."
    )


class FamilyComparison(EvalDocumentModel):
    """One contrast against the control on one reading, tested and corrected within its family."""

    reading: ComparisonReading = Field(
        description=(
            "Whether `name` is a measure, a judged dimension, or `trial`: how each trial ended, with `name` "
            f"`{TRIAL_PASS_NAME}`, the share of a case's usable trials that passed (the scoreboard's passed of usable, "
            "read per case)."
        )
    )
    name: str = Field(min_length=1, description="The measure or judged dimension compared, as the bundle spells it.")
    higher_is_better: bool = Field(description="Which way is better on this reading — how `verdict` reads `delta`.")
    # Left out of the document while false, so a reading that is not the pass reads as it did.
    whole_pass: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description=(
            "Whether this is the overall pass rate here, case for case: the one check a pass is made of, or, on a quick "
            "comparison, a reading it calls that every trial passed exactly where it did. The row is then the pass rate "
            "under its own name, no `trial` row repeats it, and it decides wherever the pass rate would."
        ),
    )
    control: ComparedCell = Field(description="The control arm's cell under this rig.")
    contrast: ComparedCell = Field(description="The contrast arm's cell under the same rig.")
    delta: float | None = Field(
        default=None,
        description=(
            "contrast mean minus control mean, in the reading's unit, over the cases the test read (each side's "
            "`mean`). None when either side is empty."
        ),
    )
    interval: tuple[float, float] | None = Field(
        default=None,
        description=(
            "The interval on `delta` at `interval_level`: every difference the row's own test (`basis`) does not reject "
            "there, so it excludes zero exactly where `verdict` calls the row better or worse. On a yes/no reading over "
            "the same cases that is the paired sign-flip turned around, whose model is one shift alike on every case; "
            "every other row's is its test's. On a quick comparison it is every difference that no read so far has ruled out, "
            "one read after each case. None when no test ran, when a row can claim nothing (`held_back`), past the last "
            "read planned, and, by the sign-flip, where every case moved by the same amount, `delta`."
        ),
    )
    # Left out of the document when unset, so a comparison no test ran on serializes as it did before the field.
    interval_basis: Literal["t", "bounded", "sign_flip", "direction"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Which method `interval` was drawn by: `sign_flip` = the paired sign-flip turned around; `direction` = a quick "
            "comparison's bet on which way each case falls, turned around and held to the bounded test's; `bounded` = the "
            "bounded test's on the declared range; `t` = the t interval of the test `p_raw` came from. None where "
            "`interval` is."
        ),
    )
    interval_level: float | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The level `interval` is at, where it is not its family's `interval_level`: a row read by the bounded "
            "test, which fixes its level before the campaign's rows are corrected, or a quick comparison's arm on a "
            "yes/no question whose repeats are too uneven for the bet that reads the others."
        ),
    )
    held_back: HeldBack | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Why a row that decides can claim nothing whatever its gap, so its `p_raw` is 1: `repeats` = its two sides "
            "average too different numbers of trials; `unread` = the trials nobody could read turn its gap round, "
            "counted at one end and at the other; `lost` = the trials the setup lost leave it open: they could close it, or one "
            "side lost clearly more than the other; `disagree` = on a quick comparison read as cases are added, the change "
            "over all of them is one an earlier read ruled out; `failed` = the "
            "side it favours failed trials on a measure that declares no range; `unfinished` = a run it reads has "
            "trials to come. It stays in the family all the same. `late` = its version or its aspect came once the "
            "campaign's first comparison could be read, under a plan of looks: its `p_raw` is its own, and it is not in "
            "the family. The last two carry no `p_adjusted`. None on every other row."
        ),
    )
    bounded_interval: tuple[float, float] | None = Field(
        default=None,
        description=(
            "The bounded test's interval on `delta` on the reading's declared range, at its family's `bounded_level`: "
            "valid for every distribution on the range at "
            "every n, where a t interval and the sign-flip's are not. A claim that the contrast is no worse than the "
            "control by more than a margin reads this test, never `interval`. None when no test ran and when the "
            "reading declares no range."
        ),
    )
    case_values: tuple[list[float], list[float]] | None = Field(
        default=None,
        description=(
            "The control's and the contrast's per-case values the bounded test read, aligned case by case when "
            "`test` is `paired`: carried wherever `bounded_interval` is, so a floor's projection can compute "
            "that interval again at more cases. Left out of what the writer is shown. None where `bounded_interval` "
            "is None, and in a bundle before shape 58."
        ),
    )
    # The two below are left out of the document while unset, so a comparison assembled before them reads as it did.
    paired_values: tuple[list[float], list[float]] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The same per-case values, aligned case by case, on a paired comparison where `case_values` holds none (the "
            "reading declares no range, so no bounded test read them): what a report's luck figure is read from. None "
            "where `case_values` holds them, where the arms share too few cases to pair, and where not recorded."
        ),
    )
    case_observations: tuple[list[int], list[int]] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "How many observations of this reading each case's value is the mean of, the control's and the contrast's, "
            "aligned with the values: fewer than the case's trials where only some carried the reading. None where not "
            "recorded."
        ),
    )
    # Left out of the document while unset, so a contrast with no unknown trial reads as it did.
    unknown_passes: UnknownPasses | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The trials that were not read on it, those an arm failed before it could be read included, and the values "
            "with every one of them at each end of its scale. The interval then covers both readings and the one over "
            "the trials read, the p is the largest of theirs (1 where they differ in direction), and a verdict stands "
            "only where it holds in all. None where every trial was read, and on a measure that declares no range, whose "
            "unread trials nothing bounds (`unread_left_out`)."
        ),
    )
    unread_left_out: tuple[int, int] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "On a measure that declares no range, the control's trials and the arm's that it applies to and that were "
            "not read on it: nothing bounds what they would have read, so the comparison is made without them and a page "
            "says how many. Where the side `delta` favours failed some of them (`ComparedCell.n_failed_left_out`) it "
            "claims nothing: the p is 1 and there is no interval. None where every trial was read, and where a range "
            "bounds them (`unknown_passes`)."
        ),
    )
    hedges_g: float | None = Field(
        default=None,
        description=(
            "The standardized effect, Hedges' g (bias-corrected Cohen's d): over the SD of the per-case differences "
            "when paired, the pooled SD when not. None when no test ran, at two paired cases, where no unbiased "
            "estimate exists, and where the values have no spread, where no finite effect size exists."
        ),
    )
    test: Literal["paired", "unpaired"] | None = Field(
        default=None,
        description=(
            "`paired` = over the cases both cells ran; `unpaired` = over each cell's per-case values, when they share "
            "fewer than two cases. `basis` says which test. None when no test ran."
        ),
    )
    pairing_correlation: PairingCorrelation | None = Field(
        default=None,
        description=(
            "Pearson's r between the control's and the contrast's per-case means over the cases the paired test read, "
            "with their count: what pairing bought. None for an unpaired test, when no test ran, below three paired "
            "cases, and where either side has no spread."
        ),
    )
    basis: Literal["t", "bounded", "identical", "sign_flip", "direction"] | None = Field(
        default=None,
        description=(
            "Which test produced `p_raw`: `sign_flip` = how often luck alone would give the gap if the two versions "
            "behaved alike on each case (`luck.luck_p`), on a yes/no reading of a deciding row over the same cases; "
            "`direction` = the same question asked of a quick comparison, read after every case: one over the evidence on "
            "the side it favours (`stats.direction_bet`), where the row was called or, where it was not, now; `t` = a paired t-test, or Welch's t statistic on Hsu's conservative "
            "min(n) − 1 degrees of freedom when unpaired; `bounded` = the bounded test by betting on the reading's "
            "declared range, valid for the mean at every n: on a reading on 0 to 1 whatever its spread, and on any "
            "other range where the values have no spread (every shared case moved by one amount, or each side "
            "constant); `identical` = identical values on both sides, p 1. None when no test ran."
        ),
    )
    p_raw: float | None = Field(
        default=None,
        description=(
            "The test's own two-sided p, before correction: on a deciding row, how often luck alone would give this "
            "row's gap. Kept for audit; never the figure a verdict rests on, and withheld from the analysis writer. "
            "None when no p exists."
        ),
    )
    p_adjusted: float | None = Field(
        default=None,
        description=(
            "The one figure a call rests on. On a campaign's deciding row: `p_raw` over the part of the 5% this read of "
            "the aspect may spend, Holm-adjusted over every deciding row of the campaign, so it says how often luck "
            "alone would give a gap this big somewhere among them, however often it was read. On a quick comparison, "
            "`bet_luck`, or Holm-adjusted within its family on a score whose question leans toward one side. None on a lead, "
            "which is corrected with nothing."
        ),
    )
    equivalence_margin: float | None = Field(
        default=None,
        description=(
            "The measure's margin the equivalence test ran against, in its unit: its declared `materiality_threshold`, "
            "or the margin its runs declared (`margin_source` says which). None when it has none, for a judged "
            "dimension, and for an unpaired test: then no equivalence test ran and the verdict cannot be `equivalent`."
        ),
    )
    margin_source: Literal["measure", "run"] | None = Field(
        default=None,
        description=(
            "Where the measure's margin came from: `measure` = its descriptor's `materiality_threshold`, declared "
            "by the host; `run` = a margin every member run declared at launch on a core rate measure "
            "(`run_margins`). It is the margin `materiality` reads, and `equivalence_margin` when an equivalence "
            "test ran. None when the measure has no margin, and on a judged dimension."
        ),
    )
    equivalence_p_raw: float | None = Field(
        default=None,
        description=(
            "The paired TOST p against ± `equivalence_margin` (the larger one-sided p), before correction. Kept for "
            "audit and withheld from the writer, as `p_raw` is. None when no equivalence test ran."
        ),
    )
    equivalence_untested_reason: str | None = Field(
        default=None,
        description=(
            "Set when the measure declares a margin and no `value_range`: no equivalence test ran, because none "
            "holds its error rate on a mean with no declared range, so this comparison can never read "
            "`equivalent`. The sentence names the remedy: declare value_range. None otherwise, including where no "
            "margin is declared."
        ),
    )
    equivalence_p_adjusted: float | None = Field(
        default=None,
        description=(
            "The TOST p adjusted within the family: what an `equivalent` verdict on a measure with a margin rests on."
        ),
    )
    verdict: ComparisonVerdict = Field(
        description=(
            "improved or regressed when `p_adjusted` is at most the family's alpha and `interval` excludes zero, in the "
            "direction `delta` moved on this reading, whatever the margin; else equivalent when the margin accepted on it "
            "is shown to hold by its own test (the aspect's, on a campaign's pass rate; else the measure's, by "
            "`equivalence_p_adjusted`, at the part of the alpha this look may spend); else "
            "not_separated, which says nothing about whether the arms differ; untested when no test could run. A lead "
            "(`MultipleComparisons.exploratory`) is not_separated whatever its figures: it is called nothing."
        )
    )
    untested_reason: str | None = Field(
        default=None, description="Why no test could run, when `verdict` is untested. None otherwise."
    )
    not_separated_reason: str | None = Field(
        default=None,
        description=(
            "Set when `verdict` is not_separated with no test run: every shared case moved by the same amount (or "
            "each side is constant) on a reading that declares no `value_range`, where no test of the mean can call "
            "the gap, or a value lies outside the declared range; the sentence names the remedy. Set too on a row "
            "`held_back`, past the last read planned, and where `p_adjusted` is at most the family's alpha but "
            "`interval` reaches zero, which withholds the call; the sentence says so. On a lead, that it is one. None "
            "otherwise."
        ),
    )
    # Left out of the document while false.
    within_margin: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description=(
            "On a `regressed` comparison, whether the drop is also shown inside the margin accepted on it, by that "
            "margin's own test: the drop the aspect accepts on its pass rate where it declares one, else the measure's "
            "own margin (`equivalence_p_adjusted`); on a quick comparison's question, the margin it allows on its own "
            "reading (`bounded_interval`). Both hold: it is worse, and by less than was accepted, so it fails no build. "
            "False on every other verdict."
        ),
    )
    materiality: Materiality | None = Field(
        default=None,
        description=(
            "`delta` read against the measure's margin (`margin_source`: its declared materiality threshold, or its "
            "runs' declared margin): `immaterial` when it is smaller than the margin — too small to act on, whatever `verdict` says about its separation — "
            "and `material` otherwise, including when no threshold is declared (a judged dimension declares none). "
            "No finding names a winner on an immaterial delta. None when `delta` is None."
        ),
    )
    mechanism_confounds: list[Confound] = Field(
        default_factory=list,
        description=(
            "What was observed, not set, to differ between the two sides of this contrast: each observed mechanism "
            "that diverged when they ran different candidate models (the covariate, the threshold it crossed and "
            "both models' values), and the served_model confound when one requested model id was answered by more "
            "than one model across the two. It qualifies the contrast and suppresses nothing. Empty when neither "
            "applies."
        ),
    )
    # Every field below is left out of the document when unset, so a comparison assembled before it existed
    # serializes, and is fingerprinted, as it did.
    state: StateOf | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The contrast's state where it is not counted, with its reason; none reads counted.",
    )
    baseline: float | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The control's mean over the cases the test paired: what `delta` is a change from.",
    )
    baseline_n_cases: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The cases that baseline is the mean of.",
    )
    family: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The family the comparison was corrected in, by id.",
    )
    delta_note: Literal["paired_cases", "adjusted"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Why `delta` is not the difference of the two means beside it, where it is not.",
    )
    corrected: Corrected | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The contrast as what its judge was checked against would read it: a check's result, never a second verdict.",
    )
    rescore_share: tuple[float, float] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The share of the contrast's variance that is the judge's re-score noise, low then high.",
    )
    evidence_better: float | None = Field(
        default=None,
        ge=0.0,
        exclude_if=lambda value: value is None,
        description=(
            "Where a bet read the contrast (a quick-path comparison): the graded evidence that the contrast arm is "
            "better, what the bet on its better side holds now (`stats.direction_bet` on a yes/no reading, "
            "`stats.bet_evidence` on a score). Where the arms behave alike, or for a score where their means do, it ever "
            "reaches c at most 1/c of the time. Never a verdict: `verdict` is decided on the family's primary alone, on a "
            "yes/no reading once this has reached 20 for each comparison the family decides. None where no bet read the "
            "contrast."
        ),
    )
    evidence_worse: float | None = Field(
        default=None,
        ge=0.0,
        exclude_if=lambda value: value is None,
        description="The same evidence that the contrast arm is worse. None where no bet read the contrast.",
    )
    decided_at_cases: int | None = Field(
        default=None,
        ge=1,
        exclude_if=lambda value: value is None,
        description=(
            "Where a bet decided the contrast (`verdict` improved or regressed): the count of paired cases, "
            "in the order bet on, at which it first reached the level it was decided at. A decision stands "
            "once made, however the evidence moves after it. None otherwise."
        ),
    )
    decided_evidence: float | None = Field(
        default=None,
        ge=0.0,
        exclude_if=lambda value: value is None,
        description="The evidence on the decided side when it decided, the e-value it had reached then.",
    )
    advice: Literal["switch", "keep"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "On a family's primary the bet read: what to do, beside the proof `verdict`. `switch` once the evidence that "
            "the contrast arm is better (no worse than the margin, on a question with one) has reached the family's "
            "`advice_bar` at some count, in the order bet on, while the arm is still ahead (within the margin) and the "
            "evidence against it has not reached the bar now (`stats.advice_path`; on a yes/no reading asked with no "
            "margin, off the evidence it is decided on: `stats.DirectionBet.advises`); `keep` otherwise. A `verdict` of "
            "`improved` reads `switch`; one of `regressed` reads `keep`, but on a question with a margin, which the "
            "margin's own evidence answers; and a row that can claim nothing (`held_back`) reads `keep` there too. If "
            "the arm is not really better (on a question with a margin: worse by more than the margin; on a yes/no "
            "reading with none: behaves as the control does on each case), it reads "
            "`switch` at most one time in the bar per arm, for all its arms together, however often it is read. None "
            "where no advice is read: a secondary reading, or a contrast no bet read (an engine campaign's)."
        ),
    )

    advised_at_cases: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Where `advice` is `switch` on a question with no margin, the paired cases, in the order bet on, at which the "
            "evidence that the arm is better first reached the family's `advice_bar`. It may have fallen since: "
            "`evidence_better` is what it is now."
        ),
    )
    bet_luck: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        exclude_if=lambda value: value is None,
        description=(
            "Where a bet read the contrast: at most how often luck alone would bring its evidence as far, over every arm "
            "it is read with and every read it may have. One over the strongest evidence it has reached at any read, called "
            "or not, for the way `delta` now points, times the comparisons the family decides; 1 where it points neither "
            "way. `evidence_better` and `evidence_worse` are what it holds now. It is 5% or less exactly where `interval` "
            "leaves zero out, which on what the family decides is where `verdict` calls it. None on a row that can claim nothing (`held_back`), and on a score whose question leans toward one side, "
            "which a page reads by its cases as they stand."
        ),
    )
    bet_luck_read: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        exclude_if=lambda value: value is None,
        description=(
            "Beside `bet_luck`, the same over the trials that were read alone, where some trial went unread on it "
            "(`unknown_passes`): the difference is what those could change."
        ),
    )

    @property
    def failed_left_out(self) -> int:
        """How many failed trials keep it from claiming a direction, both sides' together
        (`ComparedCell.n_failed_left_out`); 0 where none does."""
        return self.control.n_failed_left_out + self.contrast.n_failed_left_out

    @property
    def sample(self) -> tuple[list[float], list[float]] | None:
        """The paired per-case values, wherever this comparison holds them; None where unpaired or not held."""
        if self.paired_values is not None:
            return self.paired_values
        return self.case_values if self.test == "paired" else None


class ComparisonFamily(EvalDocumentModel):
    """The comparisons one aspect is decided on, its part of the campaign's one family; or its leads, corrected with nothing.

    Ten comparisons at α=0.05 find a "difference" by chance more often than not, so the readings an aspect is decided
    on (each contrast against the control, on each of them) are few, are corrected together over every aspect of the
    campaign (:mod:`~threetears.evals.analysis.shown`), and a verdict stands only on the corrected p. Which they are:
    :func:`~threetears.evals.analysis.bundle.deciding.what_decides`. A quick comparison's family is its aspect's alone.
    """

    aspect: str | None = Field(
        min_length=1,
        description=(
            "The aspect whose question this family serves, its leads (`MultipleComparisons.exploratory`) included. "
            "None for the families of an aspect asked no question."
        ),
    )
    merit_axes: list[MeritAxis] = Field(
        default_factory=list,
        description="The axes the aspect's question names. Empty = an unscoped question, or none.",
    )
    correction: Literal["holm", "bonferroni"] = Field(
        default=MULTIPLE_COMPARISON_CORRECTION,
        description=(
            "The family-wise correction applied: `holm`, or `bonferroni` on a quick comparison decided on a yes/no "
            "reading, where every comparison is held to the one bar its page prints, one arm's included. It is `holm` "
            "there too where some arm's repeats are too uneven for the bet that reads the others."
        ),
    )
    alpha: float = Field(
        default=SIGNIFICANCE_ALPHA,
        description=(
            "The family-wise error rate: of campaigns whose versions behave alike, at most this share calls any row "
            "better or worse, over every read whose size was fixed before its data; over extends sized by the planner "
            "from the readings, as far as the simulation of looks shows it (`significance.plan_kept`)."
        ),
    )
    # Left out where the read may spend all of alpha.
    look_alpha: float | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "What this read of the aspect may spend of alpha, on a campaign's family (`significance.read_share`): "
            "alpha / L under a plan of L looks (`AspectDesign.planned_looks`), 0 past the L-th, where nothing is "
            "called; with no plan, alpha / (j(j+1)) at the j-th look. On its leads, the level one look is read at: "
            "alpha / L under a plan. None where that is alpha itself, and on a quick comparison's family."
        ),
    )
    family_size: int = Field(
        ge=0,
        description=(
            "How many comparisons were corrected together: every deciding row of the campaign, over every aspect; on a "
            "quick comparison, the family's own. 0 for an aspect's leads, which are corrected with nothing."
        ),
    )
    n_equivalence_tests: int = Field(
        default=0,
        ge=0,
        description=(
            "Equivalence tests, one per paired comparison on a measure that declares a margin, corrected together "
            "over the aspect, apart from what calls a row better or worse. A comparison's difference is either zero or "
            "at least its margin, never both, so the two tests of one comparison cannot both be wrong."
        ),
    )
    interval_level: float | None = Field(
        default=None,
        description=(
            "The level of each comparison's `interval` that states no `interval_level` of its own. On a campaign's "
            "family it is one minus what this read may spend over the campaign's rows not called (over none, where "
            "every row is), the level at which each row's test calls it exactly where its interval excludes zero: each "
            "interval holds at it alone, never all of them together. On a quick comparison, 1 − alpha / family_size, or "
            "1 − 2 alpha / family_size where its question is decided by a bet that leans toward one side. "
            "A lead's interval is read on its own, at 1 − alpha, or 1 − look_alpha under a plan. None when no "
            "comparison carried a p, and past the last read planned."
        ),
    )
    bounded_level: float | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "On a campaign's family, the level of each comparison's `bounded_interval`, which a claim of no worse than a "
            "margin reads: 1 − what this look may spend of alpha, over the aspect's own deciding rows. On a "
            "quick question decided by a bet that leans to neither side, 1 − 2 alpha / family_size. None on leads and "
            "every other quick comparison, whose `bounded_interval` is at `interval_level`."
        ),
    )
    n_untested: int = Field(ge=0, description="Comparisons in the family that could run no test, so carry no p.")
    comparisons: list[FamilyComparison] = Field(
        default_factory=list,
        description="Ordered by reading, name, rig and contrast variant.",
    )
    disclosure: str = Field(min_length=1, description="The sentence a writer quotes about this family's correction.")
    primary: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "On a quick-path comparison whose question is asked: the one reading the question is decided on, its "
            "first grader's, tested alone at `alpha` (corrected only across its arms), a score with its bet staked toward "
            "the asked direction. Every other comparison in the family is a secondary reading: its estimate, interval and "
            "evidence are shown, its verdict is not_separated and its `p_adjusted` None, and it decides nothing. None "
            "where every comparison is corrected together as one family."
        ),
    )
    lean: Literal["better", "worse"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "With a `primary`: the side the question asks about, which the bet deciding a score is staked nine tenths "
            "toward (a yes/no reading's leans no way, whatever is asked): `better` for a question whether the arm does better, `worse` for one with a margin (a gate: is the "
            "arm no worse). None reads the even hedge: no question asked, or a question, control or margin set after "
            "the first result, where a lean picked after the readings were seen would be a second look."
        ),
    )
    primary_readings: list[str] = Field(
        default_factory=list,
        # Left out of the document while empty, so a family whose design declares none serializes as it did.
        exclude_if=lambda readings: not readings,
        description=(
            "The readings the aspect's design declared its question is decided on (`AspectDesign.primary_readings`), "
            "as it names them: declared before the first result, this family is the contrasts on those alone; not "
            "declared before it, on every reading they could have been picked from (`disclosure` says which). Empty "
            "where none is declared, and the family is the pass rate and the readings on each axis but quality the "
            "question names, or, with no pass rate, every reading on the asked axes."
        ),
    )
    decided_by: Literal["declared", "late", "pass_rate", "asked", "nothing"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "What settled which readings are in this family (`deciding.what_decides`): primary readings `declared` "
            "before the first result; ones declared `late`, so the family is every reading they could have been picked "
            "from; the `pass_rate`, with the readings on each axis but quality the question names; every reading "
            "`asked` about, where the aspect has no pass rate; or `nothing`. None on leads and quick comparisons."
        ),
    )
    advice_bar: float | None = Field(
        default=None,
        gt=1.0,
        exclude_if=lambda value: value is None,
        description=(
            "With a `primary` the bet read: the evidence its advice switches at (`stats.ADVICE_BARS`): 3 where the "
            "switch is easy to undo (the default), 10 where it was declared hard to undo before the results, each "
            "times the arms read against the control. A switch that was declared hard to undo after the results "
            "reads the default, and `disclosure` says so. None where no advice is read."
        ),
    )


#: The measure a cost floor reads per case: the candidate's own spend per reply, the scoreboard's cost per reply.
FLOOR_COST_MEASURE = "production_replicating_cost"

#: The readings a floor reads per case whatever the family compares: the overall pass rate and the cost per reply.
FloorContrastReading = Literal["trial", "measure"]


class FloorContrast(EvalDocumentModel):
    """One arm against the control under one rig, on a reading a floor or an aspect's reading reads per case; with no
    control (a choice), one pair of arms on the overall pass rate, ``control`` then the arm first in variant-key
    order, a position and never a role.

    Carried whatever the aspect's family compares, so a floor on the overall pass rate or the cost per reply, and the
    aspect's pass-rate reading, never depend on which readings a question asked about: each reads its own interval,
    at its own level, from these values. Never tested or corrected here: a floor reads it at the nominal level.
    """

    reading: FloorContrastReading = Field(
        description=f"`trial` (`name` `{TRIAL_PASS_NAME}`: each case's share of usable trials that passed) or `measure`."
    )
    name: str = Field(min_length=1, description="The reading's name: `passed`, or the cost-per-reply measure's key.")
    control: ComparedCell = Field(description="The control arm's cell under this rig.")
    contrast: ComparedCell = Field(description="The other arm's cell under the same rig.")
    test: Literal["paired", "unpaired"] = Field(
        description="Paired over the cases both cells ran when they share at least two, else unpaired."
    )
    case_values: tuple[list[float], list[float]] = Field(
        description=(
            "The control's and the arm's per-case values, in the reading's own units, aligned by case when paired: "
            "what a floor's interval, and an aspect reading's, is computed from."
        )
    )
    case_trials: tuple[list[int], list[int]] | None = Field(
        default=None,
        description=(
            "The control's and the arm's usable trials per case, aligned with `case_values`: each case's depth, "
            "which its share weighs equally whatever it is. Carried on the overall pass rate; None on cost."
        ),
    )
    case_passed: tuple[list[int], list[int]] | None = Field(
        default=None,
        description=(
            "The control's and the arm's usable trials passed per case, aligned with `case_trials`: each case's share "
            "is its passed over its trials. Carried with `case_trials`, None without them."
        ),
    )
    # Left out of the document while unset, so a contrast assembled before it reads as it did.
    case_observations: tuple[list[int], list[int]] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="How many observations each value in `case_values` is the mean of, aligned with it. None where not "
        "recorded.",
    )

    # Left out of the document while unset, so a contrast with no unknown trial reads as it did.
    unknown_passes: UnknownPasses | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "On the overall pass rate, the trials whose pass is unknown and the shares with every one failed or passed: "
            "every interval read from this contrast covers both. None where every trial's pass is known."
        ),
    )

    @model_validator(mode="after")
    def _trials_line_up(self) -> FloorContrast:
        """Refuse trials per case that do not line up with the shares they sit beside.

        :raises ValueError: A side's trials and values differ in length, or a case has no usable trial.
        """
        if self.case_trials is None:
            return self
        values, trials = self.case_values, self.case_trials
        if (len(trials[0]), len(trials[1])) != (len(values[0]), len(values[1])):
            raise ValueError("case_trials must line up with case_values, case for case on each side")
        if any(count < 1 for side in trials for count in side):
            raise ValueError("a case carried in case_trials has at least one usable trial")
        passed = self.case_passed
        if passed is not None and not all(
            len(counts) == len(side) and all(0 <= hit <= of for hit, of in zip(counts, side, strict=True))
            for counts, side in zip(passed, trials, strict=True)
        ):
            raise ValueError("case_passed must line up with case_trials, each case passing at most its trials")
        return self


class DescriptiveContrast(EvalDocumentModel):
    """One arm against the control under one rig on a measure with no better end, held case by case and never tested.

    How often an arm calls a tool is neither good nor bad, so it is in no family and can win or lose nothing; it can
    still be what explains a difference that was tested. So the figures are held here for a reader, apart from every
    family: no verdict, correction, gate, floor or call reads them.
    """

    name: str = Field(min_length=1, description="The measure's key.")
    control: ComparedCell = Field(description="The control arm's cell under this rig.")
    contrast: ComparedCell = Field(description="The other arm's cell under the same rig.")
    test: Literal["paired", "unpaired"] = Field(
        description="How the two samples line up: `paired` over the cases both cells ran when they share at least two."
    )
    case_values: tuple[list[float], list[float]] = Field(
        description="The control's and the arm's per-case values, in the measure's own units, aligned when paired."
    )
    case_observations: tuple[list[int], list[int]] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="How many observations each value is the mean of, aligned with `case_values`. None where not "
        "recorded.",
    )


class ArmCases(EvalDocumentModel):
    """One arm's figures under one rig case by case, on an aspect no control resolved for: held, never tested.

    With no control no family compares the arms, though they ran the same cases. What a reader is told of two arms is
    read from these; no verdict, correction, gate, floor or call reads them.
    """

    variant_key: str = Field(min_length=1, description="The arm.")
    apparatus_class_id: str = Field(min_length=1, description="The rig its results were measured under.")
    cases: list[str] = Field(
        description="The cases it ran, by id, in order: what each list of `values` is aligned with."
    )
    values: dict[Literal["trial", "measure", "judged"], dict[str, list[tuple[float, int] | None]]] = Field(
        description="By kind of reading, then its key: for each case, its value and how many observations that is the mean "
        "of, or None where the case holds none."
    )
    # Left out of the document while empty, so an arm with no unknown trial reads as it did.
    unknown_passes: dict[Literal["trial", "measure", "judged"], dict[str, list[int]]] = Field(
        default_factory=dict,
        exclude_if=lambda value: not value,
        description="By kind of reading, then its key, for each reading some trial of the arm was not read on: for each "
        "case, how many trials the arm ran on it, and the setup did not lose, that the reading holds nothing of (on the "
        "pass, whose pass is unknown). Empty where every trial was read on everything that applies.",
    )
    failed_left_out: dict[Literal["measure", "judged"], dict[str, int]] = Field(
        default_factory=dict,
        exclude_if=lambda value: not value,
        description="By kind of reading, then its key, for each that declares no range: how many of those trials the "
        "candidate failed. Nothing bounds what they would have read, so a gap in the arm's favour claims nothing.",
    )
    ran: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The trials the arm ran, where some arm of the aspect has one that was not read on something.",
    )


class MultipleComparisons(EvalDocumentModel):
    """The aspect's comparisons: the family it is decided on, and every other reading as a lead (:attr:`exploratory`)."""

    families: list[ComparisonFamily] = Field(
        default_factory=list,
        description=(
            "The aspect's one deciding family (`aspect` None where no question asks it), which holds no comparison "
            "where nothing decides the aspect. Empty only with `withheld` set."
        ),
    )
    withheld: str | None = Field(
        default=None,
        description=(
            "Why there is no family at all — no control to compare a contrast against, so no separation between "
            "arms is tested and none may be claimed. None when families exist."
        ),
    )
    # Left out of the document while unset, so a bundle with no lead holds no key for one.
    exploratory: ComparisonFamily | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The aspect's leads: every other reading its question asks about (with none asked, every other reading on a "
            "merit axis), each contrast against the control with its own figures, corrected with nothing and called "
            "nothing. No verdict, gate or call reads one. None where every reading decides, and on a quick comparison, "
            "whose one family holds every reading."
        ),
    )
    # Left out of the document while empty, so a bundle whose measures all have a better end reads as it did.
    descriptive: list[DescriptiveContrast] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description=(
            "Each arm against the control on each measure with no better end, held for a reader and read by no family, "
            "verdict, gate or call. Empty where no measure is one, no control resolved, or the bundle was assembled "
            "before they were compared."
        ),
    )
    # Left out of the document while empty, so a bundle with a control reads as it did.
    arm_cases: list[ArmCases] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description=(
            "Where no control resolved, each arm's figures case by case on every reading a comparison with one would "
            "read, held for a reader and read by no family, verdict, gate or call. Empty where a control resolved, or "
            "the bundle was assembled before they were held."
        ),
    )

    def stated_families(self) -> list[ComparisonFamily]:
        """Every family the bundle states, the decision's (:attr:`families`) and then its leads
        (:attr:`exploratory`).

        For what states, formats or fills in a comparison (the page's number forms, the judge's re-score noise, the
        confound catalog), so a lead reads as a decision contrast is read. Never for what decides: a verdict, gate or
        call reads :attr:`families` alone.

        :return: The families, the decision's first.
        """
        return [*self.families, *([self.exploratory] if self.exploratory is not None else [])]


#: What a criterion is: ``aspect``, the aspect put to the campaign's question; ``control``, the arm every other arm is
#: read against; ``margin``; ``bar``, one of the aspect's absolute bars; ``primary_reading``, one of the readings its
#: question is declared to be decided on; ``pass_rule``, the checks its pass is declared to be made of; ``guardrail``, the margin of one of its judged guardrails; ``floor``, one of
#: its floors.
CriterionKind = Literal["aspect", "control", "margin", "bar", "primary_reading", "pass_rule", "guardrail", "floor"]


class VersionsCounted(EvalDocumentModel):
    """Which versions an aspect counts, where its results alone do not say
    (:mod:`~threetears.evals.analysis.bundle.counted`)."""

    counted: int | None = Field(
        default=None,
        ge=0,
        description=(
            "How many versions the campaign counts here, the control aside: each one it named or ever launched, whether "
            "a result of its is here or not. None on an aspect read without the campaign's others."
        ),
    )
    late: list[str] = Field(
        default_factory=list,
        exclude_if=lambda keys: not keys,
        description=(
            "The variant keys of the versions called nothing here and not counted: under a plan of looks, one named or "
            "launched only once the campaign's first comparison could be read, or every one where the aspect was."
        ),
    )
    unfinished: list[str] = Field(
        default_factory=list,
        exclude_if=lambda keys: not keys,
        description=(
            "The variant keys of the versions, the control among them, with a run here that has trials to come: running, "
            "or stopped with trials no run of the version has run since. Nothing is claimed of a comparison that reads one."
        ),
    )
    called_at_most: float | None = Field(
        default=None,
        gt=0,
        le=1,
        exclude_if=lambda share: share is None,
        description=(
            "The most of campaigns whose versions behave alike that call any difference at all, over every aspect, where "
            "that is more than 5%: comparisons were added after the first results, with no plan of looks. None otherwise."
        ),
    )
    untimed: bool = Field(
        default=False,
        exclude_if=lambda untimed: not untimed,
        description=(
            "Whether when some comparison was added is not recorded, on a campaign with no plan of looks, so that share "
            "is not known."
        ),
    )
    ran_apart: bool = Field(
        default=False,
        exclude_if=lambda apart: not apart,
        description=(
            "Whether some version ran at another time than the one it is compared with, no run of either overlapping one of "
            "the other: anything else that changed in between is part of the difference."
        ),
    )

    def waits_on(self, first: str, second: str) -> tuple[bool, bool]:
        """Whether a run of each of two versions has trials to come."""
        return first in self.unfinished, second in self.unfinished


class LateCriterion(EvalDocumentModel):
    """A criterion the aspect's readings are judged by, set after those readings were visible or carrying no time:
    disclosed, never a demotion.

    Criterion-selection risk is what pre-registration guards against: a margin, floor, bar, control or aspect chosen
    once the readings it judges could be seen may have been chosen with them in view. The readings read as any others
    do, since the operator is trusted to act in good faith; this names the criterion and when, so a reader can judge.
    When the runs ran, or when the campaign was declared, is no part of it: a run whose measurement context is
    unchanged reads exactly like a fresh one.
    """

    # Spelled out rather than through `CriterionKind`, which is this module's shorthand and no public name.
    criterion: Literal["aspect", "control", "margin", "bar", "primary_reading", "pass_rule", "guardrail", "floor"] = (
        Field(
            description=(
                "Which kind of criterion: `aspect` (the aspect put to the campaign's question), `control`, `margin`, "
                "`bar`, `primary_reading` (a reading the question is declared to be decided on), "
                "`pass_rule` (the checks a pass is declared to be made of), `guardrail` (a judged "
                "guardrail's margin) or `floor`."
            )
        )
    )
    name: str | None = Field(
        default=None,
        description=(
            "Which one: a bar's measure, a primary reading as the design names it, a guardrail's dimension, a floor's "
            "key (`Floor.key`). None for the aspect, the control, the margin and the pass rule."
        ),
    )
    # The two below are left out of the document when unset, so a criterion that is no floor serializes as before.
    aspect: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="A floor's aspect (`Floor.aspect`), what its key names first. None for any other criterion.",
    )
    reading: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The reading a floor's clause names (`RateDrop.reading`), as its key spells it. None for a floor reading "
            "every pass rate or none, and for any other criterion."
        ),
    )
    set_at: str | None = Field(
        description=(
            "When it was set (ISO-8601), later than the aspect's first stored result (`first_result_at`). None when "
            "no time that can be ordered is recorded, as for a criterion stored by an older build: whether its "
            "readings were visible then is not known, and nothing guesses."
        )
    )

    @field_validator("set_at")
    @classmethod
    def _an_ordered_time(cls, stamp: str | None) -> str | None:
        """A time is one that can be ordered, an ISO-8601 time with an offset, as :func:`late_criteria` compared it:
        a stamp that cannot be dated is refused here rather than printed raw on a page."""
        if stamp is not None:
            _instant(stamp, "a late criterion's set_at")
        return stamp

    def page_date(self) -> str | None:
        """``set_at`` as a page and the writer word it, ``14 Oct 2026``, in its own offset as every other date on the
        page is; None where it is not recorded."""
        return None if self.set_at is None else _page_date(_instant(self.set_at, "a late criterion"))


def _page_date(instant: datetime) -> str:
    """An instant as a page dates it, in its own offset: ``14 Oct 2026``."""
    return f"{instant.day} {instant:%b %Y}"


class ReadingScope(EvalDocumentModel):
    """Which readings the aspect's question is decided on — and which it reads only exploratorily.

    A reading that decides nothing can still be reported, as a lead: it was not looked for, so a
    pattern in it is the kind a reader finds in any data. Labelled where a question was asked, on the
    readings outside it only; where none was, the whole aspect is exploratory and that is said once
    (``disclosure``), never on every row — a label that fires on every row is one readers learn to skip.
    """

    questions_declared: bool = Field(
        default=False,
        description=(
            "Whether the campaign asks this aspect a question (`asks_a_question`), whenever it was asked: only an "
            "asked question makes a reading confirmatory."
        ),
    )
    late_criteria: list[LateCriterion] = Field(
        default_factory=list,
        description=(
            "Each criterion this aspect's readings are judged by that was set after its first result was stored "
            "(`first_result_at`), or carries no time: the aspect itself and its control where a question asks it, "
            "then its margin and bars, its primary readings where a question asks it, its guardrails' margins where no question does (under one they carry the "
            "aspect's time, which its entry names), and its floors. Every page, listing and page JSON reading this "
            "aspect names each once. It changes no reading. Empty when every criterion came first, or no result with "
            "an orderable time is stored yet."
        ),
    )
    untimed_results: int = Field(
        default=0,
        ge=0,
        description=(
            "How many of the aspect's results carry a `scored_at` that cannot be ordered: left out of "
            "`first_result_at`, so a criterion is read against the results that can be, and the page says that "
            "whether one came after these is not known. 0 when every result's time can be ordered."
        ),
    )
    exploratory_measures: list[str] = Field(
        default_factory=list,
        description=(
            "Measures in `measure_catalog` the aspect's question is not decided on, sorted — exploratory: reportable "
            "as leads, never as a confirmed answer. Empty when no question is asked (see `disclosure`). A "
            "guardrail is never listed: it is held because it was declared one."
        ),
    )
    exploratory_dimensions: list[str] = Field(
        default_factory=list,
        description=(
            "Capability judged dimensions the aspect's question is not decided on, sorted. Empty when no question is "
            "asked."
        ),
    )
    disclosure: str | None = Field(
        default=None,
        description=(
            "Set when the campaign asks this aspect no question: the one sentence saying every finding is "
            "exploratory, and, when the aspect declared no design at all (`declared` null), that its design was "
            "inferred from the runs. None when a question is asked, where the two lists above carry the label."
        ),
    )
    # Left out of the document when unset, so a bundle assembled before the field existed serializes, and is
    # fingerprinted, as it did.
    looks: Looks | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="How often the aspect's test was looked at, against how often it planned to be.",
    )


#: The one sentence an aspect whose campaign asks no question gets, in place of a label on every reading.
NO_QUESTION_EXPLORATORY = (
    "This campaign declares no question, so every finding it supports is exploratory: nothing was asked "
    "before the evidence was read, and a pattern found in it is a lead for a campaign that asks, not an answer."
)

#: The same sentence for an aspect that declared no design at all — an exploratory one, which is a valid one: it has
#: no question either, and the arms its comparisons read were inferred from the runs.
NO_DESIGN_EXPLORATORY = (
    "This campaign declares no design, so it is exploratory and its readings confirm nothing: nothing was asked "
    "before the evidence was read, a pattern found in it is a lead for a campaign that declares one, not an "
    "answer, and the design its comparisons read was inferred from the runs, not declared."
)

#: The sentence an aspect gets when its campaign asks a question that names none of this aspect's merit axes: the
#: question is the campaign's, and this aspect is not asked about.
NO_AXIS_EXPLORATORY = (
    "This campaign's question names no axis this aspect measures, so every finding this aspect supports is "
    "exploratory: nothing here was asked about, and a pattern found in it is a lead, not an answer."
)


#: The first bundle shape that reads one aspect of its campaign: a bundle of an earlier shape holds a declaration this
#: build cannot read, so it is refused rather than half-read.
ASPECT_BUNDLE_SHAPE = 59


#: The first bundle shape whose evidence carries no name (owner ruling, 2026-11-11): every bundle of an earlier shape
#: holds sentences worded with lever ids, its campaign's derived arms labelled with lever names, its trials' checks and
#: its readings' measures named by their reader names, and its declared crossing's cells by their levels' names, that a
#: page now words and names at render time, so none is read, and a stored analysis frozen over one is regenerated once.
_NAMES_LEFT_THE_EVIDENCE: Final[int] = 66

#: Why a bundle frozen before :data:`_NAMES_LEFT_THE_EVIDENCE` is refused, in a reader's words.
_FROZEN_WITH_NAMES = (
    "{what} holds an evidence bundle of shape {shape}, frozen before names left the evidence: it carries arm labels and "
    "sentences worded when it was frozen, and this build (shape {current}) freezes ids and facts only and names every "
    "measure, lever, level and arm when a page is rendered, so it cannot read it"
)


#: The first bundle shape called by the one rule over the whole campaign (owner ruling, 2026-12-24): a bundle of an
#: earlier shape holds verdicts, corrected figures and intervals read within each aspect by another rule, which this
#: build's pages would state as this rule's, so none is read, and a stored analysis frozen over one is regenerated once.
_CALLED_OVER_THE_CAMPAIGN: Final[int] = 67

#: Why a bundle frozen before :data:`_CALLED_OVER_THE_CAMPAIGN` is refused, in a reader's words.
_CALLED_BY_ANOTHER_RULE = (
    "{what} holds an evidence bundle of shape {shape}, whose verdicts were called within each aspect: this build (shape "
    "{current}) calls every comparison a campaign is decided on together, over its aspects and its looks, so it cannot "
    "read them as its own"
)


def refuse_a_bundle_of_another_shape(data: Mapping[str, Any], *, what: str, remedy: str) -> None:
    """Refuse a stored bundle of any shape but this build's, naming what holds it and the remedy.

    A stored read is strict, so a bundle of another shape would otherwise fail on the first field it lacks or the
    first it carries that this shape dropped, in pydantic's words, and fail every read that holds it — a listing of
    analyses among them. It is refused here, before it is read, in the reader's words, so a caller can refuse the one
    document that holds it and read the rest. A bundle is never migrated or read as stored across a shape change: what
    holds one of another shape is regenerated.

    :param data: The stored bundle, as a mapping.
    :param what: What holds it, as a sentence names it (``this analysis``).
    :param remedy: What to do instead: regenerate what holds it, or freeze it again.
    :raises RefusedInput: The bundle's ``schema_version`` is missing, or is not this build's
        (``AnalysisContextBundle.schema_version``'s default); one frozen before :data:`ASPECT_BUNDLE_SHAPE` is refused
        saying it predates a bundle reading one aspect, one frozen before :data:`_NAMES_LEFT_THE_EVIDENCE` saying it
        was frozen with names, one frozen before :data:`_CALLED_OVER_THE_CAMPAIGN` saying its verdicts were called by
        another rule.
    """
    shape = data.get("schema_version")
    current = AnalysisContextBundle.model_fields["schema_version"].default
    if not isinstance(shape, int) or shape < ASPECT_BUNDLE_SHAPE:
        raise RefusedInput(
            f"{what} holds an evidence bundle of shape {shape}, from before a bundle read one aspect of its campaign "
            f"(shape {ASPECT_BUNDLE_SHAPE}), so this build cannot read it",
            remedy=remedy,
        )
    if shape < _NAMES_LEFT_THE_EVIDENCE:
        raise RefusedInput(_FROZEN_WITH_NAMES.format(what=what, shape=shape, current=current), remedy=remedy)
    if shape < _CALLED_OVER_THE_CAMPAIGN:
        raise RefusedInput(_CALLED_BY_ANOTHER_RULE.format(what=what, shape=shape, current=current), remedy=remedy)
    if shape != current:
        raise RefusedInput(
            f"{what} holds an evidence bundle of shape {shape}, and this build reads shape {current} only, so it "
            "cannot read it: a bundle is regenerated across a shape change, never migrated",
            remedy=remedy,
        )


def asks_a_question(declared: AspectDeclaration | None) -> bool:
    """Whether the aspect's campaign asks a question at all, in time or not.

    :param declared: What the campaign declared, as the aspect reads it; None when the aspect declared no design.
    :return: True when a question is declared and its merit axes are stated (``[]`` reads every axis).
    """
    return declared is not None and bool(declared.question.strip()) and declared.design.merit_axes is not None


def late_criteria(declared: AspectDeclaration | None, first_result_at: str | None) -> list[LateCriterion]:
    """Each criterion ``declared`` judges the aspect's readings by that was set after the first of them was stored,
    or carries no time, in the order a page names them: the aspect and its control (where a question asks it), its
    margin, its bars, its primary readings (where a question asks it), what its pass is made of, its guardrails' margins (where no question asks it: under one they carry the aspect's time, which
    its line names), its floors.

    **Disclosed, never enforced** (owner, 2026-10-21 and 2026-10-23): a criterion set once its readings were visible
    reads as one set before them, and this is what lets a reader judge. Each is read on its own time: the aspect's
    (its ``asked_at``, kept from its source when a campaign adopts it, and the time of its bars, its guardrails'
    margins and a margin or floor declared with it), the control's ``named_at``, and a margin's or floor's own where it was added later. It is
    compared with the first stored result of the cells it judges, the aspect's: when the runs ran, or when the
    campaign holding them was declared, never counts, so a campaign adopting runs that are still valid reads as one
    declared before them. A time that cannot be ordered is no recorded time.

    :param declared: What the campaign declared, as the aspect reads it; None when the aspect declared no design.
    :param first_result_at: The earliest ``scored_at`` among the aspect's member results (ISO-8601); None while none
        is stored, when no criterion can have come after its readings.
    :return: The criteria set after the first result or carrying no time; empty when every one came first.
    :raises ValueError: ``first_result_at`` is not an ISO-8601 time with an offset.
    """
    if declared is None or first_result_at is None:
        return []
    visible = _instant(first_result_at, "the aspect's first result")
    asked = declared.asked_at
    timed: list[tuple[CriterionKind, str | None, str | None]] = []
    # A floor's aspect and reading, by its key: carried beside the key so no reader parses them back out of it.
    floor_parts = {
        floor.key: (floor.aspect, floor.clause.reading if isinstance(floor.clause, RateDrop) else None)
        for floor in declared.floors
    }
    # The aspect and its control bear only on what a question confirms and on recommending a candidate, which needs an
    # asked aspect: where none is asked every reading is a lead and the control is kept whenever they were chosen, so
    # they are timed only under a question. An eval's campaign asks none, so one filed once its arms had run (as every
    # eval before #919 was) never reads late for its control. A margin, a bar, a guardrail's margin and a floor each
    # read or warn on the page whatever is asked (a guardrail breached or not yet shown safe opens the first screen),
    # so each is timed always. Under a question a guardrail's margin carries the aspect's own time, which the aspect's
    # line already names, so it is not listed again.
    asked_aspect = asks_a_question(declared)
    if asked_aspect:
        timed.append(("aspect", None, asked))
        if declared.control is not None:
            timed.append(("control", None, declared.control.named_at))
    if declared.margin is not None:
        timed.append(("margin", None, declared.margin_declared_at))
    timed += [("bar", bar.measure_id, asked) for bar in declared.design.bars]
    # A primary reading scopes the question's decision family, so it is timed only under a question: at the aspect's
    # time, as its bars are, where it was declared with them, or at the later time it was set on an adopted aspect.
    if asked_aspect:
        primaries_at = declared.primary_readings_declared_at or asked
        timed += [("primary_reading", reading, primaries_at) for reading in declared.design.primary_readings]
    # What a pass is decides every pass rate the aspect states, asked or not, so it is timed always, once for the rule.
    if declared.design.pass_checks:
        timed.append(("pass_rule", None, declared.pass_checks_declared_at or asked))
    if not asked_aspect:
        timed += [("guardrail", guard.dimension, asked) for guard in declared.design.guardrail_margins]
    timed += [("floor", floor.key, floor.declared_at or asked) for floor in declared.floors]
    late: list[LateCriterion] = []
    for kind, name, stamp in timed:
        instant = _ordered(stamp)
        if instant is None or instant > visible:
            aspect, reading = floor_parts.get(name or "", (None, None)) if kind == "floor" else (None, None)
            late.append(
                LateCriterion(
                    criterion=kind,
                    name=name,
                    aspect=aspect,
                    reading=reading,
                    set_at=stamp if instant is not None else None,
                )
            )
    return late


def _ordered(stamp: str | None) -> datetime | None:
    """``stamp`` as an aware instant; None where it is unrecorded or cannot be ordered against another time."""
    if stamp is None:
        return None
    try:
        return _instant(stamp, "a criterion")
    except ValueError:
        # NOSILENT: a stamp that cannot be ordered dates nothing, so the criterion reads as carrying no time
        return None


def question_axes(declared: AspectDeclaration | None) -> list[MeritAxis] | None:
    """The merit axes the aspect's question asks about, whenever it was asked; None where it is exploratory.

    :param declared: What the campaign declared, as the aspect reads it.
    :return: The axes, ``[]`` for an unscoped question (every axis); None when no question is asked.
    """
    if declared is None or not asks_a_question(declared):
        return None
    return list(declared.design.merit_axes or [])


def _instant(stamp: str, what: str) -> datetime:
    """``stamp`` as an aware instant, refused by name when it is not one."""
    try:
        instant = datetime.fromisoformat(stamp)
    except ValueError as unreadable:
        raise ValueError(f"{what} is stamped {stamp!r}, which is not an ISO-8601 time") from unreadable
    if instant.tzinfo is None:
        raise ValueError(f"{what} is stamped {stamp!r}, with no offset, so it cannot be ordered against another time")
    return instant


def exploratory_disclosure(declared: AspectDeclaration | None) -> str | None:
    """The one sentence saying a whole aspect is exploratory, or None when an asked question confirms it.

    One derivation for the bundle's ``reading_scope`` and the report built from a stored analysis, so the two
    cannot word it differently. An aspect with no design (``declared is None``) is exploratory by definition — that
    is derived here, never stored as a flag of its own — and says so as such; one whose campaign asks no question
    gets the no-question line; and one whose campaign asks a question naming no axis of this aspect (its
    ``merit_axes`` None) the no-axis line. When anything was set is no part of it (:func:`late_criteria`).

    :param declared: What the campaign declared, as the aspect reads it, or None when it declared no design.
    :return: The disclosure, or None when a question is asked.
    """
    if declared is None:
        return NO_DESIGN_EXPLORATORY
    if asks_a_question(declared):
        return None
    return NO_AXIS_EXPLORATORY if declared.question.strip() else NO_QUESTION_EXPLORATORY


class ArmExclusions(EvalDocumentModel):
    """How many of one arm's trials were left out of its measures, and why: the per-arm count by cause.

    One per cell (the arm, under one rig), over every member result the cell holds. A trial is excluded for one
    cause (:func:`~threetears.evals.kernel.result_condition.trial_exclusion`): ``infra`` (the harness faulted it),
    ``truncated`` (a judge reply ran out of room at the cap it was sent, and was not re-bought),
    ``judge_cannot_tell`` (the judge could not score a capability dimension, which leaves the trial out of pass^k
    and the composite only) or ``pass_unread`` (a check the aspect declares its pass is made of was not read on it,
    which leaves it out of the pass only). A candidate's failure is not an exclusion: it fails, and is counted.
    """

    variant_key: str = Field(min_length=1, description="The arm's variant — its key into variant_index.")
    apparatus_class_id: str = Field(min_length=1, description="The rig it was measured under.")
    n_trials: int = Field(ge=0, description="Member results in the cell, excluded or not.")
    n_usable: int = Field(ge=0, description="Of those, the ones no cause excluded: n_trials less every count below.")
    by_cause: dict[ExclusionCause, int] = Field(
        default_factory=dict,
        description="Excluded trials per cause, only the causes that excluded one; empty when none was excluded.",
    )
    truncated_sent_caps: list[int] = Field(
        default_factory=list,
        description=(
            "The output caps (`max_tokens`) the cut-off judge calls of the `truncated` trials were sent, distinct and "
            "sorted, as each call's completion reported them. Empty when no trial was truncated, or none reported "
            "what it was sent (`truncated_cap_unreported`)."
        ),
    )
    truncated_cap_unreported: bool = Field(
        default=False,
        description=(
            "Whether a cut-off judge call of a `truncated` trial did not report what it was sent, so its cap is "
            "unknown: said as 'cap unreported', never filled from the run's asked settings."
        ),
    )

    @model_validator(mode="after")
    def _counts_add_up(self) -> ArmExclusions:
        """Refuse counts that do not add up to the trials."""
        if self.n_usable + sum(self.by_cause.values()) != self.n_trials:
            raise ValueError(
                f"arm {self.variant_key!r}: {self.n_usable} usable and {sum(self.by_cause.values())} excluded trials "
                f"are not its {self.n_trials}"
            )
        return self


class DifferentialExclusion(EvalDocumentModel):
    """One arm losing more than the threshold share of its trials to one cause: the differential-exclusion flag.

    The rigor flag a report shows before any comparison of the arm: past the threshold the arms are no longer read
    over comparable trials, because the lost ones were lost for a reason that may differ by arm. A flag, not a
    test: whether the shares differ beyond chance is not asked here.
    """

    variant_key: str = Field(min_length=1, description="The arm whose trials one cause took.")
    apparatus_class_id: str = Field(min_length=1, description="The rig it was measured under.")
    cause: ExclusionCause = Field(description="The cause.")
    n_excluded: int = Field(ge=1, description="The arm's trials that cause excluded.")
    n_trials: int = Field(ge=1, description="The arm's trials.")
    share: float = Field(gt=0.0, le=1.0, description="n_excluded / n_trials.")
    threshold: float = Field(description="The share it is above: DIFFERENTIAL_EXCLUSION_SHARE.")
    other_arms: dict[str, float] = Field(
        default_factory=dict,
        description=(
            "Every other arm under the same rig, by variant key: the share of ITS trials the same cause excluded "
            "(0.0 when it excluded none), so a reader sees whether the loss is the arm's or the whole campaign's."
        ),
    )


#: Why a trial was lost, as :data:`~threetears.evals.kernel.result_condition.ExclusionCause` names it: ``infra`` (the
#: harness faulted it), ``judge_cannot_tell`` (the judge said it could not score a dimension the trial needs),
#: ``truncated`` (the judge's reply was cut off at its output cap), ``pass_unread`` (a check the aspect declares
#: its pass is made of, and that applies to its case, was not read on it). A string rather than the kernel's
#: ``Literal`` so a cause a newer build names reads as itself rather than failing the bundle.
LossCause = str

#: Why a trial failed: the candidate's own failure (:data:`~threetears.evals.kernel.result_condition.CandidateFailureCause`:
#: ``model_failed``, ``code_raised``, ``turn_budget``, ``output_cap``), a check it failed (``check``: a goal check, or a
#: pass/fail scorer), or a judged dimension scored under the bar (``judged``).
FailCause = Literal["model_failed", "code_raised", "turn_budget", "output_cap", "check", "judged"]

#: How a trial ended: passed, failed (the candidate's failure, counted against it) or lost (the test setup failed,
#: and it counts for nothing).
TrialState = Literal["passed", "failed", "lost"]


class TrialCheck(EvalDocumentModel):
    """A check a trial failed: its measure, and the expression it evaluates.

    In the bundle, by id: ``name`` is the check's measure key (``MetricDescriptor.name``), never what a reader calls it,
    so renaming a measure moves nothing here; a page names it when it is rendered (a goal check by its declared name, any
    other by the catalog's reader name), and the page's own trial block carries that name.
    """

    name: str = Field(
        min_length=1,
        description=(
            "The check: in a bundle, its measure's key; on a page's trial block, the name the page prints for it."
        ),
    )
    expression: str = Field(min_length=1, description="What it evaluates, as written.")


class TrialJudgement(EvalDocumentModel):
    """What the judge said of one dimension on one trial."""

    dim: str = Field(
        min_length=1,
        description=(
            "The judged dimension: in a bundle, by its id (`RubricDim.name`, `__outcome__`); on a page's trial block, "
            "by the name the page prints for it (a reserved axis by its word, `outcome`)."
        ),
    )
    criterion: str | None = Field(
        default=None, description="The rubric criterion the judge was asked; None when the template is not to hand."
    )
    score: int | None = Field(default=None, description="The score, on the dimension's scale; None for can't tell.")
    scale: str = Field(min_length=1, description="`ordinal` (1 to 5) or `pass_fail` (1 pass, 0 fail).")
    reason: str = Field(description="The judge's reasoning, or why it could not tell; capped.")


#: The fields of a trial row that say only how a page names its case: the label its author gave it, or the one read off
#: its stratum and first input where it was given none. A bundle carries it on every trial and leaves it out of its
#: fingerprint, so naming or renaming a test case stales no analysis and moves no reporter case: the case is held by its
#: ``case_id`` (owner ruling, 2026-11-11: names are presentation, never evidence).
_TRIAL_PRESENTATION_FIELDS: Final[frozenset[str]] = frozenset({"case_label"})


class TrialRow(EvalDocumentModel):
    """One trial — one case run once on one arm — and how it ended, with what a reader needs to see why."""

    trial_id: str = Field(min_length=1, description="The trial, as the report numbers it (`T1`, `T2`, ...).")
    case_id: str = Field(min_length=1, description="The test case.")
    case_label: str = Field(
        min_length=1,
        description=(
            "The case as a reader names it: the name its author gave it (`double-charge`); else its stratum, then "
            "the first 80 characters of the first input its first trial's transcript recorded, else its id. "
            "Presentation only (`_TRIAL_PRESENTATION_FIELDS`): no part of the bundle's fingerprint, which holds the "
            "case by `case_id`, so renaming a case stales no analysis and a page built from a stored analysis prints "
            "the label it was frozen with."
        ),
    )
    case_place: int | None = Field(
        default=None,
        ge=1,
        description=(
            "The case's place from 1: where it first stands in the member runs' frozen case lists "
            "(`EvalRun.test_case_ids`), chained in the bundle's run order. Where every run holds one list, its line "
            "in that list; where they differ (`AnalysisContextBundle.case_lists_differ`), the order the campaign "
            "first launched its cases in, which no one run's list need hold. A page numbers a case it names by no "
            "label by this. None in a bundle assembled before it was carried, or for a case no member run's list "
            "holds; a page then numbers every case by its place among the cases it holds, and says so."
        ),
    )
    stratum: str | None = Field(default=None, description="The case's stratum; None when it declares none.")
    arm: str = Field(min_length=1, description="The arm's variant key.")
    repeat: int = Field(ge=1, description="Which repeat of the case this is.")
    state: TrialState = Field(description="passed, failed or lost.")
    cause: str | None = Field(
        default=None,
        description="Why it failed (`FailCause`) or was lost (`LossCause`); None for a passed trial.",
    )
    failed_checks: list[TrialCheck] = Field(
        default_factory=list, description="Each check it failed, of those the aspect's pass holds."
    )
    # Left out while empty, so a row of an aspect declaring no pass checks is the row it was.
    outside_checks: list[TrialCheck] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description=(
            "Each check it failed that the aspect's declared pass leaves out (`AspectDesign.pass_checks`): none of "
            "them failed the trial."
        ),
    )
    judged: dict[str, int] = Field(
        default_factory=dict, description="Each judged dimension's score, by its id (`RubricDim.name`, `__outcome__`)."
    )
    judge: list[TrialJudgement] = Field(
        default_factory=list, description="What the judge said, dimension by dimension."
    )
    first_input: str = Field(default="", description="What the case asked, as the judge was shown it; capped.")
    excerpt: str = Field(
        default="",
        description=(
            "The tail of what the judge was handed, at most the cap, led by `[… N characters earlier]` when cut; "
            "empty when nothing was rendered for a judge."
        ),
    )
    error_words: str | None = Field(
        default=None, description="The recorded error, as the run wrote it, for a lost or failed trial; capped."
    )
    result_id: str = Field(min_length=1, description="The stored result, for `result_get`.")


class CaseOutcomes(EvalDocumentModel):
    """How every trial of one case ended, on every arm: what a page's per-case readings are made of where the bundle
    holds a row for only some of the trials. States and causes alone, so thousands of trials stay a few hundred
    kilobytes."""

    case_id: str = Field(min_length=1, description="The test case.")
    label: str | None = Field(
        default=None,
        exclude_if=lambda label: label is None,
        description=(
            "The case's label, as its trials' rows carry it (`TrialRow.case_label`). None where only what the case "
            "asked could label it and no trial of it is held, so none was read; a page then numbers it."
        ),
    )
    place: int | None = Field(
        default=None,
        ge=1,
        exclude_if=lambda place: place is None,
        description="The case's place from 1 in the member runs' case lists (`TrialRow.case_place`).",
    )
    stratum: str | None = Field(
        default=None,
        exclude_if=lambda stratum: stratum is None,
        description="The case's stratum; None when it declares none.",
    )
    arms: list[list[tuple[TrialState, str | None]]] = Field(
        description=(
            "Each arm's trials of the case, in the order of `scoreboard`, each trial's state and its cause (None for "
            "a passed one), repeat by repeat; an empty list for an arm that did not run it."
        ),
    )


class RoleUnanswered(EvalDocumentModel):
    """One role's unanswered calls over one arm's trials, summed off its usage rows (``RoleUsage.unanswered_*``).

    Beside the arm's cost, never inside it: the cost, and ``calls`` here, count the answered calls. Summed from what
    each row counted, a row that counted nothing adding nothing, so a sum some trials did not count is "at least this
    many", and ``results_uncounted`` says how many trials those were.

    Provisional: shaped by the first host that counted unanswered calls, and kept or removed by whether a second host's
    adoption uses it (``docs/adopting-a-host.md``, "Provisional mechanisms").
    """

    role: str = Field(min_length=1, description="The usage role whose calls these are.")
    retried: int | None = Field(
        ge=0,
        description="Calls a forced tool choice was refused on and that were answered unforced in the same call, summed; "
        "None = no row of the role counted them.",
    )
    lost: int | None = Field(
        ge=0, description="Calls sent and never answered, summed; None = no row of the role counted them."
    )
    reasons: dict[str, int] | None = Field(
        default=None, description="The calls each host reason word accounts for, summed; None = no row counted any."
    )
    calls: int | None = Field(
        ge=0,
        description=(
            "The answered calls of the rows that counted their unanswered ones (their `call_count`): with the counts, "
            "every call those rows sent. None = some such row did not count its calls."
        ),
    )
    share: float | None = Field(
        ge=0.0,
        le=1.0,
        description=(
            "The unanswered calls (retried and lost) as a share of every call the counting rows sent (answered and "
            "unanswered). None where `calls` is, where a counting row counted only one of the two kinds (not counted, "
            "never zero), or where nothing was sent."
        ),
    )
    results_uncounted: int = Field(
        ge=0,
        description=(
            "The arm's trials with a row in this role that counted no unanswered call: absent from the sums, not zero, "
            "so a nonzero value reads the sums as 'at least this many'."
        ),
    )

    @field_validator("reasons")
    @classmethod
    def _the_most_calls_first(cls, reasons: dict[str, int] | None) -> dict[str, int] | None:
        """Each reason the most calls first, then by word: put back on every read, since a store keeps no mapping's
        key order."""
        return None if reasons is None else dict(sorted(reasons.items(), key=lambda item: (-item[1], item[0])))


class NegativeValues(EvalDocumentModel):
    """Results of one arm that recorded a negative value on one measure declared non-negative.

    A measure declared ``nonnegative`` draws its intervals no lower than zero, so a value below zero can only come
    from a host bug and the clamp would hide it. The count says how many results did, so a page can name the bug and
    say what the clamp did, and the ids say which results to look at.
    """

    measure: str = Field(min_length=1, description="The measure's key.")
    variant_key: str = Field(min_length=1, description="The arm.")
    n_results: int = Field(ge=1, description="Results of the arm with a value below zero on the measure.")
    result_ids: list[str] = Field(
        description=f"The first of them, by id, at most {NEGATIVE_VALUE_IDS_SHOWN}; `n_results` is the whole count."
    )

    def sentence(self, measure_name: str, arm_name: str) -> str:
        """The one line a page and a report input state it in.

        :param measure_name: What the page calls the measure.
        :param arm_name: What the page calls the arm.
        :return: The line, naming the measure and the arm, how many results and what the page did with them.
        """
        what = (
            "1 result recorded a negative value"
            if self.n_results == 1
            else (f"{self.n_results} results recorded a negative value")
        )
        return (
            f"{measure_name}, {arm_name}: {what} on a measure declared non-negative (a host bug); "
            f"{'it is' if self.n_results == 1 else 'they are'} drawn at 0."
        )


class ArmPricing(EvalDocumentModel):
    """How one arm's cost was priced, read off the usage rows of the roles its production cost counts.

    Beside the arm's cost, so a page says where the cost comes from (the price source, the provider that served the
    model's calls) and how much of it was priced: ``priced_calls`` under ``calls`` is a cost over part of the arm's
    calls, never the whole.

    **A model's providers are its model rows' alone.** ``providers`` reads the token-metered rows (every role but
    ``external``), so it names who served the model and never a tool the model called: a web-search API metered as an
    ``external`` row is in ``tool_providers``, and its spend stays in the cost, its calls in ``calls``, as before.

    **A provider is what a reply named, never a guess.** A model row names the upstream its replies named
    (``RoleUsage.served_provider``); a row that named none is not recorded. Empty ``providers`` is every model row not
    recorded, and ``providers_in_part`` is some of them not recorded beside rows that named one.
    """

    sources: list[str] = Field(default_factory=list, description="Each price source a priced row names, sorted.")
    providers: list[str] = Field(
        default_factory=list,
        description="Each provider a model row (every role but external) names as serving its calls (the upstream its "
        "replies named, else the provider its host named), sorted; empty where none does: not recorded.",
    )
    # Left out of the document while False, so an arm whose rows all named a provider, or none did, reads as before.
    providers_in_part: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="Some model row named no provider beside rows that named one: `providers` names who served part "
        "of the calls, and the rest are not recorded.",
    )
    # Left out of the document while empty, so an arm whose rows named no tool provider reads as it did before.
    tool_providers: list[str] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description="Each provider an external row names (a tool the model called, such as a web-search API), "
        "sorted: tool spend the cost counts, never a provider of the model.",
    )
    calls: int | None = Field(
        default=None, ge=0, description="The calls the rows counted; None = some row did not count its calls."
    )
    priced_calls: int | None = Field(
        default=None,
        ge=0,
        description="Those of them on a row that observed a price; None = some row did not count its calls.",
    )


class CostSourceSpend(EvalDocumentModel):
    """What one source of an arm's production cost spent, over the replies the arm's cost per reply reads."""

    usd: float | None = Field(
        description=(
            "Its dollars per reply, over every one of those replies: one it made no call in counts nothing. None where "
            "it made calls and no price was observed for any of them: not known, never zero."
        )
    )
    unpriced: int = Field(
        default=0,
        ge=0,
        description="Replies in which it made a call no price was observed for. Above 0, `usd` is at least this much.",
    )


class ArmCostSources(EvalDocumentModel):
    """What an arm's production cost per reply is made of, so a page can say why one arm costs more than another.

    The three parts are means over the same replies `ArmScoreboard.reply_cost_usd` is the mean over, so they sum to it.
    """

    replies: int = Field(ge=1, description="The replies the parts, and the cost per reply, are means over.")
    candidate: CostSourceSpend = Field(description="The arm's own model calls (the judge under test's, for a judge).")
    inner_agent: CostSourceSpend = Field(description="The calls of the models its tools ran.")
    external: CostSourceSpend = Field(description="The metered tools it called, such as a web search.")
    by_case: dict[str, tuple[float, float, float]] = Field(
        description="Each case's dollars per reply by source, in the three's order, by case id: the independent draws a "
        "contrast of a source is read on. A call nobody priced counts nothing here, as in the source's own figure."
    )

    @property
    def total(self) -> float:
        """The parts' sum: the arm's cost per reply."""
        return math.fsum(part.usd or 0.0 for part in (self.candidate, self.inner_agent, self.external))


class EveryCheckCount(EvalDocumentModel):
    """An arm's pass count with every check held, beside the count its aspect's declared pass gives."""

    passed: int = Field(ge=0, description="Trials that held every check they were graded on.")
    usable: int = Field(
        ge=0,
        description=(
            "Trials every check decided. It can be under `ArmScoreboard.usable`: a judge that could not tell on a "
            "check the declared pass leaves out decides nothing here."
        ),
    )


class OutsideCheckCount(EvalDocumentModel):
    """How often an arm held one check its aspect's declared pass leaves out."""

    name: str = Field(min_length=1, description="The check's measure key, or the judged dimension's name.")
    passed: int = Field(ge=0, description="Trials that held it: a judged dimension's, at the bar a pass would ask.")
    graded: int = Field(ge=1, description="Trials it graded.")


class UnreadPassCheck(EvalDocumentModel):
    """How far an arm was read on one check its aspect's declared pass is made of, where not on every trial."""

    read: int = Field(ge=0, description="Of `trials`, those it was read on.")
    trials: int = Field(
        ge=0,
        description=(
            "Trials the candidate answered on the cases the check applies to: those any arm was read on it. 0 = none."
        ),
    )
    cases: int = Field(ge=0, description="The arm's cases it applies to.")


class ArmScoreboard(EvalDocumentModel):
    """One arm's census: how many trials it ran, lost, could use, passed and failed, and what it cost."""

    variant_key: str = Field(min_length=1, description="The arm.")
    ran: int = Field(ge=0, description="Trials run.")
    lost: dict[str, int] = Field(
        default_factory=dict, description="Trials lost, counted neither passed nor failed, by cause (`LossCause`)."
    )
    usable: int = Field(ge=0, description="Trials not lost: `ran` less every lost one.")
    passed: int = Field(ge=0, description="Usable trials that passed.")
    failed: dict[str, int] = Field(default_factory=dict, description="Usable trials that failed, by cause.")
    # Left out while unset, so an arm of an aspect declaring no pass checks is the document, and the evidence, it was.
    held_every_check: EveryCheckCount | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The count with every check held, where the aspect declares the checks its pass is made of "
            "(`AspectDesign.pass_checks`). None = none declared, and `passed` is that count."
        ),
    )
    # Left out while empty, for the same reason.
    outside_checks: list[OutsideCheckCount] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description=(
            "Each check the arm's trials were graded on that the aspect's declared pass leaves out, by name, with how "
            "many held it. A guardrail is read in `guardrails`, never here. Empty = no pass checks declared, or none "
            "left out."
        ),
    )
    # Left out while empty, for the same reason.
    unread_pass_checks: dict[str, UnreadPassCheck] = Field(
        default_factory=dict,
        exclude_if=lambda value: not value,
        description=(
            "Each check the aspect declares its pass is made of that was not read on every trial the arm's candidate "
            "answered: how many it was read on, of those on the cases it applies to. By measure key, or by judged "
            "dimension. Empty = none, or no pass checks declared."
        ),
    )
    cases: int = Field(ge=0, description="Distinct cases run.")
    usable_cases: int = Field(ge=0, description="Distinct cases with at least one usable trial.")
    no_criterion: int = Field(
        default=0,
        ge=0,
        description="Passed trials that carried no pass criterion (no check, scorer or judge): nothing could fail them.",
    )
    test_cost_usd: float | None = Field(
        default=None, description="What this arm's trials cost, every role; None when no result was priced."
    )
    n_cost_unpriced: int = Field(default=0, ge=0, description="Trials whose spend went unpriced, so not in the cost.")
    reply_cost_usd: float | None = Field(
        default=None,
        description="The candidate's spend per trial that took a turn — what the model costs per reply; None unmeasured.",
    )
    depth: Depth | None = Field(
        default=None,
        description=(
            "How deep the arm was measured over every rig: its usable cases and trials, and its usable trials per "
            "case, fewest, median and most. None with no usable trial."
        ),
    )
    # Left out of the document while empty, so an arm no row counted unanswered calls for is censused, and
    # fingerprinted, as one was before the field existed.
    unanswered: list[RoleUnanswered] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description=(
            "Each role's unanswered calls over the arm's trials, in the order the roles are known, for every role a "
            "usage row counted them in. Empty = no row counted any: not counted, never none."
        ),
    )
    # Left out of the document while unset, so an arm assembled before the field existed reads as it did; and left out
    # of the fingerprint whether set or not (_NOT_ARM_EVIDENCE, owner ruling 2026-10-28), so two bundles over the same
    # runs priced differently share one.
    pricing: ArmPricing | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "How the arm's production cost was priced: its price sources, serving providers and priced calls. None = "
            "no row of a production role was recorded."
        ),
    )
    # Left out of the document while unset, so an arm assembled before the field existed reads as not held.
    cost_sources: ArmCostSources | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "What `reply_cost_usd` is made of, by who spent it. None = not held: no reply was priced, or the bundle was "
            "assembled before the split was read; never that a source spent nothing."
        ),
    )

    @field_validator("lost", "failed")
    @classmethod
    def _the_most_trials_first(cls, causes: dict[str, int]) -> dict[str, int]:
        """Each cause the most trials first, then by name: the order the census reads, put back on every read.

        The order is held only by the mapping's keys, and a store keeps no mapping's key order (a ``jsonb`` column
        holds its keys shortest first), so a census read back from a stored analysis would otherwise hand the planner
        and the page its causes in the store's order.
        """
        return dict(sorted(causes.items(), key=lambda item: (-item[1], item[0])))

    @model_validator(mode="after")
    def _the_census_adds_up(self) -> ArmScoreboard:
        """Refuse a census whose parts do not sum to its whole.

        :raises ValueError: lost and usable do not make ran, or passed and failed do not make usable.
        """
        lost = sum(self.lost.values())
        if lost + self.usable != self.ran:
            raise ValueError(f"arm {self.variant_key}: {lost} lost + {self.usable} usable != {self.ran} ran")
        if self.passed + sum(self.failed.values()) != self.usable:
            raise ValueError(
                f"arm {self.variant_key}: {self.passed} passed + {sum(self.failed.values())} failed != {self.usable} usable"
            )
        return self

    @model_validator(mode="after")
    def _the_sources_make_the_cost(self) -> ArmScoreboard:
        """Refuse a cost split that is not of the cost beside it.

        :raises ValueError: The sources do not sum to the cost per reply, or there is no cost for them to sum to.
        """
        if self.cost_sources is None:
            return self
        total = self.cost_sources.total
        if self.reply_cost_usd is None or not math.isclose(total, self.reply_cost_usd, rel_tol=1e-9, abs_tol=1e-15):
            raise ValueError(
                f"arm {self.variant_key}: cost sources sum to {total}, not {self.reply_cost_usd} per reply"
            )
        return self


class LeverFacts(EvalDocumentModel):
    """What a page needs to say what an arm was set to on one lever, beyond the level it is joined on."""

    unset_means: str | None = Field(
        default=None,
        exclude_if=lambda words: words is None,
        description="What applies where a run leaves the lever unset, as its host declares it "
        "(`Sweepable.unset_means`): `the subject's own directives`. None = the host declares nothing.",
    )
    knob: str | None = Field(
        default=None,
        exclude_if=lambda lever: lever is None,
        description="For a resolved surface, the fixed lever written into it (`Sweepable.resolves_into`): the two are one "
        "change under two ids, so a page says it once. None = the lever is no knob's surface.",
    )
    texts: dict[str, str] = Field(
        default_factory=dict,
        exclude_if=lambda texts: not texts,
        description="The whole text of each level the arms differ on whose display is cut short, by the level's content "
        "hash: a string as it was set, anything else as its canonical JSON. One longer than `LEVEL_TEXT_CHARS` characters is "
        "cut there and ends on `…`. A cut level absent here is not held whole.",
    )


class AnalysisContextBundle(EvalDocumentModel):
    """The closed context bundle a generation prompt runs over.

    An in-memory intermediate — deliberately **not** a stored eval doc_type; only
    its :meth:`fingerprint` persists (on ``EvalAnalysis.generation.bundle_fingerprint``).
    It carries exactly these components: campaign keys, per-run summaries, the
    comparison + frontier lenses, a descriptive telemetry rollup, a per-lever
    coverage map, the campaign's derived design, and the subject's prior insights.
    Subject/task-agnostic: levers and findings are data; nothing branches on
    subject kind.

    **Three fields answer questions the per-lever lenses structurally cannot.** ``design``
    says which runs were meant to be read together — without it a comparison has to infer a
    structure, and inferring factorial over a star design pools cells that share no lever.
    ``apparatus_confounds`` says whether the rig held still at all, which has an answer even
    when the campaign compared nothing and every lever-attached list is therefore empty.
    ``incomplete_runs`` says which members did not finish, because they are pooled like any
    other and nothing else marks a truncated arm as truncated.

    **How much of its matrix a run delivered is a separate question from how it ended**, and
    three fields carry it because a status cannot answer it. A run that reaches the end of its
    matrix loop stamps ``completed`` however many cells actually produced a stored measurement,
    so ``incomplete_runs`` alone would pool a run that measured 11 of 15 exactly like a full arm.
    ``short_runs`` names the ones that came up short, whatever their status; and
    ``completeness_unknown_run_ids`` names the ones that cannot say, because a run carrying no
    completeness record has not finished, or had its record's write refused, rather than having
    delivered everything — absence is not zero, and reporting unknown as complete re-commits the
    error one layer down.
    """

    # The bundle's shape version. A `v3:` fingerprint is over the evidence (`evidence`) and reads neither this number
    # nor any field below, so a shape change moves none. What follows is the history of the version 2 pre-image, which
    # is frozen at shape 66 (`_V2_FIELDS`): a field added since is not in it, and an additive, optional field needs no
    # bump. Under version 2 it reached `fingerprint()`, so it was bumped whenever a fingerprinted
    # field is added, renamed or removed — and whenever a PACKAGE change moves a fingerprinted VALUE
    # over unchanged evidence: a core dimension joining the apparatus partition, a new ordering, a
    # different rendering of what the writer is shown. Otherwise a re-assembled bundle that only
    # changed shape reads as evidence that moved, which is the one thing this number separates. A
    # HOST editing its own declarations is not a reason to bump it, and a host has no way to: that
    # move is carried by `host_declarations_digest`, derived from the declarations themselves. An
    # A/B set spanning a bump must be read as spanning it. 53 is the first public release's bundle
    # shape (from `v0.67.0-evaladopt.25`); the shapes before it were pre-release: 50 plus
    # `RealizedDesign.earlier_control` and `FrontierPoint.earlier_control` at 51, then the earlier control's
    # disclosure saying a marginal row counts its cells at 52. 53: `judge_sent_settings` and `simulator_sent_settings` join the apparatus partition, a judge
    # change level and every judge-identity row carry the settings a judge was sent with, and
    # `request_settings_disclosure` is fingerprinted. 54: `exclusions` (each arm's excluded trials by cause, a cut-off
    # judge reply counted as `truncated` with the cap it was sent) and `differential_exclusions`; a question declared
    # after the campaign's first run no longer makes it confirmatory (then `reading_scope.post_hoc_questions`, now
    # `question_post_hoc`; `question_declared`), which moves the families, the reading scope and the verdict order over unchanged runs; and
    # the trials and their census — `scoreboard` (each arm's ran, lost, usable, passed and failed), `trials` (one row
    # per trial, capped) and `trials_omitted`, `case_sets`, `design_frozen_at` and each run summary's
    # `judge_shares_candidate_model` — added; `package_version` is carried and left out of the fingerprint. 55: each
    # family comparison's `bounded_interval` (the interval a non-inferiority claim reads), and the overall pass rate
    # compared as a `trial` reading in the family of each question whose decision rule reads it, which moves that
    # family's size and adjusted p's over unchanged runs. 56: a declared question's decision rule is typed
    # (then `declared_design.questions[].decision`, now the aspect's floors; `RateDrop` and `CostLower` clauses) where a rule was parsed from its
    # words; a question whose words state a rule and that declares none typed reads no rule, so the pass rate leaves
    # its family. 57: `unexercised_factors`; a lever read off what ran that fewer than two results exercised leaves the
    # lever levels, the aliasing read, the factor pairs, the divergences and the coverage map over unchanged runs.
    # 58: that rule counts the ARMS that observed the lever, not the results, so a lever one arm observed in any number
    # of results is unexercised too (`UnexercisedFactor.results` is no longer capped at 1), and a run that never
    # observed a recovered lever is unknown in the coverage map, not a level of its own.
    # Also 58: each family comparison's `case_values`, the per-case values its bounded interval read, which a decision
    # rule's projection computes that interval again from at more cases.
    # 59: a bundle reads ONE aspect of its campaign: `aspect` (its label) joins the keys, and `declared` (the aspect's
    # declaration: the campaign's one question, its control, the aspect's margin, design and floors) replaces
    # `declared_design`. The family is keyed by the aspect (`ComparisonFamily.aspect`, None for the exploratory one),
    # the overall pass rate joins it when the question was asked before the first run and the aspect declares a
    # margin, the reading scope says whether the question came after the first run (`question_post_hoc`), the verdict
    # order scopes the one question (`verdict_order.question`), and `floor_contrasts` carries the overall pass rate's
    # and the cost per reply's per-case values whatever the family compares, which the floors read.
    # 60: a question asked after the aspect's first run is read as one asked before it (owner, 2026-10-21: disclosed,
    # not enforced), so it builds its family, scopes the reading scope and the verdict order, and confirms its
    # readings over unchanged runs; `reading_scope.question_post_hoc` is replaced by `reading_scope.question_after_runs`
    # (both times), which every page and listing says.
    # 61: `reading_scope.question_after_runs` is replaced by `reading_scope.late_criteria`, each criterion (the aspect,
    # its control, margin, bars and floors) set after the aspect's first stored result or carrying no time; when the
    # runs began no longer counts, and `declared.question_declared_at` is gone. Time apart is no confound either (owner,
    # 2026-10-23): `measurement_window_disclosure` is gone, and `launch_disclosure` says only that a launch's arms
    # co-loaded their providers, never that runs started apart or arms ran one after another.
    # 62: the case set leaves the pass^k cell, which is read at this build's identity version and splits on the
    # model that answered and the template revision (`IDENTITY_VERSION` 25), a run silent on either being a cell of its
    # own; a frontier point's pass^k reads its headline cell alone and lists every cell with its own reading and
    # reason (`pass_hat_k_cells`), so pass^k and its curve move over unchanged runs; a comparison set's case-set fingerprint digests the run's frozen case ids
    # and is never None.
    # 63: the spend ceiling (`max_cost_usd`) is no dimension of the rig (`Sweepable.no_rig_coordinate`): runs that
    # differ only in the cap they were given are one apparatus class and so one cell, and no confound list, coverage
    # row, divergence or factor-aliasing read names a cap difference, so every apparatus class id, cell and fingerprint
    # moves over unchanged runs (`CELL_MODEL_VERSION` 14). The host declarations digest reads whether each sweepable is
    # a dimension of the rig.
    # 64: depth is stated, nothing read changes: each arm's `scoreboard[].depth` (usable cases, trials, and trials per
    # case fewest, median and most), each overall pass-rate floor contrast's `case_trials` and `case_passed` beside its shares, and each
    # frontier point's delivered `depth`, `n_cases_short_of_k`, common-depth reading (`common_pass_hat_k`,
    # `n_common_cases`, `n_cases_left_out`) and each subject's `common_depth`, `shares_no_case` and `unmeasured_for`; a point's opt-in
    # `model_pass_hat_k` (`basis: "model"`), None unless the host asks for it.
    # 65: a rate's family contrast (the overall pass rate, a check's, a goal check's or accuracy's rate, a pass/fail
    # judged dimension) is drawn on its bounded interval, so its `interval` is its `bounded_interval` and its verdict
    # needs that interval to exclude zero (owner ruling, 2026-10-31); its p's are the t test's still, so no adjusted p
    # moves, but a rate's interval and verdict move over unchanged runs. Each corrected comparison names the method
    # its interval was drawn by (`interval_basis`), and a rate whose adjusted p clears alpha while its bounded interval
    # reaches zero says so (`not_separated_reason`). A late floor names its aspect and reading
    # (`reading_scope.late_criteria[].aspect`, `.reading`).
    # 66: names leave the evidence (owner ruling, 2026-11-11: names are presentation, never evidence). The bundle holds
    # ids and structured facts only, and every name is applied when a page is rendered: `aliased_factors[].sentence`
    # and `factor_pairs.completeness` are gone, a page wording each group and the pair scan from their facts with every
    # factor by its reader name, and a campaign bundle's derived arm is labelled by its levers' ids read as words, a
    # page printing it with their stored names. A trial's failed check holds its measure's key and each judged
    # dimension its id (`trials[].failed_checks[].name`, `trials[].judge[].dim`, `trials[].judged`), a declared
    # crossing's cell each level's content hash (`declared_crossing.cells[].levels`), and a campaign bundle's readings
    # hold each measure by its key alone (`readings.measures[].name` is gone) and each bar's decision for its reason
    # (`readings.bars[].reason` became `.decision`), a page naming each when it is rendered. Nothing read moves, but no
    # bundle of an earlier shape is read as stored: every stored analysis is regenerated once
    # (`_NAMES_LEFT_THE_EVIDENCE`).
    # Unmoved by declared names: `short_name`, `goal_check_names`, `stratum_names` and `lever_names` are written only when declared and
    # are no part of the fingerprint, and neither is a declared axis's `reader_name` (`AXIS_PRESENTATION_FIELDS`), a
    # catalogued measure's `reader_name` and `reader_prose` (`MEASURE_PRESENTATION_FIELDS`), any level's `display`
    # in the variant index, the coverage or the declared design (`LEVEL_PRESENTATION_FIELDS`), nor a trial's
    # `case_label` (`_TRIAL_PRESENTATION_FIELDS`): a bundle naming nothing is this shape byte for byte, and naming or
    # renaming a measure, a lever, a level or a test case moves no fingerprint.
    # Unmoved by what a page says of a level: `lever_facts` and `unreported_names` are additive and optional, top-level
    # fields outside `_V2_FIELDS`, written only where they hold something.
    # Unmoved by the run apparatus and the unanswered calls: each run summary's `apparatus` and each arm's
    # `scoreboard[].unanswered` are written only when the run recorded one or a usage row counted them, so a bundle over
    # runs that recorded neither is this shape byte for byte and its fingerprint stays put. A run recording either moves
    # its bundle's fingerprint, as any evidence the bundle reads does. So does a run's host disclosure
    # (`apparatus.run_disclosure`), written only when its host disclosed one.
    # Unmoved by pricing: each arm's `scoreboard[].pricing` (its price sources, providers and priced calls) is written
    # only when a production usage row was recorded, and is no part of the fingerprint whether written or not (owner
    # ruling, 2026-10-28), so a bundle over unchanged runs fingerprints as it did.
    # Unmoved by cost sources: each arm's `scoreboard[].cost_sources` is additive and optional, a split of a cost the
    # bundle already states, and no part of a version 2 pre-image (`_ADDED_SINCE_V2`).
    # Unmoved by case places: each trial's `case_place` (#1209) is additive and optional, read off the member runs'
    # frozen case lists, which the evidence already holds, and no part of a version 2 pre-image (`_ADDED_SINCE_V2`).
    # Nor is `case_lists_differ`, written only when those lists differ, a top-level field outside `_V2_FIELDS`.
    # Unmoved by every trial's outcome: `case_outcomes` (#1226) is written only when `trials` leaves some out, a
    # top-level field outside `_V2_FIELDS`. Nor by the trials' order (#1243): a version 2 pre-image is read with its
    # trials in the order version 2 listed them (`_with_v2_trials`).
    # Unmoved by primary readings: `multiple_comparisons.exploratory`, a family's `primary_readings` and a late
    # criterion of kind `primary_reading` are written only where the aspect's design declares primary readings, so a
    # bundle whose design declares none is this shape byte for byte and its fingerprint stays put.
    # Unmoved by a declared pass: an arm's `held_every_check` and `unread_pass_checks`, a trial's `outside_checks` and a
    # late criterion of kind `pass_rule` are written only where the aspect's design declares its pass checks.
    # Unmoved by unread trials: a comparison's and a floor contrast's `unknown_passes`, an arm's cases' `unknown_passes`
    # and a frontier point's, a comparison's `unread_left_out`, a compared cell's `n_left_unread` and `n_left_failed`, and
    # a bar verdict's and a guardrail cell's `n_unread` and `n_unread_left_out` are written only where some trial was not
    # read on something that applies to it, and are no part of a version 2 pre-image (`_ADDED_SINCE_V2`). So are what
    # they say of the trials a candidate failed (`n_failed_left_out`, `failed_left_out`, `n_ran`). Where one is,
    # the figures moved with it, and the fingerprint does too.
    # Unmoved by cases that wait: a compared cell's `n_left_waiting` is written only on a quick comparison with a case still
    # to run, whose figures moved with it, and is no part of a version 2 pre-image (`_ADDED_SINCE_V2`).
    schema_version: int = Field(
        default=67, ge=1, description="Bundle-shape version, for future evolution + fingerprint clarity."
    )

    # --- Campaign keys ---
    campaign_id: str = Field(description="The campaign this bundle summarises.")
    subject_id: str = Field(description="The analysed subject's stable id.")
    subject_kind: str = Field(
        default="",
        description=(
            "Discriminator; data, never a code branch. Carried through from the campaign, and "
            "blank when the campaign declared no kind — never defaulted to the host's usual kind."
        ),
    )
    behavior: str = Field(description="The campaign's behavior under test, e.g. 'extraction'.")
    aspect: str = Field(
        min_length=1,
        description=(
            "The label of the campaign's aspect this bundle reads: one template's runs, its design and its floors. "
            "A campaign of several aspects is read one bundle per aspect."
        ),
    )
    short_name: str | None = Field(
        default=None,
        exclude_if=lambda name: name is None,
        description=(
            "What a page prints for this aspect in place of its label, as the campaign declares it. None = the label is "
            "printed whole. Presentation only: written only when declared and no part of the bundle's fingerprint, so "
            "naming an aspect leaves every analysis of it reproducing."
        ),
    )
    definition: str | None = Field(
        default=None,
        exclude_if=lambda said: said is None,
        description=(
            "What the aspect's eval says it tests, in its author's words: its template's intent, then its description "
            "(`EvalTemplate.intent`, `.description`), whatever its kind. A report's writer says from it what the aspect "
            "tests. None where the template no longer resolves. No part of the bundle's fingerprint."
        ),
    )
    goal_check_names: dict[str, str] = Field(
        default_factory=dict,
        exclude_if=lambda names: not names,
        description=(
            "What a page prints for a goal check, by its expression, as the member runs' templates declare it "
            "(`EvalTemplate.goal_check_names`). A check absent here is named by what it tests (`Refund amount check`, "
            "`named_checks`), its expression in the page's glossary. Presentation "
            "only: written only when a name is declared and no part of the bundle's fingerprint, and never in "
            "`measure_catalog`, whose names every reading is read under."
        ),
    )
    stratum_names: dict[str, str] = Field(
        default_factory=dict,
        exclude_if=lambda names: not names,
        description=(
            "What a page prints for a stratum, by the stratum id a case declares, as the member runs' templates declare "
            "it (`EvalTemplate.stratum_names`). A stratum absent here is printed as its id. Presentation only: written "
            "only when a name is declared and no part of the bundle's fingerprint."
        ),
    )
    lever_names: dict[str, str] = Field(
        default_factory=dict,
        exclude_if=lambda names: not names,
        description=(
            "What every page calls each lever this bundle names, by its id, by one rule across the campaign: the name "
            "the first of the campaign's declared axes to name it stores (`SweptAxis.reader_name`, in aspect order), "
            "else the one the host declares for it (`Sweepable.reader_name`, a kind field's title, an open family's "
            "member name), so every aspect of a campaign names a lever alike. The one source an arm name computed from "
            "levers, a derived arm's label, a setting, a factor, the lockstep and factor-pair sentences, the "
            "production check and a lever-effect row read, when a page is rendered. A lever absent here has no declaration at all "
            "and is printed as its id read as words. Presentation only: written only when a lever is named and no part "
            "of the bundle's fingerprint, so renaming a lever stales no analysis."
        ),
    )
    lever_facts: dict[str, LeverFacts] = Field(
        default_factory=dict,
        exclude_if=lambda facts: not facts,
        description=(
            "What a page says of a lever's levels that their displays cannot, by lever id: what an unset level leaves in "
            "place, the knob a resolved surface was written from, and each cut level's whole text. A lever absent here "
            "has none of the three. Presentation only: the levels themselves are joined on their content hashes, so this "
            "is written only where it holds something and is no part of the bundle's fingerprint. A bundle assembled "
            "before the field holds none, and a page then says a cut level's text is not held."
        ),
    )
    unreported_names: dict[str, str] = Field(
        default_factory=dict,
        exclude_if=lambda names: not names,
        description=(
            "What a reader calls each measure the results carry and the bundle does not compare "
            "(`telemetry.measures.unreported_observations`), by its key, as its registry declares it; those measures are "
            "in no catalogue. A measure absent here is named by its key in words. Presentation only, and no part of the "
            "bundle's fingerprint."
        ),
    )
    template_id: str | None = Field(default=None, description="Referenced eval_template (the Behavior), or None.")
    scope_id: str = Field(
        description=(
            "Storage scope the member runs were loaded from. The engine assigns it no meaning — nothing "
            "branches on it and no lens reads it — but it is a field like any other, so its VALUE is in "
            "`fingerprint()`'s pre-image."
        )
    )
    run_ids: list[str] = Field(default_factory=list, description="Resolved member-run ids (sorted).")
    unresolved_run_ids: list[str] = Field(
        default_factory=list,
        description="Campaign run_ids not found in this scope — an honest gap, not dropped silently.",
    )
    archived_run_ids: list[str] = Field(
        default_factory=list,
        description=(
            "Member runs an operator archived, held out of every lens below. Reported separately from "
            "unresolved_run_ids because the two absences mean opposite things: unresolved is a lookup "
            "that failed, archived is a curation that succeeded, and pooling them would make a "
            "deliberate exclusion read as a missing-data problem."
        ),
    )
    model_versions: dict[str, str] = Field(
        default_factory=dict, description="Distinct models by role (candidate/judge/simulator)."
    )
    window: CampaignWindow | None = Field(
        default=None, description="Derived [start, end] from member-run created_at, or None."
    )

    # --- Computed lenses + derived views ---
    run_summaries: list[RunSummary] = Field(default_factory=list, description="Per-run digests (run_id order).")
    comparison: ComparisonSetsResult = Field(description="reporting.compute_comparison_sets over the member runs.")
    frontier: FrontierResult = Field(
        description="reporting.compute_frontier — empty (no subjects) when the data can't seat a ranking yet."
    )
    frontier_bar_withheld: str | None = Field(
        default=None,
        description=(
            "Set when the frontier lens was given no bar: the campaign's effective bar (declared, else registered) "
            "is passed to it only when one names `pass_hat_k`, the measure it ranks on, and `frontier.bar` is then "
            "set and each point's `bar_decision` names the variants below it. Otherwise its verdict is withheld "
            "and each subject's `n_cleared_bar` is a default of 0 rather than a count of arms that failed "
            "anything — quoting it as one reports a comparison nobody made. The sentence ends with why: which bars "
            "exist and on what measure, or why the one on pass^k could not be passed. The bars this campaign is "
            "held to are adjudicated in `bar_adjudications`."
        ),
    )
    telemetry: TelemetryRollup = Field(description="Campaign-wide descriptive telemetry.")
    coverage: list[LeverCoverageInput] = Field(
        default_factory=list, description="Per-lever structural coverage map (the analysis's spine)."
    )
    scope_divergences: list[ScopeDivergence] = Field(
        default_factory=list,
        description=(
            "Lever changes where the whole-run measure moved by a different amount than the isolating measure, the "
            "difference itself tested and Holm-corrected within the lever — each one is a finding. An empty list "
            "claims no agreement: a pair whose test did not separate is not_separated, and one that could not be "
            "tested is counted in divergences_untested."
        ),
    )
    whole_swings: list[WholeSwing] = Field(
        default_factory=list,
        description=(
            "Where each diverging whole-run movement went: one entry per lever, level pair and whole-run measure "
            "among `scope_divergences`, naming the component that carried it. Stated once here rather than on each "
            "divergence, because one whole diverges from several parts."
        ),
    )
    divergences_omitted: int = Field(
        default=0,
        ge=0,
        description="Gated divergences beyond the reporting cap, dropped weakest-first. Stated so a short list is not read as a complete one.",
    )
    divergences_tested: int = Field(
        default=0,
        ge=0,
        description="Whole-and-part pairs across every lever whose divergence test carried a p, published or not.",
    )
    divergences_untested: int = Field(
        default=0,
        ge=0,
        description=(
            "Whole-and-part pairs whose divergence could not be tested: fewer than two cases carrying both measures "
            "on a side, or a remainder (whole minus part) that moved by the same amount on every case where the two "
            "measures do not both declare value_range, so no test of the mean can call it; declare value_range on "
            "both for the bounded test to read it. Nothing is known of them."
        ),
    )
    declared: AspectDeclaration | None = Field(
        default=None,
        description=(
            "What the campaign SET OUT to do, as this aspect reads it: the campaign's one question and when it was "
            "asked, its control arm, and the aspect's margin, design and floors. It is the denominator every "
            "completeness claim needs: 'the answer addressed every declared axis' is uncheckable without it, and "
            "inferring the declaration from `design` below would make coverage a description of whatever ran. None "
            "means the aspect declared nothing — an exploratory one, as `reading_scope.disclosure` says — which is a "
            "different fact from declaring nothing to sweep. Carried as declared, its `control` included: which arm "
            "that control is among these cells is `design.control_arm`, decided once, and every reading here that "
            "names the control reads that."
        ),
    )
    design: RealizedDesign = Field(
        default_factory=RealizedDesign,
        description=(
            "What kind of experiment this is, inferred from the runs — never a declaration, and never to be "
            "called declared: the run carrying the declared control, each cell's moved levers, and "
            "whether the design is one-factor-at-a-time. Read it before any comparison: it says which "
            "runs were meant to be read together, which a curated bag of run ids cannot. What the campaign "
            "declared is `declared`; where that is null, this is the only design there is, and it is "
            "inferred from the runs."
        ),
    )
    incomplete_runs: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Run id → status, for every resolved member run that did not reach 'completed'. Those runs "
            "ARE pooled into every lens here — unlike an archived run, nothing curated them out — so a "
            "cancelled or budget-stopped run contributes however many cases it got through, as though "
            "it were a full arm. Empty means every run reached a 'completed' status — NOT that every "
            "run delivered its whole matrix, which is what short_runs answers."
        ),
    )
    short_runs: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Run id → the disclosure sentence for every resolved member run that delivered fewer cells "
            "than it promised, whatever status it ended on. A run that reaches the end of its matrix "
            "loop stamps 'completed' however many of its cells produced a stored, non-infra-excluded "
            "measurement, so a degraded run is invisible to incomplete_runs and is pooled into every "
            "lens here as though it were a full arm — its pass^k resting on a denominator its siblings "
            "do not share. The sentence is the same one every run-level surface renders."
        ),
    )

    @field_validator("incomplete_runs", "short_runs")
    @classmethod
    def _in_run_order(cls, by_run: dict[str, str], info: ValidationInfo) -> dict[str, str]:
        """The runs in the order assembly read them, ``run_summaries``' order, on assembly and on every read.

        The order is held only by the mapping's keys, and a store keeps no mapping's key order (a ``jsonb`` column
        holds its keys shortest first), so it is put back from the list the runs were summarized in, which a store
        keeps: a bundle read back renders its runs as the live one did. A run no summary names keeps its place after
        them.
        """
        summaries: list[RunSummary] = info.data.get("run_summaries") or []
        place = {summary.run_id: index for index, summary in enumerate(summaries)}
        return dict(sorted(by_run.items(), key=lambda item: place.get(item[0], len(place))))

    completeness_unknown_run_ids: list[str] = Field(
        default_factory=list,
        description=(
            "Resolved member runs carrying no completeness record, so whether they came up short is "
            "unknown rather than answered. A record is written on every terminal run, so absence means "
            "every attempt to write it was refused, or the run has not reached a terminal state yet — campaign membership carries no status guard, so a campaign "
            "analysed mid-sweep puts a still-running member here. Reported separately "
            "from short_runs because absence is not zero: treating these as complete would state as "
            "fact the very thing that was not recorded."
        ),
    )
    short_cells: list[ShortCell] = Field(
        default_factory=list,
        description=(
            "Every cell holding fewer repetitions than the declaration's `intended_repetitions`, ordered by "
            "(variant_key, apparatus_class_id), each with the sentence to quote. A per-cell shortfall, which "
            "`short_runs` cannot see: every run can deliver its whole matrix and an arm still hold fewer "
            "repetitions than the design set out to buy. Counted by each cell's least-repeated case. Empty when "
            "every cell met the intention — and empty too when the declaration states none, which makes a "
            "shortfall undetectable rather than zero (`declared.design.intended_repetitions` is null then)."
        ),
    )
    cost_unmeasured_cells: list[CellCoordinate] = Field(
        default_factory=list,
        description=(
            "Every cell where no turn the candidate took observed spend — no usage row in its cost roles carried "
            "dollars — ordered by (variant_key, apparatus_class_id). Each result there stores a `cost_usd` of 0 "
            "that is the sum of nothing, not a measured $0, so the cell carries no `cost_usd` reading: nothing "
            "charts it or tests it against the control. A cell with a measured $0 (a row carrying 0 dollars) is "
            "not listed. A result whose spend went unpriced is not listed either: its cost is unknown, which "
            "`cost_usd` null already says. Nor is a cell where no result took a turn, which `all_failed_cells` lists."
        ),
    )
    cost_unmeasured: str | None = Field(
        default=None,
        description=(
            "The sentence to quote about `cost_unmeasured_cells` — that cost was not measured there, and why a $0 "
            "would mean nothing. None when every cell observed spend somewhere."
        ),
    )
    all_failed_cells: list[CellCoordinate] = Field(
        default_factory=list,
        description=(
            "Every cell where no result the harness did not fault took a turn — the candidate's model refused or "
            "errored on every call — ordered by (variant_key, apparatus_class_id). The cell carries no cost or "
            "latency reading: a refused call's round trip and its spend describe no turn, and read as one they "
            "made a refusing arm the fastest and cheapest. Its failures still count against it in every rate, bar "
            "and judged score. Not 'unmeasured': the arm was measured, and every result failed. A cell whose "
            "every result failed but whose turns ran (its budget ended them) is not listed: it has their cost and "
            "latency, and `n_candidate_failed` says they all failed."
        ),
    )
    all_failed: str | None = Field(
        default=None,
        description=(
            "The sentence to quote about `all_failed_cells` — that every result there failed, so there is no cost "
            "or latency to read. None when every cell delivered a result."
        ),
    )
    latency_contended_cells: list[CellCoordinate] = Field(
        default_factory=list,
        description=(
            "Every cell holding a result whose latency was read while other cells or runs executed beside it "
            "(`execution_mode` `concurrent`: its launch did not declare latency under test, or another run "
            "executed beside it), ordered by (variant_key, apparatus_class_id). That latency is left out of every "
            "reading in this bundle — the cell measures, the contrasts and their Holm family, the bars, the "
            "frontier's latency axis, the mechanism and scope lenses — so a cell's latency, where it has one, is "
            "read only from its results measured serially. Every other measure of those results stands."
        ),
    )
    latency_contended: str | None = Field(
        default=None,
        description=(
            "The sentence to quote about `latency_contended_cells` — that latency read under concurrency is not "
            "compared, and how much was left out. None when every latency the campaign holds was read serially, "
            "or it holds none."
        ),
    )
    held_fixed_reading: HeldFixedReading = Field(
        default_factory=HeldFixedReading,
        description=(
            "What the campaign declared held fixed beside the provenance every resolved run recorded, compared value for value, "
            "with the sentence to quote when they disagree, when runs mix commissioned and witnessed apparatus "
            "with nothing declared, or when the stimulus was declared uncontrolled. Commissioned and witnessed "
            "observations never share a cell, so a mixed campaign has separate cells for them."
        ),
    )
    judge_agreement: JudgeAgreement = Field(
        default_factory=JudgeAgreement,
        description=(
            "How the judge's scores agreed with people's calibration ratings of the same results, per judged "
            "dimension, judge model and judge config: n, distinct results, exact agreement, Cohen's kappa and, on 1-5 "
            "dimensions, quadratic-weighted kappa, each pooled over people by result — over every resolved member run's results. A dimension absent here is uncalibrated: "
            "nobody rated it, so an absolute claim about it rests on the judge alone. Ratings that could not be "
            "paired with a judge score are listed with why."
        ),
    )
    unit_judge_agreement: JudgeAgreement | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "How each unit dimension's judge agreed with people on the units they labelled (`unit_rating`), read as "
            "`judge_agreement` is: `n` counts units, `results` the distinct results they are of. Apart from "
            "`judge_agreement`, which reads whole results alone. None (left out): nobody labelled a unit."
        ),
    )
    judge_self_agreement: JudgeSelfAgreement = Field(
        default_factory=JudgeSelfAgreement,
        description=(
            "How the judge's repeated scores agreed with its own first scores of the same evidence, per judged "
            "dimension, judge model and judge config, read exactly as `judge_agreement` is (n, distinct results, "
            'exact agreement, kappa, weighted kappa, a "can\'t tell" repeat counted as a disagreement) — over every '
            "resolved member run's results. Empty when nothing was repeated: the judge's "
            "consistency is then unmeasured. Repeats that could not be paired are listed with why."
        ),
    )
    claim_checks: list[ClaimCheckReading] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description=(
            "Each claim criterion's judge check: the latest closed claim read over this campaign of a criterion whose "
            "definition its grades were made under, as the read kept it at its close. A criterion with no such read "
            "is absent, its judge uncalibrated. Left out while empty."
        ),
    )
    judge_evidence_tiers: list[JudgeEvidenceTier] = Field(
        default_factory=list,
        description=(
            "The evidence tier of each judge's readings on each judged dimension — a judge being a served model "
            "and a judge config — decided by code from `judge_agreement` and `judge_self_agreement`, each criterion on "
            "confidence bounds for its agreement and never the point estimate: `calibrated` (the one-sided 95% lower "
            "bound on agreement with "
            f"people at or above {format_number(CALIBRATION_MIN_AGREEMENT)}, over at least {CALIBRATION_MIN_RESULTS} "
            "distinct results), `separation` (that bound on agreement with its own repeats at or above "
            f"{format_number(SEPARATION_MIN_AGREEMENT)}, over at least {SEPARATION_MIN_RESULTS} distinct results), "
            "`incidental` (both upper bounds below their bars), or `undetermined` (not shown either way: too few "
            "results, or bounds across a bar). Each entry carries both criteria, their bounds, and how many more "
            "results each needs to be decided (`results_needed`). Every "
            "judged reading in `judged_measures` and `cell_measures` carries the tier of the judges behind it; a "
            "finding citing one stands on it. An entry carrying `from_profile` took its tier and criteria from a "
            "stored judge profile — this campaign's own evidence decided no tier, and a judge campaign's measurement "
            "of this very judge and criterion decided one: say so when citing it, with when and on how many frozen "
            "cases the profile was measured, never as this campaign's own measurement. An entry carrying "
            "`consulted_profile` is undetermined, and a stored profile of its judge was read and decided nothing "
            "either: say both."
        ),
    )
    inter_judge_agreement: InterJudgeAgreement = Field(
        default_factory=InterJudgeAgreement,
        description=(
            "How a second judge's scores of the member runs' stored evidence agreed with their judge's, per judged "
            "dimension, first judge and second judge: n, distinct results, exact agreement, and kappa "
            "(quadratic-weighted on 1-5, unweighted on pass/fail) with its confidence bounds — read exactly as "
            "`judge_agreement` is. An undefined kappa says why, never 0. Empty when no second judge was asked. Each "
            "judged dimension's rows are also on its `judged_measures` entry."
        ),
    )
    judge_drift: JudgeDrift = Field(
        default_factory=JudgeDrift,
        description=(
            "How far each judged dimension's scores moved when a second judge re-scored the member runs' stored "
            "evidence: the movement over cases, its interval at 1 − α/m over the dimensions, and separated (exactly when "
            "that interval excludes 0) / not separated / untested. It detects movement between two judges, never which judge is right."
        ),
    )
    judge_change: JudgeChange = Field(
        default_factory=JudgeChange,
        description=(
            "Each judge the judged member runs were scored by (model pin, configs, temperature), the runs and arms "
            "under each, and the drift readings that span a change. When there is more than one, quote `sentence`: a "
            "judged difference between arms judged differently may be the judge's, and where `drift_links` is empty "
            "nothing measured how much."
        ),
    )
    goal_check_proofs: list[GoalCheckProofReading] = Field(
        default_factory=list,
        description=(
            "Per goal check the member runs graded: whether it was shown, at launch, to tell its outcomes apart "
            "(`proven`), or not (`unproven`: no control, or a proof recorded under an earlier rule (`stale`); "
            "`refuted`: a control it does not beat, or a check the grammar refused at launch (`refused`)). The check's pass "
            "rate is the measure `goal_state:<check>`; on any check not `proven` that rate may be what a candidate "
            "that did nothing would score, so it never reads as the behaviour measured."
        ),
    )
    floor_contrasts: list[FloorContrast] = Field(
        default_factory=list,
        description=(
            "Each arm against the control under each rig, on the overall pass rate and on the cost per reply, with "
            "the per-case values a floor reads: carried whatever the family compares, so neither a floor nor the "
            "aspect's pass-rate reading depends on which readings the question asked about. With no control, each "
            "pair of arms under one rig on the overall pass rate alone: what a choice's pairwise readings read."
        ),
    )
    multiple_comparisons: MultipleComparisons = Field(
        default_factory=MultipleComparisons,
        description=(
            "Each contrast tested against the control on every reading the aspect's question asks about, per rig, "
            "with Holm correction inside the family: the family's size, each comparison's adjusted p and "
            "the verdict read off it. A separation stands only where its verdict says so. Where the aspect's design "
            "declares primary readings, `families` holds those alone and `exploratory` the rest, corrected apart."
        ),
    )
    guardrails: GuardrailReadings = Field(
        default_factory=GuardrailReadings,
        description=(
            "The guardrails — boundary judged dimensions and measures declared `guardrail`, what the candidate must "
            "not get worse on — each decided for every arm against the control on its own 95% interval: `held` "
            "(shown no worse than its margin), `breached` (shown worse) or `undecided`. Kept out of every "
            "comparison family and composite, so a capability gain cannot pay for a guardrail loss. An arm with a "
            "breached guardrail is not adopted; an undecided one is never safe, and is stated wherever the arm is "
            "recommended."
        ),
    )
    run_margins: dict[str, float] = Field(
        default_factory=dict,
        description=(
            "Margins on core rate measures (`accuracy`) that every member run declared alike at launch "
            "(`EvalRun.declared_margins`), by measure. A core descriptor declares no margin, so this is the one "
            "margin such a measure has here: each comparison on it runs its equivalence test against it, and names "
            "it (`equivalence_margin`, `margin_source` `run`). Read by the contrasts against the control only: a bar "
            "on the measure and the history's movements read its descriptor, which declares none. Empty when no run "
            "declared one."
        ),
    )
    launch_declarations: list[str] = Field(
        default_factory=list,
        description=(
            "One sentence per host measure that is read here otherwise than the reading host now declares it. Each "
            "measure is read on how its member runs were launched to read it (`EvalRun.declared_measures`: "
            "direction, merit axis, guardrail, margin, range), so a stored comparison's verdicts do not depend on who "
            "reads them; a sentence names the declaration read and the reading host's. Where the runs were launched "
            "under different declarations, no margin is read on the measure and the sentence says so. Empty when "
            "every measure is read as the reading host declares it, and for runs that froze no declarations (runs "
            "their host assembled without a launch)."
        ),
    )
    run_margins_withheld: str | None = Field(
        default=None,
        description=(
            "Why a margin some member runs declared on a core rate measure is read on none of its comparisons: the "
            "runs do not all declare it, or declare different ones, and a contrast between two arms read against a "
            "margin only one of them chose would be read against a margin nobody chose for the pair. None when no "
            "run margin was withheld."
        ),
    )
    scoreboard: list[ArmScoreboard] = Field(
        default_factory=list,
        description=(
            "Each arm's census, in the order of `variant_index`: trials ran, lost to the test setup by cause, usable, "
            "passed and failed by cause, the cases run and the cases with a usable trial, and what the arm cost. A "
            "count, never a score: `usable` is how many trials could be read, not how good they were."
        ),
    )
    # Left out of the document while empty, so a bundle over results with no negative value on a non-negative measure
    # is this shape byte for byte; one with such a result holds the evidence, and its fingerprint moves with it.
    negative_values: list[NegativeValues] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description=(
            "Per measure declared non-negative and per arm, the results that recorded a value below zero on it: a "
            "host bug, which the measure's intervals (clamped at zero) would otherwise hide. Sorted by measure, then "
            "arm. Empty when no result did."
        ),
    )
    trials: list[TrialRow] = Field(
        default_factory=list,
        description=(
            "One row per trial — one case run once on one arm — with how it ended and why: its failed checks, the "
            "judge's scores and reasons, what the case asked, the tail of what the judge was handed and the recorded "
            "error, each capped. Ordered by case (its place in the runs' case lists), then arm, then repeat; capped, "
            "lost and failed trials kept first, `trials_omitted` counts the rest, and `case_outcomes` says how every "
            "one ended."
        ),
    )
    trials_omitted: int = Field(
        default=0,
        ge=0,
        description=(
            "Trials beyond the cap, left out of `trials`; the scoreboard and `case_outcomes` count every one."
        ),
    )
    # Left out of the document while empty, so a bundle that holds every trial's row is this shape byte for byte.
    case_outcomes: list[CaseOutcomes] = Field(
        default_factory=list,
        exclude_if=lambda cases: not cases,
        description=(
            "How every trial of every case ended, in the trials' order, where `trials` leaves some out: what each "
            "per-case reading is computed from. Empty where `trials` holds every trial, which then says it, or in a "
            "bundle assembled before it was carried, whose per-case readings are withheld. No part of the "
            "fingerprint."
        ),
    )
    case_lists_differ: bool = Field(
        default=False,
        exclude_if=lambda differ: not differ,
        description=(
            "Whether the member runs' frozen case lists (`EvalRun.test_case_ids`) differ, so each trial's "
            "`case_place` is the order the campaign first launched its cases in, not one run's line, and a page says "
            "so where it numbers a case. Written only when they differ; no part of the fingerprint."
        ),
    )
    case_sets: list[CaseSetRef] = Field(
        default_factory=list,
        description="The named, versioned case sets the member runs were launched against, distinct and sorted.",
    )
    versions_counted: VersionsCounted | None = Field(
        default=None,
        # Left out where the results say it all, so such a bundle is written as it was before the field.
        exclude_if=lambda value: value is None,
        description=(
            "Which versions count here, came late, or wait for a run. None where those with a result here are all that "
            "count, none came late and every run has finished."
        ),
    )
    design_frozen_at: str | None = Field(
        default=None,
        description=(
            "When the campaign's design froze (ISO-8601): its first member run's `created_at`, archived runs "
            "included, after which a design edit is refused. None when the campaign holds no run yet."
        ),
    )
    first_result_at: str | None = Field(
        default=None,
        description=(
            "When the aspect's readings could first be seen (ISO-8601): the earliest `scored_at` among the results "
            "of the runs it reads. A criterion set later than it is named in `reading_scope.late_criteria`. None "
            "when no result has landed. Left out of `fingerprint()`: when a result was written is not what it "
            "measured."
        ),
    )
    package_version: str | None = Field(
        default=None,
        description=(
            "The 3tears-evals version that assembled the bundle; None when the build carries no distribution metadata "
            "(a source tree on the path). Left out of `fingerprint()`: a build is not evidence."
        ),
    )
    reading_scope: ReadingScope = Field(
        default_factory=ReadingScope,
        description=(
            "Which readings no declared question asked about: exploratory, reportable as leads and never as "
            "confirmed answers. Where no question is declared, or no design, one sentence says every finding is "
            "exploratory. Each criterion set after the aspect's readings were visible (`late_criteria`)."
        ),
    )
    exclusions: list[ArmExclusions] = Field(
        default_factory=list,
        description=(
            "Per arm (cell), in coordinate order: how many of its trials were left out of its measures, by cause — "
            "`infra` (the harness faulted it), `truncated` (a judge reply cut off at the cap it was sent, named in "
            "`truncated_sent_caps`), `judge_cannot_tell` — so a shrunken n says why, arm by arm. A `truncated` "
            "trial is also in every cell read's `n_infra_excluded`, which counts what the measures left out."
        ),
    )
    differential_exclusions: list[DifferentialExclusion] = Field(
        default_factory=list,
        description=(
            "Every (arm, cause) where one cause took more than DIFFERENTIAL_EXCLUSION_SHARE (10%) of the arm's "
            "trials, with every other arm's share of the same cause beside it. Non-empty is the flag: the arms are "
            "not compared on the same trials, which a reading of any comparison involving that arm states first."
        ),
    )
    verdict_order: VerdictOrder = Field(
        default_factory=VerdictOrder,
        description=(
            "The order verdicts are read in, as declared: the bars on each axis of `merit_priority`, strongest "
            "first, the bars on no ranked axis, and for the aspect's question the bars on the axes it names. An "
            "empty priority means no stated preference — never rank the axes yourself."
        ),
    )
    measurement_windows: list[MeasurementWindow] = Field(
        default_factory=list,
        description=(
            "Each resolved member run's wall-clock measurement span, derived from that run's own "
            "scored_at stamps: when it was measured, never a reason to read it apart from the others, since arms "
            "measured at different times are one experiment while nothing that decides their result changed. A "
            "run that produced no result "
            "has no span and is simply absent: an honest gap, never a zero-length point at some "
            "arbitrary instant, which would compare against the others as though the run had been "
            "measured. Ordered by start, then end."
        ),
    )
    launch_disclosure: str | None = Field(
        default=None,
        description=(
            "Set when a launch ran its arms side by side, each at its own width, co-loading their providers (the "
            "runs' arm_schedule `concurrent`), so a provider rationing one arm more than another could shrink its "
            "sample. Never set for when the runs ran: runs started apart, or arms run one after another, are one "
            "experiment while nothing that decides their result changed. None otherwise."
        ),
    )
    model_identity_disclosure: str | None = Field(
        default=None,
        description=(
            "Set when some of the member runs' candidate calls or judge scores came back from a response that "
            "named no model, so the record holds only the model id each asked for — and a provider may answer an "
            "id with a model of its choosing (a floating alias). Says once, for the campaign, how many results "
            "and scores that covers, per role. Never name a requested id as the model that ran where this is "
            "set: `model_versions` and every arm's model are what was asked for, and `arm_served_models` says "
            "per arm what the responses named. None when every response named its model."
        ),
    )
    request_settings_disclosure: str | None = Field(
        default=None,
        description=(
            "Set when the member runs' judge or simulated-user calls were not shown to be sent as each run asked: "
            "sent other settings than asked (a client may send the closest setting a model accepts), sent more than "
            "one way (with the counts), sent without enforcement (the provider may have ignored any setting the "
            "serving model does not take), or not reported at all (unverified). Says once, for the campaign, per "
            "role. Never read a run's asked settings as what its judge or simulator was sent where this is set: "
            "runs sent differently, or one reported and one not, are separate apparatus and are not pooled. Never "
            "about the candidate, whose client the engine does not ask. None when every call of both roles reported "
            "being sent, enforced, as asked."
        ),
    )
    apparatus_confounds: list[Confound] = Field(
        default_factory=list,
        description=(
            "Apparatus dimensions that varied across the WHOLE campaign, scanned independently of any "
            "lever. The per-lever and per-divergence lists answer 'what else moved under this "
            "comparison'; this one answers 'did the measuring rig hold still at all', which has an "
            "answer even when the campaign compared nothing. Empty means the rig held — a claim only "
            "made about runs that recorded a value, since an unrecorded dimension is 'undecided' here "
            "as everywhere else."
        ),
    )
    aliased_factors: list[AliasedFactors] = Field(
        default_factory=list,
        description=(
            "Factors that moved in lockstep across the campaign: each group's factors split the runs identically, "
            "so no comparison separates them. Name a group once, never one factor at a time. "
            "Pairs only: see factor_pairs.interaction_aliasing."
        ),
    )
    # Left out of a dump while empty, so a campaign with no such lever serializes, and is shown to its writer, as one
    # did before the field existed.
    unexercised_factors: list[UnexercisedFactor] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description=(
            "Levers read off what ran (a role's model) that no arm exercised beside another: no call in the role, or "
            "calls in one arm only. Each is no level and no lever: it is in no aliasing group, factor pair, coverage "
            "row or divergence, and is not a next step; the page lists it under Not tested."
        ),
    )
    factor_pairs: FactorPairScan | None = Field(
        default=None,
        description=(
            "Every pair of varying factors checked for co-varying, with a pivot (unrun combinations as not_run) "
            "for each co-varying pair outside a lockstep group, and how many pairs were examined."
        ),
    )
    declared_crossing: DeclaredCrossing | None = Field(
        default=None,
        description=(
            "Where the declared design says which combinations of its levels it meant to run: every cell, marked "
            "ran, not_run (a gap), skipped_by_design (left out on purpose: never a gap) or undetermined. None when "
            "there is no design or it says nothing about combinations, so no unrun combination is read either way."
        ),
    )

    @field_validator("declared_crossing")
    @classmethod
    def _levels_in_axis_order(cls, crossing: DeclaredCrossing | None, info: ValidationInfo) -> DeclaredCrossing | None:
        """Each cell's levels in the order the design declares its axes, on assembly and on every read.

        A cell's levels are a mapping by axis, whose key order a store does not keep (a ``jsonb`` column holds its keys
        shortest first), and the page names a cell by its levels in that order. The order is put back from the
        declared design's axes, which are a list; a level on an axis the design does not declare keeps its place after
        them.
        """
        declared: AspectDeclaration | None = info.data.get("declared")
        if crossing is None or declared is None:
            return crossing
        place = {axis.axis_id: index for index, axis in enumerate(declared.design.axes)}
        cells = [
            cell.model_copy(
                update={"levels": dict(sorted(cell.levels.items(), key=lambda item: place.get(item[0], len(place))))}
            )
            for cell in crossing.cells
        ]
        return crossing.model_copy(update={"cells": cells})

    arm_mechanisms: list[ArmMechanismReading] = Field(
        default_factory=list,
        description=(
            "Each arm's mean of every covariate read as an observed mechanism (today the candidate's reasoning "
            "share, `reasoning_ratio`), sorted by arm then covariate. An arm whose results measured none of it is "
            "listed with a null mean — said, not omitted. A run whose observations resolved no arm is in no entry. "
            "Where two levels of a comparison diverge in it, the comparison's `confounded_by` names it."
        ),
    )
    arm_served_models: list[ArmServedModel] = Field(
        default_factory=list,
        description=(
            "Which model the provider's responses named as having answered each arm's candidate calls, sorted by "
            "arm. An arm is keyed by the model id it ASKED for, and a floating alias can be answered by different "
            "models; a `pooled` arm's numbers are a mixture of models, and an `unrecorded` one cannot be said to "
            "be one model. An arm whose candidate left no usage row is absent. Wherever one requested id was "
            "answered by more than one model across a comparison's runs, the comparison names the "
            "`served_model:candidate` confound."
        ),
    )
    arm_production_footings: dict[str, PooledProductionFooting] = Field(
        default_factory=dict,
        description=(
            "Arm (variant key) -> what each of its runs set away from the subject's production configuration, read "
            "off the host's sweepable declarations: `runs` maps run id -> that run's footing (`moved` with levels, "
            "`unchecked`, `held`; null for a run nobody could check). An arm's production_replicating_cost — on its "
            "cells, contrasts and bars — is what production would spend only where every run moved nothing; where a "
            "run moved or left unchecked an input, it is the cost of those settings, with no reliable sign of "
            "error."
        ),
    )
    cell_model_version: int = Field(
        default=CELL_MODEL_VERSION,
        description=(
            "Which definition of a cell produced `cells`. Carried on the bundle so a fingerprint and "
            "the pooling behind it travel together — two bundles computed under different cell models "
            "are not comparable on any per-cell number, and a fingerprint alone cannot say so."
        ),
    )
    host_declarations_digest: str = Field(
        min_length=1,
        description=(
            "sha256 of the host's declared sweepables (each one's name, role, blank rule and whether it is a "
            "dimension of the rig, `Sweepable.rig_dimension`) and world dimension "
            "names — the declarations that partition observations into apparatus classes and arms "
            "(:func:`host_declarations_digest`). Derived from the declarations at assembly, never kept by hand, "
            "so a host that adds, removes or renames one moves it without bumping anything. Two bundles whose "
            "fingerprints differ while this and `schema_version` agree did not differ in those declarations."
        ),
    )
    cells: list[Cell] = Field(
        default_factory=list,
        description=(
            "Every (variant, apparatus class) that any observation landed in, with how many observations "
            "pooled there and over how many cases and repeats per case. THE unit of comparison: a cell is "
            "what pools, independent of which run produced it, so a re-run of a setting grows its "
            "observations instead of minting a second thing to compare. An arm measured under two rigs "
            "is two cells; `design` lists each arm once, with the runs that measured it."
        ),
    )
    variant_index: list[VariantIndexEntry] = Field(
        default_factory=list,
        description=(
            "One entry per keyed variant — the variant key and the resolved lever map it was digested "
            "from. The dimension table for `cells`, whose own coordinate is a digest that says two "
            "observations ran the same stack and refuses to say what that stack WAS. Without it nothing "
            "joins a cell, or the campaign's declared control, to a declared axis level, so an arm "
            "table derives every row as unresolved. An entry is described from the run's RECORDED lever "
            "map wherever the run carries one, so an IDENTITY_VERSION bump between a campaign and its "
            "analysis costs no description. A variant that has none — a run its host "
            "assembled without the launch, read by a build whose predicate no longer reproduces its key — "
            "is PRESENT carrying "
            "`levels_unavailable` rather than described by levels it never carried; it pooled either "
            "way, so leaving it out described it by omission. Where a host registers an open family's "
            "resolved surface as a lever and that surface's movement is explained by the swept members "
            "alone, an entry names the surface in `folded` and the members it swept in `swept`: name and "
            "compare the arm by `swept`, never by the folded surface's hash, which is the same change seen "
            "twice. Each level's `display` is the name the aspect's declaration gives it where it gives one, else the "
            "host's: presentation only (`LEVEL_PRESENTATION_FIELDS`), no part of the fingerprint, which reads each "
            "level by its content hash, so naming or renaming a level stales no analysis."
        ),
    )
    refused_merges: list[RefusedMerge] = Field(
        default_factory=list,
        description=(
            "Same-variant cells that did NOT pool, and which rule kept them apart. A refusal is "
            "evidence: a reader seeing two cells of k=3 where they expected one of k=6 is owed the "
            "reason, and only one of the three reasons is fixable by recording something."
        ),
    )
    refused_merges_omitted: int = Field(
        default=0,
        ge=0,
        description=(
            "Refused pairs beyond the reporting cap, dropped smallest-first (by the observations the two cells "
            "hold). Stated so a short list is not read as a complete one."
        ),
    )
    next_experiments: list[NextExperiment] = Field(
        default_factory=list,
        description=(
            "What recording one unrecorded apparatus dimension would buy, in units of k. Generated "
            "mechanically — no model is asked — because it is arithmetic over cells that already share "
            "a variant. This is what keeps a conservative merge from being pure refusal."
        ),
    )
    next_experiments_omitted: int = Field(
        default=0,
        ge=0,
        description=(
            "Recordings beyond the reporting cap, dropped least-gain-first (by the observations recording would "
            "add). Stated so a short list is not read as a complete one."
        ),
    )
    subject_key_instabilities: list[SubjectKeyInstability] = Field(
        default_factory=list,
        description=(
            "Subject keys and labels disagreeing about how many subjects there are — one key under two "
            "labels, or one label under two keys. A population-level warning, never a judgement about "
            "any single observation, and it never refuses: a reader groups on the LABEL because that is "
            "what is legible, and this says when the keys do not support that grouping."
        ),
    )
    measure_catalog: dict[str, MetricDescriptor] = Field(
        default_factory=dict,
        description=(
            "What each measure name MEANS — the registry descriptor, carried once per campaign rather "
            "than repeated on every run's summary. Covers every name in a MeasureCollection here (the run "
            "summaries', the telemetry rollup's and each cell's in cell_measures), which is exactly the "
            "RANKING surface. It does not cover the frontier lens's own fields, and it deliberately omits "
            "every judged dimension: absence from this catalog means 'not rankable', never 'not measured' — see judged_measures. "
            "Each descriptor's `reader_name` and `reader_prose` are presentation only (`MEASURE_PRESENTATION_FIELDS`): "
            "no part of the fingerprint, so renaming a measure stales no analysis, and a page built from a stored "
            "analysis prints the names it was frozen with."
        ),
    )
    judged_measures: list[JudgedMeasure] = Field(
        default_factory=list,
        description=(
            "Every judged dimension any result was scored on, with its per-cell scores. Measured quality, "
            "kept off the ranking surface for the reason each entry states, and carried here so that "
            "exclusion is not read as the dimension never having been measured. Empty means no result "
            "carried a judged score — the one case where 'no quality was measured' is true. Sorted by name."
        ),
    )
    bar_adjudications: list[BarAdjudication] = Field(
        default_factory=list,
        description=(
            "Every bar this campaign is held to — its own declared bars, plus each registered incumbent for "
            "its behavior that no declared bar overrides — with a verdict per cell computed here, or the "
            "reason none exists. A verdict is decided by the cell's interval against the threshold less the "
            "measure's declared margin, never by its mean, and its `decision` is `cleared` (shown on the good "
            "side), `missed` (shown on the bad side), `undecided` (the interval straddles the line: neither a pass "
            "nor a failure), `no_interval` or `no_data`. Read verdicts from this; never recompute them."
        ),
    )
    cell_measures: list[CellFacts] = Field(
        default_factory=list,
        description=(
            "Everything measured in each cell, one entry per cell, the declared control's cells first as the "
            "reference, then every other arm alphabetically by name (an order that is not a ranking): "
            "every measure over the cell's non-faulted observations — the population every bar verdict is "
            "read over, so a value here and a verdict on the same cell describe the same observations — "
            "every judged dimension scored there, its replication, and the notes on its member runs. Read "
            "per-arm numbers from here rather than pooling run summaries, which mix arms a run co-ran and "
            "include the observations the harness faulted. A cost or latency measure is read over the turns the "
            "candidate took (population `delivered`): every failure counts against its arm in every rate, bar and "
            "judged score, but a call its model refused or errored on took no turn, and its round trip and spend "
            "are no turn's. A failure that took a turn — its budget ended it, its output cap cut it, its deadline "
            "struck mid-call — stays in cost and latency: that is what failing cost the arm. `n_candidate_failed` "
            "says how many failed and `n_no_turn` how many of them took no turn; a cell where no result took a "
            "turn carries no cost or latency reading at all and is listed in `all_failed_cells`."
        ),
    )
    time_axis: TimeAxis | None = Field(
        default=None,
        description=(
            "The runs placed in time, when they span two or more builds (the host's release label) or, failing that, "
            "two or more days: each position names its runs and carries every cell measured there, computed exactly "
            "as `cell_measures` is over that position's runs alone. Earliest first. A `date` axis states in "
            "`basis_reason` why it is not builds (naming any runs that recorded no build). A `timeseries` chart "
            "draws one reading across these positions; without a time axis no chart can draw time."
        ),
    )
    time_axis_withheld: str | None = Field(
        default=None,
        description="Why there is no time axis — what every run shared — or None when there is one.",
    )
    confound_catalog: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "What a change in each confound dimension DOES to a measurement, carried once per campaign "
            "rather than repeated on every lever that names it. Keyed by Confound.dimension; covers every "
            "dimension appearing anywhere in this bundle. A dimension's own entry is what makes it "
            "judgeable — 'a different rubric and case set' kills a composite and leaves a latency figure "
            "standing, and only the reason says which."
        ),
    )
    prior_insights: list[EvalInsight] = Field(
        default_factory=list,
        description=(
            "Subject-scoped prior insights (newest first), one per claim and at most the reporting cap of the "
            "newest. Every insight minted by an ARCHIVED analysis is left out and named in `retracted_insights` "
            "instead; what else is left out is counted in `prior_insights_omitted`."
        ),
    )
    prior_insights_omitted: int = Field(
        default=0,
        ge=0,
        description=(
            "Live prior insights the ledger holds that `prior_insights` does not carry: an older insight stating "
            "the same claim as a carried one, and every insight beyond the cap, oldest dropped first. Retracted "
            "insights are not counted here. Stated so a short list is not read as the whole ledger."
        ),
    )
    retracted_insights: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Insight id → the archived analysis that minted it, for every insight the ledger held that is NOT "
            "in `prior_insights` because its analysis was archived as shown false. Ids only, never the "
            "statement: a retracted claim carried here would be the retracted claim read again. Derived from "
            "the analysis's archived state at assembly, so un-archiving the analysis restores its insights. "
            "Empty is the ordinary case."
        ),
    )
    # Left out of the document while empty, so a bundle assembled before the field existed serializes, and is
    # fingerprinted, as it did.
    checks: list[Check] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description="The checks of the rig: identical arms read on the same reading.",
    )
    # Left out of the document while unset, so a bundle assembled before the manifest existed is that shape byte for
    # byte. No part of the version 2 pre-image (`_V2_FIELDS`), and the whole of version 3's.
    evidence: EvidenceManifest | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "What the bundle was assembled from, as one digest and one count per kind of input the assembly read "
            "(`analysis.bundle.evidence`): the pre-image of a `v3:` fingerprint, which hashes the evidence and no "
            "statistic computed from it. None in a bundle assembled before the manifest existed, whose fingerprint is "
            "`v2:`, over the bundle's own document."
        ),
    )

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description=(
            "Whether the campaign asks this aspect a question, whenever it was asked (`reading_scope.questions_declared`): "
            "the one condition under which any of its readings is confirmatory."
        )
    )
    @property
    def question_declared(self) -> bool:
        """Whether the campaign asks this aspect a question, as the reading scope derived it."""
        return self.reading_scope.questions_declared

    def named_checks(self) -> dict[str, str]:
        """What a page calls each goal check this aspect names, by expression: the display name its template declares
        (:attr:`goal_check_names`), else what it tests (``Refund amount check``,
        :func:`~threetears.evals.analysis.style.check_names`), numbered only where two would share a name. Presentation
        only, computed at render time: nothing stored moves.

        :return: Each check's name, by its expression: every check the catalog reads, a proof states, a bar is held on
            or a declared floor reads. A trial's failed checks are not read here: a goal check one failed is in the
            catalog, and what else a trial records as failed (a grader's ``total is False`` on the quick path) is no
            goal check, which its own reading names.
        """
        read = [check for name in self.measure_catalog if (check := goal_check_of(name)) is not None]
        read += [proof.check for proof in self.goal_check_proofs]
        read += [check for bar in self.bar_adjudications if (check := goal_check_of(bar.measure_id)) is not None]
        floors = self.declared.floors if self.declared is not None else []
        # A floor names a check by its verbatim text, and any other reading by its key, which is an identifier or in
        # the catalog.
        read += [
            reading
            for floor in floors
            if isinstance(reading := getattr(floor.clause, "reading", None), str)
            and not reading.isidentifier()
            and reading not in self.measure_catalog
        ]
        return check_names(read, self.goal_check_names)

    def catalog_name(self, measure: str) -> str:
        """What the measure catalog calls a measure: its reader name, else its key. What a trial's failed check is
        printed as where it is no goal check a page names (a :class:`TrialCheck` holds the key), read at render time
        from the catalog the bundle froze, never from fingerprinted evidence.

        :param measure: The measure's key.
        :return: Its reader name, else the key.
        """
        descriptor = self.measure_catalog.get(measure)
        return (descriptor.reader_name if descriptor is not None else None) or measure

    def level_name(self, axis_id: str, content_hash: str) -> str:
        """What a page calls a declared level: its display as the aspect's declared design renders it, the first one
        declaring the hash on the axis, as the variant index names it (``declared_level_names``). A name read at
        render time from the declaration the bundle froze, never from fingerprinted evidence, so a stored analysis
        prints the names it was frozen with and renaming a level moves no fingerprint.

        :param axis_id: The declared axis.
        :param content_hash: The level's identity.
        :return: The level's declared display; the hash's first twelve characters where the design declares no such
            level, which a bundle holding the level never lacks.
        """
        for axis in self.declared.design.axes if self.declared is not None else []:
            if axis.axis_id == axis_id:
                for value in axis.values:
                    if value.content_hash == content_hash:
                        return value.display
        return content_hash[:12]

    def judged_label(self, name: str) -> str | None:
        """What a page calls a judged reading where the bundle names it: a claim reading's reader name, in its
        criterion's unit (``False claims per answer (rules.claims)``); None for a rubric dimension or a dual axis, which
        a page names by its key.

        :param name: The judged reading's name.
        :return: The name; None where none is declared.
        """
        return next((measure.reader_name for measure in self.judged_measures if measure.name == name), None)

    def judged_withheld(self, name: str) -> bool:
        """Whether a judged reading is withheld: a claim reading whose arms lost cells unevenly ranks nothing.

        :param name: The judged reading's name.
        :return: Whether it is withheld.
        """
        return any(measure.name == name and measure.withheld is not None for measure in self.judged_measures)

    def reading_label(self, name: str, reading: str) -> str | None:
        """What a page calls a reading where its name is declared: a judged reading's (:meth:`judged_label`), a goal
        check's (:meth:`check_name`); None for any other.

        :param name: The reading's key.
        :param reading: ``judged`` for a judged reading; anything else reads a measure.
        :return: The declared name, or None.
        """
        return self.judged_label(name) if reading == "judged" else self.check_name(name)

    def check_name(self, measure: str) -> str | None:
        """What a page calls the goal check ``measure`` reads (:meth:`named_checks`), for
        :func:`~threetears.evals.analysis.style.measure_name`'s ``declared``.

        :param measure: Any measure key.
        :return: The check's name; None for a measure that is no goal check's.
        """
        check = goal_check_of(measure)
        if check is None:
            return None
        named = self.named_checks()
        # A check this aspect names nowhere else is named among its checks, as every other is.
        return named[check] if check in named else check_names([*named, check], self.goal_check_names)[check]

    def fingerprint(self, *, like: str | None = None) -> str:
        """Return the bundle's fingerprint: ``v3:`` and the digest of what it was assembled from (:attr:`evidence`).

        **Over the evidence, never over a statistic** (#1062). The manifest digests what the assembly read from the
        store (:mod:`~threetears.evals.analysis.bundle.evidence` lists it), so the same runs, results, declaration,
        ratings, judge profiles and insights fingerprint alike whatever this build computes from them and on whatever
        platform: a more accurate formula, another maths library or a reordered sum moves no fingerprint, and a
        changed, added or removed input moves it. Names and pricing are no part of it either.

        **Under one host profile**, as far as :attr:`host_declarations_digest` reads it: the sweepables and world
        dimensions the host declares partition the observations, so the same runs assembled under other declarations
        fingerprint differently.

        **A stored fingerprint is compared in its own version.** ``like`` takes a stored fingerprint and returns this
        bundle's in that one's version, so what was recorded as ``v2:`` (the sha256 of the bundle's document with
        every float rounded to twelve figures, :func:`evidence_digest`) is compared the version 2 way and is never
        read as moved because the version did. A bundle assembled before the manifest existed carries none, and its
        fingerprint is ``v2:`` whatever is asked: nothing stored is rewritten to version 3 on a read.

        :param like: A stored fingerprint whose version to answer in; None answers in the newest the bundle can.
        :return: The fingerprint: its version's prefix and a 64-character lowercase hex digest.
        """
        return evidence_digest(self.to_dict(), like=like)


#: The bundle fields a version 2 fingerprint leaves out: what built the bundle, when its results
#: were written, and how a page prints its aspect, its checks and its levers (the presentation fields of the aspect and
#: the template, which the bundle carries under their own names, ``lever_names``, ``lever_facts`` and
#: ``unreported_names``), not what it read.
_NOT_EVIDENCE: frozenset[str] = (
    frozenset({"package_version", "first_result_at", "lever_names", "lever_facts", "unreported_names"})
    | ASPECT_PRESENTATION_FIELDS
    | TEMPLATE_PRESENTATION_FIELDS
)

#: The fields of each arm's census (``scoreboard[]``) a version 2 fingerprint leaves out: how the
#: arm's cost was priced (:class:`ArmPricing`), which says where a cost comes from, not what the arm did. Owner ruling,
#: 2026-10-28: the price source is no part of a fingerprint, so a bundle assembled before the census read pricing and
#: one assembled after fingerprint alike over the same runs, and so do two bundles whose runs were priced differently.
_NOT_ARM_EVIDENCE: frozenset[str] = frozenset({"pricing"})

#: What a bundle's fingerprint starts with: version 3, the digest of the evidence the bundle was assembled from
#: (:attr:`AnalysisContextBundle.evidence`).
FINGERPRINT_PREFIX: Final[str] = EVIDENCE_FINGERPRINT_PREFIX

#: What a version 2 fingerprint starts with: the sha256 of the bundle's own document, every float rounded to twelve
#: significant figures. Computed for what was stored under it, and for a bundle that carries no manifest.
_V2_PREFIX: Final[str] = "v2:"

#: The bundle's fields a version 2 fingerprint reads: the fields of bundle shape 66 on the day version 3 landed (the
#: last build that stored a ``v2:`` fingerprint; ``tests/fixtures/hot_path_oracle/fingerprints_v2.json`` pins what it
#: computed), less
#: :data:`_NOT_EVIDENCE`. **Frozen.** A field the bundle gains later is not added here, so an additive change to the
#: bundle moves no stored ``v2:`` fingerprint and no ``v2:`` comparison of a bundle assembled afresh.
_V2_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "campaign_id",
        "subject_id",
        "subject_kind",
        "behavior",
        "aspect",
        "template_id",
        "scope_id",
        "run_ids",
        "unresolved_run_ids",
        "archived_run_ids",
        "model_versions",
        "window",
        "run_summaries",
        "comparison",
        "frontier",
        "frontier_bar_withheld",
        "telemetry",
        "coverage",
        "scope_divergences",
        "whole_swings",
        "divergences_omitted",
        "divergences_tested",
        "divergences_untested",
        "declared",
        "design",
        "incomplete_runs",
        "short_runs",
        "completeness_unknown_run_ids",
        "short_cells",
        "cost_unmeasured_cells",
        "cost_unmeasured",
        "all_failed_cells",
        "all_failed",
        "latency_contended_cells",
        "latency_contended",
        "held_fixed_reading",
        "judge_agreement",
        "judge_self_agreement",
        "judge_evidence_tiers",
        "inter_judge_agreement",
        "judge_drift",
        "judge_change",
        "goal_check_proofs",
        "floor_contrasts",
        "multiple_comparisons",
        "guardrails",
        "run_margins",
        "launch_declarations",
        "run_margins_withheld",
        "scoreboard",
        "negative_values",
        "trials",
        "trials_omitted",
        "case_sets",
        "design_frozen_at",
        "reading_scope",
        "exclusions",
        "differential_exclusions",
        "verdict_order",
        "measurement_windows",
        "launch_disclosure",
        "model_identity_disclosure",
        "request_settings_disclosure",
        "apparatus_confounds",
        "aliased_factors",
        "unexercised_factors",
        "factor_pairs",
        "declared_crossing",
        "arm_mechanisms",
        "arm_served_models",
        "arm_production_footings",
        "cell_model_version",
        "host_declarations_digest",
        "cells",
        "variant_index",
        "refused_merges",
        "refused_merges_omitted",
        "next_experiments",
        "next_experiments_omitted",
        "subject_key_instabilities",
        "measure_catalog",
        "judged_measures",
        "bar_adjudications",
        "cell_measures",
        "time_axis",
        "time_axis_withheld",
        "confound_catalog",
        "prior_insights",
        "prior_insights_omitted",
        "retracted_insights",
        "question_declared",
    }
)

#: Field names added, since the freeze, INSIDE a value one of :data:`_V2_FIELDS` holds (a new field of a comparison, a
#: scoreboard row, a cell), which a version 2 pre-image leaves out at every depth. A change that adds such a field
#: names it here; a name any shape-66 document already uses at any depth cannot be listed.
_ADDED_SINCE_V2: Final[frozenset[str]] = frozenset(
    # How often an aspect's test was looked at (`reading_scope.looks`), and the level each look of a family is read
    # at under a plan (`ComparisonFamily.look_alpha`), both since judges D1.
    {"looks", "look_alpha"}
    # #1187: what a cell's arm is split on, what a host stated of a run or an arm after the fact, what a
    # comparison set says of the models that answered its runs, and that a frontier's contestants' definitions differ.
    | {
        "split_on",
        "attested_coordinates",
        "n_attested",
        "attested_models",
        "served_model_disclosure",
        "definitions_apart",
    }
    # #1209: each trial's case's place in its runs' case lists (`trials[].case_place`), which only names a case.
    | {"case_place"}
    # What each arm's cost per reply is made of (`scoreboard[].cost_sources`), which says where a cost comes from.
    | {"cost_sources"}
    # What a report's luck figure is read from (`FamilyComparison.paired_values`, `case_observations`), and the measures
    # with no better end (`multiple_comparisons.descriptive`) or of arms with no control to compare them with
    # (`multiple_comparisons.arm_cases`): held for a reader, and no statistic reads them.
    | {"paired_values", "case_observations", "descriptive", "arm_cases"}
    # How many results each run of an aspect with an unfinished one was launched to produce, and how many are missing
    # (`run_summaries[]`), which a page says of what stopped.
    | {"n_planned", "n_missing"}
    # An arm's cells whose claims nothing could check, and the items its claims extraction dropped
    # (`judged_measures[].arms[]`), and the counts a judge's agreement is said in (`judge_evidence_tiers[]`).
    | {"n_claim_unchecked", "n_claims_dropped", "agreed", "one_verdict"}
    # The trials a contrast, a floor, an arm's cases, a bar or a guardrail was not read on (`FamilyComparison`,
    # `FloorContrast`, `ArmCases`; `ComparedCell`; `BarVerdict`, `GuardrailCell`).
    | {"unknown_passes", "unread_left_out", "n_left_unread", "n_left_failed", "n_unread", "n_unread_left_out"}
    # The cases a quick comparison's row holds that wait on an earlier one (`ComparedCell`).
    | {"n_left_waiting"}
    # Those a candidate failed on a measure with no range, which keep a claim in its favour from being made
    # (`ComparedCell`, `ArmCases`, `BarVerdict`, `GuardrailCell`).
    | {"n_failed_left_out", "failed_left_out", "n_ran"}
)


#: The cell model every version 2 fingerprint was taken under: bundle shape 66 and cell model 14 moved together, and
#: no build wrote a version 2 fingerprint after cell model 15.
_V2_CELL_MODEL_VERSION: Final[int] = 14

#: The bundle shape a version 2 fingerprint hashed: the last a build stored one under.
_V2_SCHEMA_VERSION: Final[int] = 66


def _known_fingerprint(fingerprint: str) -> bool:
    """Whether ``fingerprint`` is of a version this build computes (``v3:`` or ``v2:``).

    :param fingerprint: A stored fingerprint.
    :return: True when a bundle's fingerprint can be answered in its version.
    """
    return fingerprint.startswith((EVIDENCE_FINGERPRINT_PREFIX, _V2_PREFIX))


def fingerprint_digest(payload: Any) -> str:
    """The version 2 fingerprint of a pre-image: ``v2:`` and the sha256 of
    :func:`~threetears.evals.schema.hashing.identity_json`, which rounds every float to twelve significant figures.

    :param payload: The pre-image: a bundle's document less what built it.
    :return: The fingerprint.
    """
    return _V2_PREFIX + identity_digest(payload)


def evidence_digest(document: Mapping[str, Any], *, like: str | None = None) -> str:
    """A bundle document's fingerprint, for a reader that holds the stored document and not the model: the one
    derivation :meth:`AnalysisContextBundle.fingerprint` uses.

    **Version 3** (``v3:``) where the document carries its evidence manifest: the digest of that manifest alone
    (:func:`~threetears.evals.analysis.bundle.evidence.manifest_fingerprint`), so nothing the bundle computed is read.

    **Version 2** (``v2:``) where ``like`` is a ``v2:`` fingerprint, or the document carries no manifest (it was
    assembled before one existed): the digest of the document's shape-66 fields (:data:`_V2_FIELDS`) but what built
    it, how a page prints it (:data:`_NOT_EVIDENCE`, the declared control's
    :data:`~threetears.evals.kernel.declaration.ARM_PRESENTATION_FIELDS`, each catalogued measure's
    :data:`~threetears.evals.kernel.metrics.MEASURE_PRESENTATION_FIELDS`, each level's
    :data:`~threetears.evals.kernel.declaration.LEVEL_PRESENTATION_FIELDS` and each trial's
    :data:`_TRIAL_PRESENTATION_FIELDS`), and how each arm's cost was priced (:data:`_NOT_ARM_EVIDENCE`), every float
    rounded to twelve significant figures. It hashes computed statistics, so it can differ between platforms where
    a value falls on a twelfth-figure rounding boundary; that is why version 3 replaced it. Its pre-image is frozen:
    a field added to the bundle since never enters it, and a document assembled since the manifest existed has each
    Hedges' g put back to the small-sample correction version 2 was taken with (:func:`_with_v2_hedges`), so a
    stored ``v2:`` fingerprint is matched by the same evidence assembled today.

    **Names are presentation, never evidence** (owner ruling, 2026-11-11), in both versions: naming or renaming a
    measure, a lever, a level or a test case moves no fingerprint. **So is pricing** (owner rulings, 2026-10-28 and
    2026-11-14): the same runs priced by another source, or served by another provider, fingerprint alike.

    :param document: A bundle as its stored dict.
    :param like: A stored fingerprint whose version to answer in; None, or one of a version this build does not
        compute, answers in the newest the document can.
    :return: The fingerprint.
    """
    manifest = document.get("evidence")
    if isinstance(manifest, Mapping) and not (like is not None and like.startswith(_V2_PREFIX)):
        return manifest_fingerprint(manifest)
    evidence = {key: value for key, value in document.items() if key in _V2_FIELDS}
    if isinstance(shape := evidence.get("schema_version"), int) and shape > _V2_SCHEMA_VERSION:
        # The shape is the package's too.
        evidence["schema_version"] = _V2_SCHEMA_VERSION
    if isinstance(stamped := evidence.get("cell_model_version"), int) and stamped > _V2_CELL_MODEL_VERSION:
        # The cell model's version is the package's, not evidence, and version 2 hashed it: put back, as each
        # Hedges' g is, so a version 2 fingerprint is matched by the same evidence assembled under a later model.
        evidence["cell_model_version"] = _V2_CELL_MODEL_VERSION
    if isinstance(scoreboard := evidence.get("scoreboard"), list):
        # How an arm's cost was priced (_NOT_ARM_EVIDENCE) is no part of what the bundle read.
        evidence["scoreboard"] = unpresented(scoreboard, _NOT_ARM_EVIDENCE)
    if isinstance(trials := evidence.get("trials"), list):
        # What a reader calls a test case (_TRIAL_PRESENTATION_FIELDS) is no part of what the bundle read: its id is.
        evidence["trials"] = unpresented(trials, _TRIAL_PRESENTATION_FIELDS)
    if isinstance(catalog := evidence.get("measure_catalog"), Mapping):
        # What a reader calls a measure (MEASURE_PRESENTATION_FIELDS) is no part of what the bundle read: its key is.
        evidence["measure_catalog"] = {
            name: unpresented([descriptor], MEASURE_PRESENTATION_FIELDS)[0] for name, descriptor in catalog.items()
        }
    if isinstance(index := evidence.get("variant_index"), list):
        # How a page shows each level (LEVEL_PRESENTATION_FIELDS), the host's display or the name the declaration gives
        # it, is no part of what the bundle read: its content hash is, and the variant key digests nothing else.
        evidence["variant_index"] = [
            {
                **entry,
                **{
                    field: unnamed_levels(entry[field])
                    for field in ("levers", "swept")
                    if isinstance(entry.get(field), Mapping)
                },
            }
            if isinstance(entry, Mapping)
            else entry
            for entry in index
        ]
    if isinstance(coverage := evidence.get("coverage"), list):
        # A declared level's coverage is read by its content hash; how the declaration renders it is presentation.
        evidence["coverage"] = [
            {**row, "declared_levels": unpresented(row["declared_levels"], LEVEL_PRESENTATION_FIELDS)}
            if isinstance(row, Mapping) and isinstance(row.get("declared_levels"), list)
            else row
            for row in coverage
        ]
    declared = evidence.get("declared")
    if isinstance(declared, Mapping) and isinstance(control := declared.get("control"), Mapping):
        # How a page prints the control (ARM_PRESENTATION_FIELDS) is no part of what the bundle read; a control naming
        # none carries no key to drop.
        control = {key: value for key, value in control.items() if key not in ARM_PRESENTATION_FIELDS}
        evidence["declared"] = declared = {**declared, "control": control}
    if isinstance(declared, Mapping) and isinstance(design := declared.get("design"), Mapping):
        # What a page calls a declared lever and each of its levels (AXIS_PRESENTATION_FIELDS,
        # LEVEL_PRESENTATION_FIELDS) is no part of what the bundle read either.
        evidence["declared"] = {**declared, "design": unnamed_axes(design)}
    if _ADDED_SINCE_V2:
        evidence = _without(evidence, _ADDED_SINCE_V2)
    if isinstance(manifest, Mapping):
        # Assembled since version 3 landed, so with the exact small-sample correction: version 2 read the earlier one.
        # Its trials are ordered by their cases' places, where version 2 listed them by the cases' ids.
        evidence = _with_v2_trials(_with_v2_hedges(evidence))
    return fingerprint_digest(evidence)


def _without(value: Any, fields: frozenset[str]) -> Any:
    """``value`` with every mapping key in ``fields`` left out, at every depth."""
    if isinstance(value, Mapping):
        return {key: _without(held, fields) for key, held in value.items() if key not in fields}
    if isinstance(value, list):
        return [_without(held, fields) for held in value]
    return value


def _hedges_j_v2(df: int) -> float:
    """Hedges' small-sample factor as every ``v2:`` fingerprint was taken with it: the textbook form, which subtracts
    two log-gammas and so carries the platform's last bits of ``lgamma`` (#1062). Read only to rebuild a version 2
    pre-image; :func:`~threetears.evals.analysis.stats.hedges_j` is the factor every statistic uses."""
    return math.exp(math.lgamma(df / 2.0) - math.lgamma((df - 1) / 2.0)) / math.sqrt(df / 2.0)


def _with_v2_hedges(evidence: dict[str, Any]) -> dict[str, Any]:
    """A version 2 pre-image with each comparison's Hedges' g as version 2 computed it.

    A comparison's g is its uncorrected effect times the small-sample factor at its test's degrees of freedom (the
    paired cases less one; unpaired, both sides' cases less two), which a :class:`FamilyComparison` states. So g under
    the earlier factor is g times the ratio of the two factors. That product is within a few ULP of the earlier
    build's own g, and a twelfth-figure bucket is about ten thousand ULP wide, so it rounds to the same twelve figures
    but for about one comparison in ten thousand, whose value sits within those few ULP of a rounding boundary: the
    exception every version 2 fingerprint already had. Without the put-back the two factors differ past the twelfth
    figure for about one comparison in twelve at 500 to 2,000 degrees of freedom and four in ten above (#1062).
    Comparisons are the only place a bundle holds a g.
    """
    comparisons = evidence.get("multiple_comparisons")
    if not isinstance(comparisons, Mapping) or not isinstance(families := comparisons.get("families"), list):
        return evidence
    return {
        **evidence,
        "multiple_comparisons": {
            **comparisons,
            "families": [
                {**family, "comparisons": [_v2_comparison(held) for held in family["comparisons"]]}
                if isinstance(family, Mapping) and isinstance(family.get("comparisons"), list)
                else family
                for family in families
            ],
        },
    }


#: A case id ending in a number, by which version 2 ordered a bundle's trials.
_V2_NUMBERED_CASE: Final = re.compile(r"(.*)-(\d+)")


def _with_v2_trials(evidence: dict[str, Any]) -> dict[str, Any]:
    """A version 2 pre-image with its trials in the order version 2 listed them, and so numbered: by the number a case
    id ends in, else by its text, then by arm and repeat, never by the case's place (#1243).

    Exact where the bundle holds every trial. Where it left some out, version 2 kept the first passed trials in its
    own order, so a campaign past the trial cap whose cases' ids and places order differently fingerprints anew.
    """
    trials, boards = evidence.get("trials"), evidence.get("scoreboard")
    if not isinstance(trials, list) or not isinstance(boards, list):
        return evidence
    position = {board["variant_key"]: index for index, board in enumerate(boards)}

    def order(trial: Mapping[str, Any]) -> tuple[str, int, str, int, int]:
        case = trial["case_id"]
        numbered = _V2_NUMBERED_CASE.fullmatch(case)
        prefix, number = (case, -1) if numbered is None else (numbered.group(1), int(numbered.group(2)))
        return (prefix, number, case, position.get(trial["arm"], len(position)), trial["repeat"])

    ordered = sorted(trials, key=order)
    return {**evidence, "trials": [{**trial, "trial_id": f"T{n}"} for n, trial in enumerate(ordered, start=1)]}


def _v2_comparison(comparison: Any) -> Any:
    """One stored comparison with its g under the version 2 factor; one holding no g, as it is."""
    if not isinstance(comparison, Mapping) or not isinstance(g := comparison.get("hedges_g"), float):
        return comparison
    control, contrast = comparison["control"]["n_cases"], comparison["contrast"]["n_cases"]
    df = control - 1 if comparison.get("test") == "paired" else control + contrast - 2
    exact = hedges_j(df)
    if exact is None:
        return comparison
    return {**comparison, "hedges_g": g * (_hedges_j_v2(df) / exact)}


class BundleInspection(EvalDocumentModel):
    """A bundle handed to a reader instead of to a model — the read surface's payload.

    A bundle that was only assembled, hashed, sent to a paid generator and dropped
    would leave, as the only post-hoc trace of what it *refused* to publish — a
    subtraction rejected as unsound, a swing withheld by the containment default, a
    divergence dropped by the reporting cap — whatever the generator chose to write
    into prose. That would make the disclosure of a deterministic judgement depend on
    the model's discretion, the exact dependency moving those judgements into the
    bundle removes. This is the projection that closes it.

    **Projected, never stored.** There is no second copy: the surface re-assembles
    from the same :func:`assemble_context_bundle` a generation calls, so no
    fingerprinted field moves, no migration exists, and nothing here has to be
    carried across an extraction. That constraint is load-bearing —
    :meth:`AnalysisContextBundle.fingerprint` is the invariant the prompt-tuning
    A/B loop rests on.

    **Which is why the fingerprint is compared rather than assumed.** A bundle
    re-assembled today is not automatically the bundle a generation ran over
    months ago: a member run can have been archived, or results deleted, since.
    Addressed by analysis id, this therefore carries the fingerprint the analysis
    recorded for this aspect's bundle (``AspectAnalysis.bundle_fingerprint``; the
    generation's own ``bundle_fingerprint`` is the whole campaign bundle's) beside
    the freshly computed one and states whether they agree. A ``False`` is itself the finding, not a failure of the read.

    **An insight minted after the generation is NOT one of those moves.** The re-assembly
    reads prior insights as of the instant the generation's bundle was assembled
    (``generation.bundle_assembled_at``) —
    the generation hashed its bundle before saving what it minted, and another analysis can mint
    while the provider call runs, so without that cutoff an analysis could carry insights it never
    read into its re-assembled input and fail to reproduce.

    **Archiving an analysis is one of the evidence moves, and it reaches OTHER analyses.** An
    insight minted by an archived analysis is retracted at assembly (see
    :func:`retracted_insights`), and the cutoff above does not undo that: retraction is read from
    the minting analysis's state now, because the archive is the claim that the insight was false
    all along. So archiving one analysis moves the re-assembly of every analysis that READ its
    insights, and un-archiving it moves them back.

    **What remains has three causes, and ``mismatch_cause`` names which.** The package's bundle
    shape moved (:attr:`AnalysisContextBundle.schema_version` differs from the one the generation
    recorded — a rename is enough), the host's declarations moved
    (:attr:`AnalysisContextBundle.host_declarations_digest` differs — a host added, removed or
    renamed a sweepable, which moves the apparatus partition without touching package code), or
    neither did and the evidence moved — a member archived, a result deleted, an insight the
    generation read since deleted or superseded, or the analysis that minted one archived.

    Host-agnostic by construction: campaign, scope, fingerprint and bundle are
    all engine vocabulary, and nothing here branches on what the subject is.
    """

    campaign_id: str = Field(description="The campaign the bundle was assembled for.")
    scope_id: str = Field(description="The storage scope its member runs were loaded from.")
    fingerprint: str = Field(
        description=(
            "The fingerprint of the bundle AS ASSEMBLED NOW — recomputed, never read from a store — in the version of "
            "`recorded_fingerprint` when one is recorded (a `v2:` record is compared the version 2 way), else the "
            "newest."
        )
    )
    analysis_id: str | None = Field(
        default=None,
        description="The analysis this inspection was addressed by, or None when addressed by campaign.",
    )
    recorded_fingerprint: str | None = Field(
        default=None,
        description=(
            "The fingerprint the addressed analysis stored for this aspect's bundle (`AspectAnalysis.bundle_fingerprint`) "
            "— what the paid call read of this aspect; the generation's own `bundle_fingerprint` is the whole campaign "
            "bundle's. None when addressed by campaign, since no generation is being spoken about."
        ),
    )
    reproduces_generation: bool | None = Field(
        default=None,
        description=(
            "Whether the re-assembled bundle IS the one the addressed analysis was generated over: its fingerprint "
            "equals `recorded_fingerprint`. Prior insights are read as of the instant the "
            "analysis's bundle was assembled, so an insight minted afterwards — its own included — does not move this. "
            "False means the bundle below explains today's inputs and not that generation's; `mismatch_cause` says "
            "why. None when addressed by campaign. Stated rather than "
            "hedged in prose because a reader diagnosing a generator defect from its input has to "
            "know whether the input is the one that produced the defect."
        ),
    )
    recorded_bundle_schema_version: int | None = Field(
        default=None,
        description=(
            "The bundle schema version the addressed generation ran over, as its provenance recorded it. None "
            "when addressed by campaign."
        ),
    )
    recorded_host_declarations_digest: str | None = Field(
        default=None,
        description=(
            "The host declarations digest the addressed generation ran over, as its provenance recorded it. None "
            "when addressed by campaign."
        ),
    )
    mismatch_cause: Literal["package_shape", "host_declarations", "evidence"] | None = Field(
        default=None,
        description=(
            "Why the re-assembly does not reproduce the generation, set exactly when `reproduces_generation` is "
            "False. The two fingerprints are compared in the recorded one's version, so a newer fingerprint version "
            "is never a cause. Against a `v3:` record, which hashes the evidence alone: `host_declarations` when "
            "`host_declarations_digest` differs from the recorded one (the host changed which sweepables or world "
            "dimensions it declares), else `evidence`: the inputs moved — a run archived, a result added, deleted "
            "or rescored, the declaration edited, an insight the generation read since deleted or superseded, the "
            "analysis that minted one archived; never `package_shape`, since no shape and no statistic is hashed. "
            "Against a `v2:` record, which hashes the bundle's own document: `package_shape` when the bundle "
            "`schema_version` differs from the recorded one, so this build digests the same evidence differently "
            "(when the host declarations differ too, this still wins); `host_declarations` when the version agrees "
            "and the digest does not; `evidence` when both agree, so the inputs moved, or a host declaration the "
            "digest does not cover (a measure, a bar, prose) changed, or this build computes a statistic the record "
            "hashed another way: a `v2:` pre-image is frozen in its fields, not in its formulas, so against a `v2:` "
            "record `evidence` is not proof that an input moved. Against a record of a version this build does "
            "not compute: `package_shape`."
        ),
    )
    bundle: AnalysisContextBundle = Field(description="The assembled bundle itself, whole.")

    @classmethod
    def over(
        cls,
        bundle: AnalysisContextBundle,
        *,
        analysis_id: str | None = None,
        recorded_fingerprint: str | None = None,
        recorded_schema_version: int | None = None,
        recorded_host_declarations_digest: str | None = None,
    ) -> BundleInspection:
        """Wrap an assembled bundle, computing its fingerprint, the comparison and, on a mismatch, its cause.

        :param bundle: The freshly assembled bundle to project.
        :param analysis_id: The analysis the caller addressed, when they addressed one.
        :param recorded_fingerprint: That analysis's stored ``bundle_fingerprint``.
        :param recorded_schema_version: That analysis's stored ``bundle_schema_version``; None when it recorded none.
        :param recorded_host_declarations_digest: That analysis's stored ``host_declarations_digest``; None when it
            recorded none.
        :return: The inspection payload, with ``reproduces_generation`` set exactly when
            a recorded fingerprint was supplied to compare against, and ``mismatch_cause``
            exactly when that comparison is False.
        """
        # Like with like: the bundle's fingerprint in the recorded one's version, so a version is never what differs.
        fingerprint = bundle.fingerprint(like=recorded_fingerprint)
        reproduces = None if recorded_fingerprint is None else fingerprint == recorded_fingerprint
        cause: Literal["package_shape", "host_declarations", "evidence"] | None = None
        if reproduces is False:
            assert recorded_fingerprint is not None
            if not _known_fingerprint(recorded_fingerprint):
                # A version this build does not compute: the package moved, and nothing says the evidence did.
                cause = "package_shape"
            elif recorded_fingerprint.startswith(FINGERPRINT_PREFIX):
                # Over the evidence alone: the bundle's shape is no part of it, so only what was read can differ.
                differs = recorded_host_declarations_digest != bundle.host_declarations_digest
                cause = "host_declarations" if differs else "evidence"
            elif recorded_schema_version != bundle.schema_version:
                cause = "package_shape"
            elif recorded_host_declarations_digest != bundle.host_declarations_digest:
                cause = "host_declarations"
            else:
                cause = "evidence"
        return cls(
            campaign_id=bundle.campaign_id,
            scope_id=bundle.scope_id,
            fingerprint=fingerprint,
            analysis_id=analysis_id,
            recorded_fingerprint=recorded_fingerprint,
            reproduces_generation=reproduces,
            recorded_bundle_schema_version=recorded_schema_version,
            recorded_host_declarations_digest=recorded_host_declarations_digest,
            mismatch_cause=cause,
            bundle=bundle,
        )


class GoalCheckProofReading(EvalDocumentModel):
    """Whether one goal check the campaign's runs graded was shown to beat doing nothing."""

    check: str = Field(min_length=1, description="The goal check, as its template states it.")
    measure_id: str = Field(min_length=1, description="The measure its pass rate is read as: `goal_state:<check>`.")
    proof: GoalCheckProof = Field(
        description=(
            "`proven` only when every run that graded it recorded it proven at launch; `refuted` when any recorded "
            "its control does not discriminate; otherwise `unproven` — including a run that recorded no proof."
        )
    )
    runs: int = Field(ge=1, description="Member runs that graded it, or for a refused check, that refused it.")
    unrecorded: int = Field(
        ge=0,
        description=(
            "Of those, runs that recorded no proofs (runs their host assembled without a launch) — read as "
            "unproven, never as proven."
        ),
    )
    stale: int = Field(
        default=0,
        ge=0,
        description=(
            "Of those, runs that recorded it `proven` under an earlier proof rule (`GOAL_CHECK_PROOF_RULES` has "
            "moved since they launched) — read as unproven, and needing a new launch to be proven again."
        ),
    )
    refused: str | None = Field(
        default=None,
        description=(
            "Why the grammar refused the check when a member run launched, for a check a template stored before "
            "the rule still carried: those runs graded it on no cell (their cells are not rig faults for it), so "
            "it has no pass rate there and its proof is `refuted`. None for a check every run could grade."
        ),
    )


def host_declarations_digest(profile: HostProfile) -> str:
    """sha256 of the host declarations that partition observations — derived, so no host has a counter to forget.

    A host's apparatus sweepable is a dimension of every observation's apparatus class, and so of the bundle
    fingerprint, and the same holds for a world dimension; a lever is a coordinate of every arm. A host adding,
    removing or renaming one moves every fingerprint over unchanged runs, and the package's own versions
    cannot say so — they are the package's. This digest is computed from the registry the bundle was assembled
    under, so it moves exactly when those declarations do: each sweepable's name, role, blank rule (whether
    a blank means "never recorded", which decides whether a level can be compared at all) and whether it is a
    dimension of the rig at all (:attr:`~threetears.evals.kernel.host.sweepables.Sweepable.rig_dimension`: an
    apparatus input carrying ``no_rig_coordinate`` splits no cell), and each world
    dimension's name. The core's declarations are in it too, because the registry a host extends carries them;
    a core change also moves :attr:`AnalysisContextBundle.schema_version`, which is read first.

    What it does not cover: a reader callable's behaviour (code, not a declaration), and the host's measure and
    bar registries, which describe readings rather than partitioning them. Nor a coordinate carrying
    :attr:`~threetears.evals.kernel.host.sweepables.Sweepable.no_confound` (the engine's ``replicate``): it partitions
    only the runs that recorded it, so the partition it makes is carried by the runs themselves, and a bundle of runs
    that never set it was partitioned exactly as it was before the declaration existed.

    :param profile: The host profile a bundle is assembled under.
    :return: A 64-character lowercase hex digest.
    """
    sweepables = sorted(
        (declared.name, declared.role, declared.indeterminate_when_blank, declared.rig_dimension)
        for declared in profile.sweepables.declarations
        if declared.no_confound is None
    )
    world = sorted(profile.world.names) if profile.world is not None else []
    return canonical_digest(
        {
            "sweepables": [
                {"name": name, "role": role, "indeterminate_when_blank": blank, "rig_dimension": rig}
                for name, role, blank, rig in sweepables
            ],
            "world": world,
        }
    )


__all__ = [
    "LEVEL_TEXT_CHARS",
    "LeverFacts",
    "ASPECT_BUNDLE_SHAPE",
    "AliasedFactors",
    "AnalysisContextBundle",
    "ArmMechanismReading",
    "ArmCases",
    "ArmCostSources",
    "ArmPricing",
    "ArmServedModel",
    "BundleInspection",
    "CANDIDATE_SERVED_MODEL_CONFOUND",
    "CaseOutcomes",
    "CellCoordinate",
    "ComparedCell",
    "ComparisonFamily",
    "ComparisonReading",
    "ComparisonVerdict",
    "Confound",
    "CriterionKind",
    "DeclaredCellCoverage",
    "DeclaredCrossing",
    "DeclaredLevelCoverage",
    "DescriptiveContrast",
    "DesignArm",
    "FINGERPRINT_PREFIX",
    "FLOOR_COST_MEASURE",
    "FactorPairCell",
    "FactorPairPivot",
    "FactorPairScan",
    "FamilyComparison",
    "FloorContrast",
    "FloorContrastReading",
    "GoalCheckProofReading",
    "HeldFixedReading",
    "INTERACTION_ALIASING_UNCHECKED",
    "JUDGED_OFF_RANKING_REASON",
    "JudgeChange",
    "JudgeDriftLink",
    "JudgeIdentityLevel",
    "JudgedArm",
    "JudgedMeasure",
    "CostSourceSpend",
    "LateCriterion",
    "LeverCoverageInput",
    "MeasureMovement",
    "MechanismCheck",
    "MechanismUncheckedReason",
    "MeritTier",
    "MovementDirection",
    "MultipleComparisons",
    "NEGATIVE_VALUE_IDS_SHOWN",
    "NO_AXIS_EXPLORATORY",
    "NO_DESIGN_EXPLORATORY",
    "NO_QUESTION_EXPLORATORY",
    "NegativeValues",
    "OBSERVED_MECHANISMS",
    "OBSERVED_MECHANISM_PREFIX",
    "PairingCorrelation",
    "QuestionScope",
    "REASONING_SHARE_DIVERGENCE",
    "ReadingScope",
    "RealizedDesign",
    "RoleUnanswered",
    "RunApparatus",
    "RunSummary",
    "SEPARATED_VERDICTS",
    "SERVED_MODEL_CONFOUNDS",
    "SERVED_MODEL_PREFIX",
    "ScopeDivergence",
    "ShortCell",
    "TRIAL_PASS_NAME",
    "TelemetryRollup",
    "TokenRollup",
    "UNDECIDED_CONFOUND_PREFIX",
    "UNVERIFIED_FOLD_PREFIX",
    "UnexercisedFactor",
    "VerdictOrder",
    "WholeSwing",
    "asks_a_question",
    "evidence_digest",
    "exploratory_disclosure",
    "fingerprint_digest",
    "host_declarations_digest",
    "late_criteria",
    "observed_mechanism_key",
    "question_axes",
    "refuse_a_bundle_of_another_shape",
    "unnamed_axes",
]
