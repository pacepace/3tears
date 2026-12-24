"""A campaign read one aspect at a time: what each aspect declared, and the runs it reads.

Every per-aspect reader — the evidence bundle, the floors, the aspect's fold of the page — reads a campaign through
:func:`aspect_view`, never through the stored campaign's fields, so the one place that knows how a campaign holds its
aspects is here. An :class:`AspectView` is the campaign's keys and one aspect: its template, its runs and its
:class:`AspectDeclaration`, which is what the campaign declared as that aspect reads it — the one question, the
control arm, the aspect's margin and design, and the floors on it.

**One reading of every stored campaign.** A campaign stored before aspects existed is upgraded on its stored read
(:func:`~threetears.evals.schema.campaign_upgrade.upgrade_campaign_v15`, registered as the durable v15 step), so by the
time a view is taken every campaign holds its aspects, and the view reads them as stored.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from pydantic import Field

from threetears.evals.kernel.numbers import format_number
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.declaration import Aspect, AspectDesign, CampaignArm, Floor, MembershipChange
from threetears.evals.kernel.errors import RefusedInput
from threetears.evals.schema.base import EvalDocumentModel

__all__ = [
    "AspectDeclaration",
    "AspectView",
    "aspect_view",
]


class AspectDeclaration(EvalDocumentModel):
    """What a campaign declared, as one of its aspects reads it: the question, the control, the margin, the design
    and the floors.

    Operator input throughout, and none of it derived from observations: the realized design is the bundle's. The
    question and the control are the campaign's, shared by every aspect; the margin, the design and the floors are
    this aspect's own.
    """

    question: str = Field(
        description="The one question the campaign asks of its arms, in the operator's words. Empty = it asks none."
    )
    asked_at: str | None = Field(
        description=(
            "When this aspect was put to the campaign's question (ISO-8601), which is also when its bars, and a margin "
            "or floor declared with it, were set: the aspect's own time (an adopted aspect keeps its source's). Never "
            "a time a later edit of the design re-stamps. The bundle names each criterion set after the aspect's "
            "first result (`reading_scope.late_criteria`). None when no time is recorded."
        )
    )
    margin_declared_at: str | None = Field(
        description=(
            "When `margin` was set (ISO-8601): `asked_at`, or the later time a margin was added at adoption. None with "
            "no margin or no recorded time."
        )
    )
    # Left out while unset, so a declaration naming no primary readings is the document, and the evidence, it was.
    primary_readings_declared_at: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "When the design's `primary_readings` were set (ISO-8601): `asked_at`, or the later time they were set on "
            "the aspect at adoption. None with no primary readings or no recorded time."
        ),
    )
    # Left out while unset, as the field above is.
    pass_checks_declared_at: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "When the design's `pass_checks` were set (ISO-8601): `asked_at`, or the later time they were set on the "
            "aspect at adoption. None with no pass checks or no recorded time."
        ),
    )
    design: AspectDesign = Field(
        description=(
            "What this aspect set out to vary and hold itself to. Its `merit_axes` say what the question asks about "
            "here: None when the campaign asks no question, so every reading is exploratory though a design is "
            "declared; empty for an unscoped question, which asks about every axis."
        )
    )
    control: CampaignArm | None = Field(
        description="The campaign's control arm, every candidate read against it. None = no control declared, and the analysis says so rather than electing one."
    )
    margin: float | None = Field(
        description=(
            "How far, in points of a 0-100 pass rate, a candidate may fall below the control on this aspect before it "
            "is shown worse. None = no margin declared: under a question, shown better, shown worse or unclear "
            "against zero (a superiority question); asked none, shown better or unclear, never shown worse or no "
            "worse than the margin."
        )
    )
    floors: list[Floor] = Field(
        description=(
            "The floors on this aspect, in declaration order. Empty = none. A floor added at adoption carries its own "
            "`declared_at`; one with none was set with the aspect (`asked_at`)."
        )
    )
    declared_at: str | None = Field(description="When this aspect's design was declared (ISO-8601).")
    declared_by: str = Field(description="Who declared the campaign; empty when unrecorded.")
    undo: Literal["hard"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "How hard switching to a candidate is to undo (`Aspect.undo`), declared with the question at `asked_at`: "
            "`hard` reads the advice at strong evidence. None = easy to undo, the default."
        ),
    )
    undo_ignored: Literal["easy"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="A lowering of `undo` declared after the results and ignored (`Aspect.undo_ignored`); None for none.",
    )
    unread_without_control: str | None = Field(
        default=None,
        description=(
            "Why a margin or floors stored on this aspect are not read: the campaign names no control, which each is "
            "read against, or holds no run of the one it declared, so `margin` is None and `floors` empty here and the page says this sentence once. None "
            "when nothing stored was left unread."
        ),
    )


class AspectView(EvalDocumentModel):
    """A campaign's keys and one of its aspects: the template, the runs and the declaration a per-aspect reader reads."""

    campaign_id: str = Field(description="The campaign this aspect belongs to.")
    scope_id: str = Field(description="The scope the campaign and its runs live in.")
    name: str = Field(description="The campaign's operator-facing name.")
    subject_id: str = Field(description="The subject the campaign evaluates, a reference the host owns.")
    subject_kind: str = Field(description="What kind of thing the subject is; blank when the campaign declared none.")
    behavior: str = Field(description="The campaign's behavior.")
    aspect: str = Field(description="The aspect's label, unique within its campaign.")
    short_name: str | None = Field(
        default=None,
        description="What a page prints for the aspect in place of its label, as declared; None prints the label.",
    )
    template_id: str | None = Field(
        description="The eval_template the aspect's runs were gathered on; None names none."
    )
    run_ids: list[str] = Field(description="The runs this aspect reads, as curated.")
    membership: list[MembershipChange] = Field(
        default_factory=list,
        description="Every run that joined or left the aspect, and when (`Aspect.membership`): what its looks count.",
    )
    declared: AspectDeclaration | None = Field(
        description="What the campaign declared, as this aspect reads it. None = exploratory: the aspect declares no design."
    )


def _aspect_views(campaign: EvalCampaign) -> list[AspectView]:
    """Every aspect of ``campaign``, each as a per-aspect reader reads it, in the campaign's order.

    :param campaign: The stored campaign.
    :return: One view per aspect; a campaign stored before aspects existed has one, labelled with its behavior.
    """
    return [_view(campaign, aspect) for aspect in campaign.aspects]


def aspect_view(campaign: EvalCampaign, aspect: str | None = None) -> AspectView:
    """One aspect of ``campaign``, by its label, or its only aspect when ``aspect`` is None.

    :param campaign: The stored campaign.
    :param aspect: The aspect's label; None reads the campaign's only aspect.
    :return: The aspect's view.
    :raises RefusedInput: ``aspect`` is None and the campaign has more than one aspect, or it names none of them.
    """
    views = _aspect_views(campaign)
    labels = [view.aspect for view in views]
    if aspect is None:
        if len(views) == 1:
            return views[0]
        raise RefusedInput(
            f"campaign {campaign.id} has {len(views)} aspects ({', '.join(labels)}), so which one to read is not implied",
            remedy=f"name the aspect to read: one of {', '.join(labels)}",
        )
    found = next((view for view in views if view.aspect == aspect), None)
    if found is None:
        raise RefusedInput(
            f"campaign {campaign.id} has no aspect {aspect!r}",
            remedy=f"name one of its aspects: {', '.join(labels)}",
        )
    return found


def _unread_without_control(label: str, margin: float | None, floors: Sequence[Floor], *, awaited: str | None) -> str:
    """The sentence a page says of a margin and floors stored on an aspect of a campaign naming no control, or whose
    control, declared ahead as ``awaited``, no run has joined."""
    terms = [f"a margin of {format_number(margin)} points"] if margin is not None else []
    terms += [f"floor {floor.key}" for floor in floors]
    if awaited is not None:
        return (
            f"No run of the control, {awaited}, has joined the campaign, so {' and '.join(terms)} declared on {label} "
            f"{'is' if len(terms) == 1 else 'are'} not read yet; its arms are held to its bars."
        )
    return (
        f"The campaign names no control, so {' and '.join(terms)} declared on {label} "
        f"{'is' if len(terms) == 1 else 'are'} read against nothing and not read; its arms are held to its bars."
    )


def _view(campaign: EvalCampaign, aspect: Aspect) -> AspectView:
    """One aspect's view over the campaign it belongs to.

    A campaign naming no control reads no margin and no floor: each is read against the control, so a stored one
    (a v15 campaign whose design declared a rule and no control) is left out of the declaration and named in
    :attr:`AspectDeclaration.unread_without_control`, never refused. So does a campaign whose control was declared
    before its runs until the first of them joins, when it has the stack each is read against.
    """
    floors = [floor for floor in campaign.floors if floor.aspect == aspect.label]
    margin = aspect.margin
    unread = None
    if campaign.control is None and (margin is not None or floors):
        awaited = next((arm.label for arm in campaign.planned_arms if arm.role == "control"), None)
        unread = _unread_without_control(aspect.label, margin, floors, awaited=awaited)
        margin, floors = None, []
    declared = (
        None
        if aspect.design is None
        else AspectDeclaration(
            question=campaign.question,
            asked_at=aspect.asked_at,
            margin_declared_at=(aspect.margin_declared_at or aspect.asked_at) if margin is not None else None,
            primary_readings_declared_at=(
                (aspect.primary_readings_declared_at or aspect.asked_at) if aspect.design.primary_readings else None
            ),
            pass_checks_declared_at=(
                (aspect.pass_checks_declared_at or aspect.asked_at) if aspect.design.pass_checks else None
            ),
            design=aspect.design,
            control=campaign.control,
            margin=margin,
            floors=floors,
            declared_at=aspect.declared_at,
            declared_by=campaign.declared_by,
            unread_without_control=unread,
            undo=aspect.undo,
            undo_ignored=aspect.undo_ignored,
        )
    )
    return AspectView(
        campaign_id=campaign.id,
        scope_id=campaign.scope_id,
        name=campaign.name,
        subject_id=campaign.subject_id,
        subject_kind=campaign.subject_kind,
        behavior=campaign.behavior,
        aspect=aspect.label,
        short_name=aspect.short_name,
        template_id=aspect.template_id,
        run_ids=list(aspect.run_ids),
        membership=list(aspect.membership),
        declared=declared,
    )
