"""The case counts ``docs/building-an-inventory.md`` gives a newcomer sizing a comparison, held to the engine's own math.

A table that promises too few cases sends a reader away undecided, and one that promises too many keeps them from
starting, so each count on the page is worked out again here: the smallest set on which four simulated comparisons in
five are advised to switch, or proven. The page's last row takes minutes to work out, so it is not worked out here.
"""

from __future__ import annotations

import asyncio
import random
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from threetears.evals import Eval, grader
from threetears.evals.analysis.stats import advice_path

PAGE = (Path(__file__).parents[1] / "docs" / "building-an-inventory.md").read_text(encoding="utf-8")

CONTROL_PASSES = 0.8  # "Where today's version passes 80% of cases"
SWITCH = 3.0  # moderate evidence, what the advice asks for a switch that is easy to undo
PROOF = 22.2  # what a comparison of 30 cases names as its bar ("proving it needs evidence of 22")


def _cases_needed(passes: float, *, only_fixes: bool, bar: float, most: int, draws: int = 300) -> int:
    """The smallest set on which four draws in five clear ``bar``, for a version that truly passes ``passes``."""
    rng = random.Random(7)
    cleared = [0] * (most + 1)
    for _ in range(draws):
        luck = [rng.random() for _ in range(most)]
        control = [float(case < CONTROL_PASSES) for case in luck]
        version = [float((case if only_fixes else rng.random()) < passes) for case in luck]
        path = advice_path(control, version, value_range=(0.0, 1.0), bar=bar)
        assert path is not None
        for read, over in enumerate(path, start=most - len(path) + 1):
            cleared[read] += over
    return next(cases for cases in range(2, most + 1) if cleared[cases] >= 0.8 * draws)


def _printed(passes: int) -> list[list[int]]:
    """The two cells of the page's row for a version that passes ``passes`` percent, as the counts each names."""
    row = re.search(rf"^\| {passes}% \| (.+?) \| (.+?) \|$", PAGE, re.MULTILINE)
    assert row is not None, passes
    return [[int(count.replace(",", "")) for count in re.findall(r"[\d,]+", cell)] for cell in row.groups()]


@pytest.mark.parametrize(("passes", "most"), [(100, 60), (95, 130), (90, 420)])
def test_each_count_is_what_the_engine_needs_four_times_in_five(passes: int, most: int) -> None:
    for bar, printed in zip((SWITCH, PROOF), _printed(passes), strict=True):
        worked = [_cases_needed(passes / 100, only_fixes=fixes, bar=bar, most=most) for fixes in (True, False)]
        # A perfect version has no unrelated failure to bring, so its row holds one count.
        for shown, count in zip(printed, worked, strict=False):
            assert shown == pytest.approx(count, rel=0.15), (passes, bar, printed, worked)


async def _outcome(cases: int, margin: float) -> str:
    @grader(guard=margin)
    def safe(case: Mapping[str, Any], out: Any) -> bool:
        return True

    bank = [{"n": n} for n in range(cases)]
    result = await Eval(bank, {"a": lambda _: 1, "b": lambda _: 2}, [safe], k=1, name="sizes").run(store=":memory:")
    return str(result.guardrails()[0]["outcome"])


@pytest.mark.parametrize(("points", "cases"), [(10, 41), (5, 83), (2, 211)])
def test_a_guardrail_nobody_fails_is_held_from_the_count_the_page_names(points: int, cases: int) -> None:
    said = " ".join(PAGE.split())
    assert "takes 41 cases for a margin of 10 points, 83 for 5 and 211 for 2" in said
    assert asyncio.run(_outcome(cases, points / 100)) == "held"
    assert asyncio.run(_outcome(cases - 1, points / 100)) == "undecided"
