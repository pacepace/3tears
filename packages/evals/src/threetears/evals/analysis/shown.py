"""Which gaps of a campaign are shown: the one rule that calls a version better or worse, over every row it is decided on.

**What "shown" means** (owner ruling, 2026-12-24). Better or worse by more than luck, on the cases tested: of campaigns
whose two versions behave alike on every case, at most 1 in 20 calls any row at all, however many rows it is decided on
and however often it was read. It says nothing of cases the bank does not hold.

**The rule.** A row is one deciding reading, one candidate, one aspect. Each brings how often luck alone would give its gap,
by the test its values allow (:func:`~threetears.evals.analysis.luck.paired_luck` on a yes/no reading over the same cases;
its own valid test's p elsewhere), and the part of the 1 in 20 this read of its aspect may spend
(:func:`~threetears.evals.analysis.significance.read_share`). Its **figure** is the luck over that part, corrected by Holm
over every row of the campaign: how often luck alone would give a gap this big somewhere among them. It is read against 5%
at every read, so a word, a verdict and a gate that read one figure cannot part.

**Why the bound holds.** Dividing by the read's part is testing at that part of the level, and a row's parts add up to at
most one over every read of its aspect. Holm's first false call needs a true row's figure under the level shared over the
true rows, whatever the rows' tests and however they depend on each other. An aspect read again moves its own rows alone.

**The interval beside a call** is the row's own test turned around: every gap it does not reject at :attr:`Call.edge`. The
edge is the level the last row Holm looked at was read at, one level for every row of a read, so it leaves out zero exactly
where the row is called. A row whose test fixes its level before Holm runs (``tuned``, the bounded bet) is read at its
even share of the level instead, and its figure is never less than that share makes it: that can only withhold a call Holm
would make, and leaves its figure, its call and its interval saying one thing.

**Every row the campaign named or launched is in the family from the first read**
(:mod:`~threetears.evals.analysis.bundle.counted`), with a luck of 1 while it can claim nothing: it holds no result yet, a
run it reads has not finished, its result was archived or taken out, its repeats are uneven, or trials could turn its gap
round. A row's figure only falls as the others' lucks do, so what is called while some stand at 1 is still called at the
end, and reading as each result arrives calls no more by luck than reading once. Leaving a row out would: it would be read
as if nobody had asked it.

**A row that came late is out of it** (``late``): under a plan of looks the 1 in 20 was already spent, so it is called
nothing, and moves no other row. With no plan it joins, and the 1 in 20 is no longer the most the campaign could call by
luck: the rows read before it came were read against fewer. A campaign states :func:`called_at_most` instead.

**What never comes here.** "No worse than a margin", an equivalence, a floor and a guardrail are claims about the mean, each
read by its own test beside the family (:mod:`~threetears.evals.analysis.luck` says why).
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Sequence
from typing import Literal, NamedTuple

from threetears.evals.analysis.luck import PairedLuck, Sides, gap_way, paired_luck, too_few_cases
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA, holm_adjust

__all__ = [
    "Alone",
    "Call",
    "HeldBack",
    "Row",
    "by_its_own_test",
    "by_sign_flip",
    "call_rows",
    "called_at_most",
    "fewest_apart",
    "flip_interval",
    "step_edge",
    "tuned_edge",
]

#: Why a row can claim nothing, whatever its gap: its two sides average too different numbers of trials on some cases
#: (``repeats``), the trials nobody could read could turn the gap round (``unread``), the trials the setup lost could
#: close it (``lost``), the side it favours failed trials nothing bounds (``failed``), a run it reads has not finished
#: (``unfinished``), or its arm or its aspect came after the campaign's first comparison could be read (``late``).
HeldBack = Literal["repeats", "unread", "lost", "failed", "unfinished", "late"]


class Alone(NamedTuple):
    """One row's own luck, before any other row is looked at.

    :ivar luck: How often luck alone would give its gap; 1 where it is held back.
    :ivar held_back: Why it can claim nothing; None where it can.
    :ivar paired: What the sign-flip read, None where the row brought its own test's luck.
    """

    luck: float
    held_back: HeldBack | None
    paired: PairedLuck | None


def by_sign_flip(
    samples: Sides,
    *,
    trials: tuple[Sequence[int], Sequence[int]] | None,
    both_ways: tuple[Sides, Sides] | None,
    lost_open: bool,
    most: float,
) -> Alone:
    """The luck of a yes/no reading over the same cases on both sides, by the paired sign-flip.

    :param samples: The control's per-case shares and the arm's, aligned.
    :param trials: How many trials each share is over, by side.
    :param both_ways: The two sides with the trials nobody could read at either end; None where every one was read.
    :param lost_open: Whether the trials the setup lost could close the gap.
    :param most: The most luck any row of its read is called at, past which nothing needs holding back.
    :return: It.
    """
    paired = paired_luck(samples, trials=trials, both_ways=both_ways)
    if paired.p is None:
        return Alone(1.0, "repeats" if paired.misled else "unread", paired)
    return _unless_held(paired.p, (samples, *paired.sides), lost_open, most, paired)


def by_its_own_test(luck: float, readings: Sequence[Sides], *, lost_open: bool, most: float) -> Alone:
    """The luck of a row the sign-flip is not licensed for, by the test it has.

    :param luck: The test's p, the largest over ``readings``.
    :param readings: The two sides, with the trials nobody could read left out and at either end.
    :param lost_open: As :func:`by_sign_flip` takes it.
    :param most: As :func:`by_sign_flip` takes it.
    :return: It.
    """
    return _unless_held(luck, readings, lost_open, most, None)


def _unless_held(
    luck: float, readings: Sequence[Sides], lost_open: bool, most: float, paired: PairedLuck | None
) -> Alone:
    held: HeldBack | None = None
    if luck <= most:
        held = "unread" if len({gap_way(*sides) for sides in readings}) > 1 else "lost" if lost_open else None
    return Alone(1.0 if held else luck, held, paired)


def flip_interval(paired: PairedLuck, edge: float) -> tuple[float, float] | None:
    """Every difference between two pass shares the sign-flip does not reject at ``edge``: all of them where the cases are
    too few for it to reject any, and None where every case moved alike, so there is no spread to turn around."""
    if any(too_few_cases(len(control), edge) for control, _ in paired.sides):
        return -1.0, 1.0
    return paired.range_at(edge)


class Row(NamedTuple):
    """One row a campaign is decided on.

    :ivar luck: How often luck alone would give its gap, by its own test; 1 where it can claim nothing.
    :ivar share: The part of the 1 in 20 this read of its aspect may spend, 0 past the last read planned.
    :ivar tuned: Whether its test fixes the level it is read at before Holm runs (:func:`tuned_edge`).
    """

    luck: float
    share: float
    tuned: bool = False


class Call(NamedTuple):
    """What a row comes to over its campaign.

    :ivar figure: How often luck alone would give a gap this big somewhere among the campaign's rows, over every read.
    :ivar shown: Whether that is 5% or less.
    :ivar edge: The two-sided level its interval is read at; None where this read may spend nothing.
    """

    figure: float
    shown: bool
    edge: float | None


def call_rows(rows: Sequence[Row]) -> list[Call]:
    """Every row of one campaign called together.

    :param rows: The rows it is decided on, held-back ones included. Leave none out: each counts against the rest.
    :return: One call per row, in order.
    """
    calls = []
    for row, figure in zip(rows, _figures(rows), strict=True):
        edge = None
        if row.share and row.tuned:
            edge, figure = tuned_edge(row.share, len(rows)), max(figure, min(1.0, row.luck / row.share * len(rows)))
        elif row.share:
            edge = step_edge(row.share, rows)
        calls.append(Call(figure, figure <= SIGNIFICANCE_ALPHA, edge))
    return calls


def _figures(rows: Sequence[Row]) -> list[float]:
    """Each row's luck over what its read may spend, corrected by Holm over all of them."""
    return holm_adjust([min(1.0, row.luck / row.share) if row.share else 1.0 for row in rows])


def called_at_most(over_additions: float, reads: Sequence[tuple[int | None, int | None]]) -> float:
    """The most of campaigns whose versions behave alike that call any row at all, as a page states it: the level, or, where
    rows joined after the first read with no plan, what that comes to, rounded up to a tenth of a percent and never under
    the level.

    A row is read against at least as many rows as the campaign held once it came, at every read. So the chance it is ever
    called is at most the level times what its reads may spend, over that many rows, and the chance any is, at most the
    sum of those: it holds whatever the rows' tests, however they depend on each other and however they came.

    :param over_additions: The sum, over additions, of the rows that came over those held once they had
        (:meth:`~threetears.evals.analysis.bundle.counted.Counting.over_additions`).
    :param reads: Each aspect's looks planned and taken, as :func:`~threetears.evals.analysis.significance.read_share`
        takes them. With no plan, ``j`` reads may have spent ``j/(j+1)`` of the level between them; under one, all of it.
    :return: The share of campaigns, 0 to 1.
    """
    spent = max((1.0 if planned else (taken or 1) / ((taken or 1) + 1) for planned, taken in reads), default=1.0)
    tenths = math.ceil(1000 * SIGNIFICANCE_ALPHA * spent * over_additions - 1e-9)
    return min(1.0, max(SIGNIFICANCE_ALPHA, tenths / 1000))


def fewest_apart(edge: float) -> int:
    """How many cases must come out differently on the two sides before the sign-flip can show any gap at ``edge``: under
    it, even every one of them falling one way is likelier by luck.

    :param edge: The two-sided level a row's interval is read at (:attr:`Call.edge`), above 0.
    :return: The cases.
    """
    return next(cases for cases in itertools.count(1) if not too_few_cases(cases, edge))


def step_edge(share: float, rows: Sequence[Row]) -> float:
    """The two-sided level the last row Holm looked at was read at, for a read that may spend ``share``: the level over the
    rows still standing, or over one where none is."""
    return SIGNIFICANCE_ALPHA * share / max(1, sum(1 for figure in _figures(rows) if figure > SIGNIFICANCE_ALPHA))


def tuned_edge(share: float, size: int) -> float:
    """The level a test that fixes its level in advance reads one of ``size`` rows at: its even share of what the read may
    spend, the level of Holm's first step."""
    return SIGNIFICANCE_ALPHA * share / size
