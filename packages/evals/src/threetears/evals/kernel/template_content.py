"""What of a template a run of it measures, as one digest, and whether a template was edited in it since a run.

A template is mutable and a run points at it by id, so every reader that takes a stored template for what a run's judge
read asks first whether it still says that: a re-judge, a second judge and a judge repeat, the criterion a judge
profile is keyed by, and a run summary's intent. :func:`template_edited_since` is that question, asked in one place, so
no two of them answer it differently for one run, and :func:`run_template_digest` is the one digest a run is written
with and read by. A take-up of an unfinished run asks more, since it hands candidates a world: it compares the run with
a fresh launch (:mod:`threetears.evals.run.resume`), and asks this question only of a run that froze no digest.

It lives in the kernel because its readers live in two packages that may not import each other: the run package judges
and resumes, and the analysis package summarises.
"""

from __future__ import annotations

from collections.abc import Mapping

from threetears.evals.schema.hashing import canonical_digest
from threetears.evals.schema.models import TEMPLATE_PRESENTATION_FIELDS, EvalRun, EvalTemplate, WorldSeed

#: The fields that say which record a definition is and how it was written, never what it says: left out of every
#: definition digest.
RECORD_FIELDS: frozenset[str] = frozenset(
    {
        "id",
        "doc_type",
        "schema_version",
        "schema_minor",
        "scope_id",
        "created_at",
        "updated_at",
        "revision",
        "seed_digest",
    }
)

#: The fields of a template that cannot change what a run of it measures, each for its reason; every other field —
#: one a later build adds included — is measured content (:func:`measured_template_digest`).
UNMEASURED_TEMPLATE_FIELDS: frozenset[str] = RECORD_FIELDS | {
    # The record's own bookkeeping (:data:`RECORD_FIELDS`): which document it is, its scope, its revision number,
    # what it was seeded from and when it was written. A run names its template by id already.
    # Its name: what an operator finds it by, never shown to a judge, a simulator or a candidate.
    "name",
    # Its description: prose for a reader of the catalogue, read by no judge, simulator or candidate.
    "description",
    # Whether it is archived: curation, deciding only whether a new launch is offered.
    "archived",
    # How a page prints it (`TEMPLATE_PRESENTATION_FIELDS`): read by no judge, simulator or candidate.
    *TEMPLATE_PRESENTATION_FIELDS,
}


def measured_template_digest(template: EvalTemplate) -> str:
    """The digest of what a template says that a run of it measures: every field but
    :data:`UNMEASURED_TEMPLATE_FIELDS`, each left out at its default.

    Named by exclusion, so a field a later build adds is measured content unless it is excluded on purpose: the
    intent every judge call states, the rubric whose descriptions and scoring guides are the judge's prompt, the
    conversation that drives the simulator, the preconditions, the goal checks and their controls, the world seed,
    the tool bounds and the kind spec. A run freezes it at launch (``EvalRun.template_digest``), so a reader of the run
    can tell an edit that changed the measurement from one that did not (:func:`template_edited_since`).

    :param template: The template as a launch grades it.
    :return: A sha256 hex digest.
    """
    declared = set(type(template).model_fields) - UNMEASURED_TEMPLATE_FIELDS
    return canonical_digest(
        {"measured_template": template.model_dump(mode="json", include=declared, exclude_defaults=True)}
    )


def template_as_graded(template: EvalTemplate, refused: Mapping[str, str] | None) -> EvalTemplate:
    """The template a run's cells are graded on: its goal checks less the ones the grammar refused at launch.

    A template stored before a grammar rule can carry a check the rule now refuses, and grading it raises in
    every cell — each then a rig fault, with the check's reason buried in a generic apparatus error and every
    other measure of the cell lost with it. The launch freezes the refused checks on the run
    (:func:`~threetears.evals.schema.models.refused_goal_checks`); the cells grade the rest, and every surface
    counts the refused check as excluded, with its reason.

    :param template: The template as stored.
    :param refused: The run's refused checks, or None when it recorded none.
    :return: ``template`` itself when nothing was refused, else a copy without the refused checks.
    """
    if not refused:
        return template
    return template.model_copy(
        update={"goal_state_checks": [check for check in template.goal_state_checks if check not in refused]}
    )


def run_template_digest(template: EvalTemplate, run: EvalRun) -> str:
    """The digest ``run`` freezes of ``template`` (``EvalRun.template_digest``): its measured content as the run
    grades it, in the world the run froze.

    The one definition every writer of that field and its one reader (:func:`template_edited_since`) share, so a run
    written any way (a launch, a copy of a run onto a copy of its template) reads as unedited against the template it
    was written for. The goal checks the run's launch refused are left out, and the world is the run's own
    (``resolved_world_seed``, ``resolved_ambient_perturbation_turns``), never the template's: a host may fill a
    world's defaults in as it launches, which the stored template never states.

    :param template: The template, as stored or as a launch was handed it.
    :param run: The run, holding the checks its launch refused and the world it froze.
    :return: A sha256 hex digest.
    """
    in_its_world = template_as_graded(template, run.refused_goal_checks).model_copy(
        update={
            "world_seed": WorldSeed(
                namespaces=dict(run.resolved_world_seed),
                ambient_perturbation_turns=list(run.resolved_ambient_perturbation_turns),
            )
        }
    )
    return measured_template_digest(in_its_world)


def template_edited_since(template: EvalTemplate, run: EvalRun) -> bool:
    """Whether ``template`` may no longer say what ``run`` measured: the one rule every reader of the two asks.

    A run that froze its template's measured content at launch (``EvalRun.template_digest``) is compared with it, so
    an archive, a new name or a revision a reset superseded is no edit, whatever moved its ``updated_at``, and a
    changed intent is one, whatever left it. The digest was taken of the template as the run graded it, so the goal
    checks its launch refused are left out here too: one still stored, or removed since, is no edit. The world is
    read off the run and never off the template: the run froze the world it launched in
    (``EvalRun.resolved_world_seed``, ``resolved_ambient_perturbation_turns``), a host may fill that world's defaults
    in as it launches, which the stored template never states, and none of this question's readers hands a
    candidate a world. A take-up, which does, compares the run with a fresh launch instead. A run
    that froze none (stored before the field existed, or assembled without a launch) has only the stamp: its template
    counts as edited once ``updated_at`` is after the run was created, since what an edit then changed cannot be told.

    :param template: The run's template, as stored now.
    :param run: The run.
    :return: True when what the run's judge read cannot be taken from the template.
    """
    if run.template_digest is not None:
        return run.template_digest != run_template_digest(template, run)
    return template.updated_at > run.created_at


__all__ = [
    "RECORD_FIELDS",
    "UNMEASURED_TEMPLATE_FIELDS",
    "measured_template_digest",
    "run_template_digest",
    "template_as_graded",
    "template_edited_since",
]
