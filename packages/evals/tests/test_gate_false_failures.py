"""How often the build gate fails two versions that are the same where the question is a score's, held to the column
``docs/serving.md`` prints for one candidate.

The default gate fails a build on a drop that is called, and on a score also where the evidence that the arm is worse is
strong (:data:`~threetears.evals.analysis.stats.EVIDENCE_STEPS`), which it reaches first. The worst case is a score at one
end of its range or the other. Two versions that are the same then move that evidence up and down equally often, and what
it comes to depends only on how many cases moved it each way. So the chance is summed over those counts, which is every run there is, and not
simulated: at the tenth of a percent the page prints, a simulation of 80,000 builds still moves by its own luck.

A seeded run of the bet beside it holds that the order of the cases changes nothing.

Mutations that turn this file red: a change to the bet's stakes, or to the evidence the gate fails at, that moves a cell
by a tenth of a point; a cell edited to a figure the walk does not reach, or passes.
"""

from __future__ import annotations

import functools
import re
from collections import defaultdict
from pathlib import Path

import pytest

from packages.evals.tests.simulation_support import SeededDraws
from threetears.evals.analysis.stats import EVIDENCE_STEPS, bet_evidence

#: The cases the table reads a build over.
_FEWEST, _MOST = 8, 100


def _printed(read: str) -> float:
    """The table's cell for one candidate, in percent."""
    page = (Path(__file__).parents[1] / "docs" / "serving.md").read_text()
    (cell,) = re.findall(rf"^\| {re.escape(read)} \| up to ([\d.]+)% \|", page, re.M)
    return float(cell)


@functools.cache
def _worse(up: int, down: int) -> float:
    """The evidence that the arm is worse after ``up`` cases only it passed and ``down`` only the control did. A case
    both passed, or both failed, moves nothing, so two of them stand beside the counts, which may be none."""
    alike = [1.0, 0.0]
    found = bet_evidence([0.0] * up + [1.0] * down + alike, [1.0] * up + [0.0] * down + alike, value_range=(0.0, 1.0))
    assert found is not None
    return found[1]


def _fails(rate: float, every: int | None) -> float:
    """The chance that two versions which both pass a case at ``rate`` read strong evidence the second is worse at some
    look, read again after every ``every`` cases; None reads the build once, at the count where that is likeliest."""
    moved = rate * (1 - rate)
    runs, failed, likeliest = {(0, 0): 1.0}, 0.0, 0.0
    for cases in range(1, _MOST + 1):
        after: defaultdict[tuple[int, int], float] = defaultdict(float)
        for (up, down), share in runs.items():
            after[up + 1, down] += share * moved
            after[up, down + 1] += share * moved
            after[up, down] += share * (1 - 2 * moved)
        runs = dict(after)
        if cases < _FEWEST or cases % (every or 1):
            continue
        strong = [counts for counts in runs if _worse(*counts) >= EVIDENCE_STEPS[1]]
        if every is None:
            likeliest = max(likeliest, sum(runs[counts] for counts in strong))
        else:
            failed += sum(runs.pop(counts) for counts in strong)
    return likeliest if every is None else failed


@pytest.mark.parametrize(
    ("read", "every"), [("once", None), ("again after every 4 cases", 4), ("again after every case", 1)]
)
def test_the_page_says_how_often_strong_evidence_fails_a_build_whose_versions_are_the_same(
    read: str, every: int | None
) -> None:
    """Each cell is the worst any pass rate gives, rounded up to a tenth of a percent: never less than it is, and never
    a tenth more. Fewer than one build in ten fails, as the line under the table says it never can."""
    printed = _printed(read)
    worst = 100 * max(_fails(rate, every) for rate in (0.5, 0.6, 0.8, 0.9))
    assert printed - 0.1 < worst <= printed < 100 / EVIDENCE_STEPS[1], (read, printed, worst)


def test_the_evidence_depends_on_how_many_cases_moved_it_each_way_and_not_on_their_order() -> None:
    draws = SeededDraws(20270103)
    for cases in (8, 30, 100):
        control, same = ([float(draws.random() < 0.7) for _ in range(cases)] for _ in range(2))
        up = sum(b > a for a, b in zip(control, same, strict=True))
        down = sum(b < a for a, b in zip(control, same, strict=True))
        found = bet_evidence(control, same, value_range=(0.0, 1.0))
        assert found is not None and up and down
        assert found[1] == pytest.approx(_worse(up, down), rel=1e-9)
