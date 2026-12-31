"""How far apart two figures read given their spread, and the cases that would settle them: one arithmetic for the
figure keys that state a difference between two arms (``compare.*``), an arm's spread (``spread.*``) and the cases a
reading needs (``settle.*``), :mod:`~threetears.evals.analysis.report.figure_keys`.

Design note. What a figure is read from is the figure-key module's (which statistic, which count, which level); this
module is the arithmetic on those numbers alone, so it imports nothing of the report input. Choices the W2 fix list
left open are marked *(inferred)*.

**An arm's spread** (:func:`stat_spread`). The standard error of one arm's mean, from what its statistic states, in
this order:

1. its interval (``ci``), half its width over the two-sided normal quantile at the level the interval was stated at;
2. its half-width, over the same quantile;
3. its standard error (``sem``), as stated;
4. for a pass/fail rate with a count, the binomial spread ``sqrt(p(1 - p) / n)``, ``p`` read as a share; where the
   count is trials over fewer stated cases, ``n`` is the cases (see *What a case is*).

An overall figure that states no spread of its own and is the plain mean of its target-matrix cells, each stating
one, is read by the standard error derived from theirs (basis ``cells``, :mod:`~threetears.evals.analysis.cell_mean`),
before any binomial spread, as a gate on it reads that interval; the figure-key module reads it, at the cells' stated
level. Its spread of one case is that standard error times the root of the overall's count, so a size read from it
counts cases at today's mix of cells.

An interval or a half-width is read only at a stated level: a level nobody stated would make the standard error a
guess, so such a statistic is read by its ``sem`` or as a rate, or not at all *(inferred)*. A standard error or a
binomial spread carries no level of its own, so the result is read at the snapshot's stated level where it has one,
else at :data:`DEFAULT_LEVEL` (95%) *(inferred: the convention the pipeline's own intervals use)*. The spread of one
case (``per_case``) is the standard error times the square root of the number of cases it rests on, which needs the
count: the count itself where it counts cases, and the distinct cases where it counts trials and the figure states its
cases (see *What a case is*). An interval that is not symmetric about the mean (a Wilson interval on a rate near an
end) is read by its half-width, a normal approximation.

**An arm's own interval** (:func:`spread_interval`): its mean plus and minus its standard error times the two-sided
normal quantile at the spread's level, a normal approximation. Read off a stated interval it restates that interval
symmetrically; read off a pass/fail rate's count it is the interval the input never stated, which a chart of the rate
draws where the input states none. A rate's ends are held to its scale (none to all): the normal approximation runs
past them near an end, and a rate never does. A rate of none or all reads a binomial spread of zero, which gives no
interval: :class:`NoSpread`, since a zero-width interval would read as certain.

**The difference between two arms** (:func:`independent_difference`). Without a paired estimate the two arms are read
as independent samples: the standard error of the difference is the root of the sum of the two squared standard
errors, and its interval is that times the two-sided quantile at the level, about the difference. Two arms that ran
the same cases are correlated case by case, which this ignores; for arms that agree case by case (the usual way) the
independent interval is wider than the paired one, so a separation it shows holds, and one it misses may still be
there. Where the snapshot holds a paired estimate (a contrast of one arm against the other) the figure-key module
reads that instead, and says so.

**The cases that would settle a reading** (:func:`cases_to_separate`). The cases one design needs for an interval at
the level, centred on today's estimate, to sit wholly on today's side of the line (an arm against a gate, floor, bar
or a hypothetical line) or of zero (two arms, each running that many): ``ceil((z * per_case / distance) ** 2)``, with
the two arms' per-case spreads combined as the root of their sum of squares. The size is read on the distance's size
alone, so it settles whichever side today's estimate is on: for an estimate on the passing side it is the size that
would show the line cleared, for one on the failing side the size that would confirm the miss; a caller says which.
If the truth equals today's estimate, half of all designs of that size clear and half do not: it is the size at which
clearing becomes a coin toss, not a promise. :data:`POWER` sizes the design four in five of which clear (``z`` plus
the one-sided quantile of the power) *(inferred: the conventional 80% power, offered beside the coin-toss size so a
reader sees both)*.

*A pass rate against a line* (:func:`line_cases_to_settle`). The interval on a rate (Wilson's) is no fixed width about
it: it clears a line where the rate sits a quantile's worth of spread away **as a rate at the line spreads**,
``sqrt(line (1 - line))`` a trial, not as today's rate does. Near all or none the two are far apart: an arm that passed
20 of 20 was told 27 cases settle it against 90%, where 27 of 27 reads 87.5% at its lower end, so no such run can. So a
rate's size reads the interval's term at the line and luck's at today's figure (as its own interval states it, which
keeps a width at all or none), on what one case is worth in trials by today's interval, and allows for a count that
moves in whole cases (Fleiss's correction). Over every count passed of 5 to 100 cases run once and bars from 50% to
100%, a bar still open is settled in 75% to 100% of runs of the size where four in five was asked, half of them within
two points of it; the plain formula's size gave 0% to 100%, and under 75% for more than four such bars in ten
(``tests/test_bar_sizes_deliver.py``). Any other mean's interval is about as wide wherever the mean sits, so its size
is the plain formula's.

*Sidedness.* Against a line the question is one-sided (only one side of the line is asked), so ``z`` is the one-sided
quantile (1.645 at 95%); between two arms it is two-sided (1.96 at 95%). An interval a report prints is two-sided, and
a one-sided bound at a level is a two-sided interval at a lower one (95% one-sided is 90% two-sided), so the one-sided
size is smaller than the size at which the interval the page prints clears. A caller therefore states the sidedness
with every level it reports, and against a line gives the two-sided size beside the one-sided one (``sided=2``).

*What a case is.* A fresh run adds cases, each run as often as today's design runs one, so a size counts cases. The
count a spread rests on may be trials, where a design repeats a case; where the figure also states its distinct cases,
one case's spread is that of its mean over today's repeats, ``se * sqrt(cases)``, and the size counts cases at today's
repeats (the trials it takes are that times the repeats). A stated standard error carries the pipeline's own reading
of repeats. A binomial spread is read on the distinct cases, each counted once whatever its repeats: a case's mean
over its repeats spreads between ``sqrt(p(1 - p) / repeats)`` (repeats independent) and ``sqrt(p(1 - p))`` (repeats
agreeing), and the snapshot holds no per-case outcomes to say where, so the spread is read at the wide end
*(inferred: the conservative bound, so neither an interval nor a size is ever narrower than the cases support; read
as independent, the interval would be the root of the repeats narrower and the size that many times fewer cases)*.
Where the figure states no distinct cases the size counts what its count counts, and a caller says which.

**A stated difference** (:func:`difference_spread`): a candidate's reading against the control states its change, the
spread of one case's change (``Precision.case_spread``: modelled from the trials, the repeats' noise plus how far the
arms disagree about a case, :mod:`~threetears.evals.analysis.depth`) and the cases each arm ran. Its standard error is
that spread over the root of the harmonic mean of the arms' cases, so a size read from it is the cases each arm runs.
**Never off its interval.** A reading's interval is the bounded test's (:func:`~threetears.evals.analysis.stats.
bounded_difference_interval`), which is wider than a standard error explains and narrows faster than ``1/sqrt(n)`` at
first: read as a standard error and scaled so, a reading of 20 cases asked for 219 where its case differences support
about 100.

**The cases a call of better or worse needs** (:func:`_sign_flip_cases_to_call`). A pass rate over the same cases is
called better or worse by the sign-flip (:mod:`~threetears.evals.analysis.shown`), at the part of the 1 in 20 its read may
spend over the rows its campaign is decided on (:func:`rerun_read`). The size is a paired t test's at that level, from
the spread of one case's change and today's gap, times :data:`_SIGN_FLIP_LOSS`, what the sign-flip loses to it on shares of a few
tries. **Not a normal test's size**: the sign-flip reads the gap against how far the cases stray from zero, the gap
itself among it, as a t test does, so where a large gap takes few cases a normal size falls far short. Over 90
simulated designs (gaps of 10 to 50 points, one to six tries, levels from 5% to 5% over sixty) today's gap was called
in 74% to 93% of runs of the size where it is twenty cases or more; 1.1 times the normal size gave 15% to 86%. Under
twenty cases that size falls short as often as not (68% on average, and as low as 12%, over 60 designs with gaps of 20 to
85 points), so a four-in-five size there is two cases more, up to twenty: over 221 such designs it was called in 52% to
100% of runs, 89% on average, and in under 70% on 13 of them, each a gap of 60 points or more read once a case.
**An even chance's size is given from thirty cases up.** There it was called in 29% to 57% of runs, 46% on average, over 266
designs of one to six tries; under thirty, in anywhere from 2% to every one of them, so no size there could be called an
even chance, and the refusal names the four-in-five one.
No size is under the fewest cases at which every one falling the same way would be called.
:func:`shown_gap` reads it the other way: the smallest gap a run of a given size is called on that often.

**The cases the strict test needs** (:func:`_bounded_cases_to_separate`). A claim against a margin or a floor is judged by
the bounded test, whose interval must sit wholly on one side of the line. That test needs more cases than a
normal interval at the same level, by about a half at a hundred cases and far more at a few: at 95% it cannot call
a gap of ``d`` points of a rate in under about ``400 / d`` cases, however alike the cases read. So a size against a line is
the size for that test, never the smaller one a call of better or worse needs: a size the page's own verdict would not
honour is a promise the rerun breaks. It is computed from a model of the test, not a formula on its interval: the test bets on
each case in turn, and the model follows the log of its capital over a rerun whose case changes have today's mean
and spread (each stake as the test sets it, from the variance it has seen so far and capped; the growth each case
adds in expectation, and its variance), then reads the chance the capital ever reaches the test's line (a walk with
drift crossing a barrier). A case's change is read both as normal and, where its mean and spread allow, as a case
run once reads (pass or fail outright), and the size is the larger of the two. The share of reruns it gives is within about three points of the test's own
over simulated reruns from 20 to 1,000 cases, at 90% to 98.3%, and a size is read two points above the share asked,
so a rerun of the size is called about as often as said or a little more (``tests/test_rerun_size.py``).
:func:`_bounded_detectable_gap` reads the same model the other way: the smallest true gap a run of a given size is
called on that often, which is what a run of today's size could have shown.

**The cases it needs where nothing pairs the arms** (:func:`_unpaired_cases_to_separate`). Two arms that share too few
cases to pair are read by the other half of the same test: each arm's own rate is bounded on its own cases, at half
the level's tail, and the two are apart where the lower bound of one lies past the upper bound of the other. That
needs far more cases than a normal interval on the difference (at 60% against 72%, about 700 an arm where the plain
formula says 241, which the test called in 18% of reruns), and more than the same arms run on the same cases. The
model follows each arm's bet as the paired one does, with the bet's line moved by what a walk read case by case
overshoots it, and reads the chance both bounds clear one another over where they could meet. **A case is read as
passing or failing outright**, the widest its tries allow: nothing states how an unpaired arm's cases spread over their
tries, so where a case's tries disagree the size is more than is needed, never less, and a caller says "at most". Over
simulated reruns of one try a case it is called in 76% to 91% where four in five was asked.

**How often today's design lands on the wrong side** (:func:`wrong_side_share`): if the truth equals today's estimate,
a fresh run of today's size reads its estimate on the other side of the line (or the other arm ahead) with probability
``Phi(-|distance| / se)``. An estimate exactly on its line reads one half: centred on the line, a fresh run lands on
either side alike, which is the answer to how sure today's reading is, not a refusal.

**What it refuses**, each by raising :class:`NoSpread` with the reason in words: a statistic with no spread to read
(no interval at a stated level, no standard error, and no count for a rate); a design size for an estimate exactly on
its line, since no finite number of cases settles a reading whose truth is today's estimate (a caller says what would:
a truth away from the line); a per-case spread of zero (every case read alike), which says nothing of how far a rerun
would vary, so no share of reruns can be promised and the :class:`EveryCaseAlike` states the fewest cases that could
settle it instead; and a size past :data:`_SIZE_CAP` cases, as the :class:`PastAnyPlan` it is. Nothing
here reads what kind of eval a figure came from: every condition is on the numbers given.
"""

from __future__ import annotations

import functools
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from statistics import NormalDist
from typing import Literal, NamedTuple

from threetears.evals.analysis.significance import look_parts, looks_confidence, read_share
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA, paired_detectable_difference, paired_t_power
from threetears.evals.kernel.numbers import round_half_even, spell_count

__all__ = [
    "POWER",
    "EveryCaseAlike",
    "NoSpread",
    "PastAnyPlan",
    "RerunRead",
    "Spread",
    "cases_to_separate",
    "difference_spread",
    "independent_difference",
    "level_share",
    "line_cases_to_settle",
    "margin_rerun_parts",
    "reading_cases_to_settle",
    "reading_detectable_gap",
    "reading_rerun_level",
    "rerun_read",
    "row_level",
    "shown_gap",
    "spread_interval",
    "stat_spread",
    "wrong_side_share",
]

#: The level a spread is read at when the snapshot states none: the pipeline's own intervals' level.
DEFAULT_LEVEL = 0.95

#: The share of designs that clear, for the second design size a settle result gives beside the coin-toss one.
POWER = 0.8

#: What an arm's standard error was read from: its own interval, half-width or standard error, a rate's binomial
#: spread, or (``cells``) the standard error derived for an overall that is the plain mean of its target-matrix cells,
#: which the figure-key module reads off the cells (:mod:`~threetears.evals.analysis.cell_mean`); or (``case_spread``)
#: a reading's stated spread of one case's change (:func:`difference_spread`).
SpreadBasis = Literal["interval", "half_width", "sem", "binomial", "cells", "case_spread"]

#: The most cases :func:`_bounded_cases_to_separate` searches: past it a size is no plan.
_SIZE_CAP = 100_000

#: The largest share of its capital the bounded test stakes on one case, of the most it could without ruin, and the
#: variance (of a value on the unit range) and count it starts its running variance from: the test's own
#: (:func:`~threetears.evals.analysis.stats.bounded_mean_p`), restated here because the model follows its stakes.
#: ``tests/test_rerun_size.py`` holds the model to the test itself, so a change there turns it red.
_STAKE_CAP = 0.9
_PRIOR_VARIANCE = 0.25

#: How far above the share asked the model's own share is held when a size is read. On coarse case values (shares over a
#: few repeats) the test calls up to three points fewer reruns than the model says, so a size read at the model's
#: share exactly would promise slightly more than it gives.
_MODEL_MARGIN = 0.02

#: How far past its line a bet read case by case lands when it first crosses it, as a share of one case's spread of log
#: growth (Siegmund's correction for a walk of steps). An unpaired arm's bet crosses in a few dozen large steps, where
#: leaving it out sized reruns that were called in 71% where 80% was asked.
_OVERSHOOT = 0.5826

#: How many times a paired t test's cases the sign-flip needs to call the same gap as often, on shares of one to six
#: tries: they move in steps, so its luck lands on or under a level less often than a t test's.
_SIGN_FLIP_LOSS = 1.1

#: Under how many cases a four-in-five size of better or worse is given more, and how many more: over so few the sign-flip's
#: luck moves in steps too wide to land near a level, and a t test's size takes a case's spread for better known than it is.
_FEW_CASES, _FEW_MORE = 20, 2

#: Under how many cases no size of better or worse is given for an even chance: the same steps put it anywhere from nearly
#: never to always.
_EVEN_CASES = 30

#: The runs of cases an unpaired arm's stakes are followed in, each at its middle case's stake: stakes settle as the
#: variance is learned, so a size in the thousands is read as fast as one in the dozens.
_STAKE_RUNS = 60

#: The points between two arms' rates at which their bounds are read to clear one another.
_MEETING_POINTS = 12

#: The points one case's change is read at when the model takes its expected growth: equal-probability normal quantiles.
_QUANTILES = tuple(NormalDist().inv_cdf((index + 0.5) / 31) for index in range(31))

#: A level as the input writes one: a share (``0.95``) or a percent (``95%``, ``99.69%``).
_LEVEL = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(%?)\s*$")

_NORMAL = NormalDist()


class NoSpread(ValueError):
    """A figure, or a pair of them, has no spread to read a difference or a design size from; the message says why."""


class PastAnyPlan(NoSpread):
    """A size there is, and it is more cases than any plan holds: past the most the search reads."""


class EveryCaseAlike(NoSpread):
    """Every case of a reading read alike, so nothing says how far new cases will vary and no share of reruns can be
    promised at any size.

    :ivar fewest: The fewest cases the strict test could settle it on, read two-sided as a page reads it: the count at
        which it calls that many cases that all read alike too. One that reads apart takes more.
    """

    def __init__(self, fewest: int) -> None:
        super().__init__(fewest)
        self.fewest = fewest

    def __str__(self) -> str:
        return (
            "every case reads alike (no spread per case), so no size can be promised: the strict test needs at least "
            f"{spell_count(self.fewest)} cases, and more where a new one reads apart"
        )


@dataclass(frozen=True)
class Spread:
    """One arm's mean and its spread, as :func:`stat_spread` reads them.

    :ivar mean: The arm's mean, in its figure's units.
    :ivar se: The standard error of the mean, in the same units.
    :ivar n: The count the spread rests on; None where none is stated.
    :ivar per_case: The spread of one case, ``se * sqrt(cases)`` where the count is trials over stated cases, else
        ``se * sqrt(n)`` (for a rate on cases, ``sqrt(p(1 - p))``); None without a count.
    :ivar level: The level a result read from this spread is stated at, as a share.
    :ivar basis: What the standard error was read from.
    :ivar cases: The distinct cases behind a count of trials; None where the count counts cases, or says neither.
    :ivar rate: For a share of counted trials, the scale the mean is on; None for any other figure.
    """

    mean: float
    se: float
    n: float | None
    per_case: float | None
    level: float
    basis: SpreadBasis
    cases: float | None = None
    rate: Literal["share", "percent"] | None = None

    @property
    def repeats(self) -> float | None:
        """The trials per case today, where the count is trials over stated cases; None otherwise."""
        return None if self.cases is None or self.n is None else self.n / self.cases


def level_share(text: str | float | None) -> float | None:
    """A stated level as a share: ``95%`` and ``0.95`` are both 0.95; None where none is stated or it is no level.

    :param text: The level as the input states it.
    :return: The level, strictly between 0 and 1; None otherwise.
    """
    if text is None:
        return None
    if isinstance(text, int | float):
        value = float(text)
    else:
        match = _LEVEL.match(text)
        if match is None:
            return None
        value = float(match.group(1)) / (100.0 if match.group(2) else 1.0)
    return value if 0.0 < value < 1.0 else None


def _z_two_sided(level: float) -> float:
    """The normal quantile a two-sided interval at ``level`` spans on each side of its centre (1.96 at 95%).

    :param level: The level, as a share.
    :return: The quantile.
    """
    return _NORMAL.inv_cdf(0.5 + level / 2.0)


def _z_one_sided(level: float) -> float:
    """The normal quantile a one-sided bound at ``level`` sits at (1.645 at 95%).

    :param level: The level, as a share.
    :return: The quantile.
    """
    return _NORMAL.inv_cdf(level)


def stat_spread(
    mean: float | None,
    *,
    ci: tuple[float, float] | None = None,
    half_width: float | None = None,
    sem: float | None = None,
    n: float | None = None,
    stated_level: float | None = None,
    rate: Literal["share", "percent"] | None = None,
    cases: float | None = None,
) -> Spread:
    """One arm's mean and the standard error it carries, read from the first of its interval, half-width, standard
    error, or (for a pass/fail rate with a count) its binomial spread.

    :param mean: The arm's mean.
    :param ci: Its interval, low then high, where stated.
    :param half_width: Its interval's half-width, where only that is stated.
    :param sem: Its standard error, where stated.
    :param n: The count it rests on, where one is known.
    :param stated_level: The level its interval was stated at, as a share; None where the input states none.
    :param rate: For a pass/fail rate, the scale its mean is on (a share, or a percent); None for any other figure.
    :param cases: The distinct cases behind a count of trials, where the figure states them and they are fewer: one
        case's spread is then its mean's over today's repeats. None where the count counts cases, or says neither.
    :return: The spread.
    :raises NoSpread: The mean is absent, or nothing it states gives a spread.
    """
    if mean is None or not math.isfinite(mean):
        raise NoSpread("it states no mean")
    count = float(n) if n is not None and n > 0 else None
    distinct = float(cases) if cases is not None and count is not None and 0 < cases < count else None
    level = stated_level if stated_level is not None else DEFAULT_LEVEL
    se: float | None = None
    basis: SpreadBasis
    if ci is not None and stated_level is not None:
        se, basis = (float(ci[1]) - float(ci[0])) / 2.0 / _z_two_sided(stated_level), "interval"
    elif half_width is not None and stated_level is not None:
        se, basis = float(half_width) / _z_two_sided(stated_level), "half_width"
    elif sem is not None:
        se, basis = float(sem), "sem"
    elif rate is not None and count is not None:
        scale = 100.0 if rate == "percent" else 1.0
        share = mean / scale
        if not 0.0 <= share <= 1.0:
            raise NoSpread(f"its mean is no rate between none and all ({rate} scale), so no binomial spread is read")
        per_case = math.sqrt(share * (1.0 - share)) * scale
        se = per_case / math.sqrt(distinct or count)
        return Spread(mean, se, count, per_case, level, "binomial", distinct, rate)
    else:
        if ci is not None or half_width is not None:
            what = "it states an interval at no stated level, and no standard error"
        else:
            what = "it states no interval, half-width or standard error"
        tail = (
            ", and no count to read a rate's spread from"
            if rate is not None
            else ", and is no share of counted trials (a pass/fail rate) to read a binomial spread on"
        )
        raise NoSpread(what + tail)
    if not math.isfinite(se) or se < 0:
        raise NoSpread("its interval reads no spread")
    spread = se * math.sqrt(distinct or count) if count is not None else None
    return Spread(mean, se, count, spread, level, basis, distinct, rate)


def difference_spread(
    change: float, case_spread: float | None, level: float | None, counts: tuple[float, ...]
) -> Spread:
    """The spread of a stated difference between an arm and the control (a reading's change), read from the spread of
    one case's change it states and the cases each arm ran, at its interval's stated level.

    The standard error is the case spread over the root of the harmonic mean of the arms' cases, so a size read from
    it counts the cases each arm runs. It is never read off the reading's interval, which is the bounded test's and no
    multiple of a standard error (this module's A stated difference).

    :param change: The difference, in its own units (points for a rate).
    :param case_spread: The spread of one case's difference at today's repeats, in the same units; None where the
        reading states none.
    :param level: The level its interval was stated at, as a share; None where none is stated.
    :param counts: The cases each arm ran; empty where none is stated.
    :return: The spread, its count the harmonic mean of the arms' cases.
    :raises NoSpread: No level, no case spread or no cases are stated.
    """
    if level is None:
        raise NoSpread("its interval is at no stated level")
    if case_spread is None or not math.isfinite(case_spread) or case_spread < 0:
        raise NoSpread(
            "it states no spread of one case's change (an input built before readings carried one), and its interval, "
            "the strict test's, is no multiple of a standard error to scale: build the report input again"
        )
    usable = [float(count) for count in counts if count > 0]
    if not usable:
        raise NoSpread("it states no cases the arms ran")
    cases = len(usable) / sum(1.0 / count for count in usable)
    return Spread(float(change), float(case_spread) / math.sqrt(cases), cases, float(case_spread), level, "case_spread")


def spread_interval(spread: Spread, *, rate: Literal["share", "percent"] | None = None) -> tuple[float, float]:
    """An arm's interval at its spread's level: its mean plus and minus the two-sided normal quantile times its standard
    error, a rate's ends held to its scale (this module's An arm's own interval).

    :param spread: The arm's spread (:func:`stat_spread`).
    :param rate: For a pass/fail rate, the scale its mean is on (a share, or a percent); None for any other figure.
    :return: The interval, low then high, in the mean's units.
    :raises NoSpread: A rate's binomial spread is zero (a rate of none or all).
    """
    if spread.basis == "binomial" and spread.se == 0:
        raise NoSpread("its rate is none or all, so its binomial spread is zero and reads no interval")
    half = _z_two_sided(spread.level) * spread.se
    low, high = spread.mean - half, spread.mean + half
    if rate is None:
        return low, high
    top = 100.0 if rate == "percent" else 1.0
    return max(low, 0.0), min(high, top)


def independent_difference(first: Spread, second: Spread, level: float) -> tuple[float, float]:
    """The difference of two independent arms' means, first minus second, and its interval's half-width at ``level``.

    :param first: The first arm's spread.
    :param second: The second arm's.
    :param level: The level, as a share.
    :return: The difference, and the half-width of its interval.
    """
    return first.mean - second.mean, _z_two_sided(level) * math.hypot(first.se, second.se)


def cases_to_separate(per_case: float, distance: float, level: float, *, sided: Literal[1, 2], power: float) -> int:
    """The cases a design needs for an interval at ``level``, centred on today's estimate, to clear its line, with the
    chance ``power`` that one does if the truth equals today's estimate (0.5: the coin-toss size).

    :param per_case: The spread of one case (two arms: the root of the sum of their squares), in the figure's units.
    :param distance: Today's estimate's distance from the line (two arms: their difference), in the same units.
    :param level: The level, as a share.
    :param sided: 1 for a one-sided bound at ``level``; 2 for an interval stated two-sided at ``level``: two arms
        against each other, or an estimate whose two-sided interval must clear its line (what a page prints and what
        a gate's borderline or an unsettled reading is lifted by).
    :param power: The share of such designs that clear, if the truth equals today's estimate.
    :return: The cases (per arm, for two arms).
    :raises NoSpread: The estimate sits on its line, or one case carries no spread.
    """
    if distance == 0 or not math.isfinite(distance):
        raise NoSpread(
            "the estimate sits exactly on its line, so no finite number of cases settles it at today's estimate: a "
            "run of any size centred on the line lands on either side alike"
        )
    if per_case <= 0 or not math.isfinite(per_case):
        raise NoSpread("every case reads alike (no spread per case), so no design size changes what it reads")
    z = (_z_one_sided(level) if sided == 1 else _z_two_sided(level)) + (_z_one_sided(power) if power != 0.5 else 0.0)
    return math.ceil((z * per_case / abs(distance)) ** 2)


def line_cases_to_settle(spread: Spread, line: float, *, sided: Literal[1, 2], power: float) -> int:
    """The cases a design needs for an arm's own figure to settle against ``line`` (a gate, a bar, a hypothetical line):
    for its interval at the spread's level to sit wholly on today's side of it, with the chance ``power`` that one does
    if the truth is today's estimate (0.5: the coin-toss size). The module's note says why a pass rate is read apart.

    :param spread: The figure's spread (:func:`stat_spread`), its ``per_case`` stated.
    :param line: The line, in the figure's units.
    :param sided: 1 for a one-sided bound at the level; 2 for the interval a page prints.
    :param power: The share of such designs that settle, if the truth equals today's estimate.
    :return: The cases, each run as often as today.
    :raises NoSpread: The figure rests on no count, sits on its line, or one case carries no spread.
    """
    if spread.per_case is None:
        raise NoSpread("the figure rests on no stated count, so nothing says what one case's spread is")
    distance = spread.mean - line
    plain = cases_to_separate(spread.per_case, distance, spread.level, sided=sided, power=power)
    if spread.rate is None:
        return plain
    whole = 100.0 if spread.rate == "percent" else 1.0
    z = _z_one_sided(spread.level) if sided == 1 else _z_two_sided(spread.level)
    interval = z * _rate_spread_at(spread, line)
    luck = _z_one_sided(power) * spread.per_case if power != 0.5 else 0.0
    cases = ((interval + luck) / distance) ** 2
    if luck and cases:
        # A count of passes moves in whole cases, so the chance steps about the smooth one (Fleiss's correction).
        cases *= (1.0 + math.sqrt(1.0 + 2.0 / (cases * abs(distance) / whole))) ** 2 / 4.0
    # Against a line at the end of the scale one case that reads away from it settles it, so the size is what usually
    # holds one; against any other line a run without one never does. No interval is stated on fewer than two cases.
    away = spread.mean / whole if distance > 0 else 1.0 - spread.mean / whole
    first = math.log(1.0 - power) / math.log1p(-away) if 0.0 < away < 1.0 else 1.0
    return max(math.ceil(cases), math.ceil(first), 2)


def _rate_spread_at(spread: Spread, line: float) -> float:
    """One case's spread, at today's repeats, were the rate at ``line``: ``sqrt(line (1 - line))`` over the root of the
    trials one case is worth. Those are read back from today's interval, whose half-width ``h`` at rate ``p`` is
    Wilson's over ``z**2 / w`` trials where ``h (1 + w) = sqrt(w p (1 - p) + w**2 / 4)``; or, where the figure states a
    standard error or a count alone, from the binomial spread that has it. The rate's own spread where what it states
    is no rate's: an interval as wide as the scale, a standard error on a rate of none or all."""
    whole = 100.0 if spread.rate == "percent" else 1.0
    rate, at = spread.mean / whole, line / whole
    own = rate * (1.0 - rate)
    assert spread.per_case is not None and spread.n is not None
    half = _z_two_sided(spread.level) * spread.se / whole
    if spread.basis not in ("interval", "half_width"):
        trials = own * (whole / spread.se) ** 2
    elif 0.0 < half < 0.5:
        square, linear = 0.25 - half**2, own - 2.0 * half**2
        reach = math.sqrt(linear**2 + 4.0 * square * half**2) - linear
        trials = 2.0 * square * _z_two_sided(spread.level) ** 2 / reach
    else:
        trials = 0.0
    if trials <= 0.0:
        return spread.per_case
    return whole * math.sqrt(max(0.0, at * (1.0 - at)) * (spread.cases or spread.n) / trials)


def _case_shapes(gap: float, spread: float, null: float) -> list[list[tuple[float, float]]]:
    """The ways one case's value may fall about the null on the unit range, each as the moves the test bets on and
    their weights, with the mean ``null + gap`` and the spread given.

    Normal, held to the range and read at :data:`_QUANTILES`: how a case's share over several repeats falls. And,
    where the mean and spread allow it, all at the range's ends and centre: how a case run once falls, which passes or
    fails outright. The two grow the test's capital at different rates (against a margin, the model on a normal shape
    said 82% of reruns of pass/fail cases where the test called 78%), and nothing here says how often a case ran, so
    a size is read on whichever calls fewer reruns.
    """
    mean = null + gap
    weight = 1.0 / len(_QUANTILES)
    shapes = [[(min(1.0, max(0.0, mean + spread * quantile)) - null, weight) for quantile in _QUANTILES]]
    apart = spread**2 + (mean - 0.5) ** 2
    high, low = 2.0 * apart + (mean - 0.5), 2.0 * apart - (mean - 0.5)
    if high >= 0.0 and low >= 0.0 and high + low <= 1.0:
        shapes.append([(1.0 - null, high), (-null, low), (0.5 - null, 1.0 - high - low)])
    return shapes


def _bounded_power(cases: int, gap: float, spread: float, null: float, tail: float) -> float:
    """The share of reruns of ``cases`` cases the bounded test calls, on the unit range: one case's value about
    ``null + gap`` with ``spread``, tested one-sided at ``tail`` against ``null``; the lesser share of the shapes a
    case's value may take (:func:`_case_shapes`).

    The test's log capital is followed in expectation: each case's stake is the test's own (``sqrt(2 ln(1/tail) /
    (cases * variance so far))``, the variance started at :data:`_PRIOR_VARIANCE`, capped at :data:`_STAKE_CAP` over
    the null), and each case adds its expected log growth and its variance. The test reads the most its capital ever
    reached, so the share is the chance a walk with that drift and variance ever reaches ``ln(1/tail)`` by the last
    case (a Brownian motion's, by reflection), not only that it ends there.
    """
    line = math.log(1.0 / tail)
    cap = _STAKE_CAP / null
    # Stakes settle as the variance is learned, so they are read to three decimals and each one's growth once.
    stakes = [
        float(
            round_half_even(
                min(math.sqrt(2.0 * line * (seen + 1) / (cases * (_PRIOR_VARIANCE + seen * spread**2))), cap), 3
            )
        )
        for seen in range(cases)
    ]
    shares = []
    for shape in _case_shapes(gap, spread, null):
        grown: dict[float, tuple[float, float]] = {}
        for stake in set(stakes):
            logs = [(math.log1p(stake * move), weight) for move, weight in shape]
            mean = math.fsum(one * weight for one, weight in logs)
            grown[stake] = (mean, math.fsum(weight * (one - mean) ** 2 for one, weight in logs))
        growth = math.fsum(grown[stake][0] for stake in stakes)
        variance = math.fsum(grown[stake][1] for stake in stakes)
        shares.append(_reaching(growth, variance, line))
    return min(shares)


def _reaching(growth: float, variance: float, line: float) -> float:
    """The chance a walk of that expected growth and variance in all ever reaches ``line``: a Brownian motion's, by
    reflection."""
    if variance <= 0.0:
        return 1.0 if growth >= line else 0.0
    sd = math.sqrt(variance)
    share = _NORMAL.cdf((growth - line) / sd)
    reflected = 2.0 * growth * line / variance
    if growth > 0.0 and reflected < 700.0:
        share += math.exp(reflected) * _NORMAL.cdf((-line - growth) / sd)
    return min(1.0, share)


@functools.lru_cache(maxsize=4096)
def _bounded_cases_to_separate(
    per_case: float,
    estimate: float,
    line: float,
    level: float,
    *,
    value_range: tuple[float, float],
    sided: Literal[1, 2],
    power: float,
) -> int:
    """The cases at which the bounded test's interval at ``level`` sits wholly on today's side of ``line`` in the
    share ``power`` of reruns, if the truth is today's estimate and one case's spread (this module's The cases the
    strict test needs).

    :param per_case: The spread of one case's value (a reading: of one case's change), in the figure's units.
    :param estimate: Today's estimate, in the same units.
    :param line: The line it is read against (zero for two arms apart; minus the margin for a margin).
    :param level: The level the interval is read at, as a share.
    :param value_range: The inclusive bounds a case's value lies in (a change in points of a rate: -100 to 100).
    :param sided: 2 for the two-sided interval a reading is read on; 1 for a one-sided bound at ``level``.
    :param power: The share of reruns the test calls (0.5: the coin-toss size).
    :return: The cases (each arm, for a paired difference).
    :raises NoSpread: The estimate sits on its line, or the spread is not a number.
    :raises EveryCaseAlike: One case carries no spread.
    :raises PastAnyPlan: No size up to :data:`_SIZE_CAP` cases reaches the share.
    """
    low, high = float(value_range[0]), float(value_range[1])
    distance = estimate - line
    # A distance of rounding (a change of 10 points read as 9.999999999999998 against a 10-point margin) is on the line.
    if abs(distance) <= 1e-9 * (high - low) or not math.isfinite(distance):
        raise NoSpread(
            "the estimate sits exactly on its line, so no finite number of cases settles it at today's estimate: a "
            "run of any size centred on the line lands on either side alike"
        )
    if per_case < 0 or not math.isfinite(per_case):
        raise NoSpread("one case's spread is not a number to plan from")
    width = high - low
    # The test asks whether the mean is above its null: an estimate below its line is read on the range turned over.
    null = (line - low) / width if distance > 0 else (high - line) / width
    if not 0.0 < null < 1.0:
        raise NoSpread("its line sits at an end of the range its values lie in, which no estimate inside it is past")
    gap, spread, alike = abs(distance) / width, per_case / width, per_case == 0
    tail = (1.0 - level) / (2.0 if sided == 2 or alike else 1.0)
    needed = _fewest_cases(lambda cases: _bounded_power(cases, gap, spread, null, tail), power)
    if alike:
        raise EveryCaseAlike(needed)
    return needed


def _fewest_cases(called: Callable[[int], float], power: float) -> int:
    """The fewest cases at which ``called``, the modelled share of reruns of that many cases the strict test calls,
    reaches ``power`` and :data:`_MODEL_MARGIN` over it: doubled until it does, then bisected."""
    asked = power + _MODEL_MARGIN
    failing, reaching = 1, 2
    while called(reaching) < asked:
        if reaching >= _SIZE_CAP:
            raise PastAnyPlan(
                f"the strict test needs more than {spell_count(_SIZE_CAP)} cases to call a change this small against "
                "its spread, which is no size to plan"
            )
        failing, reaching = reaching, min(2 * reaching, _SIZE_CAP)
    while reaching - failing > 1:
        middle = (failing + reaching) // 2
        if called(middle) >= asked:
            reaching = middle
        else:
            failing = middle
    return reaching


def _bound_past(cases: int, rate: float, null: float, tail: float) -> float:
    """The share of runs of ``cases`` cases in which the bounded test shows one arm's rate above ``null``, one-sided at
    ``tail``, each case passing or failing outright at ``rate``: the arm's own bet, its log capital followed in
    expectation as :func:`_bounded_power` follows a paired one's, its line moved by :data:`_OVERSHOOT`."""
    if null <= 0.0 or null >= 1.0:
        return 1.0 if null <= 0.0 else 0.0
    line, cap, spread = math.log(1.0 / tail), _STAKE_CAP / null, rate * (1.0 - rate)
    growth = variance = 0.0
    edges = sorted({0, *(int(cases ** (run / _STAKE_RUNS)) for run in range(_STAKE_RUNS + 1))})
    for start, end in zip(edges, edges[1:]):
        seen = (start + end - 1) / 2
        stake = min(math.sqrt(2.0 * line * (seen + 1) / (cases * (_PRIOR_VARIANCE + seen * spread))), cap)
        passed, failed = math.log1p(stake * (1.0 - null)), math.log1p(-stake * null)
        growth += (end - start) * (rate * passed + (1.0 - rate) * failed)
        variance += (end - start) * spread * (passed - failed) ** 2
    return _reaching(growth, variance, line + _OVERSHOOT * math.sqrt(variance / cases))


def _unpaired_power(cases: int, ahead: float, behind: float, lead: float, tail: float) -> float:
    """The share of reruns of ``cases`` cases an arm in which the bounded test shows one arm's rate past the other's by
    more than ``lead``, on the unit range: the arm ahead's lower bound and the arm behind's upper bound, each one-sided
    at ``tail`` on its own cases, more than ``lead`` apart.

    The two arms run different cases, so their bounds fall independently: the chance they clear one another is that of
    the bound behind falling below each point where they could meet and the bound ahead lying past it.
    """
    points = [behind + (ahead - lead - behind) * step / _MEETING_POINTS for step in range(_MEETING_POINTS + 1)]
    below = [_bound_past(cases, 1.0 - behind, 1.0 - point, tail) for point in points]
    above = [_bound_past(cases, ahead, point + lead, tail) for point in points]
    return below[0] * above[0] + math.fsum(
        (below[step + 1] - below[step]) * (above[step] + above[step + 1]) / 2 for step in range(_MEETING_POINTS)
    )


@functools.lru_cache(maxsize=4096)
def _unpaired_cases_to_separate(
    rate: float, change: float, line: float, level: float, *, sided: Literal[1, 2], power: float
) -> int:
    """The cases each of two arms nothing pairs runs, over cases of its own, for the bounded test's interval at
    ``level`` on the change to sit wholly on today's side of ``line`` in the share ``power`` of reruns, if the truth is
    today's two rates (this module's The cases it needs where nothing pairs the arms).

    :param rate: The pass rate the change is from, as a share.
    :param change: The change in it, as a share.
    :param line: The line the change is read against, as a share (zero for two arms apart; minus the margin).
    :param level: The level the interval is read at, as a share.
    :param sided: 2 for the two-sided interval a reading is read on; 1 for a one-sided bound at ``level``.
    :param power: The share of reruns the test calls (0.5: the coin-toss size).
    :return: The cases each arm runs: at most, where a case ran more than one try.
    :raises NoSpread: The change sits on its line.
    :raises EveryCaseAlike: Neither rate leaves a case any spread.
    :raises PastAnyPlan: No size up to :data:`_SIZE_CAP` cases reaches the share.
    """
    distance = change - line
    if abs(distance) <= 1e-9 or not math.isfinite(distance):
        raise NoSpread(
            "the estimate sits exactly on its line, so no finite number of cases settles it at today's estimate: a "
            "run of any size centred on the line lands on either side alike"
        )
    # Two rates whose change is the stated one: a change read on some of the cases the rate counts can put the other
    # arm's a hair past none or all, and it is the change that is settled, so the pair is moved back within the range.
    base = min(max(rate, -min(change, 0.0)), 1.0 - max(change, 0.0))
    other = base + change
    ahead, behind, lead = (other, base, line) if distance > 0 else (base, other, -line)
    alike = base * (1.0 - base) <= 0.0 and other * (1.0 - other) <= 0.0
    tail = (1.0 - level) / (2.0 if sided == 2 or alike else 1.0) / 2.0
    needed = _fewest_cases(lambda cases: _unpaired_power(cases, ahead, behind, lead, tail), power)
    if alike:
        raise EveryCaseAlike(needed)
    return needed


@functools.lru_cache(maxsize=4096)
def _bounded_detectable_gap(
    per_case: float, cases: int, level: float, *, value_range: tuple[float, float], sided: Literal[1, 2], power: float
) -> float | None:
    """The smallest true gap from the centre of the range (no change, for a paired difference) that the bounded test
    calls in the share ``power`` of runs of ``cases`` cases: what a run of that size could have shown by the strict
    test, the other way round from :func:`_bounded_cases_to_separate` and on the same model.

    :param per_case: The spread of one case's value, in the figure's units.
    :param cases: The cases a run holds (each arm, for a paired difference).
    :param level: The level the interval is read at, as a share.
    :param value_range: The inclusive bounds a case's value lies in.
    :param sided: 2 for the two-sided interval a reading is read on; 1 for a one-sided bound at ``level``.
    :param power: The share of runs the test calls.
    :return: The gap, in the figure's units; None where the test calls no gap the range allows that often at so few
        cases.
    :raises NoSpread: One case carries no spread to plan from.
    """
    if per_case < 0 or not math.isfinite(per_case):
        raise NoSpread("one case's spread is not a number to plan from")
    width = float(value_range[1]) - float(value_range[0])
    spread = per_case / width
    tail = (1.0 - level) / (2.0 if sided == 2 else 1.0)
    asked = power + _MODEL_MARGIN
    missed, called = 0.0, 0.5
    if cases < 1 or _bounded_power(cases, called, spread, 0.5, tail) < asked:
        return None
    for _ in range(40):
        middle = (missed + called) / 2.0
        if _bounded_power(cases, middle, spread, 0.5, tail) >= asked:
            called = middle
        else:
            missed = middle
    return called * width


#: The bounds one case's change in a pass rate lies in, in points: failed on one arm and passed on the other.
_CHANGE_RANGE = (-100.0, 100.0)


class RerunRead(NamedTuple):
    """The read a size against no change is for, and how strictly it judges.

    :ivar level: The level the row is called at then, as a share: its test calls it exactly where its interval at it
        leaves zero out.
    :ivar fresh: Whether it is the one look of a new campaign, every case new. Else it is this campaign's next look, whose
        cases are today's with the ones added.
    """

    level: float
    fresh: bool


def row_level(share: float, rows: int) -> float:
    """The level one of a campaign's rows is called at while no other is: one minus its even part of what the read may
    spend of the 1 in 20 (:mod:`~threetears.evals.analysis.shown`).

    :param share: The part of the 1 in 20 the read may spend (:func:`~threetears.evals.analysis.significance.read_share`).
    :param rows: The rows the campaign is decided on; none reads as one.
    :return: The level, as a share.
    """
    return 1.0 - SIGNIFICANCE_ALPHA * share / max(rows, 1)


def rerun_read(planned: int | None, taken: int | None, rows: int, *, fresh: bool = False) -> RerunRead:
    """The read that would judge a rerun of a row: the campaign's next look, or, where its plan is spent, the one look
    of a new campaign that declares one.

    :param planned: The looks the plan in force allows; None where none is.
    :param taken: The looks taken; None where they were never recorded, which reads as one.
    :param rows: The rows the campaign is decided on, which a new one is taken to be decided on too.
    :param fresh: Whether only a new campaign can answer, whatever this one has left: a question or a pick set on its results.
    :return: It.
    """
    share = 0.0 if fresh else read_share(planned, (taken or 1) + 1)
    return RerunRead(row_level(share or read_share(1, 1), rows), fresh=not share)


def _fewest_flips(alpha: float) -> int:
    """The fewest cases at which the sign-flip calls a row at ``alpha`` with every one of them falling the same way."""
    cases = 1
    while 2.0 ** (1 - cases) > alpha:
        cases += 1
    return cases


@functools.lru_cache(maxsize=4096)
def _sign_flip_cases_to_call(per_case: float, change: float, alpha: float, power: float) -> int:
    """The cases at which the sign-flip calls a change at ``alpha``, two-sided, in the share ``power`` of runs, if the
    truth is today's change and one case's spread (this module's The cases a call of better or worse needs).

    :raises NoSpread: The change is none, or the spread is not a number.
    :raises EveryCaseAlike: One case carries no spread.
    :raises PastAnyPlan: It needs more than :data:`_SIZE_CAP` cases.
    :raises NoSpread: An even chance's size is asked for, and it is under :data:`_EVEN_CASES` cases.
    """
    gap = abs(change)
    if gap <= 1e-9 * (_CHANGE_RANGE[1] - _CHANGE_RANGE[0]) or not math.isfinite(gap):
        raise NoSpread(
            "the estimate sits exactly on its line, so no finite number of cases settles it at today's estimate: a "
            "run of any size centred on the line lands on either side alike"
        )
    if per_case < 0 or not math.isfinite(per_case):
        raise NoSpread("one case's spread is not a number to plan from")
    fewest = _fewest_flips(alpha)
    if per_case == 0:
        raise EveryCaseAlike(fewest)
    # A normal test's size is under a t test's, by a few cases, so the search starts there.
    normal = ((_z_two_sided(1.0 - alpha) + _NORMAL.inv_cdf(power)) * per_case / gap) ** 2
    if normal * _SIGN_FLIP_LOSS > _SIZE_CAP:
        raise PastAnyPlan(
            f"the test needs more than {spell_count(_SIZE_CAP)} cases to call a change this small against its spread, "
            "which is no size to plan"
        )
    cases = max(math.ceil(normal), 2)
    while paired_t_power(cases, gap, per_case, alpha=alpha) < power:
        cases += 1
    size = max(math.ceil(_SIGN_FLIP_LOSS * cases - 1e-9), fewest)
    if power <= 0.5 and size < _EVEN_CASES:
        raise NoSpread(
            f"under {spell_count(_EVEN_CASES)} cases the test's luck moves in steps too wide to say which size calls the "
            "change half the time; plan on the size that calls it four times in five"
        )
    return size if size >= _FEW_CASES else min(size + _FEW_MORE, _FEW_CASES)


def shown_gap(per_case: float, cases: int, level: float, *, power: float) -> float | None:
    """The smallest true change in a pass rate, in points, that a run of ``cases`` paired cases is called better or worse on
    in the share ``power`` of runs: the size a call needs (:func:`reading_cases_to_settle`), read the other way.

    :param per_case: The spread of one case's change, in points.
    :param cases: The cases both arms run.
    :param level: The level the row is called at, as a share (:func:`row_level`).
    :param power: The share of runs called.
    :return: The gap; None where so few cases can call none.
    :raises NoSpread: One case carries no spread to plan from.
    """
    if per_case <= 0 or not math.isfinite(per_case):
        raise NoSpread("one case's spread is not a number to plan from")
    alpha = 1.0 - level
    sized = cases if cases >= _FEW_CASES or power <= 0.5 else cases - _FEW_MORE
    pairs = int(sized / _SIGN_FLIP_LOSS + 1e-9)
    if pairs < 2 or sized < _fewest_flips(alpha):
        return None
    gap = paired_detectable_difference(pairs, per_case, alpha=alpha, power=power)
    return gap if gap <= _CHANGE_RANGE[1] else None


def reading_cases_to_settle(
    per_case: float | None,
    change: float,
    line: float,
    level: float,
    *,
    sided: Literal[1, 2],
    power: float,
    rate: float | None = None,
    test: Literal["bounded", "sign_flip"] = "bounded",
) -> int:
    """The cases each arm runs for a rerun of a reading (a candidate's change in pass rate from the control, in
    points) to be called against ``line`` by the rule that decides the claim, in the share ``power`` of reruns.

    **The one place that says which rule sizes a reading.** Better or worse, a pass rate over the same cases is called
    by the sign-flip (``test="sign_flip"``, :func:`_sign_flip_cases_to_call`). Against a margin or a floor, and on a share
    that is no yes or no, the bounded test decides: on the case differences where the two arms pair by case
    (:func:`_bounded_cases_to_separate`, on the change's range), and on each arm's own cases where they share too few to
    pair (:func:`_unpaired_cases_to_separate`, from the two arms' rates), which is also how two such arms are called
    better or worse. Every size a page prints for a pass rate read between two arms, and the plan of a step that adds
    cases to one, is read here, so a change of the deciding rule changes them together. The size is the whole of one
    run read once at ``level``: for a further look at the same campaign, its total, today's cases among it.

    :param per_case: The spread of one case's change, in points; None where nothing pairs the two arms' cases.
    :param change: Today's change, in points.
    :param line: The line it is read against, in points (zero for no change; minus the margin for a margin).
    :param level: The level the claim is read at, as a share.
    :param sided: 2 for the two-sided interval a reading is read on; 1 for a one-sided bound at ``level``.
    :param power: The share of reruns called (0.5: the coin-toss size).
    :param rate: The pass rate the change is from, in points, which sizes a change no case spread is stated for.
    :param test: The test that calls it where the arms pair by case. ``sign_flip`` is two-sided and reads no line but zero.
    :return: The cases each arm runs; unpaired, of its own and at most, where a case ran more than one try.
    :raises NoSpread: As the rule that sizes it (:class:`EveryCaseAlike`, which states the fewest cases that could,
        and :class:`PastAnyPlan` among them), or neither a case spread nor a rate is given.
    :raises ValueError: The sign-flip is asked of a line but zero, or of one side.
    """
    if test == "sign_flip" and (line != 0.0 or sided != 2):
        raise ValueError(
            f"the sign-flip calls a change from none, either way; it was asked of the line {line}, {sided}-sided"
        )
    if per_case is not None and test == "sign_flip":
        return _sign_flip_cases_to_call(per_case, change, 1.0 - level, power)
    if per_case is not None:
        return _bounded_cases_to_separate(
            per_case, change, line, level, value_range=_CHANGE_RANGE, sided=sided, power=power
        )
    if rate is None:
        raise NoSpread("neither the spread of one case's change nor the rate it is from is stated")
    return _unpaired_cases_to_separate(rate / 100, change / 100, line / 100, level, sided=sided, power=power)


def margin_rerun_parts(planned: int | None, taken: int | None) -> int:
    """Into how many parts a rerun's look cuts the error of a claim that a pass rate stays inside the margin its aspect
    accepts (:func:`~threetears.evals.analysis.significance.look_parts`): the campaign's next look's with no plan, and
    under one the parts every look it plans shares.

    :param planned: The looks the plan in force allows; None where none is.
    :param taken: The looks taken; None where they were never recorded, which reads as one.
    :return: The parts.
    """
    return planned or look_parts(None, (taken or 1) + 1) or 1


def reading_rerun_level(
    stated: float | None, *, change: float, line: float, planned_looks: int | None = None, taken: int | None = None
) -> float:
    """At what level the bounded test will read a rerun of a reading against its margin's or its floor's line, two-sided:
    the one rule for every such size a page prints for it. (Against no change, :func:`rerun_read`.)

    - **Inside the line**: the claim is "no worse than the margin", a claim of safety read with no correction over
      aspects. An aspect's margin (``taken``) pays for its looks, planned or not (:func:`margin_rerun_parts`). A floor is
      read at the nominal level (:data:`DEFAULT_LEVEL`), and under a plan of looks at the tighter one every look's claim of
      safety is read at (:func:`~threetears.evals.analysis.significance.looks_confidence`).
    - **Past it**: the claim is a drop past the margin, read at the level the reading's interval states. Where it states
      none the nominal one is read.

    :param stated: The level the reading's interval states, as a share; None where it states none.
    :param change: Today's change, in points.
    :param line: The margin's or floor's line the rerun is read against, in points.
    :param planned_looks: The looks the aspect's design declares; None where it declares none.
    :param taken: The looks the aspect has had, where the line is its margin's; None for a floor's.
    :return: The level, as a share.
    """
    if change > line:
        return looks_confidence(
            DEFAULT_LEVEL, planned_looks if taken is None else margin_rerun_parts(planned_looks, taken)
        )
    return DEFAULT_LEVEL if stated is None else stated


def reading_detectable_gap(per_case: float, cases: int, level: float, *, power: float) -> float | None:
    """The smallest true change in pass rate, in points, that the bounded test, which decides a margin and a floor, calls
    in the share ``power`` of runs of ``cases`` cases each arm: :func:`reading_cases_to_settle` read the other way, by
    the same test. (What a call of better or worse finds: :func:`shown_gap`.)

    :param per_case: The spread of one case's change, in points.
    :param cases: The cases each arm runs.
    :param level: The level the claim is read at, as a share.
    :param power: The share of runs called.
    :return: The gap, in points; None where the rule calls no gap on so few cases.
    :raises NoSpread: As :func:`_bounded_detectable_gap`.
    """
    return _bounded_detectable_gap(per_case, cases, level, value_range=_CHANGE_RANGE, sided=2, power=power)


def wrong_side_share(distance: float, se: float) -> float:
    """How often a fresh design of today's size reads its estimate on the other side of the line (or the other arm
    ahead), if the truth equals today's estimate: ``Phi(-|distance| / se)``.

    :param distance: Today's estimate's distance from the line, or the two arms' difference.
    :param se: Its standard error at today's size.
    :return: The share of such designs, 0 to one half; one half for an estimate exactly on its line.
    :raises NoSpread: The distance is not a number, or the estimate carries no spread.
    """
    if not math.isfinite(distance):
        raise NoSpread("the estimate's distance from its line is not a number")
    if se <= 0 or not math.isfinite(se):
        raise NoSpread("the estimate carries no spread, so a fresh run reads it exactly again")
    return _NORMAL.cdf(-abs(distance) / se)
