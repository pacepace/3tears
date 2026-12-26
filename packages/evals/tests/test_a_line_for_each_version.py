"""A campaign page that compares several versions, or one on several aspects, opens on a line for each version, so a reader
sees at a glance which versions are shown better or worse. A page of one version on one aspect keeps its one sentence,
which ``test_one_figure_behind_the_words`` holds.
"""

from __future__ import annotations

import asyncio
import html
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from functools import cache
from typing import Any

import pytest

from threetears.evals import Answer, Eval, Result
from threetears.evals.analysis import campaign_report_html
from threetears.evals.analysis.report.model import CampaignReport, DisclosureBlock
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown
from threetears.evals.storage import InMemoryDocumentStore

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
from packages.evals.tests.campaign_page_support import first_screen_markdown, joined_comparisons
from packages.evals.tests.off_loop import off_loop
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

#: The most words the first screen of three versions on three aspects may hold, its title, question, method and all.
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


@cache
def _mixed() -> Moment:
    """Three versions on three aspects, one of them better on two, as most tests here read it."""
    return _moment(_MIXED)


def _lead_of(page: CampaignReport) -> DisclosureBlock:
    (lead,) = [block for block in page.blocks if isinstance(block, DisclosureBlock) and block.source == "verdict"]
    return lead


def _lead(moment: Moment) -> DisclosureBlock:
    return _lead_of(moment.report)


def _lines(moment: Moment) -> list[str]:
    return _lead(moment).text.split("\n")


def _said(verdict: str) -> list[str]:
    """The markup of each line of a verdict of several, which a copy of the page's text keeps apart."""
    lines = verdict.split("\n")
    assert all(line.startswith('<span class="said">') and line.endswith("</span>") for line in lines), lines
    return [line.removeprefix('<span class="said">').removesuffix("</span>") for line in lines]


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
    assert _lines(_mixed()) == [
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
    """A judge that fails here and there would else take a sentence for each version on each aspect."""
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
    moment = _mixed()
    decision, rest = "v2 shown better than production on billing and refunds", "Nothing else is shown; see the table."
    assert _lead(moment).emphasis == [decision]
    markdown = moment.page().splitlines()
    at = next(index for index, line in enumerate(markdown) if line.startswith(f"**{decision}**. Pass rate 40% → 100%"))
    assert markdown[at + 1 : at + 3] == ["", rest]
    page = campaign_report_html(moment.report)
    assert page.count('class="verdict"') == 1
    (said,) = re.findall(r'<p class="verdict"[^>]*>(.*?)</p>', page, re.S)
    first, last = _said(said)
    assert f"<strong>{decision}</strong>" in first and html.unescape(last) == rest
    # A line never ends between a rate and the one it moved to, and the page's text is the lead's own.
    assert first.count(" → ") == first.count('<span class="iv">40% → 100%</span>') == 2
    assert re.sub(r"<[^>]+>", "", html.unescape(said)).startswith(_lead(moment).text)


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
    """None has a row on the pass rate, so the versions are counted where they ran."""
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
        "No version is shown better or worse than v1; see Contrasts.",
        "v2 answered 18 of 20 cases.",
    ]
    assert "\n### Contrasts\n" in campaign_report_markdown(page)


def test_versions_on_one_aspect_led_by_a_listed_check_have_a_line_each() -> None:
    """A campaign whose design lists its graders leads on the first."""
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
    tied: _Moved = {"v2": {"billing": 0, "tone": 0}, "v3": {"billing": 0, "tone": 0}}
    # A rate every version ties on is never named (owner, 2026-12-10), so what is not shown is said without one.
    for moved in (level, tied):
        assert _lines(_costing(moved, costs)) == [
            "No version is shown better or worse than production on any reading but cost; see the table.",
            cost,
        ]
    better: _Moved = {"v2": {"billing": 6, "tone": 2}, "v3": {"billing": 2, "tone": 0}}
    assert _lines(_costing(better, costs)) == [
        "v2 shown better than production on billing. Pass rate 40% → 70% on billing (luck 2%).",
        cost,
        "Nothing else is shown; see the table.",
    ]
    assert _lines(_costing({"v2": level["v2"]}, costs)) == [
        "v2 is shown neither better nor worse than production on any reading but cost; see the table.",
        "Production cost: v2 shown worse than production on billing and tone.",
    ]


def test_a_margin_a_measure_declares_is_not_said_to_be_one_the_reader_accepts() -> None:
    led: dict[str, Any] = {"listed": [ACCURACY], "primary": [ACCURACY]}
    level: _Moved = {"v2": {"billing": 1, "tone": 2}, "v3": {"billing": 2, "tone": 0}}
    # The scorecard's table has the pass rate alone.
    assert _lines(_moment(level, scored=0.05, **led)) == [
        "No version is shown better or worse than production; see Contrasts under billing and tone."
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
    assert [html.unescape(line) for line in _said(said)] == [held, ungraded]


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


def test_trials_nobody_read_are_not_said_to_change_a_result_the_margin_decides() -> None:
    """The margin's test holds however those trials came out, so what the line says of it is settled."""
    asked = []
    for label, short in (("billing", 0.05), ("tone", 0)):
        one = asked_campaign(
            (FILED, CITED),
            asked=True,
            label=label,
            trials=read_alike(40, short=BRISK, share=short, seed=7, rates=(0.3, 0.45)),
        )
        (aspect,) = one.campaign.aspects
        margined = one.campaign.model_copy(update={"aspects": [aspect.model_copy(update={"margin": 15.0})]})
        asked.append(replace(one, campaign=margined))
    campaign, bundle = campaign_of(*asked)
    assert [row.reading for row in bundle.readings.readings] == ["within_margin", "within_margin"]
    (line,) = [line for line in code_page(campaign, bundle).splitlines() if line.startswith("**brisk ")]
    assert line.startswith(
        "**brisk no more than 15 points worse than steady on billing and tone, the most you accept**. "
    )
    assert "enough to change this" not in line


async def test_a_lead_links_luck_only_where_a_decision_is_said_by_it() -> None:
    """A gap the bet called is said by its evidence, so a link to luck would follow a sentence that never says it."""
    called = _lead_of(await _quick({"v1": lambda n: n < 4, "v2": lambda n: n < 17}, _right))
    assert "v2 shown better than v1, decided at " in called.text and "luck" not in called.text
    assert called.term is None

    tested = _lead_of(await _quick({"v1": lambda n: 1.0 + n % 2 / 10, "v2": lambda n: 5.0 + n % 3 / 10}, _nearness))
    assert "shown better than v1" in tested.text and tested.term == "luck"


#: Where a control and one version run on two aspects.
_TWO: dict[str, Any] = {"aspects": dict.fromkeys(("billing", "tone"), BEFORE)}
_UNSHOWN = "v2 is shown neither better nor worse than production; see the table."


def test_a_version_whose_pass_rate_was_not_tested_is_named_with_the_reason() -> None:
    """The scorecard says "not tested", and a reader told "neither better nor worse" would take it for a result."""
    tone = [Launch(CONTROL, raised(0), "tone"), Launch("v2", raised(1), "tone")]
    down = [Launch(CONTROL, raised(0)), Launch("v2", raised(0), raises=True)]
    assert _lines(campaign_at([*down, *tone], **_TWO)) == [
        _UNSHOWN,
        "v2 not tested on billing (no answer was graded).",
    ]
    control_down = [Launch(CONTROL, raised(0), raises=True), Launch("v2", raised(0))]
    assert _lines(campaign_at([*control_down, *tone], **_TWO))[1:] == [
        "v2 not tested on billing (no answer of production's was graded)."
    ]
    few = [Launch(arm, [passed] * 3, on) for arm, passed in ((CONTROL, 0), ("v2", 1)) for on in ("billing", "tone")]
    assert _lines(campaign_at(few, **_TWO)) == [
        "v2 not tested on billing and tone (3 cases, under the 5 a rate needs)."
    ]
    assert _lines(campaign_at(few, choice=True, **_TWO)) == [
        "production against v2 not tested on billing and tone (3 cases, under the 5 a rate needs)."
    ]


def _scored(scores: Sequence[float], **options: Any) -> list[Launch]:
    """Billing on a check, where v2 passes one more case, and tone on a score alone."""
    return [
        *(Launch(arm, raised(by)) for arm, by in ((CONTROL, 0), ("v2", 1))),
        Launch(CONTROL, raised(20), "tone", scores=scores, checked=False),
        Launch("v2", raised(20), "tone", scores=scores, checked=False, **options),
    ]


def test_a_version_that_is_not_compared_is_nothing_shown() -> None:
    """Its aspect's own line decides that it is not compared, which "Nothing else is shown" would count as a finding."""
    split = _scored([0.3 + case % 2 / 10 for case in range(20)], served=("v2", "v2-next"))
    first, second = _lines(campaign_at(split, **_TWO))
    assert first == _UNSHOWN
    assert second.startswith(
        "On tone: v2 is not compared with production: its trials were answered by more than one model"
    )


def test_a_cost_an_aspect_s_own_line_shows_is_denied_by_no_other() -> None:
    once = _scored([0.3 + case % 2 / 10 for case in range(20)])
    halves = [
        replace(
            one,
            at=100.0 * half,
            starts=10 * half,
            passes=one.passes[10 * half : 10 * half + 10],
            scores=one.scores[10 * half : 10 * half + 10],
            cost=0.004 + half / 500 if (one.arm, one.aspect) == ("v2", "tone") else 0.002,
        )
        for one in once
        for half in (0, 1)
    ]
    assert _lines(campaign_at(halves, asks=["cost"], **_TWO)) == [
        "On tone: The evidence leaves v2 and production undecided on every reading but cost; Production cost: v2 shown "
        "worse than production (lower is better).",
        "Nothing else is shown; see the table.",
    ]


def _dearer(cases: int) -> list[Launch]:
    """Every version passes the same trials, and v2 costs twice as much on this many of billing's cases."""
    return [
        Launch(
            arm,
            raised(0)[start:end],
            aspect,
            at=float(start),
            starts=start,
            cost=0.004 if arm != CONTROL and aspect == "billing" and start else 0.002,
        )
        for aspect in ("billing", "tone")
        for arm in (CONTROL, "v2")
        for start, end in ((0, 20 - cases), (20 - cases, 20))
    ]


def test_a_likely_gap_on_another_reading_is_said_where_the_pass_rates_tie() -> None:
    """The aspect's own page names it, so a campaign's that left it out would hide a version likely worse."""
    assert _lines(campaign_at(_dearer(8), asks=["cost"], **_TWO)) == [
        _UNSHOWN,
        "Production cost: v2 likely worse than production on billing, not shown.",
    ]

    def score(arm: str, aspect: str, case: int) -> float:
        dropped = 0.35 + (case % 3 - 1) / 20 if (arm, aspect) == ("v2", "billing") else 0.0
        return round(0.9 - case % 2 / 20 - dropped, 3)

    alike = [
        Launch(arm, raised(0), aspect, scores=[score(arm, aspect, case) for case in range(20)])
        for aspect in ("billing", "tone")
        for arm in (CONTROL, "v2")
    ]
    assert _lines(campaign_at(alike, primary=["passed", ACCURACY], **_TWO)) == [
        _UNSHOWN,
        "Field accuracy: v2 likely worse than production on billing, not shown.",
    ]


def test_a_likely_gap_is_said_where_the_aspect_s_own_line_says_only_another_version_s() -> None:
    drops = {CONTROL: 0.0, "v2": 0.6, "v3": 0.36}
    scored = [
        Launch(
            arm,
            raised(20),
            "tone",
            scores=[round(0.9 - case % 2 / 20 - (drop + (case % 3 - 1) / 20 if drop else 0), 3) for case in range(20)],
            checked=False,
        )
        for arm, drop in drops.items()
    ]
    billing = [Launch(arm, raised(0)) for arm in drops]
    assert _lines(campaign_at([*billing, *scored], arms=dict.fromkeys(drops, BEFORE), **_TWO)) == [
        "On tone: Field accuracy: v2 shown worse than production.",
        "Field accuracy: v3 likely worse than production on tone, not shown.",
        "Nothing else is shown; see the table.",
    ]


def test_a_cost_that_rose_alike_on_every_case_is_said_with_why_it_is_not_judged() -> None:
    dearer = [
        replace(one, cost=one.cost * (2 if one.arm == "v2" else 1))
        for one in _launches({"v2": {"billing": 0, "tone": 0}})
    ]
    assert _lines(campaign_at(dearer, asks=["cost"], **_TWO)) == [
        _UNSHOWN,
        "Production cost on billing and tone: v2 costs 2.0× as much as production, not judged (every case changed by the "
        "same amount).",
    ]


def test_the_rates_beside_a_pair_are_those_its_gap_was_read_from() -> None:
    """v2 passes 18 of the 20 cases production ran too, and 2 of 20 more that production did not: 50% over all of its own."""
    moment = campaign_at(
        [
            Launch(CONTROL, raised(0, base=10)),
            Launch("v3", raised(0, base=10)),
            Launch("v2", raised(0, base=18)),
            Launch("v2", raised(0, base=2), at=50.0, starts=20),
        ],
        arms=dict.fromkeys((CONTROL, "v2", "v3"), BEFORE),
        choice=True,
    )
    pair = next(one for one in moment.readings.pairs if one.first_label == CONTROL and one.second_label == "v2")
    assert pair.change == pytest.approx(-40)
    assert (pair.first_passed, pair.first_trials) == (10, 20) and (pair.second_passed, pair.second_trials) == (20, 40)
    first, *_ = _lines(moment)
    assert re.search(r"Pass rate 50% → 90% against production \(luck [\d.]+%\), over the 20 cases both ran", first), (
        first
    )


def test_what_to_do_about_a_spent_plan_is_said_of_the_aspect_whose_plan_is_spent() -> None:
    """A version whose run is still going needs only that it finishes."""
    by = {CONTROL: 0, "v2": 2, "v3": 1}
    spent = [
        Launch(arm, raised(more), at=200.0 * read, starts=20 * read) for read in (0, 1) for arm, more in by.items()
    ]
    tone = [Launch(arm, raised(more), "tone") for arm, more in by.items()]
    going = [*tone[:2], replace(tone[2], status="running", landed=12)]
    lines = _lines(campaign_at([*spent, *going], arms=dict.fromkeys(by, BEFORE), planned=1, **_TWO))
    assert lines[1:] == [
        "v3 not judged yet on tone (a run has not finished).",
        "v2 and v3 not judged on billing: this is read 2 of a plan of 1. Ask the question again in a new campaign.",
    ]


def _scores(dropped: float, cases: int) -> list[float]:
    """A score near 0.9 on each case, less ``dropped``, no two gaps alike."""
    return [
        round(0.9 - case % 2 / 20 - (dropped + (case % 3 - 1) / 20 if dropped else 0.0), 3) for case in range(cases)
    ]


#: Whatever billing leads on, and how many more of 20 cases v2 and v3 pass there than production.
_LEADS: dict[str, tuple[dict[str, Any], tuple[int, int]]] = {
    "its pass rate": ({}, (2, 1)),
    "a tie": ({}, (0, 0)),
    "a listed score": ({"primary": [ACCURACY], "listed": [ACCURACY]}, (2, 1)),
    "its own line": ({}, (2, 1)),
    "its pairs": ({"choice": True}, (2, 1)),
    "pairs that tie": ({"choice": True}, (0, 0)),
}


def _billing_in(state: str, leads: str, **asked: Any) -> Moment:
    """Three versions on billing, where v2 is late, its run is going, or the plan is spent, and on tone, read as usual."""
    options, (v2, v3) = _LEADS[leads]
    own = leads == "its own line"
    # Under the five cases a rate needs, every version passes some and fails some.
    cases, base = (4, 1) if state == "late on few cases" else (20, 8)
    billing = [
        Launch(
            arm,
            raised(by, base=base, cases=cases),
            scores=_scores(0.0, cases) if own or leads == "a listed score" else (),
            checked=not own,
        )
        for arm, by in ((CONTROL, 0), ("v2", v2), ("v3", v3))
    ]
    tone = [Launch(arm, raised(by), "tone") for arm, by in ((CONTROL, 0), ("v2", 2), ("v3", 1))]
    arms = dict.fromkeys((CONTROL, "v2", "v3"), BEFORE)
    if state == "spent":
        billing += [replace(one, at=200.0, starts=20) for one in billing]
        options = {**options, "planned": 1}
    elif state.startswith("late"):
        billing, tone = ([replace(one, at=30.0) if one.arm == "v2" else one for one in ran] for ran in (billing, tone))
        arms, options = {**arms, "v2": 20.0}, {**options, "planned": 2}
    else:
        billing[1] = replace(billing[1], status="running", landed=10)
    return campaign_at([*billing, *tone], arms=arms, **options, **asked, **_TWO)


@pytest.mark.parametrize("leads", list(_LEADS))
@pytest.mark.parametrize(
    ("state", "why", "of_pairs"),
    [
        (
            "spent",
            "v2 and v3 not judged on billing: this is read 2 of a plan of 1. Ask the question again in a new campaign.",
            "No pair is judged on billing, since this is read 2 of a plan of 1. Ask the question again in a new campaign.",
        ),
        (
            "late",
            "v2 not judged on billing and tone (added after the first results).",
            "production against v2 and v2 against v3 not judged on billing and tone (added after the first results).",
        ),
        (
            "late on few cases",
            "v2 not judged on billing and tone (added after the first results).",
            "production against v2 and v2 against v3 not judged on billing and tone (added after the first results).",
        ),
        (
            "going",
            "v2 not judged yet on billing (a run has not finished).",
            "production against v2 and v2 against v3 not judged yet on billing (a run has not finished).",
        ),
    ],
)
def test_whatever_an_aspect_leads_on_a_version_not_judged_there_is_named_with_the_reason(
    leads: str, state: str, why: str, of_pairs: str
) -> None:
    """A version that ties, or one an aspect's own line leaves undecided, is no more judged than one with a gap."""
    lines = _lines(_billing_in(state, leads))
    assert (of_pairs if "pairs" in leads else why) in lines, lines
    assert "undecided" not in lines[-1] and not any("levels unavailable" in line for line in lines), lines


@pytest.mark.parametrize(
    ("state", "why"),
    [
        (
            "spent",
            "v2 and v3 not judged on billing: this is read 2 of a plan of 1. Ask the question again in a new campaign.",
        ),
        ("late", "v2 not judged on billing and tone (added after the first results)."),
    ],
)
def test_a_version_not_judged_is_named_where_no_reading_of_its_aspect_is_compared(state: str, why: str) -> None:
    """With no question asked, a score alone decides nothing, so the aspect has no comparison to take the version from."""
    lines = _lines(_billing_in(state, "its own line", question=""))
    assert why in lines, lines


@pytest.mark.parametrize("asked", [{}, {"primary": [ACCURACY], "listed": [ACCURACY]}])
def test_a_late_version_on_one_case_is_said_to_be_late_and_not_short_of_cases(asked: dict[str, Any]) -> None:
    """No test read it, so no luck of its own says what holds it back, and more cases would not get it judged."""
    ran = [
        Launch(CONTROL, raised(0), scores=_scores(0.0, 20)),
        Launch("v3", raised(1), scores=_scores(0.0, 20)),
        Launch("v2", [1], at=30.0, scores=[0.9]),
    ]
    arms = {CONTROL: BEFORE, "v3": BEFORE, "v2": 20.0}
    lines = _lines(campaign_at(ran, arms=arms, planned=2, **asked))
    assert "v2 not judged (added after the first results)." in lines, lines
    assert not [line for line in lines if "v2 not tested" in line], lines


@pytest.mark.parametrize("listed", [True, False])
def test_an_aspect_whose_test_setup_failed_shows_nothing_of_its_graders_readings(listed: bool) -> None:
    """The score says v2 is far worse on what was not lost, and the aspect has no verdict: a second line that said so
    would claim what the first denies."""
    tone = [
        Launch(arm, raised(40, base=0, cases=40), "tone", scores=_scores(dropped, 40), checked=listed)
        for arm, dropped in ((CONTROL, 0.0), ("v2", 0.7))
    ]
    billing = [
        Launch(arm, raised(by), scores=_scores(0.0, 20) if listed else ()) for arm, by in ((CONTROL, 0), ("v2", 1))
    ]
    led: dict[str, Any] = {"primary": [ACCURACY], "listed": [ACCURACY]} if listed else {}
    sound = "\n".join(_lines(campaign_at([*billing, *tone], **led, **_TWO)))
    assert "v2 shown worse than production" in sound
    lost = [tone[0], replace(tone[1], lost=range(14))]
    lines = _lines(campaign_at([*billing, *lost], **led, **_TWO))
    assert lines[0].startswith("v2 is shown neither better nor worse than production; see ")
    assert lines[1].startswith("On tone: The test setup failed: ")
    assert not [line for line in lines if "shown worse" in line or "likely" in line], lines
    # Its line has counted the trials lost, and nothing is said of the rest.
    assert len(lines) == 2, lines


@pytest.mark.parametrize("lost_by", [("v2",), (CONTROL, "v2")])
def test_no_score_is_said_on_an_aspect_whose_test_setup_failed(lost_by: Sequence[str]) -> None:
    """Its rows on the pass rate stay, as each counts the trials its version lost. A score counts none, so nothing but the
    setup would hold it back, and the aspect's own page gives it no verdict."""
    tone = [
        Launch(arm, raised(20, base=0, cases=40), "tone", scores=_scores(dropped, 40))
        for arm, dropped in ((CONTROL, 0.0), ("v2", 0.7))
    ]
    billing = [Launch(arm, raised(by), scores=_scores(0.0, 20)) for arm, by in ((CONTROL, 0), ("v2", 1))]
    primary = ["passed", ACCURACY]
    sound = "\n".join(_lines(campaign_at([*billing, *tone], primary=primary, **_TWO)))
    assert "Field accuracy: v2 shown worse than production" in sound, sound
    left = [replace(one, lost=range(26, 40)) if one.arm in lost_by else one for one in tone]
    assert _lines(campaign_at([*billing, *left], primary=primary, **_TWO)) == [
        "v2 is shown neither better nor worse than production; see the table.",
        f"Trials not graded, so in no rate here: {14 * len(lost_by)} of 120, listed under Trials.",
    ]


def test_a_version_read_under_two_test_setups_has_each_one_s_own_figures() -> None:
    """Under one it fell far, and under the other it held level, or fell by less than luck rules out."""

    def ran(first: float, second: float) -> list[Launch]:
        return [
            Launch(arm, raised(20), "tone", scores=_scores(drop, 20), rig=rig)
            for rig, dropped in (("pool-1", first), ("pool-2", second))
            for arm, drop in ((CONTROL, 0.0), ("v2", dropped))
        ]

    billing = [Launch(arm, raised(0), scores=_scores(0.0, 20)) for arm in (CONTROL, "v2")]
    led: dict[str, Any] = {"primary": ["passed", ACCURACY], "listed": [ACCURACY]}
    for first, second in ((0.6, 0.0), (0.0, 0.6)):
        shown, *others = _lines(campaign_at([*billing, *ran(first, second)], **led, **_TWO))
        assert "shown worse than production" in shown and "Field accuracy 88% → 28% on tone" in shown, shown
        assert not [line for line in others if "worse" in line], others
        alone = _lead(campaign_at(ran(first, second), aspects={"tone": BEFORE}, **led)).text
        assert "28% on v2" in alone, alone
    shown, likely, *_ = _lines(campaign_at([*billing, *ran(0.6, 0.36)], **led, **_TWO))
    assert "shown worse than production" in shown and "→ 27.7% on tone" in shown, shown
    assert "likely worse than production" in likely and "→ 51.7% on tone" in likely, likely


def test_a_cost_that_rose_alike_on_every_case_is_said_beside_an_aspect_s_own_line() -> None:
    """Every version is shown better on both aspects, so no other line would say that one costs twice as much."""
    by = {CONTROL: 0, "v2": 12, "v3": 12}
    billing = [Launch(arm, raised(up)) for arm, up in by.items()]
    tone = [
        Launch(
            arm,
            raised(20),
            "tone",
            scores=_scores(0.0 if up else 0.6, 20),
            checked=False,
            cost=0.004 if arm == "v3" else 0.002,
        )
        for arm, up in by.items()
    ]
    lines = _lines(campaign_at([*billing, *tone], arms=dict.fromkeys(by, BEFORE), asks=["quality", "cost"], **_TWO))
    assert lines[0].startswith("v2 shown better") and lines[1].startswith("v3 shown better"), lines
    assert lines[2].startswith("On tone: Field accuracy: v2 shown better than production"), lines
    assert (
        "Production cost on tone: v3 costs 2.0× as much as production, not judged (every case changed by the same amount)."
        in lines
    ), lines


def test_a_page_of_one_version_whose_test_setup_failed_says_that_alone() -> None:
    """Advice to keep or switch beside it would act on what the line says is no verdict."""
    ran = [
        Launch(arm, raised(40, base=0, cases=40), scores=_scores(dropped, 40))
        for arm, dropped in ((CONTROL, 0.0), ("v2", 0.7))
    ]
    led: dict[str, Any] = {"primary": [ACCURACY], "listed": [ACCURACY]}
    sound = _lead(campaign_at(ran, **led)).text
    assert sound.startswith("Decide by what is proven: ") and "v2 shown worse than production" in sound, sound
    failed = _lead(campaign_at([ran[0], replace(ran[1], lost=range(14))], **led))
    assert failed.text.startswith("The test setup failed: ") and not failed.emphasis
    assert failed.tone == "failed", "as on the aspect's own page"
    assert "Decide by" not in failed.text and "shown worse" not in failed.text, failed.text


@pytest.mark.parametrize(("sound", "tone"), [(False, "failed"), (True, "decided")])
def test_the_lead_is_toned_failed_only_where_all_it_says_is_that_the_test_setup_failed(sound: bool, tone: str) -> None:
    ran = [
        Launch(arm, raised(40, base=0, cases=40), aspect, scores=_scores(dropped, 40))
        for aspect in ("billing", "tone")
        for arm, dropped in ((CONTROL, 0.0), ("v2", 0.7))
    ]
    left = [
        one if one.arm == CONTROL or (sound and one.aspect == "billing") else replace(one, lost=range(14))
        for one in ran
    ]
    lead = _lead(campaign_at(left, primary=[ACCURACY], listed=[ACCURACY], **_TWO))
    assert lead.text.count("The test setup failed: ") == (1 if sound else 2), lead.text
    assert lead.tone == tone


@pytest.mark.parametrize(
    ("dropped", "but", "said"),
    [
        (0.05, "", "no worse than the margin against production on billing and tone"),
        (
            0.6,
            " on any reading but Field accuracy",
            "no worse than the margin against production on billing; shown worse on tone, within the margin",
        ),
    ],
)
def test_only_a_reading_shown_better_or_worse_is_an_exception_to_what_is_not_shown(
    dropped: float, but: str, said: str
) -> None:
    """Being no worse than the margin its measure declares is neither, so the line that denies both needs no exception."""
    tone = [
        Launch(arm, raised(by), "tone", scores=_scores(drop, 20))
        for arm, by, drop in ((CONTROL, 0, 0.0), ("v2", 1, dropped))
    ]
    billing = [Launch(arm, raised(0), scores=_scores(0.0, 20)) for arm in (CONTROL, "v2")]
    assert _lines(campaign_at([*billing, *tone], primary=["passed", ACCURACY], scored=0.8, **_TWO)) == [
        f"v2 is shown neither better nor worse than production{but}; see the table.",
        f"Field accuracy: v2 {said}.",
    ]


def test_a_cost_on_too_few_cases_adds_nothing_to_the_version_s_own_reason() -> None:
    few = [Launch(arm, [0, 1, 0, 1], cost=0.002 if arm == CONTROL else 0.004) for arm in (CONTROL, "v2", "v3")]
    tone = [Launch(arm, raised(by), "tone") for arm, by in ((CONTROL, 0), ("v2", 2), ("v3", 1))]
    arms = dict.fromkeys((CONTROL, "v2", "v3"), BEFORE)
    assert _lines(campaign_at([*few, *tone], arms=arms, asks=["cost"], **_TWO)) == [
        "No version is shown better or worse than production; see the table.",
        "v2 and v3 not tested on billing (4 cases, under the 5 a rate needs).",
    ]


def test_each_version_likely_worse_is_said_where_an_aspect_s_own_line_names_only_the_closest() -> None:
    """The line names one gap, so a reader about to choose the other version would not be warned."""
    drops = {CONTROL: 0.0, "v2": 0.4, "v3": 0.36}
    scored = [Launch(arm, raised(20), "tone", scores=_scores(drop, 20), checked=False) for arm, drop in drops.items()]
    billing = [Launch(arm, raised(0)) for arm in drops]
    lines = _lines(campaign_at([*billing, *scored], arms=dict.fromkeys(drops, BEFORE), **_TWO))
    assert lines[1].startswith("On tone: No difference is shown") and "v2 likely worse than production" in lines[1]
    assert lines[2:] == ["Field accuracy: v3 likely worse than production on tone, not shown."]


def test_a_version_likely_worse_is_said_beside_one_shown_better_elsewhere() -> None:
    """No aspect ties and each has its own say, so nothing else on the page would warn a reader about to choose v3."""
    drops = {CONTROL: 0.0, "v2": 0.4, "v3": 0.36}
    scored = [Launch(arm, raised(20), "tone", scores=_scores(drop, 20), checked=False) for arm, drop in drops.items()]
    billing = [Launch(arm, raised(12 if drop else 0)) for arm, drop in drops.items()]
    lines = _lines(campaign_at([*billing, *scored], arms=dict.fromkeys(drops, BEFORE), **_TWO))
    assert lines[0].startswith("v2 shown better ") and lines[1].startswith("v3 shown better "), lines
    assert "Field accuracy: v3 likely worse than production on tone, not shown." in lines, lines


@pytest.mark.parametrize("checked", [True, False])
@pytest.mark.parametrize(("dropped", "said"), [(0.6, "shown worse"), (0.36, "likely worse")])
def test_on_one_aspect_a_version_its_own_line_leaves_out_is_said_beside_it(
    dropped: float, said: str, checked: bool
) -> None:
    """Where every version passes as many cases, and where nothing on the aspect passes or fails."""
    drops = {CONTROL: 0.0, "v2": dropped, "v3": 0.34}
    scored = [Launch(arm, raised(0), scores=_scores(drop, 20), checked=checked) for arm, drop in drops.items()]
    first, second, *_ = _lines(campaign_at(scored, arms=dict.fromkeys(drops, BEFORE), primary=["passed", ACCURACY]))
    assert first.count(said) == 1 and re.fullmatch(
        r"Field accuracy: .+ likely worse than production, not shown\.", second
    ), (first, second)


def test_a_finding_is_said_once_where_a_run_was_archived_since() -> None:
    """More looks may then have been taken than are known, which each reading's own words on the page say."""
    scored = [
        Launch(arm, raised(20), "tone", scores=_scores(drop, 20), checked=False)
        for arm, drop in ((CONTROL, 0.0), ("v2", 0.6))
    ]
    gone = replace(scored[1], at=120.0, starts=60, archived=True)
    billing = [Launch(arm, raised(by)) for arm, by in ((CONTROL, 0), ("v2", 1))]
    moment = campaign_at([*billing, *scored, gone], **_TWO)
    looks = moment.bundles["tone"].reading_scope.looks
    assert looks is not None and looks.lower_bound
    assert [line for line in _lines(moment) if "Field accuracy" in line] == [
        "On tone: Field accuracy: v2 shown worse than production."
    ]


def test_the_lead_says_where_to_find_what_it_leaves_out_on_each_aspect() -> None:
    """The scorecard's table has the pass rate alone, so a score an aspect leads on is in that aspect's contrasts."""
    scored = [
        Launch(arm, raised(0), scores=_scores(dropped, 20))
        for arm, dropped in ((CONTROL, 0.0), ("v2", 0.05), ("v3", 0.1))
    ]
    plain = [Launch(arm, raised(by), "tone") for arm, by in ((CONTROL, 0), ("v2", 12), ("v3", 1))]
    arms = dict.fromkeys((CONTROL, "v2", "v3"), BEFORE)
    moment = campaign_at([*scored, *plain], arms=arms, primary=["passed", ACCURACY], listed=[ACCURACY], **_TWO)
    lines = _lines(moment)
    assert lines[0].startswith("v2 shown better than production on tone.")
    assert lines[1:] == ["Nothing else is shown; see the table and Contrasts under billing."]
    page = moment.page()
    assert "\n### Contrasts\n" in page[page.index("\n## billing\n") : page.index("\n## tone\n")]


def test_a_cost_shown_on_a_quick_comparison_is_said_beside_the_line_that_nothing_else_is() -> None:
    """Joined with one whose versions tie, its bet still open: a reader told only that nothing is shown would adopt a
    version shown to cost more."""

    def answering(passes: int, cost: float) -> Callable[..., Any]:
        async def run(case: Mapping[str, Any]) -> object:
            spent = cost * (1 + case["n"] % 3 / 10)
            return Answer(case["n"] < passes, model="m-1", input_tokens=10, output_tokens=2, cost_usd=spent)

        return run

    async def compared() -> dict[str, Result]:
        store, cases = InMemoryDocumentStore(), [{"id": f"c{number}", "n": number} for number in range(20)]
        arms = {
            "a": {"v1": answering(10, 0.01), "v2": answering(12, 0.022)},
            "b": {"v1": answering(10, 0.01), "v2": answering(10, 0.01)},
        }
        return {
            name: await Eval(cases, ran, [_right], k=1, name=name).run(store=store, scope="joined")
            for name, ran in arms.items()
        }

    lines = _lead_of(off_loop(joined_comparisons, asyncio.run(compared()))).text.split("\n")
    assert "v2 is shown neither better nor worse than v1 on any reading but cost; see the table." in lines
    assert lines[-1] == "Production cost: v2 shown worse than v1 on a."
