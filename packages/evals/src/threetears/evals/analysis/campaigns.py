"""The campaign family: authoring a campaign, its aspects, its membership, its arms and its control.

A campaign is the analysis hub — one question asked of its arms and measured on one or more aspects, each a template
and the runs gathered on it — so the operations on it are analysis's. Each is a function over a
:class:`CampaignStore` and typed parameters, the shape the curation family set
(:mod:`threetears.evals.run.curation`), so a client of the package can author and curate campaigns
without a host's service layer; a host's service keeps its own public names and delegates here, and
every surface reaches these, so they translate failures alike.

Launching a campaign's arms is not here: it composes the run package with this one, and neither
package may import the other, so the launch is the adapter's and calls these.

**Every writer of an existing campaign goes through one conditional write**
(:func:`~threetears.evals.kernel.campaign_writes.rewrite_campaign`), as the run-delete cascade in the
run package does: a campaign another writer changed meanwhile, in this process or another, is read
again and the change made to what is there now. So what a write checks and stamps is in a function of
the campaign that may run again (:func:`_amended`, :func:`_with_runs`, :func:`_without_runs`,
:func:`_recontrolled`), and what it logs is logged once, after the write lands.

**A campaign lives in one scope, and so do its runs.** ``scope_id`` is the engine's word for a
partition it never interprets; the host chooses what a scope is and passes it through. Every
operation here names the campaign's scope, and a run outside it is refused at attachment — at
creation and at :func:`add_runs_to_campaign` alike — because every read of a campaign's members is
a read within that one scope, and a member it cannot see is one no analysis of the campaign reads.

**A run belongs to one aspect.** Adding a run names its aspect, or leaves it to the run's template: the one aspect
gathered on that template takes it, and a run no aspect or several aspects could take is refused, naming them.

**An arm is named from a run, or declared before any** by its levels on the campaign's axes
(:mod:`threetears.evals.analysis.planned_arms`). Every run that joins a campaign holding such an arm, at its creation or
after, is joined to its arm by the same write.

**One freeze rule.** Once any aspect holds a run, what the campaign declared — its question, its aspects' designs and
margins, its floors, and an arm already named — is what those runs were gathered to answer, and is refused in any
form; a new campaign carries the amended declaration (``aspects_from`` adopts the aspects it keeps).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol

from pydantic import Field, ValidationError, field_validator

from threetears.evals.analysis.arms import arm_names, distinguishing_axes, elide_level, naming_levels, short_digest
from threetears.evals.analysis.campaign_bundle import ArmSpelling
from threetears.evals.analysis.planned_arms import (
    RunStack,
    adopted_planned_arms,
    arms_example,
    join_arm,
    planned_arm,
    redeclared_arms,
    refuse_arms_one_run_could_match,
)
from threetears.evals.analysis.style import arm_name, level_arm_name
from threetears.evals.kernel.host.sweepables import CANDIDATE_KIND_LEVER
from threetears.evals.analysis.bundle.observations import variant_key_of_run
from threetears.evals.analysis.revisions import refuse_pooled_revisions
from threetears.evals.kernel.authoring_fields import edited_core_document, reject_unknown_authoring_fields
from threetears.evals.kernel.campaign import CodeSince, EvalCampaign, PlannedArm, VariantIndexEntry
from threetears.evals.kernel.run_pages import ResultKey, read_results
from threetears.evals.schema.campaign_upgrade import QUESTION_SEPARATOR, UPGRADED_CONTROL_LABEL
from threetears.evals.kernel.declaration import (
    Aspect,
    AspectDesign,
    ArmRole,
    CampaignArm,
    DecisionClause,
    Floor,
    Margin,
    MembershipChange,
    aware_instant,
    membership_changed,
    run_departure,
    resolve_control_arm,
)
from threetears.evals.kernel.identity import compute_variant_key
from threetears.evals.schema.aspect_label import aspect_label_for
from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.kernel.campaign_writes import rewrite_campaign
from threetears.evals.kernel.host.profile import HostProfile
from threetears.evals.kernel.errors import ConflictError, NotFoundError, ValidationFailedError
from threetears.evals.schema.logs import get_logger
from threetears.evals.schema.models import DECLARED_NAME_CHARS, declared_name, replicate_of, utc_now_iso
from threetears.evals.kernel.remedies import FIND_CAMPAIGN, FIND_RUN, FIND_TEMPLATE, SCHEMA_REMEDY
from threetears.evals.kernel.declaration import (
    NO_TEMPLATE_REMEDY,
    DesignRefused,
    name_declared_axes,
    refuse_an_undeclarable_design,
)
from threetears.evals.kernel.identity import IDENTITY_VERSION, resolve_variant_identity

if TYPE_CHECKING:
    from threetears.evals.kernel.storage import EvalStorage
    from threetears.evals.schema.models import EvalResult, EvalRun, EvalRunStamp, EvalTemplate
    from threetears.evals.schema.values import SweepableValue

log = get_logger(__name__)


class CampaignStore(Protocol):
    """Everything the campaign family reads and writes — and nothing else.

    Cut to the calls this module makes rather than to what a storage layer offers: campaigns
    themselves, the template a declaration's bars are checked against, and — for the view's
    window and a control's designation — a member run's stamp, the run, and its results.

    **Not composed from** :class:`~threetears.evals.analysis.bundle.assemble.CampaignReadStore`, though one
    member is redeclared from it. That port is the bundle's four reads and writes nothing;
    composing would hand a consumer of the bundle a contract naming campaign writes, and a
    consumer of this family the bundle's insight reads — the union-port problem the curation
    family's port declines for the same reason.

    Structural, so a host's own storage satisfies it by having the methods.
    :class:`~threetears.evals.kernel.storage.EvalStorage` does, with no inheritance and no registration.
    Positional parameters are positional-only, so an implementation's own parameter names never
    have to match the port's.
    """

    def load_campaign(self, campaign_id: str, scope_id: str, /) -> EvalCampaign | None:
        """Load one campaign within a scope, or ``None``."""
        ...

    def load_campaign_with_etag(self, campaign_id: str, scope_id: str, /) -> tuple[EvalCampaign | None, str | None]:
        """Load one campaign plus the token a conditional write of it must present, or ``(None, None)``."""
        ...

    def save_campaign(self, campaign: EvalCampaign, /, *, if_match: str | None = None) -> None:
        """Write a campaign; raises ``StorageError`` (``ConflictError`` on a lost ``if_match``) rather than returning a flag."""
        ...

    def list_campaigns(
        self,
        scope_id: str,
        /,
        *,
        subject_id: str | None = None,
        behavior: str | None = None,
        archived: bool | None = None,
    ) -> list[EvalCampaign]:
        """Campaigns in a scope, newest first; each keyword is an optional equality filter."""
        ...

    def load_template(self, template_id: str, scope_id: str, /) -> EvalTemplate | None:
        """Load one template within a scope, or ``None``."""
        ...

    def load_eval_run_stamps(self, run_ids: Sequence[str], scope_id: str, /) -> list[EvalRunStamp]:
        """The id, archived flag and start time of the named runs in one read; absent ids are skipped."""
        ...

    def load_eval_run(self, run_id: str, scope_id: str, /) -> EvalRun | None:
        """Load one run within a scope, or ``None``."""
        ...

    def query_eval_result_keys_by_run(self, run_id: str, scope_id: str, /) -> list[ResultKey]:
        """The key of every result of one run within a scope, in one read that ships no other field."""
        ...

    def query_eval_result_keys_by_runs(self, run_ids: Sequence[str], scope_id: str, /) -> dict[str, list[ResultKey]]:
        """The key of every result of each of several runs within a scope, in one read that ships no other field."""
        ...

    def load_eval_results(self, result_ids: Sequence[str], scope_id: str, /) -> list[EvalResult]:
        """The named results within a scope, in one read by id."""
        ...


#: Identity/lifecycle fields the family owns — never taken from caller input.
#:
#: ``created_by`` is here rather than in the authoring vocabulary because authorship a
#: caller can type is not authorship: the surface knows who it is talking to and the caller does not have to be
#: trusted about it, so the surface says. ``declared_at`` and ``declared_by`` are stamped on every write of the
#: declaration for the same reason; ``call`` is recorded by its own write; ``looks_rule`` is stamped at creation;
#: ``code_since`` is found by the comparison that files the campaign.
#: The derived ``run_ids`` and ``exploratory`` are not here: a create naming either is refused, since runs belong to
#: aspects and whether a campaign is exploratory is said beside the definition, never inside it.
CAMPAIGN_SERVER_FIELDS: tuple[str, ...] = (
    "id",
    "doc_type",
    "schema_version",
    "schema_minor",
    "created_at",
    "created_by",
    "scope_id",
    "declared_at",
    "declared_by",
    "call",
    "looks_rule",
    "code_since",
)

#: What an operator may change on a campaign after it exists. Membership and the control have their own write paths
#: carrying rules this one does not enforce; ``created_by`` is absent because a later editor is not the author.
_CAMPAIGN_UPDATABLE_FIELDS: tuple[str, ...] = (
    "name",
    "description",
    "question",
    "aspects",
    "floors",
    "short_names",
    "arm_short_names",
    "arms",
    "volume_per_month",
)

#: The part of an update that rewrites the declaration: frozen once any aspect holds a run. ``short_names`` and
#: ``arm_short_names`` are not in it: what a page prints for an aspect or an arm asks nothing of its runs, so each
#: stays editable, as ``name`` does. Nor is ``arms``, which an update writes only on an exploratory campaign, where an
#: arm is what its pages call a variant and nothing is read against it. Nor is ``volume_per_month``: a price scale, no
#: reading is judged by it, so it carries no time and is never a criterion set late.
_DECLARATION_FIELDS = frozenset({"question", "aspects", "floors"})


#: A margin, as an aspect declares one: points of a 0-100 pass rate, strictly between the ends.
_MARGIN_DESCRIPTION = (
    "The drop below the control you accept on this aspect, in points of a 0-100 pass rate, more than 0 and less than "
    "100: a version shown within it is no worse than the margin."
)


class ArmDefinition(EvalBaseModel):
    """An arm as a caller names it: a label, a role, and either the runs it ran, from which the server reads its
    variant, or, before any run, its levels on the campaign's axes."""

    label: str = Field(min_length=1, description="What a reader calls the arm; unique within the campaign.")
    role: ArmRole = Field(
        default="candidate",
        description=(
            "`control`: the arm every other is read against, one at most, on a declared campaign only. `candidate`: an "
            "arm read against it, or on an exploratory campaign any arm."
        ),
    )
    reference: bool = Field(
        default=False,
        description=(
            "On an exploratory campaign, the one candidate its pages list first and read the others beside, and a "
            "blind pair read draws against: the baseline by name, with nothing tested against it. Refused on a "
            "declared campaign, which names a control instead."
        ),
    )
    from_run_ids: list[str] = Field(
        default_factory=list,
        description=(
            "Runs of this arm, each held by one of the campaign's aspects: one is enough, one per aspect it ran in "
            "says more. Its variant key and lever map are read from the first; every other must carry the same key. "
            "An arm gives these or `coordinates`, one of the two."
        ),
    )
    coordinates: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Where the arm sits, declared before any run of it: an axis's id to one of its declared levels (its "
            "display, its content or its content_hash), for every axis the campaign's aspects declare. A run joins the "
            "arm whose levels it carries, and the first fixes its stack. `replicate: 2` beside them declares an arm's "
            "A/A arm, the same stack set up again."
        ),
    )
    short_name: str | None = Field(
        default=None,
        # Stated in the schema for a host's form; the validator below enforces it.
        json_schema_extra={"maxLength": DECLARED_NAME_CHARS},
        description=(
            f"What a page prints for the arm where space is tight, at most {DECLARED_NAME_CHARS} characters, and no "
            "other arm's label or short name. Omitted, the page computes one from what differs from the control."
        ),
    )

    @field_validator("short_name")
    @classmethod
    def _a_short_name_is_short(cls, name: str | None) -> str | None:
        """Refuse a blank or over-long short name where it is declared, before anything is read.

        :raises ValueError: The name is blank or longer than :data:`DECLARED_NAME_CHARS`.
        """
        return None if name is None else declared_name(name, what="an arm")


class AspectDefinition(EvalBaseModel):
    """An aspect as a caller declares one: its label, its template, its margin, its design and its runs."""

    label: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "What a reader calls the aspect; unique within the campaign. Omitted, the aspect is named after the "
            "campaign's behavior (`aspect_label_for`: each `/` becomes `-`), which one aspect at most may be."
        ),
    )
    short_name: str | None = Field(
        default=None,
        # Stated in the schema for a host's form; the validator below enforces it.
        json_schema_extra={"maxLength": DECLARED_NAME_CHARS},
        description=(
            f"What a page prints for the aspect in place of its label, at most {DECLARED_NAME_CHARS} characters, "
            "and no other aspect's label or short name. Omitted, the label is printed whole."
        ),
    )
    template_id: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The template the aspect's runs ran. Omitted, it is the one template every run of the aspect ran, and "
            "none when they ran several."
        ),
    )
    margin: float | None = Field(default=None, gt=0.0, lt=100.0, allow_inf_nan=False, description=_MARGIN_DESCRIPTION)
    undo: Literal["hard"] | None = Field(
        default=None,
        description=(
            "`hard` where switching to a candidate would be hard to undo, which raises the evidence the advice switches "
            "at from moderate to strong (`Aspect.undo`). Omitted, it is easy to undo."
        ),
    )
    undo_ignored: Literal["easy"] | None = Field(
        default=None,
        description=(
            "`easy` where a lowering of `undo` declared after the results was ignored, the earlier `hard` kept "
            "(`Aspect.undo_ignored`). Omitted, none was."
        ),
    )
    design: AspectDesign | None = Field(
        default=None,
        description="What the aspect sets out to vary and hold itself to. Omitted, the aspect is exploratory.",
    )
    run_ids: list[str] = Field(default_factory=list, description="The aspect's runs, each in the campaign's scope.")

    @field_validator("short_name")
    @classmethod
    def _a_short_name_is_short(cls, name: str | None) -> str | None:
        """Refuse a blank or over-long short name where it is declared, before anything is read.

        :raises ValueError: The name is blank or longer than :data:`DECLARED_NAME_CHARS`.
        """
        return None if name is None else declared_name(name, what="an aspect")


class FloorDefinition(EvalBaseModel):
    """A floor as a caller declares one: the aspect it is read on and its clause. When it was declared is the server's."""

    aspect: str = Field(min_length=1, description="The label of the aspect whose readings the floor is read on.")
    clause: DecisionClause = Field(
        description="`{kind: rate_drop, max_points, reading?}` or `{kind: cost_lower}`: the line a candidate is warned for crossing."
    )


class AspectSource(EvalBaseModel):
    """A campaign whose aspects a create adopts, and, for a campaign of one aspect, the label it is adopted under."""

    campaign_id: str = Field(min_length=1, description="The campaign of this scope whose aspects are adopted.")
    label: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The label its one aspect is adopted under, its floors with it, where its own would collide with another "
            "aspect's. Omitted, the aspect keeps its label."
        ),
    )


class CampaignAuthoring(EvalBaseModel):
    """What a create may say, as :func:`create_campaign` validates it: the campaign's names, its question, arms,
    aspects and floors, and the margins, primary readings and pass checks of the aspects it adopts."""

    name: str = Field(min_length=1)
    subject_id: str = Field(min_length=1)
    subject_kind: str = ""
    behavior: str = Field(min_length=1)
    description: str = ""
    archived: bool = False
    question: str = ""
    arms: list[ArmDefinition] = Field(default_factory=list)
    aspects: list[AspectDefinition] = Field(default_factory=list)
    floors: list[FloorDefinition] = Field(default_factory=list)
    margins: dict[str, Margin] = Field(default_factory=dict)
    primary_readings: dict[str, list[str]] = Field(default_factory=dict)
    pass_checks: dict[str, list[str]] = Field(default_factory=dict)
    volume_per_month: float | None = Field(default=None, ge=0)


class _AddressedArm(NamedTuple):
    """An arm as a run addresses it: the key, the map it was digested from, and the predicate."""

    key: str
    levers: dict[str, SweepableValue] | None
    identity_version: int


def refuse_a_campaign_of_no_aspect(*, named: bool, adopted: bool) -> None:
    """Refuse a create that names no aspect and adopts none: :func:`create_campaign`'s rule, read first over its
    arguments (which ``campaign_create``'s parameters hold too) and again over what the sources it names hold.

    :param named: Whether the create names an aspect of its own.
    :param adopted: Whether it adopts one (names a source, or a source holds one).
    :raises ValidationFailedError: Neither.
    """
    if not named and not adopted:
        raise ValidationFailedError(
            "a campaign measures its question on at least one aspect, and this create names none and adopts none",
            remedy=(
                "name one in aspects ({label?, template_id?, margin, design?, run_ids}) or adopt one with aspects_from"
            ),
        )


def create_campaign(
    storage: CampaignStore,
    definition: dict[str, Any],
    *,
    scope_id: str,
    created_by: str,
    profile: HostProfile,
    exploratory: bool = False,
    aspects_from: Sequence[str | Mapping[str, Any]] = (),
    declared_at: str | None = None,
    code_since: CodeSince | None = None,
) -> EvalCampaign:
    """Create and persist a campaign: one question, its arms, its aspects and its floors.

    ``definition`` names ``name``, ``subject_id`` and ``behavior`` (required), and optionally ``subject_kind``,
    ``description``, ``question``, ``arms`` (:class:`ArmDefinition`), ``aspects`` (:class:`AspectDefinition`),
    ``floors`` (:class:`FloorDefinition`), ``margins`` (an adopted aspect's label to its margin),
    ``primary_readings`` (an adopted aspect's label to its primary readings), ``pass_checks`` (an adopted aspect's
    label to the checks its pass is made of) and ``volume_per_month`` (what the subject serves a month; not given, the
    one every adopted campaign states, where they state one alike). A name it does not declare is refused;
    server-owned fields (:data:`CAMPAIGN_SERVER_FIELDS`) are ignored.

    **Each aspect is a template and its runs.** Its template is the one it names, else the one every run it holds
    ran, else none; its runs must live in ``scope_id`` and may not span two revisions of one template. A declared
    aspect (one with a design) declares its margin where the campaign asks a question and names a control, and is
    asked it now.

    **An arm may be declared before any run of it** (``coordinates``, its levels on the campaign's axes), and so may a
    control, its margins and its floors: named before the first result, none reads as set late. Each run that joins, one
    this create's aspects hold included, joins the arm whose levels it carries
    (:func:`~threetears.evals.analysis.planned_arms.join_arm`); one at no arm's levels, or at an arm's with another
    stack than its first run's, is refused.

    **Margins and floors need a control.** Each is read against the control arm, so a campaign naming none — one
    arm, a measurement, or several, a choice — declares neither, and holds its arms to absolute bars (a design's
    ``bars``) instead; a margin or floor on one is refused, saying so. Such a campaign still declares its designs,
    its question and its bars.

    **Adoption keeps what it adopts, and dates what it adds.** ``aspects_from`` names campaigns of this scope (each a
    campaign id, or :class:`AspectSource` to relabel a campaign's one aspect) whose aspects this one adopts whole —
    template, runs, design, margin, when its design was declared and when its question was asked (``asked_at``) —
    with their floors and arms. An adopted aspect's readings stay as confirmatory as they were: nothing added here
    re-dates it. What is added is dated now, by itself: a margin (``Aspect.margin_declared_at``), primary readings
    (``primary_readings``, an adopted aspect's label to the readings its question is decided on, set on its design and
    dated in ``Aspect.primary_readings_declared_at``), pass checks (``pass_checks``, set on its design the same way and
    dated in ``Aspect.pass_checks_declared_at``), a floor
    (``Floor.declared_at``), a control or candidate arm not already the source's (``CampaignArm.named_at``), and a
    question (the campaign's ``declared_at``). With no question given, the sources' questions are joined, each once.
    Two adopted aspects under one label, or a run two sources hold, are refused naming them. Each criterion's time is
    read against the first stored result of its aspect, never against when the runs ran or this campaign was
    declared, so adopting runs that are still valid reads as declaring before them; a criterion set here over runs
    whose results are stored already is disclosed as set after its readings were visible.

    **Arms are addressed from runs** (:class:`ArmDefinition`): the variant key and lever map are the server's, read
    from the arm's first run, and every other run named for it must carry the same key, or the create is refused,
    naming each run and its key. An arm an adopted aspect already names must be the same stack, or the create is
    refused naming both keys. The control comes first.

    **A campaign is declared or exploratory, and the caller says which.** It is declared when an aspect, its own or
    an adopted one, declares a design; ``exploratory=True`` says none does, and is refused beside one, as a campaign
    declaring nothing is refused without it. An exploratory campaign names no question, floor, margin or control: each
    is read against a design. It may name its arms, since naming what is compared claims nothing, and mark one
    candidate as its reference (``reference``), which its pages list first and a blind pair read draws against; a
    declared campaign marks none, and names a control instead.

    :param storage: The campaign store.
    :param definition: The campaign, as above.
    :param scope_id: The scope the campaign lives in — the one its member runs live in.
    :param created_by: Who is creating it, as the calling surface knows them; also who declared what it declares.
    :param profile: The host whose vocabulary this reads.
    :param exploratory: True to create the campaign with no design, saying so.
    :param aspects_from: The campaigns whose aspects this one adopts, in order: each an id, or an
        :class:`AspectSource` (or its fields) relabelling a campaign's one aspect.
    :param declared_at: When the caller fixed what this create declares (its own aspects, the arms it names, its
        question, a margin or floor it adds), where that was before now: an eval fixes its design and its control in
        the call that launches its arms, then files them once they have run. ISO-8601 with an offset. None dates them
        now. A server-side keyword, never a field of the ``campaign_create`` action.
    :param code_since: Whether the code its cases ran on is known to have changed
        (:attr:`~threetears.evals.kernel.campaign.EvalCampaign.code_since`). None takes an adopted campaign's, one known
        to have changed first. A server-side keyword too.
    :return: The persisted :class:`~threetears.evals.kernel.campaign.EvalCampaign`.
    :raises NotFoundError: A source campaign, or a template an aspect names, is not in the scope.
    :raises ValidationFailedError: The definition fails validation; names no aspect and adopts none; holds a run
        outside the scope, in two aspects, or of two revisions of one template in one aspect; adopts two aspects under
        one label, or a run two sources hold; names no control and gives a margin or a floor; gives a margin
        for an aspect it did not adopt, or a floor on an aspect that declares no design; says neither declared nor
        exploratory, or both; is exploratory and names a question, floor, margin or control, or is declared and marks
        a reference; names an arm from a run no aspect holds, from runs carrying two keys, or one an adopted
        aspect knows under another key; names an arm by neither its runs nor its coordinates, or by both, or by
        coordinates that are not one declared level of each axis; holds a run that is of no arm it declares; or
        declares a design this host cannot honour.
    :raises LeverCoordinateError: An arm's run recorded no lever map, and the host's variant map disagrees with its
        own registry.
    :raises StorageError: The campaign failed to persist.
    """
    reject_unknown_authoring_fields("create_campaign", definition, CampaignAuthoring, CAMPAIGN_SERVER_FIELDS)
    refuse_a_campaign_of_no_aspect(named=bool(definition.get("aspects")), adopted=bool(aspects_from))
    try:
        authored = CampaignAuthoring.model_validate(
            {key: value for key, value in definition.items() if key not in CAMPAIGN_SERVER_FIELDS}
        )
        named_sources = [
            AspectSource(campaign_id=source) if isinstance(source, str) else AspectSource.model_validate(source)
            for source in aspects_from
        ]
    except ValidationError as e:
        raise ValidationFailedError(f"invalid campaign definition: {e}", remedy=SCHEMA_REMEDY) from e
    now = utc_now_iso() if declared_at is None else _caller_s_time(declared_at)
    sources = _sources(storage, named_sources, scope_id)
    question = authored.question or QUESTION_SEPARATOR.join(
        dict.fromkeys(source.question for source in sources if source.question)
    )
    adopted = _adopted_aspects(
        sources,
        authored.margins,
        primary_readings=authored.primary_readings,
        pass_checks=authored.pass_checks,
        at=now,
    )
    own = [
        _declared_aspect(storage, scope_id, aspect, label=label, at=now)
        for label, aspect in _labelled(authored.aspects, authored.behavior)
    ]
    refuse_a_campaign_of_no_aspect(named=bool(own), adopted=bool(adopted))
    _refuse_collisions(sources, own)
    # Every write stores each declared axis named: an adopted aspect stored before its host named a lever is named here.
    aspects = _named_axes([*adopted, *own], profile)
    # Every run joins now, the write's own time and never a time the caller states: an adopted aspect's runs join this
    # campaign here, whatever they did in the campaign they came from, so its record starts with this write.
    joined_at = utc_now_iso()
    aspects = [
        aspect.model_copy(update={"membership": membership_changed((), joined=aspect.run_ids, at=joined_at)})
        for aspect in aspects
    ]
    declared = any(aspect.design is not None for aspect in aspects)
    _refuse_an_unsaid_kind(declared=declared, exploratory=exploratory)
    if not declared and (authored.question or authored.floors or authored.margins):
        raise ValidationFailedError(
            "an exploratory campaign declares no question, floor or margin: each is read against a declared design, "
            "and no aspect of this one declares a design",
            remedy="declare a design on an aspect, or leave question, floors and margins out",
        )
    _refuse_a_baseline_of_the_other_kind(authored.arms, declared=declared)
    _refuse_an_arm_named_no_way(authored.arms, aspects)
    adopted_labels = {aspect.label for aspect in adopted}
    floors = _floors(
        sources,
        [
            Floor(aspect=floor.aspect, clause=floor.clause, declared_at=now if floor.aspect in adopted_labels else None)
            for floor in authored.floors
        ],
    )
    _refuse_floors_on_undeclared_aspects(floors, aspects)
    aspects = _merit_axes_follow_the_question(aspects, question, own={aspect.label for aspect in own})
    declared_at, declared_by = _when_declared(
        sources, added=bool(authored.question) or any(a.design is not None for a in own), now=now, by=created_by
    )
    arms = _resolve_arms(storage, scope_id, aspects, authored.arms, sources, at=now, profile=profile, declared=declared)
    planned = adopted_planned_arms(_planned_arms(authored.arms, aspects, at=now, profile=profile), sources)
    if any(arm.role == "control" for arm in arms):
        planned = _planned_as_controlled(planned, arms)
    refuse_arms_one_run_could_match(planned, arms)
    renamed = {arm.label: arm.short_name for arm in planned if arm.short_name is not None}
    arms = [arm.model_copy(update={"short_name": renamed.get(arm.label, arm.short_name)}) for arm in arms]
    _hold_relative_terms_to_a_control(
        has_control=_a_control_among(arms, planned),
        aspects=aspects,
        declared=own,
        margins=[f"adopted aspect {label!r}" for label in authored.margins],
        floors=[Floor(aspect=floor.aspect, clause=floor.clause).key for floor in authored.floors],
    )
    try:
        campaign = EvalCampaign(
            scope_id=scope_id,
            name=authored.name,
            subject_id=authored.subject_id,
            subject_kind=authored.subject_kind,
            behavior=authored.behavior,
            description=authored.description,
            archived=authored.archived,
            question=question,
            arms=arms,
            planned_arms=planned,
            aspects=aspects,
            floors=floors,
            volume_per_month=_volume(authored.volume_per_month, sources),
            declared_at=declared_at if declared else None,
            declared_by=declared_by if declared else "",
            # Created once looks are counted: its looks past its plan, or more than one with none, qualify its report.
            looks_rule=1,
            code_since=code_since or _code_since(sources),
            created_by=created_by,
        )
    except ValidationError as e:
        raise ValidationFailedError(f"invalid campaign definition: {e}", remedy=SCHEMA_REMEDY) from e

    # A gate, not a page: a declaration this host cannot honour is refused before any run is launched. An adopted
    # aspect's design was gated when its source declared it, so it is gated again only when this create adds a
    # floor on it, which is read against its template, or primary readings or pass checks, which name what it reads.
    floored = {floor.aspect for floor in authored.floors} | set(authored.primary_readings) | set(authored.pass_checks)
    own_labels = {aspect.label for aspect in own}
    for aspect in campaign.aspects:
        if aspect.design is not None and (aspect.label in own_labels or aspect.label in floored):
            _gate_aspect(storage, campaign, aspect, profile=profile)
    # A run a source holds joined its arm there.
    known = {run_id for source in sources if source.planned_arms for run_id in source.run_ids}
    campaign = _with_runs_joined_to_arms(
        storage, campaign, [run_id for run_id in campaign.run_ids if run_id not in known], profile=profile
    )

    storage.save_campaign(campaign)
    log.info(
        "eval.create_campaign campaign=%s aspects=%s adopted_from=%s by=%s",
        campaign.id,
        ",".join(aspect.label for aspect in campaign.aspects),
        ",".join(source.id for source in sources) or "(none)",
        created_by,
    )
    return campaign


def _caller_s_time(stamp: str) -> str:
    """``stamp``, a time a create's caller fixed its declaration at, once it is shown to be one that can be ordered.

    :raises ValidationFailedError: It is not an ISO-8601 time with an offset, so no criterion could be read against it.
    """
    try:
        aware_instant(stamp, "the create's declared_at")
    except ValueError as unordered:
        raise ValidationFailedError(
            str(unordered), remedy="pass declared_at as an ISO-8601 time with an offset, or leave it out to date it now"
        ) from unordered
    return stamp


#: What a campaign is when it is not declared, said once for every refusal that asks the caller to choose.
_THE_TWO_KINDS = (
    "an aspect's design states what the campaign sets out to learn; exploratory: true says it has no settled "
    "question yet, and its report will say its readings confirm nothing"
)


def _refuse_an_unsaid_kind(*, declared: bool, exploratory: bool) -> None:
    """Refuse a write that does not say, or contradicts itself about, whether the campaign is declared.

    :param declared: Whether any aspect the write leaves declares a design.
    :param exploratory: The caller's assertion that none does.
    :raises ValidationFailedError: Neither was said, or both were.
    """
    if declared and exploratory:
        raise ValidationFailedError(
            "the campaign both declares a design and says it is exploratory — exploratory means no aspect declares one",
            remedy="send one: an aspect with a design, or exploratory: true with none",
        )
    if not declared and not exploratory:
        raise ValidationFailedError(
            "a campaign is either declared or exploratory, and this write says neither",
            remedy=f"declare a design on an aspect, or send exploratory: true — {_THE_TWO_KINDS}",
        )


def _merit_axes_follow_the_question(aspects: Sequence[Aspect], question: str, *, own: set[str]) -> list[Aspect]:
    """``aspects`` with each design's merit axes the question's: a list when there is one, None when there is not.

    A declared aspect's ``merit_axes`` say what the question asks about there, so when the campaign asks one, an
    aspect that names none is asked about every axis (``[]``, unscoped); and when it asks none, an aspect of the
    caller's naming merit axes asks about something nobody asked.

    :raises ValidationFailedError: The campaign asks no question and an aspect the caller declares names merit axes.
    """
    if not question:
        if stray := [a.label for a in aspects if a.label in own and a.design is not None and a.design.merit_axes]:
            raise ValidationFailedError(
                f"aspect(s) {', '.join(map(repr, stray))} name merit axes, which say what the campaign's question asks "
                "about there, and the campaign asks none",
                remedy="ask the question (question), or leave merit_axes out",
            )
        return list(aspects)
    return [
        aspect.model_copy(update={"design": aspect.design.model_copy(update={"merit_axes": []})})
        if aspect.design is not None and aspect.design.merit_axes is None
        else aspect
        for aspect in aspects
    ]


def _sources(storage: CampaignStore, named: Sequence[AspectSource], scope_id: str) -> list[EvalCampaign]:
    """The campaigns a create adopts aspects from, each once, in order, each relabelled as named.

    :raises ValidationFailedError: A campaign is named twice, or relabelled while holding several aspects.
    :raises NotFoundError: One is not in the scope.
    """
    ids = [source.campaign_id for source in named]
    if repeated := sorted({campaign_id for campaign_id in ids if ids.count(campaign_id) > 1}):
        raise ValidationFailedError(
            f"aspects_from names {', '.join(map(repr, repeated))} more than once", remedy="name each campaign once"
        )
    found: list[EvalCampaign] = []
    for source in named:
        campaign = get_campaign(storage, source.campaign_id, scope_id)
        if source.label is not None:
            if len(campaign.aspects) != 1:
                raise ValidationFailedError(
                    f"aspects_from relabels campaign {campaign.id!r}, which has {len(campaign.aspects)} aspects, so "
                    "which one the label names is not implied",
                    remedy="relabel only a campaign of one aspect, or adopt this one under its own labels",
                )
            (aspect,) = campaign.aspects
            campaign = campaign.model_copy(
                update={
                    "aspects": [aspect.model_copy(update={"label": source.label})],
                    "floors": [floor.model_copy(update={"aspect": source.label}) for floor in campaign.floors],
                }
            )
        found.append(campaign)
    return found


def _adopted_aspects(
    sources: Sequence[EvalCampaign],
    margins: Mapping[str, float],
    *,
    primary_readings: Mapping[str, list[str]],
    pass_checks: Mapping[str, list[str]],
    at: str,
) -> list[Aspect]:
    """Every source's aspects, whole, with a margin, primary readings or pass checks given at adoption set and dated
    ``at``.

    Rebuilt through validation, so a margin the caller gave is held to the bounds every stored margin is, and
    primary readings and pass checks to a design's rules (each named once, none blank); which names they may carry is
    the declaration gate's, run on the created campaign.

    :raises ValidationFailedError: One of them names no adopted aspect, or primary readings or pass checks name one
        declaring no design.
    """
    adopted = [aspect for source in sources for aspect in source.aspects]
    labels = {aspect.label for aspect in adopted}
    listed = f"adopted aspects: {', '.join(map(repr, sorted(labels))) or 'none'}"
    given: tuple[tuple[str, Mapping[str, object], str, str], ...] = (
        ("margins", margins, "a margin", "declare an own aspect's margin on it"),
        (
            "primary_readings",
            primary_readings,
            "primary readings",
            "declare an own aspect's primary readings in its design",
        ),
        ("pass_checks", pass_checks, "pass checks", "declare an own aspect's pass checks in its design"),
    )
    for field, named, noun, on_own in given:
        if stray := sorted(set(named) - labels):
            raise ValidationFailedError(
                f"{field} names {', '.join(map(repr, stray))}, which is no adopted aspect: {noun} given beside aspects "
                "is for an aspect this create adopts",
                remedy=f"{on_own}; {listed}",
            )
    of_the_design = (
        ("primary_readings", primary_readings, "primary readings scope a declared question's decision family"),
        ("pass_checks", pass_checks, "pass checks say what a declared design counts as a pass"),
    )
    for field, names, why in of_the_design:
        if undesigned := sorted(aspect.label for aspect in adopted if aspect.label in names and aspect.design is None):
            raise ValidationFailedError(
                f"{field} names {', '.join(map(repr, undesigned))}, which declares no design: {why}",
                remedy="adopt an aspect that declares a design, or declare one on an own aspect",
            )
    amended = []
    for aspect in adopted:
        on_design = {field: names[aspect.label] for field, names, _ in of_the_design if aspect.label in names}
        if aspect.label not in margins and not on_design:
            amended.append(aspect)
            continue
        fields = aspect.model_dump()
        if aspect.label in margins:
            fields.update(margin=margins[aspect.label], margin_declared_at=at)
        if aspect.design is not None and on_design:
            fields.update(design={**aspect.design.model_dump(), **on_design})
            fields.update({f"{field}_declared_at": at for field in on_design})
        try:
            amended.append(Aspect.model_validate(fields))
        except ValidationError as e:
            raise ValidationFailedError(
                f"invalid adoption of aspect {aspect.label!r}: {e}", remedy=SCHEMA_REMEDY
            ) from e
    return amended


def _refuse_collisions(sources: Sequence[EvalCampaign], own: Sequence[Aspect]) -> None:
    """Refuse two aspects under one label, or a run two of them hold, naming where each came from.

    :raises ValidationFailedError: Naming the label or the run, and the campaigns (or this create) holding it.
    """
    placed = [(aspect, f"campaign {source.id!r}") for source in sources for aspect in source.aspects]
    placed.extend((aspect, "this create") for aspect in own)
    seen: dict[str, str] = {}
    holder: dict[str, str] = {}
    for aspect, where in placed:
        if aspect.label in seen:
            raise ValidationFailedError(
                f"two aspects would be labelled {aspect.label!r}: {seen[aspect.label]}'s and {where}'s",
                remedy=(
                    "adopt one under another label (aspects_from: [{campaign_id, label}]), or label your own aspect "
                    "otherwise"
                ),
            )
        seen[aspect.label] = where
        for run_id in aspect.run_ids:
            held_by = f"{where} (aspect {aspect.label!r})"
            if run_id in holder:
                raise ValidationFailedError(
                    f"run {run_id!r} is held by {holder[run_id]} and by {held_by}, and a run belongs to one aspect",
                    remedy="adopt only one of the aspects holding it, or remove the run from one of them first",
                )
            holder[run_id] = held_by


def _labelled(defined: Sequence[AspectDefinition], behavior: str) -> list[tuple[str, AspectDefinition]]:
    """Each aspect a caller declares, with its label: its own, or, where it names none, the campaign's behavior's
    (:func:`~threetears.evals.schema.aspect_label.aspect_label_for`).

    :raises ValidationFailedError: Two or more aspects name no label, which would name them alike.
    """
    if (unlabelled := sum(1 for aspect in defined if aspect.label is None)) > 1:
        raise ValidationFailedError(
            f"{unlabelled} aspects name no label, and an aspect with none is named after the campaign's behavior "
            f"({aspect_label_for(behavior)!r}), which would name them alike",
            remedy="label each aspect, or all but one, which is then named after the behavior",
        )
    return [(aspect.label if aspect.label is not None else aspect_label_for(behavior), aspect) for aspect in defined]


def _declared_aspect(
    storage: CampaignStore, scope_id: str, defined: AspectDefinition, *, label: str, at: str
) -> Aspect:
    """An aspect a caller declares, as ``label``, its runs held to the scope and to one revision, its template
    resolved.

    :raises ValidationFailedError: A run is outside the scope or of another revision of a template it holds.
    :raises NotFoundError: The template it names is not in the scope.
    """
    _refuse_runs_outside_scope(storage, defined.run_ids, scope_id)
    _refuse_pooled_revisions(storage, defined.run_ids, scope_id, what=f"aspect {label!r}")
    declares = defined.design is not None
    return Aspect(
        label=label,
        short_name=defined.short_name,
        template_id=_aspect_template(storage, scope_id, defined.template_id, defined.run_ids),
        margin=defined.margin,
        undo=defined.undo,
        undo_ignored=defined.undo_ignored,
        design=defined.design,
        run_ids=list(dict.fromkeys(defined.run_ids)),
        declared_at=at if declares else None,
        asked_at=at if declares else None,
    )


def _aspect_template(
    storage: CampaignStore, scope_id: str, template_id: str | None, run_ids: Sequence[str]
) -> str | None:
    """The template an aspect is over: the one it names, else the one every run it holds ran, else none.

    A bar or a guardrail margin on a rubric dimension or goal-state check is read against the aspect's template,
    so an aspect whose runs all ran one template is over that template whether or not its author typed the id.

    :raises NotFoundError: The aspect names a template its scope does not hold.
    """
    if template_id:
        if storage.load_template(template_id, scope_id) is None:
            raise NotFoundError("template", template_id, remedy=FIND_TEMPLATE)
        return template_id
    ran = _templates_run(storage, scope_id, run_ids)
    return ran[0] if len(ran) == 1 and ran[0] != _NO_TEMPLATE else None


#: How an ad-hoc run's template is named where templates are listed.
_NO_TEMPLATE = "(no template)"


def _templates_run(storage: CampaignStore, scope_id: str, run_ids: Sequence[str]) -> list[str]:
    """The templates these runs ran, sorted, an ad-hoc run's as ``(no template)``."""
    ran = {
        run.template_id or _NO_TEMPLATE
        for run_id in run_ids
        if (run := storage.load_eval_run(run_id, scope_id)) is not None
    }
    return sorted(ran)


def _floors(sources: Sequence[EvalCampaign], authored: Sequence[Floor]) -> list[Floor]:
    """The floors a create leaves: each source's, then the caller's, a caller's floor replacing a source's of its key."""
    kept: dict[str, Floor] = {floor.key: floor for source in sources for floor in source.floors}
    kept.update({floor.key: floor for floor in authored})
    return list(kept.values())


#: What a campaign without a control declares in place of a margin or a floor, said once for each refusal.
_DECLARE_A_BAR = (
    "declare an absolute bar instead: name it in the aspect design's `bars` ([{measure_id, threshold, direction}]), "
    "which every arm is held to on its own; or name a control arm for the terms to be read against, before any run by "
    "its levels on the campaign's axes: "
)


def _hold_relative_terms_to_a_control(
    *,
    has_control: bool,
    aspects: Sequence[Aspect],
    declared: Sequence[Aspect],
    margins: Sequence[str],
    floors: Sequence[str],
) -> None:
    """Refuse a margin or a floor on a campaign naming no control.

    A margin is how far a candidate may fall below the control, and every floor is a line read against it (a drop
    from the control's pass rate, a cost below the control's), so on a campaign of one arm (a measurement) or of
    arms with no control (a choice) each is read against nothing: what such a campaign holds its arms to is an
    absolute bar, which reads each arm on its own. Where there is a control, a margin is the author's choice and never
    required: a question with one is a non-inferiority question, its drop read against the margin, and a question
    without one is a superiority question, its drop read against zero
    (:func:`~threetears.evals.analysis.campaign_readings.campaign_readings`). The engine never picks one.

    :param has_control: Whether the campaign the write leaves names a control arm, from a run or ahead of one.
    :param aspects: Every aspect the write leaves, whose axes a control is declared on.
    :param declared: The aspects the write declares, whose own margins it states.
    :param margins: Where else the write states a margin, as a refusal names each.
    :param floors: The keys of the floors the write states.
    :raises ValidationFailedError: Naming each margin and floor.
    """
    if not has_control:
        relative = [
            *(f"a margin on aspect {aspect.label!r}" for aspect in declared if aspect.margin is not None),
            *(f"a margin on {where}" for where in margins),
            *(f"floor {key}" for key in floors),
        ]
        if relative:
            raise ValidationFailedError(
                f"{', '.join(dict.fromkeys(relative))}: each is read against a control, and this campaign names none, "
                "so it would be read against nothing",
                remedy=f"{_DECLARE_A_BAR}campaign_arms: {arms_example(aspects)}",
            )


def _refuse_floors_on_undeclared_aspects(floors: Sequence[Floor], aspects: Sequence[Aspect]) -> None:
    """Refuse a floor on an aspect that declares no design: what it warns of is read against one.

    :raises ValidationFailedError: Naming each such floor.
    """
    exploratory = {aspect.label for aspect in aspects if aspect.design is None}
    if stray := [floor.key for floor in floors if floor.aspect in exploratory]:
        raise ValidationFailedError(
            f"floor(s) {', '.join(stray)} are on an aspect that declares no design, whose readings confirm nothing",
            remedy="declare a design on the aspect, or put the floor on a declared one",
        )


def _declared_instant(source: EvalCampaign) -> datetime | None:
    """When ``source`` was declared, as an aware instant; None when it declares nothing.

    :raises ValidationFailedError: ``source`` carries a declaration time that cannot be ordered. Dropping it would
        date the created campaign's question from its other sources, earlier than it was asked.
    """
    if source.declared_at is None:
        return None
    try:
        return aware_instant(source.declared_at, f"campaign {source.id}'s declaration")
    except ValueError as unordered:
        raise ValidationFailedError(
            str(unordered),
            remedy="correct that campaign's declared_at to an ISO-8601 time with an offset, or leave it out of aspects_from",
        ) from unordered


def _volume(stated: float | None, sources: Sequence[EvalCampaign]) -> float | None:
    """What a created campaign's subject serves a month: as the create states it, else as every campaign it adopts from
    does, so amending a declaration by adoption keeps the volume; None where they differ or one states none."""
    adopted = {source.volume_per_month for source in sources}
    return stated if stated is not None or len(adopted) != 1 else adopted.pop()


def _code_since(sources: Sequence[EvalCampaign]) -> CodeSince | None:
    """What a created campaign holds of the code its adopted cases ran on: what a source holds, one known to have changed
    before one not known, since the runs it adopts are the ones that was found of."""
    held = [source.code_since for source in sources if source.code_since is not None]
    return min(held, key=lambda each: each.state != "changed", default=None)


def _when_declared(sources: Sequence[EvalCampaign], *, added: bool, now: str, by: str) -> tuple[str | None, str]:
    """When, and by whom, a created campaign's question, as it is worded, was declared in full.

    Now, by its creator, when the create words a question or declares an aspect of its own; else the latest of its
    sources' declarations, since the questions it joins were all asked only once the last was. This dates the words,
    never an adopted aspect: each keeps its own ``asked_at``.
    """
    if added or not sources:
        return now, by
    dated = [(instant, source) for source in sources if (instant := _declared_instant(source)) is not None]
    if not dated:
        return None, ""
    latest = max(dated, key=lambda pair: pair[0])[1]
    return latest.declared_at, latest.declared_by


def _resolve_arms(
    storage: CampaignStore,
    scope_id: str,
    aspects: Sequence[Aspect],
    defined: Sequence[ArmDefinition],
    sources: Sequence[EvalCampaign],
    *,
    at: str,
    profile: HostProfile,
    declared: bool,
) -> list[CampaignArm]:
    """The arms a create names from their runs, each addressed from them, held to the arms its adopted aspects already
    name. An arm declared by coordinates is :func:`_planned_arms`'.

    An arm named here that is a source's arm keeps the source's ``named_at``: naming it again changes nothing that
    was read against it. It keeps the source's ``short_name`` too, unless it declares its own. Every other arm named
    here is named ``at``. A source's reference stays the reference only where this campaign is exploratory and names
    none of its own: a reference orders an exploratory page and nothing reads it, so a declared campaign adopting a
    screen names its control instead, and a create naming its own reference has chosen another baseline.

    :raises ValidationFailedError: An arm's run is in no aspect, its runs carry two keys, or an adopted aspect names
        an arm of the same label or role under another key; or two adopted aspects disagree about one.
    """
    holder = {run_id: aspect.label for aspect in aspects for run_id in aspect.run_ids}
    named = [
        _arm_from_runs(storage, scope_id, arm, holder, at=at, profile=profile) for arm in defined if arm.from_run_ids
    ]
    keeps_reference = not declared and not any(arm.reference for arm in named)
    for source in sources:
        for adopted in source.arms:
            other = (
                adopted if keeps_reference or not adopted.reference else adopted.model_copy(update={"reference": False})
            )
            index, same = next(
                (
                    (index, arm)
                    for index, arm in enumerate(named)
                    if arm.label == other.label or arm.role == other.role == "control" or _one_arm(arm, other)
                ),
                (None, None),
            )
            if same is None or index is None:
                named.append(other)
            elif not _one_arm(same, other):
                raise ValidationFailedError(
                    f"arm {same.label!r} carries variant key {same.variant_key}, and campaign {source.id!r}, whose "
                    f"aspect(s) {', '.join(repr(aspect.label) for aspect in source.aspects)} this create adopts, "
                    f"names its arm {other.label!r} by {other.variant_key}: one arm is one contestant stack in every "
                    "aspect, so its runs there carry one key",
                    remedy=(
                        "address the arm from a run carrying the adopted arm's key, or adopt only aspects that "
                        "agree about it"
                    ),
                )
            else:
                # Naming an adopted arm again re-dates nothing, and keeps the name a page prints for it unless this
                # create declares another.
                kept: dict[str, Any] = {}
                # A candidate made the control here is named the control now, whenever it was declared a candidate.
                if same.named_at == at and (same.role == other.role or adopted.reference):
                    kept["named_at"] = other.named_at
                if same.short_name is None and other.short_name is not None:
                    kept["short_name"] = other.short_name
                if kept:
                    named[index] = same.model_copy(update=kept)
    return sorted(named, key=lambda arm: not (arm.role == "control" or arm.reference))


def _refuse_an_arm_named_no_way(arms: Sequence[ArmDefinition], aspects: Sequence[Aspect]) -> None:
    """Refuse an arm that gives neither its runs nor its coordinates, or both: one says which stack it is.

    :param arms: The arms as the caller names them.
    :param aspects: The aspects as the write leaves them, whose axes the refusal's example is on.
    :raises ValidationFailedError: Naming the first such arm.
    """
    for arm in arms:
        if bool(arm.from_run_ids) == (arm.coordinates is not None):
            raise ValidationFailedError(
                f"arm {arm.label!r} gives "
                + ("both its runs and its coordinates" if arm.from_run_ids else "neither its runs nor its coordinates")
                + ", and an arm is named by one of the two",
                remedy=(
                    "name an arm already run by its runs (from_run_ids: [run id, ...]); declare one before it runs by "
                    f"its levels, for example campaign_arms: {arms_example(aspects)}"
                ),
            )


def _planned_arms(
    arms: Sequence[ArmDefinition], aspects: Sequence[Aspect], *, at: str, profile: HostProfile
) -> list[PlannedArm]:
    """The arms a write declares by coordinates, each read against the axes its aspects declare.

    :raises ValidationFailedError: As :func:`~threetears.evals.analysis.planned_arms.planned_arm` raises it.
    """
    return [
        planned_arm(arm.label, arm.role, arm.coordinates, aspects, short_name=arm.short_name, at=at, profile=profile)
        for arm in arms
        if arm.coordinates is not None
    ]


def _refuse_a_baseline_of_the_other_kind(arms: Sequence[ArmDefinition], *, declared: bool) -> None:
    """Refuse a control on an exploratory campaign, and a reference on a declared one: each kind names its baseline by
    one word.

    A control is what a declared campaign's contrasts, margins and floors are read against. An exploratory campaign's
    aspects declare no design, so none is read against anything, and a control there would read the campaign as a
    change its pages could not show; its reference names the baseline and nothing more.

    :param arms: The arms as the caller names them.
    :param declared: Whether the campaign the write leaves declares a design.
    :raises ValidationFailedError: A control on an exploratory campaign, or a reference on a declared one.
    """
    if not declared and (control := next((arm for arm in arms if arm.role == "control"), None)):
        raise ValidationFailedError(
            f"arm {control.label!r} is named the control, and an exploratory campaign has no control: no aspect of it "
            "declares a design, so nothing would be read against it",
            remedy=(
                "mark the arm as the reference instead (role candidate, reference: true), which lists it first and is "
                "what a blind pair read draws against; or declare a design on an aspect"
            ),
        )
    if declared and (reference := next((arm for arm in arms if arm.reference), None)):
        raise ValidationFailedError(
            f"arm {reference.label!r} is marked the reference, and the campaign declares a design: a declared "
            "campaign reads its arms against a control",
            remedy="name the arm the control (role control) and leave reference out",
        )


def _one_arm(arm: CampaignArm, other: CampaignArm) -> bool:
    """Whether two arms name one variant: one's key is among the keys the other resolves to under this build."""
    return bool(
        {arm.variant_key, *resolve_control_arm(arm).variant_keys}
        & {other.variant_key, *resolve_control_arm(other).variant_keys}
    )


def _arm_from_runs(
    storage: CampaignStore,
    scope_id: str,
    defined: ArmDefinition,
    holder: Mapping[str, str],
    *,
    at: str,
    profile: HostProfile,
) -> CampaignArm:
    """One arm addressed from its runs, named ``at``: the first run's key and pre-image, every other run's the same.

    :raises ValidationFailedError: A run is held by no aspect, or the runs carry more than one key, naming each.
    """
    if outside := [run_id for run_id in defined.from_run_ids if run_id not in holder]:
        raise ValidationFailedError(
            f"arm {defined.label!r} is addressed from run(s) {', '.join(map(repr, outside))}, which no aspect of the "
            "campaign holds",
            remedy=(
                "name runs one of the campaign's aspects holds, or add them to an aspect; before any run, declare the "
                "arm by its levels instead (coordinates)"
            ),
        )
    addressed = {
        run_id: _address_arm(storage, scope_id, run_id, profile=profile)
        for run_id in dict.fromkeys(defined.from_run_ids)
    }
    first = next(iter(addressed.values()))
    if len({arm.key for arm in addressed.values()}) > 1:
        carried = "; ".join(
            f"run {run_id!r} (aspect {holder[run_id]!r}) carries {arm.key}" for run_id, arm in addressed.items()
        )
        raise ValidationFailedError(
            f"arm {defined.label!r} is addressed from runs that carry different variant keys — {carried}. An arm is "
            "one contestant stack, so every run of it carries one key",
            remedy="address the arm from runs of one stack, or name the other stack as an arm of its own",
        )
    return CampaignArm(
        label=defined.label,
        role=defined.role,
        reference=defined.reference,
        variant_key=first.key,
        levers=first.levers,
        identity_version=first.identity_version,
        named_at=at,
        short_name=defined.short_name,
    )


class OpenAxisFamily(EvalBaseModel):
    """An open family of axes: a container whose members are declarable, though not enumerable."""

    name: str = Field(description="The family's name. Not itself an axis — it identifies no knob")
    recognises_members: bool = Field(
        description=(
            "Whether this host can tell a member from a typo. False means no member is accepted as an axis at all, "
            "whatever it is called"
        )
    )
    why_open: str = Field(description="Why the members cannot be listed, in the host's words")


class DeclarableAxes(EvalBaseModel):
    """What a campaign may declare it sweeps on this host — the vocabulary the authoring gate reads.

    Served so an authoring form can offer the names rather than learn them from a refusal. It is
    read off the same registry the gate decides with, and ``remedy`` is the very sentence the gate's
    refusal ends with, so the offer and the refusal cannot disagree.
    """

    host_id: str = Field(description="The host whose registry this is")
    levers: list[str] = Field(
        description="Every fixed lever, in the host's reporting order — each one a declarable axis"
    )
    open_families: list[OpenAxisFamily] = Field(
        description="Families whose members are declarable by name — `<family member>` rather than the family itself"
    )
    remedy: str = Field(description="The vocabulary as one sentence — exactly what a refused declaration is told")


def _refuse_pooled_revisions(storage: CampaignStore, run_ids: Sequence[str], scope_id: str, *, what: str) -> None:
    """Refuse an aspect that would hold runs of two revisions of one template (:mod:`.revisions`).

    :raises ValidationFailedError: Naming the template and its revisions; nothing was written.
    """
    ran = (run.template_id for run_id in run_ids if (run := storage.load_eval_run(run_id, scope_id)) is not None)
    refuse_pooled_revisions(ran, lambda template_id: storage.load_template(template_id, scope_id), what=what)


def _refuse_runs_outside_scope(storage: CampaignStore, run_ids: Sequence[str], scope_id: str) -> None:
    """Refuse membership of any run that does not resolve in the campaign's scope.

    A run in another scope and a run that does not exist are the same thing from here — no read
    within this scope returns either — and both are refused for one reason: every read of a
    campaign's members is a read within its scope, so a member outside it is a run the campaign
    claims and no analysis of the campaign can see. Refused all-or-nothing, naming every id, so a
    partly-wrong request leaves the campaign as the caller last saw it.

    :param storage: The campaign store.
    :param run_ids: The runs to be held.
    :param scope_id: The campaign's scope.
    :raises ValidationFailedError: One or more of ``run_ids`` does not resolve in ``scope_id``.
    """
    if not run_ids:
        return
    resolved = {stamp.id for stamp in storage.load_eval_run_stamps(run_ids, scope_id)}
    if outside := sorted({run_id for run_id in run_ids if run_id not in resolved}):
        raise ValidationFailedError(
            f"run(s) {', '.join(repr(r) for r in outside)} do not exist in scope {scope_id!r} — a campaign holds "
            "only runs in its own scope, because every read of its members is a read within that scope",
            remedy=f"name runs of this scope ({FIND_RUN})",
        )


def _gate_aspect(storage: CampaignStore, campaign: EvalCampaign, aspect: Aspect, *, profile: HostProfile) -> None:
    """Refuse an aspect's declaration this host cannot honour — a gate, not a page.

    Runs on every authoring write of a declaration, never on a read: a campaign authored before a rule was added to
    the gate still loads, lists and analyses. The aspect's template is read because a bar, a guardrail margin or a
    floor may name one of its rubric dimensions or goal-state checks. The aspect is gated with the campaign's
    question and the floors on it, as the one question its design is asked under.

    :param storage: The campaign store.
    :param campaign: The campaign the aspect belongs to: its behavior keys a registered bar, its question and
        floors are what the aspect is asked.
    :param aspect: The declared aspect to check.
    :param profile: The host whose vocabulary this reads.
    :raises ValidationFailedError: An axis the host will not accept, a bar naming nothing the aspect's results carry,
        looser than the registered incumbent or against its measure's direction, a guardrail margin or a floor on
        nothing the aspect measures, or latency asked about without being under test.
    """
    if aspect.design is None:
        return
    template = storage.load_template(aspect.template_id, campaign.scope_id) if aspect.template_id else None
    try:
        refuse_an_undeclarable_design(
            aspect.design,
            floors=[floor for floor in campaign.floors if floor.aspect == aspect.label],
            behavior=campaign.behavior,
            template=template,
            profile=profile,
        )
    except DesignRefused as e:
        ran = (
            _templates_run(storage, campaign.scope_id, aspect.run_ids)
            if template is None and NO_TEMPLATE_REMEDY in e.fault
            else []
        )
        ran_note = (
            f". Aspect {aspect.label!r}'s runs ran {len(ran)} templates ({', '.join(ran)}), so none of them is its "
            "template until one is named"
            if len(ran) > 1
            else ""
        )
        raise ValidationFailedError(
            f"invalid design on aspect {aspect.label!r}: {e.fault}{ran_note}", remedy=e.remedy
        ) from e


def declarable_axes(profile: HostProfile) -> DeclarableAxes:
    """The axes a campaign may declare on this host, read off the registry the gate decides with.

    Read from the same profile the gate
    (:func:`~threetears.evals.kernel.declaration.refuse_an_undeclarable_design`) is handed: an
    offer drawn from any other registry could promise an axis the gate then refuses.

    :param profile: The host whose registry the campaign is declared against.
    :return: The fixed levers, the open families whose members are declarable, and the remedy
        sentence a refused declaration carries.
    """
    registry = profile.sweepables
    return DeclarableAxes(
        host_id=profile.host_id,
        levers=list(registry.lever_names),
        open_families=[
            OpenAxisFamily(
                name=family.name,
                recognises_members=family.owns_member is not None,
                why_open=family.open_family,
            )
            # The filter drops nothing: `open_families` is the declarations whose `open_family` is set.
            for family in registry.open_families
            if family.open_family is not None
        ],
        remedy=registry.axis_remedy,
    )


def refuse_an_update_said_wrong(
    updates: Mapping[str, Any], *, control_from_run_id: str | None, clear_control: bool
) -> None:
    """Refuse an update its arguments alone show cannot be made: :func:`update_campaign`'s rule over them, which
    ``campaign_update``'s parameters hold too.

    :param updates: The fields the update writes, as :func:`update_campaign` takes them.
    :param control_from_run_id: The run it names the control from, or None.
    :param clear_control: Whether it clears the control.
    :raises ValidationFailedError: Nothing to change; a field that is not updatable; a control named beside
        ``clear_control``; ``short_names`` beside ``aspects``; or ``arms`` beside ``arm_short_names``.
    """
    if not updates and control_from_run_id is None and not clear_control:
        raise ValidationFailedError(
            "the campaign update names nothing to change",
            remedy=f"name at least one of {', '.join(_CAMPAIGN_UPDATABLE_FIELDS)}, or the control (control_from_run_id)",
        )
    if unknown := sorted(set(updates) - set(_CAMPAIGN_UPDATABLE_FIELDS)):
        raise ValidationFailedError(
            f"campaign fields not updatable here: {', '.join(unknown)}",
            remedy=(
                f"update only {', '.join(_CAMPAIGN_UPDATABLE_FIELDS)}, and name the control with control_from_run_id; "
                "runs join and leave a campaign through campaign_runs_add and campaign_runs_remove"
            ),
        )
    if control_from_run_id is not None and clear_control:
        raise ValidationFailedError(
            "the update both names a control run and clears the control",
            remedy="send one: control_from_run_id to name the control, or clear_control alone to clear it",
        )
    if "short_names" in updates and "aspects" in updates:
        raise ValidationFailedError(
            "the update both declares the aspects and names them (short_names)",
            remedy="give each declared aspect its short_name in aspects, and leave short_names out",
        )
    if "arms" in updates and "arm_short_names" in updates:
        raise ValidationFailedError(
            "the update both names the arms and names them short (arm_short_names)",
            remedy="give each arm its short_name in arms, and leave arm_short_names out",
        )


def update_campaign(
    storage: CampaignStore,
    campaign_id: str,
    scope_id: str,
    updates: dict[str, Any],
    *,
    updated_by: str,
    profile: HostProfile,
    exploratory: bool = False,
    control_from_run_id: str | None = None,
    clear_control: bool = False,
) -> EvalCampaign:
    """Amend a campaign's name, description, declaration or control.

    Only ``name``, ``description``, ``question``, ``aspects`` (:class:`AspectDefinition`, replacing the aspects whole),
    ``floors``, ``short_names`` (an aspect's label to what a page prints for it, or null to print the label),
    ``arm_short_names`` (a named arm's label to what a page prints for it, or null to compute one),
    ``volume_per_month`` (what the subject serves a month) and, on an exploratory campaign or one holding no run,
    ``arms`` (:class:`ArmDefinition`, replacing its named arms whole) may be named, and an unrecognised key is refused
    rather than ignored. A write of the declaration —
    ``question``, ``aspects`` or ``floors`` — is stamped with ``updated_by`` and dated now, and every aspect it
    declares is dated now too; the declaration gate runs here exactly as it does at creation.

    **The declaration is frozen once any aspect holds a run.** It is what those runs were gathered to answer, so once
    the campaign holds a run, ``question``, ``aspects`` and ``floors`` are refused in any form, and so is re-pointing
    or clearing a control already named. ``name``, ``description``, ``short_names``, ``arm_short_names`` and
    ``volume_per_month`` stay editable, since none asks
    anything of the runs, and a control may be named once,
    from a member run, while none is (which is how a comparison names its control after launching its arms). The
    amended declaration is a new campaign (``campaign_create``, which adopts the aspects it keeps with
    ``aspects_from``).

    **Aspects an update declares hold no runs**: runs join an aspect through :func:`add_runs_to_campaign`, and an
    update reaches the aspects only while the campaign holds none. A declared aspect declares its margin.

    **Withdrawing the declaration is said, not implied.** Aspects none of which declares a design leave the campaign
    exploratory only beside ``exploratory=True``, which also clears its question, floors and arms (its control among
    them); and ``exploratory=True`` is refused beside a design, and on a declared campaign this update leaves declared.

    **An exploratory campaign names its arms here, at any time** (``arms``): labels, short names and at most one
    reference, each addressed from a run one of its aspects holds, as at creation. Nothing is read against them, so
    the freeze that holds a declaration once runs join does not hold them. A declared campaign's arms are its
    declaration: ``arms`` replaces them whole, each by its coordinates, while the campaign holds no run, and is refused
    after. An update that writes the aspects and not the arms keeps the arms declared ahead, dated now with the rest of
    the declaration, and is refused where one no longer sits on the axes.

    **The control is named here too** (``control_from_run_id``, resolved as :func:`set_campaign_control` resolves it)
    and ``clear_control`` clears it. Either needs a declared campaign — as this update leaves it.

    :param storage: The campaign store.
    :param campaign_id: The campaign to amend.
    :param scope_id: The scope it lives in.
    :param updates: Partial field map; every key must be updatable.
    :param updated_by: Who is amending it, as the calling surface knows them. Recorded on the declaration when this
        update writes one; it never becomes ``created_by``, since a later editor is not the author.
    :param profile: The host whose vocabulary this reads.
    :param exploratory: True to say the campaign this update leaves declares no design.
    :param control_from_run_id: One of the campaign's runs whose variant becomes the control arm, or None.
    :param clear_control: True to clear the control arm.
    :return: The persisted, updated :class:`~threetears.evals.kernel.campaign.EvalCampaign`.
    :raises NotFoundError: No campaign with that id in the scope, or an aspect names a template the scope lacks.
    :raises ConflictError: The campaign holds a run, and the update writes the declaration, clears its control, or
        names a control where one is already named (:func:`_refuse_frozen_declaration`); or other writers kept
        changing the campaign, and nothing was written.
    :raises ValidationFailedError: Nothing to change, a field that is not updatable, an aspect holding runs, a floor
        on an undeclared aspect, a declaration this host cannot honour; a
        withdrawal without ``exploratory``, or ``exploratory`` beside a design; ``arms`` on a declared campaign holding
        a run, beside ``arm_short_names``, naming a control, or addressed from a run no aspect holds; or a control named beside
        ``clear_control``, on an exploratory campaign, or from a run the campaign does not hold.
    :raises LeverCoordinateError: ``control_from_run_id``'s run recorded no lever map, and the host's variant
        map disagrees with its own registry.
    :raises StorageError: The updated campaign failed to persist.
    """
    refuse_an_update_said_wrong(updates, control_from_run_id=control_from_run_id, clear_control=clear_control)
    updated = rewrite_campaign(
        storage,
        campaign_id,
        scope_id,
        lambda campaign: _amended(
            storage,
            campaign,
            updates,
            updated_by=updated_by,
            profile=profile,
            exploratory=exploratory,
            control_from_run_id=control_from_run_id,
            clear_control=clear_control,
        ),
    ).after
    log.info(
        "eval.update_campaign campaign=%s fields=%s control=%s by=%s",
        campaign_id,
        ",".join(sorted(updates)) or "(none)",
        "(cleared)" if clear_control else f"from run {control_from_run_id}" if control_from_run_id else "(unchanged)",
        updated_by,
    )
    return updated


def _amended(
    storage: CampaignStore,
    campaign: EvalCampaign,
    updates: Mapping[str, Any],
    *,
    updated_by: str,
    profile: HostProfile,
    exploratory: bool,
    control_from_run_id: str | None,
    clear_control: bool,
) -> EvalCampaign:
    """``campaign`` as :func:`update_campaign` amends it, held to every rule that reads the campaign itself.

    :raises NotFoundError: As :func:`update_campaign` raises it for a template.
    :raises ConflictError: The campaign holds a run and the update changes what it declared.
    :raises ValidationFailedError: As :func:`update_campaign` raises it, for anything the campaign decides.
    """
    names_control = control_from_run_id is not None or clear_control
    writes = _DECLARATION_FIELDS & set(updates)
    _refuse_frozen_declaration(
        campaign,
        writes_declaration=bool(writes),
        clears_control=clear_control,
        names_control=control_from_run_id is not None,
    )
    changes: dict[str, Any] = {
        key: updates[key] for key in ("name", "description", "volume_per_month") if key in updates
    }
    now = utc_now_iso()
    question = updates["question"] if "question" in updates else campaign.question
    if not isinstance(question, str):
        raise ValidationFailedError("invalid campaign update: question is a string", remedy=SCHEMA_REMEDY)
    try:
        aspects = (
            [
                _updated_aspect(storage, campaign.scope_id, aspect, label=label, at=now)
                for label, aspect in _labelled(
                    [AspectDefinition.model_validate(item) for item in updates["aspects"]], campaign.behavior
                )
            ]
            if "aspects" in updates
            else list(campaign.aspects)
        )
        floors = (
            [
                Floor(aspect=floor.aspect, clause=floor.clause)
                for floor in (FloorDefinition.model_validate(item) for item in updates["floors"])
            ]
            if "floors" in updates
            else list(campaign.floors)
        )
    except (ValidationError, TypeError) as e:
        raise ValidationFailedError(f"invalid campaign update: {e}", remedy=SCHEMA_REMEDY) from e
    if "short_names" in updates:
        aspects = _named(aspects, updates["short_names"])
        changes["aspects"] = aspects
    arm_names = updates.get("arm_short_names")
    declared = any(aspect.design is not None for aspect in aspects)
    if exploratory and declared:
        raise ValidationFailedError(
            f"campaign '{campaign.id}' would declare a design after this update, so exploratory: true says something "
            "it would not be",
            remedy="withdraw the declaration with it (aspects that declare no design), or leave exploratory out",
        )
    if "arms" in updates:
        if declared and campaign.run_ids:
            raise ValidationFailedError(
                f"campaign '{campaign.id}' declares a design and holds runs, and a declared campaign's arms are its "
                "declaration, named when it is created or before its first run",
                remedy=(
                    "name its control with control_from_run_id, and give its arms short names with arm_short_names; "
                    "or create a campaign that adopts these aspects (aspects_from) and names the arms"
                ),
            )
        if declared:
            writes = writes | {"arms"}
    arms = list(campaign.arms)
    planned = list(campaign.planned_arms)
    if not declared and not campaign.exploratory and not exploratory:
        # A declaration is what an analysis of the campaign is judged against, and un-declaring one turns every
        # reading after it into one that confirms nothing, so the caller says so, as a create with no design does.
        raise ValidationFailedError(
            "this update leaves no aspect declaring a design, which withdraws the declaration and leaves the campaign "
            "exploratory — which an update says rather than implies",
            remedy="send exploratory: true with it to withdraw the declaration, or keep a design on an aspect",
        )
    if not declared:
        question, floors = "", []
        if not campaign.exploratory:
            # Withdrawing the declaration takes its control with it: an exploratory campaign reads nothing against one.
            arms, planned = [], []
        if writes:
            writes = writes | {"question"}
    if "arms" in updates:
        try:
            defined = [ArmDefinition.model_validate(item) for item in updates["arms"]]
        except (ValidationError, TypeError) as e:
            raise ValidationFailedError(f"invalid campaign update: {e}", remedy=SCHEMA_REMEDY) from e
        _refuse_a_baseline_of_the_other_kind(defined, declared=declared)
        _refuse_an_arm_named_no_way(defined, aspects)
        arms = _resolve_arms(
            storage, campaign.scope_id, aspects, defined, (), at=now, profile=profile, declared=declared
        )
        planned = _planned_arms(defined, aspects, at=now, profile=profile)
        changes.update(arms=arms, planned_arms=planned)
    elif writes and planned:
        # The declaration is asked anew, so its arms wait for a run again: the stack a departed run fixed goes with it.
        waiting = {arm.label for arm in planned}
        arms = [arm for arm in arms if arm.label not in waiting]
        planned = redeclared_arms(planned, aspects, at=now)
    if "arm_short_names" in updates:
        arms, planned = _named_arms(arms, planned, arm_names)
        changes.update(arms=arms, planned_arms=planned)
    _refuse_floors_on_undeclared_aspects(floors, aspects)
    if writes:
        declared_here = {aspect.label for aspect in aspects} if "aspects" in updates else set()
        # A declaration written anew is asked anew: before any run, so nothing it re-dates was read yet.
        aspects = [
            aspect.model_copy(
                update={
                    "asked_at": now,
                    "margin_declared_at": None,
                    "primary_readings_declared_at": None,
                    "pass_checks_declared_at": None,
                }
            )
            if aspect.design is not None
            else aspect
            for aspect in _merit_axes_follow_the_question(aspects, question, own=declared_here)
        ]
        floors = [floor.model_copy(update={"declared_at": None}) for floor in floors]
        changes.update(
            question=question,
            aspects=aspects,
            floors=floors,
            arms=arms,
            planned_arms=planned,
            declared_at=now if declared else None,
            declared_by=updated_by if declared else "",
        )
    if names_control:
        if not declared:
            if control_from_run_id is not None:
                raise ValidationFailedError(
                    f"control_from_run_id names the run whose variant is the control, and campaign '{campaign.id}' "
                    + (
                        "would declare nothing once this update withdraws its declaration"
                        if writes
                        else "declares nothing"
                    )
                    + ". A control is the reference point of a comparison, so there is nothing for it to reference",
                    remedy=(
                        "mark the arm as the campaign's reference instead (arms, with reference: true on it), or "
                        "declare a design on an aspect in the same update"
                    ),
                )
        else:
            held = campaign.model_copy(update={"aspects": aspects, "planned_arms": planned})
            arms = _with_control(storage, held, arms, control_from_run_id, profile=profile)
            planned = _planned_as_controlled(planned, arms)
            changes.update(arms=arms, planned_arms=planned)
    if writes or names_control:
        refuse_arms_one_run_could_match(planned, arms)
        _hold_relative_terms_to_a_control(
            has_control=_a_control_among(arms, planned),
            aspects=aspects,
            declared=[aspect for aspect in aspects if "aspects" in updates] if writes else [],
            margins=[f"aspect {aspect.label!r}" for aspect in aspects if aspect.margin is not None],
            floors=[floor.key for floor in floors],
        )

    try:
        updated = edited_core_document(EvalCampaign, campaign, changes)
    except ValidationError as e:
        raise ValidationFailedError(f"invalid campaign update: {e}", remedy=SCHEMA_REMEDY) from e
    if writes:
        updated = updated.model_copy(update={"aspects": _named_axes(updated.aspects, profile)})
        for aspect in updated.aspects:
            _gate_aspect(storage, updated, aspect, profile=profile)
    return updated


def _planned_as_controlled(planned: Sequence[PlannedArm], arms: Sequence[CampaignArm]) -> list[PlannedArm]:
    """The arms declared ahead once ``arms`` name the control: the one a run made the control is it here too, dated as
    it was named; with none named, one declared ahead is dropped, as clearing the control drops one named from a run."""
    named = {arm.label: arm for arm in arms}
    control = next((arm.label for arm in arms if arm.role == "control"), None)
    if control is None:
        return [arm for arm in planned if arm.role != "control"]
    return [
        arm.model_copy(update={"role": "control", "named_at": named[control].named_at})
        if arm.label == control and arm.role != "control"
        else arm
        for arm in planned
    ]


def _named_arms(
    arms: Sequence[CampaignArm], planned: Sequence[PlannedArm], short_names: object
) -> tuple[list[CampaignArm], list[PlannedArm]]:
    """``arms`` and those declared ahead with the short names an update gives, by label: a name sets one, null clears
    it, an arm not named keeps its own.

    :raises ValidationFailedError: ``short_names`` is not a map of labels to names or nulls, names a label the campaign
        names no arm by, or gives a blank or over-long name.
    """
    if not isinstance(short_names, dict) or not all(
        isinstance(label, str) and (name is None or isinstance(name, str)) for label, name in short_names.items()
    ):
        raise ValidationFailedError(
            "invalid campaign update: arm_short_names maps an arm's label to its short name, or to null to clear it",
            remedy=SCHEMA_REMEDY,
        )
    labels = list(dict.fromkeys([*(arm.label for arm in arms), *(arm.label for arm in planned)]))
    if stray := sorted(set(short_names) - set(labels)):
        raise ValidationFailedError(
            f"arm_short_names names {', '.join(map(repr, stray))}, which the campaign names no arm by",
            remedy=(
                f"key each short name by one of its arms' labels: {', '.join(map(repr, labels))}"
                if labels
                else "name the campaign's arms first (campaign_create's arms, or control_from_run_id): an arm the "
                "page derives from its runs has no declaration to name"
            ),
        )
    try:
        for label, name in short_names.items():
            if name is not None:
                declared_name(name, what=f"arm {label!r}")
    except ValueError as e:
        raise ValidationFailedError(f"invalid campaign update: {e}", remedy=SCHEMA_REMEDY) from e
    return (
        [arm.model_copy(update={"short_name": short_names.get(arm.label, arm.short_name)}) for arm in arms],
        [arm.model_copy(update={"short_name": short_names.get(arm.label, arm.short_name)}) for arm in planned],
    )


def _named(aspects: Sequence[Aspect], short_names: object) -> list[Aspect]:
    """``aspects`` with the short names an update gives, by label: a name sets one, null clears it, an aspect not named
    keeps its own.

    :raises ValidationFailedError: ``short_names`` is not a map of labels to names or nulls, names a label the campaign
        has no aspect for, or gives a blank or over-long name.
    """
    if not isinstance(short_names, dict) or not all(
        isinstance(label, str) and (name is None or isinstance(name, str)) for label, name in short_names.items()
    ):
        raise ValidationFailedError(
            "invalid campaign update: short_names maps an aspect's label to its short name, or to null to clear it",
            remedy=SCHEMA_REMEDY,
        )
    labels = [aspect.label for aspect in aspects]
    if stray := sorted(set(short_names) - set(labels)):
        raise ValidationFailedError(
            f"short_names names {', '.join(map(repr, stray))}, which the campaign has no aspect for",
            remedy=f"key each short name by one of its aspects' labels: {', '.join(map(repr, labels))}",
        )
    try:
        for label, name in short_names.items():
            if name is not None:
                declared_name(name, what=f"aspect {label!r}")
    except ValueError as e:
        raise ValidationFailedError(f"invalid campaign update: {e}", remedy=SCHEMA_REMEDY) from e
    return [
        aspect.model_copy(update={"short_name": short_names[aspect.label]}) if aspect.label in short_names else aspect
        for aspect in aspects
    ]


def _named_axes(aspects: Sequence[Aspect], profile: HostProfile) -> list[Aspect]:
    """``aspects`` with each declared axis its author named none for named as the host names the lever
    (:func:`name_declared_axes`): what every authoring write stores."""
    return [
        aspect.model_copy(update={"design": name_declared_axes(aspect.design, profile)})
        if aspect.design is not None
        else aspect
        for aspect in aspects
    ]


def _updated_aspect(storage: CampaignStore, scope_id: str, defined: AspectDefinition, *, label: str, at: str) -> Aspect:
    """An aspect an update declares, as ``label``: no runs (they join through :func:`add_runs_to_campaign`), dated now.

    :raises ValidationFailedError: The aspect names runs.
    """
    if defined.run_ids:
        raise ValidationFailedError(
            f"aspect {label!r} names runs, and runs join an aspect through campaign_runs_add, whose rules an "
            "update would skip",
            remedy="leave run_ids out of the update, then add the runs with campaign_runs_add naming the aspect",
        )
    return _declared_aspect(storage, scope_id, defined, label=label, at=at)


def get_campaign(storage: CampaignStore, campaign_id: str, scope_id: str) -> EvalCampaign:
    """Load a campaign by id.

    :param storage: The campaign store.
    :param campaign_id: The campaign to load.
    :param scope_id: The scope it lives in.
    :return: The campaign.
    :raises NotFoundError: No campaign with that id in the scope.
    """
    campaign = storage.load_campaign(campaign_id, scope_id)
    if campaign is None:
        raise NotFoundError("campaign", campaign_id, remedy=FIND_CAMPAIGN)
    return campaign


def list_campaigns(
    storage: CampaignStore,
    scope_id: str,
    *,
    subject_id: str | None = None,
    behavior: str | None = None,
    archived: bool | None = None,
) -> list[EvalCampaign]:
    """List campaigns in a scope, newest first.

    ``subject_id`` / ``behavior`` / ``archived`` are optional
    equality filters; all ``None`` returns every campaign.

    :param storage: The campaign store.
    :param scope_id: The scope to list.
    :param subject_id: Only campaigns over this subject.
    :param behavior: Only campaigns measuring this behavior.
    :param archived: Only archived (``True``) or only active (``False``) campaigns.
    :return: The matching campaigns, newest first.
    """
    return storage.list_campaigns(
        scope_id,
        subject_id=subject_id,
        behavior=behavior,
        archived=archived,
    )


def add_runs_to_campaign(
    storage: CampaignStore,
    campaign_id: str,
    scope_id: str,
    run_ids: list[str],
    *,
    profile: HostProfile,
    aspect: str | None = None,
) -> EvalCampaign:
    """Attach runs to one aspect of a campaign each (de-duplicated, order-preserving) and persist.

    **Each run joins one aspect.** ``aspect`` names it for every run; None routes each run by its template: the one
    aspect of the campaign gathered on the template the run ran takes it, and a campaign of one aspect takes it. A
    run no aspect or several aspects could take is refused, naming the run, its template and the aspects; so is a run
    of another template joining an aspect that names one, routed or named.

    A run the campaign already holds in the aspect it would join is ignored, but for its arm (below); one it holds in
    another aspect is refused, since a run belongs to one aspect. A run that does not resolve in the campaign's scope is refused, as at
    creation, and so is an aspect that would hold runs of two revisions of one template. Every refusal is
    all-or-nothing.

    **On a campaign that declares arms by coordinates, each run joins the arm whose levels it carries too**, and the
    first run of an arm fixes its stack (:func:`~threetears.evals.analysis.planned_arms.join_arm`). A run at no declared
    arm is refused, naming the arms; one carrying another stack than its arm's is refused, naming each lever that
    differs. A run the campaign holds on no arm, as one added by a process that knew of none, joins its arm when it is
    added again, by the same rules.

    :param storage: The campaign store.
    :param campaign_id: Campaign to attach to.
    :param scope_id: The scope the campaign and the runs live in.
    :param run_ids: Run ids to add; already-attached ids are ignored.
    :param profile: The host whose levers a run launched without the engine's launcher is read through.
    :param aspect: The aspect every run joins, by label; None routes each by its template.
    :return: The persisted, updated :class:`~threetears.evals.kernel.campaign.EvalCampaign`.
    :raises NotFoundError: No campaign with that id in the scope.
    :raises ValidationFailedError: The aspect is not the campaign's; a run is outside the scope, held by another
        aspect, or of a template no aspect or several aspects are gathered on; an aspect would hold two revisions
        of one template; or, where the campaign declares arms by coordinates, a run is of no arm or carries another
        stack than its arm's. Nothing was attached.
    :raises ConflictError: Other writers kept changing the campaign; nothing was attached.
    :raises StorageError: The updated campaign failed to persist.
    """
    before, after = rewrite_campaign(
        storage,
        campaign_id,
        scope_id,
        lambda campaign: _with_runs(storage, campaign, run_ids, aspect=aspect, profile=profile),
    )
    attached = len(after.run_ids) - len(before.run_ids)
    log.info("eval.add_runs_to_campaign campaign=%s attached=%d", campaign_id, attached)
    return after


def _with_runs(
    storage: CampaignStore, campaign: EvalCampaign, run_ids: Sequence[str], *, aspect: str | None, profile: HostProfile
) -> EvalCampaign:
    """``campaign`` with each of ``run_ids`` it does not hold joined to its aspect, as :func:`add_runs_to_campaign` says.

    :raises ValidationFailedError: As :func:`add_runs_to_campaign` raises it.
    """
    target = _named_aspect(campaign, aspect)
    requested = list(dict.fromkeys(run_ids))
    fresh = [run_id for run_id in requested if campaign.aspect_of_run(run_id) is None]
    if target is not None and (
        elsewhere := [
            (run_id, held.label)
            for run_id in requested
            if (held := campaign.aspect_of_run(run_id)) is not None and held.label != target.label
        ]
    ):
        raise ValidationFailedError(
            "run(s) "
            + ", ".join(f"{run_id!r} (held by aspect {label!r})" for run_id, label in elsewhere)
            + f" cannot join aspect {target.label!r}: a run belongs to one aspect of a campaign — nothing was attached",
            remedy="remove the run from its aspect first (campaign_runs_remove), or leave it where it is",
        )
    _refuse_runs_outside_scope(storage, fresh, campaign.scope_id)
    routed = (
        {run_id: target.label for run_id in fresh}
        if target is not None
        else _route_by_template(storage, campaign, fresh)
    )
    # Each join is recorded with the write's time: a run whose results were scored before it joined is a look when it
    # joins, not when it was scored.
    joined_at = utc_now_iso()
    aspects = []
    for held in campaign.aspects:
        joining = [run_id for run_id in fresh if routed[run_id] == held.label]
        aspects.append(
            held.model_copy(
                update={"run_ids": [*held.run_ids, *joining]}
                | ({"membership": membership_changed(held.membership, joined=joining, at=joined_at)} if joining else {})
            )
        )
    for joined in aspects:
        if any(routed.get(run_id) == joined.label for run_id in fresh):
            _refuse_pooled_revisions(
                storage,
                joined.run_ids,
                campaign.scope_id,
                what=f"aspect {joined.label!r} of campaign {campaign.name!r}",
            )
    _refuse_another_template(storage, campaign, routed)
    # An arm keeps the id of a run that left the campaign, so a run is on its arm only where the campaign holds it too.
    placed = {run_id for arm in campaign.planned_arms for run_id in arm.run_ids} - set(fresh)
    return _with_runs_joined_to_arms(
        storage,
        campaign.model_copy(update={"aspects": aspects}),
        [run_id for run_id in requested if run_id not in placed],
        profile=profile,
    )


def _with_runs_joined_to_arms(
    storage: CampaignStore, campaign: EvalCampaign, run_ids: Sequence[str], *, profile: HostProfile
) -> EvalCampaign:
    """``campaign``, whose aspects hold ``run_ids`` as of this write, with each joined to the arm declared ahead that it
    is a run of, in order, so two runs of one write are read against each other. Unchanged where none was declared.

    :raises ValidationFailedError: As :func:`~threetears.evals.analysis.planned_arms.join_arm` raises it.
    :raises LeverCoordinateError: A run recorded no lever map, and the host's variant map disagrees with its own
        registry.
    """
    if not campaign.planned_arms or not run_ids:
        return campaign
    runs = [run for run_id in run_ids if (run := storage.load_eval_run(run_id, campaign.scope_id)) is not None]
    joined = {run_id for arm in campaign.planned_arms for run_id in arm.run_ids} | set(run_ids)
    stored = {stamp.id for stamp in storage.load_eval_run_stamps(sorted(joined), campaign.scope_id)}
    held = set(campaign.run_ids) - set(run_ids)
    for run, arm in zip(runs, _address_runs(storage, campaign.scope_id, runs, profile=profile), strict=True):
        stack = RunStack(run.id, replicate_of(run.apparatus_settings), arm.key, arm.levers, arm.identity_version)
        campaign = join_arm(campaign, stack, held=held, stored=stored)
        held.add(run.id)
    return campaign


def _refuse_another_template(storage: CampaignStore, campaign: EvalCampaign, routed: Mapping[str, str]) -> None:
    """Refuse a run joining an aspect gathered on another template: the aspect's bars and floors read its own.

    An aspect that names no template takes a run of any; one that names a template takes only that template's runs,
    whether it was named or is the campaign's lone aspect.

    :raises ValidationFailedError: Naming each such run, the template it ran and the aspect's.
    """
    strays = []
    for run_id, label in routed.items():
        aspect = campaign.aspect(label)
        if aspect is None or not aspect.template_id:
            continue
        run = storage.load_eval_run(run_id, campaign.scope_id)
        ran = run.template_id if run is not None else None
        if ran != aspect.template_id:
            strays.append(
                f"run {run_id!r} ran {f'template {ran!r}' if ran else 'no template'}, and aspect {label!r} is gathered on {aspect.template_id!r}"
            )
    if strays:
        raise ValidationFailedError(
            f"{'; '.join(strays)} — an aspect reads its own template's runs, so nothing was attached",
            remedy="add the run to the aspect gathered on its template, or to a new campaign's aspect over it",
        )


def _named_aspect(campaign: EvalCampaign, label: str | None) -> Aspect | None:
    """The campaign's aspect labelled ``label``, or None when no label is given.

    :raises ValidationFailedError: The campaign has no aspect of that label.
    """
    if label is None:
        return None
    found = campaign.aspect(label)
    if found is None:
        raise ValidationFailedError(
            f"campaign '{campaign.id}' has no aspect {label!r}",
            remedy=f"name one of its aspects: {', '.join(repr(aspect.label) for aspect in campaign.aspects)}",
        )
    return found


def _route_by_template(storage: CampaignStore, campaign: EvalCampaign, run_ids: Sequence[str]) -> dict[str, str]:
    """Each run's aspect, by the template it ran: the one aspect gathered on it; a lone aspect takes every run.

    :raises ValidationFailedError: A run ran a template no aspect, or more than one aspect, is gathered on — naming
        each such run, its template and every aspect's.
    """
    if len(campaign.aspects) == 1:
        return {run_id: campaign.aspects[0].label for run_id in run_ids}
    routed: dict[str, str] = {}
    unroutable: list[str] = []
    for run_id in run_ids:
        run = storage.load_eval_run(run_id, campaign.scope_id)
        template_id = run.template_id if run is not None else None
        takers = [aspect.label for aspect in campaign.aspects if template_id and aspect.template_id == template_id]
        if len(takers) == 1:
            routed[run_id] = takers[0]
        else:
            ran = f"template {template_id!r}" if template_id else "no template"
            why = "no aspect is gathered on it" if not takers else f"aspects {', '.join(map(repr, takers))} all are"
            unroutable.append(f"run {run_id!r} ran {ran}, and {why}")
    if unroutable:
        gathered = ", ".join(
            f"{aspect.label!r} on {aspect.template_id or 'no template'}" for aspect in campaign.aspects
        )
        raise ValidationFailedError(
            f"which aspect of campaign '{campaign.id}' a run joins is not implied — {'; '.join(unroutable)}. Its "
            f"aspects: {gathered} — nothing was attached",
            remedy="name the aspect the runs join (aspect)",
        )
    return routed


class _Departure(NamedTuple):
    """A run leaving an aspect, and each of its results' stored times that could not be ordered."""

    change: MembershipChange
    unordered: list[str]


def _departure(storage: CampaignStore, run_id: str, scope_id: str, *, at: str) -> _Departure:
    """A run leaving an aspect at ``at``, holding what its look is counted by once it is gone: when its first result was
    scored, and the launch group it was launched in (one read of its result keys, one of the run).

    :param storage: The campaign store.
    :param run_id: The run leaving.
    :param scope_id: The scope it lives in.
    :param at: When it leaves.
    :return: The departure, with the result times that could not be ordered: which result came first is then not
        known, so it records no first result.
    """
    run = storage.load_eval_run(run_id, scope_id)
    scored = (
        [key.scored_at for key in storage.query_eval_result_keys_by_run(run_id, scope_id)] if run is not None else []
    )
    unordered: list[str] = []
    for stamp in scored:
        try:
            aware_instant(stamp, "a result's scored_at")
        except ValueError:
            unordered.append(stamp)
    launch = run.launch_group_id if run is not None else None
    return _Departure(run_departure(run_id, scored, at=at, launch=launch, held_none=run is not None), unordered)


def remove_runs_from_campaign(
    storage: CampaignStore, campaign_id: str, scope_id: str, run_ids: list[str], *, aspect: str | None = None
) -> EvalCampaign:
    """Detach runs from a campaign — the inverse of :func:`add_runs_to_campaign`.

    Detaching removes MEMBERSHIP only; the run document and its results are untouched and stay readable, and the run
    keeps whatever other campaigns it belongs to. Each run leaves the aspect holding it (a run is held by one aspect
    at most, so no aspect need be named); ``aspect``, when named, must be the one that holds every run.

    A requested id that is not attached — or attached to another aspect than the one named — is **refused**, naming
    the ids, all-or-nothing, so a partly-wrong request leaves the campaign exactly as the caller last saw it.

    No control guard: an arm names a VARIANT, so detaching a run cannot invalidate it. Where another member carries
    the same stack the arm is untouched, and where none does the bundle reports the arm as unobserved. An arm declared
    by coordinates whose every run left before any held a result takes the stack of the next run that joins it.

    :param storage: The campaign store.
    :param campaign_id: Campaign to detach from.
    :param scope_id: The scope it lives in.
    :param run_ids: Run ids to remove; every one must currently be attached.
    :param aspect: The aspect holding them, by label, or None for wherever each is held.
    :return: The persisted, updated :class:`~threetears.evals.kernel.campaign.EvalCampaign`.
    :raises NotFoundError: No campaign with that id in the scope.
    :raises ValidationFailedError: The aspect is not the campaign's, or an id is not attached (to it).
    :raises ConflictError: Other writers kept changing the campaign; nothing was detached.
    :raises StorageError: The updated campaign failed to persist.
    """
    # The departures of the attempt that landed: an earlier one's are dropped with it.
    departures: list[_Departure] = []

    def _detached(campaign: EvalCampaign) -> EvalCampaign:
        departures.clear()
        return _without_runs(storage, campaign, run_ids, aspect=aspect, departures=departures)

    campaign = rewrite_campaign(storage, campaign_id, scope_id, _detached).after
    for change, unordered in departures:
        if unordered:
            # The aspect's looks read as the lower bound they are; the operator is told which stored times could not
            # be ordered.
            log.warning(
                "eval.membership_departure run=%s scope=%s left with %d result time(s) that cannot be ordered (%s): "
                "its first result is not recorded, so the aspect's looks are a lower bound",
                change.run_id,
                scope_id,
                len(unordered),
                ", ".join(repr(stamp) for stamp in unordered[:3]),
            )
    log.info("eval.remove_runs_from_campaign campaign=%s detached=%d", campaign_id, len(departures))
    return campaign


def _without_runs(
    storage: CampaignStore,
    campaign: EvalCampaign,
    run_ids: Sequence[str],
    *,
    aspect: str | None,
    departures: list[_Departure],
) -> EvalCampaign:
    """``campaign`` with ``run_ids`` detached, as :func:`remove_runs_from_campaign` says, each departure appended to
    ``departures``.

    :raises ValidationFailedError: As :func:`remove_runs_from_campaign` raises it.
    """
    target = _named_aspect(campaign, aspect)
    held = set(target.run_ids) if target is not None else set(campaign.run_ids)
    if missing := [run_id for run_id in run_ids if run_id not in held]:
        where = (
            f"aspect {target.label!r} of campaign '{campaign.id}'"
            if target is not None
            else f"campaign '{campaign.id}'"
        )
        raise ValidationFailedError(
            f"{where} does not hold run(s) {', '.join(repr(m) for m in missing)} — nothing was detached",
            remedy=f"detach only runs it holds: {', '.join(sorted(held)) or 'it holds none'}",
        )
    removing = set(run_ids)
    # Each departure is recorded with what its look is counted by once the run is gone: its look happened.
    left_at = utc_now_iso()
    aspects = []
    for kept in campaign.aspects:
        leaving = [
            _departure(storage, run_id, campaign.scope_id, at=left_at) for run_id in kept.run_ids if run_id in removing
        ]
        departures.extend(leaving)
        aspects.append(
            kept.model_copy(
                update={
                    "run_ids": [run_id for run_id in kept.run_ids if run_id not in removing],
                    "membership": membership_changed(
                        kept.membership, left=[departure.change for departure in leaving], at=left_at
                    ),
                }
            )
            if leaving
            else kept
        )
    return campaign.model_copy(update={"aspects": aspects})


def set_campaign_control(
    storage: CampaignStore,
    campaign_id: str,
    scope_id: str,
    run_id: str | None,
    *,
    set_by: str,
    profile: HostProfile,
) -> EvalCampaign:
    """Name (or clear) the campaign's control arm, ADDRESSED from a member run.

    The control is a variant key — the resolved contestant stack every other arm is read against — and a key is a
    sha256 nobody types. So the operator points at a member run, and this resolves it: the key the run's
    observations carry, beside its pre-image (the run's lever map and the predicate that digested it), so a read
    under a later predicate re-keys the arm instead of losing it
    (:func:`~threetears.evals.kernel.declaration.resolve_control_arm`). A run with no observation yet can be
    addressed: the key is read from the lever map its launch recorded, as the runner reads it.

    The arm keeps the label a control already named carries, and is labelled ``control`` otherwise; it is the
    campaign's first arm. **The campaign must declare a design on some aspect**: a control is the reference point of
    a comparison, and an exploratory campaign names no arms. **Once, on a campaign with runs**: re-pointing or
    clearing a control already named once a run has joined is refused, as every change to a frozen declaration is.
    Naming the control does not re-date the question: when it was asked is not when its control was addressed.

    :param storage: The campaign store.
    :param campaign_id: Campaign to designate on.
    :param scope_id: The scope the campaign and its runs live in.
    :param run_id: A member run whose variant becomes the control, or None to clear it.
    :param set_by: Who is designating, as the calling surface knows them; logged beside the arm.
    :param profile: The host whose vocabulary this reads.
    :return: The persisted campaign — or the campaign untouched when CLEARING a control on one that names none.
    :raises NotFoundError: No campaign with that id in the scope.
    :raises ConflictError: The campaign holds a run and already names a control (:func:`_refuse_frozen_declaration`);
        or other writers kept changing the campaign, and nothing was written.
    :raises ValidationFailedError: A designation on an exploratory campaign, or ``run_id`` is not a member.
    :raises LeverCoordinateError: The run recorded no lever map, and the host's variant map disagrees with its own
        registry.
    :raises StorageError: The updated campaign failed to persist.
    """
    before, after = rewrite_campaign(
        storage, campaign_id, scope_id, lambda campaign: _recontrolled(storage, campaign, run_id, profile=profile)
    )
    if after is before:
        return before
    log.info(
        "eval.set_campaign_control campaign=%s control=%s was=%s from_run=%s by=%s",
        campaign_id,
        after.control.variant_key if after.control is not None else "(cleared)",
        before.control.variant_key if before.control is not None else "(none)",
        run_id or "(n/a)",
        set_by,
    )
    return after


def _recontrolled(
    storage: CampaignStore, campaign: EvalCampaign, run_id: str | None, *, profile: HostProfile
) -> EvalCampaign | None:
    """``campaign`` with its control named from ``run_id`` or cleared, as :func:`set_campaign_control` says; None when
    clearing a control it does not name.

    :raises ConflictError: The campaign holds a run and already names a control.
    :raises ValidationFailedError: As :func:`set_campaign_control` raises it.
    """
    if run_id is None and not _names_a_control(campaign):
        return None
    if campaign.exploratory:
        raise ValidationFailedError(
            f"campaign '{campaign.id}' declares no design on any aspect, and a control is the reference point of a "
            "comparison, so there is nothing for it to reference yet",
            remedy="declare a design on an aspect with campaign_update, which names the control in the same call "
            "(control_from_run_id)",
        )
    _refuse_frozen_declaration(
        campaign, writes_declaration=False, clears_control=run_id is None, names_control=run_id is not None
    )
    arms = _with_control(storage, campaign, list(campaign.arms), run_id, profile=profile)
    planned = _planned_as_controlled(campaign.planned_arms, arms)
    refuse_arms_one_run_could_match(planned, arms)
    _hold_relative_terms_to_a_control(
        has_control=_a_control_among(arms, planned),
        aspects=campaign.aspects,
        declared=[],
        margins=[f"aspect {aspect.label!r}" for aspect in campaign.aspects if aspect.margin is not None],
        floors=[floor.key for floor in campaign.floors],
    )
    try:
        return edited_core_document(EvalCampaign, campaign, {"arms": arms, "planned_arms": planned})
    except ValidationError as e:
        raise ValidationFailedError(f"invalid control: {e}", remedy=SCHEMA_REMEDY) from e


def _with_control(
    storage: CampaignStore,
    campaign: EvalCampaign,
    arms: Sequence[CampaignArm],
    run_id: str | None,
    *,
    profile: HostProfile,
) -> list[CampaignArm]:
    """``arms`` with the control addressed from a member run first, named now, or with no control.

    When it is named is recorded on the arm (``named_at``): a control named after an aspect's first result was
    chosen once the evidence existed, which the aspect's pages disclose as a criterion set after its readings were
    visible; one named after the arms launched and before a result landed was not.

    :raises ValidationFailedError: The run is not a member of the campaign.
    """
    candidates = [arm for arm in arms if arm.role != "control"]
    if run_id is None:
        return candidates
    if campaign.aspect_of_run(run_id) is None:
        raise ValidationFailedError(
            f"run '{run_id}' is not attached to campaign '{campaign.id}'",
            remedy="add the run to an aspect of the campaign before addressing its variant as the control",
        )
    addressed = _address_arm(storage, campaign.scope_id, run_id, profile=profile)
    label = campaign.control.label if campaign.control is not None else UPGRADED_CONTROL_LABEL
    named = next((arm.short_name for arm in arms if arm.role == "control"), None)
    ahead = {arm.label for arm in campaign.planned_arms}
    if (own := next((a for a in candidates if a.variant_key == addressed.key and a.label in ahead), None)) is not None:
        # The run is one of an arm declared ahead, which becomes the control under its own name.
        label, named = own.label, own.short_name
        candidates = [arm for arm in candidates if arm is not own]
    control = CampaignArm(
        label=label,
        role="control",
        variant_key=addressed.key,
        levers=addressed.levers,
        identity_version=addressed.identity_version,
        named_at=utc_now_iso(),
        short_name=named,
    )
    return [control, *candidates]


def _a_control_among(arms: Sequence[CampaignArm], planned: Sequence[PlannedArm]) -> bool:
    """Whether one of the arms, or of those declared ahead of their runs, is the control."""
    return any(arm.role == "control" for arm in arms) or any(arm.role == "control" for arm in planned)


def _names_a_control(campaign: EvalCampaign) -> bool:
    """Whether the campaign names a control, from a run or ahead of one."""
    return _a_control_among(campaign.arms, campaign.planned_arms)


def _refuse_frozen_declaration(
    campaign: EvalCampaign, *, writes_declaration: bool, clears_control: bool, names_control: bool
) -> None:
    """Refuse a change to what a campaign holding a run declared: it is what those runs were gathered to answer.

    The one rule :func:`update_campaign` and :func:`set_campaign_control` hold a campaign to: with no run in any
    aspect, nothing is frozen. With one, the declaration (question, aspects, floors) is refused in any form, and so is
    a control re-pointed or cleared; a control named for the first time is allowed. ``name`` and ``description`` are
    never asked about here.

    :raises ConflictError: The campaign holds a run and the change does one of the refused things.
    """
    held = campaign.run_ids
    if not held:
        return
    if writes_declaration:
        changed = "its declaration (question, aspects or floors)"
    elif clears_control and _names_a_control(campaign):
        changed = "its control (clearing it)"
    elif names_control and _names_a_control(campaign):
        changed = "its control (re-pointing it; a control is addressed once)"
    else:
        return
    raise ConflictError(
        f"campaign '{campaign.id}' holds {len(held)} run(s), so what it declared is frozen: it is what those runs were "
        f"gathered to answer, and changing {changed} now would make a question asked after the results read as one "
        "asked before them",
        remedy=(
            "create a new campaign with the amended declaration (campaign_create, adopting the aspects it keeps with "
            "aspects_from) and launch into it; name, description and short_names stay editable here"
        ),
    )


def campaign_arms(storage: CampaignStore, campaign: EvalCampaign, *, profile: HostProfile) -> list[CampaignArm]:
    """The campaign's arms as a reader reads them: :func:`campaign_arms_spelled`'s arms, without how each was spelled.

    :param storage: The campaign store.
    :param campaign: The campaign.
    :param profile: The host whose variant map a run assembled without the launch is read through.
    :return: The named arms, the control first, then the derived candidates.
    :raises LeverCoordinateError: A member run recorded no lever map, and the host's variant map disagrees with its
        own registry.
    """
    return campaign_arms_spelled(storage, campaign, profile=profile)[0]


def campaign_arms_spelled(
    storage: CampaignStore, campaign: EvalCampaign, *, profile: HostProfile
) -> tuple[list[CampaignArm], dict[str, ArmSpelling]]:
    """The campaign's arms as a reader reads them: those a person named, then one per other variant its runs carry;
    and how code spelled each derived arm it spelled from several levers, by its variant key.

    A campaign stored before arms existed names its control alone, and a campaign named from a sweep names none, so
    every variant among an aspect's runs that no named arm resolves to is read as a candidate of its own, in aspect
    order then the order its runs first carry it. A derived candidate is labelled by the levers on which the
    campaign's variants differ (:func:`~threetears.evals.analysis.arms.arm_names`), read as words
    (:func:`~threetears.evals.analysis.style.arm_name`: ``careful``, never ``candidate=careful``; several levers each by
    its id read as words, never by its reader name), its digest beside the label where two would read alike, and a
    ``(2)``, ``(3)`` … where a label is still taken. Derived on every read and never stored, so a person naming the arms
    later replaces them whole. An arm spelled from several levers comes with its spelling
    (:class:`~threetears.evals.analysis.campaign_bundle.ArmSpelling`: each lever by id and its level), which the
    campaign bundle carries and a page prints the arm by, each lever by its stored name
    (:func:`~threetears.evals.analysis.style.printed_arm_labels`), so renaming a lever moves no label and no
    fingerprint, and no page reads a label's text back.

    **A derived label is not an identity.** It is read over the variants the runs carry now, so a variant joining
    the campaign can change the levers the variants differ on, and with them every derived label. Whatever names a
    derived arm durably names it by its ``variant_key``: a recorded call (``CampaignCall``) is matched to its arm by
    ``variant_key``, never by ``arm``, which is the label it was read under.

    :param storage: The campaign store.
    :param campaign: The campaign.
    :param profile: The host whose variant map a run assembled without the launch is read through.
    :return: The named arms, the control first, then the derived candidates; and each derived arm's spelling, where
        code spelled it from several levers, by variant key.
    :raises LeverCoordinateError: A member run recorded no lever map, and the host's variant map disagrees with its
        own registry.
    """
    named = list(campaign.arms)
    known = {key for arm in named for key in (arm.variant_key, *resolve_control_arm(arm).variant_keys)}
    derived: dict[str, _AddressedArm] = {}
    members = dict.fromkeys(run_id for aspect in campaign.aspects for run_id in aspect.run_ids)
    loaded = [run for run_id in members if (run := storage.load_eval_run(run_id, campaign.scope_id)) is not None]
    for addressed in _address_runs(storage, campaign.scope_id, loaded, profile=profile):
        if addressed.key not in known and addressed.key not in derived:
            derived[addressed.key] = addressed
    if not derived:
        return named, {}
    entries = [_index_entry(arm) for arm in [*map(_addressed, named), *derived.values()]]
    names = arm_names(entries)
    distinguishing = distinguishing_axes(entries)
    by_key = {entry.variant_key: entry for entry in entries}
    taken = {arm.label for arm in named}
    arms = list(named)
    spellings: dict[str, ArmSpelling] = {}
    for key, addressed in derived.items():
        # The arm's word (`careful`, not `candidate=careful`), an arm spelled by several levers naming each by its id
        # read as words (`prompt style v2, effort low`), never by a reader name: the label is frozen with the evidence
        # and fingerprinted, and a page prints it from its spelling, with the levers' stored names
        # (`printed_arm_labels`).
        word, spelling = _derived_name(by_key[key], distinguishing, names[key])
        label, number, held = word, 2, None
        while label in taken:
            label, number, held = f"{word} ({number})", number + 1, number
        taken.add(label)
        if spelling is not None:
            spellings[key] = spelling.model_copy(update={"taken": held})
        arms.append(
            CampaignArm(
                label=label,
                role="candidate",
                variant_key=key,
                levers=addressed.levers,
                identity_version=addressed.identity_version,
            )
        )
    return arms, spellings


def _derived_name(
    entry: VariantIndexEntry, distinguishing: frozenset[str], name: str
) -> tuple[str, ArmSpelling | None]:
    """A derived arm's word, read from its index entry's levels as data, never from its name's text; and its spelling
    where it is spelled from several levers. The levels are the ones its name is spelled from
    (:func:`~threetears.evals.analysis.arms.naming_levels`, each cut as a name cuts it), the candidate's kind dropped
    where one other lever names it; several levers spell it (each lever by its id read as words), one names it by its
    level (:func:`~threetears.evals.analysis.style.level_arm_name`), so a level holding ``, `` (a prompt) is read
    whole. The digest :func:`~threetears.evals.analysis.arms.arm_names` gave a name two arms would share follows the
    levels. An arm whose levels are unavailable, or that moved no lever, is named as ``name`` says.

    :param entry: The arm's index entry.
    :param distinguishing: The levers the arms differ on (:func:`~threetears.evals.analysis.arms.distinguishing_axes`).
    :param name: Its name as :func:`~threetears.evals.analysis.arms.arm_names` spells it, read only for its digest.
    :return: The word, and the spelling where several levers spell it.
    """
    shown = next(
        (
            digest
            for digest in (short_digest(entry.variant_key), entry.variant_key)
            if name.endswith(f" (arm {digest})")
        ),
        None,
    )
    told = f" (arm {shown})" if shown else ""
    levels = naming_levels(entry, distinguishing) if entry.levels_unavailable is None else []
    if not levels:
        return arm_name(name).label, None
    if len(levels) > 1:
        # The candidate's kind is no name: an arm named by its kind and one other lever is named by that lever.
        others = [level for level in levels if level.axis_id != CANDIDATE_KIND_LEVER]
        levels = others if len(others) == 1 else levels
    if len(levels) == 1:
        return level_arm_name(elide_level(levels[0].display) + told).label, None
    spelling = ArmSpelling(
        levers=[level.axis_id for level in levels],
        levels=[elide_level(level.display) for level in levels],
        digest=shown,
    )
    return spelling.label(), spelling


def _addressed(arm: CampaignArm) -> _AddressedArm:
    """A named arm as its pre-image addresses it."""
    return _AddressedArm(arm.variant_key, arm.levers, arm.identity_version)


def _index_entry(arm: _AddressedArm) -> VariantIndexEntry:
    """The variant index entry an arm is named from: its levers where they digest to its key under this build."""
    if arm.levers is not None and compute_variant_key(arm.levers) == arm.key:
        return VariantIndexEntry(variant_key=arm.key, levers=dict(arm.levers))
    return VariantIndexEntry(
        variant_key=arm.key,
        levers={},
        levels_unavailable="its lever map was not recorded, or was digested by another identity predicate",
    )


def _address_arm(storage: CampaignStore, scope_id: str, run_id: str, *, profile: HostProfile) -> _AddressedArm:
    """The variant key a run's observations carry, with its pre-image, or a refusal naming what is missing.

    **The key and its pre-image are read together, as the run reads them.** The key is the one the
    run's observations were stamped with, under the predicate stamped beside it; the lever map is the
    one the run recorded at launch (or, for a run its host assembled without the launch, the one this
    build derives — kept only where it reproduces the stamped key). Recording the map is what lets a
    read under a later predicate re-key the arm
    (:func:`~threetears.evals.kernel.declaration.resolve_control_arm`); a key alone would match no
    run of its own arm the moment the predicate moved, and nothing could recover it.

    A map that does not reproduce the key under this build's predicate is not recorded: it is not the
    key's pre-image, and re-keying from it would move the arm onto a stack nobody chose. The arm
    is then the bare key, as a typed one is, and says so where it is read. A recorded map stamped under
    ANOTHER predicate is kept, because it is what that predicate digested — holding it to this build's
    arithmetic is the version coupling the map exists to remove.

    :param storage: The campaign store.
    :param scope_id: The campaign's scope, which the run is read in.
    :param run_id: The run to address; the caller holds it to the campaign's membership.
    :param profile: The host whose vocabulary this reads.
    :return: The 64-hex variant key, the lever map it was digested from (None where none reproduces it), and
        the identity version it was computed under.
    :raises ValidationFailedError: The run does not resolve in the campaign's scope.
    :raises LeverCoordinateError: The run recorded no lever map (its host assembled it without the launch),
        and the host's variant map disagrees with its own registry — as assembling a bundle over the
        run would refuse too.
    """
    run = storage.load_eval_run(run_id, scope_id)
    if run is None:
        raise ValidationFailedError(
            f"run '{run_id}' does not exist in scope '{scope_id}' — nothing to resolve a variant from",
            remedy=f"name a run of this scope ({FIND_RUN})",
        )
    (addressed,) = _address_runs(storage, scope_id, [run], profile=profile)
    return addressed


def _address_runs(
    storage: CampaignStore, scope_id: str, runs: Sequence[EvalRun], *, profile: HostProfile
) -> list[_AddressedArm]:
    """Each run's arm as :func:`_address_arm` reads it, in the runs' order: each run's identity, then every run's keys
    in one read, and every run's first result in one read by id.

    :raises LeverCoordinateError: A run recorded no lever map, and the host's variant map disagrees with its own
        registry; the first such run in order is named.
    """
    identities = [resolve_variant_identity(run=run, profile=profile) for run in runs]
    # The key is the first result's (`variant_key_of_run`), so every run's keys are read in one call and each run's
    # first result by id: never a run's results, and every run's first result in one read.
    every = storage.query_eval_result_keys_by_runs([run.id for run in runs], scope_id) if runs else {}
    firsts = [every.get(run.id, [])[:1] for run in runs]
    by_id = {result.id: result for result in read_results(storage, scope_id, [key for keys in firsts for key in keys])}
    addressed: list[_AddressedArm] = []
    for run, identity, keys in zip(runs, identities, firsts, strict=True):
        results = [by_id[key.id] for key in keys if key.id in by_id]
        key = variant_key_of_run(results)
        if key is None:
            # A run launched a moment ago has no observation yet, and a designation made AT launch
            # is the common case, not an edge: the operator picks the control while choosing the
            # arms. Every result such a run writes is stamped by digesting the lever map
            # `resolve_variant_identity` reads — the runner's own read — so the key its observations
            # WILL carry is known now, from the same read, not a second derivation.
            addressed.append(_AddressedArm(identity.variant_key, identity.levers, identity.identity_version))
            continue
        version = results[0].identity_version
        reproduces = identity.variant_key == key
        recorded_under_another = run.variant_levers is not None and version != IDENTITY_VERSION
        addressed.append(_AddressedArm(key, identity.levers if reproduces or recorded_under_another else None, version))
    return addressed


if TYPE_CHECKING:

    def _eval_storage_satisfies_the_port(storage: EvalStorage) -> None:
        """Hold the engine's own store to this consumer's port, so a drifted signature fails typecheck."""
        store: CampaignStore = storage
        del store


__all__ = [
    "CAMPAIGN_SERVER_FIELDS",
    "ArmDefinition",
    "AspectDefinition",
    "AspectSource",
    "CampaignAuthoring",
    "FloorDefinition",
    "CampaignStore",
    "DeclarableAxes",
    "OpenAxisFamily",
    "add_runs_to_campaign",
    "campaign_arms",
    "campaign_arms_spelled",
    "create_campaign",
    "declarable_axes",
    "get_campaign",
    "list_campaigns",
    "remove_runs_from_campaign",
    "set_campaign_control",
    "update_campaign",
]
