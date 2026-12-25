"""Campaigns and quick comparisons whose truth is known, called as the product calls them: what the statistics
certification counts its claims on "shown better or worse" on (``stats_certificate.py``).

Everything a claim turns on is the package's own function over drawn per-case values: a row's luck
(:func:`~threetears.evals.analysis.shown.by_sign_flip`, or its own valid test's), the part of the 1 in 20 its read may
spend, the call over every row of the campaign (:func:`~threetears.evals.analysis.shown.call_rows`), the interval beside
it, the rule for trials the setup lost, the margin's and the floor's reading, and the quick path's bet
(:func:`~threetears.evals.analysis.stats.direction_bet`). Only the versions are made up here.

Two habits keep a count honest. **Cases come in the order they are drawn, never sorted,** since a bet reads them in that
order. **Something false counts if any read shows it,** not the last alone.

Versions that "behave alike" share each case's own pass rate, which varies from case to case as real cases do; so they
are as likely to differ one way on a case as the other. Every draw is seeded by its design's name and its index alone, so
a count is reproducible.
"""

from __future__ import annotations

import math
import random
from bisect import bisect_left
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from itertools import combinations
from types import MappingProxyType
from typing import Final, Literal

from threetears.evals.analysis.bundle.counted import CountedReadings, Counting
from threetears.evals.analysis.floors import FloorReadings, RateReading, margin_reading, read_floor
from threetears.evals.analysis.luck import gap_way, luck_misled
from threetears.evals.analysis.shown import (
    Call,
    Row,
    SideTrials,
    by_its_own_test,
    by_sign_flip,
    call_rows,
    called_at_most,
    flip_interval,
    lost_trials,
    tuned_edge,
)
from threetears.evals.analysis.significance import look_parts, read_share
from threetears.evals.analysis.stats import (
    EVIDENCE_STEPS,
    INTERVAL_LEVEL,
    SIGNIFICANCE_ALPHA,
    DirectionBet,
    bet_evidence,
    bounded_difference_interval,
    bounded_separation_p,
    direction_bet,
    separation_test,
)
from threetears.evals.kernel.declaration import Floor, RateDrop

#: A yes/no share of a case's trials, a grade on the range 0 to 1, or a cost: read by the sign-flip, the bounded test and
#: the t test.
Value = Literal["pass", "score", "cost"]

_RATE_RANGE: Final = (0.0, 1.0)


def _held_to_a_share(value: float) -> float:
    return min(1.0, max(0.0, value))


def _passed(draw: random.Random, rate: float, repeats: int) -> float:
    """The share of ``repeats`` trials passed at ``rate``."""
    return sum(draw.random() < rate for _ in range(repeats)) / repeats


# --- a campaign ------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Campaign:
    """One campaign's design, and how it is read.

    :ivar says: It, in the words a claim says it in.
    :ivar rate: The versions' pass rate.
    :ivar spread: How far a case's own rate sits from it, as a standard deviation.
    :ivar repeats: Trials a case, on each version.
    :ivar cases: The cases held at each read, the reads in order.
    :ivar planned: The looks planned; None where none is.
    :ivar candidates: Versions beside the control.
    :ivar aspects: What decides each aspect, one reading an aspect.
    :ivar drop: How far the first candidate's rate lies below the control's on the first aspect; the rest behave alike.
    :ivar arriving: Whether the aspects come one at a time, each read once, and the campaign is read after each.
    :ivar choice: Whether it names no control, so every pair of its versions on every aspect is a row.
    :ivar tossed: Whether a coin says which of the first two versions passes each case, the other failing it, and a coin of
        its own whether each further one does: alike, with every case moving one way as often as versions alike can.
    """

    says: str
    rate: float = 0.5
    spread: float = 0.15
    repeats: int = 6
    cases: tuple[int, ...] = (20,)
    planned: int | None = 1
    candidates: int = 1
    aspects: tuple[Value, ...] = ("pass",)
    drop: float = 0.0
    arriving: bool = False
    choice: bool = False
    tossed: bool = False


_NINE: Final[tuple[Value, ...]] = ("pass",) * 9
#: Five cases a look, to a hundred and twenty.
_TWENTY_FOUR: Final = tuple(range(5, 121, 5))

#: The campaigns the certification counts. The ``alike`` ones cover the sizes a campaign runs at, from ten cases run once
#: to a hundred run ten times, from versions that fail nearly everything to ones that pass it, and from one deciding row
#: to nine; the ``choice`` ones name no control; the ``read`` ones are read twenty-four times with no plan, by each test a row can have.
CAMPAIGNS: Final[Mapping[str, Campaign]] = MappingProxyType(
    {
        "alike.10x1": Campaign(
            "ten cases run once, passing 50%, three candidates on three aspects",
            spread=0.0,
            repeats=1,
            cases=(10,),
            candidates=3,
            aspects=("pass",) * 3,
        ),
        "alike.20x6": Campaign(
            "twenty cases run six times, passing about 50%, three candidates on three aspects",
            candidates=3,
            aspects=("pass",) * 3,
        ),
        "alike.40x3": Campaign(
            "forty cases run three times, passing about 95%, two candidates",
            rate=0.95,
            repeats=3,
            cases=(40,),
            candidates=2,
        ),
        "alike.100x10": Campaign(
            "a hundred cases run ten times, passing about 50%, on two aspects",
            spread=0.25,
            repeats=10,
            cases=(100,),
            aspects=("pass",) * 2,
        ),
        "alike.mixed": Campaign(
            "forty cases run three times, passing about 70%, two candidates decided on a pass rate, a score and a cost",
            rate=0.7,
            repeats=3,
            cases=(40,),
            candidates=2,
            aspects=("pass", "score", "cost"),
        ),
        "choice.20x6": Campaign(
            "twenty cases run six times, passing about 50%, on three aspects",
            candidates=2,
            aspects=("pass",) * 3,
            choice=True,
        ),
        # Three pairs over seven cases, the fewest one can be called on: only where every case moved alike.
        "choice.7x1": Campaign(
            "seven cases run once, a coin saying which of two versions passes each and another whether the third does",
            repeats=1,
            cases=(7,),
            candidates=2,
            choice=True,
            tossed=True,
        ),
        "read.pass": Campaign("a pass rate, each case run six times", cases=_TWENTY_FOUR, planned=None),
        "read.score": Campaign(
            "a score of 0 to 1, each case run once", repeats=1, cases=_TWENTY_FOUR, planned=None, aspects=("score",)
        ),
        "read.cost": Campaign(
            "a skewed cost, each case run three times", repeats=3, cases=_TWENTY_FOUR, planned=None, aspects=("cost",)
        ),
        "drop.1": Campaign("one comparison", rate=0.6, drop=0.24),
        "drop.5": Campaign("five comparisons", rate=0.6, drop=0.24, aspects=("pass",) * 5),
        "drop.9": Campaign("nine comparisons", rate=0.6, drop=0.24, aspects=_NINE),
        "added.20": Campaign("twenty cases run six times", planned=None, aspects=_NINE, arriving=True),
        "added.60": Campaign("sixty cases run six times", cases=(60,), planned=None, aspects=_NINE, arriving=True),
    }
)

#: The most of campaigns whose versions behave alike that call something after nine aspects added one at a time with no
#: plan, each read once, as a page states it.
NINE_ADDED_AT_MOST: Final = called_at_most(math.fsum(1 / held for held in range(1, 10)), [(None, 1)] * 9)


def _values(draw: random.Random, design: Campaign, value: Value, drop: float) -> list[float]:
    """One case's value on the control and then on each candidate, the first of them ``drop`` below it."""
    versions = design.candidates + 1
    if design.tossed:
        first, *rest = (float(draw.random() < 0.5) for _ in range(versions - 1))
        return [first, 1.0 - first, *rest]
    if value == "cost":
        level = draw.gauss(-4.0, 1.0)
        return [
            math.fsum(draw.lognormvariate(level, 1.5) for _ in range(design.repeats)) / design.repeats
            for _ in range(versions)
        ]
    own = _held_to_a_share(design.rate + draw.gauss(0.0, design.spread))
    # A grade is one of five, from 0 to 1.
    trials = 4 * design.repeats if value == "score" else design.repeats
    return [_passed(draw, _held_to_a_share(own - drop) if version == 1 else own, trials) for version in range(versions)]


def _row(value: Value, sides: tuple[list[float], list[float]], repeats: int, share: float, rows: int) -> Row:
    """One deciding row, its luck by the test its values allow, as
    :mod:`~threetears.evals.analysis.bundle.comparisons` reads it."""
    if not share:
        return Row(1.0, 0.0)
    if value == "pass":
        trials = [repeats] * len(sides[0])
        alone = by_sign_flip(sides, trials=(trials, trials), both_ways=None, lost_open=False, most=SIGNIFICANCE_ALPHA)
        return Row(alone.luck, share)
    if value == "score":
        edge = tuned_edge(share, rows)
        p = bounded_separation_p(*sides, paired=True, value_range=_RATE_RANGE, alpha=edge)
    else:
        p = separation_test(*sides, paired=True).p
    luck = by_its_own_test(1.0 if p is None else p, [sides], lost_open=False, most=SIGNIFICANCE_ALPHA).luck
    return Row(luck, share, tuned=value == "score")


def _reads(design: Campaign, draw: random.Random) -> Iterator[tuple[list[Call], list[tuple[list[float], list[float]]]]]:
    """What every read of one campaign calls, in the order read, with each row's two sides as they stood at it."""
    held = [[list[float]() for _ in range(design.candidates + 1)] for _ in design.aspects]
    pairs = [
        (first, second)
        for first, second in combinations(range(design.candidates + 1), 2)
        if design.choice or first == 0
    ]
    decided = [(aspect, *pair) for aspect in range(len(design.aspects)) for pair in pairs]
    for look, cases in enumerate(design.cases, start=1):
        for at, (value, versions) in enumerate(zip(design.aspects, held, strict=True)):
            for _ in range(cases - len(versions[0])):
                for side, one in zip(versions, _values(draw, design, value, 0.0 if at else design.drop), strict=True):
                    side.append(one)
        sides = [(held[aspect][first], held[aspect][second]) for aspect, first, second in decided]
        share = read_share(design.planned, look)
        rows = [
            _row(design.aspects[aspect], each, design.repeats, share, len(sides))
            for (aspect, *_), each in zip(decided, sides, strict=True)
        ]
        for came in range(1, len(rows) + 1) if design.arriving else (len(rows),):
            yield call_rows(rows[:came]), sides[:came]


def pairs_ahead(name: str, index: int) -> tuple[list[tuple[list[float], list[float]]], list[int]]:
    """One draw of a choice, for a caller that has the product call it too: each pair's two sides, aspect by aspect, and
    which way each is called (1 the second ahead, -1 the first, 0 neither)."""
    ((calls, sides),) = _reads(CAMPAIGNS[name], random.Random(f"campaign-{name}-{index}"))
    return sides, [
        gap_way(first, second) if call.shown else 0 for call, (first, second) in zip(calls, sides, strict=True)
    ]


def _campaigns(name: str, indices: Sequence[int]) -> dict[str, int]:
    """``called``: any row called at any read. ``found``: the first row called worse at the last."""
    design = CAMPAIGNS[name]
    counts = {"n": len(indices), "called": 0, "found": 0}
    for index in indices:
        reads = list(_reads(design, random.Random(f"campaign-{name}-{index}")))
        counts["called"] += any(call.shown for calls, _ in reads for call in calls)
        (first, *_), ((control, arm), *_) = reads[-1]
        counts["found"] += first.shown and math.fsum(arm) < math.fsum(control)
    return counts


def _intervals(name: str, indices: Sequence[int]) -> dict[str, int]:
    """``held``: every row's interval leaves zero out exactly where the row is called, at every read of the campaign; fails
    at the first that does not. One whose cases all moved alike draws none."""
    design = CAMPAIGNS[name]
    for index in indices:
        for calls, sides in _reads(design, random.Random(f"interval-{name}-{index}")):
            for call, each in zip(calls, sides, strict=True):
                trials = [design.repeats] * len(each[0])
                alone = by_sign_flip(
                    each, trials=(trials, trials), both_ways=None, lost_open=False, most=SIGNIFICANCE_ALPHA
                )
                assert alone.paired is not None and call.edge is not None
                ends = flip_interval(alone.paired, call.edge)
                assert ends is None or (not ends[0] <= 0.0 <= ends[1]) is call.shown, (
                    f"interval-{name}-{index}: the row and its interval {ends} part about zero"
                )
    return {"n": len(indices), "held": len(indices)}


# --- what the rule does not cover ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Rare:
    """A version that beats the control on most cases and fails every trial of a rare kind, so that over all cases the two
    pass alike: "better" is then false.

    :ivar rate: The control's pass rate.
    :ivar kind: The share of cases of the rare kind.
    """

    rate: float = 0.95
    kind: float = 0.05
    cases: int = 20
    repeats: int = 6
    #: The other rows of the campaign it is decided among.
    others: int = 8


@dataclass(frozen=True)
class Drift:
    """Two copies of one version, each run's rate moved from the version's by a draw of its own."""

    cases: int
    rate: float
    moved: float = 0.03
    repeats: int = 6


RARE: Final[Mapping[str, Rare]] = MappingProxyType({"rare.six": Rare(repeats=6), "rare.ten": Rare(repeats=10)})
#: Each end of the two ranges the text states: the pass rates, of 50% to 90%, a call comes least and most often at.
DRIFTS: Final[Mapping[str, Drift]] = MappingProxyType(
    {
        "drift.20.low": Drift(20, 0.5),
        "drift.20.high": Drift(20, 0.9),
        "drift.100.low": Drift(100, 0.5),
        "drift.100.high": Drift(100, 0.9),
    }
)


def _luck(control: list[float], arm: list[float], repeats: int) -> float:
    trials = [repeats] * len(control)
    return by_sign_flip(
        (control, arm), trials=(trials, trials), both_ways=None, lost_open=False, most=SIGNIFICANCE_ALPHA
    ).luck


def _once(lucks: Sequence[float]) -> list[Call]:
    """A campaign of these rows, read once under a plan of one look."""
    return call_rows([Row(luck, read_share(1, 1)) for luck in lucks])


def _rares(name: str, indices: Sequence[int]) -> dict[str, int]:
    """``alone`` and ``among``: the version called better, decided on alone and among as many other rows as the design
    says, whose versions behave alike."""
    design = RARE[name]
    counts = {"n": len(indices), "alone": 0, "among": 0}
    gain = design.kind * design.rate / (1.0 - design.kind)
    for index in indices:
        draw = random.Random(f"{name}-{index}")
        control, arm = [], []
        for _ in range(design.cases):
            control.append(_passed(draw, design.rate, design.repeats))
            arm.append(0.0 if draw.random() < design.kind else _passed(draw, design.rate + gain, design.repeats))
        if math.fsum(arm) <= math.fsum(control):
            continue
        luck = _luck(control, arm, design.repeats)
        if not _once([luck])[0].shown:
            continue
        counts["alone"] += 1
        rest = []
        for _ in range(design.others):
            first, second = ([_passed(draw, design.rate, design.repeats) for _ in range(design.cases)] for _ in "ab")
            rest.append(_luck(first, second, design.repeats))
        counts["among"] += _once([luck, *rest])[0].shown
    return counts


def _drifts(name: str, indices: Sequence[int]) -> dict[str, int]:
    """``called``: two copies of one version called apart, read alone."""
    design = DRIFTS[name]
    called = 0
    for index in indices:
        draw = random.Random(f"{name}-{index}")
        rates = [_held_to_a_share(design.rate + draw.gauss(0.0, design.moved)) for _ in "ab"]
        control, arm = ([_passed(draw, rate, design.repeats) for _ in range(design.cases)] for rate in rates)
        called += _once([_luck(control, arm, design.repeats)])[0].shown
    return {"n": len(indices), "called": called}


#: The sizes a launch may pick from after reading the control.
PICKED_FROM: Final = tuple(range(10, 101, 10))


def _picked(name: str, indices: Sequence[int]) -> dict[str, int]:
    """``called``: two versions that behave alike, each passing half its cases run once, called apart where the candidate
    runs the number of cases, of :data:`PICKED_FROM`, at which the control stood furthest from its usual rate for so
    many."""
    called = 0
    for index in indices:
        draw = random.Random(f"{name}-{index}")
        control = [_passed(draw, 0.5, 1) for _ in range(PICKED_FROM[-1])]
        size = max(PICKED_FROM, key=lambda cases: abs(math.fsum(control[:cases]) - cases / 2) / math.sqrt(cases))
        arm = [_passed(draw, 0.5, 1) for _ in range(size)]
        called += _once([_luck(control[:size], arm, 1)])[0].shown
    return {"n": len(indices), "called": called}


#: The readings the second aspect of :func:`_foreseen` brings, where two were foreseen for it.
BROUGHT: Final = (3, 4, 6, 10)


def foreseen_at_most(brought: int) -> float:
    """The most of :func:`_foreseen`'s campaigns that call something, as their page states it."""
    first, later = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)
    counting = Counting(
        ("v2",),
        {"first": frozenset(), "second": frozenset()},
        {"first": {"v2": first}, "second": {"v2": first}},
        {"first": first, "second": later},
    )
    held = {
        "first": CountedReadings(int, 2, 2, open_ended=True),
        "second": CountedReadings(int, brought, 2, open_ended=True),
    }
    over = counting.over_additions(held)
    assert over is not None, "every time is recorded"
    return called_at_most(over, [(1, 1)] * 2)


def _foreseen(name: str, indices: Sequence[int]) -> dict[str, int]:
    """``brought<n>``: a campaign of two aspects of forty cases calls something, its first aspect read on two readings
    while two more are foreseen for the second, which then brings ``n``. Every reading is a cost whose changes from case to
    case are bell-shaped, where the t test's rate is the level it states."""
    counts = {"n": len(indices), **{f"brought{more}": 0 for more in BROUGHT}}
    for index in indices:
        draw = random.Random(f"{name}-{index}")

        def alike() -> float:
            control = [draw.gauss(10.0, 1.0) for _ in range(40)]
            arm = [cost + draw.gauss(0.0, 1.0) for cost in control]
            return _row("cost", (control, arm), 1, read_share(1, 1), 1).luck

        first, later = [alike() for _ in range(2)], [alike() for _ in range(max(BROUGHT))]
        early = any(call.shown for call in _once([*first, 1.0, 1.0]))
        for more in BROUGHT:
            counts[f"brought{more}"] += early or any(call.shown for call in _once([*first, *later[:more]]))
    return counts


# --- trials the setup lost -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Lost:
    """Two versions that pass alike, one of which loses every trial it fails, as where its grader cannot read the answer."""

    rate: float
    cases: int
    repeats: int


#: Of the designs the text's table is over, those that give its highest figures where the versions pass 90% and 95%; and,
#: of all sizes to a hundred cases, the worst for cases run once where they pass 80% and 90%.
LOST: Final[Mapping[str, Lost]] = MappingProxyType(
    {
        "lost.80.30x1": Lost(0.80, 30, 1),
        "lost.90.60x1": Lost(0.90, 60, 1),
        "lost.90.100x1": Lost(0.90, 100, 1),
        "lost.95.100x1": Lost(0.95, 100, 1),
        "lost.95.40x3": Lost(0.95, 40, 3),
    }
)


def _losses(name: str, indices: Sequence[int]) -> dict[str, int]:
    """``any`` and ``last``: called apart by a quick comparison read after every case, at any read and at the last.
    ``campaign``: called apart by a campaign of that one row, read once."""
    design = LOST[name]
    counts = {"n": len(indices), "any": 0, "last": 0, "campaign": 0}
    bar = 1.0 / SIGNIFICANCE_ALPHA
    for index in indices:
        draw = random.Random(f"{name}-{index}")
        ours = [sum(draw.random() < design.rate for _ in range(design.repeats)) for _ in range(design.cases)]
        theirs = [sum(draw.random() < design.rate for _ in range(design.repeats)) for _ in range(design.cases)]
        # Every trial the arm failed was lost, so a case it failed throughout holds no answer of its, and the rest are 1.
        graded = [case for case, passed in enumerate(theirs) if passed]
        if not graded:
            continue
        control, arm = [ours[case] / design.repeats for case in graded], [1.0] * len(graded)
        trials = [design.repeats] * len(graded), [theirs[case] for case in graded]
        bet = direction_bet(control, arm)

        def left_open(cases: int) -> bool:
            """Whether, after so many cases, the trials lost leave the gap open or the sides average too different numbers."""
            held, ran, passed = bisect_left(graded, cases), cases * design.repeats, sum(theirs[:cases])
            sides = SideTrials(sum(ours[:cases]), ran, 0, 0), SideTrials(passed, passed, 0, ran - passed)
            return lost_trials(*sides) is not None or luck_misled(trials[0][:held], trials[1][:held])

        def called(cases: int) -> bool:
            return not left_open(cases) and _stands(bet, bisect_left(graded, cases), bar)

        reached = bet.decided_at(bar)
        if reached is not None:
            last = called(design.cases)
            counts["last"] += last
            counts["any"] += last or any(called(cases) for cases in range(graded[reached[0] - 1] + 1, design.cases))
        if not left_open(design.cases):
            luck = by_sign_flip(
                (control, arm), trials=trials, both_ways=None, lost_open=False, most=SIGNIFICANCE_ALPHA
            ).luck
            counts["campaign"] += _once([luck])[0].shown
    return counts


def _first(bet: DirectionBet, held: int) -> DirectionBet:
    """The bet as it stood after ``held`` cases."""
    return DirectionBet(bet.lows[:held], bet.highs[:held], bet.up[:held], bet.down[:held])


def _stands(bet: DirectionBet, held: int, bar: float) -> bool:
    """Whether a call made by then stands: the change over the cases so far is one every read so far allows."""
    then = _first(bet, held)
    ends = then.interval(bar)
    return ends is not None and ends[0] - 1e-9 <= math.fsum(then.lows) / held <= ends[1] + 1e-9


# --- no worse than a margin, and a floor -----------------------------------------------------------------------------

#: The cases a look adds, the looks taken, and the drop both the margin and the floor allow, in points.
MARGIN_CASES, MARGIN_LOOKS, MARGIN_POINTS = 20, 8, 20.0
#: The looks the floor's rate is stated after.
FLOOR_READS: Final = (1, 5, 8)


def _margins(name: str, indices: Sequence[int]) -> dict[str, int]:
    """A version that fails one case in five the control passes, and gains none, each case run once, with no plan of looks.
    ``inside``: its drop shown inside a margin of exactly that at some look. ``floor<n>``: a floor of the same read held
    at one of the first ``n``."""
    floor = Floor(aspect="billing", clause=RateDrop(max_points=MARGIN_POINTS))
    counts = {"n": len(indices), "inside": 0, **{f"floor{reads}": 0 for reads in FLOOR_READS}}
    for index in indices:
        draw = random.Random(f"{name}-{index}")
        arm = [float(draw.random() >= MARGIN_POINTS / 100) for _ in range(MARGIN_CASES * MARGIN_LOOKS)]
        inside, held_at = False, MARGIN_LOOKS + 1
        for look in range(1, MARGIN_LOOKS + 1):
            cases = look * MARGIN_CASES
            sides = (1.0,) * cases, tuple(arm[:cases])
            rate = RateReading(
                "the pass rate",
                cases,
                cases,
                int(math.fsum(sides[1])),
                cases,
                interval=bounded_difference_interval(
                    *sides, paired=True, value_range=_RATE_RANGE, confidence=INTERVAL_LEVEL
                ),
                samples=sides,
                confidence=INTERVAL_LEVEL,
            )
            readings = FloorReadings(rates=(rate,), control_cases=cases, candidate_cases=cases)
            named = {"control": "production", "candidate": "v2"}
            if held_at > look and read_floor(floor, readings, **named).outcome == "held":
                held_at = look
            inside |= (
                margin_reading(
                    readings, rate, parts=look_parts(None, look), aspect="billing", margin=MARGIN_POINTS, **named
                ).outcome
                == "held"
            )
        counts["inside"] += inside
        for reads in FLOOR_READS:
            counts[f"floor{reads}"] += held_at <= reads
    return counts


# --- a quick comparison ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Quick:
    """One quick comparison on a pass or fail question, read after every case.

    :ivar says: It, in the words a claim says it in.
    :ivar gap: How far the first candidate's rate lies above the control's; the rest behave alike.
    """

    says: str
    rate: float
    repeats: int
    cases: int
    gap: float = 0.0
    spread: float = 0.15
    candidates: int = 1


QUICK: Final[Mapping[str, Quick]] = MappingProxyType(
    {
        "alike.once": Quick("each case run once, passing about 50%, read to 1,000 cases", 0.5, 1, 1000),
        "alike.three": Quick("each case run three times, passing about 50%, read to 420 cases", 0.5, 3, 420),
        "alike.six": Quick("each case run six times, passing about 95%, read to 200 cases", 0.95, 6, 200),
        "alike.of-three": Quick(
            "three candidates, each case run six times, passing about 50%, read to 100 cases", 0.5, 6, 100, candidates=3
        ),
        "drop.6": Quick("each run six times", 0.6, 6, 20, gap=-0.24),
        "drop.3": Quick("each run three times", 0.6, 3, 20, gap=-0.24),
        "drop.1": Quick("each run once", 0.6, 1, 20, gap=-0.24),
        "small.90": Quick("a fall of 5 points from 90%", 0.9, 1, 1000, gap=-0.05, spread=0.0),
        "small.60": Quick("a fall of 5 points from 60%", 0.6, 1, 1000, gap=-0.05, spread=0.0),
        "interval.36": Quick("a fall from 60% to 36%, each case run three times", 0.6, 3, 100, gap=-0.24, spread=0.0),
        "interval.85": Quick("a fall from 95% to 85%, each case run once", 0.95, 1, 100, gap=-0.10, spread=0.0),
        "interval.90": Quick("a fall from 95% to 90%, each case run once", 0.95, 1, 100, gap=-0.05, spread=0.0),
        "interval.of-three": Quick(
            "three candidates, one falling from 95% to 85%, each case run once",
            0.95,
            1,
            100,
            gap=-0.10,
            spread=0.0,
            candidates=3,
        ),
    }
)


def _quick_bets(design: Quick, draw: random.Random) -> list[DirectionBet]:
    versions: list[list[float]] = [[] for _ in range(design.candidates + 1)]
    for _ in range(design.cases):
        own = _held_to_a_share(design.rate + draw.gauss(0.0, design.spread)) if design.spread else design.rate
        for at, side in enumerate(versions):
            side.append(_passed(draw, _held_to_a_share(own + design.gap) if at == 1 else own, design.repeats))
    return [direction_bet(versions[0], arm) for arm in versions[1:]]


def _quicks(name: str, indices: Sequence[int]) -> dict[str, int]:
    """``called``: any candidate shown apart from the control after some case. ``worse``: any shown worse. ``strong``: the
    evidence either way ever reached a page's "strong" for as many candidates. ``found``: the first shown on the side its
    gap lies."""
    design = QUICK[name]
    counts = {"n": len(indices), "called": 0, "worse": 0, "strong": 0, "found": 0}
    bar, strong = design.candidates / SIGNIFICANCE_ALPHA, design.candidates * EVIDENCE_STEPS[1]
    for index in indices:
        bets = _quick_bets(design, random.Random(f"quick-{name}-{index}"))
        came = [bet.decided_at(bar) for bet in bets]
        counts["called"] += any(one is not None for one in came)
        counts["worse"] += any(one is not None and not one[1] for one in came)
        counts["strong"] += any(bet.decided_at(strong) is not None for bet in bets)
        counts["found"] += came[0] is not None and came[0][1] is (design.gap > 0)
    return counts


def _quick_intervals(name: str, indices: Sequence[int]) -> dict[str, int]:
    """``missed``: some candidate's true gap left out by its interval after some case. The interval is what every read so
    far allows, so the last read's leaves out what any did."""
    design = QUICK[name]
    missed = 0
    for index in indices:
        ends = [
            bet.interval(design.candidates / SIGNIFICANCE_ALPHA)
            for bet in _quick_bets(design, random.Random(f"quick-{name}-{index}"))
        ]
        gaps = [design.gap, *[0.0] * (design.candidates - 1)]
        missed += any(held is None or not held[0] <= gap <= held[1] for held, gap in zip(ends, gaps, strict=True))
    return {"n": len(indices), "missed": missed}


# --- a quick question on a score -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Gate:
    """A build of versions that behave alike on a score at one end of its range or the other, each case run once.

    :ivar once: The cases a build that reads once reads: where it fails most often.
    """

    candidates: int
    rate: float
    once: int


#: The fewest cases and the most the gate's table is over.
GATE_CASES: Final = (8, 100)
GATES: Final[Mapping[str, Gate]] = MappingProxyType({"gate.2": Gate(2, 0.5, 15), "gate.3": Gate(3, 0.5, 25)})


@cache
def _evidence_worse(up: int, down: int) -> float:
    """The evidence that the arm is worse once ``up`` cases have gone its way and ``down`` the control's, in whatever
    order; the cases that went neither way move nothing, so two stand beside them."""
    alike = [1.0, 0.0]
    found = bet_evidence([0.0] * up + [1.0] * down + alike, [1.0] * up + [0.0] * down + alike, value_range=_RATE_RANGE)
    assert found is not None
    return found[1]


def _gates(name: str, indices: Sequence[int]) -> dict[str, int]:
    """Strong evidence that some candidate is worse: ``once``, read once; ``every4`` and ``every1``, read again after every
    fourth case, and after every case."""
    design = GATES[name]
    fewest, most = GATE_CASES
    strong = design.candidates * EVIDENCE_STEPS[1]
    counts = {"n": len(indices), "once": 0, "every4": 0, "every1": 0}
    for index in indices:
        draw = random.Random(f"{name}-{index}")
        moved = [[0, 0] for _ in range(design.candidates)]
        fails: list[int] = []
        for cases in range(1, most + 1):
            control = draw.random() < design.rate
            for side in moved:
                arm = draw.random() < design.rate
                if arm != control:
                    side[control] += 1
            if cases >= fewest and any(_evidence_worse(*side) >= strong for side in moved):
                fails.append(cases)
        counts["once"] += design.once in fails
        counts["every4"] += any(cases % 4 == 0 for cases in fails)
        counts["every1"] += bool(fails)
    return counts


#: The cases a score's interval is read at, one comparison read at each.
SCORE_READS: Final = (8, 16, 32, 64, 100)


def _score_intervals(name: str, indices: Sequence[int]) -> dict[str, int]:
    """``low`` and ``high``: the true gap below the lower end, or above the upper, of a score's interval at some read. The
    arm gains a third of the range on three cases in four and loses all of it on the fourth, or the control does, so the
    true gap is none and the changes are far from even. An interval that has ruled every gap out is not drawn, and is
    counted at both ends."""
    counts = {"n": len(indices), "low": 0, "high": 0}
    for index in indices:
        draw = random.Random(f"{name}-{index}")
        sides = [(0.0, 1 / 3) if draw.random() < 0.75 else (1.0, 0.0) for _ in range(SCORE_READS[-1])]
        if index % 2:
            sides = [(arm, control) for control, arm in sides]
        low = high = False
        for cases in SCORE_READS:
            control, arm = ([side[at] for side in sides[:cases]] for at in (0, 1))
            ends = bounded_difference_interval(
                control, arm, paired=True, value_range=_RATE_RANGE, confidence=1 - 2 * SIGNIFICANCE_ALPHA, mixture=True
            )
            low = low or ends is None or ends[0] > 0.0
            high = high or ends is None or ends[1] < 0.0
        counts["low"] += low
        counts["high"] += high
    return counts


#: How each kind of count is made, by its name; each takes a design's name and which draws to make.
COUNTS: Final[Mapping[str, Callable[[str, Sequence[int]], dict[str, int]]]] = MappingProxyType(
    {
        "campaign": _campaigns,
        "interval": _intervals,
        "rare": _rares,
        "drift": _drifts,
        "picked": _picked,
        "foreseen": _foreseen,
        "lost": _losses,
        "margin": _margins,
        "quick": _quicks,
        "quick-interval": _quick_intervals,
        "gate": _gates,
        "score-interval": _score_intervals,
    }
)


def count(kind: str, name: str, indices: Sequence[int]) -> dict[str, int]:
    """Make the draws ``indices`` of the design ``name`` and count what each came to.

    :param kind: Which count (:data:`COUNTS`).
    :param name: The design, which seeds its draws.
    :param indices: The draws.
    :return: ``n`` draws, and how many came to each thing the count names.
    """
    return COUNTS[kind](name, indices)


__all__ = [
    "BROUGHT",
    "CAMPAIGNS",
    "COUNTS",
    "DRIFTS",
    "FLOOR_READS",
    "GATES",
    "GATE_CASES",
    "LOST",
    "MARGIN_CASES",
    "MARGIN_LOOKS",
    "MARGIN_POINTS",
    "NINE_ADDED_AT_MOST",
    "PICKED_FROM",
    "QUICK",
    "RARE",
    "SCORE_READS",
    "Campaign",
    "Drift",
    "Gate",
    "Lost",
    "Quick",
    "Rare",
    "count",
    "foreseen_at_most",
]
