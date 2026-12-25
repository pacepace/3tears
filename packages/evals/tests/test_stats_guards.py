"""Fast guards for the certified claims: each in seconds, each failing for a wrong formula in the bet, its tilt, its
weights, its hedge, its interval or its threshold, so every build sees a change the certificate's long counts would
only see when certified again (``stats_certificate.py``; ``docs/testing.md`` names, for each claim, its guard).

Two bets read a quick comparison: a yes/no reading by which way each case falls
(:func:`~threetears.evals.analysis.stats.direction_bet`), a score, and a claim of no worse than a margin, by the mixture
bet (:func:`~threetears.evals.analysis.stats.bounded_separation_p`). Each has its guards.

- **Exact computations.** Paired differences of 0 and 1 are signs (a tie moves no bet), so each bet's reading of every
  sequence of up to twelve signs is enumerated, and its count of separations in each direction pinned; from them, the
  exact chance that a single read of twelve pass/fail cases under the null separates.
- **Pinned outputs.** Golden p values (the mixture staked toward the asked side, evenly, and the other way), e-values and
  intervals for fixed samples, read through the statistics functions and through ``Eval.run``'s primary.
- **Small seeded runs.** The first shard of each restated claim, pinned at the counts the product gave for it when it
  ran through ``Eval.run`` shard by shard; and the first comparisons of each luck claim, as the luck figure counts them.
"""

from __future__ import annotations

import itertools
import math
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import pytest

from threetears.evals import Eval, grader
from threetears.evals.analysis.report.luck_words import luck_band
from threetears.evals.analysis.stats import (
    DECLARED_DIRECTION_SHARE,
    SIGNIFICANCE_ALPHA,
    bet_evidence,
    bounded_difference_interval,
    bounded_separation_p,
    direction_bet,
)

from packages.evals.tests import luck_nulls
from packages.evals.tests.null_newcomers import (
    PLANNED_ADD,
    PLANNED_READS,
    PLANNED_START,
    QUESTION,
    came_to,
    horizon_crossed,
    missed_side,
    rereadable,
    small_continued,
    small_covers,
    small_once,
)

#: The range a pass rate, or a score of 0 to 1, is read on.
RATE = (0.0, 1.0)

# --- exact: every sign sequence --------------------------------------------------------------------------------------


def _signed(signs: Sequence[int]) -> tuple[list[float], list[float]]:
    """Two pass/fail arms whose paired differences are ``signs``: +1 the second arm alone passed, -1 the first."""
    return [1.0 if s < 0 else 0.0 for s in signs], [1.0 if s > 0 else 0.0 for s in signs]


def _separations(toward: float, most: int) -> tuple[list[int], list[int]]:
    """For each count of signs from 2 to ``most``, how many of the sequences separate at α upward and downward under the
    bet staked ``toward`` the upward side."""
    up, down = [], []
    for j in range(2, most + 1):
        tally: Counter[bool] = Counter()
        for signs in itertools.product((1, -1), repeat=j):
            p = bounded_separation_p(*_signed(signs), paired=True, value_range=RATE, mixture=True, toward=toward)
            if p is not None and p < SIGNIFICANCE_ALPHA:
                tally[sum(signs) > 0] += 1
        up.append(tally[True])
        down.append(tally[False])
    return up, down


#: Every sequence of 2 to 12 signs: how many separate upward and downward, staked nine tenths up and evenly.
_TILTED_UP = [0, 0, 0, 0, 1, 2, 4, 8, 22, 44, 87]
_TILTED_DOWN = [0, 0, 0, 0, 0, 0, 0, 0, 1, 2, 5]
_EVEN = [0, 0, 0, 0, 0, 1, 2, 4, 8, 23, 46]


def test_every_sign_sequence_separates_as_counted_staked_toward_the_asked_side_and_evenly() -> None:
    """The bet over every sequence of up to twelve signs, enumerated: staked nine tenths up, all six up first separates
    at six signs, and a move against the question needs nine; staked evenly the two sides are mirror images and need
    seven. A dropped or flipped tilt, other weights, another cap or another α each move these counts."""
    assert _separations(DECLARED_DIRECTION_SHARE, 12) == (_TILTED_UP, _TILTED_DOWN)
    assert _separations(0.5, 12) == (_EVEN, _EVEN)


#: How many of the sequences of 2 to 12 signs the direction bet decides upward, for one candidate and for three; as many
#: are decided downward, since it leans no way.
_DIRECTION = {20.0: [0, 0, 0, 0, 1, 2, 4, 8, 16, 32, 64], 60.0: [0, 0, 0, 0, 0, 0, 1, 2, 4, 8, 16]}


@pytest.mark.parametrize("bar", sorted(_DIRECTION))
def test_the_direction_bet_decides_every_sign_sequence_as_counted_the_same_either_way(bar: float) -> None:
    """The bet on which way each case falls, over every sequence of up to twelve signs: all of six one way decide one
    candidate, and all of eight one of three. A dropped size, a lean, or a whole capital a side in place of a half
    moves these counts."""
    for most, pinned in zip(range(2, 13), _DIRECTION[bar], strict=True):
        points = [direction_bet(*_signed(signs)).decided_at(bar) for signs in itertools.product((1, -1), repeat=most)]
        decided = Counter(point[1] for point in points if point is not None)
        assert (decided[True], decided[False]) == (pinned, pinned), most


def test_a_tie_moves_no_bet() -> None:
    """A tied pair is a value at the null's own mean, so each bet's reading of signs is its reading of the cases."""
    signs = [1, 1, -1, 1, 1, 1, -1, 1, 1, 1]
    a, b = _signed(signs)
    tied_a, tied_b = [*a[:3], 1.0, 0.0, *a[3:], 0.0], [*b[:3], 1.0, 0.0, *b[3:], 0.0]
    for toward in (0.5, DECLARED_DIRECTION_SHARE):
        p = bounded_separation_p(a, b, paired=True, value_range=RATE, mixture=True, toward=toward)
        tied = bounded_separation_p(tied_a, tied_b, paired=True, value_range=RATE, mixture=True, toward=toward)
        assert p == pytest.approx(tied, rel=1e-12)
    assert direction_bet(a, b).evidence == pytest.approx(direction_bet(tied_a, tied_b).evidence, rel=1e-12)


def test_a_single_read_of_twelve_pass_fail_cases_under_the_null_separates_at_most_alpha_exactly() -> None:
    """Under the pass/fail null (each case passing at a share drawn from 0.1 to 0.5 on both arms), a case is a sign with
    chance q = E[2s(1 - s)] = 59/150 and a tie otherwise, each sign even; so the chance the bet that reads it, the
    direction bet, has decided by twelve cases is the binomial mixture of the enumerated counts, exactly: 0.9915%, at most
    α."""
    q = 0.6 - 2 * (0.5**3 - 0.1**3) / (3 * 0.4)
    assert q == pytest.approx(59 / 150)
    rate = sum(
        math.comb(12, j) * q**j * (1 - q) ** (12 - j) * 2 * one_way / 2**j
        for j, one_way in zip(range(2, 13), _DIRECTION[20.0], strict=True)
    )
    assert rate == pytest.approx(0.0099151898, rel=1e-8)
    assert rate <= SIGNIFICANCE_ALPHA


def test_each_end_of_the_interval_is_a_one_sided_bound_on_every_sign_sequence() -> None:
    """A score's interval (the even hedge's confidence sequence at 90%, read on the capital now) over every sequence
    of up to eight signs, a true difference of zero: its lower end passes zero only on all signs up, from six signs on,
    and its upper end only on all down; each side's chance at eight signs, 1/256, is at most α, the bound each end
    states. An interval read at 1 − α, or narrowed, passes zero on more of them."""
    lows, highs = [], []
    for j in range(2, 9):
        low = high = 0
        for signs in itertools.product((1, -1), repeat=j):
            interval = bounded_difference_interval(
                *_signed(signs),
                paired=True,
                value_range=RATE,
                confidence=1 - 2 * SIGNIFICANCE_ALPHA,
                mixture=True,
                current=True,
            )
            assert interval is not None
            low += interval[0] > 0
            high += interval[1] < 0
        lows.append(low)
        highs.append(high)
    assert lows == highs == [0, 0, 0, 0, 1, 1, 1]
    assert 1 / 2**8 <= SIGNIFICANCE_ALPHA


# --- pinned outputs --------------------------------------------------------------------------------------------------

_THIRD = 1 / 3

#: Fixed samples (control, contrast): three trials a case over twelve cases; twenty pass/fail cases mostly up; sixteen
#: mostly down.
_SAMPLES: dict[str, tuple[list[float], list[float]]] = {
    "k3-12": (
        [0, _THIRD, 2 * _THIRD, _THIRD, 0, _THIRD, 2 * _THIRD, _THIRD, _THIRD, 0, 2 * _THIRD, _THIRD],
        [_THIRD, 2 * _THIRD, 2 * _THIRD, 1, _THIRD, _THIRD, 1, 2 * _THIRD, 0, _THIRD, 1, 2 * _THIRD],
    ),
    "k1-20-up": (
        [0, 1, 0, 0, 1, 0, 1, 0, 0, 0, 1, 0, 0, 1, 0, 0, 0, 1, 0, 0],
        [1, 1, 0, 1, 1, 0, 1, 1, 0, 1, 1, 1, 0, 1, 1, 0, 1, 1, 1, 0],
    ),
    "k1-16-down": (
        [1, 1, 0, 1, 1, 1, 0, 1, 1, 1, 1, 0, 1, 1, 1, 1],
        [0, 1, 0, 1, 0, 0, 0, 1, 0, 1, 0, 0, 1, 0, 0, 1],
    ),
}

#: Each sample's p staked nine tenths up, evenly and nine tenths down; its e-values up and down; and its intervals at
#: 90% and 95% on the most the capital reached; and at 90% on the capital now, as a score decided on is drawn.
_GOLDEN: dict[
    str,
    tuple[
        tuple[float, float, float], tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float]
    ],
] = {
    "k3-12": (
        (0.19644264061949343, 0.3452627954157681, 1.0),
        (5.639094474959404, 0.1535945333989539),
        (-0.12548302178038284, 0.48687962407711893),
        (-0.18503202556166798, 0.5223110526567325),
        (-0.12548302178038284, 0.48687962407711893),
    ),
    "k1-20-up": (
        (0.015048295765425847, 0.027079284587393396, 0.1350532415903887),
        (73.83373527002061, 0.02345964756920471),
        (0.08922183061949873, 0.7064218416344374),
        (0.04037408474832738, 0.7283258262090384),
        (0.0847714288160204, 0.7064218416344374),
    ),
    "k1-16-down": (
        (0.23903985871514394, 0.048080926623245666, 0.026728581923085762),
        (0.029686412941786006, 41.56684968694822),
        (-0.7469679876812734, -0.0625234038598137),
        (-0.772888931169291, -0.003200092032784596),
        (-0.7667127677268581, -0.05869566732144449),
    ),
}


@pytest.mark.parametrize("sample", sorted(_SAMPLES))
def test_the_bet_reads_fixed_samples_as_pinned(sample: str) -> None:
    """Each fixed sample's p (staked toward the asked side, evenly, the other way), its e-values and its intervals at 90%
    and 95%, to the digits: any change to the bet's stakes, weights, hedge, cap or interval moves them."""
    a, b = (list(map(float, side)) for side in _SAMPLES[sample])
    ps, evidence, ninety, ninety_five, now = _GOLDEN[sample]
    for toward, pinned in zip((DECLARED_DIRECTION_SHARE, 0.5, 1 - DECLARED_DIRECTION_SHARE), ps, strict=True):
        read = bounded_separation_p(a, b, paired=True, value_range=RATE, mixture=True, toward=toward)
        assert read == pytest.approx(pinned, rel=1e-9), toward
    assert bet_evidence(a, b, value_range=RATE) == pytest.approx(evidence, rel=1e-9)
    for confidence, pinned_interval in ((0.90, ninety), (0.95, ninety_five)):
        interval = bounded_difference_interval(a, b, paired=True, value_range=RATE, confidence=confidence, mixture=True)
        assert interval == pytest.approx(pinned_interval, rel=1e-9, abs=1e-12), confidence
    current = bounded_difference_interval(
        a, b, paired=True, value_range=RATE, confidence=0.90, mixture=True, current=True
    )
    assert current == pytest.approx(now, rel=1e-9, abs=1e-12)


#: Each sample's p under the direction bet, its evidence up and down now, and its intervals for one candidate and three.
_DIRECTION_GOLDEN: dict[
    str, tuple[float, tuple[float, float], tuple[float, float], tuple[float, float], int | None]
] = {
    "k3-12": (
        0.06947186619105059,
        (6.4238032539174865, 0.04736266003619687),
        (-0.07289793486870622, 0.4889653047239335),
        (-0.1543429506227767, 0.5443967726489518),
        None,
    ),
    "k1-20-up": (
        0.012634164931415445,
        (79.15046268815543, 0.008049035773280932),
        (0.026704901846096616, 0.8334721538016312),
        (0.003554917527435464, 0.8943961552928158),
        15,
    ),
    "k1-16-down": (
        0.024648309590230493,
        (0.010929604326378543, 40.570733515792746),
        (-0.9238510349773605, -0.014297531604825053),
        (-0.9752688975671049, 0.005896497728826944),
        14,
    ),
}


@pytest.mark.parametrize("sample", sorted(_SAMPLES))
def test_the_direction_bet_reads_fixed_samples_as_pinned(sample: str) -> None:
    """Each fixed sample's p, its evidence, its interval at both bars and when it was decided, to the digits: any change to
    the bet's sizes, its halves or its interval moves them."""
    a, b = (list(map(float, side)) for side in _SAMPLES[sample])
    p, evidence, one, three, decided = _DIRECTION_GOLDEN[sample]
    bet = direction_bet(a, b)
    assert bet.p == pytest.approx(p, rel=1e-9) and bet.evidence == pytest.approx(evidence, rel=1e-9)
    assert bet.interval(20.0) == pytest.approx(one, abs=1e-9) and bet.interval(60.0) == pytest.approx(three, abs=1e-9)
    point = bet.decided_at(20.0)
    assert (None if point is None else point[0]) == decided


def _passed(case: Mapping[str, Any], answer: Any) -> bool:
    return bool(answer)


def _scored(case: Mapping[str, Any], answer: Any) -> float:
    return float(answer)


def _scripted(name: str, answers: Sequence[bool]) -> Callable[[Mapping[str, Any]], Any]:
    def run(case: Mapping[str, Any]) -> bool:
        return answers[int(case["n"])]

    run.__name__ = name
    return run


@pytest.mark.parametrize(("better", "pinned"), [(True, 0.015048295765425847), (False, 0.1350532415903887)])
async def test_a_score_the_question_is_decided_on_is_read_staked_toward_the_asked_side(
    better: bool, pinned: float
) -> None:
    """Through ``Eval.run``, eight cases where v2 alone scores 1 on every one, or 0 on every one v1 scores 1: the primary's
    p is the bet staked nine tenths toward the side the question asks about (v2 better), so the move it asks about
    reads 0.0150 and the move against it 0.1351, where the even hedge would read 0.0271 either way. A tilt dropped or
    flipped where the family reads its primary moves both."""
    cases = [{"id": f"c{n:03d}", "n": n} for n in range(8)]
    arms = {"v1": _scripted("v1", [not better] * 8), "v2": _scripted("v2", [better] * 8)}
    graded = grader(_scored, range=RATE)
    result = await Eval(cases, arms, [graded], k=1, name="tilt", question=QUESTION).run(store=":memory:")
    (family,) = result.report.bundle.multiple_comparisons.families
    (primary,) = [comparison for comparison in family.comparisons if comparison.name == family.primary]
    assert primary.basis == "bounded" and primary.p_adjusted == pytest.approx(pinned, rel=1e-9)
    assert primary.verdict == ("improved" if better else "not_separated")


@pytest.mark.parametrize("better", [True, False])
async def test_a_yes_no_reading_the_question_is_decided_on_leans_no_way(better: bool) -> None:
    """The same eight cases as passes and failures: the move the question asks about and the move against it read one p,
    the direction bet's, and either decides."""
    cases = [{"id": f"c{n:03d}", "n": n} for n in range(8)]
    arms = {"v1": _scripted("v1", [not better] * 8), "v2": _scripted("v2", [better] * 8)}
    result = await Eval(cases, arms, [_passed], k=1, name="level", question=QUESTION).run(store=":memory:")
    (family,) = result.report.bundle.multiple_comparisons.families
    (primary,) = [comparison for comparison in family.comparisons if comparison.name == family.primary]
    assert primary.basis == "direction" and primary.p_adjusted == pytest.approx(0.012634164931415445, rel=1e-9)
    assert primary.verdict == ("improved" if better else "regressed") and primary.decided_at_cases == 6


# --- small seeded runs, restated -------------------------------------------------------------------------------------


def test_the_first_shard_of_each_small_n_claim_counts_as_the_product_did() -> None:
    """The first shard of each small-n claim, restated, as the certification holds the restatement to ``Eval.run``: single
    reads at twelve cases (200 a null) separate 4 times and once under the two nulls; continued to five reads (150 a null),
    (separated, evidence for v2 ever strong, against it) as below; at a true difference of 0.3, none of 200 intervals
    misses it on either side; and of 200 newcomers asking a gate, and 200 pointing a late question at the leader, 5 and 6
    separate continued, and 9 and 3 read once at sixteen cases.

    The skewed newcomers' versions differ case by case and are alike only on average, which "better" does not cover (owner
    ruling, 2026-12-24: more than luck on the cases tested): 25 of 200 separate read once, all of them upward, where the
    third the arm gains three times in four outweighs the whole it loses the fourth."""
    once = [
        sum(small_once(null, f"once-{null}-0-{i}")[0].decided for i in range(200))
        for null in ("binary", "onramp", "skewed")
    ]
    assert once == [4, 1, 25]
    for null, pinned in (("binary", (3, 3, 2)), ("onramp", (3, 3, 2)), ("skewed", (29, 21, 0))):
        came = [came_to(small_continued(null, f"continued-{null}-0-{i}")) for i in range(150)]  # type: ignore[arg-type]
        counted = (
            sum(c.separated for c in came),
            sum(c.strong_better for c in came),
            sum(c.strong_worse for c in came),
        )
        assert counted == pinned, null
    sides = [missed_side(small_covers(f"cover-0-{i}")) for i in range(200)]
    assert (sides.count("low"), sides.count("high")) == (0, 0)
    asked = [
        sum(small_continued("binary", f"{asks}-{i}", asks)[-1].decided for i in range(200)) for asks in ("gate", "late")
    ]
    assert asked == [5, 6]
    once = [
        sum(small_continued("binary", f"{asks}-once-{i}", asks, start=16, reads=1)[-1].decided for i in range(200))
        for asks in ("gate", "late")
    ]
    assert once == [9, 3]


def test_the_first_shards_of_the_no_question_claims_count_as_the_product_did() -> None:
    """Continued with no question, the first two shards of fifty separate twice each; re-run whole, the first separates
    six times; and the drained watcher's horizon, 300 paths of 120 pass/fail pairs and 100 of 420 pairs of three trials,
    crosses 12 and 2 times."""
    continued = [sum(rereadable(f"continued-{s}-{i}", continued=True)[-1].decided for i in range(50)) for s in (0, 1)]
    assert continued == [2, 2]
    assert sum(rereadable(f"rerun-0-{i}", continued=False)[-1].decided for i in range(50)) == 6
    assert sum(horizon_crossed(f"horizon-k1-{i}", 1, 120) for i in range(300)) == 12
    assert sum(horizon_crossed(f"horizon-k3-{i}", 3, 420) for i in range(100)) == 2


def test_the_first_shards_of_the_planned_onramp_claim_count_as_restated() -> None:
    """The on-ramp's held-out plans (read at twenty-four apps, then continued once with eight more), under its null: the
    first four shards of 150 separate 1, 1, 3 and 0 times, and every newcomer not decided at twenty-four reads again at
    thirty-two. Counted by this restatement on these seeds, which ``restated-as-product.small-planned`` holds to
    ``Eval.run``."""
    planned: dict[str, Any] = {"start": PLANNED_START, "reads": PLANNED_READS, "add": PLANNED_ADD}
    counts = []
    for shard in range(4):
        reads = [small_continued("onramp", f"planned-onramp-{shard}-{i}", **planned) for i in range(150)]
        assert all(len(each) == 2 and each[1].cases == 32 for each in reads if not each[0].decided), shard
        counts.append(sum(came_to(each).separated for each in reads))
    assert counts == [1, 1, 3, 0]


# --- the luck figure --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("family", "cases", "pinned"),
    [
        ("passfail", 12, (400, 12, 1)),
        ("passfail", 40, (60, 4, 0)),
        ("shares", 12, (400, 13, 0)),
        ("shares", 40, (60, 4, 0)),
        ("scores", 12, (400, 27, 3)),
        ("scores", 40, (60, 4, 0)),
        ("costs", 12, (400, 43, 2)),
        ("costs", 40, (60, 5, 1)),
        ("shares-lost", 12, (231, 18, 1)),
        ("shares-lost", 40, (39, 5, 0)),
        ("costs-lost", 12, (220, 22, 3)),
        ("costs-lost", 40, (35, 0, 0)),
    ],
)
def test_the_first_comparisons_of_each_luck_claim_count_as_pinned(
    family: luck_nulls.Family, cases: int, pinned: tuple[int, int, int]
) -> None:
    """The first comparisons of each luck row (400 over twelve cases, 60 over forty), identical arms: how many are shown
    a figure, read 10% or less, and read 1% or less."""
    counted = luck_nulls.count(family, cases, range(400 if cases == 12 else 60))
    assert (counted["n"], counted["likely"], counted["clear"]) == pinned


def test_the_first_ranges_of_the_luck_claims_agree_with_the_luck_beside_them_and_hold_a_shift() -> None:
    """Over twelve cases of each family the range holds zero exactly where luck is over 10%, twenty times; and over 400
    comparisons a known shift apart it leaves the shift out 27 times (scores) and 43 (costs)."""
    for family in luck_nulls.RANGED:
        assert luck_nulls.count_ranges(family, 12, range(20)) == {"n": 20, "held": 20}
    missed = [luck_nulls.count_shifted(family, 12, range(400))["missed"] for family in luck_nulls.SHIFTS]
    assert missed == [27, 43]


def test_a_range_that_parts_from_its_luck_is_seen(monkeypatch: pytest.MonkeyPatch) -> None:
    """The exact claim can fail: a range that leaves zero out where luck is high, or is left out where cases moved
    apart, does not agree."""
    apart = [0.0] * 8, [0.5, -0.5, 0.25, -0.25, 0.5, -0.5, 0.25, 0.0]
    assert luck_nulls.range_agrees(*apart)
    monkeypatch.setattr(luck_nulls, "luck_range", lambda *_, **__: (0.1, 0.2))
    assert not luck_nulls.range_agrees(*apart)
    monkeypatch.setattr(luck_nulls, "luck_range", lambda *_, **__: None)
    assert not luck_nulls.range_agrees(*apart)
    assert luck_nulls.range_agrees([0.0] * 8, [0.5] * 8)


def test_the_luck_claims_edges_are_a_pages_own() -> None:
    assert luck_band(luck_nulls.CLEAR_EDGE) == "likely" and luck_band(luck_nulls.CLEAR_EDGE * 0.999) == "clear"
    assert luck_band(luck_nulls.LIKELY_EDGE) == "likely" and luck_band(luck_nulls.LIKELY_EDGE * 1.001) == "chance"
