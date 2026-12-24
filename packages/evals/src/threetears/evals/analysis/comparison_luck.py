"""How likely luck is for one comparison a bundle holds, read off its per-case values.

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

from threetears.evals.analysis.bundle.comparisons import gap_way, unknown_passes_of
from threetears.evals.analysis.bundle.schema import (
    FLOOR_COST_MEASURE,
    AnalysisContextBundle,
    ArmCases,
    FamilyComparison,
    FloorContrast,
    UnknownPasses,
)
from threetears.evals.analysis.luck import LUCK_EDGE, luck_misled, luck_p, luck_range
from threetears.evals.kernel.numbers import round_half_even
from threetears.evals.analysis.stats import ReadingCounts, contrast_cases, covering_interval

__all__ = [
    "Observations",
    "cells_failed",
    "cells_left_out",
    "cells_read",
    "cells_unknown",
    "comparison_luck",
    "cost_observations",
    "luck_figured_once",
    "luck_over_rigs",
    "luck_read",
    "luck_unclaimed",
]

#: How many trials each per-case value averages, the control's and the arm's; None where not recorded.
type Observations = tuple[Sequence[int], Sequence[int]] | None

#: One paired gap's luck and likely range, by which of the two it is and its two sides' values.
type _Figured = dict[tuple[str, tuple[float, ...], tuple[float, ...]], Any]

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


def _range(control: Sequence[float], arm: Sequence[float]) -> tuple[float, float] | None:
    figured = _FIGURED.get()
    if figured is None:
        return luck_range(control, arm, paired=True)
    key = ("range", tuple(control), tuple(arm))
    if key not in figured:
        figured[key] = luck_range(control, arm, paired=True)
    held: tuple[float, float] | None = figured[key]
    return held


def comparison_luck(aspect: AnalysisContextBundle, comparison: FamilyComparison) -> dict[str, Any]:
    """What a contrast holds of luck (:func:`luck_read`), from its per-case values; no luck where its measure declares no
    range and the side it favours failed some of the trials it leaves out (:func:`luck_unclaimed`).

    A comparison carries them, and how many observations each averages. A bundle stored before every paired comparison
    did holds them only where the reading declares a range: cost declares none, and its values are then the floor
    contrast's on the same arm; and how many trials each value averages is then the pass rate's own count, every trial
    of the arm on the case.
    """
    held = _values_luck(aspect, comparison)
    if not comparison.failed_left_out:
        return held
    sides = (comparison.control, comparison.contrast)
    return luck_unclaimed(held, comparison.unread_left_out or (0, 0), (sides[0].n_ran, sides[1].n_ran))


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


def _values_luck(aspect: AnalysisContextBundle, comparison: FamilyComparison) -> dict[str, Any]:
    """What a contrast's per-case values hold of luck, the trials it leaves out aside."""
    floors = [one for one in aspect.floor_contrasts if one.contrast.variant_key == comparison.contrast.variant_key]
    every = _every_trial(floors)
    if comparison.sample is not None:
        return luck_read(comparison.sample, comparison.case_observations or every, comparison.unknown_passes)
    same = (one for one in floors if (one.reading, one.name) == (comparison.reading, comparison.name))
    floor = next(same, None)
    if floor is None or floor.test != "paired":
        return {}
    return luck_read(floor.case_values, floor.case_observations or every, floor.unknown_passes)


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
) -> dict[str, Any]:
    """How often luck alone would give a paired gap (:func:`luck_p`), how big the gap could be (:func:`luck_range`), and
    the control's mean over the cases both read, as a contrast holds them; or why the first two are withheld.

    **Where some trial was not read on it**, both are read with every such trial of the arm at the reading's
    worst and of the control at its best, and the reverse: the luck is the larger and the range covers both. Where the
    two run opposite ways and luck is unlikely to give one of them, there is no luck to give (``opposed``): it is how
    often chance would give a gap that way, and no way is shown. Where luck would give either, no gap is clear however
    they are counted, and the larger luck says so. So no word a page chooses by them is stronger than the trials bear
    whatever the unread ones held.

    :param sample: The control's and the arm's per-case values, aligned; None where the arms were not paired, or the
        values are not held.
    :param observations: How many trials each value averages, on each side; None where not recorded, which withholds
        nothing.
    :param unknown: The contrast's unread trials, where there are any.
    :return: The contrast's fields, empty for no sample.
    """
    if sample is None or not sample[0]:
        return {}
    control, arm = sample
    base = {"baseline": math.fsum(control) / len(control), "baseline_n_cases": len(control)}
    if unknown is not None and unknown.paired:
        if _withheld(unknown.case_trials):
            return {**base, "luck_withheld": "repeats"}
        both_ways = (unknown.at_worst, unknown.at_best)
        ways = {gap_way(*sides) for sides in both_ways}
        lucks = [luck for sides in both_ways if (luck := _luck(*sides)) is not None]
        opposed = len(ways) > 1 and (len(lucks) < len(both_ways) or min(lucks) <= LUCK_EDGE)
        return {
            **base,
            "luck": max(lucks) if lucks and not opposed else None,
            "luck_range": covering_interval([_range(*sides) for sides in both_ways]),
            "unknown_passes": {
                "arm": unknown.contrast,
                "arm_ran": unknown.contrast_ran,
                "control": unknown.control,
                "control_ran": unknown.control_ran,
                "luck_without": _luck(control, arm),
                "opposed": opposed,
            },
        }
    if _withheld(observations):
        return {**base, "luck_withheld": "repeats"}
    return {**base, "luck": _luck(control, arm), "luck_range": _range(control, arm)}
