"""How likely luck is for one comparison a bundle holds: the figure it is called by, or its own off its per-case values.

The one reader of it: the analyst's report input states a contrast's luck from here, and code's own page of the same
bundle does too, so the two pages never give one gap two figures, or withhold it on one and print it on the other. The
parts of an arm's cost are read here as well, over the counts the cost's own comparison is (:func:`cost_observations`),
so a cost whose luck is withheld never has it printed for a part.
"""

from __future__ import annotations

import math
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Literal

from threetears.evals.analysis.bundle.comparisons import unknown_passes_of
from threetears.evals.analysis.bundle.schema import (
    FLOOR_COST_MEASURE,
    AnalysisContextBundle,
    ArmCases,
    ComparisonFamily,
    FamilyComparison,
    FloorContrast,
    UnknownPasses,
)
from threetears.evals.analysis.luck import LUCK_EDGE, luck_misled, luck_p, luck_range, paired_luck
from threetears.evals.analysis.shown import fewest_apart
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA, ReadingCounts, contrast_cases, covering_interval
from threetears.evals.kernel.numbers import round_half_even

__all__ = [
    "Observations",
    "cells_failed",
    "cells_left_out",
    "cells_read",
    "cells_unknown",
    "comparison_luck",
    "cost_observations",
    "decided_family",
    "luck_called",
    "luck_figured_once",
    "luck_over_rigs",
    "luck_read",
    "luck_unclaimed",
    "luck_unread",
]

#: How many trials each per-case value averages, the control's and the arm's; None where not recorded.
type Observations = tuple[Sequence[int], Sequence[int]] | None

#: One paired gap's luck and likely range, by which of the two it is, a range's edge, and its two sides' values.
type _Figured = dict[tuple[str | float | tuple[float, ...], ...], Any]

_FIGURED: ContextVar[_Figured | None] = ContextVar("luck_figured", default=None)


@contextmanager
def luck_figured_once() -> Iterator[None]:
    """Figure each paired gap's luck once, however many places of one page state it.

    A page states one gap's luck in its tables, its rows, its charts and its sentences, and working it
    out afresh for each is most of what a page of several arms costs. Each is a pure function of the gap's values, so
    what a page says does not change, only how often it is worked out. The figures are kept while the context is open
    and dropped when it closes, an exception's included, so none outlives the page; an inner context shares the outer's.

    :return: A context manager; used as a decorator, one context per call.
    """
    if _FIGURED.get() is not None:
        yield
        return
    token = _FIGURED.set({})
    try:
        yield
    finally:
        _FIGURED.reset(token)


def _luck(control: Sequence[float], arm: Sequence[float]) -> float | None:
    figured = _FIGURED.get()
    if figured is None:
        return luck_p(control, arm, paired=True)
    key = ("luck", tuple(control), tuple(arm))
    if key not in figured:
        figured[key] = luck_p(control, arm, paired=True)
    held: float | None = figured[key]
    return held


def _range(control: Sequence[float], arm: Sequence[float], edge: float) -> tuple[float, float] | None:
    figured = _FIGURED.get()
    if figured is None:
        return luck_range(control, arm, paired=True, edge=edge)
    key = ("range", edge, tuple(control), tuple(arm))
    if key not in figured:
        figured[key] = luck_range(control, arm, paired=True, edge=edge)
    held: tuple[float, float] | None = figured[key]
    return held


def comparison_luck(aspect: AnalysisContextBundle, comparison: FamilyComparison) -> dict[str, Any]:
    """What a contrast holds of luck, which every word a page says of its change is chosen by.

    **One the campaign is decided on** holds the figure it is called by (``p_adjusted``: how often luck alone would give a
    gap that big somewhere among all of them, over every look), the interval it is called on, and how many were read
    together (``luck_over``). So a word, a range, a verdict and a gate read one figure and cannot part. **A lead**
    (``lead``) holds its own luck (:func:`luck_read`), as if it were the only one, with its range at 95%, and is called
    nothing by it, and so does one the campaign is decided on that is left untested. **A quick comparison's** holds the luck
    its evidence is called at and the interval it is called on (``FamilyComparison.bet_luck``, ``luck_at_most``): a ceiling
    over every read it may have, so it too is under 5% exactly where the row is called. Where no bet reads it, or one that
    leans toward the side its question asks about, it holds its own, and the row's verdict is what calls it. A reading its
    question is not asked of is a lead, a pass rate beside the check it is asked of among them: that row is called nothing,
    however rare its gap.

    No luck is held on a comparison nothing is claimed of, and ``luck_withheld`` says why: one a campaign waits on, one that
    came late, one past the last look planned, one read without its campaign's other aspects, one whose every case changed by
    the same amount, which its test cannot read, one the trials the setup lost leave open, and a quick comparison's whose
    cases disagree; nor where the measure declares
    no range and the side the gap favours failed some of the trials it leaves out (:func:`luck_unclaimed`).

    A comparison carries its per-case values, and how many observations each averages. A bundle stored before every paired
    comparison did holds them only where the reading declares a range: cost declares none, and its values are then the
    floor contrast's on the same arm; and how many trials each value averages is then the pass rate's own count, every
    trial of the arm on the case.
    """
    decided = decided_family(aspect)
    held = _values_luck(aspect, comparison, LUCK_EDGE if decided is None else SIGNIFICANCE_ALPHA)
    if comparison.held_back in ("unfinished", "late") or (
        decided is None and comparison.held_back in ("lost", "disagree")
    ):
        return luck_unread(held, comparison.held_back)
    if decided is None and _unasked(aspect, comparison):
        held = {**held, "lead": True}
    if decided is None and (comparison.bet_luck is not None or comparison.held_back == "unread"):
        return _as_bet(held, comparison)
    tested = comparison.p_raw is not None or comparison.evidence_better is not None
    if decided is None and not tested and comparison.verdict == "not_separated":
        # No bet reads a measure that declares no range, and no test can where every case of it moved alike.
        return luck_unread(held, "constant")
    if decided is not None and _place(comparison) in map(_place, decided.comparisons):
        held = _as_called(held, comparison, decided)
    elif decided is not None:
        held = {**held, "lead": True}
    if not comparison.failed_left_out:
        return held
    sides = (comparison.control, comparison.contrast)
    return luck_unclaimed(held, comparison.unread_left_out or (0, 0), (sides[0].n_ran, sides[1].n_ran))


def decided_family(aspect: AnalysisContextBundle) -> ComparisonFamily | None:
    """The comparisons of an aspect its campaign is decided on (:mod:`~threetears.evals.analysis.shown`); None on a quick
    comparison, whose evidence decides it, and where the aspect compares nothing."""
    return next((one for one in aspect.multiple_comparisons.families if one.decided_by is not None), None)


def _unasked(aspect: AnalysisContextBundle, comparison: FamilyComparison) -> bool:
    """Whether a quick comparison's question is decided on another reading than this one's, or on one no test could read."""
    if comparison.verdict == "untested":
        return True
    primary = next((one.primary for one in aspect.multiple_comparisons.families if comparison in one.comparisons), None)
    return primary is not None and (comparison.name != primary or comparison.reading == "trial")


def _as_bet(held: Mapping[str, Any], comparison: FamilyComparison) -> dict[str, Any]:
    """The luck a quick comparison's row is called by (``FamilyComparison.bet_luck``) and its interval, in place of its own
    (``held``), which would read its cases once as if nobody had looked before."""
    found = {**_level(held), "luck": comparison.bet_luck, "luck_range": comparison.interval, "luck_at_most": True}
    if held.get("lead") or comparison.reading == "trial":
        # A quick question is asked of a check, and a pass rate that is that check case for case is no row of its own.
        found["lead"] = True
    unknown = held.get("unknown_passes")
    if unknown is None:
        return found
    opposed = unknown["opposed"] or comparison.held_back == "unread"
    if opposed:
        # With no way shown, how often luck alone would give it is no question to answer.
        found |= {"luck": None, "luck_range": None}
    return {**found, "unknown_passes": {**unknown, "luck_without": comparison.bet_luck_read, "opposed": opposed}}


def _place(comparison: FamilyComparison) -> tuple[str, str, str, str | None]:
    """Which comparison of its aspect one is: its reading and its arm, under its rig."""
    arm = comparison.contrast
    return comparison.reading, comparison.name, arm.variant_key, arm.apparatus_class_id


def _as_called(held: Mapping[str, Any], comparison: FamilyComparison, family: ComparisonFamily) -> dict[str, Any]:
    """The luck a comparison the campaign is decided on is called by, in place of its own (``held``)."""
    if family.look_alpha == 0:
        return luck_unread(held, "spent")
    if comparison.held_back == "lost":
        return luck_unread(held, "lost")
    if family.family_size == 0:
        return luck_unread(held, "alone")
    if held.get("luck_withheld") is not None:
        return dict(held)
    if comparison.p_adjusted is None:
        # No test read it: none can where every case of a measure with no range moved alike, and one untested says why.
        return {**held, "lead": True} if comparison.verdict == "untested" else luck_unread(held, "constant")
    found = luck_called(
        held,
        figure=comparison.p_adjusted,
        alone=comparison.p_raw,
        ends=comparison.interval,
        over=family.family_size,
        turned_round=comparison.held_back == "unread",
    )
    if comparison.basis == "sign_flip" and comparison.sample is not None and family.interval_level is not None:
        found["needs_cases"] = fewest_apart(1.0 - family.interval_level)
        found["apart_on"] = sum(before != after for before, after in zip(*comparison.sample, strict=True))
    return found


def luck_called(
    held: Mapping[str, Any],
    *,
    figure: float,
    alone: float | None,
    ends: tuple[float, float] | None,
    over: int,
    turned_round: bool,
) -> dict[str, Any]:
    """A contrast's luck where the campaign is decided on it: the figure and the interval it is called by, in place of its
    own.

    :param held: What it holds of its own luck (:func:`luck_read`).
    :param figure: How often luck alone would give its gap somewhere among all the campaign is decided on.
    :param alone: How often luck alone would give it, by its own test.
    :param ends: The interval it is called on.
    :param over: How many are read together.
    :param turned_round: Whether the trials nobody could read could turn its gap round.
    :return: The contrast's fields.
    """
    found = {**_level(held), "luck": figure, "luck_range": ends, "luck_over": over}
    unknown = held.get("unknown_passes")
    if unknown is None:
        return found
    without = unknown["luck_without"]
    # What the trials that were read come to alone, corrected as the figure is: the rest is what the unread ones changed.
    if without is not None and alone:
        without = min(1.0, without * figure / alone)
    opposed = unknown["opposed"] or turned_round
    if opposed:
        # With no way shown, how often luck alone would give it is no question to answer.
        found |= {"luck": None, "luck_range": None}
    return {**found, "unknown_passes": {**unknown, "luck_without": without, "opposed": opposed}}


def luck_unread(held: Mapping[str, Any], why: str) -> dict[str, Any]:
    """A contrast's luck where nothing is claimed of it: the control's level it holds, and why no figure is given.

    :param held: What it holds of luck; empty where its cases were never paired, which hides none of this.
    :param why: Why, as ``Contrast.luck_withheld`` says it.
    :return: The contrast's fields.
    """
    return {**_level(held), "luck_withheld": why}


def _level(held: Mapping[str, Any]) -> dict[str, Any]:
    return {name: held[name] for name in ("baseline", "baseline_n_cases") if name in held}


def luck_unclaimed(held: Mapping[str, Any], left_out: tuple[int, int], ran: tuple[int, int]) -> dict[str, Any]:
    """What a contrast holds of luck, once the side it favours has failed trials on a measure that declares no range.

    Nothing bounds what those would have read, so they could turn the gap round whatever the rest came to: the contrast
    gives no luck and no likely range, and says which trials are the reason, as one on a declared range does where its
    unread trials turn it round (``opposed``).

    :param held: What the trials that were read hold (:func:`luck_read`).
    :param left_out: The control's trials and the arm's that were not read on it.
    :param ran: The trials each ran.
    :return: The contrast's fields; ``held`` where it gives no luck already.
    """
    if "luck" not in held:
        return dict(held)
    return {
        **held,
        "luck": None,
        "luck_range": None,
        "unknown_passes": {
            "arm": left_out[1],
            "arm_ran": ran[1],
            "control": left_out[0],
            "control_ran": ran[0],
            "luck_without": held["luck"],
            "opposed": True,
        },
    }


def _values_luck(aspect: AnalysisContextBundle, comparison: FamilyComparison, edge: float) -> dict[str, Any]:
    """What a contrast's per-case values hold of luck, the trials it leaves out aside, its range at ``edge``."""
    floors = [one for one in aspect.floor_contrasts if one.contrast.variant_key == comparison.contrast.variant_key]
    every = _every_trial(floors)
    if comparison.sample is not None:
        return luck_read(comparison.sample, comparison.case_observations or every, comparison.unknown_passes, edge=edge)
    same = (one for one in floors if (one.reading, one.name) == (comparison.reading, comparison.name))
    floor = next(same, None)
    if floor is None or floor.test != "paired":
        return {}
    return luck_read(floor.case_values, floor.case_observations or every, floor.unknown_passes, edge=edge)


def _every_trial(floors: Sequence[FloorContrast]) -> Observations:
    """Every trial of the two arms on each case, as the pass rate's paired contrast counts them; None where none does."""
    return next((one.case_trials for one in floors if one.case_trials is not None and one.test == "paired"), None)


def cost_observations(aspect: AnalysisContextBundle, control: str, arm: str) -> list[Observations]:
    """How many replies each per-case cost of two arms averages: what the luck of their cost, and of any part of it, is
    read over (:func:`luck_over_rigs`).

    With a control they are its cost contrast's, held whether or not the question asks about cost; with none, the arms'
    own cells'.

    :param aspect: The aspect's evidence.
    :param control: The variant key of the arm read against.
    :param arm: The compared arm's.
    :return: One entry per rig both ran under; empty where the bundle compares no cost of theirs.
    """
    floors = [
        one
        for one in aspect.floor_contrasts
        if (one.control.variant_key, one.contrast.variant_key) == (control, arm) and one.test == "paired"
    ]
    costs = [one for one in floors if (one.reading, one.name) == ("measure", FLOOR_COST_MEASURE)]
    if costs:
        return [one.case_observations or _every_trial(floors) for one in costs]
    cells = aspect.multiple_comparisons.arm_cases
    return [
        cells_read((first, second), "measure", FLOOR_COST_MEASURE)[1]
        for first in cells
        for second in cells
        if (first.variant_key, second.variant_key) == (control, arm)
        and first.apparatus_class_id == second.apparatus_class_id
        and all(FLOOR_COST_MEASURE in cell.values.get("measure", {}) for cell in (first, second))
    ]


def cells_read(
    cells: tuple[ArmCases, ArmCases], kind: Literal["trial", "measure", "judged"], name: str
) -> tuple[tuple[list[float], list[float]], tuple[list[int], list[int]], bool]:
    """Two arms' cells on a reading both hold, case by case.

    :param cells: The cell read against, and the compared one.
    :param kind: The kind of reading.
    :param name: Its key.
    :return: Each side's values, how many observations each averages, and whether the two are one-to-one, over the cases
        a contrast reads (:func:`~threetears.evals.analysis.stats.contrast_cases`).
    """
    theirs, ours = (
        {case: read for case, read in zip(cell.cases, cell.values[kind][name], strict=True) if read is not None}
        for cell in cells
    )
    before, after, paired = contrast_cases(theirs, ours)
    return (
        ([theirs[case][0] for case in before], [ours[case][0] for case in after]),
        ([theirs[case][1] for case in before], [ours[case][1] for case in after]),
        paired,
    )


def cells_unknown(
    cells: tuple[ArmCases, ArmCases],
    kind: Literal["trial", "measure", "judged"],
    name: str,
    *,
    ends: tuple[float, float] | None,
) -> UnknownPasses | None:
    """The trials of two arms' cells a reading holds nothing of, and its values with every one of them at each end of its
    scale; None where neither cell holds one.

    :param cells: The cell read against, and the compared one.
    :param kind: The kind of reading.
    :param name: Its key.
    :param ends: What an unread trial counts as at its worst and at its best
        (:func:`~threetears.evals.analysis.bundle.comparisons.unread_ends`); None where nothing bounds it.
    """
    if ends is None:
        return None
    return unknown_passes_of(*(_reading_counts(cell, kind, name, ends) for cell in cells))


def cells_left_out(
    cells: tuple[ArmCases, ArmCases], kind: Literal["trial", "measure", "judged"], name: str
) -> tuple[int, int] | None:
    """How many trials of two arms' cells were not read on a reading whose scale has no ends, and so are left out.

    :param cells: The cell read against, and the compared one.
    :param kind: The kind of reading.
    :param name: Its key.
    :return: The first's and the second's; None where every one was read.
    """
    first, second = (sum(cell.unknown_passes.get(kind, {}).get(name, ())) for cell in cells)
    return (first, second) if first or second else None


def cells_failed(
    cells: tuple[ArmCases, ArmCases],
    kind: Literal["trial", "measure", "judged"],
    name: str,
    *,
    favoured: Literal[0, 1] | None,
) -> int:
    """How many trials of two arms' cells the candidate failed on a reading whose scale has no ends, where the side the
    gap favours failed some (:func:`luck_unclaimed`).

    :param cells: The cell read against, and the compared one.
    :param kind: The kind of reading.
    :param name: Its key.
    :param favoured: Which of the two the gap favours; None where it favours neither.
    :return: Both sides' together; 0 where the favoured side failed none.
    """
    if kind == "trial" or favoured is None:
        return 0
    failed = [cell.failed_left_out.get(kind, {}).get(name, 0) for cell in cells]
    return sum(failed) if failed[favoured] else 0


def _reading_counts(
    cell: ArmCases, kind: Literal["trial", "measure", "judged"], name: str, ends: tuple[float, float]
) -> ReadingCounts:
    """A cell's trials on a reading per case, as counts."""
    read = zip(cell.cases, cell.values[kind][name], strict=True)
    unknown = cell.unknown_passes.get(kind, {}).get(name, [0] * len(cell.cases))
    return ReadingCounts(
        graded={case: (_total(*one), one[1]) for case, one in read if one is not None},
        unknown={case: count for case, count in zip(cell.cases, unknown, strict=True) if count},
        ran=cell.ran or 0,
        ends=ends,
    )


def _total(mean: float, count: int) -> float:
    """What ``count`` observations of ``mean`` add up to: the whole number of passes a share is of, where it is one."""
    total = mean * count
    whole = float(round_half_even(total, 0))
    return whole if math.isclose(total, whole, rel_tol=0.0, abs_tol=1e-9) else total


def _withheld(observations: Observations) -> bool:
    """Whether a paired gap's luck is withheld: its two sides average too different numbers of trials."""
    return observations is not None and luck_misled(*observations)


def luck_over_rigs(
    sample: tuple[Sequence[float], Sequence[float]], observations: Sequence[Observations]
) -> float | None:
    """How often luck alone would give a paired gap, exactly where :func:`luck_read` states it, for a gap whose other
    figures nobody prints. Its values may have been read under several rigs: it is withheld where any rig would
    withhold it, since the values average every rig's trials together.

    :param sample: The control's and the arm's per-case values, aligned.
    :param observations: How many trials each value averages, one entry per rig; empty where not recorded, which
        withholds nothing.
    :return: The luck; None for no case, and where it is withheld under any rig.
    """
    if any(_withheld(counts) for counts in observations):
        return None
    return _luck(*sample)


def luck_read(
    sample: tuple[Sequence[float], Sequence[float]] | None,
    observations: Observations,
    unknown: UnknownPasses | None = None,
    *,
    edge: float = LUCK_EDGE,
) -> dict[str, Any]:
    """How often luck alone would give a paired gap (:func:`luck_p`), how big the gap could be (:func:`luck_range`), and
    the control's mean over the cases both read, as a contrast holds them; or why the first two are withheld.

    **Where some trial was not read on it**, both cover it with every such trial at either end of the reading's scale
    (:func:`~threetears.evals.analysis.luck.paired_luck`), so no word a page chooses by them is stronger than the trials
    bear whatever the unread ones held.

    :param sample: The control's and the arm's per-case values, aligned; None where the arms were not paired, or the
        values are not held.
    :param observations: How many trials each value averages, on each side; None where not recorded, which withholds
        nothing.
    :param unknown: The contrast's unread trials, where there are any.
    :param edge: The luck its range leaves out zero at: a quick comparison's words turn at 10%, and a campaign's at 5%.
    :return: The contrast's fields, empty for no sample.
    """
    if sample is None or not sample[0]:
        return {}
    control, arm = sample
    base = {"baseline": math.fsum(control) / len(control), "baseline_n_cases": len(control)}
    counted = unknown if unknown is not None and unknown.paired else None
    read = paired_luck(
        sample,
        trials=observations if counted is None else counted.case_trials,
        both_ways=None if counted is None else (counted.at_worst, counted.at_best),
        luck=_luck,
    )
    if read.misled:
        return {**base, "luck_withheld": "repeats"}
    held = {**base, "luck": read.p, "luck_range": covering_interval([_range(*each, edge) for each in read.sides])}
    if counted is None:
        return held
    return {
        **held,
        "unknown_passes": {
            "arm": counted.contrast,
            "arm_ran": counted.contrast_ran,
            "control": counted.control,
            "control_ran": counted.control_ran,
            "luck_without": _luck(control, arm),
            "opposed": read.opposed,
        },
    }
