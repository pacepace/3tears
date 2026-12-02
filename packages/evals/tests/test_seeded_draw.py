"""The package's own seeded generator, and the orders drawn with it reading nothing but their seed.

:class:`SeededDraw` is held two ways: against the Mersenne Twister's reference outputs (Matsumoto and Nishimura's
``mt19937ar`` test vector), so it does not lean on :mod:`random` to be right; and draw for draw against
``random.Random`` over string and integer seeds, so no order already drawn with ``random`` moves. Then each order the
package fixes by a seed (a run's cells, a bounded bet, a projection's repeated sample) is drawn with no call on
``random.Random``: a result cache counts any such call as an entropy read and never serves the test that makes it.
"""

from __future__ import annotations

import random

import pytest

from threetears.evals.analysis.seeded_draw import SeededDraw
from threetears.evals.analysis.stats import bet_order, bounded_cases_to_clear
from threetears.evals.run.runner import cell_execution_order

from packages.evals.tests.factories import make_eval_run, make_test_case
from packages.evals.tests.random_watch import random_calls

#: ``init_by_array({0x123, 0x234, 0x345, 0x456})`` as one integer seed: its 32-bit words, least significant first.
_REFERENCE_SEED = 0x123 | 0x234 << 32 | 0x345 << 64 | 0x456 << 96

#: The first outputs ``mt19937ar.c``'s own test prints for that key.
_REFERENCE_OUTPUTS = [1067595299, 955945823, 477289528, 4107218783, 4228976476]

_SEEDS: list[str | int] = [
    "",
    "x",
    "run-01J9Z",
    "ünïcødé ✓",
    "bounded-mean-bet-order-17",
    0,
    1,
    -5,
    7,
    2**32,
    2**200 + 7,
]


def test_it_draws_the_reference_outputs_of_the_mersenne_twister() -> None:
    draw = SeededDraw(_REFERENCE_SEED)
    assert [draw.getrandbits(32) for _ in _REFERENCE_OUTPUTS] == _REFERENCE_OUTPUTS


@pytest.mark.parametrize("seed", _SEEDS, ids=repr)
def test_it_draws_what_random_draws_from_the_same_seed(seed: str | int) -> None:
    """Bits of every width (one word, several, a cut last word), shuffles of every length up to a few hundred, and
    samples by both of ``random.sample``'s ways (a shrinking pool, redrawn indices), interleaved on one generator."""
    ours, theirs = SeededDraw(seed), random.Random(seed)
    for bits in [0, 1, 5, 31, 32, 33, 64, 65, 100] * 20:
        assert ours.getrandbits(bits) == theirs.getrandbits(bits)
    for n in range(0, 300, 7):
        mine, yours = list(range(n)), list(range(n))
        ours.shuffle(mine)
        theirs.shuffle(yours)
        assert mine == yours
    for n, k in [(0, 0), (10, 3), (1000, 3), (30, 10), (1000, 10), (100, 100), (5000, 700)]:
        assert ours.sample(range(n), k) == theirs.sample(range(n), k)


def test_a_draw_outside_its_range_is_refused() -> None:
    draw = SeededDraw("x")
    with pytest.raises(ValueError, match="non-negative"):
        draw.getrandbits(-1)
    with pytest.raises(ValueError, match="positive"):
        draw.below(0)
    with pytest.raises(ValueError, match="sample larger"):
        draw.sample([1, 2], 3)


def test_the_watch_sees_a_seeded_random() -> None:
    """The check below can fail: a seeded ``random.Random`` shuffling is seen, construction and calls alike."""
    with random_calls() as calls:
        random.Random("seeded").shuffle([1, 2, 3])
    assert "Random()" in calls
    assert "Random.getrandbits" in calls


def test_a_runs_cell_order_reads_nothing_but_its_id() -> None:
    run = make_eval_run(id="run-seeded-order", k_runs=3)
    cases = [make_test_case(id=f"case-{i}") for i in range(20)]
    with random_calls() as calls:
        order = cell_execution_order(run, cases)
    assert calls == []
    assert order == cell_execution_order(run, cases)
    assert sorted((k, case.id) for k, case in order) == sorted((k, case.id) for k in (1, 2, 3) for case in cases)
    expected = [(k, case) for k in (1, 2, 3) for case in cases]
    random.Random(run.id).shuffle(expected)
    assert order == expected, "the order random.Random gave this run id before is the order it still gets"


def test_a_bounded_bet_and_a_projection_read_no_random() -> None:
    """``bet_order`` is cached by its count, so a count no other test asks for; the projection is cached by its values,
    so values of its own."""
    control = [0.11, 0.42, 0.53, 0.27, 0.64, 0.35, 0.78, 0.19, 0.46, 0.58, 0.31]
    candidate = [0.21, 0.47, 0.66, 0.33, 0.71, 0.38, 0.82, 0.29, 0.55, 0.61, 0.43]
    with random_calls() as calls:
        bet_order(4099)
        bounded_cases_to_clear(control, candidate, paired=True, value_range=(0.0, 1.0), confidence=0.95, room=0.2)
        bounded_cases_to_clear(control, candidate, paired=False, value_range=(0.0, 1.0), confidence=0.95, room=0.2)
    assert calls == []
