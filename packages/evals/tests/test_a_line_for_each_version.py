"""A campaign page that compares several versions, or one on several aspects, opens on a line for each version.

It once opened on one bold paragraph of every reading in turn, about 450 words for three versions on three aspects, in
which nobody could see which versions were shown better or worse. A page of one version on one aspect keeps its one
sentence, which ``test_one_figure_behind_the_words`` holds.
"""

from __future__ import annotations

import html
import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

import pytest

from threetears.evals.analysis import campaign_report_html
from threetears.evals.analysis.report.model import DisclosureBlock

from packages.evals.tests.campaign_moment_support import BEFORE, CONTROL, Launch, Moment, campaign_at, raised
from packages.evals.tests.campaign_page_support import first_screen_markdown

#: How many more of 20 cases each version passes than the control's 8, by aspect.
_Moved = Mapping[str, Mapping[str, int]]

#: One version better on two aspects, and nothing else shown.
_MIXED: _Moved = {
    "v2": {"billing": 12, "tone": 2, "refunds": 12},
    "v3": {"billing": 2, "tone": 0, "refunds": -8},
    "v4": {"billing": 7, "tone": 1, "refunds": 3},
}
#: Every version shown to be something on every aspect: the most a page of nine readings has to say.
_ALL: _Moved = {
    "v2": {"billing": 12, "tone": 12, "refunds": -8},
    "v3": {"billing": -8, "tone": 12, "refunds": 12},
    "v4": {"billing": 12, "tone": -8, "refunds": 12},
}
_NONE: _Moved = {
    "v2": {"billing": 1, "tone": 2, "refunds": 0},
    "v3": {"billing": 2, "tone": 0, "refunds": -1},
    "v4": {"billing": 1, "tone": 1, "refunds": 3},
}

#: The most words the first screen of three versions on three aspects may hold, its title, question, method and all. It
#: held 489.
_MOST_WORDS = 260


def _launches(moved: _Moved, *, lost: Sequence[int] = ()) -> list[Launch]:
    """The control's run on each aspect and each version's; ``lost`` are the cases v2's setup failed on."""
    aspects = list(next(iter(moved.values())))
    return [
        *(Launch(CONTROL, raised(0), aspect) for aspect in aspects),
        *(
            Launch(arm, raised(by), aspect, lost=lost if arm == "v2" else ())
            for arm, on in moved.items()
            for aspect, by in on.items()
        ),
    ]


def _moment(moved: _Moved, *, lost: Sequence[int] = (), reads: int = 1, **options: Any) -> Moment:
    once = _launches(moved, lost=lost)
    return campaign_at(
        [replace(one, at=200.0 * read, starts=20 * read) for read in range(reads) for one in once],
        aspects=dict.fromkeys(next(iter(moved.values())), BEFORE),
        arms=dict.fromkeys((CONTROL, *moved), BEFORE),
        **options,
    )


def _lead(moment: Moment) -> DisclosureBlock:
    (lead,) = [
        block for block in moment.report.blocks if isinstance(block, DisclosureBlock) and block.source == "verdict"
    ]
    return lead


def _lines(moment: Moment) -> list[str]:
    return _lead(moment).text.split("\n")


@pytest.mark.parametrize(
    ("moved", "options"),
    [
        pytest.param(_MIXED, {}, id="two shown"),
        pytest.param(_MIXED, {"margin": 30.0}, id="within a margin"),
        pytest.param(_MIXED, {"lost": range(2)}, id="trials not graded"),
        pytest.param(_MIXED, {"planned": 1, "reads": 2}, id="past its plan"),
        pytest.param(_ALL, {}, id="every one shown"),
        pytest.param(_NONE, {}, id="none shown"),
        pytest.param({arm: _MIXED[arm] for arm in ("v2", "v3")}, {"choice": True}, id="no control"),
    ],
)
def test_the_first_screen_of_three_versions_on_three_aspects_is_short(moved: _Moved, options: dict[str, Any]) -> None:
    moment = _moment(moved, **options)
    assert len(first_screen_markdown(moment.report).split()) <= _MOST_WORDS
    # A line for each version, and no more than four that speak of the page as a whole or of trials nothing graded.
    said = [line.split(" ")[0] for line in _lines(moment)]
    versions = [one for one in said if one in {CONTROL, *moved}]
    assert len(versions) == len(set(versions)) and len(said) - len(versions) <= 4, said


def test_the_lead_says_what_each_version_is_shown_to_be_then_that_nothing_else_is() -> None:
    assert _lines(_moment(_MIXED)) == [
        "v2 shown better than production on billing and refunds. Pass rate 40% → 100% on billing (luck 0.9%) · 40% → 100% "
        "on refunds (luck 0.9%).",
        "Nothing else is shown; see the table.",
    ]
    every = _lines(_moment(_ALL))
    assert [line.partition(". ")[0] for line in every] == [
        "v2 shown better than production on billing and tone, shown worse on refunds",
        "v3 shown worse than production on billing, shown better on tone and refunds",
        "v4 shown better than production on billing and refunds, shown worse on tone",
    ], "with nothing left to the table, no line says so"


def test_the_first_screen_says_once_how_many_comparisons_the_luck_covers() -> None:
    first = first_screen_markdown(_moment(_ALL).report)
    assert re.findall(r"\b\d+ (?:deciding )?comparisons", first) == ["9 deciding comparisons"]


def test_where_nothing_is_shown_the_lead_says_so_in_one_line() -> None:
    assert _lines(_moment(_NONE)) == ["No version is shown better or worse than production; see the table."]
    assert _lines(_moment({"v2": _NONE["v2"]})) == [
        "v2 is shown neither better nor worse than production; see the table."
    ]


def test_a_likely_gap_has_its_line_after_what_is_shown_and_says_how_many_cases_would_settle_it() -> None:
    """A reader told only that nothing else is shown would miss a version that is likely better."""
    first, second, steps = _lines(_moment({"v2": {"billing": 6}, "v3": {"billing": 12}}, billed=True))
    assert first == "v3 shown better than production. Pass rate 40% → 100% (luck 0.2%)."
    assert second == "v2 likely better than production, not shown. Pass rate 40% → 70% (luck 6%)."
    assert re.fullmatch(
        r"To show v2 better four times in five takes about \d+ cases in all \(\$0\.\d+\), if it differs as it did here\.",
        steps,
    )


def test_a_reading_within_the_margin_is_shown_and_says_how_big_the_margin_is() -> None:
    lines = _lines(_moment(_MIXED, margin=30.0))
    assert lines[0].startswith(
        "v2 shown better than production on billing and refunds; no more than 30 points worse on tone, the most you accept. "
    )
    assert lines[1] == (
        "v3 no more than 30 points worse than production on billing and tone, the most you accept. Pass rate 40% → 50% on "
        "billing · 40% → 40% on tone."
    )


def test_a_drop_shown_worse_within_the_margin_keeps_its_luck() -> None:
    """It is called worse by its luck, so the line gives the figure; the margin's own test calls the other."""
    (line,) = _lines(_moment({"v2": {"billing": -8, "tone": 0}}, planned=1, margin=80.0))
    assert line.startswith(
        "v2 shown worse than production on billing, within the 80-point margin you accept; no more than 80"
    )
    assert re.search(r"40% → 0% on billing \(luck [\d.]+%\) · 40% → 40% on tone\.$", line), line


def test_what_is_not_judged_is_said_once_with_what_to_do_next() -> None:
    spent: dict[str, Any] = {"planned": 1, "reads": 2}
    assert _lines(_moment(_MIXED, **spent)) == [
        "v2, v3 and v4 not judged on billing, tone and refunds: this is read 2 of a plan of 1. Ask the question again in a "
        "new campaign."
    ]
    assert _lines(_moment(_MIXED, choice=True, **spent)) == [
        "No pair is judged on billing, tone and refunds, since this is read 2 of a plan of 1. Ask the question again in a "
        "new campaign."
    ]


def test_trials_nothing_graded_are_counted_once_for_the_page_and_listed_under_trials() -> None:
    """Each version's on each aspect took a sentence, and named its cases: a wall where a judge failed here and there."""
    moment = _moment(_MIXED, lost=[19])
    said = [line for line in _lines(moment) if "not graded" in line]
    assert said[-1] == "Trials not graded, so in no rate here: 3 of 240, listed under Trials."
    listed = [line for line in moment.page().splitlines() if re.search(r"\| v2 \| lost \| lost: ", line)]
    assert len(listed) == 3, "one on each aspect, each with why"
    # A version ahead by more than the trials it lost still says what its rate would be had they failed.
    ahead = "1 of v2's 20 trials was not graded, and none of production's. If it failed, v2 passes 95%, not 100%."
    assert said[:-1] == [f"On {aspect}: {ahead}" for aspect in ("billing", "refunds")]


def test_with_no_control_each_version_s_line_says_what_it_is_shown_better_than() -> None:
    lines = _lines(_moment({arm: _MIXED[arm] for arm in ("v2", "v3")}, choice=True))
    assert lines[0].startswith(
        "v2 shown better than production and v3 on billing and refunds. Pass rate 40% → 100% against "
    )
    assert lines[-1] == "Nothing else is shown; see the table."


def test_each_line_is_laid_out_on_its_own_with_its_decision_alone_in_bold() -> None:
    moment = _moment(_MIXED)
    decision, rest = "v2 shown better than production on billing and refunds", "Nothing else is shown; see the table."
    assert _lead(moment).emphasis == [decision]
    markdown = moment.page().splitlines()
    at = next(index for index, line in enumerate(markdown) if line.startswith(f"**{decision}**. Pass rate 40% → 100%"))
    assert markdown[at + 1 : at + 3] == ["", rest]
    page = campaign_report_html(moment.report)
    assert page.count('class="verdict"') == 1
    (said,) = re.findall(r'<p class="verdict"[^>]*>(.*?)</p>', page, re.S)
    first, last = re.findall(r'<span class="said">(.*?)</span>', said, re.S)
    assert f"<strong>{decision}</strong>" in first and html.unescape(last) == rest
    # A line never ends between a rate and the one it moved to.
    assert "40%\N{NO-BREAK SPACE}→\N{NO-BREAK SPACE}100%" in first and " → " not in first


def test_a_line_that_opens_on_a_version_s_name_opens_no_heading_or_list() -> None:
    """A version is named by its host. A line that is not bold opens on the name itself, where ``#2`` would be a heading."""
    late = replace(_launches({"# 2": {"billing": 9}})[1], at=200.0)
    moment = campaign_at([*_launches({"v2": {"billing": 12}}), late], arms={CONTROL: BEFORE, "v2": BEFORE}, planned=1)
    said = moment.page().split("\n## ", 1)[0].splitlines()
    assert "\\# 2 not judged (added after the first results)." in said, said
