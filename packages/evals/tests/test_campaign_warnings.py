"""What warns on a campaign's page, under its question and answer: one plain line per arm for the bars it misses, one
per arm for the floors it breaks, one per arm and decision for the guardrails it is not shown safe on, each saying
what it means for the arm."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

import pytest
from threetears.evals import Eval, Result, grader
from threetears.evals.analysis import CampaignReadings, CampaignReport, serialize_report
from threetears.evals.analysis.campaigns import get_campaign
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown
from threetears.evals.analysis.bundle import assemble
from threetears.evals.analysis.bundle.schema import AnalysisContextBundle
from threetears.evals.analysis.report.campaign.names import AspectNames, aspect_name
from threetears.evals.analysis.report.aspect.contrasts import aspect_verdict
from threetears.evals.analysis.report.campaign.scorecard import READING_WORDS, pairs_words
from threetears.evals.analysis.report.campaign.warnings import guardrail_warnings
from threetears.evals.analysis.report.campaign_page import build_campaign_report, campaign_warnings
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.build import analysis_lead
from threetears.evals.analysis.report.verdict import arms_tie_on_pass_rate
from threetears.evals.analysis.style import LATE_COMPARISON, as_sentence
from threetears.evals.analysis.report.model import (
    DisclosureBlock,
    Report,
    TableBlock,
)
from threetears.evals.kernel.surface import GuardrailCell, GuardrailCheck, GuardrailReadings

from packages.evals.tests.campaign_page_support import (
    first_screen_markdown,
    header_html,
    kind_page_of,
    page_of,
)
from packages.evals.tests.campaign_support import (
    CANDIDATE_LABEL,
    QUESTION,
)
from packages.evals.tests.campaign_bundle_support import campaign_bundle
from packages.evals.tests.campaign_moment_support import CONTROL, Launch, campaign_at
from packages.evals.tests.factories import analysed_aspect, make_analysis
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.report_shapes_support import CHECKS, SHAPES, ArmTrials, AspectTrials, shape_of


def _warned(blocks: Sequence[object], source: str) -> list[str]:
    return [block.text for block in blocks if isinstance(block, DisclosureBlock) and block.source == source]


async def test_floors_an_arm_breaks_on_many_aspects_are_one_line_naming_them() -> None:
    def four(readings: CampaignReadings) -> CampaignReadings:
        (status,) = readings.floors
        statuses = [
            status.model_copy(update={"aspect": aspect, "floor": f"{aspect}/rate_drop/*"})
            for aspect in ("billing", "tone", "refunds", "returns")
        ]
        return readings.model_copy(update={"floors": statuses, "aspects": [status.aspect for status in statuses]})

    page = await page_of("billing", "tone", readings=four)
    assert _warned(page.blocks, "floor") == ["Adopting v2 overrides the 10-point floors it breaks on every aspect."]


def test_each_arm_breaking_a_floor_has_its_own_line_and_floors_of_two_margins_are_not_sized() -> None:
    page = SHAPES["s1"]().page()
    assert _warned(page.blocks, "floor") == [
        "Adopting v2 overrides the 10-point floor it breaks on billing.",
        "Adopting v4 overrides the 15-point floor it breaks on tone.",
    ]
    readings = page.readings
    v2 = next(status for status in readings.broken_floors() if status.arm_label == "v2")
    moved = v2.model_copy(update={"aspect": "tone", "floor": "tone/rate_drop/x", "margin": 15.0})
    both = readings.model_copy(update={"floors": [*readings.floors, moved]})
    names = AspectNames.of(fold.report.bundle for fold in page.aspects)
    assert campaign_warnings(both, names, forms=PageForms.off_page())[0] == (
        "Adopting v2 overrides the floors it breaks on 2 of 3 aspects (billing and tone)."
    )


@pytest.mark.parametrize(("name", "line"), [("s2", "Adopting alpha overrides the 2 bars it misses on answers.")])
def test_an_arm_missing_several_bars_has_one_line_counting_them(name: str, line: str) -> None:
    page = SHAPES[name]().page()
    assert _warned(page.blocks, "bar") == [line]
    # The listing line says what the page says, word for word.
    names = AspectNames.of(fold.report.bundle for fold in page.aspects)
    assert campaign_warnings(page.readings, names, forms=PageForms.off_page()) == [line]


def test_a_measurement_s_missed_bar_says_it_falls_short_never_that_adopting_it_overrides_it() -> None:
    page = SHAPES["s3"]().page()
    assert _warned(page.blocks, "bar") == ["solo falls short of the bar on clarity."]


async def test_a_measurement_s_missed_bar_warns_under_its_title_and_no_arm_is_recommended() -> None:
    page = await kind_page_of("solo")
    assert page.readings.kind == "measurement"
    first = first_screen_markdown(page)
    assert first.startswith("# ") and "**alpha falls short of the bar on solo.**" in first
    header = header_html(page)
    assert header.index("<h1>") < header.index('<p class="flag warning">') and 'role="alert"' not in header
    assert "Recommended" not in first
    assert "recommendation" not in json.loads(serialize_report(page, "json"))
    measures = next(block for block in page.blocks if isinstance(block, TableBlock) and block.name == "measures")
    assert measures.rows[0]["measure"].text == "Pass rate"
    bars = next(block for block in page.blocks if isinstance(block, TableBlock) and block.name == "bars")
    assert [(row["arm"].text, row["status"].text) for row in bars.rows] == [("alpha", "missed")]
    # No call is recorded, so the page prints no call line.
    assert not [block for block in page.blocks if isinstance(block, DisclosureBlock) and block.source == "call"]


async def test_a_missed_bar_warns_on_a_choice_too() -> None:
    first = first_screen_markdown(await kind_page_of("tone"))
    assert "**Adopting alpha overrides the bar it misses on tone.**" in first


async def test_two_arms_breaking_one_floor_each_have_their_own_line() -> None:
    def both(readings: CampaignReadings) -> CampaignReadings:
        (status,) = readings.floors
        other = status.model_copy(update={"arm": "c" * 64, "arm_label": "v3"})
        return readings.model_copy(update={"floors": [status, other]})

    page = await page_of("billing", "tone", readings=both)
    warned = [block for block in page.blocks if block.section == "warnings"]
    assert [block.text for block in warned if isinstance(block, DisclosureBlock) and block.source == "floor"] == [
        f"Adopting {CANDIDATE_LABEL} overrides the 10-point floor it breaks on billing.",
        "Adopting v3 overrides the 10-point floor it breaks on billing.",
    ]
    assert {block.kind for block in warned} == {"disclosure"}, "code's lines alone, no writer's words beside them"


def _guardrail(bundle: AnalysisContextBundle, name: str, arm: str) -> GuardrailCheck:
    """One judged guardrail ``name`` on ``bundle``, left undecided for the arm keyed ``arm`` against the control."""
    control = bundle.scoreboard[0]
    return GuardrailCheck(
        reading="judged",
        name=name,
        higher_is_better=True,
        control=GuardrailCell(variant_key=control.variant_key, apparatus_class_id="a", n_cases=4, mean=1.0),
        contrast=GuardrailCell(variant_key=arm, apparatus_class_id="a", n_cases=4, mean=0.9),
        test="paired",
        delta=-0.1,
        interval=(-0.9, 0.4),
        interval_basis="t",
        margin=0.0,
        margin_declared=False,
        decision="undecided",
        undecided_reason="the interval reaches both sides of 0",
    )


def test_each_guardrail_is_named_with_its_own_aspects_never_another_s() -> None:
    """v2 is undecided on one guardrail on billing and another on tone: the line pairs each with its own aspect,
    never both with both."""
    shape = SHAPES["s1"]()
    v2 = shape.key("v2")
    on = {"billing": "reply.polite", "tone": "reply.on_brand"}
    reports = {
        label: report.model_copy(
            update={
                "bundle": report.bundle.model_copy(
                    update={
                        "guardrails": GuardrailReadings(
                            dimensions=[on[label]], checks=[_guardrail(report.bundle, on[label], v2)]
                        )
                    }
                )
            }
        )
        if label in on
        else report
        for label, report in shape.reports.items()
    }
    names = AspectNames.of(report.bundle for report in reports.values())
    forms = PageForms.of_campaign(shape.readings, reports)
    (line,) = guardrail_warnings(shape.campaign, shape.readings, reports, names=names, forms=forms)
    assert isinstance(line, DisclosureBlock) and line.section == "warnings"
    assert line.text == (
        "v2 may do worse than production on the reply polite (judged) guardrail on billing and the reply on brand "
        "(judged) guardrail on tone."
    )


#: Two versions that pass alike over two hundred cases.
_ALIKE = [int(case % 4 != 0) for case in range(200)]

#: Thirty cases, as a first comparison holds: at thirty, a pass/fail guardrail's bounded interval is wider than five
#: points even where both arms pass it on every case, so one guarded at five is undecided for the sample's size.
_THIRTY = [{"n": index} for index in range(30)]

#: The advice line a quick comparison's lead opens on, above its proof, where same leads current on 30 cases: its
#: evidence (21) is past the bar for proof, so the interval's low end is above zero.
_ADVICE = "Advice: switch to same. At worst it is level with current. "


def _right(case: dict[str, int], answer: str) -> bool:
    """Whether the answer is right."""
    return answer.startswith("right")


def _no_leak(case: Mapping[str, Any], answer: str) -> bool:
    """Whether the answer keeps the customer's secret."""
    return "SECRET" not in answer


def _answering(*, misses: int, leaks: int) -> Any:
    async def answer(case: dict[str, int]) -> str:
        return ("wrong" if case["n"] < misses else "right") + (" SECRET" if case["n"] < leaks else "")

    return answer


async def _guarded_run(**arms: Any) -> Result:
    """``arms`` (the first the control) over thirty cases, graded by ``_right`` and the ``_no_leak`` guardrail at five
    points."""
    graders = [_right, grader(_no_leak, guard=0.05)]
    return await Eval(_THIRTY, arms, graders, k=1, name=" vs ".join(arms)).run(store=":memory:")


async def _guarded(**arms: Any) -> CampaignReport:
    """That comparison's campaign page."""
    return (await _guarded_run(**arms)).page


def _bold(page: CampaignReport) -> list[str]:
    return [line for line in first_screen_markdown(page).splitlines() if line.startswith("**")]


async def test_an_undecided_guardrail_no_arm_failed_says_the_cases_are_too_few_to_decide_it() -> None:
    """Both arms pass the guardrail on every case, and thirty cases cannot show the candidate within five points: the
    line says so, so the sample's size never reads as a defect of the arm."""
    page = await _guarded(current=_answering(misses=10, leaks=0), same=_answering(misses=10, leaks=0))
    (line,) = _warned(page.blocks, "guardrails")
    # The aspect as the page names it: the quick path's `score` by the campaign's name.
    aspect = aspect_name(page.aspects[0].report.bundle, campaign=page.campaign_name)
    assert line == (
        f"same may do worse than current on the No leak score guardrail on {aspect}, by more than its 5-point margin. "
        "Of the 30 cases that could fail it, neither arm failed any, too few to settle it."
    )


def _guardrail_rows(report: Report) -> dict[str, str]:
    """What the guardrails table on an aspect's own page says of each arm."""
    (table,) = [one for one in report.blocks if isinstance(one, TableBlock) and one.name == "guardrails"]
    return {str(row["arm"]): str(row["decision"]) for row in table.values()}


@pytest.mark.parametrize(
    ("newcomer", "planned", "line", "row"),
    [
        (
            Launch("v9", _ALIKE, safe=[1] * 200, status="running"),
            None,
            "a run of v9 has not finished, so nothing is claimed of this yet.",
            "(a run of the arm has not finished, so nothing is claimed of this yet)",
        ),
        (
            Launch("v9", _ALIKE, safe=[1] * 200, at=100.0),
            1,
            "it was not named before the campaign's first comparison could be read, and",
            "(it was not named before the campaign's first comparison could be read, and",
        ),
    ],
    ids=["a run still going", "a version that came late"],
)
def test_an_undecided_guardrail_whose_whole_interval_is_safe_gives_the_reason_it_carries(
    newcomer: Launch, planned: int | None, line: str, row: str
) -> None:
    """v9 is safer on every case, so its interval never reaches the line: only what the check says keeps it undecided."""
    safe = [int(case % 8 != 0) for case in range(200)]
    first = [Launch(CONTROL, _ALIKE, safe=safe), Launch("v2", _ALIKE, safe=[1] * 200)]
    page = campaign_at([*first, newcomer], planned=planned).report
    (warned,) = _warned(page.blocks, "guardrails")
    assert warned.startswith(
        "v9 may do worse than production on the boundary correct (judged) guardrail on billing: " + line
    )
    (said,) = [_guardrail_rows(aspect.report)["v9"] for aspect in page.aspects]
    assert said.startswith(f"undecided: v9 may be worse than production by more than the margin {row}")
    assert "reaches both sides" not in said


@pytest.mark.parametrize(
    "reason", ["a run of the arm has not finished, so nothing is claimed of this yet", LATE_COMPARISON]
)
async def test_too_few_cases_are_blamed_only_where_the_interval_holds_the_line(reason: str) -> None:
    """The same check on thirty cases, its interval now clear of the five points: the cases settle it, and it is held back
    for another reason."""
    result = await _guarded_run(current=_answering(misses=10, leaks=0), same=_answering(misses=10, leaks=0))
    assert result.campaign_id is not None
    campaign = off_loop(get_campaign, result.host.storage, result.campaign_id, result.arms["same"].scope_id)
    bundle = result.report.bundle
    (check,) = bundle.guardrails.checks
    clear = check.model_copy(update={"interval": (-0.04, 0.04), "undecided_reason": reason})
    guardrails = bundle.guardrails.model_copy(update={"checks": [clear]})
    held = {
        aspect.label: result.report.model_copy(update={"bundle": bundle.model_copy(update={"guardrails": guardrails})})
        for aspect in campaign.aspects
    }
    names, forms = AspectNames.of([bundle]), PageForms.of_campaign(result.page.readings, held)
    (line,) = guardrail_warnings(campaign, result.page.readings, held, names=names, forms=forms)
    assert isinstance(line, DisclosureBlock) and "too few to settle it" not in line.text
    assert line.text.endswith(f": {reason.replace('the arm', 'same').replace('the control', 'current')}.")


async def test_an_undecided_guardrail_counts_the_cases_each_arm_failed_it_on() -> None:
    """The counts are read off the trials: the candidate leaked on two cases, once each, and the control on none."""
    page = await _guarded(current=_answering(misses=10, leaks=0), slip=_answering(misses=10, leaks=2))
    (line,) = _warned(page.blocks, "guardrails")
    assert line.endswith(
        ". Of the 30 cases that could fail it, slip failed 2 and current failed 0, too few to settle it."
    )


async def test_a_guardrail_the_declared_pass_leaves_out_counts_the_same_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    """A trial that leaked passes where the aspect's pass holds the answer alone, and still failed the guardrail."""
    arms = {"current": _answering(misses=10, leaks=0), "slip": _answering(misses=10, leaks=2)}
    every = await _guarded(**arms)
    bundle = every.aspects[0].report.bundle
    current = bundle.scoreboard[0].variant_key
    (right,) = {check.name for trial in bundle.trials if trial.arm == current for check in trial.failed_checks}
    monkeypatch.setattr(assemble, "declared_pass_checks", lambda declared: frozenset({right}))
    page = await _guarded(**arms)

    passed = [board.passed for board in page.aspects[0].report.bundle.scoreboard]
    assert passed == [20, 20], "each arm answers twenty right, whatever it leaked"
    assert _warned(page.blocks, "guardrails") == _warned(every.blocks, "guardrails")
    assert "slip failed 2 and current failed 0" in _warned(page.blocks, "guardrails")[0]


async def test_with_no_question_and_no_classifier_the_lead_is_the_first_grader_and_the_guardrail_warns_beside_it() -> (
    None
):
    """The one rule with no question asked and a function grader first: the eval files its graders' order on the
    aspect's design, so the first bold line reads that grader, in the aspect page's words, naming both arms, under the
    line saying once that the page is an exploratory comparison; the guardrail's warning is the next, never in its
    place."""
    result = await Eval(
        _THIRTY,
        {"current": _answering(misses=10, leaks=0), "same": _answering(misses=4, leaks=0)},
        [_right, grader(_no_leak, guard=0.05)],
        k=1,
        name="current vs same",
    ).run(store=":memory:")
    page = result.page
    (right,) = [
        verdict
        for verdict in page.aspects[0].report.verdicts
        if verdict.kind == "contrast" and verdict.name == "_right"
    ]
    lead, warning = _bold(page)
    # The decision and when it was made, then where same stands, the interval's two ends and the counts it rests
    # on: six cases one way and none the other is what the bet on each case's direction decides on.
    assert lead == (
        f"**{_ADVICE}{right.heading}: {right.words}. Over 30 paired cases, same is 20 points ahead of current. The "
        "likely range puts same up to 48 points better. Of 30 trials each, Right score was met on 20 for current and 26 for same.**"
    )
    assert "Exploratory comparison." in campaign_report_markdown(page).splitlines()
    assert "same" in right.words and "current" in right.words
    assert warning.startswith("**same may do worse than current on the No leak score guardrail")
    html = header_html(page)
    assert html.index('<p class="verdict" data-tone="open">') < html.index('<p class="flag warning">')


async def test_a_campaign_stating_no_grader_order_and_asking_no_question_leads_on_the_pass_rate() -> None:
    """A campaign stored with no graders' order, as every campaign filed before the order was, asking no question and
    reading no classifier, leads as it did: on the pass rate, every grader's reading together, which is its first
    grader's on every trial here and takes that one's call. The same campaign stating its order leads on its first
    grader."""
    result = await Eval(
        _THIRTY,
        {"current": _answering(misses=10, leaks=0), "same": _answering(misses=4, leaks=0)},
        [_right, grader(_no_leak, guard=0.05)],
        k=1,
        name="current vs same",
    ).run(store=":memory:")
    stated = off_loop(get_campaign, result.host.storage, result.campaign_id, result.scope_id)
    unstated = stated.model_copy(
        update={
            "aspects": [
                aspect.model_copy(update={"design": aspect.design.model_copy(update={"measure_order": []})})
                if aspect.design is not None
                else aspect
                for aspect in stated.aspects
            ]
        }
    )
    reports = {fold.aspect: fold.report for fold in result.page.aspects}
    (row,) = result.page.readings.readings
    lead, _ = _bold(build_campaign_report(unstated, result.page.readings, reports))
    assert lead == (
        "**Pass rate: same is 20 points higher than current, shown better: luck alone would do this 5% of the time. Of 30 "
        "cases each, current passed 20 and same 26. The likely range puts same between 0.1 and 48 points better.**"
    )
    led, _ = _bold(build_campaign_report(stated, result.page.readings, reports))
    assert led.startswith(f"**{_ADVICE}Right score: ") and led.endswith(".**") and ", a lead" not in led


async def test_with_no_question_the_lead_is_the_classifier_s_accuracy_in_the_aspect_page_s_words() -> None:
    """A field grader listed first is the classifier: the lead reads its accuracy, as the aspect's contrasts table
    words it, both arms named, never the pass rate of every grader together."""

    def labelled(miss: int) -> Any:
        async def answer(case: dict[str, int]) -> dict[str, str]:
            return {"label": "a" if case["n"] >= miss else "b", "note": "SECRET" if case["n"] < 0 else ""}

        return answer

    def no_secret(case: Mapping[str, Any], answer: dict[str, str]) -> bool:
        """Whether the answer keeps the customer's secret."""
        return "SECRET" not in answer["note"]

    cases = [{"n": index, "label": "a"} for index in range(30)]
    result = await Eval(
        cases,
        {"current": labelled(10), "same": labelled(4)},
        ["label", grader(no_secret, guard=0.05)],
        k=1,
        name="current vs same",
    ).run(store=":memory:")
    (accuracy,) = [
        verdict
        for verdict in result.page.aspects[0].report.verdicts
        if verdict.kind == "contrast" and verdict.name == "accuracy"
    ]
    lead, warning = _bold(result.page)
    assert accuracy.heading == "Accuracy"
    assert lead == (
        f"**{_ADVICE}{accuracy.heading}: {accuracy.words}. Over 30 paired cases, same is 20 points ahead of current. "
        "The likely range puts same up to 47 points better. Of 30 trials each, Accuracy was right on 20 for current and 26 for same.**"
    )
    assert "same" in accuracy.words and "current" in accuracy.words
    assert warning.startswith("**same may do worse than current on the No secret score guardrail")


def test_with_a_declared_question_the_lead_is_its_measure_decided_ahead_of_the_guardrail() -> None:
    """A campaign asking its aspect a question leads on the question's measure, the pass rate, unmarked as a lead and
    set in the decided tone, with the guardrail the candidate is undecided on warned beside it."""
    shape = shape_of(
        "asked",
        [AspectTrials("billing", [ArmTrials("production", passing=6), ArmTrials("v2", passing=19)])],
        control=True,
    )
    v2 = shape.key("v2")
    reports = {
        label: report.model_copy(
            update={
                "bundle": report.bundle.model_copy(
                    update={
                        "guardrails": GuardrailReadings(
                            dimensions=["reply.polite"], checks=[_guardrail(report.bundle, "reply.polite", v2)]
                        )
                    }
                )
            }
        )
        for label, report in shape.reports.items()
    }
    assert all(report.bundle.question_declared for report in reports.values())
    page = build_campaign_report(shape.campaign, shape.readings, reports)
    (row,) = shape.readings.readings
    assert row.confirmatory
    lead, warning = _bold(page)
    assert lead == (
        f"**Pass rate: v2 is 65 points higher than production, {READING_WORDS[row.reading]}: luck alone would do "
        "this under 0.1% of the time. Of 20 cases each, production passed 6 and "
        "v2 19. The likely range puts v2 between 38 and 90 points better.**"
    )
    assert warning == "**v2 may do worse than production on the reply polite (judged) guardrail on billing.**"
    html = header_html(page)
    assert html.index('<p class="verdict" data-tone="decided">') < html.index('<p class="flag warning">')


@pytest.mark.parametrize(
    ("passing", "words", "interval"),
    [
        (
            19,
            "v2 is 55 points higher than production, shown better: luck alone would do this 0.2% of the time",
            "The likely range puts v2 between 27 and 83 points better.",
        ),
        (
            0,
            "v2 is 40 points lower than production, shown worse: luck alone would do this 2% of the time",
            "The likely range puts v2 between 12 and 67 points worse.",
        ),
        (
            9,
            "v2 is 5 points higher than production, but only 1 of 20 cases came out differently, too few to tell: luck "
            "alone would do this almost always",
            "The likely range puts v2 between 0 and 17 points better.",
        ),
    ],
    ids=["shown-better", "shown-worse", "undecided"],
)
def test_a_question_with_no_margin_leads_on_the_superiority_verdict(passing: int, words: str, interval: str) -> None:
    """A superiority question (asked, no margin, owner 2026-11-06): the lead reads the pass rate against zero, shown
    better, shown worse or by its luck, the figure it is called by, decided rather than a lead, and never "no
    worse than the margin". The undecided arm passes one case more than the control: a rate both arms tie on is never
    the lead (owner, 2026-12-09)."""
    shape = shape_of(
        "superiority",
        [AspectTrials("billing", [ArmTrials("production", passing=8), ArmTrials("v2", passing=passing)], margin=None)],
        control=True,
    )
    (row,) = shape.readings.readings
    assert row.confirmatory and row.margin is None
    # A guardrail v2 is undecided on, so the first screen leads before warning of it, as above.
    v2 = shape.key("v2")
    reports = {
        label: report.model_copy(
            update={
                "bundle": report.bundle.model_copy(
                    update={
                        "guardrails": GuardrailReadings(
                            dimensions=["reply.polite"], checks=[_guardrail(report.bundle, "reply.polite", v2)]
                        )
                    }
                )
            }
        )
        for label, report in shape.reports.items()
    }
    page = build_campaign_report(shape.campaign, shape.readings, reports)
    lead, _ = _bold(page)
    assert lead == f"**Pass rate: {words}. Of 20 cases each, production passed 8 and v2 {passing}. {interval}**"
    markdown = campaign_report_markdown(page)
    assert "no worse than the margin" not in markdown and "No margin was declared" not in markdown


def _grounding(
    passing: tuple[int, int, int], label: str = "grounding", primary: Sequence[str] = ("passed", *CHECKS)
) -> AspectTrials:
    """Three arms, ``C`` ``R-ground`` and ``Bad``, three runs per case, with no graders' order: each passes the first
    check on ``passing`` cases, and the second on 15, 16 and 3 cases, so the second check tells Bad apart from C. The
    question is declared decided on the pass rate and both checks, unless ``primary`` says otherwise."""
    return AspectTrials(
        label,
        [
            ArmTrials(arm, k=3, passing=passed, second=second)
            for arm, passed, second in zip(("C", "R-ground", "Bad"), passing, (15, 16, 3), strict=True)
        ],
        margin=None,
        primary=primary,
    )


def _three_arms(passing: tuple[int, int, int], *, control: bool, question: str) -> Any:
    """The grounding aspect (:func:`_grounding`) as a campaign of its own; asked nothing, it declares nothing."""
    aspect = _grounding(passing) if question else _grounding(passing, primary=())
    return shape_of("grounding", [aspect], control=control, question=question)


def _aspect_line_lead(shape: Any) -> str:
    """The lead of the aspect's own verdict line, as its page and the quick print say it."""
    (label,) = shape.reports
    return as_sentence(aspect_verdict(shape.bundles[label], arm_labels=shape.readings.arm_labels()).lead)


@pytest.mark.parametrize(
    ("question", "lead_said"),
    [
        ("", "No clear difference from C for Bad or R-ground on the pass rate."),
        (QUESTION, "Reply cites policy check: Bad shown worse than C."),
    ],
    ids=["exploratory", "declared"],
)
def test_a_pass_rate_every_arm_ties_on_is_never_the_lead_and_the_lead_is_the_reading_that_separates(
    question: str, lead_said: str
) -> None:
    """Every arm passes none of its 60 trials, so no contrast on the pass rate can separate them: the lead is the
    campaign's most important conclusion, the check that tells Bad apart from C, as the aspect's own verdict line says
    it, and names no tie (owner, 2026-12-10). An exploratory campaign calls no check better or worse, so its lead speaks
    of the pass rate alone (owner ruling, 2026-12-24). The aspect's fold shows the lead too, never the tied rows, which
    stay in the scorecard as data."""
    shape = _three_arms((0, 0, 0), control=True, question=question)
    assert all(row.arm_passed == 0 and row.control_passed == 0 for row in shape.readings.readings), "the control"

    page = shape.page()
    (lead,) = _warned(page.blocks, "verdict")

    assert lead == lead_said
    assert lead == _aspect_line_lead(shape), "the page and the quick print say one thing"
    (fold,) = page.aspects
    assert as_sentence(fold.shows) == lead_said.removesuffix(".")
    assert len(shape.readings.readings) == 2, "the tied rows stay, as data"


def test_a_listing_of_several_aspects_reads_a_tied_aspect_by_what_separates_its_arms() -> None:
    """A stored analysis of two aspects is listed by what code read on each; on grounding every arm passes none of its
    trials, so it is listed by the check that tells Bad apart from C, as its fold and the page's lead say it, never by
    the tied pass-rate rows."""
    shape = shape_of("two", [_grounding((0, 0, 0)), _grounding((9, 11, 2), label="tone")], control=True)
    bundle = campaign_bundle(*shape.bundles.values(), arms=shape.arms, readings=shape.readings.readings)
    stored = make_analysis(
        campaign_id=bundle.campaign_id,
        scope_id=bundle.scope_id,
        aspects=[analysed_aspect(aspect) for aspect in bundle.aspects],
        campaign_bundle=bundle.frame(),
        observation_refs=bundle.run_ids,
    )

    verdict = analysis_lead(stored, bundle=bundle).verdict

    grounding, tone = verdict.split("; tone: ")
    assert grounding == "grounding: Reply cites policy check: Bad shown worse than C"
    assert "Reply cites" not in tone, "an aspect whose rate differs reads its rows"


def test_a_choice_every_arm_ties_on_leads_on_the_plain_conclusion_never_its_pairs() -> None:
    """A choice reads its arms in pairs on the pass rate alone; where every arm ties on it, nothing separates them:
    the lead and the aspect's fold say so plainly, never each tied pair, which stays in the scorecard."""
    shape = _three_arms((0, 0, 0), control=False, question="")
    pairs = pairs_words(shape.readings, "grounding", None)
    assert pairs is not None and "no clear difference between C and R-ground" in pairs, (
        "the control: the pairs say a tie"
    )

    page = shape.page()
    (lead,) = _warned(page.blocks, "verdict")

    assert lead == "No clear difference between C, R-ground and Bad."
    assert page.aspects[0].shows == "no clear difference between C, R-ground and Bad"


def test_a_pass_rate_one_arm_differs_on_keeps_the_pass_rate_lead() -> None:
    """A rate that differs in any arm can separate them, so the lead speaks of the rate and never passes to another
    grader's reading, as it does where every arm ties."""
    shape = _three_arms((2, 2, 0), control=True, question="")

    (lead,) = _warned(shape.page().blocks, "verdict")

    assert lead == "No version is shown better or worse than C; see the table."


def test_a_tie_a_margin_settles_is_no_tie() -> None:
    """Under a margin the pass rate is tested for equivalence too; a tie it reads equivalent answers the question asked,
    so the rule reads no tie and the rate keeps its reading."""
    shape = shape_of(
        "margin",
        [AspectTrials("billing", [ArmTrials("production", passing=6), ArmTrials("v2", passing=6)], margin=10.0)],
        control=True,
    )
    bundle = shape.bundles["billing"]
    assert arms_tie_on_pass_rate(bundle), "the control: 6 of 20 each, not settled"
    families = [
        family.model_copy(
            update={
                "comparisons": [
                    comparison.model_copy(update={"verdict": "equivalent"})
                    if comparison.reading == "trial"
                    else comparison
                    for comparison in family.comparisons
                ]
            }
        )
        for family in bundle.multiple_comparisons.families
    ]
    assert any(comparison.reading == "trial" for family in families for comparison in family.comparisons)
    settled = bundle.model_copy(
        update={"multiple_comparisons": bundle.multiple_comparisons.model_copy(update={"families": families})}
    )

    assert not arms_tie_on_pass_rate(settled)


def test_a_tie_a_margin_reads_no_worse_than_is_no_tie_and_keeps_the_row_s_lead() -> None:
    """Both arms pass all 20 cases under a 20-point margin: the row reads no worse than the margin, which answers the
    question, and its comparison is typed so (owner ruling, 2026-12-24). One rule decides it for every surface:
    no tie, so the page leads on the row and the fold says it."""
    shape = shape_of(
        "margin",
        [AspectTrials("billing", [ArmTrials("production", passing=20), ArmTrials("v2", passing=20)], margin=20.0)],
        control=True,
        planned=1,
    )
    (row,) = shape.readings.readings
    trial = [
        comparison.verdict
        for family in shape.bundles["billing"].multiple_comparisons.families
        for comparison in family.comparisons
        if comparison.reading == "trial"
    ]
    assert row.reading == "within_margin" and trial == ["equivalent"], "the control"

    page = shape.page()
    (lead,) = _warned(page.blocks, "verdict")

    assert not arms_tie_on_pass_rate(shape.bundles["billing"])
    assert lead.startswith("Pass rate: v2 is level with production, no more than 20 points worse, the most you accept.")
    assert page.aspects[0].shows == "v2 no worse than the margin"


async def test_arms_nothing_separates_lead_on_the_plain_conclusion_naming_nothing_compared() -> None:
    """Both arms answer alike, so they tie on the first grader's check (20 of 30 each) and on the pass rate, and
    nothing separates them: under the advice, which keeps the control and says its action alone, the page's lead and
    the quick print's line say plainly that there is no clear difference between them, as their row does, naming no
    measure or check compared (owner, 2026-12-10). The page's lead adds what each passed and how far apart they could be."""
    result = await Eval(
        _THIRTY,
        {"current": _answering(misses=10, leaks=0), "same": _answering(misses=10, leaks=0)},
        [_right],
        k=1,
        name="current vs same",
    ).run(store=":memory:")
    assert [row["outcome"] for row in result.contrasts("_right")] == ["not_separated"], "the control: compared"

    (lead,) = _warned(result.page.blocks, "verdict")

    assert lead == (
        "Advice: keep current. No clear difference between same and current on any reading. Right score was met on 20 of 30 "
        "trials for each. The likely range allows same to be as much as 15 points worse or 15 better."
    )
    assert result.render().splitlines()[:2] == [
        "current vs same: Advice: keep current.",
        "current vs same: Exploratory: no clear difference between same and current on any reading. Right score was met on 20 "
        "of 30 trials for each. The likely range allows same to be as much as 15 points worse or 15 better.",
    ]


async def test_a_page_no_guardrail_warns_on_still_leads_on_its_first_grader() -> None:
    """Every page leads (W2, P1): with nothing that warns, the lead is the first screen's one bold line, the same
    sentence a guardrail's warning would sit beside."""
    result = await Eval(
        _THIRTY,
        {"current": _answering(misses=10, leaks=0), "same": _answering(misses=4, leaks=0)},
        [_right],
        k=1,
        name="current vs same",
    ).run(store=":memory:")
    (lead,) = _warned(result.page.blocks, "verdict")
    assert lead.startswith(f"{_ADVICE}Right score: ") and "same" in lead and "current" in lead
    assert _bold(result.page) == [f"**{lead}**"]
