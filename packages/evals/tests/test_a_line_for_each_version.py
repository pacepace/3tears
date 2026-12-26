"""A campaign page that compares several versions, or one on several aspects, opens on a line for each version.

It once opened on one bold paragraph of every reading in turn, about 450 words for three versions on three aspects, in
which nobody could see which versions were shown better or worse. A page of one version on one aspect keeps its one
sentence, which ``test_one_figure_behind_the_words`` holds.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

import pytest

from threetears.evals import Eval
from threetears.evals.analysis import campaign_report_html
from threetears.evals.analysis.report.model import CampaignReport, DisclosureBlock
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown

from packages.evals.tests.campaign_moment_support import (
    ACCURACY,
    BEFORE,
    CHECK,
    CONTROL,
    Launch,
    Moment,
    campaign_at,
    raised,
)
from packages.evals.tests.campaign_page_support import first_screen_markdown
from packages.evals.tests.pass_checks_support import (
    BRISK,
    CITED,
    FILED,
    asked_campaign,
    campaign_of,
    code_page,
    read_alike,
)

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


def _lead_of(page: CampaignReport) -> DisclosureBlock:
    (lead,) = [block for block in page.blocks if isinstance(block, DisclosureBlock) and block.source == "verdict"]
    return lead


def _lead(moment: Moment) -> DisclosureBlock:
    return _lead_of(moment.report)


def _lines(moment: Moment) -> list[str]:
    return _lead(moment).text.split("\n")


async def _quick(
    versions: Mapping[str, Callable[[int], object]], grade: Callable[..., Any], *, cases: int = 20, **options: Any
) -> CampaignReport:
    """The campaign page of a quick comparison: each version answers a case by its number."""

    def runner(answer: Callable[[int], object]) -> Callable[..., Any]:
        async def run(case: Mapping[str, Any]) -> object:
            return answer(case["n"])

        return run

    held = [{"id": f"c{number}", "n": number} for number in range(cases)]
    arms = {arm: runner(answer) for arm, answer in versions.items()}
    result = await Eval(held, arms, [grade], k=1, name="versions", **options).run(store=":memory:")
    return result.page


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


def _right(case: Mapping[str, Any], out: Any) -> bool:
    return bool(out)


def _nearness(case: Mapping[str, Any], out: Any) -> float:
    """A number whose range nobody declared, so no bet reads it."""
    return float(out)


async def test_three_versions_that_tie_still_open_on_what_to_do() -> None:
    page = await _quick({arm: lambda n: n < 10 for arm in ("v1", "v2", "v3")}, _right)
    assert _lead_of(page).text.split("\n") == [
        "Advice: keep v1.",
        "No clear difference from v1 for v2 or v3 on any reading.",
    ]


async def test_a_reading_that_was_not_tested_is_never_said_to_be_shown() -> None:
    """Four cases that agree set a test's outcome, and the page's own table still calls them not tested."""
    versions: dict[str, Callable[[int], object]] = {
        "v1": lambda n: 1.0 + n % 2 / 10,
        "v2": lambda n: 5.0 + n % 3 / 10,
        "v3": lambda n: 5.0 + n % 3 / 10,
    }
    few = await _quick(versions, _nearness, cases=4)
    assert [verdict.outcome for verdict in few.verdicts if verdict.kind == "contrast"] == ["improved", "improved"]
    assert _lead_of(few).text == "v2 and v3 not tested (4 cases, under the 5 a rate needs)."

    asked = await _quick(versions, _nearness, question="Is v2 or v3 nearer?")
    (line,) = _lead_of(asked).text.split("\n")
    assert line.startswith("v2 and v3 not tested (") and "range=(low, high)" in line, "the reason holds the remedy"


async def test_versions_compared_on_numbers_alone_have_a_line_each() -> None:
    """None has a row on the pass rate, by which the page once counted its versions."""
    versions: dict[str, Callable[[int], object]] = {
        "v1": lambda n: 1.0 + n % 2 / 10,
        "v2": lambda n: 5.0 + n % 3 / 10,
        "v3": lambda n: 1.0 + n % 3 / 10,
    }
    assert _lead_of(await _quick(versions, _nearness)).text.split("\n") == [
        "v2 shown better than v1. Nearness score 1.050 → 5.095 (luck under 0.1%).",
        "v3 likely better than v1, not shown. Nearness score 1.050 → 1.095 (luck 8%).",
    ]


async def test_how_many_cases_a_version_answered_is_said_where_its_share_is_not_shown() -> None:
    def crashing(number: int) -> float:
        if number in (3, 4):
            raise RuntimeError("down")
        return 1.0

    page = await _quick({"v1": lambda n: 1.0, "v2": crashing, "v3": lambda n: 1.0}, _nearness)
    assert _lead_of(page).text.split("\n") == [
        "No version is shown better or worse than v1; see the table.",
        "v2 answered 18 of 20 cases.",
    ]


def test_versions_on_one_aspect_led_by_a_listed_check_have_a_line_each() -> None:
    """A campaign whose design lists its graders leads on the first, and took a sentence for each version there."""
    check = f"goal_state:{CHECK}"
    moved: _Moved = {"v2": {"billing": 12}, "v3": {"billing": 2}, "v4": {"billing": 1}}
    assert _lines(_moment(moved, listed=[check], primary=[check])) == [
        "Decide by what is proven: this comparison is tested at a set number of cases.",
        "v2 shown better than production. Reply total check 40% → 100% (luck 0.3%).",
        "Nothing else is shown; see the table.",
    ]


def _costing(moved: _Moved, costs: Mapping[tuple[str, str], float]) -> Moment:
    """The campaign decided on cost too, each version's higher on its later cases, as a cost alike on all is not judged."""
    later = [
        replace(one, at=100.0 * half, starts=20 * half, cost=costs.get((one.arm, one.aspect), 0.002) * (1 + half / 2))
        if one.arm != CONTROL
        else replace(one, at=100.0 * half, starts=20 * half)
        for half in (0, 1)
        for one in _launches(moved)
    ]
    return campaign_at(
        later,
        aspects=dict.fromkeys(next(iter(moved.values())), BEFORE),
        arms=dict.fromkeys((CONTROL, *moved), BEFORE),
        asks=["cost"],
        billed=True,
    )


def test_what_is_shown_on_cost_is_said_wherever_the_lead_says_what_is_not_shown() -> None:
    """A reader told that nothing is shown would adopt a version the campaign showed to cost more."""
    costs = {("v2", "billing"): 0.004, ("v2", "tone"): 0.004, ("v3", "billing"): 0.001}
    cost = (
        "Production cost: v2 shown worse than production on billing and tone; v3 shown better than production on billing, "
        "shown worse on tone."
    )
    level: _Moved = {"v2": {"billing": 1, "tone": 2}, "v3": {"billing": 2, "tone": 0}}
    assert _lines(_costing(level, costs)) == [
        "Pass rate: no version is shown better or worse than production; see the table.",
        cost,
    ]
    better: _Moved = {"v2": {"billing": 6, "tone": 2}, "v3": {"billing": 2, "tone": 0}}
    assert _lines(_costing(better, costs)) == [
        "v2 shown better than production on billing. Pass rate 40% → 70% on billing (luck 2%).",
        cost,
        "Nothing else is shown; see the table.",
    ]
    assert _lines(_costing({"v2": level["v2"]}, costs)) == [
        "Pass rate: v2 is shown neither better nor worse than production; see the table.",
        "Production cost: v2 shown worse than production on billing and tone.",
    ]


def test_a_margin_a_measure_declares_is_not_said_to_be_one_the_reader_accepts() -> None:
    led: dict[str, Any] = {"listed": [ACCURACY], "primary": [ACCURACY]}
    level: _Moved = {"v2": {"billing": 1, "tone": 2}, "v3": {"billing": 2, "tone": 0}}
    assert _lines(_moment(level, scored=0.05, **led)) == [
        "No version is shown better or worse than production; see the table."
    ]
    # One shown worse inside it says both, in the words the table has.
    (line, *_) = _lines(_moment({"v2": {"billing": -8, "tone": 0}}, scored=0.9, planned=1, **led))
    assert line.startswith(
        "v2 shown worse than production on billing, within the margin; no worse than the margin on tone. "
    )


def test_a_likely_gap_held_to_a_margin_leaves_its_cases_to_the_to_settle_table() -> None:
    """They are the cases the margin's test takes, which show the version is no worse and not that it is."""
    moment = _moment({"v2": {"billing": -6}, "v3": {"billing": 12}}, margin=10.0, billed=True)
    lines = _lines(moment)
    assert lines[1].startswith("v2 likely worse than production, not shown. ") and len(lines) == 2, lines


def test_a_lead_with_nothing_decided_has_its_lines_in_both_forms() -> None:
    moment = _moment(_MIXED, lost=[19], planned=1, reads=2)
    held, ungraded = _lines(moment)
    assert _lead(moment).emphasis == []
    markdown = moment.page().splitlines()
    at = markdown.index(held)
    assert markdown[at + 1 : at + 3] == ["", ungraded]
    (said,) = re.findall(r'<p class="verdict"[^>]*>(.*?)</p>', campaign_report_html(moment.report), re.S)
    assert [html.unescape(line) for line in re.findall(r'<span class="said">(.*?)</span>', said)] == [held, ungraded]


@pytest.mark.expect_contained(ValueError, why="the grader raises on one case on purpose: its case is not graded")
async def test_a_grader_s_error_of_several_lines_stays_in_one_code_span() -> None:
    def broken(case: Mapping[str, Any], out: Any) -> bool:
        if case["n"] == 3:
            raise ValueError("1 error for Reply\ntotal\n  Field required")
        return bool(out)

    page = await _quick({"v1": lambda n: n < 5, "v2": lambda n: n < 18}, broken)
    error = "the grader broken raised ValueError: 1 error for Reply total Field required"
    assert f"`{error}`" in campaign_report_markdown(page)
    (said,) = re.findall(r'<p class="verdict"[^>]*>(.*?)</p>', campaign_report_html(page), re.S)
    assert f"<code>{error}</code>" in said and "<span" not in said


def test_trials_nobody_read_are_said_of_the_aspect_they_leave_open() -> None:
    """A version shown better on one aspect and likely better on another says which of the two its unread trials change."""
    asked = [
        asked_campaign((FILED, CITED), asked=True, label=label, trials=trials)
        for label, trials in (
            ("billing", read_alike(40, short=BRISK, share=0, seed=7, rates=(0.3, 0.9))),
            ("tone", read_alike(40, short=BRISK, share=0.15, seed=7, rates=(0.3, 0.6))),
        )
    ]
    (line,) = [line for line in code_page(*campaign_of(*asked)).splitlines() if line.startswith("**brisk ")]
    assert line.startswith("**brisk shown better than steady on billing; likely better on tone, not shown**. ")
    assert line.endswith(" On tone: 2 of brisk's 40 trials were not read on every check, enough to change this.")
