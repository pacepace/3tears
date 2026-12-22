"""Authoring the definitions a run is built from: templates, catalog rubric dims and judge configs.

Each operation is a function over :class:`~threetears.evals.kernel.storage.DefinitionStore` and typed
parameters, the shape the curation family set (:mod:`threetears.evals.run.curation`), so a client of
the package can author definitions without a host's service layer, and every surface that reaches
these translates failures the same way (NotFound → 404, Conflict → 409, Validation → 422).

**Every definition lives in one scope, named by the caller.** ``scope_id`` is a keyword argument of
every operation here and a server-owned field of every definition: a value in the authored fields
is ignored like ``id``, because which scope a definition lands in is the surface's to say, not the
document body's.

**The refusals here are the engine's: rules over engine models.** A rubric dim's name carries its
scoring context; a template's preconditions and goal-state checks are ``EvalTemplate`` fields any
world-bearing kind evaluates, so whether a host's world can supply what they name is asked against
the host's profile's registries. What only a host can answer is one of the host's own
:class:`~threetears.evals.kernel.host.TemplateChecks` (``EvalHost.template_checks``), which every path that admits a
template reads from the host it is handed:

* ``require_known_tools_allowed`` — whether each name in ``tools_allowed`` is a tool type the
  host's catalog has;
* ``refuse_undeclared_world_seed`` — whether a ``world_seed`` names only paths the host's world
  can seed, which is the host's walk over its own namespaces;
* ``refuse_undeliverable_template`` — whether the template declares apparatus its candidate kind
  can honour, which is the host's kind capability table.

The fields a kind never acts on are the package's to refuse, not a check's: every path that admits a template reads
the kind's entry in the host's launch registry (``TemplateChecks.kinds``) and refuses through
:func:`refuse_ignored_template_fields`, the launch dispatch's own refusal.

Each check raises :class:`~threetears.evals.kernel.errors.ValidationFailedError` to refuse and
returns ``None`` to admit. None is defaulted: a host with nothing to check passes a function that
checks nothing, which is a decision its code states, and a host supplying no checks at all is
refused by every path that admits a template (``EvalHost.checks_for``).

The world reads go through the host's profile, handed in: a template function that reads both
the store and the world takes the :class:`~threetears.evals.kernel.host.eval_host.EvalHost`, and
the two gates that read the world alone take its profile.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Container, Mapping
from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel, ValidationError

from threetears.evals.kernel.authoring_fields import edited_core_document, reject_unknown_authoring_fields
from threetears.evals.schema.goal_grammar import DSLError, extract_paths
from threetears.evals.kernel.dsl import (
    call_parameter_matches,
    undefined_call_references,
    undefined_fire_references,
    world_prose_matches,
)
from threetears.evals.kernel.claims.derived import claim_derivations, claim_reader_refusal
from threetears.evals.kernel.claims.readings import claim_names_a_measure_holds
from threetears.evals.kernel.errors import ConflictError, NotFoundError, StorageError, ValidationFailedError
from threetears.evals.kernel.host.eval_host import EvalHost, IgnoresTemplateFields, TemplateCaseFields, TemplateChecks
from threetears.evals.kernel.host.kinds import freeze
from threetears.evals.kernel.host.profile import HostProfile
from threetears.evals.kernel.host.world import resolve_preconditions
from threetears.evals.kernel.metrics import list_metrics
from threetears.evals.kernel.template_content import UNMEASURED_TEMPLATE_FIELDS, measured_template_digest
from threetears.evals.schema.models import (
    TEMPLATE_PRESENTATION_FIELDS,
    CatalogRubricDim,
    EvalTemplate,
    JudgeConfig,
    RubricDim,
    RubricDimTombstone,
    JudgeConfigTombstone,
    unit_dim_reading_names,
    utc_now_iso,
)
from threetears.evals.run.check_controls import refuse_non_discriminating_checks
from threetears.evals.run.curation import require_delete_confirmation
from threetears.evals.schema.logs import get_logger
from threetears.evals.kernel.remedies import FIND_JUDGE_CONFIG, FIND_RUBRIC_DIM, FIND_TEMPLATE, SCHEMA_REMEDY

if TYPE_CHECKING:
    from threetears.evals.kernel.storage import DefinitionStore

log = get_logger(__name__)


#: The template fields whose edit alone leaves ``updated_at``: how a page prints a template, and whether it is
#: archived, which changes no content a run read.
_UNSTAMPED_TEMPLATE_FIELDS: frozenset[str] = TEMPLATE_PRESENTATION_FIELDS | {"archived"}

#: Identity/lifecycle fields the template family owns — never taken from caller input.
#:
#: PUBLIC (no leading underscore) because the MCP handlers read these to build their
#: "what changed" summaries, and must read the same set the authoring path enforces rather than
#: a copy of it. They once carried copies, and the two had already diverged by
#: one field — correctly, and only because someone noticed. A private name reached
#: across a package boundary is the other way that goes wrong, so these are declared as
#: what they are: part of what a host's service tells its surfaces.
_TEMPLATE_SERVER_FIELDS: tuple[str, ...] = (
    "id",
    "doc_type",
    "schema_version",
    "schema_minor",
    "created_at",
    "updated_at",
    "scope_id",
    # What the seed and a definition reset record: never an author's to write.
    "revision",
    "seed_digest",
)


def validated_kind_spec(template: EvalTemplate, *, profile: HostProfile) -> BaseModel | None:
    """The template's ``kind_spec`` as its kind's spec model validates it, refused by field.

    Asked where a template is authored and again where it launches: the spec model is the kind's
    code, so a spec valid when it was written can be refused after the model moves, and the launch
    is where that must be found rather than mid-run.

    :param template: The template, whose ``candidate_kind`` names the kind.
    :param profile: The host, whose kind contracts declare each kind's spec model.
    :return: The validated spec, or ``None`` for a kind with no spec model and a template stating nothing.
    :raises ValidationFailedError: The kind's spec model refuses the spec — naming each field and the
        template — or the kind declares no spec and the template states one.
    """
    try:
        return profile.kind_contract(template.candidate_kind).validate_spec(template.kind_spec)
    except ValidationFailedError as refused:
        raise ValidationFailedError(
            f"template {template.name!r}: {refused.message}", refused.details, remedy=refused.remedy
        ) from refused


def refuse_claim_names_a_measure_holds(template: EvalTemplate, *, profile: HostProfile) -> None:
    """Refuse a template whose claim criterion takes a name a described measure holds (#1287).

    A criterion owns its name and every name ``<criterion>_...``, since its readings are judged readings keyed by
    name; the template's own validation holds that against its rubric and its other criteria, and this against the
    host's measures and the engine's core, which only the host knows. Asked where a template is admitted, where an
    update writes its criteria, and again where it launches, since a host's measures may grow after a template is
    written.

    :param template: The template.
    :param profile: The host, whose measure registry is checked.
    :raises ValidationFailedError: A criterion's name, or a name its readings take, is a described measure's.
    """
    if (clash := claim_names_a_measure_holds(template, profile.measures)) is not None:
        raise ValidationFailedError(
            f"template {template.name!r}: {clash}", remedy="rename the claim criterion, or the host's measure"
        )


def refuse_dimension_names_a_measure_holds(template: EvalTemplate, *, profile: HostProfile) -> None:
    """Refuse a template whose rubric or unit dimension takes the name of a measure the host or the engine describes.

    A bar, a reading and a report's figure name a dimension and a measure alike by name, and the name is resolved to
    the measure first (:func:`~threetears.evals.kernel.declaration.resolve_bar_name`), so a bar meant for the judged
    score would be cleared on the host's number with nothing said. A unit dimension takes two names, its own and that
    of its count of units, and both are asked. Asked where a template is admitted, where an update writes its
    dimensions, and again where it launches, since a host's measures may grow after a template is written.

    :param template: The template.
    :param profile: The host, whose measure registry is checked.
    :raises ValidationFailedError: A dimension's name, or a name its readings take, is a described measure's; every one
        is named.
    """
    described = {descriptor.name for descriptor in list_metrics(profile.measures)}
    clashes = [("rubric", dim.name, dim.name) for dim in template.rubric if dim.name in described]
    clashes += [
        ("unit", dim.name, name)
        for dim in template.unit_rubric
        for name in unit_dim_reading_names(dim.name)
        if name in described
    ]
    if clashes:
        raise ValidationFailedError(
            f"template {template.name!r}: "
            + "; ".join(
                f"{kind} dimension {dim!r} reads as {name!r}, and the host describes the measure {name!r}, so a bar on "
                "that name would read the measure in place of the judged score"
                for kind, dim, name in clashes
            ),
            remedy="rename the dimension, or the host's measure",
        )


def refuse_unsound_claim_readers(template: EvalTemplate, *, profile: HostProfile) -> None:
    """Refuse a launch whose host's claim reader for one of the template's criteria fails on a synthetic cell.

    Each reader the template's criteria are read by is run first on three synthetic views
    (:func:`~threetears.evals.kernel.claims.derived.claim_reader_refusal`): a cell with no claim and no session record,
    one with a world claim and a session claim under an empty one, and one whose only listed item was dropped. A reader that raises there, or answers what its
    measures cannot hold, would mark paid cells unread, so it is refused by name before any spend. Readings the host
    derives from criteria the template does not declare are named in the log, since a criterion misnamed alike in a
    measure and its reader would otherwise be admitted and never read.

    :param template: The template about to launch.
    :param profile: The host, whose claim readers are checked.
    :raises ValidationFailedError: A reader for one of the template's criteria fails on a synthetic cell.
    """
    derivations = claim_derivations(profile)
    declared = {criterion.name for criterion in template.claim_criteria}
    refusals = [
        refusal
        for name in sorted(declared & set(derivations))
        if (refusal := claim_reader_refusal(derivations[name])) is not None
    ]
    if refusals:
        raise ValidationFailedError(
            f"template {template.name!r}: " + "; ".join(refusals),
            remedy="fix the claim reader so it reads any cell (no claims, no session record) and answers only its "
            "measures' names and values, then launch again",
        )
    if undeclared := sorted(set(derivations) - declared):
        log.info(
            "template %r launches without the claim criteria %s, which host %r derives readings from; those readings "
            "are not read on its runs",
            template.name,
            ", ".join(map(repr, undeclared)),
            profile.host_id,
        )


def refuse_ignored_template_fields(template: EvalTemplate, launchable: IgnoresTemplateFields) -> None:
    """Refuse a template stating a field its kind never acts on (``LaunchableKind.ignored_template_fields``).

    One refusal, asked wherever a template is admitted (``create_template``, ``update_template``, the boot seed and a
    definition reset, each over the kind's entry in the host's ``TemplateChecks.kinds``) and again at the launch
    dispatch: a field is stated when it holds anything but its default. It reads the registry entry it is handed, never
    the template's kind, which each caller reads once. A host no longer calls it from its own checks.

    :param template: The template, as authored or as stored.
    :param launchable: The registry entry of the kind it declares.
    :raises ValidationFailedError: The template states a field the kind ignores; every one is named.
    """
    if stated := [
        name
        for name in sorted(launchable.ignored_template_fields)
        if getattr(template, name) != EvalTemplate.model_fields[name].get_default(call_default_factory=True)
    ]:
        raise ValidationFailedError(
            f"template {template.id!r} declares a kind that never acts on its "
            + ", ".join(stated)
            + " — it would run as if the template had not stated them",
            remedy="remove them from the template, or run it as a kind that reads them",
        )


def _refuse_fields_its_kind_ignores(template: EvalTemplate, checks: TemplateChecks) -> None:
    """:func:`refuse_ignored_template_fields` over the template's kind in the host's registry, when it carries it."""
    if (launchable := checks.kinds.get(template.candidate_kind)) is not None:
        refuse_ignored_template_fields(template, launchable)


def create_template(
    host: EvalHost,
    definition: dict[str, Any],
    *,
    scope_id: str,
) -> EvalTemplate:
    """Create and persist a template from an authoring definition.

    A name the model does not declare is refused; server-owned identity/lifecycle fields in ``definition`` are ignored —
    a fresh ``id`` and ``created_at`` / ``updated_at`` are always assigned.
    Names are unique within a scope: a second create with an
    existing name raises :class:`ConflictError` rather than silently
    shadowing it (``load_template_by_name`` resolves first-match, so a
    duplicate would be unreachable by name).

    The checks run in a fixed order, so a template failing several meets the same refusal on
    every surface: the kind's spec model, the rubric's names, the host's tool catalog, the world its
    expressions name, whether each goal check is proven to discriminate, the host's seed walk, the
    fields its kind never acts on (:func:`refuse_ignored_template_fields`, over the kind's entry in the host's
    registry), the host's kind capabilities, whether each judged dimension declares its judge as the scope can honour
    (:func:`refuse_undeclared_judges`), then the name's uniqueness. The template is stored with its
    ``kind_spec`` as the spec model resolved it — every field, defaults included.

    :param host: The host: where templates are read and written, the world the template's
        expressions are held to, and its template checks (``template_checks``): its tool
        catalog, its seed walk, its launch registry and its kind capabilities.
    :param definition: Template fields (``name`` + ``intent`` required; the
        rest optional per :class:`~threetears.evals.schema.models.EvalTemplate`).
    :param scope_id: The scope the template lives in.
    :return: The persisted :class:`~threetears.evals.schema.models.EvalTemplate`.
    :raises ValidationFailedError: ``definition`` fails template validation, its
        ``kind_spec`` is refused by the kind's spec model (naming the field),
        its rubric carries a non-namespaced dim name, a dimension takes a described measure's name
        (:func:`refuse_dimension_names_a_measure_holds`), its ``tools_allowed``
        names a tool type the catalog does not have, one of its
        expressions names world state this host cannot supply, a goal check
        carries no control or does not discriminate between its controls
        (:func:`~threetears.evals.run.check_controls.refuse_non_discriminating_checks`), its
        ``world_seed`` names a dimension no run of this host can seed, it states a field its kind
        never acts on (:func:`refuse_ignored_template_fields`, naming each), or
        it declares apparatus its candidate kind cannot honour, or a judged dimension declares no
        judge, or one the scope contradicts (:func:`refuse_undeclared_judges`).
    :raises ConflictError: a template with the same name already exists.
    :raises RefusedInput: The host supplies no template checks.
    """
    reject_unknown_authoring_fields("create_template", definition, EvalTemplate, _TEMPLATE_SERVER_FIELDS)
    clean = {k: v for k, v in definition.items() if k not in _TEMPLATE_SERVER_FIELDS}
    try:
        template = EvalTemplate(**clean, scope_id=scope_id)
    except ValidationError as e:
        raise ValidationFailedError(f"invalid template definition: {e}", remedy=SCHEMA_REMEDY) from e

    template = admit_template(
        template,
        profile=host.profile,
        checks=host.checks_for("create_template"),
        active_judge_config=active_judge_config_in(host.storage, scope_id),
    )

    if host.storage.load_template_by_name(template.name, scope_id) is not None:
        raise ConflictError(
            f"a template named '{template.name}' already exists",
            remedy=f"name the new one something else, or use the existing one ({FIND_TEMPLATE})",
        )

    host.storage.save_template(template)
    return template


def admit_template_case(case: TemplateCaseFields, *, checks: TemplateChecks) -> None:
    """Every refusal a template's own case meets before it is written: the engine's (it is named) and then the host's.

    **The one list of template-case gates.** The definition seed, a definition reset and ``case_rename`` all admit a
    template case through here, so a host's validation of its cases (``refuse_inadmissible_template_case``) is
    asked once, in one place, and no case is written that the host never got to admit.

    :param case: The case: a seed corpus's ``SeedTemplateCase``, or a stored case read as one.
    :param checks: The host's template checks (``EvalHost.template_checks``).
    :return: ``None`` when the case is admitted.
    :raises ValidationFailedError: The case has no name, or the host's check refused it (its reason, as it raised it).
    """
    if not case.name.strip():
        raise ValidationFailedError(
            f"a case of template {case.template!r} has no name, and a report names each case",
            remedy="name the case: a corpus file's name without `.json`, or its own `name`",
        )
    checks.refuse_inadmissible_template_case(case)


def admit_template(
    template: EvalTemplate,
    *,
    profile: HostProfile,
    checks: TemplateChecks,
    active_judge_config: Callable[[str], str | None],
) -> EvalTemplate:
    """Every refusal a template meets before it is first written, in :func:`create_template`'s order.

    **The one list of create-time gates.** :func:`create_template` and the definition seeder
    (:func:`~threetears.evals.run.definition_seed.seed_eval_definitions`) both admit a new template
    through here, so a gate added to authoring reaches a host's seed corpus by construction rather
    than by someone remembering to mirror it. What this does not ask is the store: the name's
    uniqueness is the caller's question, because the two callers answer it differently — authoring
    refuses a taken name, a seed reads it as an occupied slot.

    :param template: The constructed template, in its scope.
    :param profile: The host whose kinds, world, tools and action schemas the template is held to.
    :param checks: The host's template checks (``EvalHost.template_checks``).
    :param active_judge_config: The id of the judge config that would score a dimension, by its name, or ``None``
        when none would: the store's active one for authoring (:func:`active_judge_config_in`), and for a
        seed the corpus's own beside the store's, since a seed writes both.
    :return: The template with its ``kind_spec`` as the kind's spec model resolves it — every field,
        defaults included — which is the shape it is stored in.
    :raises ValidationFailedError: Any refusal :func:`create_template` documents other than the name's.
    """
    template = template.model_copy(update={"kind_spec": freeze(validated_kind_spec(template, profile=profile))})
    checks.require_known_tools_allowed(template.tools_allowed)
    refuse_unsupplied_world(template, profile=profile)
    refuse_non_discriminating_checks(template, profile=profile)
    checks.refuse_undeclared_world_seed(template)
    _refuse_fields_its_kind_ignores(template, checks)
    checks.refuse_undeliverable_template(template)
    refuse_undeclared_judges(template, active_judge_config)
    refuse_claim_names_a_measure_holds(template, profile=profile)
    refuse_dimension_names_a_measure_holds(template, profile=profile)
    return template


def active_judge_config_in(storage: DefinitionStore, scope_id: str) -> Callable[[str], str | None]:
    """The lookup :func:`refuse_undeclared_judges` reads a scope's judge configs through: a dim's active config id.

    :param storage: Where the judge configs are read.
    :param scope_id: The scope the template lives in, and its configs with it.
    :return: A function from a dimension's name to the id of its active judge config, or ``None`` when it has none.
    """

    def active(dim: str) -> str | None:
        config = storage.load_active_judge_config(dim, scope_id)
        return None if config is None else config.id

    return active


def judge_declaration_defects(
    template: EvalTemplate,
    active_judge_config: Callable[[str], str | None],
    *,
    selected: Mapping[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Every judged dimension of ``template`` whose declared judge the scope cannot honour, with the remedy for each.

    The one rule registration (:func:`refuse_undeclared_judges`) and every launch
    (:func:`~threetears.evals.run.launch.build_judge_service`, :func:`~threetears.evals.run.launch.plan_judge`) hold
    a template to, so a template admitted can be refused at launch only because the scope moved under it (its config
    archived, or one authored for a dim declared built-in) and never because the two ask different things. Three
    defects, each a dimension that would otherwise be scored by a judge its author did not name:

    * **undeclared** (``judge`` is None, a dimension stored before the declaration existed): the engine would pick
      the judge, which is the defect this exists to close;
    * **configured, with no config**: the built-in prompt would score it in the config's place;
    * **builtin, with a config active** (or one the launch selected): the config would be silently ignored.

    The two reserved axes are not a rubric's, so they are not asked here: their kind declares them, and a config
    scores one when it is active and the built-in prompt otherwise, as before.

    :param template: The template, in its scope.
    :param active_judge_config: A dimension's active judge config id, or ``None`` (:func:`active_judge_config_in`).
    :param selected: ``{dim: config_id}`` a launch named (``judge_config_ids``), which scores a dim in place of its
        active config; ``None`` at registration, which names none.
    :return: ``(fault, remedy)`` per defective dimension, in rubric order; empty when every dimension is declared as
        the scope can honour.
    """
    chosen = dict(selected or {})
    defects: list[tuple[str, str]] = []
    for dim in (*template.rubric, *template.unit_rubric):
        name = dim.name
        create = f'run.create_judge_config, rubric_dim_id "{name}"'
        if dim.judge is None:
            defects.append(
                (
                    f"rubric dimension {name!r} is judged but declares no judge, so a run would score it with "
                    "whatever judge it found",
                    f'declare it on the dimension: judge: "builtin" for the engine\'s built-in prompt, or judge: '
                    f'"configured" after creating its config ({create})',
                )
            )
            continue
        config_id = chosen.get(name) or active_judge_config(name)
        if dim.judge == "configured" and config_id is None:
            defects.append(
                (
                    f'rubric dimension {name!r} declares judge: "configured", and scope {template.scope_id!r} holds '
                    "no active judge config for it",
                    f'create one ({create}), or declare judge: "builtin"',
                )
            )
        elif dim.judge == "builtin" and config_id is not None:
            how = "was selected for it by this launch" if name in chosen else "is active for it"
            defects.append(
                (
                    f'rubric dimension {name!r} declares judge: "builtin", but judge config {config_id!r} {how}, so '
                    "one of the two is not what was meant",
                    'declare judge: "configured" to be scored by it, or archive it (run.update_judge_config, archived)'
                    + (" (or leave it out of judge_config_ids)" if name in chosen else ""),
                )
            )
    return defects


def refuse_undeclared_judges(
    template: EvalTemplate,
    active_judge_config: Callable[[str], str | None],
    *,
    selected: Mapping[str, str] | None = None,
) -> None:
    """Refuse a template with a judged dimension whose judge is undeclared, or declared as the scope cannot honour.

    **A judged dimension says who judges it** (:attr:`~threetears.evals.schema.models.RubricDim.judge`), wherever
    it is registered apart from its judge: authoring (:func:`create_template`, :func:`update_template` when it
    writes the rubric), a host's seed (:func:`admit_template`), and, as the backstop for a template stored before
    the declaration or a scope that moved since, every launch before any spend. Before it, a dimension with no
    active config was scored by the engine's built-in prompt and a run recorded ``builtin:<sha>`` with nothing
    saying a configured judge had been meant. The quick path declares its own dimensions (a
    :class:`~threetears.evals.quick.judged.Judge` is the built-in judge by construction), so it meets this without a
    field to fill.

    Every defective dimension is named in the one error (:func:`judge_declaration_defects`), so an author fixing a
    seed of fourteen dimensions sees every one that needs a declaration at once.

    :param template: The template, in its scope.
    :param active_judge_config: A dimension's active judge config id, or ``None``.
    :param selected: The configs a launch named per dim, or ``None``.
    :raises ValidationFailedError: A judged dimension declares no judge, declares ``"configured"`` with no config to
        score it, or declares ``"builtin"`` while a config is active (or selected) for it.
    """
    defects = judge_declaration_defects(template, active_judge_config, selected=selected)
    if not defects:
        return
    remedies = list(dict.fromkeys(remedy for _, remedy in defects))
    raise ValidationFailedError(
        f"template {template.name!r}: " + "; ".join(fault for fault, _ in defects),
        remedy="; ".join(remedies),
    )


def _refuse_stale_presumptions(template: EvalTemplate, *, profile: HostProfile) -> None:
    """Refuse a template presuming world state this host's registry no longer declares.

    **Called where a template is USED, not where one is listed**, and the distinction is the
    whole placement. Resolving a removed dimension to nothing would leave a template quietly
    presuming less than it says, which is the defect the world contract exists to catch — but
    a refusal reaching every enumeration is worse than the defect: the catalogue read is how
    an operator finds the offending template, one of its callers seeds definitions at web
    startup, and a listing that stops answering takes the recovery down with the problem. A
    list is a catalogue; a get and a launch are uses.

    :param template: The template about to be used.
    :param profile: The host whose world the presumptions resolve against.
    :raises ValidationFailedError: A precondition names a path no declared dimension covers.
        Translated here rather than left as the resolution's ``ValueError`` — an untranslated
        one reaches an operator as a 500 with no message, which is the opposite of failing
        loudly.
    """
    if not template.preconditions:
        return
    try:
        resolve_preconditions(template, profile.world)
    except ValueError as e:
        raise ValidationFailedError(
            str(e),
            remedy=(
                "rewrite the precondition over a dimension this host's world declares, or move the expression to a "
                "goal check"
            ),
        ) from e


def refuse_unsupplied_world(
    template: EvalTemplate, *, profile: HostProfile, authored: Container[str] | None = None
) -> None:
    """Refuse a template whose expressions name world state this host cannot supply.

    The authoring-time half of the world gate, and the only moment it can be asked at host
    level: a template is written with no subject in hand, so *does THIS subject reach it* is
    unanswerable here and is asked again at run assembly. What IS answerable is whether any
    run of this host could put a subject in the state the template describes.

    **Two questions, not one, because the two halves of a template ask different things.**

    * A **precondition** presumes the world was SET before the subject started, so a declared
      dimension is not enough — one no run can seed is real, disclosed, and still not
      something a scenario may presume it put in place. That is the founding incident: a probe
      written for a state nobody could instantiate, run against whatever the world happened to
      hold, scoring the subject on a situation it was never placed in.
    * A **goal check** reads whatever the world ended up holding, so reading back a dimension
      no run controls is ordinary and correct. Only the vocabulary is checked. Nothing checked
      it before: an unresolvable path evaluates to ``Missing``, comparisons against ``Missing``
      are ``False``, and the typo scores the subject down while reporting as a failed check —
      the same incident in the postcondition half, which is why one registry closes both.

    **A precondition, never an area** (R10). Each defect names the path that could not be
    supplied and, for a precondition, the prose it presumed — because the remedy differs per
    expression and "this template is unevaluable" would have an author abandon a probe another
    precondition could have carried. All defects are reported at once, so an author fixing one
    sees the rest.

    A host that instantiates no world at all refuses no world path here: ``inapplicable`` is not
    ``uncovered``, and a gate over an absent registry that refused every expression would make
    the contract's adoption cost its own refusal. A text comparison over a ``calls()`` parameter
    is the exception, refused unless the action's schema closes the value, because nothing but
    that schema can say a parameter is not text the model wrote.

    **What fires is asked too.** A goal check's ``fired("<dimension>")`` or ``fired_armed("<dimension>")`` must name a
    triggered dimension the host declares, and a seed scheduling ambient perturbation needs a world with a
    ``perturb_ambient`` handle — each is a template asking for a world event no run of this host could
    produce, and a check over one scores False on every trial.

    :param template: The template being written.
    :param profile: The host whose world, tools and action schemas the expressions are held to.
    :param authored: The field names this write AUTHORS, or None to check every field. An update
        merges over the stored shape, so checking unconditionally would make a template
        whose world the registry has since moved uneditable in all its other fields —
        while still refusing to let a bad expression be WRITTEN, which is the point. The
        same authoring-scoped rule ``rubric`` and ``tools_allowed`` carry above.
    :raises ValidationFailedError: An expression names state this host cannot supply, or a goal
        check the language cannot read. The latter is refused here for the reason
        :class:`~threetears.evals.schema.models.Precondition` refuses its own at parse: an
        expression no run can evaluate is an apparatus failure discovered after the
        spend, attributed to whatever the run was doing. Also a ``fired()`` name that is not a
        triggered dimension, or ambient perturbation on a world with no handle for it. Also a goal check that
        string-matches a field the host's world marks as model prose: code checks
        structure, never prose, so that text is a rubric dimension's to judge.
    """
    defects: list[str] = []
    prose_matches: list[str] = []
    undefined: list[str] = []
    unfireable: list[str] = []
    if (authored is None or "world_seed" in authored) and template.world_seed.ambient_perturbation_turns:
        world = profile.world
        if world is None or world.perturb_ambient is None:
            unfireable.append(
                "its world_seed schedules ambient perturbation before turn(s) "
                f"{template.world_seed.ambient_perturbation_turns!r}, and this host's world declares no "
                "perturb_ambient handle to move undeclared state with"
            )
    if authored is None or "preconditions" in authored:
        for precondition in template.preconditions:
            for path in precondition.presumed_paths:
                verdict = profile.presumable(path)
                if verdict.state == "uncovered":
                    defects.append(f"{verdict.reason} (presuming {precondition.presumes!r})")
    if authored is None or "goal_state_checks" in authored:
        for expression in template.goal_state_checks:
            try:
                paths = extract_paths(expression).world
            except DSLError as malformed:
                defects.append(f"goal check {expression!r} does not parse: {malformed}")
                continue
            defects.extend(
                verdict.reason
                for verdict in (profile.addressable(path) for path in paths)
                if verdict.state == "uncovered"
            )
            prose_matches.extend(
                f"goal check {expression!r} matches text over model prose ({match.source})"
                for match in world_prose_matches(expression, profile.world)
            )
            prose_matches.extend(
                f"goal check {expression!r} matches text over a call parameter ({match.source}: {reason})"
                for match, reason in call_parameter_matches(expression, profile.action_parameters)
            )
            undefined.extend(
                f"goal check {expression!r}: {reason}"
                for reason in undefined_call_references(expression, profile.tool_actions, profile.action_parameters)
            )
            unfireable.extend(
                f"goal check {expression!r}: {reason}"
                for reason in undefined_fire_references(expression, profile.world)
            )
    if unfireable:
        raise ValidationFailedError(
            f"template {template.name!r} names world events this host cannot produce: "
            + "; ".join(unfireable)
            + " — a check on a dimension that can never fire scores False on every trial, which reads as the"
            " candidate's failure",
            remedy="name a triggered dimension the host declares, or drop the schedule",
        )
    if undefined:
        raise ValidationFailedError(
            f"template {template.name!r} names calls this host does not define: "
            + "; ".join(undefined)
            + " — a check over a call that cannot happen scores False on every trial, which reads as the"
            " candidate's failure",
            remedy="correct the name to a call the host defines",
        )
    if prose_matches:
        raise ValidationFailedError(
            f"template {template.name!r} checks what a model wrote with a string match: "
            + "; ".join(prose_matches)
            + " — code checks structure, never prose",
            remedy=(
                "judge the text with a rubric dimension instead, test membership in a structured list, or test "
                "whether a parameter is set and its length"
            ),
        )
    if defects:
        raise ValidationFailedError(
            f"template {template.name!r} names world state this host cannot supply: " + "; ".join(defects),
            # One remedy for several causes, so it names the remedies rather than picking one:
            # `presumable` deliberately returns different reasons BECAUSE the remedies differ,
            # and stapling "register the dimension" onto all of them tells an author to
            # register something already registered — which is what a witnessed dimension is.
            remedy=(
                "a path naming no dimension wants the dimension declared or the expression corrected; a dimension "
                "that cannot be presumed wants the scenario rewritten rather than seeded, or the expression moved "
                "to a goal check, which reads what the world ended up holding rather than claiming a run put it there"
            ),
        )


def get_template(host: EvalHost, template_id: str, scope_id: str) -> EvalTemplate:
    """Load a template by id within a scope.

    :param host: The host: where the template is read, and the world its presumptions resolve in.
    :param template_id: The template.
    :param scope_id: The scope it lives in.
    :return: The template.
    :raises NotFoundError: No template with that id in the scope.
    :raises ValidationFailedError: It presumes world state this host no longer declares. An
        update does NOT go through here, deliberately, so a template refused for that
        reason stays editable into a shape that resolves.
    """
    template = host.storage.load_template(template_id, scope_id)
    if template is None:
        raise NotFoundError("template", template_id, remedy=FIND_TEMPLATE)
    _refuse_stale_presumptions(template, profile=host.profile)
    return template


def list_templates(
    storage: DefinitionStore,
    scope_id: str,
    *,
    archived: bool = False,
    required_tool: str | None = None,
    universal: bool | None = None,
) -> list[EvalTemplate]:
    """List templates in a scope.

    ``archived`` defaults to ``False`` (active templates only). ``universal=None`` returns both
    universal (boundary-battery) and subject-scoped templates; set ``True``/``False`` to filter.
    """
    return storage.query_templates(scope_id, archived=archived, required_tool=required_tool, universal=universal)


#: How many stored runs one read of :func:`_run_launched_from` holds at once.
_RUNS_PAGE: Final[int] = 200


def _run_launched_from(host: EvalHost, template: EvalTemplate) -> str | None:
    """The id of a run of ``template``, or None when no stored run names it.

    Read a page at a time, archived runs too, newest first, and stopped at the first found: a scope holds every run of
    every template, and each run carries its host's payload. A run this build cannot read says nothing of which
    template it ran, so it holds no edit back; how many were passed over is logged.
    """
    after: tuple[Any, str] | None = None
    unreadable = 0
    while True:
        page = host.storage.query_eval_runs_page(
            template.scope_id,
            limit=_RUNS_PAGE,
            after=after,
            include_archived=True,
            elide_payload=host.profile.listing_elisions,
        )
        if (found := next((run.id for run in page.runs if run.template_id == template.id), None)) is not None:
            return found
        unreadable += len(page.unreadable)
        after = page.after
        if after is None:
            break
    if unreadable:
        log.warning(
            "template %r in scope %r is edited in place: no run this build can read was launched from it, and %d run(s) "
            "it cannot read (runs_unreadable names them) were not asked",
            template.name,
            template.scope_id,
            unreadable,
        )
    return None


def _judges_declared_apart(existing: EvalTemplate, edited: EvalTemplate) -> EvalTemplate:
    """``edited`` with each dimension's newly declared judge put back as ``existing`` holds it.

    Who scores a dimension is no part of its criterion (each run records the judge that scored it), and a dimension
    stored before judges were declared is launched only once its template declares one, so declaring it is an edit in
    place whatever runs the template has.
    """
    held = {dim.name: dim.judge for dim in (*existing.rubric, *existing.unit_rubric)}

    def as_held(dims: list[RubricDim]) -> list[RubricDim]:
        return [
            dim.model_copy(update={"judge": held[dim.name]}) if dim.judge is not None and dim.name in held else dim
            for dim in dims
        ]

    return edited.model_copy(update={"rubric": as_held(edited.rubric), "unit_rubric": as_held(edited.unit_rubric)})


def _refuse_edit_of_what_runs_measured(
    host: EvalHost, existing: EvalTemplate, edited: EvalTemplate, written: Collection[str]
) -> None:
    """Refuse an update that changes what a template measures once a run was launched from it.

    A run names its template by id, and everything that reads the run later (a re-judge, its summary, a comparison)
    reads the stored template for what the run was asked. So a template a run used keeps its measured content
    (:func:`~threetears.evals.kernel.template_content.measured_template_digest`), and new content is a new record. A
    template no run used may still be edited, and on any template so may its name, its description, its archive flag,
    how a page prints it, and which judge scores a dimension.

    :param host: The host, whose stored runs are asked for one of this template.
    :param existing: The template as stored.
    :param edited: The template as the update would store it.
    :param written: The fields the update writes.
    :raises ConflictError: The update changes measured content and a run was launched from the template.
    """
    if not (asked := sorted(set(written) - UNMEASURED_TEMPLATE_FIELDS)):
        return
    compared = _judges_declared_apart(existing, edited)
    if measured_template_digest(compared) == measured_template_digest(existing):
        return
    if (run_id := _run_launched_from(host, existing)) is None:
        return
    moved = [name for name in asked if getattr(compared, name) != getattr(existing, name)]
    raise ConflictError(
        f"template {existing.name!r} ({existing.id}, revision {existing.revision}) has been run (run {run_id!r}, for "
        f"one), and this update changes what its runs measured ({', '.join(moved)}): edited in place, they would name "
        "content they never ran against",
        remedy="write the change as a new template, which leaves this one as its runs measured it: for a template your "
        "seed corpus carries, change the corpus and reset it (run.reset_definitions), which writes the next revision "
        "and archives this one; for any other, run.create_template under a new name, then archive this one "
        "(run.update_template, archived)",
    )


def update_template(
    host: EvalHost,
    template_id: str,
    scope_id: str,
    fields: dict[str, Any],
) -> EvalTemplate:
    """Apply a partial update to a template and persist it.

    Merges ``fields`` over the existing template, re-validates the merged
    shape, stamps ``updated_at`` (unless the update writes only ``archived`` or how a page prints the template), and
    saves. Server-owned identity/lifecycle
    fields in ``fields`` are ignored.

    **A template a run was launched from keeps what it measures.** An update that changes a field a run of it reads (the
    intent, the rubric, the goal checks, the world seed, the kind spec and every other field
    :func:`~threetears.evals.kernel.template_content.measured_template_digest` covers) is refused once a run names the
    template; new content is a new revision (:func:`~threetears.evals.run.reset_definitions`) or a new template
    (:func:`create_template`). A template no run has used may be edited, and on any template so may its ``name``, its
    ``description``, ``archived``, how a page prints it
    (:data:`~threetears.evals.schema.models.TEMPLATE_PRESENTATION_FIELDS`) and the ``judge`` a dimension declares.

    :param host: The host: where templates are read and written, the world an authored
        expression is held to, and its template checks (``template_checks``): the tool
        catalog asked only when this update writes ``tools_allowed``, the seed walk only when
        it writes ``world_seed``, and its launch registry and kind capabilities over the merged template
        unless the update only sets ``archived``.
    :param template_id: Template to update.
    :param scope_id: The scope it lives in.
    :param fields: Partial field map to overlay onto the existing template.
    :return: The persisted, updated :class:`~threetears.evals.schema.models.EvalTemplate`.
    :raises NotFoundError: No template with that id.
    :raises ConflictError: The update changes what the template measures, and a run was launched from it.
    :raises ValidationFailedError: ``fields`` is empty, the merged shape is
        invalid, an update writing ``kind_spec`` or ``candidate_kind`` leaves a spec the
        kind's spec model refuses, or an authored ``rubric`` / ``tools_allowed`` /
        ``preconditions`` / ``goal_state_checks`` / ``goal_check_controls`` /
        ``world_seed`` fails the authoring guard that field carries — an authored ``rubric``'s
        being that every judged dimension declares its judge as the scope can honour
        (:func:`refuse_undeclared_judges`), or, unless the update only sets ``archived``, the merged template
        states a field its kind never acts on (:func:`refuse_ignored_template_fields`, naming each).
    :raises RefusedInput: The host supplies no template checks.
    """
    checks = host.checks_for("update_template")
    existing = host.storage.load_template(template_id, scope_id)
    if existing is None:
        raise NotFoundError("template", template_id, remedy=FIND_TEMPLATE)
    if not fields:
        raise ValidationFailedError(
            "update_template was given no field to change", remedy="name at least one template field to change"
        )
    reject_unknown_authoring_fields("update_template", fields, EvalTemplate, _TEMPLATE_SERVER_FIELDS)

    changes = {key: value for key, value in fields.items() if key not in _TEMPLATE_SERVER_FIELDS}
    # For a run that froze no digest of its template, `updated_at` decides whether it still reads this template's
    # criteria and intent, and whether it may be rejudged or taken up again, so an edit of how a page prints it alone,
    # or an archive or unarchive (which changes no content), leaves the stamp, and every run, where it was.
    if not changes or not set(changes) <= _UNSTAMPED_TEMPLATE_FIELDS:
        changes["updated_at"] = utc_now_iso()
    try:
        template = edited_core_document(EvalTemplate, existing, changes)
    except ValidationError as e:
        raise ValidationFailedError(f"invalid template update: {e}", remedy=SCHEMA_REMEDY) from e

    # Scoped to the writes that touch it, like the guards below: the spec itself, or the kind whose
    # model reads it. A stored template whose spec the model has since outgrown stays editable in
    # its other fields — and into a spec that validates, through this one — while its launch
    # refuses it.
    if {"kind_spec", "candidate_kind"} & fields.keys():
        template = template.model_copy(
            update={"kind_spec": freeze(validated_kind_spec(template, profile=host.profile))}
        )
    # Once the merged template is in the shape it would be stored in, and before the guards below: an edit no store
    # would take is refused for that, never first for a defect whose repair would be refused in turn.
    _refuse_edit_of_what_runs_measured(host, existing, template, changes.keys())
    # Same authoring-scoped rule, and for the same reason: check the names this
    # update WRITES, so a stored template whose allow-list names a tool type
    # since removed from the catalog stays editable in its other fields.
    if "tools_allowed" in fields:
        checks.require_known_tools_allowed(template.tools_allowed)
    # Same authoring-scoped rule again, one field pair over — checked against the merged
    # template so an update that authors a precondition is resolved as it will be stored,
    # but only for the halves this write actually authors.
    refuse_unsupplied_world(template, profile=host.profile, authored=fields.keys())
    # Scoped the same way, to the writes that touch a check's proof: the checks, their controls,
    # and the seed every control is laid over. A template written past authoring without controls stays editable
    # in its other fields; the first write that authors its checks has to prove them.
    refuse_non_discriminating_checks(template, profile=host.profile, authored=fields.keys())
    # And once more for the world seed, only when this update WRITES it: a stored template
    # whose seed the registry refuses — a shape some stored templates carry — stays editable
    # in its other fields and, through this field, into one that resolves.
    if "world_seed" in fields:
        checks.refuse_undeclared_world_seed(template)
    # Scoped like the world seed, to an update that WRITES the rubric: a stored template whose dimensions predate the
    # judge declaration stays archivable and editable in its other fields (its launch refuses it), and the write that
    # declares its dimensions is the one held to the rule.
    if "rubric" in fields:
        refuse_undeclared_judges(template, active_judge_config_in(host.storage, scope_id))
    # Scoped the same way, to an update that WRITES the criteria: a stored template whose criterion a measure the host
    # added since now shadows stays editable in its other fields, and its launch refuses it.
    if "claim_criteria" in fields:
        refuse_claim_names_a_measure_holds(template, profile=host.profile)
    # And to an update that WRITES a dimension, for the same reason.
    if {"rubric", "unit_rubric"} & fields.keys():
        refuse_dimension_names_a_measure_holds(template, profile=host.profile)
    # Unscoped, unlike its neighbours above, and the asymmetry is the point: those check the
    # names an update WRITES so a stored template stays editable around a name the catalog has
    # since dropped, whereas this one is checked against the MERGED template because the
    # contradiction it catches is between two fields rather than inside one. An update that
    # only sets `candidate_kind='classifier'` contradicts a rubric it does not touch, and an
    # update that only adds a rubric contradicts a kind it does not touch; scoping to the
    # written keys would miss whichever half arrived first. It self-selects on the kind, so
    # this is a no-op for a conversational template.
    #
    # **ARCHIVING is exempt, and without the exemption this guard is a trap.** A single-shot
    # template written past authoring can fail it, and then every update fails —
    # `{"archived": True}` included. There is no delete or archive action beside this path,
    # so a template that cannot be updated cannot be retired either, and the operator's only
    # remaining move is to leave a broken template in the catalogue forever. Retiring
    # something is the one edit that must never depend on it being well formed; the exemption
    # is narrow on purpose — an update whose ONLY field is the archive flag — so it cannot be
    # used to smuggle a contradiction past the guard alongside it.
    #
    # It is symmetric, and that is deliberate rather than overlooked: un-archiving a template
    # the guard would refuse puts it back in the catalogue still broken, and the launch path
    # guards independently (both single-shot launches call this), so what
    # comes back is a template that refuses to RUN rather than one that runs wrong. Refusing
    # the un-archive instead would only move the trap one step, to a template that can be
    # retired and never brought back.
    # The fields a kind never acts on are held to the same rule and the same exemption: against the merged template,
    # since an update writing `candidate_kind` alone makes every field the new kind ignores a stated one.
    if set(fields) != {"archived"}:
        _refuse_fields_its_kind_ignores(template, checks)
        checks.refuse_undeliverable_template(template)

    host.storage.save_template(template)
    return template


#: Identity/lifecycle fields the rubric-dim family owns — never taken from caller input.
_RUBRIC_DIM_SERVER_FIELDS: tuple[str, ...] = (
    "id",
    "doc_type",
    "schema_version",
    "schema_minor",
    "created_at",
    "updated_at",
    "scope_id",
    "seed_digest",
)


def create_rubric_dim(storage: DefinitionStore, definition: dict[str, Any], *, scope_id: str) -> CatalogRubricDim:
    """Create and persist a catalog rubric dim from an authoring definition.

    A name the model does not declare is refused; server-owned identity/lifecycle fields in ``definition`` are ignored —
    a fresh ``id`` and ``created_at`` / ``updated_at`` are always assigned.
    ``key`` is unique among active records within a scope: a second
    create reusing an active key raises :class:`ConflictError` (re-authoring
    archives the old record first; ``load_active_rubric_dim`` resolves the
    latest non-archived record for a key).

    :param storage: Where catalog rubric dims are read and written.
    :param definition: Catalog-dim fields (``key`` + ``dim`` required; the rest
        optional per :class:`~threetears.evals.schema.models.CatalogRubricDim`).
    :param scope_id: The scope the dim lives in.
    :return: The persisted :class:`~threetears.evals.schema.models.CatalogRubricDim`.
    :raises ValidationFailedError: ``definition`` fails catalog-dim validation.
    :raises ConflictError: an active dim with the same ``key`` already exists.
    """
    reject_unknown_authoring_fields("create_rubric_dim", definition, CatalogRubricDim, _RUBRIC_DIM_SERVER_FIELDS)
    clean = {k: v for k, v in definition.items() if k not in _RUBRIC_DIM_SERVER_FIELDS}
    try:
        dim = CatalogRubricDim(**clean, scope_id=scope_id)
    except ValidationError as e:
        raise ValidationFailedError(f"invalid rubric dim definition: {e}", remedy=SCHEMA_REMEDY) from e

    if storage.load_active_rubric_dim(dim.key, scope_id) is not None:
        raise ConflictError(
            f"an active rubric dim with key '{dim.key}' already exists",
            remedy=f"key the new one differently, or update the existing one ({FIND_RUBRIC_DIM})",
        )

    storage.save_rubric_dim(dim)
    return dim


def list_rubric_dims(
    storage: DefinitionStore,
    scope_id: str,
    *,
    axis: str | None = None,
    universal: bool | None = None,
    archived: bool = False,
) -> list[CatalogRubricDim]:
    """List catalog rubric dims in a scope.

    ``archived`` defaults to ``False`` (active dims only). ``axis`` / ``universal`` are optional
    filters forwarded to storage.
    """
    return storage.query_rubric_dims(scope_id, axis=axis, universal=universal, archived=archived)


def update_rubric_dim(storage: DefinitionStore, dim_id: str, scope_id: str, fields: dict[str, Any]) -> CatalogRubricDim:
    """Apply a partial update to a catalog rubric dim and persist it.

    Merges ``fields`` over the existing dim, re-validates the merged shape,
    stamps ``updated_at``, and saves. Server-owned identity/lifecycle fields
    in ``fields`` are ignored.

    :param storage: Where catalog rubric dims are read and written.
    :param dim_id: Catalog dim to update.
    :param scope_id: The scope it lives in.
    :param fields: Partial field map to overlay onto the existing dim.
    :return: The persisted, updated :class:`~threetears.evals.schema.models.CatalogRubricDim`.
    :raises NotFoundError: No rubric dim with that id.
    :raises ValidationFailedError: ``fields`` is empty or the merged shape is invalid.
    """
    existing = storage.load_rubric_dim(dim_id, scope_id)
    if existing is None:
        raise NotFoundError("rubric dim", dim_id, remedy=FIND_RUBRIC_DIM)
    if not fields:
        raise ValidationFailedError(
            "update_rubric_dim was given no field to change", remedy="name at least one rubric dim field to change"
        )
    reject_unknown_authoring_fields("update_rubric_dim", fields, CatalogRubricDim, _RUBRIC_DIM_SERVER_FIELDS)

    changes = {key: value for key, value in fields.items() if key not in _RUBRIC_DIM_SERVER_FIELDS}
    changes["updated_at"] = utc_now_iso()
    try:
        dim = edited_core_document(CatalogRubricDim, existing, changes)
    except ValidationError as e:
        raise ValidationFailedError(f"invalid rubric dim update: {e}", remedy=SCHEMA_REMEDY) from e

    storage.save_rubric_dim(dim)
    return dim


def delete_rubric_dim(storage: DefinitionStore, dim_id: str, scope_id: str, *, confirm: str | None = None) -> None:
    """Delete a catalog rubric dim by id, after an id-echo confirmation, and retire its key from the seed.

    **Gated on an id echo, like every other destructive eval delete** — see
    :func:`threetears.evals.run.curation.require_delete_confirmation`. The gate is
    here so both surfaces (REST ``DELETE /rubric-dims/{dim_id}``
    and MCP ``rubric_dim_delete``) inherit one contract.

    **A delete sticks, seeded dim or not.** Seeding writes any corpus dim whose key no record in the
    scope carries (:func:`~threetears.evals.run.definition_seed.seed_eval_definitions`), so a delete
    alone would hand a seeded dim's key back to the next boot, which would write the dim again —
    while archiving it, the reversible choice, kept it retired. So the delete first writes a
    :class:`~threetears.evals.schema.models.RubricDimTombstone` for the dim's key, and the seeder
    never writes a tombstoned key back. Archive and delete now both retire a seeded dim; what differs
    is that archive keeps the record and can be undone, and delete destroys it. To have a deleted key
    back, author it again (``create_rubric_dim``), which the tombstone does not block.

    **Nothing else goes with it, and nothing is orphaned.** Storage removes
    exactly one dim document (:meth:`~threetears.evals.kernel.storage.EvalStorage.delete_rubric_dim`
    is a single ``delete`` by id), and no stored record points at a catalog
    dim's ``id``: :attr:`~threetears.evals.schema.models.JudgeConfig.rubric_dim_id`
    binds **by name**, ``EvalTemplate.rubric`` embeds name-keyed
    :class:`~threetears.evals.schema.models.RubricDim` value objects rather than
    references, and the catalog's own DECISION lock-in is that it does not
    rebind the judge's name-keying. The catalog is read as a *feed* (the rubric
    proposer's catalog feed, non-archived only), which copies definitions into a draft
    rather than pointing at them.

    What the delete destroys is therefore the record itself: the ``dim.description`` and
    ``dim.scoring_guide`` prose a judge is meant to score against. For a hand-authored dim nothing
    restores it. For a seeded dim the host's corpus still holds the seeded version, but the operator's
    edits to it are gone, and the seed will not write it back. The gate is unconditional because a dim
    nothing has drawn from yet is the freshly authored one least likely to have a second copy.

    :param storage: Where catalog rubric dims are read, deleted and tombstoned.
    :param dim_id: Catalog rubric dim to destroy.
    :param scope_id: The scope it lives in.
    :param confirm: Must echo ``dim_id``; see
        :func:`threetears.evals.run.curation.require_delete_confirmation`.
    :raises NotFoundError: No rubric dim with that id in the scope.
    :raises ValidationFailedError: ``confirm`` does not echo ``dim_id``.
    :raises StorageError: The tombstone or the delete failed to write. A failed tombstone leaves the dim
        in place, so no delete happens that a seed could undo.
    """
    dim = storage.load_rubric_dim(dim_id, scope_id)
    if dim is None:
        raise NotFoundError("rubric dim", dim_id, remedy=FIND_RUBRIC_DIM)
    require_delete_confirmation(
        "rubric dim",
        dim_id,
        confirm,
        # No `cascade`: the delete takes no other definition, and naming a
        # phantom one would misstate the weight of the call.
        alternative=(
            'archive it instead (`rubric_dim_update` with `{"archived": true}`) to drop it from the '
            "proposer's catalog feed without destroying the definition and scoring guide it carries"
        ),
    )
    # The tombstone first: a delete whose tombstone failed would be one the next seed undoes.
    storage.save_rubric_dim_tombstone(RubricDimTombstone(scope_id=scope_id, key=dim.key, deleted_dim_id=dim_id))
    if not storage.delete_rubric_dim(dim_id, scope_id):
        raise StorageError(f"failed to delete rubric dim '{dim_id}'")
    log.warning("eval.delete_rubric_dim dim=%s key=%s", dim_id, dim.key)


#: Identity/lifecycle fields the judge-config family owns — never taken from caller input.
JUDGE_CONFIG_SERVER_FIELDS: tuple[str, ...] = (
    "id",
    "doc_type",
    "schema_version",
    "schema_minor",
    "created_at",
    "scope_id",
    "seed_digest",
)


def create_judge_config(storage: DefinitionStore, definition: dict[str, Any], *, scope_id: str) -> JudgeConfig:
    """Create and persist a judge config from an authoring definition.

    A name the model does not declare is refused; server-owned identity/lifecycle fields in ``definition`` are ignored —
    a fresh ``id`` and ``created_at`` are always assigned. Only one active
    (non-archived) config may exist per ``rubric_dim_id``: a create against
    a dim that already has one raises :class:`ConflictError`, forcing the
    operator through :func:`update_judge_config` (archive-and-recreate) to
    re-author rather than silently shadowing the live config
    (``load_active_judge_config`` resolves the latest non-archived record).

    :param storage: Where judge configs are read and written.
    :param definition: Judge-config fields (``name`` + ``rubric_dim_id`` +
        ``prompt_template`` required; the rest optional per
        :class:`~threetears.evals.schema.models.JudgeConfig`).
    :param scope_id: The scope the config lives in.
    :return: The persisted :class:`~threetears.evals.schema.models.JudgeConfig`.
    :raises ValidationFailedError: ``definition`` fails judge-config validation.
    :raises ConflictError: an active config already exists for that ``rubric_dim_id``.
    """
    reject_unknown_authoring_fields("create_judge_config", definition, JudgeConfig, JUDGE_CONFIG_SERVER_FIELDS)
    clean = {k: v for k, v in definition.items() if k not in JUDGE_CONFIG_SERVER_FIELDS}
    try:
        config = JudgeConfig(**clean, scope_id=scope_id)
    except ValidationError as e:
        raise ValidationFailedError(f"invalid judge config definition: {e}", remedy=SCHEMA_REMEDY) from e

    if storage.load_active_judge_config(config.rubric_dim_id, scope_id) is not None:
        raise ConflictError(
            f"an active judge config already exists for rubric dim '{config.rubric_dim_id}'",
            remedy=f"update the existing one instead ({FIND_JUDGE_CONFIG})",
        )

    storage.save_judge_config(config)
    return config


def list_judge_configs(
    storage: DefinitionStore,
    scope_id: str,
    *,
    rubric_dim_id: str | None = None,
    archived: bool = False,
) -> list[JudgeConfig]:
    """List judge configs in a scope.

    ``archived`` defaults to ``False`` (active configs only). ``rubric_dim_id``
    is an optional filter forwarded to storage.
    """
    return storage.query_judge_configs(
        scope_id,
        rubric_dim_id=rubric_dim_id,
        archived=archived,
    )


def update_judge_config(storage: DefinitionStore, config_id: str, scope_id: str, fields: dict[str, Any]) -> JudgeConfig:
    """Re-author a judge config via archive-and-recreate (immutable versioning).

    :class:`~threetears.evals.schema.models.JudgeConfig` has no ``updated_at`` and is
    immutable-versioned (``load_active_judge_config`` = latest non-archived
    record per ``rubric_dim_id``), so there is no in-place edit. An update
    therefore: (1) builds a NEW version — the existing fields overlaid with
    ``fields`` (server-owned identity/lifecycle fields ignored), with a fresh
    ``id`` and ``created_at`` and ``archived=False``, keeping the same
    ``rubric_dim_id`` — validates it and persists it, then (2) archives the
    existing record (sets ``archived=True`` and saves it, preserving it for
    historical-run interpretation), and returns the new version, which becomes
    the active config for that dim. New before old, so a failed write leaves
    the dim with its old config active rather than with none.

    :param storage: Where judge configs are read and written.
    :param config_id: Judge config to re-author.
    :param scope_id: The scope it lives in; the new version lives there too.
    :param fields: Partial field map to overlay onto the existing config.
    :return: The persisted new-version :class:`~threetears.evals.schema.models.JudgeConfig`.
    :raises NotFoundError: No judge config with that id.
    :raises ValidationFailedError: ``fields`` is empty or the merged shape is invalid.
    :raises StorageError: A write failed; if it was the new version's, nothing changed.
    """
    existing = storage.load_judge_config(config_id, scope_id)
    if existing is None:
        raise NotFoundError("judge config", config_id, remedy=FIND_JUDGE_CONFIG)
    if not fields:
        raise ValidationFailedError(
            "update_judge_config was given no field to change", remedy="name at least one judge config field to change"
        )
    # BEFORE the archive-and-recreate below, which is the whole reason this one matters:
    # a refusal reached after the archive would leave the dim's active config replaced by
    # a new id differing in nothing.
    reject_unknown_authoring_fields("update_judge_config", fields, JudgeConfig, JUDGE_CONFIG_SERVER_FIELDS)

    # Build the new version from the existing fields overlaid with the
    # caller's changes, then drop server-owned identity/lifecycle fields so
    # the new record gets a fresh id/created_at and stays non-archived. Its
    # version and minor are the old record's: it carries every field the old
    # one held, a newer build's among them.
    changes = {key: value for key, value in fields.items() if key not in JUDGE_CONFIG_SERVER_FIELDS}
    changes.update(rubric_dim_id=existing.rubric_dim_id, scope_id=scope_id, archived=False)
    # The seed's record is carried over, so a re-authored seeded config reads as the operator's edit of what was
    # seeded (customized), never as a config with no record (unknown).
    kept = ("schema_version", "schema_minor", "scope_id", "seed_digest")
    reminted = [key for key in JUDGE_CONFIG_SERVER_FIELDS if key not in kept]
    try:
        new_config = edited_core_document(JudgeConfig, existing, changes, drop=reminted)
    except ValidationError as e:
        raise ValidationFailedError(f"invalid judge config update: {e}", remedy=SCHEMA_REMEDY) from e

    # Archive the old record only after the new one is stored, so neither a bad
    # update nor a failed write can leave the dim with no active config.
    storage.save_judge_config(new_config)
    existing.archived = True
    storage.save_judge_config(existing)
    return new_config


def delete_judge_config(storage: DefinitionStore, config_id: str, scope_id: str, *, confirm: str | None = None) -> None:
    """Delete a judge config by id, after an id-echo confirmation.

    **Gated on an id echo, like every other destructive eval delete** — see
    :func:`threetears.evals.run.curation.require_delete_confirmation`. The gate is
    here so both surfaces (REST ``DELETE /judge-configs/{config_id}``
    and MCP ``judge_config_delete``) inherit one contract.

    **Storage cascades to nothing, which is exactly the problem.** It removes
    one document; the pointers at it are left dangling, in two places that
    both read as attribution rather than as a foreign key:

    - :attr:`~threetears.evals.schema.models.EvalResult.judge_config_ids` — every result
      this config scored records its id, and that map is what the per-dim
      judge attribution renders from.
    - :attr:`~threetears.evals.schema.models.EvalRun.judge_config_ids` /
      ``judge_config_provenance`` — the set a run committed to at launch, and
      the set the launch's judge-config selection re-loads by id when an
      A/B control arm is re-run against a *superseded* version. That path
      accepts an archived config deliberately; a deleted one refuses.

    **A delete sticks, seeded config or not.** The seed writes any corpus config whose slot
    (``rubric_dim_id``, ``name``) no record in the scope carries, so the delete first writes a
    :class:`~threetears.evals.schema.models.JudgeConfigTombstone` for the slot, and the seeder never
    writes a tombstoned slot back — the mechanism :func:`delete_rubric_dim` uses. Authoring a config into
    the slot again is the way back; the tombstone does not block it.

    **Not refused outright when in use, and that is a cost judgement, not a
    preference.** A referent count is not computable here: ``judge_config_ids``
    lives on :class:`~threetears.evals.schema.models.EvalResult`, and counting would mean
    a scan of every stored result in the scope with Python-side filtering on a map that
    is not an indexed field — the largest collection in the store, walked on every delete. So the refusal names
    *what kind* of provenance goes rather than how much, and the gate stays
    unconditional the way the other delete gates' do: scaling it to hidden state would make
    the same call refuse or destroy depending on whether anyone had run an
    eval yet.

    :param storage: Where judge configs are read and deleted.
    :param config_id: Judge config to destroy.
    :param scope_id: The scope it lives in.
    :param confirm: Must echo ``config_id``; see
        :func:`threetears.evals.run.curation.require_delete_confirmation`.
    :raises NotFoundError: No judge config with that id in the scope.
    :raises ValidationFailedError: ``confirm`` does not echo ``config_id``.
    :raises StorageError: The tombstone or the delete failed to write. A failed tombstone leaves the config in
        place, so no delete happens that a seed could undo.
    """
    config = storage.load_judge_config(config_id, scope_id)
    if config is None:
        raise NotFoundError("judge config", config_id, remedy=FIND_JUDGE_CONFIG)
    require_delete_confirmation(
        "judge config",
        config_id,
        confirm,
        # A phrase, not a count — see the cost judgement above for why no number
        # is available to put here.
        cascade="and the judge attribution of every stored result and run that names it",
        # `JudgeConfig` has an `archived` field, so the default "archive it
        # instead" is nearly right — but there is no set-archived call for one:
        # `update_judge_config` is the archive path, and it archives this record
        # as a side effect of superseding it. Say that rather than pointing at a
        # verb the surface does not have.
        alternative=(
            "supersede it with `judge_config_update`, which archives this record and leaves it resolvable for the runs it scored"
        ),
    )
    # The tombstone first, as `delete_rubric_dim` writes its own: a delete whose tombstone failed would be one the
    # next seed undoes, writing the seeded config back into the slot the delete emptied.
    storage.save_judge_config_tombstone(
        JudgeConfigTombstone(
            scope_id=scope_id, rubric_dim_id=config.rubric_dim_id, name=config.name, deleted_config_id=config_id
        )
    )
    if not storage.delete_judge_config(config_id, scope_id):
        raise StorageError(f"failed to delete judge config '{config_id}'")
    log.warning("eval.delete_judge_config config=%s", config_id)


__all__ = [
    "JUDGE_CONFIG_SERVER_FIELDS",
    "active_judge_config_in",
    "admit_template",
    "admit_template_case",
    "create_judge_config",
    "create_rubric_dim",
    "create_template",
    "delete_judge_config",
    "delete_rubric_dim",
    "get_template",
    "judge_declaration_defects",
    "list_judge_configs",
    "list_rubric_dims",
    "list_templates",
    "refuse_claim_names_a_measure_holds",
    "refuse_dimension_names_a_measure_holds",
    "refuse_unsound_claim_readers",
    "refuse_undeclared_judges",
    "refuse_unsupplied_world",
    "update_judge_config",
    "update_rubric_dim",
    "update_template",
    "validated_kind_spec",
]
