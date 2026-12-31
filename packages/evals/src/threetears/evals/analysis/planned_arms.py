"""Arms declared before any run of them: reading the coordinates a caller gives, and joining each run to its arm.

A control and a margin named before the first result are a planned test; the same two named after it are a choice made
with the readings in view. An arm is a contestant stack, though, and only a launched run has one: a model's name does
not say which prompts and routing the launch resolved. So an arm declared ahead
(:class:`~threetears.evals.kernel.campaign.PlannedArm`) says where it sits on the campaign's axes, and its first run
says what it is:

- **A run joins the arm whose levels it carries**, at its ``replicate``. One that matches no arm is refused, naming the
  arms, unless it is a run of an arm the campaign addressed from a run, which takes its runs as it always has.
- **The first run fixes the stack.** A later run at the same levels with another stack is refused, naming each lever
  that differs, since pooling the two would read two contestants as one.
- **A second set-up is the same stack.** Arms alike but for ``replicate`` share one, whichever's run joins first.
- **A stack nobody read is free again.** Where every run of the arm has left and none held a result when it did, the
  next run fixes the stack anew, so a run launched wrong is taken out and launched right. Once a result was seen it
  stays fixed: choosing the stack again would be a choice made after the readings.

Nothing here reads a store. :mod:`threetears.evals.analysis.campaigns` addresses the runs and writes the campaign, inside
the one conditional write every change of a campaign goes through, so two runs joining at once are each read against
what the other left.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any, NamedTuple

from pydantic import ValidationError

from threetears.evals.analysis.arms import elide_level
from threetears.evals.kernel.campaign import EvalCampaign, PlannedArm
from threetears.evals.kernel.declaration import (
    ArmRole,
    Aspect,
    CampaignArm,
    resolve_control_arm,
)
from threetears.evals.kernel.errors import ValidationFailedError
from threetears.evals.kernel.host.profile import HostProfile
from threetears.evals.kernel.remedies import SCHEMA_REMEDY
from threetears.evals.schema.hashing import canonical_digest
from threetears.evals.schema.models import REPLICATE, refused_replicate
from threetears.evals.schema.values import SweepableValue


class RunStack(NamedTuple):
    """A run as it joins an arm: the stack its observations carry, and which set-up of it the run is.

    :ivar run_id: The run.
    :ivar replicate: Which set-up of its arm it is.
    :ivar variant_key: The stack's key.
    :ivar levers: The lever map the key was digested from; None where nothing recorded reproduces it.
    :ivar identity_version: The predicate the key was computed under.
    """

    run_id: str
    replicate: int
    variant_key: str
    levers: dict[str, SweepableValue] | None
    identity_version: int


def declared_levels(aspects: Sequence[Aspect]) -> dict[str, list[SweepableValue]]:
    """Every axis the campaign's aspects declare, each with its levels, once each, in the order declared: what an arm's
    coordinates name. An arm is one stack in every aspect, so the axes are the campaign's, whichever aspect says them.

    :param aspects: The campaign's aspects.
    :return: Axis id to levels; empty where no aspect declares a design.
    """
    levels: dict[str, list[SweepableValue]] = {}
    for aspect in aspects:
        for axis in aspect.design.axes if aspect.design is not None else ():
            held = levels.setdefault(axis.axis_id, [])
            held += [value for value in axis.values if value.content_hash not in {each.content_hash for each in held}]
    return levels


def arms_example(aspects: Sequence[Aspect]) -> str:
    """Arms declared by coordinates on these aspects' own axes, as a caller sends them: what a refusal shows.

    :param aspects: The campaign's aspects.
    :return: A control at each axis's first level and a candidate at the first axis's last; placeholders with no axis.
    """
    levels = declared_levels(aspects)
    if not levels:
        return (
            '[{label: "current", role: "control", coordinates: {<axis_id>: <one of its levels>}}, '
            '{label: "new", coordinates: {<axis_id>: <another>}}]'
        )
    first = next(iter(levels))
    control = {axis: held[0] for axis, held in levels.items()}
    candidate = {**control, first: levels[first][-1]}
    return (
        f'[{{label: "current", role: "control", coordinates: {_authored(control)}}}, '
        f'{{label: "new", coordinates: {_authored(candidate)}}}]'
    )


def _authored(coordinates: Mapping[str, SweepableValue]) -> str:
    """Coordinates as a caller writes them: ``{"model": "m-1"}``, a level by its display."""
    return "{" + ", ".join(f'"{axis}": "{level.display}"' for axis, level in coordinates.items()) + "}"


def _at(coordinates: Mapping[str, SweepableValue], replicate: int = 1) -> str:
    """Coordinates as a refusal says them: ``model=m-1, replicate=2``."""
    said = [f"{axis}={elide_level(level.display)}" for axis, level in coordinates.items()]
    return ", ".join([*said, *([f"{REPLICATE}={replicate}"] if replicate > 1 else [])])


def planned_arm(
    label: str,
    role: ArmRole,
    coordinates: Mapping[str, Any],
    aspects: Sequence[Aspect],
    *,
    short_name: str | None,
    at: str,
    profile: HostProfile,
) -> PlannedArm:
    """An arm a caller declares by coordinates, read against the axes the campaign's aspects declare.

    :param label: What a reader calls it.
    :param role: Its role.
    :param coordinates: An axis's id to one of its declared levels (its display, its content or its content hash), for
        every axis any aspect declares, and optionally ``replicate``.
    :param aspects: The campaign's aspects.
    :param short_name: What a page prints for it, or None.
    :param at: When it is declared.
    :param profile: The host, whose declarable axes a refused one is answered with.
    :return: The arm, no run having joined it.
    :raises ValidationFailedError: No aspect declares an axis; an axis is named that none declares, or left out; a
        level is not one declared, or is two; ``replicate`` is no set-up; or the arm is a control's second set-up.
    """
    given = dict(coordinates)
    replicate = given.pop(REPLICATE, 1)
    if (problem := refused_replicate(replicate)) is not None:
        raise ValidationFailedError(
            f"arm {label!r}: {problem}", remedy=f"leave {REPLICATE} out for the arm itself, or give 2 for its A/A arm"
        )
    levels = declared_levels(aspects)
    if not levels:
        raise ValidationFailedError(
            f"arm {label!r} is declared by coordinates, which are levels of the axes a design declares, and no aspect "
            "of this campaign declares a design",
            remedy="declare a design on an aspect, or name the arm from its runs (from_run_ids)",
        )
    example = f"for example campaign_arms: {arms_example(aspects)}"
    if undeclared := sorted(set(given) - set(levels)):
        raise ValidationFailedError(
            f"arm {label!r} names {', '.join(map(repr, undeclared))}, which no aspect of this campaign declares as an "
            f"axis; its axes are {', '.join(map(repr, levels))}",
            remedy=(
                f"name a level of each of the campaign's axes, {example}; or declare the lever as an axis of an "
                f"aspect's design first. {profile.sweepables.axis_remedy}"
            ),
        )
    if missing := [axis for axis in levels if axis not in given]:
        raise ValidationFailedError(
            f"arm {label!r} names no level of {', '.join(map(repr, missing))}, so which runs are its own is not said",
            remedy=f"name one level of every axis the campaign's aspects declare, {example}",
        )
    placed = {axis: _level(label, axis, given[axis], held, example) for axis, held in levels.items()}
    try:
        return PlannedArm(
            label=label, role=role, short_name=short_name, coordinates=placed, replicate=replicate, named_at=at
        )
    except ValidationError as e:
        raise ValidationFailedError(f"invalid arm {label!r}: {e}", remedy=SCHEMA_REMEDY) from e


def _level(label: str, axis: str, named: Any, levels: Sequence[SweepableValue], example: str) -> SweepableValue:
    """The declared level of ``axis`` a caller named, without its content: a level is joined on its hash.

    :raises ValidationFailedError: It names no declared level, or more than one.
    """
    content = canonical_digest(named)
    found = [level for level in levels if named in (level.display, level.content_hash) or level.content_hash == content]
    if len(found) != 1:
        raise ValidationFailedError(
            f"arm {label!r} is at {named!r} on axis {axis!r}, which "
            + ("no aspect declares as a level" if not found else "names more than one of its levels")
            + f"; its levels are {', '.join(repr(elide_level(level.display)) for level in levels)}",
            remedy=f"name one of its levels by its display or its content_hash, {example}",
        )
    return found[0].model_copy(update={"raw": None})


def _alike(one: Mapping[str, SweepableValue], other: Mapping[str, SweepableValue]) -> bool:
    """Whether two arms' coordinates could be one run's: they part on no axis both name."""
    return all(one[axis].content_hash == other[axis].content_hash for axis in one.keys() & other.keys())


def _carries(levers: Mapping[str, SweepableValue] | None, coordinates: Mapping[str, SweepableValue]) -> bool:
    """Whether a stack sits at ``coordinates``: it holds each axis at that level."""
    return levers is not None and all(
        axis in levers and levers[axis].content_hash == level.content_hash for axis, level in coordinates.items()
    )


def adopted_planned_arms(planned: Sequence[PlannedArm], sources: Sequence[EvalCampaign]) -> list[PlannedArm]:
    """The arms a create declares by coordinates, then those its sources did, each arm once.

    An arm declared here that a source declared already, by the same label at the same levels, is the source's: naming
    it again re-dates nothing, and keeps the runs that joined it.

    :param planned: The arms this create declares by coordinates.
    :param sources: The campaigns whose aspects it adopts.
    :return: The arms.
    :raises ValidationFailedError: The create names a source's arm by another label or role.
    """
    arms = list(planned)
    for source in sources:
        for adopted in source.planned_arms:
            index = next(
                (
                    index
                    for index, arm in enumerate(arms)
                    if arm.replicate == adopted.replicate and _alike(arm.coordinates, adopted.coordinates)
                ),
                None,
            )
            if index is None:
                arms.append(adopted)
                continue
            same = arms[index]
            if (same.label, same.role) != (adopted.label, adopted.role):
                raise ValidationFailedError(
                    f"arm {same.label!r} ({same.role}) sits at {_at(same.coordinates, same.replicate)}, where campaign "
                    f"{source.id!r}, whose aspects this create adopts, declared its {adopted.role} {adopted.label!r}",
                    remedy=(
                        "give the arm the label and role it has there, or leave it out: an adopted arm is carried; to "
                        "make it the control here, name it from one of its runs (from_run_ids)"
                    ),
                )
            arms[index] = adopted.model_copy(
                update={
                    "short_name": same.short_name or adopted.short_name,
                    "run_ids": list(dict.fromkeys([*adopted.run_ids, *same.run_ids])),
                }
            )
    return arms


def refuse_arms_one_run_could_match(planned: Sequence[PlannedArm], arms: Sequence[CampaignArm]) -> None:
    """Refuse arms declared ahead that a run could not be told between, and a second set-up of an arm nobody named.

    :param planned: The arms declared by coordinates.
    :param arms: The arms the campaign holds a stack for.
    :raises ValidationFailedError: Two arms sit at the same levels and set-up; one sits where an arm addressed from a
        run does; or one is a second set-up with no first.
    """
    of_plan = {arm.label for arm in planned if arm.replicate == 1}
    from_runs = [arm for arm in arms if arm.label not in of_plan]
    for index, arm in enumerate(planned):
        if twin := next(
            (
                other
                for other in planned[:index]
                if other.replicate == arm.replicate and _alike(other.coordinates, arm.coordinates)
            ),
            None,
        ):
            raise ValidationFailedError(
                f"arms {twin.label!r} and {arm.label!r} both sit at {_at(arm.coordinates, arm.replicate)}, so a run "
                "there could be either's",
                remedy=(
                    f"part them on an axis; or, to run one arm twice as an A/A check, give the second {REPLICATE}: 2 "
                    "in its coordinates and launch it with the same"
                ),
            )
        first = [each for each in from_runs if _carries(each.levers, arm.coordinates)]
        if arm.replicate == 1 and first:
            raise ValidationFailedError(
                f"arm {arm.label!r} sits at {_at(arm.coordinates)}, where arm {first[0].label!r}, addressed from its "
                "runs, already is",
                remedy=f"leave {arm.label!r} out: a run of that stack joins {first[0].label!r}",
            )
        if arm.replicate > 1 and not first:
            if not any(other.replicate == 1 and _alike(other.coordinates, arm.coordinates) for other in planned):
                raise ValidationFailedError(
                    f"arm {arm.label!r} is set-up {arm.replicate} of the arm at {_at(arm.coordinates)}, and no arm is "
                    "declared there for it to be read against",
                    remedy=(
                        f"declare the arm itself too, at the same coordinates without {REPLICATE}: "
                        f"{{label: ..., role: ..., coordinates: {_authored(arm.coordinates)}}}"
                    ),
                )


def redeclared_arms(planned: Sequence[PlannedArm], aspects: Sequence[Aspect], *, at: str) -> list[PlannedArm]:
    """The arms declared ahead, kept through a declaration written anew: asked now, with no run yet.

    :param planned: The arms.
    :param aspects: The aspects as the write leaves them.
    :param at: When the declaration is written.
    :return: The arms, dated ``at``.
    :raises ValidationFailedError: An arm no longer names exactly one declared level of each axis.
    """
    levels = declared_levels(aspects)
    for arm in planned:
        stands = set(arm.coordinates) == set(levels) and all(
            level.content_hash in {held.content_hash for held in levels[axis]}
            for axis, level in arm.coordinates.items()
        )
        if not stands:
            raise ValidationFailedError(
                f"arm {arm.label!r} is declared at {_at(arm.coordinates, arm.replicate)}, which are not one level of "
                "each axis the aspects would now declare",
                remedy=f"send the arms with the aspects, for example campaign_arms: {arms_example(aspects)}",
            )
    return [arm.model_copy(update={"named_at": at, "run_ids": []}) for arm in planned]


def join_arm(campaign: EvalCampaign, run: RunStack, *, held: Collection[str], stored: Collection[str]) -> EvalCampaign:
    """``campaign`` with ``run`` joined to the arm it is a run of.

    :param campaign: The campaign, holding the run in one of its aspects.
    :param run: The run as it joins.
    :param held: The other runs the campaign holds, those joined before it in the same write included.
    :param stored: Which of the runs that have joined an arm are still stored: one deleted since may have been read.
    :return: The campaign: the run recorded on the arm declared ahead, and that arm among ``arms`` with its stack;
        unchanged for a run of an arm addressed from a run.
    :raises ValidationFailedError: The run is at no declared arm, or at one whose stack another run fixed.
    """
    of_plan = {arm.label for arm in campaign.planned_arms if arm.replicate == 1}
    from_runs = [arm for arm in campaign.arms if arm.label not in of_plan]
    own = next(
        (
            arm
            for arm in campaign.planned_arms
            if arm.replicate == run.replicate and _carries(run.levers, arm.coordinates)
        ),
        None,
    )
    if (own is None or own.replicate == 1) and any(_is(arm, run) for arm in from_runs):
        return campaign
    if own is None:
        raise _no_arm(campaign, run)
    alike = [arm for arm in campaign.planned_arms if _alike(arm.coordinates, own.coordinates)]
    first = next((arm for arm in alike if arm.replicate == 1), None)
    arms = list(campaign.arms)
    if first is None:
        # A second set-up of an arm addressed from a run, whose stack that run fixed.
        at = [arm for arm in from_runs if _carries(arm.levers, own.coordinates)]
        if not any(_is(arm, run) for arm in at):
            raise _another_stack(own, at[0], run)
    else:
        fixed = next((arm for arm in arms if arm.label == first.label), None)
        if fixed is not None and not _is(fixed, run):
            if _read(campaign, alike, held=held, stored=stored):
                raise _another_stack(own, fixed, run)
            fixed = None
        if fixed is None:
            stack = CampaignArm(
                label=first.label,
                role=first.role,
                short_name=first.short_name,
                variant_key=run.variant_key,
                levers=run.levers,
                identity_version=run.identity_version,
                named_at=first.named_at,
            )
            arms = [*(arm for arm in arms if arm.label != first.label), stack]
    order = {arm.label: index for index, arm in enumerate(campaign.planned_arms)}
    # The control first, then the arms addressed from runs, then those declared ahead in the order declared, so the
    # order runs join in changes nothing a page lists.
    arms.sort(key=lambda arm: (arm.role != "control", order.get(arm.label, -1)))
    planned = [
        arm.model_copy(update={"run_ids": list(dict.fromkeys([*arm.run_ids, run.run_id]))}) if arm is own else arm
        for arm in campaign.planned_arms
    ]
    return campaign.model_copy(update={"arms": arms, "planned_arms": planned})


def _is(arm: CampaignArm, run: RunStack) -> bool:
    """Whether ``run`` carries ``arm``'s stack: one of the keys the arm resolves to under this build."""
    return run.variant_key in {arm.variant_key, *resolve_control_arm(arm).variant_keys}


def _read(
    campaign: EvalCampaign, alike: Sequence[PlannedArm], *, held: Collection[str], stored: Collection[str]
) -> bool:
    """Whether the stack these arms share is still in use, or was ever read: a run of it is held, one held a result
    when it left, or one is no longer stored, so whether it held any is not known."""
    joined = {run_id for arm in alike for run_id in arm.run_ids}
    scored = {
        change.run_id
        for aspect in campaign.aspects
        for change in aspect.membership
        if change.change == "left" and change.first_result_at is not None
    }
    return any(run_id in held or run_id in scored or run_id not in stored for run_id in joined)


def _no_arm(campaign: EvalCampaign, run: RunStack) -> ValidationFailedError:
    """The refusal of a run at no declared arm: what it carries, and where each arm is."""
    axes = dict.fromkeys(axis for arm in campaign.planned_arms for axis in arm.coordinates)
    levers = run.levers
    carries = (
        "whose levers were not recorded"
        if levers is None
        else "at "
        + ", ".join(
            [
                *(f"{axis}={elide_level(levers[axis].display) if axis in levers else '(not set)'}" for axis in axes),
                *([f"{REPLICATE}={run.replicate}"] if run.replicate > 1 else []),
            ]
        )
    )
    declared = "; ".join(f"{arm.label!r} at {_at(arm.coordinates, arm.replicate)}" for arm in campaign.planned_arms)
    others = [
        repr(arm.label)
        for arm in campaign.arms
        if arm.label not in {planned.label for planned in campaign.planned_arms}
    ]
    return ValidationFailedError(
        f"run {run.run_id!r}, {carries}, is a run of no arm campaign {campaign.name!r} declares: {declared}"
        + (f"; and, from its runs, {', '.join(others)}" if others else "")
        + ". Nothing was attached",
        remedy=(
            "launch the arm at its declared levels and add that run (a level is matched by its content, never by its "
            "display); or, to compare this run too, create a campaign that declares an arm at its levels"
        ),
    )


def _another_stack(arm: PlannedArm, fixed: CampaignArm, run: RunStack) -> ValidationFailedError:
    """The refusal of a run whose stack is not the one its arm's first run fixed, naming each lever that differs."""
    theirs, ours = run.levers or {}, fixed.levers or {}
    apart = [
        f"{lever} (this run {_shown(theirs, lever)}, the arm {_shown(ours, lever)})"
        for lever in sorted(theirs.keys() | ours.keys())
        if lever not in theirs or lever not in ours or theirs[lever].content_hash != ours[lever].content_hash
    ]
    return ValidationFailedError(
        f"run {run.run_id!r} is at arm {arm.label!r}'s levels and carries another stack: it differs in "
        f"{', '.join(apart) if apart and ours else 'levers the arm did not record'}. An arm is one stack, which its "
        "first run fixed. Nothing was attached",
        remedy=(
            "launch it again set up as the arm's first run was; or, to compare the two stacks, create a campaign whose "
            "design declares the differing lever as an axis"
        ),
    )


def _shown(levers: Mapping[str, SweepableValue], lever: str) -> str:
    return repr(elide_level(levers[lever].display)) if lever in levers else "sets none"


def awaited_arms_words(campaign: EvalCampaign, measured: Collection[str]) -> str | None:
    """The sentences a page says of the arms declared ahead that no run it holds is a run of, and of the runs it holds
    that are on no declared arm; None where there is neither.

    A run joins its arm when it is added, so one a process of an earlier version added, which knew no arm declared
    ahead, is held on none. It is not the arm that has no run then, so the page says what is so and how to place them.

    :param campaign: The campaign.
    :param measured: The variant keys of the arms its runs measured.
    :return: The sentences.
    """
    if not campaign.planned_arms:
        return None
    awaited = campaign.arms_without_runs
    placed = {key for arm in campaign.arms for key in (arm.variant_key, *resolve_control_arm(arm).variant_keys)}
    stray = not placed.issuperset(measured)
    named = ", ".join(
        f"{arm.label} ({'an A/A arm' if arm.replicate > 1 else 'the control' if arm.role == 'control' else 'a candidate'})"
        for arm in awaited
    )
    them = "them" if len(awaited) > 1 else "it"
    said = []
    if awaited and stray:
        said.append(f"Declared, and no run is on {them} yet: {named}.")
    elif awaited:
        said.append(
            f"Declared, and not measured: {named}. The campaign holds no run of {them}, so nothing on this page is "
            f"about {them}."
        )
    if stray:
        said.append(
            "The campaign holds runs that are on no arm it declares, and this page reads them as arms of their own. Add "
            "them again (campaign_runs_add) to put each on its arm."
        )
    return " ".join(said) or None


__all__ = [
    "RunStack",
    "adopted_planned_arms",
    "arms_example",
    "awaited_arms_words",
    "declared_levels",
    "join_arm",
    "planned_arm",
    "redeclared_arms",
    "refuse_arms_one_run_could_match",
]
