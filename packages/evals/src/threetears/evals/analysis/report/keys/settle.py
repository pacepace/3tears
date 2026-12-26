"""Settling a reading: a candidate's change against its aspect's margin or a floor, two arms apart on an aspect's
pass rate, and the separation families read with an assumed count.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal

from threetears.evals.analysis.bundle.schema import TRIAL_PASS_NAME
from threetears.evals.analysis.report.cost_unit import MoneySet
from threetears.evals.analysis.report.keys.counts import _cell_spellings
from threetears.evals.analysis.report.keys.figure import Figure
from threetears.evals.analysis.report.keys.reads import (
    money_set,
    _MARGIN_LEDGER,
    _a_floor_s_change,
    _a_floor_s_rate,
    _aspect_strata,
    _cell_spelling,
    _costed_candidates,
    _of_the_pass_rate,
    _reading_arms,
    _scale_of,
    _strata,
    _the_pass_rate,
)
from threetears.evals.analysis.report.keys.separation import (
    _COMPARE_FIELDS,
    _COUNT_SOURCES,
    _HYPOTHETICAL_FIELDS,
    _MARGIN_FIELDS,
    _OVERALL,
    _REPEATS_BOUND,
    _SETTLE_COUNT_FIELDS,
    _SETTLE_LINE_FIELDS,
    _SETTLE_PAIR_FIELDS,
    _SPREAD_FIELDS,
    _arms,
    _aspects,
    _compare_figure,
    _criterion_wheres,
    _held_where,
    _separated_keys,
    _settle_criterion_figure,
    _settle_hypothetical_figure,
    _settle_pair_figure,
    _settled,
    _sided_level,
    _spread_figure,
    _stated_level,
    _wheres,
)
from threetears.evals.analysis.report.keys.vocabulary import (
    _Family,
    _Ids,
    _LedgerAs,
    _Number,
    _RateOf,
    _Slot,
    _Statistic,
    _Word,
    _a_percentile_is_a_level,
    _control,
    _criterion,
    _number,
    _reading,
    _refuse,
    _unstated,
)
from threetears.evals.analysis.report_input import (
    Aspect,
    FloorRate,
    FloorRead,
    PairRead,
    Reading,
    ReportInput,
    ScoreboardRow,
    Stat,
)
from threetears.evals.analysis.report_margins import (
    aspect_board,
    aspect_of,
    criterion_figures,
    deciding_rows,
    higher_is_better,
    margin_rerun_level,
    measures_named,
    on_aspect,
    rerun_of,
    trial_share_scale,
)
from threetears.evals.analysis.separation import (
    POWER,
    EveryCaseAlike,
    NoSpread,
    Spread,
    difference_spread,
    reading_cases_to_settle,
    reading_detectable_gap,
    reading_rerun_level,
    row_level,
    shown_gap,
    stat_spread,
    wrong_side_share,
)
from threetears.evals.analysis.significance import look_parts, looks_confidence
from threetears.evals.analysis.stats import INTERVAL_LEVEL


# --- settling a candidate's reading against its aspect's margin, or a floor read on it --------------------------------


def _margined_aspects(report_input: ReportInput, _: tuple[str, ...] = ()) -> list[str]:
    """The aspects some reading is read against a margin on: the reading's own margin, else the aspect's."""
    return [
        aspect.id
        for aspect in report_input.aspects
        if any(_reading_margin(aspect, reading) is not None for reading in aspect.readings)
    ]


def _reading_margin(aspect: Aspect, reading: Reading) -> float | None:
    margin = reading.margin if reading.margin is not None else aspect.margin
    return None if margin is None else float(margin)


def _margined_arms(report_input: ReportInput, prior: tuple[str, ...]) -> list[str]:
    aspect = aspect_of(report_input, prior[-1])
    return [reading.arm for reading in aspect.readings if _reading_margin(aspect, reading) is not None]


#: How a size read on a paired change is found, said once in its basis.
_SHOWN_SIZES = (
    "a size is the cases each arm runs, each as often as today, for the test that calls better or worse (the paired "
    "sign-flip) to call a change as large as today's: about half of such reruns at cases_needed, about four in five at "
    "cases_needed_80. The spread is one case's change, modelled from the trials (the repeats' noise plus how far the "
    "arms disagree about a case), since a few dozen case differences pin a spread poorly"
)

#: Which read a size is for, by whether only a new campaign can make it, said once in its basis.
_SIZED_FOR = {
    False: "it is sized for this campaign's next look, over every row the campaign is decided on, so today's cases are "
    "among it: that many cases in all",
    True: "this campaign has no look left to call anything with, so it is sized for a new campaign decided on as many "
    "rows, with one look declared: that many new cases",
}

#: How a size is found where nothing pairs the two arms, said once in its basis.
_APART_SIZES = (
    "a size is the cases each arm runs, each as often as today, for the strict test as it reads two arms run on "
    "different cases (each arm's rate bounded on its own cases, and the two bounds clear of one another, at the level) "
    "to call a change as large as today's: about half of such reruns at cases_needed, four in five at "
    "cases_needed_80. Nothing states how a case's tries fall, so each case is read as passing or failing outright, "
    "and where its tries disagree a size is more than is needed, never less"
)


@dataclass(frozen=True)
class _Change:
    """A change in a pass rate, in points, and what a rerun of it is sized from: the spread of one case's change where
    the two arms pair case by case, else the rate the change is from, each arm then read on cases of its own.

    :ivar change: The change: a candidate minus the control, or the first of two arms minus the second.
    :ivar level: The level a rerun of it is judged at, as a share.
    :ivar se: Its standard error at today's size, in points; None where no spread is stated.
    :ivar per_case: The spread of one case's change, in points; None where nothing pairs the arms.
    :ivar rate: The rate the change is from, in points; None where the arms pair.
    :ivar run: The cases a run holds for each one the rate is read on: above one for a check only some cases carry.
    :ivar unsized: Why it has no spread to read a size or a wrong-side share from; empty where it has one.
    :ivar also: The other changes the same rerun must settle: a floor on every pass rate holds only when each does.
    :ivar test: The test that reads the rerun where the arms pair: the sign-flip for better or worse, the bounded test
        against a line.
    """

    change: float
    level: float
    se: float | None = None
    per_case: float | None = None
    rate: float | None = None
    run: float = 1.0
    unsized: str = ""
    also: tuple[_Change, ...] = ()
    test: Literal["bounded", "sign_flip"] = "bounded"

    def turned(self) -> _Change:
        """The change read the other way round, the second arm minus the first: the same two rates, so one size."""
        return replace(self, change=-self.change, rate=None if self.rate is None else self.rate + self.change)

    def size(self, path: str, line: float, *, sided: Literal[1, 2], power: float) -> float:
        """The cases each arm runs for the test that reads the rerun to call the change against ``line``
        (:func:`~threetears.evals.analysis.separation.reading_cases_to_settle`), refused with why where it has none:
        the most any of the changes the rerun must settle needs, as a page's own projection counts them.
        The sizes of one change are at the one level its rerun is judged at, so a one-sided size is the smaller: no
        page reads a claim on it, and it is kept for a document that cites it."""

        def needed(one: _Change) -> tuple[int, bool]:
            """The cases one change needs in all, and whether they are only the fewest that could settle it."""
            try:
                read_on, least = (
                    reading_cases_to_settle(
                        one.per_case,
                        one.change,
                        line,
                        one.level,
                        sided=sided,
                        power=power,
                        rate=one.rate,
                        test=one.test,
                    ),
                    False,
                )
            except EveryCaseAlike as alike:
                read_on, least = alike.fewest, True
            return math.ceil(read_on * one.run - 1e-9), least

        def sized() -> int:
            most, least = max(needed(one) for one in (self, *self.also))
            if least:
                raise EveryCaseAlike(most)
            return most

        return _settled(path, sized)


def _planned_looks(aspect: Aspect) -> int | None:
    """The looks an aspect's design declares; None where it declares none."""
    return None if aspect.looks is None else aspect.looks.planned


def _own_rate(report_input: ReportInput, aspect_id: str, arm_id: str, path: str) -> Spread:
    """One arm's pass rate on an aspect with its own spread, as a share: its scoreboard's trials passed over usable,
    read on its distinct cases where it states them."""
    row = _passing_board(report_input, aspect_id).get(arm_id)
    if row is None:
        raise _unstated(path, f"reads {arm_id}'s pass rate on {aspect_id}, which its scoreboard does not state")
    try:
        return stat_spread(
            float(row.passed or 0) / float(row.usable or 1),
            n=float(row.usable or 0),
            rate="share",
            cases=None if row.cases is None else float(row.cases),
        )
    except NoSpread as none:
        raise _unstated(path, f"reads {arm_id}'s pass rate on {aspect_id}, which has no spread: {none}") from none


def _apart(
    report_input: ReportInput, aspect_id: str, arms: tuple[str, str], path: str, *, change: float | None, level: float
) -> _Change:
    """The change between two arms nothing pairs case by case, the first minus the second: ``change`` as a reading
    states it, else their pass rates' difference; its standard error the two arms' own, combined as if they ran
    different cases, and its rerun sized from the second's rate."""
    first, second = (_own_rate(report_input, aspect_id, arm, path) for arm in arms)
    return _Change(
        change=100 * (first.mean - second.mean) if change is None else change,
        level=level,
        se=100 * math.hypot(first.se, second.se),
        rate=100 * second.mean,
    )


def _case_by_case(held: Reading | PairRead, level: float) -> _Change:
    """The change a reading of two arms states case by case, sized from the spread of one case's change it states, over
    the cases both arms ran (:func:`~threetears.evals.analysis.separation.difference_spread`). One that states no such
    spread keeps its change and its level, and reads no size."""
    spread = None if held.precision is None else held.precision.case_spread
    cases = held.rests_on()
    try:
        read = difference_spread(
            float(held.change),
            None if spread is None else float(spread),
            level,
            () if cases is None else (float(cases),),
        )
    except NoSpread as none:
        return _Change(float(held.change), level, unsized=str(none))
    return _Change(read.mean, level, se=read.se, per_case=read.per_case)


def _reading_change(report_input: ReportInput, aspect: Aspect, reading: Reading, level: float, path: str) -> _Change:
    """A candidate's change from the control as its reading states it, its rerun judged at ``level``: read case by case,
    or, where the reading says the two arms share too few cases to pair, each arm on its own cases."""
    control = _control(report_input)
    if reading.paired_cases == 0 and control is not None:
        arms = (reading.arm, control.id)
        return _apart(report_input, aspect.id, arms, path, change=float(reading.change), level=level)
    return _case_by_case(reading, level)


def _case_cost(report_input: ReportInput, aspect_id: str, arms: Sequence[str], path: str) -> float:
    """What one more case costs over ``arms`` on an aspect, each run as often as today: each arm's measured spend on
    its trials there (every role's, the judging with the rest) over the cases it ran."""
    board = aspect_board(report_input, aspect_id)
    total = 0.0
    for arm in arms:
        row = board.get(arm)
        if row is None or row.test_cost_usd is None or not row.cases:
            raise _unstated(
                path, f"prices a rerun by what {arm}'s trials on {aspect_id} cost over its cases, which are not stated"
            )
        pricing = row.pricing
        if pricing is not None and pricing.calls is not None and (pricing.priced_calls or 0) < pricing.calls:
            raise _unstated(
                path,
                f"prices a rerun by what {arm}'s trials on {aspect_id} cost, and only some of its calls were priced",
            )
        total += float(row.test_cost_usd) / float(row.cases)
    return total


def _rerun_cost(report_input: ReportInput, aspect_id: str, arms: Sequence[str], cases: float, path: str) -> Figure:
    """What a rerun of ``cases`` cases on each of ``arms`` costs, in dollars: a total, as a run's test cost is."""
    cost = cases * _case_cost(report_input, aspect_id, arms, path)
    return replace(_number(path, cost, "what the rerun costs", "usd"), total=True)


def _cases_today(report_input: ReportInput, aspect_id: str, arms: Sequence[str], path: str) -> Figure:
    """The cases the change between ``arms`` rests on today, each arm: those both ran, where a reading compares them
    case by case, else the fewer of the two arms' own."""
    between = _read_between(report_input, aspect_id, arms[0], arms[1]) if len(arms) == 2 else None
    rests_on = None if between is None else between.held.rests_on()
    if rests_on is None:
        board = aspect_board(report_input, aspect_id)
        cases = [board[arm].cases for arm in arms if arm in board]
        if len(cases) != len(arms) or any(count is None for count in cases):
            raise _unstated(
                path, f"names the cases each arm ran on {aspect_id} today, which its scoreboard does not state"
            )
        rests_on = min(count for count in cases if count is not None)
    return _number(path, rests_on, "the cases each arm ran today", "count")


#: What a margin's or floor's settle reads beside what a line's does: today's cases, and what each size costs.
_READING_FIELDS = (
    *_MARGIN_FIELDS,
    "cases",
    "cost_needed",
    "cost_needed_80",
    "cost_needed_two_sided",
    "cost_needed_two_sided_80",
)


def _change_arms(report_input: ReportInput, arm_id: str) -> tuple[str, ...]:
    """The arms a candidate's change from the control runs: the control and the candidate."""
    control = _control(report_input)
    return (arm_id,) if control is None else (control.id, arm_id)


#: Why a size is refused where only trials that were not read hold a change open.
_RECORD_THE_CHECKS = (
    "names what a rerun needs, and more cases would not settle it: only the trials not read on every check hold it "
    "open. Record the checks, or fix what made those trials fail, then run again"
)
#: The same where nothing is claimed of a change for a reason more cases alike would leave standing.
_HELD_OPEN = {
    "lost": (
        "names what a rerun needs, and more cases would not settle it: the trials that were not graded leave its gap open, "
        "and new cases would lose as many. Fix why they were lost, then run it again"
    ),
    "disagree": (
        "names what a rerun needs, and more cases would not settle it: its earlier cases and its later ones show different "
        "changes. Run it again as a new comparison"
    ),
}


def _settle_change(
    report_input: ReportInput,
    path: str,
    aspect_id: str,
    arms: Sequence[str],
    read: _Change,
    line: float,
    field: str,
    *,
    two_sided: bool = False,
    unread: bool = False,
    held_open: Literal["lost", "disagree"] | None = None,
) -> Figure:
    """What settling a change in pass rate against ``line`` reads at ``field``, in points: the change, its distance
    from the line, the level a rerun of it is judged at, how often a fresh run of today's size lands on the line's
    other side, and each size for the test that reads the rerun, with the trials it takes at today's repeats and what
    it costs. ``two_sided``: two arms apart, whose every size is for the two-sided interval. ``unread``: only trials that
    were not read on every check hold it open, so no size settles it and each is refused saying so. ``held_open``: why it
    claims nothing that more cases alike leave standing, refused likewise."""
    if field in ("change", "difference"):
        return _number(path, read.change, "the change in pass rate", "points", change=True)
    if field == "distance":
        return _number(path, read.change - line, "the figure's distance from the line", "points", change=True)
    if field == "level":
        return _sided_level(path, read.level, 2 if two_sided else 1)
    if unread:
        raise _unstated(path, _RECORD_THE_CHECKS)
    if held_open is not None:
        raise _unstated(path, _HELD_OPEN[held_open])
    if read.unsized:
        raise _unstated(path, f"reads a change with no spread: {read.unsized}")
    if field == "wrong_side":
        share = _settled(path, lambda: wrong_side_share(read.change - line, read.se or 0.0))
        return _number(path, share, "how often a fresh run of today's size lands on the line's other side", "share")
    power = POWER if field.endswith("_80") else 0.5
    cases = read.size(path, line, sided=2 if two_sided or "two_sided" in field else 1, power=power)
    if field.startswith("cost_"):
        return _rerun_cost(report_input, aspect_id, arms, cases, path)
    if field.startswith("trials_"):
        board = aspect_board(report_input, aspect_id)
        repeats = _board_repeats([board[arm] for arm in arms]) if all(arm in board for arm in arms) else None
        if repeats is None:
            raise _unstated(
                path,
                "names the trials a size takes, and the two arms' scoreboards state no cases, or ran them a different "
                "number of times",
            )
        return _number(path, math.ceil(cases * repeats - 1e-9), "the trials the cases take", "count")
    return _number(path, cases, "the cases each arm needs", "count")


def _settle_margin_figure(report_input: ReportInput, values: tuple[str, ...], path: str) -> Figure:
    aspect_id, arm_id, field = values
    aspect = aspect_of(report_input, aspect_id)
    reading = _reading(aspect, arm_id)
    margin = _reading_margin(aspect, reading)
    if margin is None:
        raise _unstated(path, f"reads {arm_id}'s reading on {aspect_id} against its margin, and none is declared")
    if field == "line":
        # A declared line prints as declared, never at a measure's changes' precision, so it is not marked a change.
        return _number(path, -margin, "the margin's line: the drop the reading may show", "points")
    arms = _change_arms(report_input, arm_id)
    if field == "cases":
        return _cases_today(report_input, aspect_id, arms, path)
    if reading.interval is None and reading.within_interval is None:
        by_its_interval = f"reads {arm_id}'s reading on {aspect_id} by its interval, which the reading does not state"
        raise _unstated(path, by_its_interval if reading.held_open is None else _HELD_OPEN[reading.held_open])
    # A row held back from a call states no interval of its own, and its margin's stands.
    level = margin_rerun_level(aspect, reading, line=-margin)
    read = _reading_change(report_input, aspect, reading, level, path)
    return _settle_change(
        report_input,
        path,
        aspect_id,
        arms,
        read,
        -margin,
        field,
        unread="margin" in reading.open_on_unread,
        held_open=reading.held_open,
    )


def _floored_aspects(report_input: ReportInput, _: tuple[str, ...] = ()) -> list[str]:
    return list(dict.fromkeys(read.aspect for read in report_input.floors if read.margin is not None))


def _floored_keys(report_input: ReportInput, prior: tuple[str, ...]) -> list[str]:
    reads = report_input.floors
    return list(dict.fromkeys(read.floor for read in reads if read.aspect == prior[-1] and read.margin is not None))


def _floored_arms(report_input: ReportInput, prior: tuple[str, ...]) -> list[str]:
    """The arms a floor is read on with a margin stated, which a ``settle.floor.`` key settles against; an arm whose
    read states no margin has no line to settle against."""
    aspect_id, floor = prior[-2:]
    return [
        read.arm
        for read in report_input.floors
        if (read.aspect, read.floor) == (aspect_id, floor) and read.margin is not None
    ]


def _floor_measure(report_input: ReportInput, rate: str, path: str) -> str:
    """The one measure a floor's rate names: the measure of that key, else the check measure minted for it."""
    named = measures_named(report_input, rate)
    if len(named) != 1:
        found = "no measure" if not named else f"{len(named)} measures"
        raise _unstated(path, f"reads the floor's rate {rate!r}, which names {found} the input holds")
    return named[0]


def _aspect_spread(report_input: ReportInput, key: str, aspect_id: str, arm_id: str, path: str) -> Spread:
    """An arm's spread on a measure on one aspect, from its own statistic there: its interval, half-width, standard
    error, or a pass/fail rate's binomial spread from its own count."""
    table = report_input.measures[key]
    stat = on_aspect(report_input, table, aspect_id).get(arm_id)
    if stat is None:
        raise _unstated(path, f"reads {arm_id}'s figure on {key!r} on {aspect_id}, which the input does not state")
    count = stat.n if stat.n is not None else stat.n_cases
    distinct = stat.n_cases if stat.n is not None and stat.n_cases is not None and stat.n_cases < stat.n else None
    try:
        return stat_spread(
            None if stat.mean is None else float(stat.mean),
            ci=None if stat.ci is None else (float(stat.ci[0]), float(stat.ci[1])),
            half_width=None if stat.half_width is None else float(stat.half_width),
            sem=None if stat.sem is None else float(stat.sem),
            n=None if count is None else float(count),
            stated_level=_stated_level(report_input, key),
            rate=trial_share_scale(report_input, key),
            cases=None if distinct is None else float(distinct),
        )
    except NoSpread as none:
        raise _unstated(path, f"reads {arm_id}'s spread on {key!r} on {aspect_id}: {none}") from none


def _floor_change(report_input: ReportInput, read: FloorRead, line: float, path: str) -> _Change:
    """A floor's change on a candidate and what its rerun is sized from: the change in the rate that decided it, with
    every other rate the floor states a rerun must settle (``FloorRead.to_settle``), each from the spread of one case's
    change it states. A floor that states none is on the pass rate alone, which the aspect's reading states; or its
    input was built before a floor stated them, and the deciding rate is read on each arm's own figure there.

    A floor is read at the nominal level whichever side of its line the change is on, with no correction over aspects,
    and inside it at the tighter one a plan of looks reads, so its rerun is judged at that and never at the family
    level the aspect's reading states."""
    aspect = next((held for held in report_input.aspects if held.id == read.aspect), None)

    def level(change: float) -> float:
        looks = None if aspect is None else _planned_looks(aspect)
        return reading_rerun_level(None, change=change, line=line, planned_looks=looks)

    if read.reading is None and not read.to_settle:
        if aspect is None or read.arm not in _reading_arms(aspect):
            raise _unstated(path, f"reads the pass rate's drop on {read.aspect}, which holds no reading of {read.arm}")
        reading = _reading(aspect, read.arm)
        return _reading_change(report_input, aspect, reading, level(float(reading.change)), path)
    control = _control(report_input)
    if control is None:
        raise _unstated(path, "reads a drop from the control, and the input names no control")
    arms = (read.arm, control.id)
    today = _cases_today(report_input, read.aspect, (control.id, read.arm), path).value
    ran = float(today) if isinstance(today, int | float) else 0.0

    def sized_from(rate: FloorRate) -> _Change:
        change, run = float(rate.change), max(1.0, ran / rate.cases) if rate.cases else 1.0
        if rate.case_spread is not None and rate.cases:
            spread = float(rate.case_spread)
            return _Change(change, level(change), se=spread / math.sqrt(rate.cases), per_case=spread, run=run)
        if rate.reading is None:
            return _apart(report_input, read.aspect, arms, path, change=change, level=level(change))
        return replace(own_figures(rate.reading), change=change, level=level(change), run=run)

    def own_figures(reading: str) -> _Change:
        """The change in one rate read on each arm's own figure on it, as if the two ran different cases."""
        key = _floor_measure(report_input, reading, path)
        mine, theirs = (_aspect_spread(report_input, key, read.aspect, arm, path) for arm in arms)
        factor = 100.0 if _scale_of(report_input, key)[0] == "share" else 1.0
        change, rate = factor * (mine.mean - theirs.mean), factor * theirs.mean
        if higher_is_better(report_input, key) is False:
            change, rate = -change, 100.0 - rate
        counts = [spread.n if spread.cases is None else spread.cases for spread in (mine, theirs)]
        cases = min((count for count in counts if count), default=ran)
        return _Change(
            change,
            level(change),
            se=factor * math.hypot(mine.se, theirs.se),
            rate=rate,
            run=max(1.0, ran / cases) if cases else 1.0,
        )

    if not read.to_settle:
        assert read.reading is not None, "a floor on the pass rate alone was read above"
        return own_figures(read.reading)
    first, *others = (sized_from(rate) for rate in read.to_settle)
    return replace(first, also=tuple(others))


def _settle_floor_figure(report_input: ReportInput, values: tuple[str, ...], path: str) -> Figure:
    aspect_id, floor, arm_id, field = values
    read = next(
        held for held in report_input.floors if (held.aspect, held.floor, held.arm) == (aspect_id, floor, arm_id)
    )
    if read.margin is None:
        raise _unstated(
            path, f"reads {arm_id}'s read of floor {floor} against its margin, which the read does not state"
        )
    line = -float(read.margin)
    if field == "line":
        # A declared line prints as declared, never at a measure's changes' precision, so it is not marked a change.
        return _number(path, line, "the floor's line: the drop it allows", "points")
    arms = _change_arms(report_input, arm_id)
    if field == "cases":
        return _cases_today(report_input, aspect_id, arms, path)
    return _settle_change(
        report_input,
        path,
        aspect_id,
        arms,
        _floor_change(report_input, read, line, path),
        line,
        field,
        unread=read.open_on_unread,
    )


# --- settling two arms apart on an aspect's pass rate: trials passed over usable, on its scoreboard -------------------

#: What settling two arms apart on an aspect's pass rate reads: each arm's rate, their difference, the cases each ran
#: today, the sizes and trials (as two arms apart on a measure) and what each size costs, how often a fresh run reads
#: the other arm ahead, the level, the trials each case ran today, and what the spread was read from (its count basis).
_PASSED_FIELDS = (
    "first",
    "second",
    "difference",
    "cases",
    "cases_needed",
    "cases_needed_80",
    "trials_needed",
    "trials_needed_80",
    "cost_needed",
    "cost_needed_80",
    "detectable_gap",
    "detectable_gap_strict",
    "wrong_side",
    "level",
    "repeats",
    "basis",
)


def _passing_board(report_input: ReportInput, aspect_id: str) -> dict[str, ScoreboardRow]:
    """The arms an aspect's scoreboard states a pass rate for: trials passed, and usable trials above none."""
    return {
        arm: row
        for arm, row in aspect_board(report_input, aspect_id).items()
        if row.passed is not None and row.usable is not None and row.usable > 0
    }


def _passed_aspects(report_input: ReportInput, _: tuple[str, ...] = ()) -> list[str]:
    return [aspect.id for aspect in report_input.aspects if len(_passing_board(report_input, aspect.id)) >= 2]


def _passed_arms(report_input: ReportInput, prior: tuple[str, ...]) -> list[str]:
    return list(_passing_board(report_input, prior[-1]))


def _passed_others(report_input: ReportInput, prior: tuple[str, ...]) -> list[str]:
    return [arm for arm in _passing_board(report_input, prior[-2]) if arm != prior[-1]]


def _board_repeats(rows: Sequence[ScoreboardRow]) -> float | None:
    """The trials each case ran today, where every arm states its cases and ran each as often; None otherwise."""
    repeats = {
        float(row.usable) / float(row.cases)
        for row in rows
        if row.usable is not None and row.cases is not None and row.cases > 0
    }
    return repeats.pop() if len(repeats) == 1 and all(row.cases for row in rows) else None


@dataclass(frozen=True)
class _Between:
    """The reading that compares two arms on an aspect's pass rate: a candidate's against the control, or, with no
    control, the pair reading of the two.

    :ivar held: The reading.
    :ivar arms: The two arms, its change the first minus the second.
    :ivar said: What it is, in words: whose reading, or which pair's.
    """

    held: Reading | PairRead
    arms: tuple[str, str]
    said: str


def _read_between(report_input: ReportInput, aspect_id: str, arm_id: str, other: str) -> _Between | None:
    """The reading that compares the two arms on the aspect: where one of them is the control, the other's reading
    against it; with neither the control, the aspect's pair reading of the two (a campaign with no control states one
    per two arms). None where nothing reads one against the other: two candidates beside a control. One that states no
    interval counts, since a row called nothing yet, or past its plan, is the one a rerun is asked of."""
    aspect = aspect_of(report_input, aspect_id)
    control = _control(report_input)
    if control is not None and control.id in (arm_id, other):
        candidate = other if arm_id == control.id else arm_id
        read = [
            _Between(reading, (candidate, control.id), f"{candidate}'s reading on {aspect_id} against the control")
            for reading in aspect.readings
            if reading.arm == candidate
        ]
    else:
        read = [
            _Between(pair, pair.arms, f"the pair reading of {pair.arms[0]} and {pair.arms[1]} on {aspect_id}")
            for pair in aspect.pairs
            if set(pair.arms) == {arm_id, other}
        ]
    return read[0] if len(read) == 1 else None


def _unpaired_because(report_input: ReportInput, arm_id: str, other: str) -> str:
    """Why nothing pairs two arms case by case, in words: with a control named and neither arm the control, the
    campaign reads each candidate against the control and makes no reading between two candidates, whatever cases they
    share; otherwise their reading of one against the other states no spread of case differences."""
    control = _control(report_input)
    if control is not None and control.id not in (arm_id, other):
        return (
            "a campaign with a control reads each candidate against the control and makes no reading between two "
            "candidates, so this counts them as if they ran different cases, though they may share every case: a "
            "paired comparison of the two usually needs fewer"
        )
    return (
        "no reading of one against the other states the spread of their case differences: they share too few cases "
        "to pair, or the input was built before a reading carried one; two arms run on the same cases usually need "
        "fewer"
    )


#: Why an arm's spread read on its trials may be too narrow.
_TRIALS_NARROWER = "which reads narrower than its cases would where a case ran more than once"

#: What a paired row's two estimates are, beside its difference: not the same figures, so said once in its basis.
_PAIRED_ESTIMATES = (
    "first and second are each arm's pooled pass rate on the aspect's scoreboard (trials passed over usable), while "
    "the difference is the reading's own change, the mean of per-case shares over the cases it pairs (under one test "
    "setup where several ran), so it need not equal first minus second: it differs where cases ran unequal usable "
    "trials, the reading pairs fewer cases than the scoreboard counts, or one setup was read; cite the difference "
    "with the sizes, never first minus second"
)


def _passed_apart(report_input: ReportInput, aspect_id: str, arm_id: str, other: str, path: str) -> tuple[_Change, str]:
    """Two arms apart on an aspect's pass rate, the first minus the second, and what the row is read from, in words:
    paired where a reading compares them case by case (:func:`_read_between`: a candidate's against the control, or
    with no control the two arms' pair reading), sized from the spread of the case differences by the one rule either
    way, so the same two arms over the same cases read one size with a control or without; else each arm's binomial
    spread from its own count, read on its distinct cases where its scoreboard states them, combined and sized as two
    arms that ran different cases. A rerun of a reading is judged at the level its campaign's next look, or a new campaign,
    gives the row (:func:`~threetears.evals.analysis.report_margins.rerun_of`); two arms no reading compares have no row,
    and are read at 95%."""
    between = _read_between(report_input, aspect_id, arm_id, other)
    level, sized_for = INTERVAL_LEVEL, ""
    if between is not None:
        rerun = rerun_of(report_input, aspect_of(report_input, aspect_id))
        level, sized_for = rerun.level, f"; {_SIZED_FOR[rerun.fresh]}"
    # A candidate's reading says itself that its arms share too few cases to pair; one that states no spread and does
    # not say so was built before a reading carried one, and is refused its sizes.
    if between is not None and between.held.paired_cases != 0:
        spread = None if between.held.precision is None else between.held.precision.case_spread
        if spread is not None or isinstance(between.held, Reading):
            read = replace(_case_by_case(between.held, level), test="sign_flip")
            sizes = (
                f"no size is read, since {read.unsized}"
                if read.unsized
                else f"over the cases both arms ran; {_SHOWN_SIZES}{sized_for}"
            )
            basis = f"paired: {between.said}, its own change, {sizes}. {_PAIRED_ESTIMATES}"
            return read if between.arms == (arm_id, other) else read.turned(), basis
    arms = (arm_id, other) if between is None else between.arms
    stated = None if between is None else float(between.held.change)
    apart = _apart(report_input, aspect_id, arms, path, change=stated, level=level)
    whose = (
        ""
        if between is None
        else f"; the difference is {between.said}'s own, the mean of per-case shares, so it need not equal first minus "
        "second"
    )
    basis = (
        f"independent: each arm's trials passed over usable on {aspect_id}'s scoreboard, a pass/fail rate's "
        f"binomial spread {_counted_on(report_input, aspect_id, arm_id, other)}; combined as if the arms ran different "
        f"cases, since nothing here pairs them case by case ({_unpaired_because(report_input, arm_id, other)}){whose}; "
        f"{_APART_SIZES}{sized_for}"
    )
    return apart if arms == (arm_id, other) else apart.turned(), basis


def _counted_on(report_input: ReportInput, aspect_id: str, arm_id: str, other: str) -> str:
    """What each arm's own spread is read on, in words: its distinct cases, or its trials where its scoreboard states no
    cases."""
    board = _passing_board(report_input, aspect_id)
    on_cases = [board[arm].cases is not None for arm in (arm_id, other)]
    if all(on_cases):
        return f"read on its distinct cases, each counted once: {_REPEATS_BOUND}"
    if not any(on_cases):
        return f"read on its usable trials as if each were independent, {_TRIALS_NARROWER}"
    cased, trialled = (arm_id, other) if on_cases[0] else (other, arm_id)
    return (
        f"read for {cased} on its distinct cases, each counted once ({_REPEATS_BOUND}), and for {trialled}, whose "
        f"scoreboard states no cases, on its usable trials as if each were independent, {_TRIALS_NARROWER}"
    )


def _settle_passed_figure(report_input: ReportInput, values: tuple[str, ...], path: str) -> Figure:
    aspect_id, arm_id, other, field = values
    if arm_id == other:
        raise _refuse(path, "settles an arm against itself; name two arms")
    board = _passing_board(report_input, aspect_id)
    if field in ("first", "second"):
        row = board[arm_id if field == "first" else other]
        rate = float(row.passed or 0) / float(row.usable or 1)
        return _number(path, rate, "the arm's pass rate on the aspect: trials passed over usable", "share")
    if field == "cases":
        return _cases_today(report_input, aspect_id, (arm_id, other), path)
    apart, basis = _passed_apart(report_input, aspect_id, arm_id, other, path)
    if field == "basis":
        return Figure(path=path, kind="text", value=basis)
    if field == "repeats":
        repeats = _board_repeats((board[arm_id], board[other]))
        return _number(path, repeats, "the trials each case ran today, where both arms ran each alike", "plain")
    if field.startswith("detectable_gap"):
        return _detectable_gap(report_input, aspect_id, (arm_id, other), apart, field, path)
    between = _read_between(report_input, aspect_id, arm_id, other)
    unread = between is not None and (
        between.held.open_on_unread if isinstance(between.held, PairRead) else "zero" in between.held.open_on_unread
    )
    return _settle_change(
        report_input,
        path,
        aspect_id,
        (arm_id, other),
        apart,
        0.0,
        field,
        two_sided=True,
        unread=unread,
        held_open=None if between is None else between.held.held_open,
    )


def _detectable_gap(
    report_input: ReportInput, aspect_id: str, arms: Sequence[str], apart: _Change, field: str, path: str
) -> Figure:
    """The smallest true gap in pass rate a run of today's size usually shows, in points, on a paired row: called better
    or worse four times in five, at the level this look calls the row at among every row the campaign is decided on
    (:func:`~threetears.evals.analysis.separation.shown_gap`; past the plan, as a new campaign's one look), or
    (``detectable_gap_strict``) by the strict test a margin or a floor is read by, at the level a margin is read at
    (:func:`~threetears.evals.analysis.separation.reading_detectable_gap`). Smaller gaps could be missed."""
    if apart.unsized:
        raise _unstated(path, f"reads a change with no spread: {apart.unsized}")
    if apart.per_case is None:
        raise _unstated(
            path,
            "names the gap a run of today's size could show, which is read on two arms paired case by case (a "
            "candidate's paired reading against the control, or a pair reading): these two arms hold none",
        )
    today = _cases_today(report_input, aspect_id, arms, path).value
    cases = int(today) if isinstance(today, int | float) else 0
    per_case = apart.per_case
    if cases < 2 or per_case <= 0:
        raise _unstated(path, "names the gap a run of today's size could show, which needs two cases and a spread")
    looks = aspect_of(report_input, aspect_id).looks
    # Past the last look planned, as a new campaign's one look.
    parts = look_parts(*((None, None) if looks is None else (looks.planned, looks.taken))) or 1
    if field == "detectable_gap":
        gap = shown_gap(per_case, cases, row_level(1.0 / parts, deciding_rows(report_input)), power=POWER)
        if gap is None:
            raise _unstated(
                path, f"names the gap {cases} cases could show, and so few can call none among the campaign's rows"
            )
        return _number(path, gap, "the smallest gap a run of today's size calls four times in five", "points")
    level = looks_confidence(INTERVAL_LEVEL, parts)
    strict = reading_detectable_gap(per_case, cases, level, power=POWER)
    if strict is None:
        raise _unstated(
            path, f"names the gap the strict test could call on {cases} cases, and it can call none on so few"
        )
    return _number(path, strict, "the smallest gap the strict test calls four times in five at today's size", "points")


def passed_aspects(report_input: ReportInput, arms: Sequence[str]) -> list[str]:
    """The aspects whose scoreboard states a pass rate for every one of ``arms`` (trials passed over usable), which a
    ``settle.passed.<aspect>.`` key settles them apart on, in the input's aspect order.

    :param report_input: The report input.
    :param arms: The arms, by id.
    :return: The aspects, by id; empty where none holds every arm's pass rate.
    """
    return [
        aspect for aspect in _passed_aspects(report_input) if set(arms) <= set(_passing_board(report_input, aspect))
    ]


def separation_wheres(report_input: ReportInput, arms: Sequence[str], key: str) -> list[str]:
    """Where a ``spread.``, ``compare.`` or ``settle.`` key can read every one of ``arms`` on a measure or judged
    dimension, as its ``<where>`` slot spells it: ``overall`` first, then ``task.<task>``, ``cells.<row>.<column>`` and
    ``strata.<stratum>``, each where every arm states a mean.

    :param report_input: The report input.
    :param arms: The arms, by id.
    :param key: The measure or judged dimension, by key.
    :return: The places, in the input's order; empty where the arms share none.
    """
    return _wheres(report_input, arms, key)


def criterion_wheres(report_input: ReportInput, criterion_id: str, arm: str) -> list[str]:
    """Where a ``settle.criteria.`` key reads an arm against a declared criterion, as its ``<where>`` slot spells it:
    ``overall``, ``task.<task>`` or ``cells.<row>.<column>``, each place the criterion reads a figure for the arm.

    :param report_input: The report input.
    :param criterion_id: The criterion, by id.
    :param arm: The arm, by id.
    :return: The places, in the criterion's order; empty where it reads no figure for the arm.
    :raises StopIteration: The input declares no criterion of that id.
    """
    return _criterion_wheres(report_input, _criterion(report_input, criterion_id), arm)


def _other_arms(report_input: ReportInput, prior: tuple[str, ...]) -> list[str]:
    return [arm.id for arm in report_input.arms if arm.id != prior[-1]]


def _pair_keys(report_input: ReportInput, prior: tuple[str, ...]) -> list[str]:
    return _separated_keys(report_input, prior[-2:])


def _pair_wheres(report_input: ReportInput, prior: tuple[str, ...]) -> list[str]:
    return _wheres(report_input, prior[-3:-1], prior[-1])


def _one_arm_keys(report_input: ReportInput, prior: tuple[str, ...]) -> list[str]:
    return _separated_keys(report_input, prior[-1:])


def _one_arm_wheres(report_input: ReportInput, prior: tuple[str, ...]) -> list[str]:
    return _wheres(report_input, prior[-2:-1], prior[-1])


def _criterion_figure_arms(report_input: ReportInput, prior: tuple[str, ...]) -> list[str]:
    criterion = _criterion(report_input, prior[0])
    return [arm.id for arm in report_input.arms if criterion_figures(report_input, criterion, arm.id)]


def _criterion_figure_wheres(report_input: ReportInput, prior: tuple[str, ...]) -> list[str]:
    criterion_id, arm_id = prior
    return _criterion_wheres(report_input, _criterion(report_input, criterion_id), arm_id)


def _keyed(name: str, read: Callable[[ReportInput], Iterable[str]]) -> _Ids:
    return _Ids(name, lambda report_input, _prior: read(report_input))


_ARM = _Ids("<arm>", _arms)
_CANDIDATE = _Ids("<candidate>", _costed_candidates)
#: The slots every key on one aspect begins with.
_ON_ASPECT = (_Word("aspects"), _Ids("<aspect>", _aspects))
#: The slots a strata key begins with: unqualified, and on one aspect.
_STRATUM = (_Word("strata"), _Ids("<stratum>", _strata))
_ASPECT_STRATUM = (*_ON_ASPECT, _Word("strata"), _Ids("<stratum>", _aspect_strata))
#: How a cell is named, and a criterion's place.
_CELL = _Ids("<cell>", _cell_spellings)


def _family_of(
    *slots: _Slot,
    what: str,
    resolve: Callable[[ReportInput, tuple[str, ...], str], Figure],
    derived: bool = False,
    derived_statistics: tuple[str, ...] = (),
    example: str = "",
    derived_note: str = "",
    scaled_with: Callable[[ReportInput, tuple[str, ...]], MoneySet | None] | None = None,
    ledger_as: _LedgerAs = _a_percentile_is_a_level,
    rate: _RateOf | None = None,
) -> _Family:
    return _Family(
        slots=slots,
        what=what,
        resolve=resolve,
        derived=derived,
        derived_statistics=derived_statistics,
        example=example,
        derived_note=derived_note,
        scaled_with=scaled_with,
        ledger_as=ledger_as,
        rate=rate,
    )


#: What the grammar says of a separation figure, in place of "descriptive, no interval".
_SEPARATION_NOTE = (
    "Derived: computed here from the figures' stated spreads, never a test the pipeline ran: a normal approximation, "
    "except where its line says otherwise."
)

#: The separation families (an arm's spread, two arms' difference, the cases that would settle a reading), read by
#: ``arms_compare`` and ``settle_cases``; every figure derived.
_SEPARATION_FAMILIES: tuple[_Family, ...] = (
    _family_of(
        _Word("spread"),
        _ARM,
        _Ids("<measure>", _one_arm_keys),
        _Ids("<where>", _one_arm_wheres),
        _Statistic(_SPREAD_FIELDS, "<field>"),
        what="an arm's spread on a measure or judged dimension, `overall` or within a slice (`task.<task>`, "
        "`cells.<row>.<column>`, `strata.<stratum>`): `se` the standard error of its mean and `per_case` one case's "
        "spread (its mean's over today's repeats, where the count is trials), in points for a rate; `n` the count it "
        "rests on and `counts` what that count counts (`cases`; `trials`, where a repeated case counts again; or "
        "`observations`, a statistic's own n that says neither); `cases` the distinct cases behind a count of trials "
        "and `repeats` the trials each ran (a binomial spread there is read on the cases, each counted once: the "
        "widest its repeats allow); `level` the level a result read from it is stated at; `basis` what the "
        "standard error was read from (a stated interval or half-width at a stated level, a standard error, or a "
        "pass/fail rate's binomial spread from a count, naming where the count was read: its own, the slice's stated "
        "cases, or the arm's scoreboard); `interval`, `low` and `high` the interval it gives at that level (the mean "
        "plus and minus the normal quantile times `se`, a rate's ends held to none to all; none for a rate of none or "
        "all), which a chart of a rate draws where the input states no interval",
        resolve=_spread_figure,
        derived=True,
        derived_note=_SEPARATION_NOTE,
        example="spread.fast.v2.tone.kept.overall.se",
    ),
    _family_of(
        _Word("compare"),
        _ARM,
        _Ids("<arm>", _other_arms),
        _Ids("<measure>", _pair_keys),
        _Ids("<where>", _pair_wheres),
        _Statistic(_COMPARE_FIELDS, "<field>"),
        what="the first arm minus the second on a measure or judged dimension, `overall` or within a slice, in points "
        "for a rate, with its interval: paired where a contrast states one against the other (the control) "
        "overall, else the two arms' own spreads combined as independent; `basis` says which",
        resolve=_compare_figure,
        derived=True,
        derived_note=_SEPARATION_NOTE,
        scaled_with=lambda ri, values: money_set(ri, values[2]),
        example="compare.fast.v2.base.tone.kept.overall.interval|pts",
    ),
    _family_of(
        _Word("settle"),
        _ARM,
        _Ids("<arm>", _other_arms),
        _Ids("<measure>", _pair_keys),
        _Ids("<where>", _pair_wheres),
        _Statistic(_SETTLE_PAIR_FIELDS, "<field>"),
        what="the cases each of two arms needs for a two-sided interval on their difference, centred on today's, to "
        "clear zero: `cases_needed` (half such designs clear if the truth equals today's difference), "
        "`cases_needed_80` (four in five do), in cases where the figures state their cases (each run as often as "
        "today), else in what their count counts (`spread.<arm>.<measure>.<where>.counts`); `trials_needed` and "
        "`trials_needed_80` the trials those take at today's repeats; `wrong_side` how often a fresh run of today's "
        "size reads the other arm ahead; `level` the level, with its sidedness (`95% two-sided`)",
        resolve=_settle_pair_figure,
        derived=True,
        derived_note=_SEPARATION_NOTE,
        example="settle.fast.v2.base.tone.kept.overall.cases_needed",
    ),
    _family_of(
        _Word("settle"),
        _Word("criteria"),
        _keyed("<criterion>", lambda ri: [criterion.id for criterion in ri.criteria]),
        _Ids("<arm>", _criterion_figure_arms),
        _Ids("<where>", _criterion_figure_wheres),
        _Statistic((*_SETTLE_LINE_FIELDS, *_SETTLE_COUNT_FIELDS), "<field>"),
        what="an arm's mean against a declared criterion's threshold, where it reads it, on the aspect the criterion "
        "reads: `distance` toward passing "
        "(negative where today's figure misses); the cases a design needs for a one-sided bound centred on today's "
        "figure to sit wholly on today's side of the line, clearing it where the figure passes and confirming the "
        "miss where it misses (`cases_needed`: half such designs; `cases_needed_80`: four in five), and the same for "
        "the two-sided interval a page prints (`cases_needed_two_sided`, `cases_needed_two_sided_80`); a pass/fail "
        "rate is sized for its own interval (Wilson's), which is lopsided near all or none; each in cases "
        "where the figure states its cases (each run as often as today), else in what its count counts "
        "(`spread.<arm>.<measure>.<where>.counts`), and each with the trials it takes at today's repeats "
        "(`trials_needed`, `trials_needed_80`, `trials_needed_two_sided`, `trials_needed_two_sided_80`); on a "
        "repeated design a binomial spread is read on the cases, each counted once, so a size is the most cases the "
        "repeats could need; `wrong_side`, how often a fresh run of today's size lands on the other side; `level` the "
        "level, with its sidedness (`95% one-sided`); `n`, `counts`, `cases`, `repeats` and `basis` the count the "
        "arm's spread rests on, what it counts, the distinct cases and trials each ran, and what the spread was read "
        "from, as `spread.` reads them, on the criterion's aspect",
        resolve=_settle_criterion_figure,
        derived=True,
        derived_note=_SEPARATION_NOTE,
        example="settle.criteria.cell_floor.fast.v2.cells.short.en.cases_needed",
    ),
    _family_of(
        _Word("settle"),
        _Word("hypothetical"),
        _Number("<line>"),
        _ARM,
        _Ids("<measure>", _one_arm_keys),
        _Ids("<where>", _one_arm_wheres),
        _Statistic(_HYPOTHETICAL_FIELDS, "<field>"),
        what="an arm's mean against a hypothetical line the snapshot does not declare, written in the figure's own "
        "units: what a declared criterion's settle reads, the line itself as `line`; every figure hypothetical",
        resolve=_settle_hypothetical_figure,
        derived=True,
        derived_note=_SEPARATION_NOTE,
        example="settle.hypothetical.0.9.fast.v2.tone.kept.overall.wrong_side",
    ),
    _family_of(
        _Word("settle"),
        _Word("margin"),
        _Ids("<aspect>", _margined_aspects),
        _Ids("<candidate>", _margined_arms),
        _Statistic(_READING_FIELDS, "<field>"),
        what="a candidate's reading on an aspect against the aspect's margin: `line` minus the margin, `change` the "
        "reading's change from the control (in points), then what a criterion's settle reads, each arm running the "
        "size in cases. The sizes are for the strict test that reads the rerun (the bounded interval at the level), "
        "from the spread of one case's change the reading states, never its interval's width: a plain test would "
        "need fewer and would not move the verdict; where the two arms share too few cases to pair, the test bounds "
        "each arm on its own cases and the size is for that, which is larger. Every size is at the one level the "
        "rerun is judged at, which "
        "`level` states: inside the margin what the campaign's next look may spend, uncorrected (the "
        "claim is no worse than the margin); past it, the level the reading's family read it at (the claim is shown "
        "worse). The two-sided sizes are the ones a page and a step that adds cases read; the one-sided are "
        "smaller, no page reads a claim on them, and they stay for a document that cites one. `cases` "
        "the cases both arms ran today (the arm with fewer's, where they share too few to pair), and `cost_needed`, "
        "`cost_needed_80`, `cost_needed_two_sided` and `cost_needed_two_sided_80` about what each size costs: the "
        "cases, each run as often as today, at each arm's measured spend a case on the aspect, judging included",
        resolve=_settle_margin_figure,
        rate=_the_pass_rate,
        derived=True,
        derived_note=_SEPARATION_NOTE,
        example="settle.margin.answers.fast.v2.cases_needed",
        ledger_as=_MARGIN_LEDGER,
    ),
    _family_of(
        _Word("settle"),
        _Word("floor"),
        _Ids("<aspect>", _floored_aspects),
        _Ids("<floor>", _floored_keys),
        _Ids("<candidate>", _floored_arms),
        _Statistic(_READING_FIELDS, "<field>"),
        what="a candidate's change from the control against a floor read on it: `line` minus the floor's margin, "
        "`change` the change (in points), then what a criterion's settle reads; the change is the aspect's reading "
        "where the floor speaks for its pass rate, else the change in the rate that decided it. A floor that leaves "
        "several rates open holds only when each does, so a size is the most any of them needs. It is for the strict "
        "test as `settle.margin.`'s is, at the level a floor is read at: the nominal 95% on both sides of "
        "its line, uncorrected, and inside it tighter under a plan of looks. On a check only some cases carry, the "
        "size is the run that holds enough of them; where the input states no spread of one case's change on a "
        "rate the two arms are counted as if they ran different cases, which asks for more. "
        "`cases` and the `cost_needed` fields as `settle.margin.` reads them",
        resolve=_settle_floor_figure,
        rate=_a_floor_s_rate,
        derived=True,
        derived_note=_SEPARATION_NOTE,
        example="settle.floor.answers.answers/rate_drop/*.fast.v2.wrong_side",
        ledger_as=_a_floor_s_change,
    ),
    _family_of(
        _Word("settle"),
        _Word(TRIAL_PASS_NAME),
        _Ids("<aspect>", _passed_aspects),
        _Ids("<arm>", _passed_arms),
        _Ids("<arm>", _passed_others),
        _Statistic(_PASSED_FIELDS, "<field>"),
        what="two arms apart on an aspect's pass rate (its scoreboard's trials passed over usable), the first minus "
        "the second: `first` and `second` each arm's pooled rate, `difference` in points (on a paired row the "
        "reading's own change, which need not equal first minus second; `basis` says so), then what two arms' "
        "settle reads "
        "(`cases_needed`, `cases_needed_80`, `trials_needed`, `trials_needed_80`, `wrong_side`, `level` two-sided), "
        "every size for the test that calls better or worse, at this campaign's next look, today's cases counted in, or, "
        "where its planned looks are spent, a new campaign's one look (`basis` says which); "
        "`cases` the cases both arms ran today (the arm with fewer's, where nothing pairs them), and `cost_needed` "
        "and `cost_needed_80` about what each size costs "
        "(the cases, each run as often as today, at each arm's measured spend a case on the aspect, judging "
        "included): a next step that asks for a run states all three; `detectable_gap` the smallest true gap, "
        "in points, a run of today's size usually shows (it is called four times in five, among every row the "
        "campaign is decided on; smaller ones could be missed) and `detectable_gap_strict` the same for the strict test a margin or a "
        "floor is read by, each on a paired row; "
        "`repeats` the trials each case ran today; `basis` the count basis, and it says which: paired where the "
        "two arms ran the same cases and something states the spread of their case differences (a candidate's "
        "reading against the control, or with no control the two arms' pair reading), and then the sizes are the "
        "cases at which the paired sign-flip calls a change as large as today's (in about half of reruns, and about four "
        "in five); independent where the arms share too few cases to pair, "
        "and for two candidates beside a control, between which the campaign makes no reading: the sizes then count "
        "the two as if they ran different cases, each arm's rate bounded on its own, which asks for far more, and a "
        "paired comparison of the same two usually needs fewer",
        resolve=_settle_passed_figure,
        derived=True,
        derived_note=_SEPARATION_NOTE,
        example="settle.passed.answers.fast.v2.base.cases_needed",
        ledger_as=_of_the_pass_rate({"first": "level", "second": "level", "difference": "change"}),
        rate=_the_pass_rate,
    ),
)

# --- an assumed count: the separation families read as if each slice stating no count held one ---------------------

#: How ``assumed.share.`` reads a slice's count: the arm's own distinct cases on the measure, times the slice's
#: traffic share (and its trials times the share, on a repeated design).
ASSUMED_SHARE = "share"

#: What the grammar says of a figure read under an assumed count, in place of "descriptive, no interval".
_ASSUMED_NOTE = (
    "Hypothetical: read as if each slice stating no count of its own held the assumed cases, never a figure the input "
    "states; computed as its plain key's is."
)


def _assumed_count(path: str, spelled: str) -> int:
    """The cases an ``assumed.<cases>.`` key spells, refused unless a whole number above none."""
    value = float(spelled)
    if not value.is_integer() or value < 1:
        raise _refuse(
            path, f"assumes {spelled} cases a slice, and an assumed count is a whole number of cases, one or more"
        )
    return int(value)


def _slice_share(report_input: ReportInput, where: str) -> float | None:
    """A slice's stated share of traffic: a task's or a stratum's; None for a cell, or one that states none."""
    kind, _dot, named = where.partition(".")
    if kind == "task":
        shares = [task.share for task in report_input.tasks if task.id == named]
    elif kind == "strata":
        shares = [stratum.share for stratum in report_input.strata if stratum.id == named]
    else:
        shares = []
    return float(shares[0]) if len(shares) == 1 and shares[0] is not None else None


def _assumed_cases(
    report_input: ReportInput, assumed: int | None, arm_id: str, key: str, where: str, path: str
) -> dict[str, int] | None:
    """The count an assumption gives one arm's figure at a slice, where its count is unstated, as the statistic's own
    fields (``n_cases``, and ``n`` on a repeated design); None where the figure states its count (the assumption leaves
    it as it is). ``assumed`` None reads the arm's own distinct cases times the slice's traffic share, and on a
    repeated design its trials times the share as ``n``, so the slice keeps the arm's repeats."""
    held = _held_where(report_input, arm_id, key, where)
    if held is None or held.count is not None:
        return None
    if assumed is not None:
        return {"n_cases": assumed}
    share = _slice_share(report_input, where)
    overall = _held_where(report_input, arm_id, key, _OVERALL)
    cases = None
    if overall is not None and overall.count is not None:
        cases = overall.cases if overall.cases is not None else overall.count if overall.counted == "cases" else None
    if share is None or overall is None or cases is None:
        lacking = "a traffic share" if share is None else f"{arm_id}'s own distinct cases on {key!r}"
        raise _unstated(
            path, f"reads {where}'s cases as {arm_id}'s cases times its traffic share, and it states no {lacking}"
        )
    filled = {"n_cases": max(1, round(cases * share))}
    if overall.cases is not None and overall.count is not None:
        filled["n"] = max(filled["n_cases"], round(overall.count * share))
    return filled


def _assumed_input(
    report_input: ReportInput, assumed: int | None, arms: Sequence[str], key: str, where: str, path: str
) -> ReportInput:
    """The input as if each of ``arms``' figures on ``key`` at slice ``where`` that states no count held the assumed
    cases; refused where ``where`` is no slice, or every one of them states its count (the plain key reads it)."""
    if where == _OVERALL:
        raise _refuse(
            path, "assumes a count overall, and an assumed count fills only a slice: cite the key without `assumed.`"
        )
    filled = {arm: _assumed_cases(report_input, assumed, arm, key, where, path) for arm in arms}
    filled = {arm: cases for arm, cases in filled.items() if cases is not None}
    if not filled:
        raise _refuse(
            path,
            f"assumes a count at {where}, where every figure it reads states its own: cite the key without `assumed.`",
        )
    kind, _dot, named = where.partition(".")

    def counted(per_arm: Mapping[str, Mapping[str, Stat]]) -> dict[str, dict[str, Stat]]:
        return {
            arm: {
                measure: stat.model_copy(update=filled[arm]) if arm in filled and measure == key else stat
                for measure, stat in figures.items()
            }
            for arm, figures in per_arm.items()
        }

    if kind == "task":
        tasks = [
            task.model_copy(update={"per_arm": counted(task.per_arm)}) if task.id == named else task
            for task in report_input.tasks
        ]
        return report_input.model_copy(update={"tasks": tasks})
    if kind == "strata":
        strata = [
            stratum.model_copy(update={"per_arm": counted(stratum.per_arm)}) if stratum.id == named else stratum
            for stratum in report_input.strata
        ]
        return report_input.model_copy(update={"strata": strata})
    cells = {
        cell_id: cell.model_copy(update={"per_arm": counted(cell.per_arm)}) if _cell_spelling(cell) == named else cell
        for cell_id, cell in report_input.cells.items()
    }
    return report_input.model_copy(update={"cells": cells})


#: What one separation family's values name, for an assumption to fill: the arms, the measure, and the place.
_Reads = Callable[[ReportInput, tuple[str, ...]], tuple[tuple[str, ...], str, str]]


def _assumed_resolver(
    inner: _Family, reads: _Reads, *, counted: bool
) -> Callable[[ReportInput, tuple[str, ...], str], Figure]:
    """A separation family read under an assumed count: ``assumed.<cases>.`` (``counted``) or ``assumed.share.``."""

    def resolve_assumed(report_input: ReportInput, values: tuple[str, ...], path: str) -> Figure:
        assumed = _assumed_count(path, values[0]) if counted else None
        rest = values[1:] if counted else values
        arms, key, where = reads(report_input, rest)
        figure = inner.resolve(_assumed_input(report_input, assumed, arms, key, where, path), rest, path)
        if isinstance(figure.value, str) and figure.kind == "text" and path.endswith(".basis"):
            how = (
                f"{assumed} cases"
                if assumed is not None
                else "the arm's own distinct cases times the slice's traffic share"
            )
            own = f"from {_COUNT_SOURCES['own']}"
            said = figure.value.replace(own, f"from an assumed count ({how})")
            return replace(figure, value=said if said != figure.value else f"{figure.value}; the count assumed: {how}")
        return figure

    return resolve_assumed


def _stripped(slot: _Slot, prefix: int) -> _Slot:
    """An inner family's slot, its options read without the assumption's own values before it."""
    if not isinstance(slot, _Ids) or not prefix:
        return slot
    options = slot.options
    return _Ids(slot.name, lambda report_input, prior: options(report_input, prior[prefix:]))


def _criterion_reads(report_input: ReportInput, values: tuple[str, ...]) -> tuple[tuple[str, ...], str, str]:
    criterion_id, arm_id, where, _field = values
    return (arm_id,), _criterion(report_input, criterion_id).measure, where


#: Each separation family an assumption reads, with what its values name.
_ASSUMABLE: tuple[tuple[_Family, _Reads], ...] = (
    (_SEPARATION_FAMILIES[0], lambda _ri, values: ((values[0],), values[1], values[2])),
    (_SEPARATION_FAMILIES[1], lambda _ri, values: ((values[0], values[1]), values[2], values[3])),
    (_SEPARATION_FAMILIES[2], lambda _ri, values: ((values[0], values[1]), values[2], values[3])),
    (_SEPARATION_FAMILIES[3], _criterion_reads),
    (_SEPARATION_FAMILIES[4], lambda _ri, values: ((values[1],), values[2], values[3])),
)


def _assumed_family(inner: _Family, reads: _Reads, *, counted: bool) -> _Family:
    head: tuple[_Slot, ...] = (_Word("assumed"), _Number("<cases>")) if counted else (_Word("assumed.share"),)
    how = (
        "as if each slice stating no count of its own held `<cases>` cases"
        if counted
        else "as if each slice stating no count of its own held the arm's own distinct cases times the slice's traffic share"
    )
    return _family_of(
        *head,
        *(_stripped(slot, 1 if counted else 0) for slot in inner.slots),
        what=f"{inner.form()} read {how}; refused overall, and at a slice where every figure states its count",
        resolve=_assumed_resolver(inner, reads, counted=counted),
        derived=True,
        derived_note=_ASSUMED_NOTE,
    )


#: The separation families read under an assumed count, each by a number of cases and by traffic share.
_ASSUMED_FAMILIES: tuple[_Family, ...] = tuple(
    _assumed_family(inner, reads, counted=counted) for counted in (True, False) for inner, reads in _ASSUMABLE
)


def assumable(report_input: ReportInput, arms: Sequence[str], key: str, where: str) -> bool:
    """Whether an assumed count would fill something at a separation key's place: it is a slice, and one of ``arms``
    states a mean on ``key`` there and no count.

    :param report_input: The report input.
    :param arms: The arms, by id.
    :param key: The measure or judged dimension, by key.
    :param where: The place, as ``<where>`` spells it.
    :return: Whether an ``assumed.`` key reads there.
    """
    if where == _OVERALL:
        return False
    held = [_held_where(report_input, arm, key, where) for arm in arms]
    return any(one is not None and one.count is None for one in held)


__all__ = [
    "assumable",
    "criterion_wheres",
    "separation_wheres",
    "passed_aspects",
]
