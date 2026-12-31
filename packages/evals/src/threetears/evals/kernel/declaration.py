"""What a campaign set out to learn — the declaration, as distinct from what it measured.

A campaign has always been curated membership with no structure, so an analysis wanting to
compare arms had to infer one. Inferring *factorial* over a star design is the expensive
mistake: it pools cells that moved a different lever into the comparison arm, manufactures a
difference inside that arm, and then correctly reports the arm as confounded. The campaign that
produced this model had its one decision deferred on exactly that invented confound, over data
that isolated the lever cleanly.

**Declared and realized are two designs and they must not collapse into one.** The declaration
here is operator input — *what we set out to learn*. The realized design is derived from
observations and lives on the bundle — *what we actually measured*. **The delta between them is
the coverage story**, and merging them destroys it: a declared value with no observations is
`unswept` **and named**, where an inferred design can only report what happened to run. A level
is per axis; a CELL is a combination of declared levels, and a design may say which combinations
it meant to run (``crossing``, ``skipped_cells``), so a cell left out on purpose reads as skipped by
design and one that was meant to run and did not reads as a gap. A design that says nothing about
crossings has no cell coverage: an unrun combination there is neither.

**Nothing here names a host concept.** An axis id is whatever the host ACCEPTS as an axis — a
registered sweepable LEVER, or a member of an open family the host's own membership test
recognises, which is what lets an ad-hoc knob be swept without a registration per knob.
Registration alone is not enough either, since the measuring rig and a bare label are registered too;
a behavior is a string the engine never interprets; `template_id` stays on the campaign as an
optional host reference rather than moving inside the declaration — which is what lets a consumer
with no template declare a design at all.

**The word is `intended_repetitions`, not `intended_k`.** `k` is not shared vocabulary: one
consumer means iterations per cell, another means the candidate window and calls the repeat
count something else. An engine-owned field named for one host's meaning is the failure
this whole layer exists to avoid — the slot is shared, the word is not.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal

from pydantic import Field, TypeAdapter, computed_field, field_validator, model_validator

from threetears.evals.kernel.claims.readings import template_claim_readings
from threetears.evals.kernel.numbers import spell_declared
from threetears.evals.schema.campaign_upgrade import aware_instant
from threetears.evals.schema.base import CoreShapeModel, EvalBaseModel, EvalDocumentModel
from threetears.evals.schema.reading_states import Maker
from threetears.evals.kernel.errors import RefusedInput
from threetears.evals.kernel.identity import IDENTITY_VERSION, compute_variant_key
from threetears.evals.kernel.carried_measures import mechanism_measure_names, per_result_measure_names
from threetears.evals.kernel.host.bars import Bar, BarRegistrationError, contradicts_descriptor, no_better_end
from threetears.evals.schema.values import Scale, SweepableValue
from threetears.evals.kernel.metrics import (
    ACCURACY_MEASURE,
    FRONTIER_RANKING_MEASURE,
    MATCH_MEASURE,
    METRIC_DESCRIPTORS,
    MeritAxis,
    MetricDescriptor,
    classifier_label_of,
    describe_goal_check_rate,
    describe_rubric_dim,
    goal_check_of,
    is_code_graded,
    is_latency_measure,
    list_metrics,
    reads_as_rate,
    rule_rates,
)
from threetears.evals.schema.models import (
    DECLARED_NAME_CHARS,
    RESERVED_DIM_IDS,
    SCALES,
    ApparatusProvenance,
    EvalTemplate,
    RubricScale,
    declared_name,
    rubric_dim_scale,
    utc_now_iso,
)

if TYPE_CHECKING:
    from threetears.evals.kernel.host.measures import MeasureRegistry
    from threetears.evals.kernel.host.profile import HostProfile

#: Characters in a variant key — a sha256 hex digest, which is what
#: :func:`~threetears.evals.kernel.identity.compute_variant_key` produces.
_VARIANT_KEY_LENGTH = 64


class SweptAxis(EvalDocumentModel, CoreShapeModel):
    """One axis this campaign set out to vary, and the levels it meant to compare.

    ``axis_id`` must be something the campaign's host will accept as an axis — checked at campaign
    creation rather than at analysis time, which is the difference between a gate and a page. A
    campaign declaring an axis its host cannot vary is not an experiment that will read badly
    later; it is one that cannot run, and finding that out before the money is spent is the whole
    point.

    **Acceptance is not the same as "has a declaration."** A fixed ``lever`` declaration qualifies;
    so does a member of an open family that the host's own ``owns_member`` test recognises, which is
    what makes an ad-hoc knob a first-class axis without a registration ticket per knob. A family's
    own container name does not, because it identifies no knob and no resolution ever emits it.

    Registration on its own is not the bar either. An ``apparatus`` input is the measuring rig and
    a ``label`` identifies rather than determines; both are registered, and neither can become an
    arm, because the variant key is built from levers alone. Declaring one is refused here.
    """

    axis_id: str = Field(
        min_length=1,
        description=(
            "A name this host will accept as a swept axis. That is a fixed LEVER declaration, or a member "
            "of an open family the host's own membership test recognises — a family's container name is "
            "NOT one, since it identifies no knob. Refused at authoring time — on create and on every "
            "update that supplies a design — when the host recognises neither, and equally when the name "
            "is registered as apparatus or as a label, because the variant key is built from levers alone "
            "and neither can become an arm. The refusal carries the host's own vocabulary as its remedy."
        ),
    )
    reader_name: str | None = Field(
        default=None,
        min_length=1,
        # Presentation only: written only when set, and left out of every fingerprint (AXIS_PRESENTATION_FIELDS).
        exclude_if=lambda name: name is None,
        description=(
            "What a reader calls this lever: the words every page names it by, in an arm's name, a setting, a factor "
            "and the production check (`prompt`, never `callable.prompt`). Stored on every campaign: a create or "
            "update that gives none takes the name the host declares for the lever (`Sweepable.reader_name`, a kind "
            "field's `title`, which every host lever must declare). No part of any variant key, "
            "measurement context or fingerprint, so renaming a lever splits no history and stales no analysis."
        ),
    )
    values: list[SweepableValue] = Field(
        min_length=1,
        description=(
            "The levels this campaign meant to compare, each carrying identity, rendering and scale. "
            "At least one: an axis declared with no values states an intention nobody can check."
        ),
    )
    rationale: str = Field(
        default="", description="Why this axis is in the campaign. Optional, and the first thing a reader wants."
    )
    ordered: bool = Field(
        default=False,
        # Written only when set, so an axis stating none is stored as it was before the field.
        exclude_if=lambda value: not value,
        description=(
            "Whether the levels are points on one scale, in the order `values` lists them (a reasoning budget, a "
            "sample size), so a reading may be drawn across them. False: the levels are kinds (two prompts, two "
            "models), and no line joins them."
        ),
    )

    @field_validator("reader_name")
    @classmethod
    def _a_reader_name_says_something(cls, name: str | None) -> str | None:
        """Refuse a blank reader name: a page would print nothing for the lever.

        :raises ValueError: The name is only whitespace.
        """
        if name is not None and not name.strip():
            raise ValueError("an axis's reader_name is the words a page names the lever by, and this one is blank")
        return name

    @field_validator("values", mode="before")
    @classmethod
    def _content_address_authored_levels(cls, values: Any) -> Any:
        """Let an author declare a level by its CONTENT and address it here.

        A swept value's identity is a sha256 over its content (R9), and a declaration is operator
        input — so requiring the author to supply the digest would mean asking a person to hash a
        canonical JSON encoding by hand. Worse than inconvenient: a digest typed wrong is not
        rejected by anything, it silently produces a level that joins to no observation, and the
        campaign reports the axis as unswept while the runs are sitting right there.

        So two authored shapes, and they are not a fallback pair — they are "I hold the identity"
        and "I hold the content". ``content_hash`` present means a value that already exists: a
        declaration read back and amended, or one a host computed over content the engine must
        not see. ``content`` present means the level itself, addressed here. Neither guesses at
        the other, and a value carrying neither is refused rather than defaulted.

        ``keep_raw`` is on, unlike the snapshot paths, so a reader can check the declaration
        against the runs rather than against three hashes. **The bound is what the operator typed,
        not the matrix** — stated exactly because the obvious phrasing ("small by construction")
        would be a claim nothing enforces: ``content`` is arbitrary authored JSON, and a lever an
        operator is likely to sweep is a prompt override, content-addressed by the resolved prompt
        BODIES — so declaring that axis by content persists full prompt text on the campaign
        document. That is not the forbidden axis — retention that scales with
        what was *observed* — it is operator input, and an operator who types a megabyte gets a
        megabyte. A path that needs a hard bound drops ``raw`` and keeps the hash, which the model
        already supports and every snapshot path already does.

        :param values: The authored levels, before validation.
        :return: The levels, with any content-authored one replaced by its addressed value.
        :raises ValueError: A level carries neither ``content_hash`` nor ``content``, so there is
            nothing to identify it by.
        """
        if not isinstance(values, list):
            return values
        addressed = []
        for level in values:
            if not isinstance(level, dict):
                addressed.append(level)
                continue
            if "content_hash" in level:
                if "content" in level:
                    # Refused rather than resolved by precedence: the two disagreeing is exactly
                    # the silent-wrong this whole form exists to prevent, and nothing here can
                    # tell which one the author meant.
                    raise ValueError(
                        "a swept value carries both `content_hash` and `content` — send one. If they "
                        "disagree, nothing can tell which level you meant"
                    )
                addressed.append(level)
                continue
            if "content" not in level:
                raise ValueError(
                    "a swept value needs either `content_hash` (an identity you already hold) or `content` "
                    "(the level itself, which is content-addressed here) — this one carries neither"
                )
            authored = dict(level)
            content = authored.pop("content")
            scale = authored.get("scale")
            addressed.append(
                SweepableValue.of(
                    content,
                    display=authored.get("display"),
                    scale=TypeAdapter(Scale).validate_python(scale) if scale is not None else None,
                    keep_raw=True,
                )
            )
        return addressed


class BarOverride(EvalDocumentModel, CoreShapeModel):
    """A standard this campaign holds itself to, tighter than the registered one.

    Tighter only. A campaign that could lower the bar it is judged against is not being judged;
    :meth:`~threetears.evals.kernel.host.bars.BarRegistry.check_override` refuses a looser proposal and
    quotes the registered value, so the refusal names what it is protecting rather than merely
    saying no.
    """

    measure_id: str = Field(
        min_length=1,
        description=(
            "What this bar is read on — a code-graded measure a single result carries with a better end "
            "(the engine's or the host's), a judged dimension (a rubric dimension the campaign's template "
            "declares, or a reserved dual-score axis), or a goal-state check the template declares, spelled "
            "exactly as the template writes it. Anything else — a run-level statistic, a judge-mediated "
            "summary, a composite, a categorical or directionless measure, an undescribed name — is refused "
            "at authoring time, because no verdict could ever be given on it. The one composite admitted is "
            "`pass_hat_k`, the measure the frontier ranks on, with a threshold in [0, 1]: no cell carries it, and "
            "the analysis bundle passes the bar to the frontier, which reads it on each contestant's pass^k "
            "interval."
        ),
    )
    threshold: float = Field(description="The value the measure must reach for this campaign.")
    direction: Literal["higher_is_better", "lower_is_better"] = Field(
        description=(
            "Which way clearing runs. Declared rather than inferred so a reader of the campaign can "
            "check the threshold without resolving the measure registry — but NEVER trusted against "
            "the incumbent: the registry's direction governs an override check, because a proposal "
            "that restates the rule its own threshold is judged by can flip one boolean and register "
            "a looser bar as tighter. It is not trusted against the measure DESCRIPTOR either: "
            "`refuse_an_undeclarable_design` refuses a bar whose direction contradicts the one the "
            "host declared for that measure, which is the check that fires when no incumbent exists."
        )
    )


#: Why a judged guardrail takes no margin of 0, which on a check of code's own means never worse on any case.
JUDGED_NEVER_REFUSED = (
    "0 would mean never worse on any case, and a judge's scores move between two readings of the same answer, so luck alone "
    "would break it. Give the dimension an allowance above 0, or hold a check that code makes to never"
)


class GuardrailMargin(EvalDocumentModel, CoreShapeModel):
    """How much worse than the control an arm may be on one judged guardrail, and still hold it.

    A measure's margin is its descriptor's ``materiality_threshold``, declared by the host. A judged dimension has
    no descriptor of its own to carry one — the engine describes every rubric dimension alike — so a boundary
    dimension's margin is declared here, by the campaign that decides it. With none, the dimension is held at zero
    change: ``held`` then needs the arm shown no worse at all.
    """

    dimension: str = Field(
        min_length=1,
        description=(
            "The judged guardrail: a rubric dimension of the campaign's template on the `boundary` axis, spelled "
            "exactly as the template writes it. A capability dimension, a measure or an undeclared name is refused "
            "at authoring time."
        ),
    )
    margin: float = Field(
        gt=0.0,
        allow_inf_nan=False,
        description=(
            "The worsening tolerated before `breached`, in the dimension's own units (points of a 1-5 scale, a share "
            "of a pass/fail one): positive, and narrower than the scale."
        ),
    )

    @field_validator("margin", mode="before")
    @classmethod
    def _no_judge_is_held_to_never(cls, margin: object) -> object:
        """Say why 0 is refused, where the bound alone would say only that it is."""
        if isinstance(margin, int | float) and not isinstance(margin, bool) and margin == 0:
            raise ValueError(JUDGED_NEVER_REFUSED)
        return margin


class RateDrop(EvalDocumentModel, CoreShapeModel):
    """A clause of a floor: no pass rate may drop by more than ``max_points`` against the control.

    ``reading`` None reads every pass/fail reading the arms share: the overall pass rate and each check's. A name
    reads that one alone: a goal-state check by its verbatim text, a pass/fail judged dimension by its name, or a
    pass/fail measure by its key; a name the campaign does not measure is refused when the design is declared
    (:func:`decision_readings`).
    Each rate it reads settles on its own, and only over every arm at the case floor: shown to break the clause where
    the bounded interval on its drop lies wholly past the margin, shown to hold it where that interval lies within the
    margin, and unsettled otherwise, a drop past the margin on its point estimate alone included. The clause is keep
    when one rate breaks it, switch when every rate holds it, and otherwise unsettled. Through 0.70 an observed drop
    past the margin settled keep on any number of cases.
    """

    kind: Literal["rate_drop"] = Field(
        default="rate_drop", description="The clause's kind, which a stored rule is read back by. Never set by hand."
    )
    max_points: float = Field(
        gt=0.0,
        lt=100.0,
        allow_inf_nan=False,
        description="The most a pass rate may drop, in points of a 0-100 percent: positive, and narrower than the scale.",
    )
    reading: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The one pass/fail reading this clause reads: a goal-state check's verbatim text, or a measure or judged "
            "dimension's key. None reads every pass/fail reading the arms share, the overall pass rate included."
        ),
    )


class CostLower(EvalDocumentModel, CoreShapeModel):
    """A clause of a floor: the arm must cost less per reply than the control.

    A cost observed no lower settles keep on any number of cases, since an arm's price per reply is not a sample;
    switch needs every arm at the case floor and the cost contrast's interval wholly below zero.
    """

    kind: Literal["cost_lower"] = Field(
        default="cost_lower", description="The clause's kind, which a stored rule is read back by. Never set by hand."
    )


#: One clause of a floor, read back by its ``kind``.
DecisionClause = Annotated[RateDrop | CostLower, Field(discriminator="kind")]


# ---------------------------------------------------------------------------
# The rules a declaration is held to, one implementation each: the campaign's design and an aspect's
# design (and a question's axes, and an arm's key) validate through these, so the two cannot drift.
# ---------------------------------------------------------------------------


def _each_merit_axis_once(axes: list[MeritAxis]) -> list[MeritAxis]:
    """Refuse a merit axis named twice: the list is a set of axes an answer moves, and a repeat says nothing."""
    if duplicates := sorted({axis for axis in axes if axes.count(axis) > 1}):
        raise ValueError(f"merit_axes names {', '.join(duplicates)} more than once; name each axis once")
    return axes


def _is_variant_key(value: str) -> bool:
    """Whether ``value`` has the shape of a variant key: a 64-character lowercase hex digest."""
    return len(value) == _VARIANT_KEY_LENGTH and all(c in "0123456789abcdef" for c in value)


def _date_an_undated_key(data: Any, key: str, version: str) -> Any:
    """Stamp this build's identity version beside a stored key that arrives without one.

    A key typed by hand states no predicate; the only one it can have been read under is the build accepting it.

    :param data: The authored or stored fields, before validation.
    :param key: The field holding the variant key.
    :param version: The field holding the predicate it was computed under.
    :return: The fields, with ``version`` stamped where ``key`` is set and ``version`` is not.
    """
    if isinstance(data, Mapping) and data.get(key) is not None and data.get(version) is None:
        return {**data, version: IDENTITY_VERSION}
    return data


def _pre_image_is_the_key_s(key: str, levers: Mapping[str, SweepableValue] | None, version: int | None) -> bool:
    """Whether a lever map is the pre-image of ``key``, checked only under this build's predicate.

    A map recorded under another predicate digested to the key by THAT predicate's arithmetic, so holding it to
    this one would refuse every key declared before a bump: the exact document the map is kept to rescue.
    """
    return levers is None or version != IDENTITY_VERSION or compute_variant_key(levers) == key


def _refuse_repeated_design_entries(
    axes: Sequence[SweptAxis],
    bars: Sequence[BarOverride],
    guardrail_margins: Sequence[GuardrailMargin],
    merit_priority: Sequence[MeritAxis],
) -> None:
    """One entry per axis, per measure, per guardrail dimension and per ranked merit axis.

    A declared axis is the denominator of every coverage number and of the typed-answer validator's "did the
    answer address every axis"; a duplicate double-counts it. Two bars on one measure is worse: both persist,
    both read as the standard, and nothing decides which governs.

    :raises ValueError: An axis id, a measure id, a guardrail margin's dimension or a merit-priority axis appears
        twice.
    """
    ids = [axis.axis_id for axis in axes]
    if duplicates := sorted({axis for axis in ids if ids.count(axis) > 1}):
        raise ValueError(
            f"duplicate axis ids: {', '.join(duplicates)} — coverage and the typed-answer validator "
            f"count declared axes, so a repeat is counted twice and neither entry's levels govern"
        )
    measures = [bar.measure_id for bar in bars]
    if duplicates := sorted({m for m in measures if measures.count(m) > 1}):
        raise ValueError(
            f"more than one bar on: {', '.join(duplicates)} — both would read as this campaign's "
            f"standard on that measure and nothing decides which one it is held to"
        )
    guarded = [entry.dimension for entry in guardrail_margins]
    if duplicates := sorted({name for name in guarded if guarded.count(name) > 1}):
        raise ValueError(
            f"more than one guardrail margin on: {', '.join(duplicates)} — nothing would decide which one the "
            "dimension is held to"
        )
    priority = list(merit_priority)
    if duplicates := sorted({axis for axis in priority if priority.count(axis) > 1}):
        raise ValueError(
            f"merit_priority names {', '.join(duplicates)} more than once — it is a strongest-first ranking of "
            "axes, and an axis ranked twice puts its bars in two tiers; name each axis once"
        )


def _cell_identity(axes: Sequence[SweptAxis], cell: Mapping[str, str]) -> tuple[str, ...]:
    """A cell, authored as ``{axis_id: level content_hash or display}``, as its levels' content hashes in axis order.

    :raises ValueError: The cell does not name exactly the declared axes, or names a level its axis does not
        declare, or one that matches more than one declared level.
    """
    ids = [axis.axis_id for axis in axes]
    if sorted(cell) != sorted(ids):
        raise ValueError(
            f"a skipped cell names axes {sorted(cell)}, and a cell is one level of EVERY declared axis: {sorted(ids)}"
        )
    identity = []
    for axis in axes:
        named = cell[axis.axis_id]
        matches = [level for level in axis.values if named in (level.content_hash, level.display)]
        if len(matches) != 1:
            raise ValueError(
                f"a skipped cell names {named!r} on axis {axis.axis_id!r}, which "
                + ("is none of its declared levels" if not matches else "matches more than one declared level")
                + f"; name one of: {', '.join(level.display for level in axis.values)}"
            )
        identity.append(matches[0].content_hash)
    return tuple(identity)


def _skipped_by_design(
    axes: Sequence[SweptAxis],
    skipped_cells: Sequence[Mapping[str, str]],
    crossing: Literal["full", "star"] | None,
    cell: tuple[str, ...],
) -> bool:
    """Whether a design left ``cell`` (one content hash per axis, in axis order) out on purpose.

    True when ``skipped_cells`` names it, or ``crossing`` is ``star`` and it differs from the centre (each axis's
    first declared level) on more than one axis.
    """
    if cell in {_cell_identity(axes, skipped) for skipped in skipped_cells}:
        return True
    if crossing == "star":
        centre = [axis.values[0].content_hash for axis in axes]
        return sum(1 for level, middle in zip(cell, centre, strict=True) if level != middle) > 1
    return False


#: The merit axis a judged dimension serves. A judge scores how good an output is, so a capability dimension is
#: always a quality reading; a boundary dimension is a guardrail and serves no axis.
JUDGED_MERIT_AXIS: MeritAxis = "quality"

#: How a design names the overall pass rate among its primary readings (``AspectDesign.primary_readings``): the name a
#: comparison family reads it under, whether a trial passed, read per case as the share of its usable trials that did.
PASS_RATE_READING = "passed"


def axis_in_question_scope(axis: MeritAxis | None, question_axes: Sequence[MeritAxis]) -> bool:
    """Whether a reading on ``axis`` is one a question naming ``question_axes`` asks about.

    The one rule for which readings a declared question covers: a reading on one of the axes it names, or on
    any axis when it names none (an unscoped question asks about every axis — every axis, not every reading).
    A reading on no axis — a guardrail, a diagnostic, the rig's own figures — is asked about by no question.
    The bundle's comparison families read it, and so does the exploratory label, so the two cannot disagree
    about which readings a question covers.

    :param axis: The reading's merit axis, or None when it serves none.
    :param question_axes: The axes the question names; empty for an unscoped question.
    :return: True when the question covers the reading.
    """
    return axis is not None and (not question_axes or axis in question_axes)


def family_measure(name: str, descriptor: MetricDescriptor, question_axes: Sequence[MeritAxis]) -> bool:
    """Whether a question naming ``question_axes`` could test the measure ``name`` in its comparison family.

    The one rule for it, read by the family (``analysis.bundle.comparisons``) and by the declaration gate on primary
    readings, so a reading the gate admits is one the family tests: a better end (a reading with none cannot improve
    or regress), a value with an order (not text or categorical, whatever it declares), a per-case value (not a
    per-label classifier statistic, computed from a whole cell's confusion counts), and an asked axis
    (:func:`axis_in_question_scope`; a guardrail serves none).

    :param name: The measure's name, as the catalog keys it.
    :param descriptor: What the measure is.
    :param question_axes: The axes the question names; empty for an unscoped question.
    :return: True when the family could hold the measure.
    """
    return (
        descriptor.higher_is_better is not None
        and descriptor.data_type not in ("text", "categorical")
        and classifier_label_of(name) is None
        and axis_in_question_scope(descriptor.merit_axis, question_axes)
    )


class ControlDeclaration(EvalDocumentModel, CoreShapeModel):
    """What held still, stated — because an absent control is a fact, not a null.

    Two independent axes, and the engine must not collapse them. ``stimulus`` says whether a
    battery held what the subject was asked; ``apparatus`` says whether the observations were
    commissioned deliberately or found after the fact. A consumer reading production traffic is
    ``uncontrolled`` and ``witnessed`` and is not thereby doing worse science — it is doing
    different science, and a memo that cannot tell the two apart will describe one as the other.
    """

    stimulus: Literal["controlled", "uncontrolled"] = Field(
        description="controlled = a battery held the stimulus fixed. uncontrolled = nothing did, and `stimulus_reason` says what that means here."
    )
    stimulus_reason: str = Field(
        default="",
        description="Required when stimulus is uncontrolled: what varied instead. An uncontrolled stimulus with no reason is a gap wearing a label.",
    )
    apparatus: ApparatusProvenance = Field(
        description=(
            "commissioned = these observations were gathered deliberately under a declared rig. "
            "witnessed = they were found. The difference between an experiment and a log, and cells "
            "never pool across it. The same words every run records (`EvalRun.apparatus_provenance`), so the "
            "bundle compares this declaration with what the runs say value for value (`held_fixed_reading`)."
        )
    )

    @model_validator(mode="after")
    def _an_uncontrolled_stimulus_states_what_varied(self) -> ControlDeclaration:
        """An uncontrolled stimulus must say what that means, or it is a label with no content.

        :return: The validated declaration.
        :raises ValueError: The stimulus is uncontrolled and no reason was given, so a reader learns
            that something varied but not what — which is worse than not asking, because it
            reads as disclosed.
        """
        if self.stimulus == "uncontrolled" and not self.stimulus_reason.strip():
            raise ValueError(
                "an uncontrolled stimulus must state what varied instead — a bare 'uncontrolled' discloses nothing"
            )
        return self


#: How a declared control's keys were arrived at. ``undeclared`` — the design names no control. ``current`` — the
#: key was computed under this build's predicate, and it is the one key. ``rekeyed`` — it was computed under another
#: predicate and the stored lever map re-keys it, so the control matches the recomputed key and the stored one.
#: ``unrekeyable`` — it was computed under another predicate with no lever map beside it, so the stored key is the
#: only one, and no run this build stamps can carry it.
ControlSource = Literal["undeclared", "current", "rekeyed", "unrekeyable"]


class ResolvedControl(EvalBaseModel):
    """A declared control as the SET of keys that name its arm under this build — a value, never written back.

    A set, not one key, because stamped keys are never re-derived: a cell keeps the key it was stamped with
    under the predicate it ran under. A control declared under an older predicate therefore matches TWO keys
    once the predicate moves — the stored key, which the cells stamped under the older predicate still carry,
    and the key its lever map re-keys to, which the cells stamped under this one carry. Matching only the
    re-keyed one would read a campaign holding only old cells as stale. Which of them is the control ARM in a
    given campaign is a question about its cells, so it is answered where the cells are (:meth:`matched`,
    from ``campaign_design``): the first one any cell carries, in :attr:`variant_keys` order. A campaign
    carrying both keeps ONE control arm, the re-keyed cells, and names the others as the control under the
    earlier predicate (``RealizedDesign.earlier_control``) — never pooled into the control's numbers, which
    would mix two predicates' keys, and never contrasted with it, which would read the control against
    itself.

    Returned rather than assigned for the reason every identity read in
    :mod:`~threetears.evals.kernel.identity` is: a key recomputed at read and saved onto the campaign
    would be indistinguishable from the one the operator declared, and the next save would turn a
    read into a backfill.
    """

    variant_keys: list[str] = Field(
        description=(
            "Every key that names the control's arm under this build, preferred first: the key its lever map "
            "re-keys to under this build's predicate (when the stored key was computed under another and the "
            "recomputation differs), then the stored key as declared — always, since cells stamped under its "
            "predicate carry it for good. Empty when the design declares no control."
        )
    )
    identity_version: int | None = Field(
        description=(
            "The predicate the stored key was computed under, which is what says how far behind it is. None "
            "when no control is declared."
        )
    )
    source: ControlSource = Field(description="How the keys were arrived at — see `ControlSource`.")
    stale_disclosure: str | None = Field(
        default=None,
        description=(
            "Set exactly when the control is `unrekeyable`: what a reader is told if no cell of the campaign "
            "carries the stored key — that the control cannot be resolved, the two predicates that say why, and "
            "the remedy. Never said while a cell does carry it: such a control resolves, to the cells stamped "
            "under its own predicate."
        ),
    )

    def matched(self, carried: Collection[str]) -> str | None:
        """The key that names the control's arm among ``carried`` — the first of :attr:`variant_keys` one carries.

        :param carried: The variant keys the campaign's cells carry.
        :return: The control's key in this campaign, or None when no cell carries any key that names it.
        """
        return next((key for key in self.variant_keys if key in carried), None)


def _resolve_control_key(key: str, levers: Mapping[str, SweepableValue] | None, version: int | None) -> ResolvedControl:
    """The keys naming a control declared as ``key``, its pre-image ``levers`` and its predicate ``version``."""
    stored = version if version is not None else IDENTITY_VERSION
    if stored == IDENTITY_VERSION:
        return ResolvedControl(variant_keys=[key], identity_version=stored, source="current")
    if levers is not None:
        rekeyed = compute_variant_key(levers)
        keys = [key] if rekeyed == key else [rekeyed, key]
        return ResolvedControl(variant_keys=keys, identity_version=stored, source="rekeyed")
    return ResolvedControl(
        variant_keys=[key],
        identity_version=stored,
        source="unrekeyable",
        stale_disclosure=(
            f"The declared control {key} matches no observation here and cannot be resolved: it is a "
            f"bare variant key computed under identity predicate v{stored}, this build keys variants under "
            f"v{IDENTITY_VERSION}, and no lever map was recorded beside it to re-key it from, so no run this build "
            "stamps can carry it and every comparison here is marginal. Re-address the control from a run of its "
            "arm (control_from_run_id on campaign_update), which records the lever map beside the key."
        ),
    )


# ---------------------------------------------------------------------------
# A campaign of aspects: one question, its arms, and per aspect the design it is read under. Beside
# today's design and unused by it; the campaign that holds them is the next stored shape.
# ---------------------------------------------------------------------------


class AspectDesign(EvalDocumentModel, CoreShapeModel):
    """What one aspect of a campaign set out to vary and hold itself to — the declaration, one aspect's worth.

    An aspect is one part of what a campaign asks, measured on its own runs. The question (a campaign asks one), the
    control (the campaign's control :class:`CampaignArm`) and when it was declared (:attr:`Aspect.declared_at`) belong
    to the campaign as a whole, not here. The merit axes are the axes an answer would move on this aspect: None when
    the campaign asks no question, so nothing read here confirms anything, and an empty list for an unscoped question,
    which asks about every axis.
    """

    axes: list[SweptAxis] = Field(
        min_length=1,
        description=(
            "What this aspect set out to vary. At least one: a declaration with no axes declares nothing, and "
            "coverage and the typed-answer validator count these as their denominator."
        ),
    )
    bars: list[BarOverride] = Field(
        default_factory=list,
        description="Standards this aspect holds itself to, tighter than the registered ones. Empty = the registry's bars apply unchanged.",
    )
    guardrail_margins: list[GuardrailMargin] = Field(
        default_factory=list,
        description=(
            "The margin of each judged guardrail (a boundary rubric dimension) this aspect decides, one per "
            "dimension. Empty = none declared, and every judged guardrail is held at zero change. A measure's "
            "margin is its descriptor's `materiality_threshold`, never declared here."
        ),
    )
    intended_repetitions: int | None = Field(
        default=None,
        ge=1,
        description=(
            "How many repetitions this design intends per cell, counted per case: a cell's least-repeated case is "
            "what is compared. The bundle names every cell that falls short. None = unstated, which makes a "
            "shortfall undetectable rather than zero."
        ),
    )
    held_fixed: ControlDeclaration = Field(
        description=(
            "What held still while this aspect's runs ran — the stimulus, `controlled` or `uncontrolled`, and the "
            "apparatus, `commissioned` or `witnessed`. Not the control arm, which names WHICH CELL is the "
            "reference; this names WHAT WAS HELD STILL."
        )
    )
    merit_axes: list[MeritAxis] | None = Field(
        default=None,
        description=(
            "Which axes the campaign's question would move on this aspect. The bundle lists the bars on these axes "
            "(`verdict_order`). None = the campaign asks no question of this aspect, so its pass rate decides it "
            "and every other reading is a lead. Empty = an unscoped question, which asks about every axis."
        ),
    )
    merit_priority: list[MeritAxis] = Field(
        default_factory=list,
        description=(
            "Tie-break order when no bar picks a winner, strongest first. Empty = no stated preference, and the "
            "analysis must not invent one."
        ),
    )
    crossing: Literal["full", "star"] | None = Field(
        default=None,
        description=(
            "Which combinations of the declared levels (cells) this design meant to run. full = every combination; "
            "star = the centre (each axis's FIRST declared level) and every cell differing from it on one axis "
            "only, the rest skipped by design. None = the design says nothing about combinations."
        ),
    )
    skipped_cells: list[dict[str, str]] = Field(
        default_factory=list,
        description=(
            "Cells left out on purpose, each naming every declared axis once with one of its declared levels, by "
            "the level's content_hash or its display. A skipped cell that did not run is skipped by design, never "
            "a gap. Empty = none beyond what crossing skips."
        ),
    )
    measure_latency: bool = Field(
        default=False,
        description=(
            "Whether latency is under test on this aspect. Its runs must then be launched with "
            "`measure_latency=True`, one cell at a time; latency read under concurrency is withheld from every "
            "reading. False: a bar on a latency measure, a merit axis of latency or `latency` in `merit_priority` "
            "is refused when the design is declared."
        ),
    )
    planned_looks: int | None = Field(
        default=None,
        ge=1,
        # Written only when stated, so a design stating none is stored as it was before the field.
        exclude_if=lambda looks: looks is None,
        description=(
            "How many times this aspect's contrasts are planned to be read, declared before the first: each read "
            "after more runs join is one more look. Calling anything better or worse is paid for by the look: each look "
            "planned may spend an even share of the 5% chance of a false call, and one past the plan calls nothing. None "
            "= no plan stated: the first look may spend half of it, the second a sixth, the third a twelfth, and on."
        ),
    )
    measure_order: list[str] = Field(
        default_factory=list,
        # Written only when stated, so a design stating none is stored as it was before the field.
        exclude_if=lambda order: not order,
        description=(
            "The measures this aspect's graders read, by key (a goal-state check by its verbatim text), in the order "
            "the host listed its graders: where a guardrail warns, the campaign page's lead reads the first of them a "
            "contrast tested that is no cost. Empty = no order stated, and the lead reads the classifier's accuracy "
            "where the aspect has one, else the pass rate. A quick comparison's question is decided on the first; in "
            "any other campaign the order changes no reading."
        ),
    )
    primary_readings: list[str] = Field(
        default_factory=list,
        # Written only when stated, so a design stating none is stored as it was before the field.
        exclude_if=lambda readings: not readings,
        description=(
            "The readings the campaign's question is decided on, declared before the results: each a measure by its "
            f"key, a goal-state check by its verbatim text, a judged dimension by its name, or `{PASS_RATE_READING}` "
            "for the overall pass rate, each on an axis the question asks about. The aspect's decision family is then "
            "these readings alone, corrected together; every other reading on those axes is a lead, shown with its own "
            "figures and called nothing. Set with the aspect's question (`Aspect.asked_at`), as its bars are. Not "
            "declared before the aspect's first result, they are named as set late and the question is decided on every "
            "reading they could have been picked from, corrected together. Empty = none declared: the pass rate decides, "
            "with the readings on cost, latency and reliability where `merit_axes` names those axes; an aspect nothing "
            "can fail a trial on has no pass rate, and every reading on the asked axes decides it."
        ),
    )
    pass_checks: list[str] = Field(
        default_factory=list,
        # Written only when stated, so a design stating none is stored as it was before the field.
        exclude_if=lambda checks: not checks,
        description=(
            "The checks a trial must hold to pass on this aspect, declared before the results: each a goal-state check "
            "by its verbatim text, a pass/fail measure by its key, or a judged dimension by its name. A trial passes "
            "when its candidate answered and every one of them that graded it held; every other check it was graded on "
            "keeps its own reading and never fails it. Name the checks that say whether this aspect's job was done, "
            "and leave out those every aspect shares. Never a guardrail, which is held on its own, nor a number. It "
            f"says what a pass is; `primary_readings` says what decides, where `{PASS_RATE_READING}` is this pass. "
            "Empty = none declared, and a pass holds every check a trial was graded on."
        ),
    )

    @field_validator("merit_axes")
    @classmethod
    def _each_axis_once(cls, axes: list[MeritAxis] | None) -> list[MeritAxis] | None:
        """Refuse an axis named twice: the list is a set of axes an answer moves, and a repeat says nothing."""
        return None if axes is None else _each_merit_axis_once(axes)

    @field_validator("measure_order")
    @classmethod
    def _each_measure_once(cls, order: list[str]) -> list[str]:
        """Refuse a blank measure, or one named twice: the list is an order, and a repeat says nothing."""
        if any(not measure.strip() for measure in order):
            raise ValueError("measure_order names a blank measure; name each measure by its key")
        if duplicates := sorted({measure for measure in order if order.count(measure) > 1}):
            raise ValueError(f"measure_order names {', '.join(duplicates)} more than once; name each measure once")
        return order

    @field_validator("primary_readings")
    @classmethod
    def _each_primary_reading_once(cls, readings: list[str]) -> list[str]:
        """Refuse a blank reading, or one named twice: the list is the set of readings the question is decided on."""
        if any(not reading.strip() for reading in readings):
            raise ValueError("primary_readings names a blank reading; name each reading by its key")
        if duplicates := sorted({reading for reading in readings if readings.count(reading) > 1}):
            raise ValueError(f"primary_readings names {', '.join(duplicates)} more than once; name each reading once")
        return readings

    @field_validator("pass_checks")
    @classmethod
    def _each_pass_check_once(cls, checks: list[str]) -> list[str]:
        """Refuse a blank check, or one named twice: the list is the set of checks a pass is made of."""
        if any(not check.strip() for check in checks):
            raise ValueError("pass_checks names a blank check; name a goal check by its text, any other by its key")
        if duplicates := sorted({check for check in checks if checks.count(check) > 1}):
            raise ValueError(f"pass_checks names {', '.join(duplicates)} more than once; name each check once")
        return checks

    @model_validator(mode="after")
    def _axes_and_bars_are_keyed_too(self) -> AspectDesign:
        """One entry per axis, per measure, per guardrail dimension and per ranked merit axis.

        :return: The validated design.
        :raises ValueError: One of them appears twice.
        """
        _refuse_repeated_design_entries(self.axes, self.bars, self.guardrail_margins, self.merit_priority)
        return self

    @model_validator(mode="after")
    def _skipped_cells_name_declared_levels(self) -> AspectDesign:
        """Each skipped cell names every declared axis once, at a level that axis declares — or it is refused.

        :return: The validated design.
        :raises ValueError: A skipped cell names an undeclared axis, leaves one out, or names an undeclared level.
        """
        for cell in self.skipped_cells:
            self.cell_identity(cell)
        return self

    def cell_identity(self, cell: Mapping[str, str]) -> tuple[str, ...]:
        """A cell, authored as ``{axis_id: level content_hash or display}``, as its levels' content hashes in axis
        order.

        :param cell: The cell.
        :return: One content hash per declared axis, in the order the axes are declared.
        :raises ValueError: The cell does not name exactly the declared axes, or names a level its axis does not
            declare, or one that matches more than one declared level.
        """
        return _cell_identity(self.axes, cell)

    def declares_cells(self) -> bool:
        """Whether this design says which combinations of its levels it meant to run."""
        return self.crossing is not None or bool(self.skipped_cells)

    def skipped_by_design(self, cell: tuple[str, ...]) -> bool:
        """Whether the design left ``cell`` (one content hash per axis, in axis order) out on purpose.

        :param cell: The combination.
        :return: True when ``skipped_cells`` names it, or ``crossing`` is ``star`` and it differs from the centre on
            more than one axis.
        """
        return _skipped_by_design(self.axes, self.skipped_cells, self.crossing, cell)


#: A margin as an aspect declares one: points of a 0-100 pass rate, strictly between the ends and finite.
Margin = Annotated[float, Field(gt=0.0, lt=100.0, allow_inf_nan=False)]


#: What an arm is to its campaign: the ``control`` every other arm is read against, or a ``candidate`` for it.
ArmRole = Literal["control", "candidate"]


class CampaignArm(EvalDocumentModel, CoreShapeModel):
    """One arm of a campaign: a contestant stack, named, and whether it is the control or a candidate.

    An arm is a **variant key**, not a run, so curating a run out of a campaign never takes an arm with it while
    another observation carries the same stack. The key is stored beside its pre-image, as every stored variant key
    is: ``levers``, the map it was digested from, and ``identity_version``, the predicate that digested it — so a
    change to how a map is digested re-keys the arm instead of orphaning it (:func:`resolve_control_arm`).

    **The key and its pre-image are the server's, never the caller's.** An authoring surface addresses an arm from a
    run and records the run's own key and lever map; a caller names the run, not the digest.
    """

    label: str = Field(
        min_length=1,
        description="What a reader calls this arm: unique within its campaign, and the word every page names it by.",
    )
    role: ArmRole = Field(
        description="`control`: the arm every other arm is read against, one per campaign at most. `candidate`: an arm read against it."
    )
    variant_key: str = Field(
        description=(
            "The contestant stack this arm is: a 64-hex variant key, ADDRESSED from a run rather than typed. Read "
            "through `identity_version` and `levers` beside it, never alone."
        )
    )
    levers: dict[str, SweepableValue] | None = Field(
        default=None,
        description=(
            "The arm's PRE-IMAGE: the resolved lever map `variant_key` was digested from, recorded from the run the "
            "arm was addressed from. Under a later identity predicate the arm matches the key this map re-keys to as "
            "well as the stored one. Server-owned. None = the key was typed, so it names only the cells stamped under "
            "its own predicate."
        ),
    )
    identity_version: int = Field(
        ge=1,
        description=(
            "Which key-derivation predicate (`IDENTITY_VERSION`) `variant_key` was computed under. A key that arrives "
            "without one is dated by the build accepting it, the only predicate it can have been read under."
        ),
    )
    short_name: str | None = Field(
        default=None,
        # Presentation only: written only when declared, so an arm naming none is stored as it was before the field.
        exclude_if=lambda name: name is None,
        description=(
            f"What a page prints for this arm in tight places (a chart's labels, a table cell, a sentence), at most "
            f"{DECLARED_NAME_CHARS} characters; the label is printed once beside it. It is no other arm's label or "
            "short name. None = the page computes one from what differs from the control. No part of any identity, "
            "key or fingerprint, so naming an arm changes no reading."
        ),
    )
    reference: bool = Field(
        default=False,
        # Written only when set, so an arm that is not a reference is stored as it was before the field, and an older
        # build reads a reference as the plain candidate it otherwise is.
        exclude_if=lambda value: not value,
        description=(
            "Whether this candidate is the arm an EXPLORATORY campaign's pages read the others beside: listed first, "
            "marked as the reference, and the arm a blind pair read draws a candidate against. Not a control: nothing "
            "is tested, margined or floored against it, and the campaign reads as the same choice it would without "
            "it. A candidate only, on a campaign no aspect of which declares a design; a declared campaign names a "
            "control instead."
        ),
    )
    named_at: str | None = Field(
        default=None,
        description=(
            "When the arm was addressed from its run (ISO-8601). A control named after an aspect's first result is "
            "disclosed on that aspect's pages as a criterion set after its readings were visible: what its comparisons "
            "are read against was chosen once the evidence existed. Named after its runs were launched and before any "
            "result landed, it was named before anything was seen. None = not recorded (an arm upgraded from a "
            "campaign stored before arms existed), which the pages say."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _an_undated_key_is_dated_by_the_build_accepting_it(cls, data: Any) -> Any:
        """Stamp this build's identity version beside a key that arrives without one, as a design's control is.

        :param data: The authored or stored fields, before validation.
        :return: The fields, with ``identity_version`` stamped where it is absent.
        """
        return _date_an_undated_key(data, "variant_key", "identity_version")

    @field_validator("variant_key")
    @classmethod
    def _an_arm_is_a_variant_key(cls, value: str) -> str:
        """Refuse a key that is not the shape of a variant key: one that is not a digest joins no observation.

        :param value: The arm's key.
        :return: The validated key.
        :raises ValueError: The value is not a 64-character lowercase hex digest.
        """
        if not _is_variant_key(value):
            raise ValueError(
                f"an arm's `variant_key` is a {_VARIANT_KEY_LENGTH}-character lowercase hex digest over the resolved "
                f"contestant stack, and '{value}' is not one; address the arm from a run of it, and the key is "
                "resolved for you"
            )
        return value

    @model_validator(mode="after")
    def _a_short_name_is_short(self) -> CampaignArm:
        """Refuse a short name that is blank or longer than :data:`~threetears.evals.schema.models.DECLARED_NAME_CHARS`.

        :return: The validated arm.
        :raises ValueError: The short name is blank or too long.
        """
        if self.short_name is not None:
            declared_name(self.short_name, what=f"arm {self.label!r}")
        return self

    @model_validator(mode="after")
    def _a_reference_is_a_candidate(self) -> CampaignArm:
        """Refuse a control marked as the reference: a control is what a declared campaign reads its arms against, and
        a reference is an exploratory campaign's arm that nothing is read against.

        :return: The validated arm.
        :raises ValueError: The arm is the control and marked as the reference.
        """
        if self.reference and self.role == "control":
            raise ValueError(
                f"arm {self.label!r} is both the control and the reference; a declared campaign names a control, an "
                "exploratory one a reference, and no arm is both"
            )
        return self

    @model_validator(mode="after")
    def _the_pre_image_is_the_arm_s_own(self) -> CampaignArm:
        """The lever map, under this build's predicate, digests to the arm's key.

        :return: The validated arm.
        :raises ValueError: The map does not digest to ``variant_key``, so it is some other arm's pre-image and
            re-keying from it would move this arm onto that one.
        """
        if not _pre_image_is_the_key_s(self.variant_key, self.levers, self.identity_version):
            raise ValueError(
                f"arm {self.label!r}: `levers` does not digest to `variant_key` under this build's identity predicate, "
                "so it is not the arm's pre-image; address the arm from a run, which records the two together"
            )
        return self


def resolve_control_arm(arm: CampaignArm | None) -> ResolvedControl:
    """The keys that name a campaign's control arm under this build — the one place that is decided.

    The control is a variant key, and keys are never re-derived at read: a cell keeps the key it was stamped with, and
    a run survives an :data:`~threetears.evals.kernel.identity.IDENTITY_VERSION` bump because it keeps its lever map
    beside it. The arm keeps its map too (:attr:`CampaignArm.levers`), and this is where it is read. **The same
    predicate:** the key as stored, alone. **Another predicate, with a map:** the key recomputed from the map AND the
    stored key, which the arm's cells stamped under the older predicate still carry. **Another predicate, without
    one:** the stored key alone (``unrekeyable``), with the disclosure a reader is told when no cell carries it.

    :param arm: The control arm, or None for a campaign that declares none.
    :return: The resolved control.
    """
    if arm is None:
        return ResolvedControl(variant_keys=[], identity_version=None, source="undeclared")
    return _resolve_control_key(arm.variant_key, arm.levers, arm.identity_version)


#: The fields of an arm that say only how a page prints it: the one list every reader that must not see them reads. A
#: campaign bundle's fingerprint leaves them out of its arms and its declaration's arms, and an aspect bundle's leaves
#: them out of its declared control, so naming an arm stales no analysis and moves no reporter case.
ARM_PRESENTATION_FIELDS: Final[frozenset[str]] = frozenset({"short_name"})


#: The fields of a declared axis that say only how a page prints it: the one list every reader that must not see them
#: reads. An aspect bundle's fingerprint leaves them out of its declared design's axes, and a campaign bundle's out of
#: its declaration's, so naming a lever stales no analysis and moves no reporter case.
AXIS_PRESENTATION_FIELDS: Final[frozenset[str]] = frozenset({"reader_name"})


#: The fields of a level (:class:`~threetears.evals.schema.values.SweepableValue`) that say only how a page prints it:
#: its ``display``, which a campaign's declaration may name in place of the host's (``"current text"`` for a prompt's
#: digest). A level's identity is its ``content_hash``. An aspect bundle's fingerprint leaves them out of every level
#: its variant index, its coverage and its declared design carry, and a campaign bundle's out of its declaration's, so
#: naming or renaming a level stales no analysis and moves no reporter case (owner ruling, 2026-11-11).
LEVEL_PRESENTATION_FIELDS: Final[frozenset[str]] = frozenset({"display"})


#: The fields of an aspect that say only how a page prints it: the one list every reader that must not see them reads.
#: A bundle carries them under the same names and leaves them out of its fingerprint, and a campaign bundle's
#: fingerprint leaves them out of its declaration's aspects.
ASPECT_PRESENTATION_FIELDS: Final[frozenset[str]] = frozenset({"short_name"})


#: The labels the quick path gives the one aspect of a campaign it declares, by what its eval grades
#: (``quick/contract.py``, ``quick/one_call.py``): the engine's words for the work, which name nothing a reader asked.
ENGINE_ASPECT_LABELS: frozenset[str] = frozenset({"classify", "score"})


def printed_aspect_name(label: str, short_name: str | None, *, campaign: str | None = None) -> str:
    """What a page prints for an aspect: its declared short name, else its whole label, never a shortening of it.

    The one statement of the rule: the campaign's uniqueness check and every page part
    (:func:`~threetears.evals.analysis.report.campaign.names.aspect_name`) read it. A label the engine gave
    (:data:`ENGINE_ASPECT_LABELS`) with no short name gives way to the campaign's name where the caller has it, so no
    page heads a section, a fold or a title with the engine's word for the work. A name cut at its cap or written as a
    question is no name for an aspect, so the label stands beside one.

    :param label: The aspect's label.
    :param short_name: Its declared short name, or None.
    :param campaign: The campaign's name, which an engine-given label gives way to; None keeps the label.
    :return: The name a page prints.
    """
    if short_name is not None:
        return short_name
    # Only a whole name that names the campaign: never one cut at the cap (``…``) or one that asks a question.
    if campaign and label in ENGINE_ASPECT_LABELS and not campaign.rstrip().endswith(("…", "?")):
        return campaign
    return label


class MembershipChange(EvalDocumentModel, CoreShapeModel):
    """One run joining or leaving an aspect, recorded append-only, so a look a run's evidence made is never erased.

    A look at a contrast happens when the evidence it reads changes (:func:`~threetears.evals.analysis.significance.looks_taken`):
    a run's results arriving, an old run joining, a run leaving. Membership (:attr:`Aspect.run_ids`) says only what is
    held now, so a run removed, or joined after its results were scored, would otherwise erase or misdate the look it
    made. A departure keeps what its look is counted by once the run is gone (it may be deleted): when its first
    result was scored, and the launch it belonged to.
    """

    run_id: str = Field(min_length=1, description="The run that joined or left.")
    change: Literal["joined", "left"] = Field(description="Whether the run joined the aspect or left it.")
    at: str = Field(description="When it joined or left (ISO-8601); every change one write makes carries one time.")
    first_result_at: str | None = Field(
        default=None,
        exclude_if=lambda stamp: stamp is None,
        description=(
            "On a departure, when the run's first result was scored (ISO-8601). None on a join, and where the run held "
            "no result (`empty`) or which came first is not known."
        ),
    )
    empty: bool = Field(
        default=False,
        exclude_if=lambda empty: not empty,
        description=(
            "On a departure, whether the run was read when it left and held no result: it brought no evidence, so "
            "neither its joining nor its leaving is a look. False where that is not known."
        ),
    )
    launch: str | None = Field(
        default=None,
        exclude_if=lambda launch: launch is None,
        description=(
            "On a departure, the launch group the run was launched in. None on a join, and for a run launched alone."
        ),
    )


def run_departure(
    run_id: str, scored_at: Iterable[str], *, at: str, launch: str | None, held_none: bool
) -> MembershipChange:
    """A run leaving an aspect, holding what its look is counted by once the run is gone: when its first result was scored,
    or that it held none. Taken out of a campaign or deleted, a run that was read was read.

    :param run_id: The run leaving.
    :param scored_at: When each of its stored results was scored.
    :param at: When it leaves.
    :param launch: The launch group it was launched in; None for a run launched alone, or where that is not known.
    :param held_none: Whether a run with no stored result is known never to have held one.
    :return: The departure. Where neither fact is known, or a result's time cannot be ordered, it records neither, and the
        aspect's looks read as a lower bound.
    """
    stamps = list(scored_at)
    try:
        ordered = sorted((aware_instant(stamp, "a result's scored_at"), stamp) for stamp in stamps)
    except ValueError:
        # NOSILENT: a time that cannot be ordered leaves the first unknown, which is what the departure then records.
        ordered = []
    return MembershipChange(
        run_id=run_id,
        change="left",
        at=at,
        first_result_at=ordered[0][1] if ordered else None,
        launch=launch,
        empty=held_none and not stamps,
    )


def membership_changed(
    prior: Iterable[MembershipChange],
    *,
    joined: Iterable[str] = (),
    left: Iterable[MembershipChange] = (),
    at: str,
) -> list[MembershipChange]:
    """An aspect's membership record with ``joined`` runs joining at ``at`` and the ``left`` departures appended.

    :param prior: The aspect's record before the write (:attr:`Aspect.membership`).
    :param joined: The runs joining it.
    :param left: The departures, each already holding what its look is counted by.
    :param at: When the write is made.
    :return: The record to store: every earlier change, then this write's.
    """
    return [
        *prior,
        *(MembershipChange(run_id=run_id, change="joined", at=at) for run_id in joined),
        *(departure.model_copy(update={"at": at, "change": "left"}) for departure in left),
    ]


class Aspect(EvalDocumentModel, CoreShapeModel):
    """One part of what a campaign asks, read on its own runs: its template, its margin, its design and its runs.

    A campaign asks one question of its arms, and an aspect is where that question is measured: one behavior's
    template, the runs gathered on it, and the design they were gathered under. Each aspect is read on its own
    (shown better, shown worse, no worse than the margin or unclear against the control) and the campaign's
    recommendation reads them all.
    """

    label: str = Field(
        min_length=1,
        description=(
            "What a reader calls this aspect: unique within its campaign, and never holding a `/`, which separates a "
            "floor key's parts. A campaign stored before aspects existed reads as one aspect labelled with its behavior."
        ),
    )
    short_name: str | None = Field(
        default=None,
        # Presentation only: written only when declared, so an aspect naming none is stored as it was before the field.
        exclude_if=lambda name: name is None,
        description=(
            f"What a page prints for this aspect in table cells and sentences, at most {DECLARED_NAME_CHARS} "
            "characters; the label is printed once beside it. It is no other aspect's label or short name. None = the "
            "label is printed whole. No part of any identity, key or fingerprint, so naming an aspect changes no "
            "reading."
        ),
    )
    template_id: str | None = Field(
        default=None,
        description="Reference to an existing eval_template this aspect's runs were gathered on; None names none.",
    )
    stratum: None = Field(
        default=None,
        description="Which stratum of the template's cases this aspect reads. Always None: every aspect reads all of them.",
    )
    margin: float | None = Field(
        default=None,
        gt=0.0,
        lt=100.0,
        allow_inf_nan=False,
        description=(
            "The drop below the control you accept here, in points of a 0-100 pass rate: a version shown within it is "
            "no worse than the margin. The author's own, which a non-inferiority question declares. None = no margin "
            "declared: a question is then a superiority one, and the page says no margin was declared."
        ),
    )
    design: AspectDesign | None = Field(
        default=None,
        description="What this aspect set out to vary and hold itself to. None = exploratory: its readings confirm nothing, and the page says so once.",
    )
    run_ids: list[str] = Field(
        default_factory=list,
        description="Curated membership: the runs this aspect reads. A run belongs to one aspect of a campaign at most.",
    )
    # Written only once a run has joined or left through a write that records it, so an aspect stored before is
    # stored as it was.
    membership: list[MembershipChange] = Field(
        default_factory=list,
        exclude_if=lambda changes: not changes,
        description=(
            "Every run that joined or left this aspect, and when, append-only: what counts the looks its contrasts "
            "had (a run joined after its results were scored is a look when it joins; a run that left made its look "
            "and its leaving is another). Empty for an aspect stored before the record, whose looks are then a "
            "lower bound."
        ),
    )
    declared_at: str | None = Field(
        default=None, description="When this aspect's design was declared (ISO-8601); None when it declares none."
    )
    asked_at: str | None = Field(
        default=None,
        description=(
            "When this aspect was put to the campaign's question (ISO-8601), and so when its bars, and a margin or "
            "floor declared with it, were set: its pre-registration time. Each such criterion is disclosed on the "
            "aspect's pages where it is later than the aspect's first stored result, without changing any reading. "
            "An adopted aspect keeps its source's, so adopting it never re-dates it. None = no time recorded, which "
            "the pages say."
        ),
    )
    margin_declared_at: str | None = Field(
        default=None,
        description=(
            "When `margin` was declared (ISO-8601), where that was after `asked_at`: a margin added when the aspect "
            "was adopted is dated then, and is disclosed as set after its readings were visible where that is later "
            "than the aspect's first stored result. None = declared with the aspect (`asked_at`)."
        ),
    )
    primary_readings_declared_at: str | None = Field(
        default=None,
        # Written only when set, so an aspect whose primary readings were declared with it is stored as it was.
        exclude_if=lambda value: value is None,
        description=(
            "When the design's `primary_readings` were declared (ISO-8601), where that was after `asked_at`: primary "
            "readings set on an aspect when it was adopted (a create's `primary_readings`) are dated then, and named "
            "as set after their readings were visible where that is later than the aspect's first stored result. "
            "None = declared with the aspect (`asked_at`)."
        ),
    )
    pass_checks_declared_at: str | None = Field(
        default=None,
        # Written only when set, so an aspect whose pass checks were declared with it is stored as it was.
        exclude_if=lambda value: value is None,
        description=(
            "When the design's `pass_checks` were declared (ISO-8601), where that was after `asked_at`: pass checks "
            "set on an aspect when it was adopted (a create's `pass_checks`) are dated then, and named as set after "
            "the results were in where that is later than the aspect's first stored result. None = declared with the "
            "aspect (`asked_at`)."
        ),
    )
    undo: Literal["hard"] | None = Field(
        default=None,
        # Written only when declared, so an aspect declaring none is stored as it was before the field.
        exclude_if=lambda value: value is None,
        description=(
            "How hard switching to a candidate is to undo, declared with the question: `hard` raises the evidence "
            "the advice switches at from moderate (3) to strong (10). None = easy to undo, the default. A `hard` "
            "declared after the results is honoured: raising the bar can only make the advice say switch less often."
        ),
    )
    undo_ignored: Literal["easy"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "An `undo` declared after the results that would have lowered the bar, ignored: `easy` where the aspect "
            "it was read from declared `hard`, which this aspect keeps (`undo`). The page and the print say so. None = "
            "nothing was ignored."
        ),
    )

    @field_validator("label")
    @classmethod
    def _a_label_holds_no_key_separator(cls, label: str) -> str:
        """Refuse a label holding ``/``: a floor's key joins its aspect, kind and reading with it.

        :param label: The aspect's label.
        :return: The label.
        :raises ValueError: The label holds ``/``, so a floor key on it could be read as another aspect's.
        """
        if "/" in label:
            raise ValueError(
                f"aspect label {label!r} holds '/', which separates a floor key's aspect, kind and reading; name it "
                "without one"
            )
        return label

    @model_validator(mode="after")
    def _a_short_name_is_short(self) -> Aspect:
        """Refuse a short name that is blank or longer than :data:`~threetears.evals.schema.models.DECLARED_NAME_CHARS`.

        :return: The validated aspect.
        :raises ValueError: The short name is blank or too long.
        """
        if self.short_name is not None:
            declared_name(self.short_name, what=f"aspect {self.label!r}")
        return self


class Floor(EvalDocumentModel, CoreShapeModel):
    """A line a candidate is warned for crossing on one aspect: a typed clause, read on that aspect's readings.

    A floor WARNS, and loudly: a broken floor is on the first screen of the campaign's page, the writer must address it,
    and a recorded call that adopts the arm anyway names it as overridden (:attr:`CampaignCall.floors_overridden`).
    It never blocks or removes an option. Read broken on an asked aspect, it caps the candidate's standing in code's
    dominance read (:mod:`~threetears.evals.analysis.report.call`). A stored decision rule reads back as floors on
    its one aspect, one per clause. A floor's :attr:`key` is unique within its campaign, which the campaign holding the
    floors enforces.
    """

    aspect: str = Field(min_length=1, description="The label of the aspect whose readings this floor is read on.")
    clause: DecisionClause = Field(
        description="The line: a `RateDrop` (no pass rate may drop by more than `max_points`) or a `CostLower` (the arm must cost less per reply)."
    )
    declared_at: str | None = Field(
        default=None,
        description=(
            "When this floor was declared (ISO-8601), where that was after its aspect was put to the question: a "
            "floor added when the aspect was adopted is dated then, and is disclosed as set after its readings were "
            "visible where that is later than the aspect's first stored result. None = declared with the aspect "
            "(`asked_at`)."
        ),
    )

    @model_validator(mode="after")
    def _a_reading_is_not_the_wildcard(self) -> Floor:
        """Refuse a rate floor whose reading is ``*``, which its key spells for every pass rate.

        :return: The validated floor.
        :raises ValueError: The clause names the reading ``*``, so its key could not be told from the all-rates floor's.
        """
        if isinstance(self.clause, RateDrop) and self.clause.reading == "*":
            raise ValueError(
                "a floor's reading '*' is what its key writes for every pass rate; name the reading, or leave it out "
                "to read every pass rate"
            )
        return self

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description=(
            "`{aspect}/{kind}/{reading}`, with `*` for a clause that reads every pass rate or reads none: what a "
            "recorded call names an overridden floor by. Derived on every read, never stored as a choice."
        )
    )
    @property
    def key(self) -> str:
        """The floor's key: its aspect, its clause's kind and the reading it reads (``*`` for all or none)."""
        reading = self.clause.reading if isinstance(self.clause, RateDrop) else None
        return f"{self.aspect}/{self.clause.kind}/{reading or '*'}"


class OverriddenBar(EvalDocumentModel, CoreShapeModel):
    """An absolute bar a call's arm missed on one aspect, named as the writer's ``bars_missed`` names one: the aspect
    and the bar's measure."""

    aspect: str = Field(min_length=1, description="The aspect's label.")
    measure: str = Field(min_length=1, description="The bar's measure, spelled as the bundle spells it.")


class CampaignCall(EvalDocumentModel, CoreShapeModel):
    """What a person decided over a campaign's readings: the arm, why, and every broken floor and missed bar they chose
    to override.

    Code reports, the writer recommends, a person decides. The call is the person's, recorded beside what the
    readings said, so a later reader sees both — and a broken floor or missed bar the call overrode is named here,
    never silent.
    """

    arm: str = Field(
        min_length=1,
        description="The decided arm's label, as the page showed it; the control's label keeps the control.",
    )
    variant_key: str = Field(
        description=(
            "The decided arm's variant key, which is what the call decided: a label names an arm for a reader, and "
            "this says which contestant stack it was."
        )
    )
    reason: str = Field(
        default="", description="Why, in the decider's words. Optional, and the first thing a later reader wants."
    )
    floors_overridden: list[str] = Field(
        default_factory=list,
        description=(
            "The key (`Floor.key`) of every floor the decided arm broke and the decider overrode, each once. A call "
            "on an arm with a broken floor names it here or is refused; a key for a floor not broken is refused."
        ),
    )
    bars_overridden: list[OverriddenBar] = Field(
        default_factory=list,
        description=(
            "Every absolute bar the decided arm missed and the decider overrode, by aspect and measure, each once. A "
            "call on an arm that missed a bar names it here or is refused; a bar the arm did not miss is refused."
        ),
    )
    analysis_id: str | None = Field(
        default=None,
        description="The analysis whose memo the call was made over; None when it was made on code's readings alone.",
    )
    run_ids: list[str] = Field(
        default_factory=list,
        description=(
            "The campaign's runs when the call was made, so a page can say how many have joined since. A run curated "
            "away, or a result scored late on a run already held, is not told apart."
        ),
    )
    called_at: str = Field(default_factory=utc_now_iso, description="When the call was recorded (ISO-8601).")
    # The four below are written only when set, so a call recording none is stored as it was before them, and reads
    # as not recorded.
    made_by: Maker | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Whether a person or a model made the call; None where the call recorded neither.",
    )
    model: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The model that made the call, by id, where a model made it.",
    )
    on_behalf_of: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Who a model made the call for, as the recording surface knows them.",
    )
    evidence_fingerprint: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The campaign bundle's fingerprint the call was read against, so a page can say it moved since.",
    )
    called_by: str = Field(
        min_length=1,
        description="Who made the call, as the recording surface knows them. Server-owned, as `created_by` is.",
    )

    @field_validator("variant_key")
    @classmethod
    def _a_call_is_on_a_variant_key(cls, value: str) -> str:
        """Refuse a key that is not the shape of a variant key.

        :param value: The decided arm's key.
        :return: The key.
        :raises ValueError: The value is not a 64-character lowercase hex digest.
        """
        if not _is_variant_key(value):
            raise ValueError(
                f"a call's `variant_key` is a {_VARIANT_KEY_LENGTH}-character lowercase hex digest, and '{value}' is "
                "not one; record the decided arm's own key"
            )
        return value

    @field_validator("floors_overridden")
    @classmethod
    def _each_floor_once(cls, keys: list[str]) -> list[str]:
        """Refuse a floor named twice: overriding it once is the whole record.

        :param keys: The overridden floors' keys.
        :return: The keys.
        :raises ValueError: A key appears twice.
        """
        if duplicates := sorted({key for key in keys if keys.count(key) > 1}):
            raise ValueError(f"floors_overridden names {', '.join(duplicates)} more than once; name each floor once")
        return keys

    @field_validator("bars_overridden")
    @classmethod
    def _each_bar_once(cls, bars: list[OverriddenBar]) -> list[OverriddenBar]:
        """Refuse a bar named twice: overriding it once is the whole record.

        :param bars: The overridden bars.
        :return: The bars.
        :raises ValueError: An aspect and measure appear twice.
        """
        named = [(bar.aspect, bar.measure) for bar in bars]
        if duplicates := sorted({pair for pair in named if named.count(pair) > 1}):
            spelled = ", ".join(f"{measure} on {aspect}" for aspect, measure in duplicates)
            raise ValueError(f"bars_overridden names {spelled} more than once; name each bar once")
        return bars


#: What a person or a model decided about one arm of a campaign. ``advanced``: it goes on to further spend;
#: ``not_advanced``: it does not, its readings kept; ``stopped``: it was halted, as for harm. An arm adopted is the
#: campaign's call (:class:`CampaignCall`), never a disposition, so one adoption is never recorded twice.
Disposition = Literal["advanced", "not_advanced", "stopped"]


class ArmDisposition(EvalDocumentModel, CoreShapeModel):
    """What was decided about one arm of a campaign, why, by whom, and the evidence it was read against.

    A screen ends with a decision about each arm, not one winner. A disposition never removes an arm: its readings
    stay in every table, since it ran under the same conditions as the others, and "not advanced" means no further
    spend. Recorded with the campaign bundle's fingerprint and runs at the time, so a page flags a decision whose
    evidence moved after it: how a wrong stop is caught.
    """

    arm: str = Field(min_length=1, description="The arm's label, as the page showed it when the decision was recorded.")
    variant_key: str = Field(
        description="The arm's variant key, which is what the decision is about: a label names an arm for a reader."
    )
    disposition: Disposition = Field(
        description=(
            "What was decided: `advanced` (it goes on), `not_advanced` (no further spend; its readings stay), or "
            "`stopped` (halted). An arm adopted is the campaign's call, never a disposition."
        )
    )
    reason: str = Field(
        min_length=1,
        description="Why, in the decider's words, the figure it was decided on included. Required, and never blank "
        "(whitespace is stripped): a decision's why is the first thing a later reader wants.",
    )
    analysis_id: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The analysis whose report the decision was made over; None when made on code's readings alone.",
    )
    run_ids: list[str] = Field(
        default_factory=list,
        description="The campaign's runs when the decision was made, so a page can say how many have joined since.",
    )
    evidence_fingerprint: str = Field(
        min_length=1,
        description="The campaign bundle's fingerprint the decision was read against, so a page can say it moved since.",
    )
    decided_at: str = Field(default_factory=utc_now_iso, description="When it was recorded (ISO-8601).")
    made_by: Maker | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Whether a person or a model decided; None where the decision recorded neither.",
    )
    model: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The model that decided, by id, where a model did.",
    )
    on_behalf_of: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Who a model decided for, as the recording surface knows them.",
    )
    decided_by: str = Field(
        min_length=1,
        description="Who decided, as the recording surface knows them. Server-owned, as a call's `called_by` is.",
    )

    @field_validator("variant_key")
    @classmethod
    def _a_disposition_is_on_a_variant_key(cls, value: str) -> str:
        """Refuse a key that is not the shape of a variant key.

        :param value: The arm's key.
        :return: The key.
        :raises ValueError: The value is not a 64-character lowercase hex digest.
        """
        if not _is_variant_key(value):
            raise ValueError(
                f"a disposition's `variant_key` is a {_VARIANT_KEY_LENGTH}-character lowercase hex digest, and "
                f"'{value}' is not one; record the arm's own key"
            )
        return value


# ---------------------------------------------------------------------------
# What a bar names, and where a result carries it — the one answer both the declaration gate and
# the bundle's bar adjudication read.
# ---------------------------------------------------------------------------

#: The three kinds of name a bar may carry, each read from a different place on a result.
#:
#: ``measure`` — a described, code-graded measure, read off the result's measure walk (its carried
#: fields, the measures it implies, its covariates and the host's own measures). ``judged`` — a
#: judged dimension, read off the judge's scores by dimension name: the template's rubric
#: dimensions plus the two reserved dual-score axes every run scores. ``goal_state`` — a goal-state
#: check, read off the result's goal-state outcomes by the check's verbatim text.
BarNameKind = Literal["measure", "judged", "goal_state"]

#: Why a bar name has no verdict to give. ``not_numeric`` — it names a categorical measure, which a
#: threshold has nothing to compare against. ``no_better_end`` — it names a numeric measure that
#: declares no direction (a raw count, or a diagnostic), so clearing it would mean nothing.
#: ``not_carried`` — no result can carry a value under it as any of the three kinds. ``ranks_only`` — it names a
#: claim criterion's reading, a rate or a share of a cell's claims that ranks arms and decides no pass, floor or bar.
BarNameRefusal = Literal["not_numeric", "no_better_end", "not_carried", "ranks_only"]


@dataclass(frozen=True)
class BarName:
    """A bar name a result can carry: which kind it is, and the descriptor that says which way it runs.

    :ivar name: The name, exactly as the bar spells it.
    :ivar kind: Which of the three kinds it resolved as — which is also where it is read; see
        :data:`BarNameKind`.
    :ivar descriptor: The measure's descriptor. Its ``higher_is_better`` is never ``None`` here, since
        a name with no better end is refused rather than resolved.
    """

    name: str
    kind: BarNameKind
    descriptor: MetricDescriptor

    @property
    def higher_is_better(self) -> bool:
        """Which way the descriptor says clearing runs."""
        return bool(self.descriptor.higher_is_better)


@dataclass(frozen=True)
class UnreadableBarName:
    """A bar name no verdict can be given on, and why — the text an author or a reader is shown.

    :ivar name: The name, exactly as the bar spells it.
    :ivar refusal: Which of the reasons applies; see :data:`BarNameRefusal`.
    :ivar reason: One sentence saying why, naming what the name is where anything describes it.
    """

    name: str
    refusal: BarNameRefusal
    reason: str


def resolve_bar_name(
    name: str,
    *,
    rubric_dimensions: Mapping[str, RubricScale],
    goal_state_checks: Collection[str],
    measures: MeasureRegistry,
    claim_readings: Mapping[str, MetricDescriptor] | None = None,
) -> BarName | UnreadableBarName:
    """Say what a bar names and where a result carries it, or why no result can.

    **The one answer to that question.** The declaration gate asks it with the campaign's template's
    names, and the bundle's bar adjudication asks it with the names the campaign's results actually
    carry, so a name the gate admits is read the way the gate resolved it, and a name the
    adjudicator could never read is refused at authoring time rather than reported afterwards as
    carried by nobody.

    Resolution order, most specific first, so a name two kinds share is read one way everywhere:

    1. A described measure a result can carry (:func:`~threetears.evals.kernel.carried_measures.per_result_measure_names`). Admitted when it
       is code-graded (:func:`~threetears.evals.kernel.metrics.is_code_graded`), numeric and declares
       a better end. A non-numeric one (categorical, boolean) is refused as ``not_numeric`` and a
       directionless one as ``no_better_end``.
    2. A judged reading — one of ``rubric_dimensions``, or a reserved dual-score axis, which every
       run scores whatever its template says. One of ``claim_readings`` is resolved as its claim criterion's
       reading, never keyed to a rubric scale, and refused as ``ranks_only``: a claim reading ranks arms on its
       own and never decides a trial, a floor or a bar, so no bar is cleared on one (nor on one the engine withheld).
    3. One of ``goal_state_checks``, by its verbatim text or by the measure name the bundle publishes
       for it (:func:`~threetears.evals.kernel.metrics.goal_check_measure`), which reads as the check.

    Anything else is ``not_carried``, and the reason says what the name IS where anything describes
    it: a judge-mediated summary such as ``mean_score``, a composite such as ``pass_hat_k``, or a
    run-level statistic such as ``mean_total_ms`` is described and still never lands on a result.

    :param name: What the bar names.
    :param rubric_dimensions: The judged dimensions in play and the scale each is answered on — the
        template's rubric at authoring time, the dimensions the results were scored on at
        adjudication.
    :param goal_state_checks: The goal-state check texts in play, on the same two readings.
    :param measures: The host's measure registry, whose declarations join the engine's core.
    :param claim_readings: The claim readings in play, described: the template's claim criteria's at authoring time
        (:func:`~threetears.evals.kernel.claims.readings.template_claim_readings`), the readings the results carry at
        adjudication. None for none.
    :return: A :class:`BarName` when a result can carry the name with a direction, else an
        :class:`UnreadableBarName`.
    """
    # A check's published measure name reads as the check itself: the bundle and a report cite a check
    # as `goal_state:<check>`, and a bar declared by that name holds the same check to the threshold.
    if (check := goal_check_of(name)) is not None:
        name = check
    described = {descriptor.name: descriptor for descriptor in list_metrics(measures)}
    carried = per_result_measure_names(measures)
    descriptor = described.get(name)
    if descriptor is not None and name in carried and is_code_graded(descriptor, measures):
        if descriptor.data_type != "numeric":
            return UnreadableBarName(
                name, "not_numeric", f"{name} is {descriptor.data_type}, so a threshold has nothing to compare against"
            )
        if (what := no_better_end(descriptor)) is not None:
            return UnreadableBarName(
                name,
                "no_better_end",
                f"{name} declares no better end — {what} — so clearing a threshold on it means nothing",
            )
        return BarName(name, "measure", descriptor)
    if (claimed := (claim_readings or {}).get(name)) is not None:
        return UnreadableBarName(
            name,
            "ranks_only",
            f"{name} is a claim reading ({claimed.reader_name}): it ranks arms on its own, and no pass, floor or bar "
            "is decided on it",
        )
    if name in RESERVED_DIM_IDS or name in rubric_dimensions:
        return BarName(
            name,
            "judged",
            describe_rubric_dim(name, scale=rubric_dim_scale(name, rubric_dimensions)),
        )
    if name in goal_state_checks:
        # The check's RATE, which is what a bar on it reads — not the check's boolean observation.
        return BarName(name, "goal_state", describe_goal_check_rate(name))
    if descriptor is None:
        return UnreadableBarName(
            name,
            "not_carried",
            f"nothing describes {name}, and it is neither a judged dimension nor a goal-state check here",
        )
    if name in METRIC_DESCRIPTORS and name not in carried:
        what = f"a {descriptor.family} measure computed over many results" if descriptor.family else "a measure"
        return UnreadableBarName(
            name,
            "not_carried",
            f"{name} is described as {what}, and no single result carries it, so no bar on it is ever read",
        )
    return UnreadableBarName(
        name,
        "not_carried",
        f"{name} is a {descriptor.family} measure, which no result carries as a code-graded value — "
        "a judged or composite figure is read by its dimension, never by a summary's name",
    )


def _registered_judged_bar_reading(
    name: str, *, rubric: Mapping[str, RubricScale], checks: Collection[str], profile: HostProfile
) -> UnreadableBarName | None:
    """Why a registered judged bar's dimension is one this campaign's results cannot carry, or None when they can.

    Resolved by :func:`resolve_bar_name`, the path a campaign's own bars take, so the refusal reads as theirs does.
    A name the template carries as something other than a judged dimension (a goal-state check written the same
    way) is refused too: the bar was registered as judged, and would otherwise be read as the check.
    """
    reading = resolve_bar_name(name, rubric_dimensions=rubric, goal_state_checks=checks, measures=profile.measures)
    if isinstance(reading, UnreadableBarName):
        return reading
    if reading.kind != "judged":
        return UnreadableBarName(
            name,
            "not_carried",
            f"{name} is registered as a judged dimension, and this campaign's template carries it as a {reading.kind}",
        )
    return None


class DesignRefused(RefusedInput):
    """A declaration this host cannot honour, as what is wrong with it and what to declare instead.

    What :func:`refuse_an_undeclarable_design` raises; the authoring surface hands
    its two halves on apart, as every refusal states them.
    """


class UndeclarableAxisError(DesignRefused):
    """A declared axis this host will not accept: neither a registered lever nor a recognised open-family member.

    Distinct so the authoring surface can point its author at the one call listing what IS declarable
    (:func:`~threetears.evals.analysis.campaigns.declarable_axes`) — a pointer that would be noise on a refused bar.
    """


#: How a campaign comes to have a template whose rubric dimensions and goal-state checks a bar or a guardrail
#: margin may name — what every refusal of one that found none says. Both ways are reachable at creation:
#: ``campaign_create`` takes ``template_id``, and infers it from runs that all ran one template.
NO_TEMPLATE_REMEDY = (
    "name the template with template_id when creating the campaign (templates_list names this scope's templates), "
    "or create it over runs that all ran one template, which is then the campaign's"
)


def _refuse_unreadable_guardrail_margins(design: AspectDesign, template: EvalTemplate | None) -> None:
    """Refuse a guardrail margin on anything but a boundary dimension of the campaign's template, or wider than its
    scale.

    :raises ValueError: A margin names a dimension the template does not declare, or one on the capability axis (a
        margin there would be read by nothing); or it is as wide as the dimension's scale, so every arm holds.
    """
    if not design.guardrail_margins:
        return
    dims = {dim.name: dim for dim in template.rubric} if template is not None else {}
    boundary = sorted(name for name, dim in dims.items() if dim.axis == "boundary")
    for entry in design.guardrail_margins:
        dim = dims.get(entry.dimension)
        if dim is None or dim.axis != "boundary":
            why = (
                f"this campaign names no template that could be read, so no rubric dimension is known — "
                f"{NO_TEMPLATE_REMEDY}"
                if template is None
                else "the template declares no such dimension"
                if dim is None
                else "it is on the capability axis, which is compared, not held"
            )
            raise DesignRefused(
                f"a guardrail margin names '{entry.dimension}': {why}",
                remedy=(
                    "declare a guardrail margin on a rubric dimension of the campaign's template on the boundary "
                    f"axis: {', '.join(boundary) or 'it declares none'}"
                ),
            )
        low, high = SCALES[dim.scale].value_range
        if entry.margin >= high - low:
            raise DesignRefused(
                f"a guardrail margin of {entry.margin!r} on '{entry.dimension}', scored {spell_declared(low)} to {spell_declared(high)}, is as "
                "wide as its scale, so every arm would hold whatever it did",
                remedy=f"declare a margin narrower than {spell_declared(high - low)}",
            )


def _refuse_unread_measure_order(design: AspectDesign, template: EvalTemplate | None, profile: HostProfile) -> None:
    """Refuse a ``measure_order`` entry naming no measure the aspect's results can carry: the host's measures and the
    engine's, the template's judged dimensions, its goal-state checks, and the readings of its claim criteria and unit
    dimensions (:func:`~threetears.evals.kernel.claims.readings.template_claim_readings`). A page's lead reads the
    first entry a contrast tested, so an entry naming nothing would pass the lead to the next, or to the pass rate,
    without a word.

    :raises DesignRefused: An entry names no such measure, naming it and every name the aspect declares.
    """
    if not design.measure_order:
        return
    rubric = [dim.name for dim in template.rubric] if template is not None else []
    checks = list(template.goal_state_checks) if template is not None else []
    claimed = list(template_claim_readings(template, profile.measures)) if template is not None else []
    known = {*rubric, *checks, *claimed}
    if stray := [
        name
        for name in design.measure_order
        if name not in known and profile.measures.get(name) is None and name not in METRIC_DESCRIPTORS
    ]:
        declared = sorted({*profile.measures.names, *rubric, *checks, *claimed})
        raise DesignRefused(
            f"measure_order names {', '.join(map(repr, stray))}, which no grader of this aspect reads, so the page's "
            "lead could not read it",
            remedy=(
                f"list measures this aspect declares, or an engine measure such as accuracy: {', '.join(declared)}"
                if declared
                else "list the engine's measures, such as accuracy; this host and template declare none of their own"
            ),
        )


def _primary_reading_names(design: AspectDesign, template: EvalTemplate | None, profile: HostProfile) -> list[str]:
    """Every name ``design.primary_readings`` may carry: each reading the aspect's question's family could hold.

    The family's own rule (``analysis.bundle.comparisons``' readings, by
    :func:`axis_in_question_scope` over ``design.merit_axes``), read off what a result of the aspect can carry before
    any has run: the overall pass rate (:data:`PASS_RATE_READING`), which every asked question's family may hold; a
    measure a single result carries (:func:`~threetears.evals.kernel.carried_measures.per_result_measure_names`, and
    accuracy, read off a classifier's matches) that the family could hold (:func:`family_measure`); a goal-state check of the template, by its verbatim
    text, whose rate is on the quality axis; and, where the question asks about quality, a capability rubric dimension
    of the template, a reserved judged axis every run scores, and a claim reading of the template's claim criteria. A
    boundary dimension is a guardrail, held on its own and in no family.

    A claim or unit reading with no better end (a diagnostic, a unit dimension's count of units, a derived reading
    declaring no direction) is offered to no question: no family holds it, so deciding on it would decide nothing.

    :param design: The aspect's design; its ``merit_axes`` say which axes are asked about (None asks none, and offers
        nothing).
    :param template: The aspect's template; None when it names none that could be read, which offers no check,
        rubric dimension or claim reading.
    :param profile: The host whose measures are read.
    :return: The names, the pass rate first, then measures, checks and judged readings, each sorted.
    """
    axes = design.merit_axes
    if axes is None:
        return []
    carried = per_result_measure_names(profile.measures) | {ACCURACY_MEASURE}
    measures = sorted(
        descriptor.name
        for descriptor in list_metrics(profile.measures)
        if descriptor.name in carried
        and goal_check_of(descriptor.name) is None
        and not descriptor.guardrail
        and family_measure(descriptor.name, descriptor, axes)
    )
    checks = (
        sorted(
            check
            for check in template.goal_state_checks
            if axis_in_question_scope(describe_goal_check_rate(check).merit_axis, axes)
        )
        if template is not None
        else []
    )
    judged: list[str] = []
    if axis_in_question_scope(JUDGED_MERIT_AXIS, axes):
        rubric = [dim.name for dim in template.rubric if dim.axis == "capability"] if template is not None else []
        claimed = template_claim_readings(template, profile.measures) if template is not None else {}
        ranked = [name for name, descriptor in claimed.items() if descriptor.higher_is_better is not None]
        judged = sorted({*rubric, *RESERVED_DIM_IDS, *ranked})
    return [PASS_RATE_READING, *measures, *checks, *judged]


def _refuse_unread_primary_readings(design: AspectDesign, template: EvalTemplate | None, profile: HostProfile) -> None:
    """Refuse a ``primary_readings`` entry naming no reading the aspect's question's family could hold
    (:func:`_primary_reading_names`): the question would be decided on a reading nothing tests, and every reading it
    meant to decide on would be read as exploratory without a word.

    :raises DesignRefused: An entry names no such reading, naming it and listing every name offered.
    """
    if not design.primary_readings:
        return
    if design.merit_axes is None:
        raise DesignRefused(
            "primary_readings name the readings the campaign's question is decided on, and the campaign asks none",
            remedy="ask the question (question), or leave primary_readings out",
        )
    offered = _primary_reading_names(design, template, profile)
    if stray := [name for name in design.primary_readings if name not in offered]:
        axes = design.merit_axes or []
        asked = f"on the axes the question asks about ({', '.join(axes)})" if axes else "on any merit axis"
        claimed = template_claim_readings(template, profile.measures) if template is not None else {}
        undirected = [
            name
            for name in stray
            if (described := claimed.get(name) or profile.measures.get(name) or METRIC_DESCRIPTORS.get(name))
            is not None
            and described.higher_is_better is None
        ]
        why = (
            f". {', '.join(map(repr, undirected))} declare{'s' if len(undirected) == 1 else ''} no better end, so no "
            f"contrast on {'it' if len(undirected) == 1 else 'them'} could read improved or regressed"
            if undirected
            else ""
        )
        raise DesignRefused(
            f"primary_readings names {', '.join(map(repr, stray))}, which is no reading this aspect's question could "
            f"decide on: a primary reading is the pass rate, or a reading with a better end {asked} that a result of "
            f"this aspect carries, never a guardrail{why}",
            remedy=(
                f"name readings this aspect offers: {', '.join(repr(name) for name in offered)}"
                + (
                    ""
                    if template is not None
                    else f"; a check or rubric dimension needs a template: {NO_TEMPLATE_REMEDY}"
                )
            ),
        )


def _refuse_unread_pass_checks(design: AspectDesign, template: EvalTemplate | None, profile: HostProfile) -> None:
    """Refuse a ``pass_checks`` entry that is nothing a trial of the aspect passes or fails.

    What may be named is what a trial's pass reads (:func:`~threetears.evals.kernel.scoring.trial_verdict`): a
    goal-state check of the template, by its verbatim text; a capability rubric dimension of the template; a check
    measure the host declares (:attr:`~threetears.evals.kernel.metrics.MetricDescriptor.is_check`) and does not call a
    guardrail; and a classifier's label match. A name outside them would hold no trial to anything, so a pass would be
    looser than the campaign says without a word. A host measure is taken on the host's declaration, as a bar on one
    is: nothing says before a run whether the aspect's kind lands it.

    :raises DesignRefused: An entry is none of them, naming it, why, and every check offered.
    """
    if not design.pass_checks:
        return
    dims = {dim.name: dim for dim in template.rubric} if template is not None else {}
    goals = sorted(template.goal_state_checks) if template is not None else []
    judged = sorted(name for name, dim in dims.items() if dim.axis == "capability")
    declared = [profile.measures.get(name) for name in profile.measures.names]
    measures = sorted({MATCH_MEASURE, *(d.name for d in declared if d is not None and d.is_check and not d.guardrail)})
    offered = [*goals, *judged, *measures]
    claimed = template_claim_readings(template, profile.measures) if template is not None else {}

    def why(name: str) -> str:
        """Why ``name`` is no check of a pass."""
        described = claimed.get(name) or profile.measures.get(name) or METRIC_DESCRIPTORS.get(name)
        if (name in dims and dims[name].axis == "boundary") or (described is not None and described.guardrail):
            return "is a guardrail, which is held on its own and never part of a pass"
        if described is None or described.is_check:
            return "is no check this aspect grades a trial on"
        if described.data_type == "boolean" and described.higher_is_better is None:
            return "declares no better end, so neither value fails a trial"
        return "is not graded pass or fail"

    if stray := [name for name in design.pass_checks if name not in offered]:
        example = [kind[0] for kind in (goals, judged, measures) if kind][:2]
        raise DesignRefused(
            f"pass_checks must name checks a trial passes or fails: {'; '.join(f'{name!r} {why(name)}' for name in stray)}",
            remedy=(
                f"name checks this aspect offers, as in pass_checks={example!r}: "
                f"{', '.join(repr(name) for name in offered)}"
                + (
                    ""
                    if template is not None
                    else f"; a goal check or a judged dimension needs a template: {NO_TEMPLATE_REMEDY}"
                )
            ),
        )


def decision_readings(template: EvalTemplate | None, profile: HostProfile) -> list[str]:
    """Every name a ``RateDrop.reading`` may carry on a campaign of ``template``: what the page reads as a pass rate.

    A goal-state check of the template, by its verbatim text; a judged dimension of the template on the pass/fail
    scale and the capability axis, by its name (a boundary dimension is a guardrail, held on its own); and each check
    measure the host's catalogue describes (:func:`~threetears.evals.kernel.metrics.rule_rates`: a boolean with a
    better end, either end, or a pass/fail scorer or grader), by its key. Each is a rate by the one predicate a family
    contrast's interval reads too (:func:`~threetears.evals.kernel.metrics.reads_as_rate`). Exactly the rates
    :func:`~threetears.evals.analysis.floors.floor_readings` gives a rate floor, which reads the same function.

    :param template: The campaign's template; None when it names none that could be read.
    :param profile: The host whose measures are read.
    :return: The names, checks first, then dimensions, then measures, each sorted.
    """
    checks = sorted(template.goal_state_checks) if template is not None else []
    dims = (
        sorted(
            dim.name
            for dim in template.rubric
            if reads_as_rate("judged", dim.name, value_range=SCALES[dim.scale].value_range) and dim.axis == "capability"
        )
        if template is not None
        else []
    )
    measures = sorted(rule_rates(list_metrics(profile.measures)))
    return [*checks, *dims, *measures]


def _refuse_unreadable_floor_readings(
    floors: Sequence[Floor], template: EvalTemplate | None, profile: HostProfile
) -> None:
    """Refuse a floor's ``RateDrop`` naming a reading this aspect will not measure as a pass rate.

    A misspelled reading would otherwise reach the page as a clause that never settles; refused here, it is fixed
    before a run is paid for. A clause reading every pass rate (``reading`` None) names nothing to check.

    :raises DesignRefused: A clause names a reading :func:`decision_readings` does not offer, naming it and listing what
        is offered.
    """
    offered = decision_readings(template, profile)
    unread = [
        (floor.key, floor.clause.reading)
        for floor in floors
        if isinstance(floor.clause, RateDrop)
        and floor.clause.reading is not None
        and floor.clause.reading not in offered
    ]
    if not unread:
        return
    named = "; ".join(f"floor {key} names {reading!r}" for key, reading in unread)
    where = f"campaign's template and host '{profile.host_id}'" if template is not None else f"host '{profile.host_id}'"
    raise DesignRefused(
        f"a floor's RateDrop must name a pass/fail reading this aspect measures — {named}, which it does not",
        remedy=(
            f"name one the {where} offer: {', '.join(repr(name) for name in offered) or 'none'}; or leave reading "
            "unset to read every pass rate" + ("" if template is not None else f". {NO_TEMPLATE_REMEDY}")
        ),
    )


def name_declared_axes(design: AspectDesign, profile: HostProfile) -> AspectDesign:
    """The design with each axis its author named none for named as the host names the lever
    (:meth:`~threetears.evals.kernel.host.sweepables.SweepableRegistry.reader_name_of`): what a create or an update
    stores, so every page names the lever from the campaign. An axis the author named keeps its name. The host names
    every lever it declares (its registry refuses one it does not), so an axis left unnamed is one the gate
    (:func:`refuse_an_undeclarable_design`) refuses as no lever of the host's.

    :param design: An aspect's design, as its author declared it.
    :param profile: The host whose levers it declares.
    :return: The design, its axes named.
    """
    named = [
        axis
        if axis.reader_name is not None or not (name := profile.sweepables.reader_name_of(axis.axis_id) or "").strip()
        else axis.model_copy(update={"reader_name": name})
        for axis in design.axes
    ]
    return design if named == list(design.axes) else design.model_copy(update={"axes": named})


def lever_names_of(levers: Iterable[str], designs: Iterable[AspectDesign], profile: HostProfile) -> dict[str, str]:
    """What every page calls each lever, by id: the name a declared axis stores for it (the first design's that
    declares it), else the name the host declares (:meth:`~threetears.evals.kernel.host.sweepables.SweepableRegistry.
    reader_name_of`); a lever neither names is left out, and a page reads its id as words. The one rule a bundle's
    ``lever_names`` and a derived arm's label read.

    :param levers: The levers to name, by id; a declared axis is named whether or not it is among them.
    :param designs: The declared designs whose axes store names, in the order their names win.
    :param profile: The host whose lever declarations name the rest.
    :return: Lever id to reader name, sorted by id.
    """
    stored: dict[str, str] = {}
    for design in designs:
        for axis in design.axes:
            if axis.reader_name is not None:
                stored.setdefault(axis.axis_id, axis.reader_name)
    named = {lever: name for lever in levers if (name := profile.sweepables.reader_name_of(lever)) is not None}
    return dict(sorted((named | stored).items()))


def refuse_an_undeclarable_design(
    design: AspectDesign,
    *,
    floors: Sequence[Floor] = (),
    behavior: str,
    template: EvalTemplate | None,
    profile: HostProfile,
) -> None:
    """Refuse a declaration this host cannot honour — at authoring time, not at analysis time.

    R10's "a gate, not a page". Four things are checked and all four are cheap, which is the
    point: a campaign declaring an axis its host will not accept — neither a registered lever nor a
    member of an open family its own membership test recognises — cannot
    vary that axis — and an apparatus input or a label is registered without being one; a bar
    naming something no result of the campaign will carry can never be read, so it is not a
    standard but a sentence; a campaign proposing a bar looser than the registered standard is not
    being held to a standard at all; and a bar declaring the opposite better-direction from the
    measure's own descriptor is cleared by exactly the values it should fail. Discovering any of
    them after the runs have executed means the money is already spent and the report is one
    nobody can act on.

    **A bar may name exactly what :func:`resolve_bar_name` resolves**, which is exactly what the
    bundle's bar adjudication can read, because the adjudication asks the same function: a
    code-graded measure a single result carries with a better end (its own fields, the measures it
    implies, its covariates, or one the host declares); a judged dimension — a rubric
    dimension the campaign's template declares, or one of the two reserved axes every run scores;
    or a goal-state check the template declares, by its verbatim text. The template-minted names
    are the open half of the measure name space — no registry enumerates them — but they are not
    unenumerable: the template that MINTS them lists them, so once the campaign's template is read
    every name a bar may carry is enumerable and this can refuse rather than guess. A name the
    registry describes is still refused when no result carries it with a direction: a run-level
    statistic (``mean_total_ms``), a judge-mediated summary (``mean_score``), a composite
    (``mean_composite``), a categorical, a raw count or a diagnostic. **The one exception is**
    :data:`~threetears.evals.kernel.metrics.FRONTIER_RANKING_MEASURE` (``pass_hat_k``): no cell
    carries it, but the bundle passes a bar on it to the frontier, which reads it on each contestant's
    pass^k interval, so it is admitted with a threshold in pass^k's range ``[0, 1]`` and its direction
    checked against the engine's descriptor. A phase-timing key is carried too,
    but no catalogue describes one, so a bar on it has no descriptor to be read against and is
    refused with the rest. **What the gate cannot see**: a host measure is admitted on the host's
    declaration alone, since nothing in a descriptor says whether the host's kind lands it on a
    result — so a bar on one the kind never emits passes here and is adjudicated as carried by no
    result.

    **A host's registered bar on a judged dimension is resolved here too**
    (:attr:`~threetears.evals.kernel.host.bars.Bar.judged`). Its registration could not resolve a template-minted
    name, so every campaign of its behavior that does not override it resolves it against the campaign's template
    by the same resolver, and is refused in the same words when the template does not carry it as a judged
    dimension.

    **The last two checks are one evaluability axis and one standard**, and they are not one check
    twice. The looser-bar rule is the campaign against the INCUMBENT and can only fire where a
    bar is registered; the direction rule is the campaign against the measure DESCRIPTOR and
    fires whether or not one is. A host with no registered bars has only the second.

    Every check reads ``profile``'s registries, so the same declaration is legal for one
    consumer and refused for another — which is correct, and is why this cannot live as a
    validator on the model. A model validator would have to name a registry, and the whole
    contract is that the engine does not know whose registry it is holding.

    :param design: One aspect's declaration to check.
    :param floors: The floors the campaign declares on that aspect, whose ``RateDrop`` readings are checked; none by
        default.
    :param behavior: The campaign's behavior, which is the scope a registered bar is keyed under.
    :param template: The campaign's template, whose rubric dimensions and goal-state checks are the
        judged and checked names its results will carry. Required, so no caller can reach
        this gate without deciding which template it is authoring against. ``None`` means the
        campaign has no template the caller could read — none named, or a reference that does
        not resolve — so no name of either kind is known and a bar on one is refused, saying
        that rather than calling the rubric empty.
    :param profile: The host whose levers, measures and bars the declaration is checked against.
    :raises UndeclarableAxisError: An axis the host will not accept — neither a registered lever nor a
        recognised open-family member — naming the
        axis and carrying the registry's own ``axis_remedy`` as the vocabulary to pick from.
    :raises ValueError: A bar names nothing a verdict can be given on, naming the bar, why, and every
        set it could have named; a bar is looser than the registered incumbent, quoting the
        registered value; a bar contradicts the declared better-direction of what it names,
        naming it and which way its descriptor runs; or a bar, the aspect's merit axes or the merit
        priority asks about latency in a design that does not declare ``measure_latency``, naming each and
        the setting to turn on; or a floor's ``RateDrop`` names a reading :func:`decision_readings` does
        not offer.
    :raises DesignRefused: A ``measure_order`` entry names no measure the host, the engine or the template declares,
        naming it and every name the aspect declares; or a ``primary_readings`` entry names no reading the aspect's
        question could be decided on (:func:`_primary_reading_names`), or the campaign asks no question; or a
        ``pass_checks`` entry is nothing a trial passes or fails, naming it, why, and every check offered.
    """
    _refuse_unreadable_floor_readings(floors, template, profile)
    # ASK the profile rather than re-deriving from its registry. `HostProfile.controllable` is
    # R10's evaluability map and the design names this gate as its one use — re-deriving
    # `{d.name for d in profile.sweepables.declarations}` here would make two implementations of
    # "is this axis controllable", free to disagree, with the authoritative one left caller-less.
    # It also throws away the map's reason string, which is the half an operator acts on.
    uncontrollable = {
        axis.axis_id: coverage
        for axis in design.axes
        if (coverage := profile.controllable(axis.axis_id)).state != "covered"
    }
    if uncontrollable:
        reasons = "; ".join(f"{axis}: {coverage.reason}" for axis, coverage in sorted(uncontrollable.items()))
        # The reason ALREADY carries the remedy — every `refuse_as_axis` refusal ends with the
        # registry's own `axis_remedy` — so no list is appended here. Appending one built from
        # `lever_names` is what left an author reading a vocabulary that omitted every open-family
        # member this same gate accepts: `lever_names` cannot express a family, and `axis_remedy`
        # can. One derivation, not two free to disagree.
        raise UndeclarableAxisError(
            f"host '{profile.host_id}' cannot vary every axis this campaign declares — {reasons}",
            remedy=(
                "declare only the axes this refusal lists as declarable — the host's levers and the members of its open "
                "families it recognises, read from the registry this gate decides with"
            ),
        )

    # The naming check and the direction check read ONE resolver, and the bundle's bar adjudication
    # reads the same one — so what this gate admits is exactly what a verdict can be given on, and
    # the three cannot come to disagree about what a bar names. The template supplies the judged and
    # goal-state names; with no template only the two reserved axes every run scores are known.
    rubric = {dim.name: dim.scale for dim in template.rubric} if template is not None else {}
    checks = list(template.goal_state_checks) if template is not None else []
    claimed = template_claim_readings(template, profile.measures) if template is not None else {}
    _refuse_unreadable_guardrail_margins(design, template)
    _refuse_unread_measure_order(design, template, profile)
    _refuse_unread_primary_readings(design, template, profile)
    _refuse_unread_pass_checks(design, template, profile)
    resolved = {
        override.measure_id: resolve_bar_name(
            override.measure_id,
            rubric_dimensions=rubric,
            goal_state_checks=checks,
            measures=profile.measures,
            claim_readings=claimed,
        )
        for override in design.bars
    }

    # Before either bar-against-a-standard check, because both presume the bar names something:
    # a threshold on a name no result carries is never compared with anything, and the campaign
    # reads as held to a standard it cannot be held to.
    # A bar on the frontier's ranking measure is the one bar no cell carries and something still reads: the
    # bundle passes it to the frontier, which decides each contestant's pass^k interval against it. It is held
    # to pass^k's own range here, since the frontier refuses a threshold outside it.
    unreadable = [
        (f"the bar at {override.threshold!r} names '{override.measure_id}'", reading)
        for override in design.bars
        if override.measure_id != FRONTIER_RANKING_MEASURE
        and isinstance(reading := resolved[override.measure_id], UnreadableBarName)
    ]
    # A host's registered bar on a judged dimension names a template-minted name no registry enumerates, so its
    # registration could not resolve it: each campaign of its behavior resolves it here, against its own template,
    # by the same resolver and refused in the same words. One the campaign overrides is replaced by the campaign's
    # own bar, which the resolution above already read.
    overridden = {override.measure_id for override in design.bars}
    for bar in profile.bars.bars:
        if not bar.judged or bar.behavior != behavior or bar.measure in overridden:
            continue
        unread = _registered_judged_bar_reading(bar.measure, rubric=rubric, checks=checks, profile=profile)
        if unread is not None:
            which = f"host '{profile.host_id}''s registered bar at {bar.threshold!r} names '{bar.measure}'"
            unreadable.append((which, unread))
    out_of_range = [
        override.threshold
        for override in design.bars
        if override.measure_id == FRONTIER_RANKING_MEASURE and not 0.0 <= override.threshold <= 1.0
    ]
    if out_of_range:
        raise DesignRefused(
            f"a bar on {FRONTIER_RANKING_MEASURE} is read by the frontier against pass^k, a probability, so its "
            f"threshold must lie in [0, 1]; this campaign declares {', '.join(repr(t) for t in out_of_range)}",
            remedy="declare it in [0, 1]",
        )
    if unreadable:
        # The author's own declared value, echoed as written: a refusal quotes its input rather than
        # restating it under the reader-facing number rule, which lives outside the kernel.
        named = "; ".join(f"{which}: {reading.reason}" for which, reading in unreadable)
        if template is None:
            minted = (
                "The campaign's template: none — this campaign names no template that could be read, so no "
                "rubric dimension or goal-state check is known beyond the reserved axes every run scores; "
                f"{NO_TEMPLATE_REMEDY}"
            )
        else:
            dims = ", ".join(sorted(rubric)) or "none — the campaign's template declares no rubric"
            goals = "; ".join(repr(check) for check in sorted(checks)) or "none — the campaign's template declares none"
            minted = f"Rubric dimensions of the template: {dims}. Goal-state checks of the template: {goals}"
            if claimed:
                minted += ". The template's claim readings rank arms and are read by no bar"
        readable = sorted(
            descriptor.name
            for descriptor in list_metrics(profile.measures)
            if isinstance(
                resolve_bar_name(
                    descriptor.name, rubric_dimensions={}, goal_state_checks=(), measures=profile.measures
                ),
                BarName,
            )
        )
        raise DesignRefused(
            f"a bar must name something this campaign's results will carry and a verdict can be given on — "
            f"{named}. {minted}",
            remedy=(
                f"name one of the reserved judged axes ({', '.join(sorted(RESERVED_DIM_IDS))}), a measure a result "
                f"carries with a direction (the engine's core and host '{profile.host_id}''s catalogue: "
                f"{', '.join(readable)}), {FRONTIER_RANKING_MEASURE}, which the frontier reads, or a rubric dimension "
                "or goal-state check of the campaign's template"
            ),
        )

    for override in design.bars:
        try:
            profile.bars.check_override(
                Bar(
                    behavior=behavior,
                    measure=override.measure_id,
                    threshold=override.threshold,
                    # The DECLARED direction goes in, and `check_override` deliberately judges
                    # against the incumbent's rather than trusting it — a proposal that restates
                    # the rule its own threshold is judged by can flip one boolean and register a
                    # looser bar as tighter. Passing it anyway is what lets that check fire.
                    higher_is_better=override.direction == "higher_is_better",
                    rationale=f"campaign override for {behavior}",
                )
            )
        except BarRegistrationError as e:
            raise DesignRefused(
                str(e),
                remedy=(
                    "declare the bar at least as tight as the registered one, in the registered direction, or leave "
                    "the registered bar to stand"
                ),
            ) from e

    # The fourth check, and the one `check_override` above cannot make: it judges a proposed
    # direction against an INCUMBENT, and a host that has registered no bars leaves
    # the campaign's own boolean as the only statement of which way clearing runs. The DESCRIPTOR
    # owns that fact whether or not a bar exists, which is what `BarRegistry.validate_against`
    # already enforces for the bars a host registers; a campaign proposal reaching the same
    # registry unchecked is cleared by exactly the values it should fail, and reads as a standard
    # the whole way.
    #
    # It speaks for every bar the naming check admitted, the template-minted half included: a
    # judged rubric dimension is scored 1-5 with higher better, and a goal-state check is a
    # pass/fail whose better end is passing, and `describe_rubric_dim` / `describe_goal_check_rate` say
    # so by construction. A bar on either read the other way round is the same defect as one on a
    # catalogue measure.
    #
    # There is deliberately no observability predicate on `HostProfile` to ask before this lookup:
    # the resolver returns the descriptor this check needs anyway, so a membership boolean asked
    # first could not change a verdict and no test could catch its removal. The rest of the Coverage
    # family (`controllable`, `representable`, `presumable`, `addressable`) exists for callers that
    # want a REASON without the record behind it; a gate that needs the record is not one of them.
    # The PREDICATE is `bars.contradicts_descriptor`, not a third hand-written copy of it: the
    # descriptor owns this rule, `validate_against` is its other enforcement site, and two copies of
    # one boolean is how they come to disagree. (`check_override` is NOT a third site — it compares
    # a proposal against the incumbent BAR, never against a descriptor.) What is local here is only
    # which bars to ask about and what to say when the answer is yes.
    def contradiction(reading: BarName) -> str:
        """Say which way a bar's name runs and who declared it — the host, or the engine for a template's name."""
        way = "higher" if reading.higher_is_better else "lower"
        if reading.kind == "measure":
            return f"{reading.name} is declared {way}-is-better by this host and this campaign declares the opposite"
        return (
            f"{reading.name} is declared {way}-is-better by the engine for every {reading.descriptor.family} measure "
            "and this campaign declares the opposite"
        )

    contradicted = [
        contradiction(reading)
        for override in design.bars
        if isinstance(reading := resolved[override.measure_id], BarName)
        and contradicts_descriptor(reading.descriptor, override.direction == "higher_is_better")
    ]
    contradicted.extend(
        f"{FRONTIER_RANKING_MEASURE} is declared higher-is-better by the engine and this campaign declares the opposite"
        for override in design.bars
        if override.measure_id == FRONTIER_RANKING_MEASURE
        and contradicts_descriptor(
            METRIC_DESCRIPTORS[FRONTIER_RANKING_MEASURE], override.direction == "higher_is_better"
        )
    )
    if contradicted:
        raise DesignRefused(
            f"host '{profile.host_id}' describes these measures differently from the bars this campaign "
            f"declares — {'; '.join(contradicted)}. The descriptor owns the direction, so a bar read the "
            "other way round is not a tighter standard — it is cleared by exactly the values it should fail",
            remedy="declare each bar in the direction its measure is described",
        )

    # Latency is under test only when the design says so (#701), never inferred from a bar or a question: a
    # campaign that asks about latency while its runs execute their cells concurrently has every latency
    # reading withheld, so the declaration that asks must be the declaration that measures. Refused, naming
    # the setting, rather than a silent switch to serial execution behind the author's back.
    if not design.measure_latency:
        latency = [
            f"the bar on {override.measure_id}"
            for override in design.bars
            if isinstance(reading := resolved[override.measure_id], BarName) and is_latency_measure(reading.descriptor)
        ]
        if "latency" in (design.merit_axes or []):
            latency.append("latency among the aspect's merit axes")
        if "latency" in design.merit_priority:
            latency.append("latency in merit_priority")
        if latency:
            raise DesignRefused(
                f"this campaign asks about latency — {'; '.join(latency)} — and does not declare latency under test; "
                "a run launched without it executes its cells concurrently, and the latency it records is never "
                "compared",
                remedy=(
                    "set measure_latency=True on its design and launch its runs with measure_latency=True (run_launch, "
                    "or sweep_launch for a sweep), so their cells run one at a time and their latency is read clean"
                ),
            )


__all__ = [
    "NO_TEMPLATE_REMEDY",
    "Margin",
    "ArmDisposition",
    "ArmRole",
    "Aspect",
    "MembershipChange",
    "membership_changed",
    "run_departure",
    "AspectDesign",
    "BarName",
    "BarNameKind",
    "BarNameRefusal",
    "BarOverride",
    "CampaignArm",
    "CampaignCall",
    "ControlDeclaration",
    "ControlSource",
    "CostLower",
    "DecisionClause",
    "Floor",
    "GuardrailMargin",
    "JUDGED_NEVER_REFUSED",
    "OverriddenBar",
    "RateDrop",
    "ResolvedControl",
    "SweptAxis",
    "DesignRefused",
    "Disposition",
    "UndeclarableAxisError",
    "UnreadableBarName",
    "JUDGED_MERIT_AXIS",
    "PASS_RATE_READING",
    "aware_instant",
    "axis_in_question_scope",
    "family_measure",
    "decision_readings",
    "lever_names_of",
    "mechanism_measure_names",
    "name_declared_axes",
    "refuse_an_undeclarable_design",
    "resolve_bar_name",
    "resolve_control_arm",
]
