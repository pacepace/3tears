"""The vocabulary a key's path is matched against: the slots (a fixed word, ids, a statistic, a number), a
family's shape, and the readers every family shares (an arm, an aspect, a reading, a contrast's scale, a criterion,
a task, a stratum).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Literal

from threetears.evals.analysis.caveats import UnkeptPlan, unkept_plan
from threetears.evals.analysis.checks import Looks
from threetears.evals.analysis.errors import UnresolvableReference, UnstatedFigure
from threetears.evals.analysis.report.cost_unit import MoneySet
from threetears.evals.analysis.report.keys.figure import Figure, PERCENTILE_NAMES, Scale, _SCALE_COUNTS
from threetears.evals.analysis.report.number_forms.kinds import Role
from threetears.evals.analysis.report.parts.words import (
    AT_EACH_LOOK,
    CALLS_HELD,
    ONE_LOOK_LEVEL_TEMPLATE,
    ONE_LOOK_PAST_CLAUSE,
    UNPLANNED_LEVEL_TEMPLATE,
    UNPLANNED_UNCOUNTED_CLAUSE,
    UNTIMED_CLAUSE,
    PLAN_LEVEL_TEMPLATE,
    PLAN_PAST_CLAUSE,
    PLAN_SIZED_CLAUSE,
    PLAN_UNCOUNTED_CLAUSE,
)
from threetears.evals.analysis.report.words import stratum_name, stratum_names
from threetears.evals.analysis.report_input import (
    SHARE_UNIT,
    Arm,
    Aspect,
    Contrast,
    ContrastFamily,
    Criterion,
    Judged,
    Measure,
    Reading,
    ReportInput,
    Stratum,
    Task,
)
from threetears.evals.analysis.report_margins import lead_aspect, rate_scale
from threetears.evals.analysis.significance import SeparationTest


# --- the vocabulary a path is matched against -------------------------------------------------------------------


@dataclass(frozen=True)
class _Word:
    """A fixed word in a path: a family keyword or a sub-field, as the path spells it."""

    spelling: str


@dataclass(frozen=True)
class _Ids:
    """A slot an id fills: its name in the grammar, and the ids the input offers given the slots matched before it."""

    name: str
    options: Callable[[ReportInput, tuple[str, ...]], Iterable[str]]


@dataclass(frozen=True)
class _Statistic:
    """A slot a statistic (or a field) from a fixed set fills, and its name in the grammar."""

    options: tuple[str, ...]
    name: str = "<statistic>"


@dataclass(frozen=True)
class _Number:
    """A slot a number the caller chose fills (a hypothetical line), written as digits with an optional sign and
    decimals; its name in the grammar."""

    name: str


_Slot = _Word | _Ids | _Statistic | _Number

#: A number as a path spells one in a :class:`_Number` slot.
_NUMBER_AT = re.compile(r"-?\d+(?:\.\d+)?")


def _number_options(path: str, at: int) -> list[str]:
    """The numbers a path can be read to spell at ``at``: its whole part, and with its decimals where it has them
    (``97.5`` before a dot may be ``97`` then ``5``, or ``97.5``)."""
    match = _NUMBER_AT.match(path, at)
    if match is None:
        return []
    whole, _dot, decimals = match.group(0).partition(".")
    return [whole, match.group(0)] if decimals else [whole]


#: Where a page's tables hold a family's figure, for its ledger (:attr:`Figure.ledger_as`): the measure, its kind and
#: the role, read from the input, the ids the path matched and the figure as resolved (its statistic, its set); None
#: where its set says it.
type _LedgerAs = Callable[[ReportInput, tuple[str, ...], Figure], tuple[str, str, Role] | None]


def _a_percentile_is_a_level(
    _report_input: ReportInput, _values: tuple[str, ...], figure: Figure
) -> tuple[str, str, Role] | None:
    """A percentile of a measure (a turn time's ``p95``) is a level of it, and money's its money, as a table that states
    the measure by its percentiles prints it; every family that reads a measure's statistics reads its percentiles so."""
    if figure.set_of is None or figure.statistic not in PERCENTILE_NAMES:
        return None
    return (*figure.set_of, "money" if figure.scale in _SCALE_COUNTS else "level")


#: The rate a family's figures in points are differences of, with its kind, from the input and the ids its path
#: matched (:attr:`_Family.rate`); None where the input names no measure it holds.
type _RateOf = Callable[[ReportInput, tuple[str, ...]], tuple[str, str] | None]


@dataclass(frozen=True)
class _Family:
    """One path family: its slots in order, what it reads, and how its matched ids and statistic become a figure.

    ``derived`` marks a family whose every figure is computed here; ``derived_statistics`` the statistics of an
    otherwise copied family that are (a slice's ``vs_control``, a floor's ``held_above``). ``example`` is a key on the
    grammar's made-up input, which the grammar renders. ``derived_note`` replaces the grammar's "descriptive, no
    interval" line for a derived family that is not descriptive: one whose figures are read off stated spreads.
    ``scaled_with`` gives the set a family's money is scaled with where its path does not say (the page's cost for a
    cost gap, the measure a contrast is on); ``None`` from it, or no ``scaled_with``, scales a figure with its
    measure's set, or its family's own amounts (:func:`_money_amounts`). ``ledger_as`` says where the page's tables
    hold a figure of the family whose path names no measure they hold it under, or whose statistic names no role they
    hold it in (:attr:`Figure.ledger_as`); every family reads a percentile of its measure as a level of it. ``rate`` is
    the rate a family's figures in points are differences of where its path names no measure (an aspect's pass rate, a
    floor's own rate), whose set they read at; None for a family that names its measure, or reads none.
    """

    slots: tuple[_Slot, ...]
    what: str
    resolve: Callable[[ReportInput, tuple[str, ...], str], Figure]
    derived: bool = False
    derived_statistics: tuple[str, ...] = ()
    example: str = ""
    derived_note: str = ""
    scaled_with: Callable[[ReportInput, tuple[str, ...]], MoneySet | None] | None = None
    ledger_as: _LedgerAs = _a_percentile_is_a_level
    rate: _RateOf | None = None

    def form(self) -> str:
        return ".".join(slot.spelling if isinstance(slot, _Word) else slot.name for slot in self.slots)

    def statistic(self) -> _Statistic | None:
        return next((slot for slot in self.slots if isinstance(slot, _Statistic)), None)


def _refuse(path: str, why: str) -> UnresolvableReference:
    return UnresolvableReference(f"figure key {{{path}}} {why}")


def _unstated(path: str, why: str) -> UnstatedFigure:
    """The refusal for a well-formed key whose figure the input leaves unstated, typed so a listing reads it as absent
    (:class:`~threetears.evals.analysis.errors.UnstatedFigure`)."""
    return UnstatedFigure(f"figure key {{{path}}} {why}")


def _arm(report_input: ReportInput, arm_id: str) -> Arm:
    return next(arm for arm in report_input.arms if arm.id == arm_id)


def _control(report_input: ReportInput) -> Arm | None:
    return next((arm for arm in report_input.arms if arm.role == "control"), None)


def _candidates(report_input: ReportInput, _: tuple[str, ...] = ()) -> list[str]:
    return [arm.id for arm in report_input.arms if arm.role == "challenger"]


def _asked(report_input: ReportInput) -> Aspect | None:
    """The one aspect the campaign asked about: the only aspect marked asked, else the only aspect; None otherwise."""
    asked = [aspect for aspect in report_input.aspects if aspect.asked]
    if len(asked) == 1:
        return asked[0]
    if not asked and len(report_input.aspects) == 1:
        return report_input.aspects[0]
    return None


def _asked_or_refuse(report_input: ReportInput, path: str) -> Aspect:
    aspect = _asked(report_input)
    if aspect is None:
        ids = ", ".join(f"`aspects.{a.id}.`" for a in report_input.aspects) or "none: the input holds no aspect"
        raise _refuse(path, f"reads the one asked aspect, and this input has no single one; name it: {ids}")
    return aspect


def on_lead_aspect(report_input: ReportInput, contrast: Contrast) -> bool:
    """Whether a contrast is read on the lead aspect, the one an arm's overall figures (the by-arm maps) belong to: it
    names that aspect, or none. A contrast on another aspect pairs another aspect's figures, never the overall ones.

    :param report_input: The report input.
    :param contrast: One of its contrasts.
    :return: Whether the contrast pairs the overall figures.
    """
    return contrast.aspect is None or contrast.aspect == lead_aspect(report_input)


def _held_apart(
    path: str, what: str, aspects: Sequence[str | None], qualified: Callable[[str], str]
) -> UnresolvableReference:
    """The refusal of an unqualified key whose figure the input holds more than once: it names the key per aspect.

    :param path: The key refused.
    :param what: What it names, in words.
    :param aspects: The aspect each held copy sits on, None where one names none.
    :param qualified: The qualified key for one aspect.
    """
    named = [f"`{qualified(aspect)}`" for aspect in dict.fromkeys(aspects) if aspect is not None]
    choose = f"name its aspect: {', '.join(named)}" if named else "and no aspect tells them apart"
    return _refuse(path, f"names {what}, which the input holds {len(aspects)} times; {choose}")


def _reading(aspect: Aspect, arm_id: str) -> Reading:
    return next(reading for reading in aspect.readings if reading.arm == arm_id)


def _measure_scale(measure: Measure) -> tuple[Scale, str]:
    unit = measure.unit or ""
    if unit == "pct":
        return "percent", ""
    if unit == SHARE_UNIT:
        return "share", ""
    if unit == "usd":
        return "usd", ""
    if unit == "usd_per_1k":
        return "usd_per_1k", ""
    if unit == "usd_per_1m":
        return "usd_per_1m", ""
    if not unit and measure.grade in ("pass_fail", "class_label"):
        return "share", ""
    return "plain", unit


def _judged_scale(judged: Judged) -> Scale:
    if judged.scale == "pass_fail":
        return rate_scale(stat.mean for stat in judged.per_arm.values())
    return "plain"


def _contrast_scale(report_input: ReportInput, measure: str, kind: str | None) -> tuple[Scale, str]:
    if measure in report_input.measures:
        return _measure_scale(report_input.measures[measure])
    if measure in report_input.judged:
        return _judged_scale(report_input.judged[measure]), ""
    if kind == "trial":
        return "share", ""
    return "plain", ""


def _text(path: str, value: str | None, what: str) -> Figure:
    if value is None or not value.strip():
        raise _unstated(path, f"names {what}, which the input does not state")
    return Figure(path=path, kind="text", value=value)


def _number(
    path: str,
    value: float | None,
    what: str,
    scale: Scale,
    *,
    unit: str = "",
    change: bool = False,
    whole: bool = False,
) -> Figure:
    if value is None:
        raise _unstated(path, f"names {what}, which the input does not state")
    return Figure(path=path, kind="number", value=float(value), scale=scale, unit=unit, change=change, whole=whole)


def _level(path: str, value: float | None, what: str) -> Figure:
    """An interval's confidence level, a share, read in percent as stated (:class:`Figure`'s ``level``)."""
    return replace(_number(path, value, what, "share"), level=True)


def joint_guarantee(alpha: float | None, size: int, *, corrected: bool = True) -> tuple[float, int] | None:
    """What a correcting family's intervals guarantee together, the one computation of it for every page: one minus
    its alpha (a share, ``0.95``) over the family's size, which the written page's keys and headings
    (:func:`joint_level`), the aspect page's headings and the code page's notes and scale lines state. None for a
    family that corrects nothing, one that states no alpha, and one of fewer than two comparisons, which adjusts
    nothing: its interval reads ``95%``, never "adjusted for 1 comparisons".

    :param alpha: The family-wise error rate its comparisons hold at; None for none stated.
    :param size: How many comparisons it corrects together.
    :param corrected: Whether it corrects them at all.
    :return: The joint level and the family's size, or None.
    """
    if alpha is None or not corrected or size < 2:
        return None
    return (1.0 - float(alpha), size)


def plan_unshown(
    looks: Looks | None,
    tests: Iterable[SeparationTest | Literal["direction"]] | None = None,
    *,
    untimed: bool = False,
) -> UnkeptPlan | None:
    """Why the level an aspect's comparisons are read for is not shown to hold over the looks taken, planned or not
    (:func:`~threetears.evals.analysis.caveats.unkept_plan`); None where it is, as for every comparison read once.

    An aspect with no plan whose looks were never recorded (``Looks.taken`` None) keeps its level: how its evidence
    was stored is no sign anyone read it twice, so a page takes no hedge from it. The caveat on looks says, one step
    down, that they were not recorded.

    A quick comparison's yes/no readings hold their level however often they are read (``direction``,
    :func:`~threetears.evals.analysis.stats.direction_bet`), so they owe nothing for the looks: None where every reading is
    one, or where no reading was tested at all, and only the others' tests are asked after where some are.

    :param looks: The aspect's looks (``reading_scope.looks``, or the report input's ``Aspect.looks``); None for none.
    :param tests: The tests the readings whose level is printed use; None for every test the aspect's readings use.
    :param untimed: Whether when some comparison was added is not recorded, on a campaign with no plan of looks
        (``VersionsCounted.untimed``).
    :return: Why the level is not shown, or None.
    """
    read_by = None if tests is None else set(tests)
    owing: set[SeparationTest] | None = None if read_by is None else {test for test in read_by if test != "direction"}
    if owing is not None and not owing:
        return None
    counted = looks is not None and (looks.taken is not None or (looks.planned or 1) > 1)
    if looks is not None and counted and (unkept := unkept_plan(looks, owing)) is not None:
        return unkept
    return (
        UnkeptPlan(looks.planned if looks else None, None, "untimed", tuple(sorted(owing or ()))) if untimed else None
    )


def margin_unshown(looks: Looks | None, *, paid: bool) -> bool:
    """Whether the level a claim of no worse than a margin is read at is not shown to hold over the looks an aspect had.

    The margin an aspect accepts on its pass rate pays for the looks before it, planned or not, as a call of better or worse
    does. A floor is read at one level at every look, which only a plan tightens, as that margin was before it paid: a look
    past the plan, or a second with none, loosens it. Either is loosened by whatever leaves the level of the bounded test
    it is read by not shown (:func:`plan_unshown`).

    :param looks: The aspect's looks; None for none.
    :param paid: Whether the claim pays for its looks (the reading states the level it was read at,
        ``Reading.within_level``).
    :return: Whether a page says that level of each look.
    """
    if looks is None:
        return False
    loosened = not paid and (looks.taken or 0) > (looks.planned or 1)
    return loosened or plan_unshown(looks, ("bounded",)) is not None


def plan_condition(level: str, unkept: UnkeptPlan, readings: Sequence[str], *, held: str = CALLS_HELD) -> str:
    """The sentence a page states in place of a level it cannot show held (:func:`plan_unshown`): the level, the plan it
    is for (or that it is over every look taken, where the design plans no number), and why it is not shown, naming the readings
    behind that, every word from :mod:`~threetears.evals.analysis.report.parts.words`. It never says the level holds
    for a reading.

    :param level: The level as the page prints it (``95% (adjusted for 16 comparisons)``).
    :param unkept: The plan, and why its level is not shown.
    :param readings: What the page calls the readings behind it, at least one.
    :param held: What is held at the level: the calls, unless :data:`~threetears.evals.analysis.report.parts.words.LEADS_HELD`.
    :return: The sentence.
    """
    named = readings[0] if len(readings) == 1 else f"{', '.join(readings[:-1])} and {readings[-1]}"
    several = (unkept.planned or 1) > 1
    clause = {
        "sized": PLAN_SIZED_CLAUSE,
        "past": PLAN_PAST_CLAUSE if several else ONE_LOOK_PAST_CLAUSE,
        "untimed": UNTIMED_CLAUSE,
        "uncounted": UNPLANNED_UNCOUNTED_CLAUSE if unkept.planned is None else PLAN_UNCOUNTED_CLAUSE,
    }[unkept.why]
    if unkept.planned is None:
        template = UNPLANNED_LEVEL_TEMPLATE
    else:
        template = PLAN_LEVEL_TEMPLATE if several else ONE_LOOK_LEVEL_TEMPLATE
    return template.format(
        level=level,
        held=held,
        planned=unkept.planned,
        clause=clause.format(readings=named, taken=f"at least {unkept.taken}" if unkept.at_least else unkept.taken),
    )


def joint_level(family: ContrastFamily | None, looks: Looks | None = None) -> tuple[float, int] | None:
    """What a written page's contrast family's intervals guarantee together (:func:`joint_guarantee`), which a figure
    in the package's words holds (:attr:`Figure.joint`) and every heading states
    (:func:`~threetears.evals.analysis.report.number_forms.intervals.interval_level`). None for no family, one that
    corrects nothing (no correction, or ``none``), every family :func:`joint_guarantee` reads none for, and one not
    shown to hold it over the looks taken (:func:`plan_unshown`, on every test the aspect uses).

    :param family: The contrast family, or None.
    :param looks: The looks of the family's aspect (``Aspect.looks``, :func:`looks_of`); None for none.
    :return: The joint level and the family's size, or None.
    """
    if family is None or plan_unshown(looks) is not None:
        return None
    corrected = (family.correction or "").strip().lower() not in ("", "none")
    return joint_guarantee(family.alpha, family.family_size or 0, corrected=corrected)


def looks_of(report_input: ReportInput, aspect: str | None) -> Looks | None:
    """The looks of the aspect a family or a contrast is read on, as the input carries them; None for none.

    A family naming no aspect corrects the comparisons of every aspect no other family names, and holds only where it
    holds on each: its looks are the first of theirs its level is not shown to hold over (:func:`plan_unshown`), else
    the first any of them carries.

    :param report_input: The report input.
    :param aspect: The aspect's id; None for a family that names none.
    :return: Its looks, or None.
    """
    named = {family.aspect for family in report_input.contrast_families if family.aspect is not None}
    reads = [
        read for read in report_input.aspects if (read.id == aspect if aspect is not None else read.id not in named)
    ]
    # A contrast naming no aspect, beside families that name every one, may be read on any of them.
    held = [read.looks for read in (reads if aspect is not None else reads or report_input.aspects) if read.looks]
    return next((looks for looks in held if plan_unshown(looks) is not None), held[0] if held else None)


def at_each_look(
    report_input: ReportInput, aspect: str | None, figure: Figure, *, margin_paid: bool | None = None
) -> Figure:
    """An interval's level as a key cites it: as it stands where it is shown to hold over the looks the aspect's
    comparisons had, else said of each look (``97.5% at each look``), so no sentence citing it states a level repeated
    reading has spent.

    :param report_input: The report input.
    :param aspect: The aspect the interval is read on; None for a family's that names none.
    :param figure: The level, a number or as the input's text.
    :param margin_paid: On an interval a margin is read on, whether that claim pays for its looks
        (:func:`margin_unshown`); None on any other.
    :return: The figure, said of each look where the level is not shown to hold over them all.
    """
    looks = looks_of(report_input, aspect)
    unshown = plan_unshown(looks) is not None if margin_paid is None else margin_unshown(looks, paid=margin_paid)
    if not unshown:
        return figure
    if figure.kind == "text":
        return replace(figure, value=f"{figure.value}{AT_EACH_LOOK}")
    before, after = figure.said_between
    return replace(figure, said_between=(before, f"{after}{AT_EACH_LOOK}"))


def _end(path: str, interval: tuple[float, float] | None, statistic: str, what: str) -> float:
    """One end of ``interval`` (``low`` or ``high``), refused by name where the input states no interval."""
    if interval is None:
        raise _unstated(path, f"names {what}, which the input does not state")
    return interval[0] if statistic == "low" else interval[1]


def _interval(
    path: str,
    value: tuple[float, float] | None,
    what: str,
    scale: Scale,
    *,
    unit: str = "",
    change: bool = False,
    whole: bool = False,
) -> Figure:
    if value is None:
        raise _unstated(path, f"names {what}, which the input does not state")
    low, high = value
    return Figure(
        path=path, kind="interval", value=(float(low), float(high)), scale=scale, unit=unit, change=change, whole=whole
    )


def _task(report_input: ReportInput, task_id: str) -> Task:
    return next(task for task in report_input.tasks if task.id == task_id)


def _criterion(report_input: ReportInput, criterion_id: str) -> Criterion:
    return next(criterion for criterion in report_input.criteria if criterion.id == criterion_id)


def _stratum(report_input: ReportInput, stratum_id: str, aspect_id: str | None = None) -> Stratum:
    """The stratum of that id (on that aspect, where one is named): the first the input holds.

    :raises KeyError: The input holds no such stratum.
    """
    held = (s for s in _scoped_strata(report_input, aspect_id) if s.id == stratum_id)
    found = next(held, None)
    if found is None:
        on = "" if aspect_id is None else f" on aspect {aspect_id}"
        raise KeyError(f"the input holds no stratum {stratum_id}{on}")
    return found


def _scoped_strata(report_input: ReportInput, aspect_id: str | None) -> list[Stratum]:
    """The strata a key reads from: every one, or, in an aspect's own strata keys, the ones slicing its cases."""
    return [stratum for stratum in report_input.strata if aspect_id is None or stratum.aspect == aspect_id]


def _printed_stratum(report_input: ReportInput, stratum: Stratum) -> str:
    """A stratum's printed name among its own aspect's strata (:func:`~threetears.evals.analysis.report.words.
    stratum_names`), so two of them that would print alike each print as their id. A stratum is read by its id on its
    aspect, and named by its own declared name; another aspect's stratum of the same id is another stratum."""
    held = [other for other in report_input.strata if other.aspect == stratum.aspect]
    declared = {other.id: other.name for other in held}
    declared[stratum.id] = stratum.name
    return stratum_names([other.id for other in held], declared).get(stratum.id) or stratum_name(
        stratum.id, stratum.name
    )


__all__ = [
    "at_each_look",
    "looks_of",
    "joint_guarantee",
    "joint_level",
    "on_lead_aspect",
    "plan_condition",
    "margin_unshown",
    "plan_unshown",
]
