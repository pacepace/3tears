"""A floor warns, read on one fixture shape in every direction: broken, held, and unclear on either side of the margin.

The shape: twenty cases × 3 repeats, production failing its last four cases outright and passing the rest, the candidate
failing its last ``failed`` cases outright; one
10-point floor on every pass rate and one cost floor, both on the campaign's one aspect, declared before the run. A
floor is broken exactly where its clause, read as a rule, would settle keep, at the nominal 95% with no correction: its
interval is computed again from the family comparison's per-case values, never read at the family's level. A broken
floor warns in one line under the page's verdict, never above its title; a held one reads quietly in the Floors
section, and decides nothing.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Coroutine, Mapping, Sequence
from pathlib import Path
from typing import Any, get_args

import pytest

from threetears.evals.analysis.report.luck_words import how_to_read_luck, shown_means
from threetears.evals.analysis.report.campaign.names import aspect_name
from threetears.evals import Answer, Eval
from threetears.evals.analysis import (
    AnalysisContextBundle,
    FloorState,
    FloorStatus,
    Report,
    assemble_context_bundle,
    build_code_only_report,
    report_html,
)
from threetears.evals.analysis.campaigns import get_campaign
from threetears.evals.analysis.report.serialize_md import report_markdown
from threetears.evals.analysis.bundle.schema import (
    asks_a_question,
    question_axes,
)
from threetears.evals.analysis.bundle.deciding import unasked_disclosure, what_decides
from threetears.evals.analysis.report import DisclosureBlock, TableBlock
from threetears.evals.analysis.report.build import analysis_campaign_bundle
from threetears.evals.analysis.floors import (
    FloorOutcome,
    aspect_pass_rate,
    evaluate_floor,
    floor_readings,
    floor_subject,
    project_rate,
)
from threetears.evals.analysis.stats import INTERVAL_LEVEL, bounded_difference_interval, difference_interval
from threetears.evals.analysis.style import lint_prose
from packages.evals.tests.style_support import unlinked, lint_page
from threetears.evals.kernel import RefusedInput
from threetears.evals.kernel.declaration import CostLower, DecisionClause, Floor, RateDrop
from threetears.evals.kernel.metrics import MeritAxis

from packages.evals.tests.aspect_support import redeclared
from packages.evals.tests.factories import analysed_aspect, make_analysis
from packages.evals.tests.off_loop import off_loop

#: The aspect's floors: no pass rate drops by more than 10 points, and the candidate costs less per reply.
FLOORS: tuple[DecisionClause, ...] = (RateDrop(max_points=10), CostLower())

#: The question the campaign asks before it runs.
QUESTION = "Does the candidate hold the queue within 10 points of production, at lower cost?"

#: Twenty cases; production passes every trial of the first sixteen.
CASES = 20
PRODUCTION_PASSES = 16


def _first_cases(
    right: int, cost: float, *, spread: float = 0.0
) -> Callable[[Mapping[str, Any]], Coroutine[Any, Any, Answer]]:
    """A runner answering right on every trial of the first ``right`` cases and wrong on the rest, at ``cost``, plus
    ``spread`` times the case's index mod 3, so its cost varies from case to case."""

    async def run(case: Mapping[str, Any]) -> Answer:
        index = int(case["text"].rsplit(" ", 1)[1])
        return Answer(
            case["label"] if index < right else "skipped",
            model="m",
            input_tokens=100,
            output_tokens=10,
            cost_usd=cost + spread * (index % 3),
        )

    return run


async def _shape(
    failed: int,
    *,
    candidate_cost: float = 0.0021,
    spread: float = 0.0,
    floors: tuple[DecisionClause, ...] = FLOORS,
    asked_at: str = "2000-01-01T00:00:00+00:00",
    asks: Sequence[MeritAxis] = (),
) -> tuple[AnalysisContextBundle, str, str]:
    """The fixture shape with the candidate passing all but its last ``failed`` cases, and ``floors`` declared with
    the question asked at ``asked_at``, about ``asks`` where it names any axis; the aspect's margin is the every-rate
    floor's, as an upgraded aspect's is."""
    cases = [{"text": f"queue request {index}", "label": "queued"} for index in range(CASES)]
    arms = {
        "production": _first_cases(PRODUCTION_PASSES, 0.0031),
        "candidate": _first_cases(CASES - failed, candidate_cost, spread=spread),
    }
    comparison = await Eval(cases, arms, ["label"], k=3, name="floors").run(store=":memory:")
    storage = comparison.host.storage
    campaign = off_loop(get_campaign, storage, comparison.campaign_id, comparison.scope_id)
    campaign = redeclared(
        campaign,
        question=QUESTION,
        asked_at=asked_at,
        design={"merit_axes": list(asks)},
        margin=next((c.max_points for c in floors if isinstance(c, RateDrop) and c.reading is None), None),
        floors=floors,
    )
    bundle = off_loop(assemble_context_bundle, campaign, storage=storage, profile=comparison.host.profile)
    assert bundle.design.control_arm is not None
    control = bundle.design.control_arm.variant_key
    (candidate,) = [board.variant_key for board in bundle.scoreboard if board.variant_key != control]
    return bundle, control, candidate


def _statuses(bundle: AnalysisContextBundle, control: str, candidate: str) -> list[FloorStatus]:
    """Each declared floor's status on the candidate."""
    assert bundle.declared is not None
    readings = floor_readings(bundle, control, candidate)
    return [
        evaluate_floor(floor, readings, arm=candidate, arm_label="candidate", control_label="production")
        for floor in bundle.declared.floors
    ]


def _said(status: FloorStatus, bundle: AnalysisContextBundle) -> str:
    """A status's reason as a page words it, the rate named off the bundle it was read from."""
    return status.reason(floor_subject(status.decision, bundle), control="production")


def _page(bundle: AnalysisContextBundle) -> Report:
    return build_code_only_report(bundle, assembled_at="2026-10-18T00:00:00+00:00", campaign_name="floors")


def _warnings(report: Report) -> list[str]:
    return [
        block.text
        for block in report.blocks
        if isinstance(block, DisclosureBlock) and block.section == "header" and block.source == "floor"
    ]


def test_a_floor_s_states_are_the_campaign_readings_states() -> None:
    """The decision module spells the three states itself, since the readings module reads it: they cannot drift."""
    assert get_args(FloorOutcome) == get_args(FloorState) == ("broken", "held", "unclear")


# =============================================================================
# One shape, every direction
# =============================================================================


async def test_fourteen_cases_failed_breaks_the_rate_floor_on_its_whole_interval() -> None:
    bundle, control, candidate = await _shape(14)
    rate, cost = _statuses(bundle, control, candidate)
    aspect = bundle.aspect
    assert (rate.floor, rate.aspect, rate.arm, rate.arm_label) == (
        f"{aspect}/rate_drop/*",
        aspect,
        candidate,
        "candidate",
    )
    assert rate.status == "broken"
    assert rate.interval is not None and rate.interval[1] < -10.0, "the whole interval past the margin, in points"
    assert rate.reading is None, "the trials' own pass rate broke it, which no clause names"
    assert _said(rate, bundle).startswith(
        "candidate passed 18 of 60 to production's 48, a drop that exceeds the margin of 10 points on its whole interval"
    )
    # The candidate costs less per reply, but a cost alike on every case has no interval to show it: unclear, never
    # held, and it says why.
    assert (cost.floor, cost.status, cost.reading) == (f"{aspect}/cost_lower/*", "unclear", None)
    assert _said(cost, bundle) == "every case cost alike on both arms, so no interval on the cost difference exists"


async def test_a_candidate_failing_no_case_holds_the_rate_floor() -> None:
    bundle, control, candidate = await _shape(0)
    rate, _ = _statuses(bundle, control, candidate)
    assert rate.status == "held"
    assert rate.interval is not None and rate.interval[0] >= -10.0
    assert _said(rate, bundle).startswith("candidate's drop is shown to stay within 10 points")


async def test_a_drop_past_the_margin_on_its_point_estimate_alone_is_unclear_on_the_broken_side() -> None:
    bundle, control, candidate = await _shape(7)
    rate, _ = _statuses(bundle, control, candidate)
    assert rate.status == "unclear"
    assert rate.interval is not None and rate.interval[0] < -10.0 < rate.interval[1]
    assert _said(rate, bundle).startswith(
        "candidate's drop is past 10 points on the point estimate alone, not on its interval (from "
    ), _said(rate, bundle)


async def test_a_drop_within_the_margin_whose_interval_reaches_past_it_is_unclear_on_the_held_side() -> None:
    bundle, control, candidate = await _shape(5)
    rate, _ = _statuses(bundle, control, candidate)
    assert rate.status == "unclear"
    assert rate.interval is not None and rate.interval[0] < -10.0
    assert _said(rate, bundle).startswith(
        "candidate's drop is not shown to stay within 10 points (it could be as much as "
    )


async def test_a_candidate_costing_more_on_its_whole_interval_breaks_the_cost_floor() -> None:
    """Read as a rate is: on the t interval on the per-case cost difference, at the nominal level, uncorrected."""
    bundle, control, candidate = await _shape(0, candidate_cost=0.0041, spread=0.0001)
    _, cost = _statuses(bundle, control, candidate)
    assert (cost.status, _said(cost, bundle)) == (
        "broken",
        "candidate costs more per reply than production on the whole interval",
    )
    assert cost.interval is not None and cost.interval[0] > 0, "dollars per reply, the candidate minus the control"
    (contrast,) = [c for c in bundle.floor_contrasts if c.reading == "measure"]
    nominal = difference_interval(*contrast.case_values, paired=contrast.test == "paired", confidence=INTERVAL_LEVEL)
    assert cost.interval == nominal
    cheaper, control, candidate = await _shape(0, candidate_cost=0.0021, spread=0.0001)
    assert _statuses(cheaper, control, candidate)[1].status == "held"


# =============================================================================
# No correction: the nominal level, whatever the family's size
# =============================================================================


async def test_the_floor_reads_its_interval_at_the_nominal_level_with_no_correction() -> None:
    # A question about cost too, and a cost that varies from case to case, so the family holds two comparisons: the
    # label's accuracy, which an eval of one label passes on exactly (its pass rate, read once), and the cost.
    bundle, control, candidate = await _shape(7, spread=0.0001, asks=("quality", "cost"))
    (family,) = bundle.multiple_comparisons.families
    assert family.family_size > 1 and family.interval_level is not None and family.interval_level > INTERVAL_LEVEL
    assert not [comparison for comparison in family.comparisons if comparison.reading == "trial"]
    (passed,) = [comparison for comparison in family.comparisons if comparison.name == "accuracy"]
    assert passed.case_values is not None and passed.bounded_interval is not None
    nominal = bounded_difference_interval(
        *passed.case_values, paired=passed.test == "paired", value_range=(0.0, 1.0), confidence=INTERVAL_LEVEL
    )
    assert nominal is not None
    rate, _ = _statuses(bundle, control, candidate)
    assert rate.interval == pytest.approx((100 * nominal[0], 100 * nominal[1]))
    assert rate.interval != pytest.approx(tuple(100 * end for end in passed.bounded_interval)), "not the family's"


async def test_the_aspect_pass_rate_is_the_trials_own_with_what_a_projection_reads() -> None:
    bundle, control, candidate = await _shape(5)
    rate = aspect_pass_rate(bundle, control, candidate)
    assert rate is not None and rate.measure is None and rate.reading() is None
    assert (rate.control_passed, rate.control_n, rate.candidate_passed, rate.candidate_n) == (48, 60, 45, 60)
    assert rate.samples is not None and rate.confidence == INTERVAL_LEVEL
    # Projected against the aspect's margin, it says how many cases would show it within.
    assert bundle.declared is not None and bundle.declared.margin == 10.0
    projection = project_rate(rate, cases=CASES, margin=bundle.declared.margin)
    assert projection is not None and projection.if_none.kind == "more" and projection.if_none.cases > CASES
    assert aspect_pass_rate(bundle, control, "no-such-arm") is None


# =============================================================================
# The page: a broken floor under the verdict, set apart; a held one quiet
# =============================================================================


async def test_a_broken_floor_s_warning_is_one_line_under_the_verdict_never_above_the_title() -> None:
    """Owner ruling (2026-10-24): the first screen is the decision, on every page. The title is the first line; the
    broken floor is a line under the verdict saying what it means for the candidate, its interval left to the Floors
    section, and nothing announces it over the title."""
    bundle, _, _ = await _shape(14)
    report = _page(bundle)
    (warning,) = _warnings(report)
    # The aspect as the page names it: the quick path's label by the campaign's name.
    named = aspect_name(bundle, campaign=report.source.campaign_name)
    assert warning == f"Adopting candidate overrides the 10-point floor it breaks on {named}."
    assert lint_prose(warning) == []
    header = [block for block in report.blocks if block.section == "header"]
    sources = [block.source for block in header if isinstance(block, DisclosureBlock)]
    said = [block.text for block in header if isinstance(block, DisclosureBlock)]
    explained = [how_to_read_luck(1, rereads=True), shown_means(0.05, fewest=20)]
    under = [text for text in said[sources.index("verdict") + 1 :] if text not in explained]
    assert under[0] == warning, "the warning is under the verdict and the lines that explain its luck"
    markdown = report_markdown(report)
    lines = markdown.splitlines()
    assert lines[0] == f"# {report.title}"
    verdict = next(block.text for block in header if isinstance(block, DisclosureBlock) and block.source == "verdict")
    assert [lines.index(line) - lines.index(f"**{verdict}**") for line in (*explained, f"**{warning}**")] == [2, 4, 6]
    # The line's words as printed: a term it first uses is linked inside it.
    page = unlinked(report_html(report))
    header_html = page[page.index("<header>") : page.index("</header>")]
    assert header_html.index("<h1>") < header_html.index(
        f'<p class="flag warning"><b aria-hidden="true">!</b><strong>{warning}</strong></p>'
    )
    assert 'role="alert"' not in page
    assert lint_page(markdown, question=QUESTION) == []


async def test_a_held_floor_reads_quietly_and_opens_nothing() -> None:
    bundle, _, _ = await _shape(0)
    report = _page(bundle)
    assert _warnings(report) == []
    assert report_markdown(report).startswith(f"# {report.title}\n")
    (table,) = [block for block in report.blocks if isinstance(block, TableBlock) and block.name == "decision"]
    statuses = [str(row["outcome"]) for row in table.values()]
    assert statuses[0].startswith("held: candidate's drop is shown to stay within 10 points")


async def test_no_floor_decides_the_verdict_line() -> None:
    bundle, _, _ = await _shape(14)
    (verdict,) = [
        block.text for block in _page(bundle).blocks if isinstance(block, DisclosureBlock) and block.source == "verdict"
    ]
    assert not verdict.startswith(("Keep", "Switch", "Unsettled")), verdict


# =============================================================================
# The bundle reads one aspect, named or implied
# =============================================================================


async def test_a_bundle_names_the_aspect_it_reads_and_refuses_one_the_campaign_lacks() -> None:
    cases = [{"text": f"queue request {index}", "label": "queued"} for index in range(5)]
    arms = {"production": _first_cases(5, 0.0031), "candidate": _first_cases(4, 0.0021)}
    comparison = await Eval(cases, arms, ["label"], k=1, name="aspects").run(store=":memory:")
    storage, profile = comparison.host.storage, comparison.host.profile
    campaign = off_loop(get_campaign, storage, comparison.campaign_id, comparison.scope_id)
    implied = off_loop(assemble_context_bundle, campaign, storage=storage, profile=profile)
    named = off_loop(assemble_context_bundle, campaign, aspect=implied.aspect, storage=storage, profile=profile)
    assert named.aspect == implied.aspect == implied.behavior
    assert named.fingerprint() == implied.fingerprint()
    with pytest.raises(RefusedInput, match="has no aspect 'elsewhere'"):
        off_loop(assemble_context_bundle, campaign, aspect="elsewhere", storage=storage, profile=profile)


def test_a_floor_key_names_its_aspect_kind_and_reading() -> None:
    assert Floor(aspect="queue", clause=RateDrop(max_points=5, reading="tone")).key == "queue/rate_drop/tone"


# =============================================================================
# The pass rate's own values, whatever the family compares
# =============================================================================


async def test_an_asked_aspect_with_no_margin_compares_its_pass_rate_and_its_floors_and_reading_have_its_values() -> (
    None
):
    """Owner, 2026-11-06: a question with no margin is a superiority question, and its pass rate is a hypothesis it
    asks. An eval of one label passes a trial exactly where the label matched, so the family holds that hypothesis once,
    as the label's accuracy, alone and uncorrected."""
    bundle, control, candidate = await _shape(5, floors=(RateDrop(max_points=10, reading="match"), CostLower()))
    assert bundle.declared is not None and bundle.declared.margin is None
    (family,) = bundle.multiple_comparisons.families
    assert family.aspect == bundle.aspect
    assert not [comparison for comparison in family.comparisons if comparison.reading == "trial"]
    (compared,) = [comparison for comparison in family.comparisons if comparison.name == "accuracy"]
    assert family.family_size == 1 and compared.verdict == "not_separated"
    assert compared.delta == pytest.approx(-0.05) and compared.p_raw is not None
    assert compared.p_adjusted == pytest.approx(compared.p_raw)
    (trial,) = [contrast for contrast in bundle.floor_contrasts if contrast.reading == "trial"]
    assert (trial.control.variant_key, trial.contrast.variant_key, trial.test) == (control, candidate, "paired")
    rate = aspect_pass_rate(bundle, control, candidate)
    assert rate is not None and rate.samples is not None and rate.interval is not None


async def test_a_question_asked_after_the_first_result_compares_its_pass_rate_as_one_asked_in_time() -> None:
    """Disclosed, never enforced (owner, 2026-10-21): the pass rate is a hypothesis of the question whenever it was
    asked, so an aspect asked after its readings reads the same family, the pass rate in it once, and says when."""
    late, _, _ = await _shape(5, asked_at="2099-01-01T00:00:00+00:00")
    early, _, _ = await _shape(5)
    (after,) = late.multiple_comparisons.families
    (asked,) = early.multiple_comparisons.families
    assert after.aspect == late.aspect and asked.aspect == early.aspect
    # An eval of one label: the pass rate's hypothesis is read once, as the label's accuracy, either way.
    assert [comparison.name for comparison in after.comparisons].count("accuracy") == 1
    assert [comparison.name for comparison in asked.comparisons].count("accuracy") == 1
    assert not [
        comparison for family in (after, asked) for comparison in family.comparisons if comparison.reading == "trial"
    ]
    assert after.family_size == asked.family_size
    assert late.floor_contrasts == early.floor_contrasts, "the floors read the same values either way"
    said = {late.criterion: late.set_at for late in late.reading_scope.late_criteria}
    assert said["aspect"] == said["margin"] == "2099-01-01T00:00:00+00:00"
    assert early.reading_scope.late_criteria == []


async def test_the_aspect_pass_rate_is_read_at_the_level_it_is_asked_for() -> None:
    """A campaign's readings call it at their Holm step's level; the floors at the nominal one."""
    bundle, control, candidate = await _shape(5)
    nominal = aspect_pass_rate(bundle, control, candidate)
    stricter = aspect_pass_rate(bundle, control, candidate, confidence=0.99)
    assert nominal is not None and stricter is not None
    assert (nominal.confidence, stricter.confidence) == (INTERVAL_LEVEL, 0.99)
    assert nominal.interval is not None and stricter.interval is not None
    assert stricter.interval[0] < nominal.interval[0] and stricter.interval[1] > nominal.interval[1]


@pytest.mark.parametrize("confidence", [INTERVAL_LEVEL, 0.99])
async def test_the_aspect_pass_rate_is_the_floor_readings_pass_rate(confidence: float) -> None:
    """One rate under two doors: what ``aspect_pass_rate`` reads alone is the overall rate the floor readings carry
    (``FloorReadings.pass_rate``, which a campaign's readings take from the readings they hold), at every level, and
    neither is read for an arm off the scoreboard (#1053)."""
    bundle, control, candidate = await _shape(5)
    readings = floor_readings(bundle, control, candidate, confidence=confidence)
    assert len(readings.rates) > 1, "the control: the readings carry more rates than the pass rate"
    assert aspect_pass_rate(bundle, control, candidate, confidence=confidence) == readings.pass_rate()
    assert floor_readings(bundle, control, "no-such-arm").pass_rate() is None


# =============================================================================
# A bundle from before aspects is refused by name, never half-read
# =============================================================================

#: A bundle the engine stored at shape 54: before a bundle read one aspect, it holds the campaign's ``declared_design``.
_STORED_AT_54 = Path(__file__).parent / "fixtures" / "stored_bundles" / "bundle_shape_54.json"


def test_an_analysis_over_a_bundle_from_before_aspects_is_refused_with_its_remedy() -> None:
    """Until shape 59 the pre-55 bundle read as a bundle whose rate clause could never settle switch; now its
    declaration is one this build cannot read, so the analysis holding it is refused, saying what to do."""
    stored = json.loads(_STORED_AT_54.read_text(encoding="utf-8"))
    assert stored["schema_version"] == 54 and "declared_design" in stored
    analysis = make_analysis(aspects=[analysed_aspect().model_copy(update={"bundle": stored})])
    with pytest.raises(RefusedInput, match="shape 54, from before a bundle read one aspect") as refused:
        analysis_campaign_bundle(analysis)
    assert "analysis_generate" in refused.value.remedy


# =============================================================================
# Asking a question is one definition everywhere
# =============================================================================


async def test_a_question_naming_no_axis_of_this_aspect_is_not_asked_of_it_and_says_so() -> None:
    bundle, _, _ = await _shape(5)
    assert bundle.declared is not None and asks_a_question(bundle.declared)
    unasked = bundle.declared.model_copy(
        update={"design": bundle.declared.design.model_copy(update={"merit_axes": None})}
    )
    assert not asks_a_question(unasked) and question_axes(unasked) is None
    decided = (
        "This campaign asks no question of this aspect, so its pass rate decides it. Every other reading is a lead."
    )
    on_the_pass = what_decides(unasked, rated=True, first_result_at=None)
    assert unasked_disclosure(unasked, on_the_pass) == (
        f"{decided} The campaign's question names no axis this aspect measures."
    )
    assert unasked_disclosure(unasked.model_copy(update={"question": ""}), on_the_pass) == decided
    # With no pass rate nothing decides it, and a quick comparison is decided on every reading: neither is said of either.
    on_nothing = what_decides(unasked, rated=False, first_result_at=None)
    assert "so nothing here is decided: every reading is a lead." in (unasked_disclosure(unasked, on_nothing) or "")
    assert (unasked_disclosure(unasked, None) or "").startswith(
        "This comparison asks no question, so every reading decides"
    )
