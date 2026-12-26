"""The decision surface — the campaign's per-cell numbers, as code computed them.

An analysis has two layers, and this module is the one no model writes. The interpretation — the
report, the findings' verdicts — is prose, and whether it is right is an eval's question. The
numbers it rests on are arithmetic over the campaign's cells, and a number a model transcribes
reaches the reader with the same authority as one code computed while nothing checks it. So the
per-cell numbers are computed once, at bundle assembly, and frozen onto the analysis here.

**Every number on the page resolves here.** A finding's evidence rows, chart payloads, merit claims
and caveat magnitudes name a cell and a measure, and code fills the figure from these facts
(:mod:`threetears.evals.analysis.references`).

**Persisted: the facts. Derived: the table.** A :class:`CellFacts` holds everything measured in one
cell — every measure, every judged dimension, its replication, the notes on its runs — and nothing
about how to present it. Which arms group together, their order, and which measures stand in for
cost and latency (read off each measure's frozen ``merit_axis``) are derived on every read, once,
by the report (:mod:`threetears.evals.analysis.report`), and served to every surface — so a reader can pivot
without a stored table deciding for them, and no two surfaces derive it differently. That is the
same line :mod:`threetears.evals.analysis.arms` draws, for the same reason.

**Every measure is kept, not only the ones a surface shows today**, because a reference the
interpretation makes — a measure at a cell — must resolve against the analysis it was written in,
and the bundle it was written over is not stored (only its fingerprint is).

A leaf module: the analysis models import it, so it imports neither them nor the bundle.
"""

from __future__ import annotations

from typing import Literal, NamedTuple

from pydantic import Field, field_validator, model_validator

from threetears.evals.kernel.analysis_measures import BarAdjudication, MeasureCollection
from threetears.evals.kernel.metrics import (
    METRIC_DESCRIPTORS,
    MeasurePopulation,
    MeasureScale,
    MeritAxis,
    measure_title,
)
from threetears.evals.schema.base import EvalDocumentModel
from threetears.evals.kernel.evidence_tiers import JudgedEvidenceTier
from threetears.evals.schema.models import DimName, RubricAxis


class PredictionPoweredReading(EvalDocumentModel):
    """A judged dimension's mean in one cell re-estimated with people's labels (#598) — beside the judge's, never for it.

    Prediction-powered inference (Angelopoulos et al., 2023): the judge's mean over every scored observation plus
    the rectifier, the mean of ``person - judge`` over the observations people rated. The judge's bias is measured
    on the labelled results and subtracted, so the interval stays valid when the judge is biased — at the price of
    the width the labelled results' spread costs. Computed by
    :func:`threetears.evals.analysis.stats.prediction_powered_mean`; clustered by case like every other interval.
    """

    n_labelled: int = Field(
        ge=1,
        description=(
            "Observations among the judged scores that a person also rated on this dimension; one where several "
            "people rated it, their mean taken."
        ),
    )
    n_labelled_cases: int = Field(ge=1, description="Distinct test cases behind the labelled observations.")
    min_labelled: int = Field(
        ge=1,
        description=(
            "The fewest labelled observations the estimate is stated from "
            "(`threetears.evals.analysis.stats.PPI_MIN_LABELLED_RESULTS`), frozen beside it."
        ),
    )
    mean: float | None = Field(
        default=None,
        description=(
            "The judge's mean plus the rectifier, on the dimension's own scale — the estimate of the mean people "
            "would have given. None = not available: fewer than `min_labelled` labelled observations."
        ),
    )
    rectifier: float | None = Field(
        default=None,
        description=(
            "The mean of person minus judge over the labelled observations: the judge's bias as people measured it. "
            "None where `mean` is."
        ),
    )
    sem: float | None = Field(
        default=None,
        description=(
            "Standard error of `mean`, cluster-robust over the test cases, read on `n_labelled_cases - 1` degrees of "
            "freedom. None where `mean` is, and below two labelled cases."
        ),
    )
    ci_low: float | None = Field(default=None, description="The interval's lower end at 95%; None where `sem` is.")
    ci_high: float | None = Field(default=None, description="The interval's upper end at 95%; None where `sem` is.")
    unavailable_reason: str | None = Field(
        default=None, description="Why `mean` is None, in a sentence to quote; None when it is stated."
    )

    @model_validator(mode="after")
    def _stated_or_explained(self) -> PredictionPoweredReading:
        """A missing estimate says why, and a stated one carries no reason."""
        if (self.mean is None) == (self.unavailable_reason is None):
            raise ValueError("exactly one of mean / unavailable_reason must be set")
        return self


class JudgedReading(EvalDocumentModel):
    """One judged dimension's scores in one cell.

    Kept beside the measures rather than inside them because a judged dimension is not a measure:
    it never ranks, and it reaches the bundle through the score projection, where its name
    survives, rather than through the measure walk, where it does not.
    """

    dimension: DimName = Field(min_length=1, description="The dimension, spelled exactly as the judge stamped it.")
    mean: float | None = Field(default=None, description="Mean score on the dimension's own scale. None when n is 0.")
    sem: float | None = Field(
        default=None, description="Standard error of that mean, over the test cases. None below two cases."
    )
    n: int = Field(ge=0, description="Scores contributing to the mean — one per scored, non-faulted observation.")
    n_independent: int = Field(ge=0, description="Distinct test cases behind those scores.")
    case_means: list[float] | None = Field(
        default=None,
        description=(
            "Each test case's mean over its observations, ascending, recorded only below 5 cases (the chart band "
            "floor): a chart draws these as points rather than an interval band there. None at 5 cases or more."
        ),
    )
    n_infra_excluded: int = Field(
        default=0, ge=0, description="Scores on observations the harness faulted, left out of n and the mean."
    )
    n_cannot_tell: int = Field(
        default=0,
        ge=0,
        description="Observations the judge could not score on this dimension, left out of n and the mean.",
    )
    evidence_tier: JudgedEvidenceTier = Field(
        description=(
            "What these scores can bear, decided by code from the judge's measured reliability "
            "(`threetears.evals.kernel.evidence_tiers`): the weakest tier among the judges that served them. "
            "`undetermined` when the evidence decides no tier — never a default standing in for one."
        )
    )
    prediction_powered: PredictionPoweredReading | None = Field(
        default=None,
        description=(
            "The same mean re-estimated with people's calibration ratings of some of these observations "
            "(prediction-powered inference), beside the judge-only `mean` and never replacing it. None when no "
            "person rated any of them on this dimension."
        ),
    )


class MeasureFacts(EvalDocumentModel):
    """What one measure IS, frozen beside its values — the catalogue entry a reader needs to read them.

    Frozen rather than looked up at render for two reasons: a browser has no measure registry to
    ask, and a registry edit after generation would otherwise change how an old analysis's numbers
    read — which axis a measure counts on, which end is better — under an interpretation written
    against the old description.
    """

    reader_name: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "What a reader calls the measure — what a table header, chart title or axis label prints in place of its "
            "key. None for a measure nothing describes; a surface then prints the key."
        ),
    )
    unit: str | None = Field(default=None, description="The measure's unit, e.g. 'ms' or 'usd'. None when unitless.")
    merit_axis: MeritAxis | None = Field(
        default=None,
        description="Which axis of merit the measure is read on — how a surface picks its cost and latency columns.",
    )
    higher_is_better: bool | None = Field(
        default=None, description="Which end is better. None for a categorical measure."
    )
    materiality_threshold: float | None = Field(
        default=None,
        ge=0.0,
        description=(
            "The magnitude, in the measure's unit, below which a difference between two cells is labelled "
            "immaterial. None when the host declared none, and every difference is then material."
        ),
    )
    subject_spend: bool = Field(
        default=False,
        description=(
            "True for a spend measure read in a judge-kind campaign, where it is the subject's own spend and a "
            "heading does not call it measuring spend."
        ),
    )
    population: MeasurePopulation | None = Field(
        default=None,
        description=(
            "The population the measure declares, when it declares one; every cell's summary states the population "
            "it was actually computed over."
        ),
    )
    scale: MeasureScale | None = Field(
        default=None,
        description=(
            "`interval` when the measure's zero is arbitrary, so a chart states no relative change in it; `ratio` "
            "when it is none of it; None when undeclared."
        ),
    )
    guardrail: bool = Field(
        default=False,
        description=(
            "True when the host declared the measure a guardrail: something the arm must not get worse on, never "
            "an optimizing reading. False otherwise."
        ),
    )


class JudgedDimensionFacts(EvalDocumentModel):
    """What one judged dimension IS, frozen beside its scores — :class:`MeasureFacts`' judged sibling.

    A reference to a judged score needs its polarity to say whether a move improved anything and
    its scale to draw it, and the judge configuration that declared both is not stored with the
    analysis. A judged dimension's merit axis is always quality — a judge scores how good an
    output is — so none is stored.
    """

    higher_is_better: bool = Field(default=True, description="Which end of the scale is better.")
    value_range: tuple[float, float] | None = Field(
        default=None, description="The scale the scores are on, when declared."
    )
    nonnegative: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description=(
            "True where the reading is declared never below zero with no range (a claim count per unit), so an "
            "interval on a mean of it is drawn no lower than zero; False (left out) otherwise."
        ),
    )
    scale: MeasureScale | None = Field(
        default=None,
        description=(
            "`interval` for a 1-5 score, whose zero is below the scale, so no chart states a relative change in "
            "it; `ratio` for a pass rate. None when undeclared."
        ),
    )
    axis: RubricAxis | None = Field(
        default=None,
        description=(
            "`boundary` when any score on the dimension was judged as a boundary dimension — a guardrail, never "
            "averaged with capability — else `capability`."
        ),
    )

    @property
    def interval_floor(self) -> float | None:
        """The lowest an interval on a mean of the reading may reach where it declares no range: zero where it is
        never below zero (:attr:`nonnegative`), else None, as a measure's
        (:attr:`~threetears.evals.kernel.metrics.MetricDescriptor.interval_floor`)."""
        return 0.0 if self.nonnegative else None


#: The fewest distinct cases a stratum holds before its figures are read on their own. Below it a
#: stratum's figures are still stated, with their intervals and n, and the report says the stratum is too
#: small to read: at ten cases a 90% rate's Wilson interval runs from about 60% to 98%, which is the floor
#: the classifier guide sets per label (``docs/building-an-inventory.md``, "How many cases"). Flagged, never a
#: reason to leave a stratum out.
STRATUM_MIN_CASES = 10


def _no_turn_delivered(n_observations: int, n_infra_excluded: int, n_no_turn: int) -> bool:
    """Whether no observation the harness did not fault took a turn — every one a failure that took none.

    The one reading of the counts :attr:`CellFacts.all_failed` and :attr:`StratumFacts.all_failed` share.
    False when nothing was counted at all (every observation faulted).
    """
    if not n_no_turn:
        return False
    return n_observations - n_infra_excluded - n_no_turn == 0


def _check_failures_fit(n_observations: int, n_infra_excluded: int, n_candidate_failed: int, n_no_turn: int) -> None:
    """Refuse failure counts that cannot come from the observations they partition.

    :raises ValueError: The faulted and failed counts sum to more than ``n_observations``, or more failures took no
        turn than failed at all.
    """
    if n_infra_excluded + n_candidate_failed > n_observations:
        raise ValueError(
            f"{n_infra_excluded} faulted and {n_candidate_failed} failed observations cannot come from "
            f"{n_observations}: a result is faulted, failed or neither, never two of them"
        )
    if n_no_turn > n_candidate_failed:
        raise ValueError(
            f"{n_no_turn} failures that took no turn cannot come from {n_candidate_failed} failures: they are a "
            "subset of them"
        )


#: How :attr:`CellFacts.n_no_turn` and :attr:`StratumFacts.n_no_turn` read.
_N_NO_TURN = (
    "Of `n_candidate_failed`, the failures that took no turn — the candidate's model refused or errored before "
    "delivering one (`delivered_a_turn` is False) — left out of every cost and latency measure, which "
    "describe the turns the candidate took. A failure that took a turn (its budget ended it, its output cap "
    "cut it, its deadline struck mid-call, its model failed after delivered turns) is not here: its time and "
    "spend stay in."
)

#: How :attr:`CellFacts.n_candidate_failed` and :attr:`StratumFacts.n_candidate_failed` read.
_N_CANDIDATE_FAILED = (
    "Observations the candidate failed (`classify_result`'s `candidate_fail`), for any cause: counted against "
    "the arm in every rate, bar and judged score below."
)


class StratumFacts(EvalDocumentModel):
    """Everything measured in one stratum of one cell — the cell's figures again, over one kind of case.

    The same population and the same rules as the cell's own: the stratum's results are a subset of the
    cell's, summarised by the walk that summarised the cell (classifier per-label statistics included,
    derived from the stratum's own confusion matrix) and judged by the same transposition. So a stratum's
    figure and the cell's pooled figure differ only in which observations they read.
    """

    stratum: str | None = Field(
        description=(
            "The stratum the cases declare (`EvalTestCase.stratum`). None for the cases in this cell that declare "
            "none — or whose case document no longer resolves, so nothing can say which stratum they were — kept "
            "as their own entry so the strata still add up to the cell."
        ),
    )
    n_observations: int = Field(
        ge=1, description="Observations of this stratum's cases in the cell, over every repeat — faulted ones included."
    )
    n_cases: int = Field(
        ge=1,
        description=(
            f"Distinct cases behind those observations — the independent draws every figure here rests on. Below "
            f"{STRATUM_MIN_CASES} the stratum is too small to read on its own: its figures are stated, and its "
            "intervals are wide."
        ),
    )
    n_infra_excluded: int = Field(
        default=0, ge=0, description="Observations the harness faulted, excluded from every value below."
    )
    n_candidate_failed: int = Field(default=0, ge=0, description=_N_CANDIDATE_FAILED)
    n_no_turn: int = Field(default=0, ge=0, description=_N_NO_TURN)
    measures: MeasureCollection = Field(
        default_factory=MeasureCollection,
        description="Every measure over the stratum's observations, by the cell's own rules.",
    )
    judged: list[JudgedReading] = Field(
        default_factory=list, description="Every judged dimension scored in this stratum, sorted by dimension."
    )

    @property
    def all_failed(self) -> bool:
        """Whether no result of the stratum the harness did not fault took a turn — see :attr:`CellFacts.all_failed`."""
        return _no_turn_delivered(self.n_observations, self.n_infra_excluded, self.n_no_turn)

    @model_validator(mode="after")
    def _failures_fit(self) -> StratumFacts:
        """Refuse failure counts the stratum cannot hold — see :meth:`CellFacts._failures_fit`."""
        _check_failures_fit(self.n_observations, self.n_infra_excluded, self.n_candidate_failed, self.n_no_turn)
        return self


class CellFacts(EvalDocumentModel):
    """Everything measured in one cell — one arm, under one rig.

    The population is the cell's observations the harness did not fault, the same one every bar is
    adjudicated over, so a measure read here and a bar verdict on the same cell describe the same
    observations. How many were left out is stated beside them rather than folded in.

    **A cost or latency measure is read over fewer: the turns the candidate took**
    (:func:`~threetears.evals.kernel.result_condition.delivered_a_turn`). Every candidate failure is a
    result of the arm, and every rate, bar and judged score counts it against the arm; but a call the model
    refused or errored on straight away took no turn, so its round trip is not a turn's latency and its
    empty usage not a spend anyone observed. Averaged in, a classifier arm whose every call was refused
    read 53 ms and $0 on the surface — the fastest, cheapest arm — and nothing said its every result had
    failed. A failure that took a turn — ended by the turn budget, cut by the output cap, struck by the
    deadline mid-call, or a model failure after delivered turns — stays in: its time and spend are what
    failing cost the arm. So both are counted
    here (``n_candidate_failed``, and the ``n_no_turn`` of them left out of cost and latency), and a cell
    where no result took a turn says so (:attr:`all_failed`) where it would otherwise have no cost or
    latency reading and look merely unmeasured.
    """

    variant_key: str = Field(min_length=1, description="The arm's variant — its key into the analysis's variant_index.")
    apparatus_class_id: str = Field(
        min_length=1, description="The rig it was measured under — the other half of its cell."
    )
    run_ids: list[str] = Field(min_length=1, description="The member runs whose observations this cell pooled, sorted.")
    n_observations: int = Field(
        ge=1, description="Observations pooled here, over every case and every repeat — faulted ones included."
    )
    n_cases: int | None = Field(
        default=None,
        ge=1,
        description="Distinct cases those observations exercised — the independent draws. None when a case is unrecorded.",
    )
    repeats_per_case_min: int | None = Field(default=None, ge=1, description="Fewest times any one case ran here.")
    repeats_per_case_max: int | None = Field(default=None, ge=1, description="Most times any one case ran here.")
    n_infra_excluded: int = Field(
        default=0, ge=0, description="Observations the harness faulted, excluded from every value below."
    )
    n_candidate_failed: int = Field(default=0, ge=0, description=_N_CANDIDATE_FAILED)
    n_no_turn: int = Field(default=0, ge=0, description=_N_NO_TURN)
    measures: MeasureCollection = Field(
        default_factory=MeasureCollection,
        description=(
            "Every measure over the cell's non-faulted observations — a cost or latency measure over the turns the "
            "candidate took, leaving out the `n_no_turn` failures that took none."
        ),
    )
    judged: list[JudgedReading] = Field(
        default_factory=list, description="Every judged dimension scored in this cell, sorted by dimension."
    )
    short_runs: dict[str, str] = Field(
        default_factory=dict,
        description="Member runs of this cell that ran short of their design, each with the bundle's sentence saying how.",
    )
    incomplete_runs: dict[str, str] = Field(
        default_factory=dict, description="Member runs of this cell that did not complete, each with its status."
    )
    strata: list[StratumFacts] = Field(
        default_factory=list,
        description=(
            "The cell read again per stratum of its cases, beside the pooled figures above: named strata in name "
            "order, then the cases that declare none, when some do. Every observation of the cell is in exactly "
            "one entry. Empty when none of the cell's cases declares a stratum, and on a time-axis position, whose "
            "cells are not broken down by stratum."
        ),
    )

    @property
    def all_failed(self) -> bool:
        """Whether no result of this cell the harness did not fault took a turn — each one a failure that took none.

        Such a cell carries no cost or latency reading, and that absence is not "unmeasured": every result
        it holds is a failure, which its rates and bars count. Derived from the counts rather than stored,
        so it cannot disagree with them. A cell whose every result failed but some took a turn (its budget
        ended them) is not ``all_failed``: it has the cost and latency of those turns to state, and
        ``n_candidate_failed`` says every result failed. False when no result was counted at all (every one
        faulted, which ``n_infra_excluded`` says), and when the count was not kept (``n_no_turn`` None).
        """
        return _no_turn_delivered(self.n_observations, self.n_infra_excluded, self.n_no_turn)

    @model_validator(mode="after")
    def _failures_fit(self) -> CellFacts:
        """Refuse failure counts the cell cannot hold.

        A result is faulted, failed or neither (``classify_result``), so the faulted and failed counts
        together are at most the observations; the failures that took no turn are some of the failures; and
        the two failure counts are kept together or not at all. A cell claiming otherwise is describing a
        population that does not exist.

        :raises ValueError: Any of those does not hold.
        """
        _check_failures_fit(self.n_observations, self.n_infra_excluded, self.n_candidate_failed, self.n_no_turn)
        return self

    @field_validator("strata")
    @classmethod
    def _strata_are_distinct_and_named(cls, strata: list[StratumFacts]) -> list[StratumFacts]:
        """Refuse a stratum listed twice, or a breakdown whose only entry is the cases that declare none.

        :raises ValueError: Two entries share a stratum, or every entry is the undeclared one — a cell none of
            whose cases declares a stratum is not broken down at all, and says so by an empty list.
        """
        names = [stratum.stratum for stratum in strata]
        if len(set(names)) != len(names):
            raise ValueError(f"a cell lists each stratum once; got {names}")
        if strata and all(name is None for name in names):
            raise ValueError("a cell whose cases declare no stratum carries no strata, not one undeclared stratum")
        return strata

    @model_validator(mode="after")
    def _strata_add_up_to_the_cell(self) -> CellFacts:
        """Refuse strata that do not partition the cell's observations and cases.

        A stratum left out would leave its observations in the pooled figure and in no stratum, and a
        reader adding the strata up would meet a cell larger than its parts with nothing saying why.

        :raises ValueError: The strata's observations, faulted observations, failed observations or cases do not
            sum to the cell's.
        """
        if not self.strata:
            return self
        if sum(stratum.n_observations for stratum in self.strata) != self.n_observations:
            raise ValueError("a cell's strata hold every one of its observations, each in one stratum")
        if sum(stratum.n_infra_excluded for stratum in self.strata) != self.n_infra_excluded:
            raise ValueError("a cell's strata hold every one of its faulted observations, each in one stratum")
        for name, total, counts in (
            ("failed", self.n_candidate_failed, [stratum.n_candidate_failed for stratum in self.strata]),
            ("no-turn", self.n_no_turn, [stratum.n_no_turn for stratum in self.strata]),
        ):
            if total is None:
                if any(count is not None for count in counts):
                    raise ValueError(f"a cell that kept no {name} count has strata that kept none either")
            elif None in counts or sum(count or 0 for count in counts) != total:
                raise ValueError(f"a cell's strata hold every one of its {name} observations, each in one stratum")
        if self.n_cases is not None and sum(stratum.n_cases for stratum in self.strata) != self.n_cases:
            raise ValueError("a cell's strata hold every one of its cases, each in one stratum")
        return self


def all_failed_sentence(n_all_failed: int, n_cells: int, *, code_raised: bool = False) -> str:
    """The one sentence every surface says about cells where no result took a turn (:attr:`CellFacts.all_failed`).

    Stated once, here, because two readers say it — the bundle the analysis is written from, and the
    decision-surface table every report renders — and a rewording in one would leave them describing one
    cell two ways. The sentence names no cell: the bundle lists the cells beside it, and the table names
    their arms after it when only some cells failed.

    :param n_all_failed: The cells where no result took a turn, at least one.
    :param n_cells: The cells on the surface.
    :param code_raised: Whether every such cell's failures were the candidate's own code raising, which the sentence
        then names, never its model.
    :return: The sentence.
    """
    cause = (
        "the candidate's own code raised while handling the reply"
        if code_raised
        else "the candidate's model refused or errored"
    )
    if n_all_failed == n_cells:
        return (
            f"Every result failed: {cause} on every call and took no turn, so there "
            "is no cost or latency to read — not a fast, free arm — and every failure counts against its arm in "
            "each rate, bar and judged score."
        )
    return (
        f"Every result failed in {n_all_failed} of {n_cells} cells: {cause} on "
        "every call there and took no turn, so those cells have no cost or latency to read — not a fast, free arm "
        "— and every failure counts against its arm in each rate, bar and judged score."
    )


class EarlierControl(EvalDocumentModel):
    """The declared control's cells under an earlier identity predicate — the control as it ran, never a rival arm.

    Stamped keys are never re-derived, so once the identity predicate changes how a lever map is digested, the
    control's runs from before the change carry one key and its runs from after carry another. Both are the
    declared control (:func:`~threetears.evals.kernel.declaration.resolve_control_arm` names both), but a
    cell is one key, so the two sets of cells stay apart: the control ARM is the cells under the build's own
    predicate, and these are the cells under the earlier one. Pooling them would put observations keyed by two
    predicates into one number; contrasting them would compare the control with itself under another digest and
    let a reader report the control "not separated" from the control. So they are named, kept out of every
    contrast, guardrail and adoption check, never a contestant on the frontier (its point is marked and is in no
    dominance test, never the pick and never a cost tie), and said once. A marginal comparison, read over every run
    rather than against the control, still counts them, at the control's level of each lever, as it counts any cell
    there.
    """

    variant_key: str = Field(min_length=1, description="The key the control's earlier cells carry: the stored key.")
    identity_version: int = Field(ge=1, description="The identity predicate that stamped them.")
    run_ids: list[str] = Field(min_length=1, description="The member runs whose cells carry it, sorted.")
    disclosure: str = Field(
        min_length=1,
        description=(
            "That the control's cells split across two identity predicates, which are its arm, and that the "
            "control's numbers are the current predicate's cells only — in the words a reader is shown."
        ),
    )


def earlier_control_mark(earlier: EarlierControl) -> str:
    """What a surface appends to the label of a cell the earlier predicate stamped for the control.

    Said beside the arm's own name, as a second rig is (``@ rig <digest>``), because the levels are the
    control's and only the predicate differs.

    :param earlier: The control's cells under the earlier predicate.
    :return: The mark.
    """
    return f"the control under identity predicate v{earlier.identity_version}"


#: What a campaign's time positions are: the builds a host labels (``release``), or the UTC days its runs
#: started on (``date``).
TimeAxisBasis = Literal["release", "date"]


class TimePosition(EvalDocumentModel):
    """One point on a campaign's time axis — the runs at one build or on one day, and what they measured.

    ``cells`` are computed exactly as the surface's own cells are, over this position's runs alone: the same
    pooling, the same non-faulted population and the same judged transposition, so a cell's reading here and
    its reading on the whole surface are one rule applied to two sets of observations.
    """

    key: str = Field(
        min_length=1, description="The position's name: the build's label value, or the day as YYYY-MM-DD."
    )
    first_run_at: str = Field(description="When the earliest run at this position was created, ISO-8601.")
    last_run_at: str = Field(description="When the latest run at this position was created, ISO-8601.")
    run_ids: list[str] = Field(min_length=1, description="The runs at this position that measured something, sorted.")
    cells: list[CellFacts] = Field(
        min_length=1,
        description=(
            "Every cell measured at this position, in the decision surface's row order (see `DecisionSurface.cells`). "
            "At a position where only the control's earlier-predicate cells ran, they lead as its reference."
        ),
    )
    control_disclosure: str | None = Field(
        default=None,
        description=(
            "Set where this position holds the control's cells under an earlier identity predicate "
            "(`DecisionSurface.earlier_control`): which cells are the control here, and that they are not the "
            "control arm the surface's numbers are read against. None everywhere else."
        ),
    )


class TimeAxis(EvalDocumentModel):
    """The campaign's runs placed in time — present only when they span two builds or two days.

    **Ordered by when each position first ran**, never by its name: a build label is the host's string and
    nothing here can sort it ("0.10" against "0.9"), while the order the runs happened in is a fact every run
    records. A date axis is in calendar order by the same rule.
    """

    basis: TimeAxisBasis = Field(
        description=(
            "`release` when the positions are the builds the host labels; `date` when they are the UTC days the "
            "runs started on — the fallback when the host labels no build, a run recorded none, or every run "
            "recorded the same one."
        )
    )
    release_label: str | None = Field(
        default=None,
        description="The host label the positions name, on a `release` axis; None on a `date` axis.",
    )
    basis_reason: str | None = Field(
        default=None,
        description=(
            "Why the positions are days rather than builds, on a `date` axis — the host labels no build, every run "
            "recorded the same one, or which runs recorded none — so a fallback from builds to days is stated "
            "rather than silent. None on a `release` axis, which needs no reason."
        ),
    )
    positions: list[TimePosition] = Field(
        min_length=2, description="The positions, earliest first. Two or more, or there is no axis."
    )

    @field_validator("positions")
    @classmethod
    def _positions_are_distinct(cls, positions: list[TimePosition]) -> list[TimePosition]:
        """Refuse two positions under one name — a reader could not tell which point is which."""
        keys = [position.key for position in positions]
        if repeated := sorted({key for key in keys if keys.count(key) > 1}):
            raise ValueError(f"time positions must be distinct; repeated: {', '.join(repeated)}")
        return positions

    @model_validator(mode="after")
    def _release_names_its_label(self) -> TimeAxis:
        """A release axis says which label it reads, and a date axis reads none."""
        if (self.basis == "release") != (self.release_label is not None):
            raise ValueError("a `release` time axis names its release_label, and a `date` axis names none")
        return self

    @model_validator(mode="after")
    def _a_date_axis_says_why_it_is_not_builds(self) -> TimeAxis:
        """A `date` axis states why it fell back from builds, and a `release` axis states no fallback.

        Days are the fallback, and a host that labels its builds reads a date axis as its builds unless
        something says otherwise — which runs lacked the label is the one thing that sends them to fix it.
        """
        reason = (self.basis_reason or "").strip()
        if self.basis == "date" and not reason:
            raise ValueError("a `date` time axis states its basis_reason: why the positions are days, not builds")
        if self.basis == "release" and self.basis_reason is not None:
            raise ValueError("a `release` time axis carries no basis_reason; it fell back from nothing")
        return self


#: Whether the frontier lens shows a contestant dominated: ``dominated`` — another is shown better on every
#: axis it measured; ``not_separated`` — tested against at least one other and no domination shown, which says
#: nothing about whether one exists; ``untested`` — nothing could be tested against it. The lens's own words
#: (:attr:`threetears.evals.analysis.lenses.frontier.FrontierPoint.dominance`), defined here so a frozen surface can
#: carry them without importing the analysis.
FrontierDominance = Literal["dominated", "not_separated", "untested"]


#: What a guardrail came to for one arm against the control, read off the interval on the difference against
#: the guardrail's margin (:func:`~threetears.evals.analysis.stats.interval_clears`, three-valued). ``held``: the
#: arm is shown no worse than the control by more than the margin. ``breached``: shown worse by more than it.
#: ``undecided``: the interval straddles the line, no interval exists, or the reading declares no range (``held`` is
#: then never read: no test of a mean holds its error rate without one) — neither held nor breached, never read as safe.
GuardrailDecision = Literal["held", "breached", "undecided"]


class GuardrailCell(EvalDocumentModel):
    """One side of a guardrail check: a cell, and the per-case values the check read."""

    variant_key: str = Field(min_length=1, description="The arm's variant — half of the cell.")
    apparatus_class_id: str = Field(min_length=1, description="The rig — the other half of the cell.")
    n_cases: int = Field(ge=0, description="Cases read on this side: the shared ones when paired, all otherwise.")
    mean: float | None = Field(default=None, description="Mean of those per-case values. None when n_cases is 0.")
    n_unread: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda count: not count,
        description="The arm's trials nothing read on it (the judge could not tell or was never asked, the check was not "
        "recorded, or the arm failed first). The decision holds with every one of them at either end of its scale, and "
        "the interval covers both. 0 where all were read, and where the reading declares no range "
        "(`n_unread_left_out`).",
    )
    n_unread_left_out: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda count: not count,
        description="The same trials where the reading declares no range: nothing bounds what they would have read, so the "
        "decision is read without them. 0 everywhere else.",
    )
    n_failed_left_out: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda count: not count,
        description="Of those left out, the trials this side failed, where the control's keep a breach from being called: the "
        "arm is beyond the margin only over trials the control did not fail. 0 everywhere else.",
    )


class GuardrailCount(EvalDocumentModel):
    """What a guardrail declared at 0 is decided on: the arm must never do worse than the control, which is a count of cases
    and no test (owner ruling, 2026-12-26).

    ``breached``: on at least one case the arm did worse, whatever a trial with no reading would have read, with no
    allowance for luck. ``held``: every trial the runs planned was read, on every case of both arms, and on none did the arm
    do worse. ``undecided``: neither, since something was not read.
    """

    cases: int = Field(ge=0, description="The cases read on both arms.")
    worse: int = Field(ge=0, description="Of those, the cases the arm did worse on than the control.")
    worse_case: str | None = Field(
        default=None, description="One of them, by id: the one it did worst on against the control. None when none."
    )
    in_doubt: int = Field(
        default=0,
        ge=0,
        description="How many more it did worse on as read, where a trial with no reading could undo that: one the test "
        "setup lost, one the arm failed, or one its run planned and holds no result of.",
    )
    in_doubt_case: str | None = Field(
        default=None, description="One of them, by id: the one it did worst on against the control. None when none."
    )
    could_be_worse: float | None = Field(
        default=None,
        description="Of cases like these, the most the arm could still do worse on: the one-sided 95% bound on a count of "
        "none, 1 - 0.05^(1/cases). Stated where every case was read and none was worse; None otherwise.",
    )
    control_short: int | None = Field(
        default=None,
        ge=0,
        description="Of the cases read on both arms, those the control itself fell short of the reading's best on (failed a "
        "check at least once). Over 0, two versions exactly alike could breach the guardrail by luck. None where the reading "
        "declares no range, so it has no best.",
    )
    tries: tuple[int, int] | None = Field(
        default=None,
        description="How many trials of the cases read on both arms the control ran, then the arm, where the two differ: "
        "more tries are more chances to fail a case. None where they ran as many.",
    )


class GuardrailCheck(EvalDocumentModel):
    """One guardrail, one arm against the control under one rig: held, breached or undecided.

    A guardrail is what the candidate must not get worse on — a boundary judged dimension, or a measure
    the host declared ``guardrail``. It is never optimized and never traded: it joins no comparison family
    and no composite, so a capability gain cannot pay for it. Each is decided on its own interval, at
    95% two-sided (so each one-sided claim errs at most 2.5% of the time), not corrected across
    guardrails: more guardrails make a false ``breached`` likelier, which errs toward caution. On a
    declared range the interval is the bounded test's, which holds that rate at every n on coarse values;
    with no declared range ``held`` is never read, since no test holds its rate there. Where some trials were not read on
    it (``n_unread``), ``held`` and ``breached`` each need the same decision with the arm's unread trials at the
    reading's worst and the control's at its best, and with the reverse; with no declared range those trials have no such
    ends and are left out, and counted (``n_unread_left_out``). A breach favours the control, so it is not called where the
    control failed some of those (``n_failed_left_out``).

    **A margin declared as 0 means never**, and is decided on a count of cases, with no interval (:class:`GuardrailCount`).
    One declared as nothing at all is held at zero change by the interval.
    """

    reading: Literal["measure", "judged"] = Field(description="Whether `name` is a measure or a judged dimension.")
    name: str = Field(min_length=1, description="The guardrail, as the bundle spells it.")
    higher_is_better: bool = Field(description="Which way is better on it — which way `breached` runs.")
    control: GuardrailCell = Field(description="The control arm's cell under this rig.")
    contrast: GuardrailCell = Field(description="The arm checked, under the same rig.")
    test: Literal["paired", "unpaired"] | None = Field(
        default=None,
        description=(
            "`paired` over the cases both cells ran when they share at least two, `unpaired` (Welch on Hsu's df) "
            "otherwise; None when neither could run."
        ),
    )
    delta: float | None = Field(
        default=None, description="Arm mean minus control mean over the cases read. None when a side is empty."
    )
    interval: tuple[float, float] | None = Field(
        default=None,
        description=(
            "The 95% interval on `delta` the decision read. None when no interval exists (fewer than two cases a "
            "side, a value outside the declared range, or a difference with no spread on a reading with no "
            "declared range), and where the margin is declared as 0, which is a count (`count`)."
        ),
    )
    interval_basis: Literal["t", "bounded"] | None = Field(
        default=None,
        description=(
            "`bounded`: the reading declares a range, and each end is a one-sided 2.5% bound from the bounded test "
            "by betting (Waudby-Smith & Ramdas), valid at every n for any values on the range — on the paired "
            "differences, or unpaired each arm's mean at half the rate. `t`: the reading declares no range, and the "
            "interval is the one the comparison test inverts; it can show a breach, never a hold. None with no "
            "interval."
        ),
    )
    margin: float = Field(
        ge=0.0,
        description=(
            "The worsening tolerated before `breached`, in the reading's units: the measure's declared "
            "`materiality_threshold`, or the judged dimension's margin its campaign declares (`guardrail_margins`); "
            "0 when none is declared (held at zero change), or when 0 is, which means never (`count`)."
        ),
    )
    margin_declared: bool = Field(description="Whether `margin` was declared, rather than 0 for want of one.")
    decision: GuardrailDecision = Field(
        description=(
            "`held` = a `bounded` interval lies wholly on the good side of −margin (no worse than the margin); "
            "`breached` = the interval lies wholly beyond it (worse by more than the margin); `undecided` = it "
            "straddles the line, does not exist, or is a `t` interval on the good side: with no declared range a "
            "hold is never claimed, and `undecided_reason` names the remedy. With `count`, it is that count's."
        )
    )
    count: GuardrailCount | None = Field(
        default=None,
        exclude_if=lambda count: count is None,
        description="What the decision was read off where the margin is declared as 0, so the arm must never do worse; None "
        "on every other guardrail, decided on its interval.",
    )
    undecided_reason: str | None = Field(
        default=None, description="Why the check could not decide, when `decision` is undecided. None otherwise."
    )

    @model_validator(mode="after")
    def _undecided_says_why(self) -> GuardrailCheck:
        """An undecided check says why, and a decided one carries no reason."""
        if (self.decision == "undecided") != (self.undecided_reason is not None):
            raise ValueError("a guardrail check carries an undecided_reason exactly when its decision is undecided")
        return self

    @property
    def line(self) -> float:
        """The change it is decided against: its margin, on the worse side."""
        return -self.margin if self.higher_is_better else self.margin

    @property
    def straddles(self) -> bool:
        """Whether its interval holds :attr:`line`, so the evidence itself leaves it undecided. One undecided with its whole
        interval on one side is so for its ``undecided_reason`` alone: a run still going, a version that came late, a
        reading with no declared range."""
        return self.interval is not None and self.interval[0] <= self.line <= self.interval[1]


class ArmGuardrails(NamedTuple):
    """Where one arm stands on every guardrail checked against the control, under any rig."""

    #: Guardrails shown worse than the control by more than their margin.
    breached: list[str]
    #: Guardrails neither shown held nor breached, and not breached anywhere.
    undecided: list[str]
    #: Guardrails held under every rig the arm was checked on.
    held: list[str]


class GuardrailReadings(EvalDocumentModel):
    """Every guardrail, decided for each arm against the control — the pillar kept apart from capability.

    Capability (what the candidate should do well) is compared, corrected and traded across merit axes;
    a guardrail (what it must never do) is satisficed, not optimized. Read together, a capability gain
    hides a guardrail loss, so they are read apart: an arm that breaches any guardrail is not adopted
    whatever it gains, and an undecided guardrail is stated wherever the arm is recommended.
    """

    measures: list[str] = Field(default_factory=list, description="Measures the host declared guardrails, sorted.")
    dimensions: list[str] = Field(
        default_factory=list, description="Judged dimensions scored on the boundary axis, sorted."
    )
    checks: list[GuardrailCheck] = Field(
        default_factory=list, description="One per guardrail, arm and rig, ordered by name, rig and arm."
    )
    withheld: str | None = Field(
        default=None,
        description=(
            "Why no guardrail could be checked: no control resolved, so there is no arm to hold an arm against. "
            "None when checks could run, or when there is no guardrail."
        ),
    )

    def of_arm(self, variant_key: str) -> ArmGuardrails:
        """Where one arm stands: breached anywhere, else undecided anywhere, else held everywhere it was checked."""
        decisions: dict[str, set[GuardrailDecision]] = {}
        for check in self.checks:
            if check.contrast.variant_key == variant_key:
                decisions.setdefault(check.name, set()).add(check.decision)
        breached = sorted(name for name, seen in decisions.items() if "breached" in seen)
        undecided = sorted(name for name, seen in decisions.items() if "undecided" in seen and name not in breached)
        held = sorted(name for name, seen in decisions.items() if seen == {"held"})
        return ArmGuardrails(breached=breached, undecided=undecided, held=held)


class DecisionSurface(EvalDocumentModel):
    """The campaign's measured cells and the bars they were held to — frozen at generation.

    Copied from the bundle the analysis was generated over, never recomputed from the store: runs
    added to or archived from the campaign afterwards would otherwise change the numbers under an
    interpretation written about the old ones.
    """

    control_variant_key: str | None = Field(
        default=None,
        description=(
            "The control arm's variant: the key, of those naming the declared control under the build that "
            "assembled the bundle, its cells carry (the realized design's `control_arm`). None when the campaign "
            "declared no control, and when no cell carries it (the bundle's `design.control_excluded` says why)."
        ),
    )
    earlier_control: EarlierControl | None = Field(
        default=None,
        description=(
            "The control's cells under an earlier identity predicate, where the campaign's cells carry both of "
            "its keys (the realized design's `earlier_control`): named on every surface, in no contrast. None "
            "otherwise."
        ),
    )
    cells: list[CellFacts] = Field(
        default_factory=list,
        description=(
            "One entry per cell: the control's cells first as the reference, then every other arm alphabetically by "
            "name, each arm's rigs by id. The surface and strata tables order the cells themselves."
        ),
    )
    bars: list[BarAdjudication] = Field(
        default_factory=list, description="Every bar the campaign is held to, each adjudicated against every cell."
    )
    measures: dict[str, MeasureFacts] = Field(
        default_factory=dict,
        description="What each measure named in `cells` is, keyed by measure name — every name there has an entry.",
    )
    dimensions: dict[DimName, JudgedDimensionFacts] = Field(
        default_factory=dict,
        description=(
            "What each judged dimension named in `cells` is, keyed by dimension — every name there has an entry. "
            "Empty when no cell names a judged dimension."
        ),
    )
    time_axis: TimeAxis | None = Field(
        default=None,
        description=(
            "The campaign's runs placed in time, each position carrying its own cells; None when the runs share one "
            "build and one day. What a `timeseries` chart draws, and the only thing it can draw."
        ),
    )
    frontier_dominance: dict[str, FrontierDominance] = Field(
        default_factory=dict,
        description=(
            "Each arm's standing on the campaign's frontier lens, keyed by variant — the lens's own test of "
            "domination on pass^k, production-replicating cost and mean latency, copied rather than recomputed so "
            "a frontier chart and the frontier table cannot disagree. An arm the lens placed as more than one "
            "contestant (two identity versions, or two subjects) is absent: it has no one standing. Empty on a "
            "slice of a surface (one time position), which ranks no frontier of its own."
        ),
    )
    frontier_disqualified: dict[str, list[DimName]] = Field(
        default_factory=dict,
        description=(
            "The arms the frontier lens disqualified on its boundary pillar, keyed by variant, each with the boundary "
            "(guardrail) dimensions it breached against the control — copied from the lens, so a frontier chart draws "
            "the cross the table names. An arm absent was not disqualified."
        ),
    )
    rubric_threshold: int = Field(
        default=3,
        description=(
            "The 1–5 level a capability criterion had to reach for an attempt to pass in the pass^k the frontier "
            "standings were decided on: the behavior's host-declared pass threshold, 3 where it declares none."
        ),
    )
    guardrails: GuardrailReadings | None = Field(
        default=None,
        description=(
            "Every guardrail decided for each arm against the control, as the bundle decided it. None on a slice of "
            "a surface (one time position), which decides none of its own."
        ),
    )

    def measure_heading(self, measure_id: str, reading: str = "measure") -> str:
        """What a reader calls a reading on this surface — the one spelling every header, title and label prints.

        A measure by its frozen reader-facing name (:attr:`MeasureFacts.reader_name`); an engine core measure the
        surface carries no name for, by the core's name, whose meaning the key fixes; and only then the key itself,
        for a host measure nothing describes. A measuring-spend
        measure says it is one (:func:`~threetears.evals.kernel.metrics.measure_title`). A judged dimension is
        its rubric's own name, marked judged. The key is never lost: every surface carrying a heading carries the
        key beside it for a reader who needs to cite it.

        :param measure_id: The measure's key, or a judged dimension's name.
        :param reading: ``judged`` for a judged dimension; anything else reads a measure.
        :return: The heading.
        """
        if reading == "judged":
            return f"{measure_id} (judged)"
        facts = self.measures.get(measure_id)
        named = facts.reader_name if facts is not None else None
        subject_spend = facts.subject_spend if facts is not None else False
        if named is None and (core := METRIC_DESCRIPTORS.get(measure_id)) is not None:
            named = core.reader_name
        return measure_title(measure_id, named, subject_spend=subject_spend)


__all__ = [
    "FrontierDominance",
    "STRATUM_MIN_CASES",
    "ArmGuardrails",
    "CellFacts",
    "DecisionSurface",
    "EarlierControl",
    "GuardrailCell",
    "GuardrailCheck",
    "GuardrailCount",
    "GuardrailDecision",
    "GuardrailReadings",
    "JudgedDimensionFacts",
    "JudgedReading",
    "MeasureFacts",
    "PredictionPoweredReading",
    "StratumFacts",
    "TimeAxis",
    "TimeAxisBasis",
    "TimePosition",
    "all_failed_sentence",
    "earlier_control_mark",
]
