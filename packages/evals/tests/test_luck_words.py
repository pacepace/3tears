"""How a report says how likely luck is (``threetears.evals.analysis.report.luck_words``).

Contracts held here: the owner's three bands at their edges; a printed share never reads as another band than its own;
the verdict's strength follows the band, and past the likely one it is one phrase that names no direction; the retired
undecided wordings are matched and the plain ones that replace them are not.
"""

from __future__ import annotations

import pytest

from packages.evals.tests.retired_wording_support import RETIRED_UNDECIDED
from threetears.evals.analysis.report.luck_words import (
    HOW_TO_READ_LUCK,
    how_to_read_luck,
    luck_band,
    luck_beside,
    luck_said,
    luck_share,
    luck_verdict,
)
from threetears.evals.analysis.style import lint_prose


@pytest.mark.parametrize(
    ("luck", "band", "share"),
    [
        (0.00000145, "clear", "under 0.1%"),
        (0.0003, "clear", "under 0.1%"),
        (0.0019, "clear", "0.2%"),
        (0.004, "clear", "0.4%"),
        (0.00999, "clear", "0.9%"),
        (0.01, "likely", "1%"),
        (0.055, "likely", "6%"),
        (0.10, "likely", "10%"),
        (0.1001, "chance", "11%"),
        (0.167, "chance", "17%"),
        (0.4951, "chance", "49%"),
        (0.5, "chance", "50%"),
        (0.9499, "chance", "94%"),
    ],
)
def test_a_share_prints_inside_its_own_band(luck: float, band: str, share: str) -> None:
    assert (luck_band(luck), luck_share(luck)) == (band, share)


def test_the_phrase_completes_luck_alone_would_do_this() -> None:
    assert [luck_said(luck) for luck in (0.0003, 0.055, 1.0)] == [
        "under 0.1% of the time",
        "6% of the time",
        "almost always",
    ]


@pytest.mark.parametrize(
    ("luck", "better", "up", "said"),
    [
        (0.0001, False, False, "1214 clearly worse"),
        (0.055, False, False, "1214 likely worse"),
        (0.055, None, True, "1214 likely higher"),
        (0.10, True, True, "1214 likely better"),
        (0.1001, True, True, "no clear difference"),
        (0.46, False, False, "no clear difference"),
        (0.46, None, True, "no clear difference"),
        (1.0, True, True, "no clear difference"),
    ],
)
def test_a_verdict_is_as_strong_as_its_luck(luck: float, better: bool | None, up: bool, said: str) -> None:
    assert luck_verdict(luck, "1214", better=better, up=up) == said


@pytest.mark.parametrize(
    "retired",
    [
        "the evidence cannot tell 1214 (A) and 1017 (P) apart",
        "This run can't tell them apart.",
        "no pass-rate change is told apart, and none is told apart from zero",
        "not separated",
        "separated from zero",
        "-24 points, cannot be told apart from zero",
    ],
)
def test_a_retired_wording_is_matched(retired: str) -> None:
    assert RETIRED_UNDECIDED.search(retired)


@pytest.mark.parametrize(
    "plain", ["10 points lower (likely)", "could be chance", "no clear difference", HOW_TO_READ_LUCK]
)
def test_a_plain_wording_is_not(plain: str) -> None:
    assert not RETIRED_UNDECIDED.search(plain)


def test_money_spent_says_it_costs_more_or_less_never_that_an_arm_is_worse() -> None:
    assert luck_verdict(0.0001, "1214", better=False, up=True, spend=True) == "1214 clearly costs more"
    assert luck_verdict(0.05, "", better=True, up=False, spend=True) == "likely costs less"
    assert luck_verdict(0.2, "1214", better=False, up=True, spend=True) == "no clear difference"


@pytest.mark.parametrize(
    ("luck", "multiple", "said"),
    [
        (0.0001, 3.37, "costs 3.4× as much (clear)"),
        (0.05, 1.27, "costs 27% more (likely)"),
        (0.0001, 0.6, "costs 40% less (clear)"),
        (0.2, 1.4, "no clear difference"),
        (0.8, 1.02, "no clear difference"),
    ],
)
def test_a_cost_says_how_many_times_the_controls_it_is(luck: float, multiple: float, said: str) -> None:
    assert luck_verdict(luck, "1214", better=None, up=multiple > 1, spend=True, multiple=multiple) == said


def test_a_figure_takes_the_place_of_the_tag_a_verdict_carries() -> None:
    assert luck_beside("costs 27% more (likely)", 0.06) == "costs 27% more (luck 6%)"
    assert luck_beside("costs 27% more (likely), within the margin", 0.06) == (
        "costs 27% more (luck 6%), within the margin"
    )
    assert luck_beside("likely worse", 0.06) == "likely worse (luck 6%)"
    among = luck_beside("no clear difference", 0.7, over=16)
    assert among == "no clear difference (luck 50% or more)", "among several it is the most that luck alone would do"


@pytest.mark.parametrize(
    ("over", "rereads", "counts"),
    [
        (1, False, ""),
        (1, True, ", counting every time it may be read"),
        (16, False, " on any of the campaign's 16 deciding comparisons"),
        (16, True, " on any of the campaign's 16 deciding comparisons, counting every time it may be read"),
    ],
)
def test_what_luck_is_says_all_that_the_figure_counts(over: int, rereads: bool, counts: str) -> None:
    said = how_to_read_luck(over, rereads=rereads)
    assert said.startswith(f"“Luck” is how often two identical versions would differ at least this much{counts}")
    assert ("counting" in said, "comparisons" in said) == (rereads, over > 1)
    # The bands' three edges stand in one line on purpose, which the lint would have a table of.
    assert {found.rule for found in lint_prose(said)} <= {"numerals"}, "short enough to read in one go"
