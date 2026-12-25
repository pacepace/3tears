"""How a report says how likely luck is (``threetears.evals.analysis.report.luck_words``).

Contracts held here: the owner's three bands, of which "shown" follows the call and never the figure (2026-12-25); a
printed share never reads as another side of an edge than its own;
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
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA
from threetears.evals.analysis.style import lint_prose


@pytest.mark.parametrize(
    ("luck", "band", "share"),
    [
        (0.00000145, "shown", "under 0.1%"),
        (0.0003, "shown", "under 0.1%"),
        (0.0019, "shown", "0.2%"),
        (0.004, "shown", "0.4%"),
        (0.00999, "shown", "0.9%"),
        (0.01, "shown", "1%"),
        (0.0499, "shown", "5%"),
        (0.05, "shown", "5%"),
        (0.0501, "likely", "6%"),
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
    """Over the comparisons a campaign is decided on, whose test calls a gap exactly where its luck is 5% or less."""
    assert (luck_band(luck, called=luck <= SIGNIFICANCE_ALPHA), luck_share(luck)) == (band, share)


def test_the_band_follows_the_call_and_never_the_figure() -> None:
    """Where another test than the figure's own calls the gap, a rare one it left uncalled is likely and no more."""
    assert [luck_band(luck, called=False) for luck in (0.0001, 0.05, 0.10, 0.1001)] == [*["likely"] * 3, "chance"]
    assert [luck_band(luck, called=True) for luck in (0.0001, 0.05, 0.2)] == ["shown"] * 3


def test_the_phrase_completes_luck_alone_would_do_this() -> None:
    assert [luck_said(luck) for luck in (0.0003, 0.055, 1.0)] == [
        "under 0.1% of the time",
        "6% of the time",
        "almost always",
    ]


@pytest.mark.parametrize(
    ("luck", "better", "up", "said"),
    [
        (0.0001, False, False, "1214 shown worse"),
        (0.05, True, True, "1214 shown better"),
        (0.02, None, False, "1214 shown lower"),
        (0.055, False, False, "1214 likely worse, not shown"),
        (0.055, None, True, "1214 likely higher, not shown"),
        (0.10, True, True, "1214 likely better, not shown"),
        (0.1001, True, True, "no clear difference"),
        (0.46, False, False, "no clear difference"),
        (0.46, None, True, "no clear difference"),
        (1.0, True, True, "no clear difference"),
    ],
)
def test_a_verdict_is_as_strong_as_its_luck(luck: float, better: bool | None, up: bool, said: str) -> None:
    assert luck_verdict(luck, "1214", called=luck <= SIGNIFICANCE_ALPHA, better=better, up=up) == said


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
    "plain", ["10 points lower (likely, not shown)", "could be chance", "no clear difference", HOW_TO_READ_LUCK]
)
def test_a_plain_wording_is_not(plain: str) -> None:
    assert not RETIRED_UNDECIDED.search(plain)


def test_money_spent_says_it_costs_more_or_less_never_that_an_arm_is_worse() -> None:
    assert luck_verdict(0.01, "1214", called=True, better=False, up=True, spend=True) == "1214 costs more (shown)"
    assert luck_verdict(0.06, "", called=False, better=True, up=False, spend=True) == "costs less (likely, not shown)"
    assert luck_verdict(0.2, "1214", called=False, better=False, up=True, spend=True) == "no clear difference"


@pytest.mark.parametrize(
    ("luck", "multiple", "said"),
    [
        (0.0001, 3.37, "costs 3.4× as much (shown)"),
        (0.05, 1.27, "costs 27% more (shown)"),
        (0.06, 1.27, "costs 27% more (likely, not shown)"),
        (0.0001, 0.6, "costs 40% less (shown)"),
        (0.2, 1.4, "no clear difference"),
        (0.8, 1.02, "no clear difference"),
    ],
)
def test_a_cost_says_how_many_times_the_controls_it_is(luck: float, multiple: float, said: str) -> None:
    called = luck <= SIGNIFICANCE_ALPHA
    assert (
        luck_verdict(luck, "1214", called=called, better=None, up=multiple > 1, spend=True, multiple=multiple) == said
    )


def test_a_figure_joins_the_tag_a_verdict_carries() -> None:
    assert luck_beside("costs 27% more (shown)", 0.03) == "costs 27% more (shown, luck 3%)"
    assert luck_beside("costs 27% more (likely, not shown)", 0.06) == "costs 27% more (likely, not shown, luck 6%)"
    assert luck_beside("costs 27% more (shown), within the margin", 0.03) == (
        "costs 27% more (shown, luck 3%), within the margin"
    )
    assert luck_beside("likely worse, not shown", 0.06) == "likely worse, not shown (luck 6%)"
    # In brackets of its own the verdict takes the figure after a comma, never a bracket inside one.
    assert luck_beside("shown better", 0.01, in_brackets=True) == "shown better, luck 1%"
    assert luck_beside("likely worse, not shown", 0.06, in_brackets=True) == "likely worse, not shown, luck 6%"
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
