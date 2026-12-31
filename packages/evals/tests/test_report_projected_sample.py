"""An unclear floor states the cases that would show it holds, computed, so a memo has no need to guess at them.

Discodon's character campaign (2026-10-17, 12 cases × 3) left its 10-point no-worse clause unsettled, and its memo's
next step proposed "Expanding the case suite to 30 cases … would formally settle question q1 for roughly $0.40" (#846).
That clause reads back as a floor. Code projects the independent cases at which four runs in five would show an unclear
floor holds, with no true difference and with the difference as observed, each with its cost. A rate's count is the one
size every reading of a pass rate has (``separation.reading_cases_to_settle``, whose promise ``test_rerun_size.py``
simulates), at the level the floor is held at, so the page, the settle keys and the planned step say one number. The
issue's "about 107" scaled the contrasts table's t interval, which never reads a floor, and is deliberately not what
code computes. At the nominal 95% a floor is read at, uncorrected, the character-shaped fixture below needs 204 cases
with no true difference and 383 as observed.

Reading the floor's interval again over the run's own cases repeated gives 72 and 197: cases with no luck of their own,
where a rerun of that many shows the floor holds only about half the time or less. That count is still computed, for
one reader: a campaign fingerprint of version 3, which digests the readings as they were stored. A floor broken or held
projects nothing, and a count is always more than the run had. The writer's prompt says it states no sample size or
cost of its own; the page prints its words as written.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import replace
from typing import Any

from threetears.evals import Answer, Eval, Result
from threetears.evals.analysis import AnalysisContextBundle, Report, assemble_context_bundle, build_code_only_report
from threetears.evals.analysis.campaigns import get_campaign
from threetears.evals.analysis.report.serialize_md import report_markdown
from threetears.evals.analysis.bundle.schema import ArmScoreboard, MultipleComparisons
from threetears.evals.analysis.report import DisclosureBlock, TableBlock
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis import separation
from threetears.evals.analysis.separation import POWER, reading_cases_to_settle
from threetears.evals.analysis.floors import (
    CasesNeeded,
    FloorReadings,
    FloorVerdict,
    RateReading,
    SampleProjection,
    floor_projection,
    floors_projection,
    project_rate,
    project_rate_by_repeats,
    project_sample,
    rate_projections,
    read_floor,
)
from threetears.evals.analysis.report.projection_words import projected_cell, projection_note
from threetears.evals.analysis import stats
from threetears.evals.kernel.numbers import format_number
from threetears.evals.analysis.significance import look_parts, looks_confidence
from threetears.evals.analysis.stats import (
    INTERVAL_LEVEL,
    PROJECTION_ORDERS,
    UNPAIRED_PROJECTION_CAP,
    bounded_cases_to_clear,
    bounded_difference_interval,
    cases_to_clear,
)
from threetears.evals.analysis.style import lint_prose
from packages.evals.tests.style_support import lint_page
from threetears.evals.kernel.declaration import CostLower, DecisionClause, Floor, RateDrop
import pytest

from packages.evals.tests.aspect_support import redeclared
from packages.evals.tests.g2_support import G2_QUESTION
from packages.evals.tests.off_loop import off_loop

#: The character campaign's floor: one 10-point no-worse clause on the pass rate.
RULE: tuple[DecisionClause, ...] = (RateDrop(max_points=10),)

#: The arms by the names a page gives them.
ARMS = {"control": "production", "candidate": "candidate"}

#: What one more case cost over every arm in the character campaign, as its headline said.
PER_CASE = 0.02557

#: The character campaign's shape: 12 paired cases × 3 repeats, production passing 30 of 36 and the candidate 29, each
#: case's passes out of three. The paired differences spread as the campaign's did: its t interval at the family's
#: 97.5% reaches 31 points past the drop of 2.78, where the issue read 29.8 off the contrasts table.
CONTROL_PASSES = [2, 3, 2, 3, 1, 3, 2, 3, 2, 3, 3, 3]
CANDIDATE_PASSES = [3, 2, 3, 2, 3, 1, 3, 2, 3, 2, 3, 2]
CONTROL = tuple(passes / 3 for passes in CONTROL_PASSES)
CANDIDATE = tuple(passes / 3 for passes in CANDIDATE_PASSES)

#: A family of two rates (the pass rate and the label check), so each interval is at 97.5%.
LEVEL = 0.975

#: The bounded interval at that level: -39.0 to 38.9 points.
BOUNDED = bounded_difference_interval(CONTROL, CANDIDATE, paired=True, value_range=(0.0, 1.0), confidence=LEVEL)

#: What the page projects for the character campaign: the cases at which four runs in five show its floor holds at the
#: nominal level, uncorrected, with no true difference and as observed.
NOMINAL = (204, 383)

CHARACTER = FloorReadings(
    rates=(
        RateReading("the pass rate", 30, 36, 29, 36, interval=BOUNDED, samples=(CONTROL, CANDIDATE), confidence=LEVEL),
    ),
    control_cases=12,
    candidate_cases=12,
)


def _read(clauses: Sequence[DecisionClause], readings: FloorReadings) -> list[FloorVerdict]:
    """Each clause read as a floor on ``readings``, the arms by the page's names."""
    return [read_floor(Floor(aspect="character", clause=clause), readings, **ARMS) for clause in clauses]


def _verdict_line(report: Report) -> str:
    """The page's verdict line."""
    (verdict,) = [b for b in report.blocks if isinstance(b, DisclosureBlock) and b.source == "verdict"]
    return verdict.text


def _projection_table(report: Report) -> TableBlock | None:
    """The Decision section's ``To show the floors hold`` table, or None where the page projects nothing."""
    tables = [b for b in report.blocks if isinstance(b, TableBlock) and b.name == "projection"]
    return tables[0] if tables else None


def _priced(bundle_cases: int, per_case: float) -> AnalysisContextBundle:
    """A bundle carrying only a scoreboard, two arms over ``bundle_cases`` cases × 3 costing ``per_case`` over both."""
    boards = [
        ArmScoreboard(
            variant_key=key,
            ran=3 * bundle_cases,
            usable=3 * bundle_cases,
            passed=3 * bundle_cases,
            cases=bundle_cases,
            usable_cases=bundle_cases,
            test_cost_usd=per_case * bundle_cases / 2,
        )
        for key in ("production", "candidate")
    ]
    return AnalysisContextBundle.model_construct(
        scoreboard=boards, cell_measures=[], run_summaries=[], multiple_comparisons=MultipleComparisons()
    )


# =============================================================================
# 1. The projection: the bounded interval computed again at each count, over cases, never trials
# =============================================================================


def test_a_t_interval_scales_as_one_over_root_n_over_independent_cases() -> None:
    """12 × (29.8 / 10)² = 106.56: 107 cases bring a 29.8-point t half-width within 10, the issue's figure."""
    assert cases_to_clear(29.8, 12, 10.0) == 107
    assert cases_to_clear(29.8, 12, 0.0) is None
    with pytest.raises(ValueError):
        cases_to_clear(29.8, 0, 10.0)


def test_a_room_that_is_a_sliver_of_the_half_width_reads_past_the_cap_never_an_overflow() -> None:
    """#1671: the count is ``n · (half_width / room)²``, and past a ratio of about 1e154 its square raised a bare
    ``OverflowError``. No count past the cap is a plan, so every one reads ``cap + 1``, as the bounded search does."""
    cap = stats.PROJECTION_CASE_CAP
    assert cases_to_clear(1.0, 12, 1e-200) == cap + 1
    assert cases_to_clear(1e300, 1, 1e-300) == cap + 1  # the ratio itself is infinite
    assert cases_to_clear(1.0, 100, 0.0999) == cap + 1  # 10,021 cases: past the cap with no overflow near
    assert cases_to_clear(1.0, 100, 0.1) == cap  # the cap itself is still a count
    assert cases_to_clear(1.0, 12, 1e-200, cap=500) == 501
    assert cases_to_clear(0.0, 12, 1e-300) == 1  # an interval of no width is within any room
    with pytest.raises(ValueError, match="numbers"):
        cases_to_clear(float("nan"), 12, 1.0)


def test_a_cost_floor_a_sliver_from_cleared_says_more_than_the_cap() -> None:
    """The one caller: a cost floor whose candidate is observed cheaper by next to nothing. As observed it needs more
    cases than any run holds, and the cell says so in the words every count past the cap is said in."""
    projection = project_sample(half_width=0.02, cases=12, margin=0.0, observed=-1e-170)
    assert projection.if_none == CasesNeeded("never")
    assert projection.if_observed == CasesNeeded("beyond", stats.PROJECTION_CASE_CAP)
    said = projected_cell(projection, projection.if_observed, forms=PageForms.off_page())
    assert said == f"more than {format_number(stats.PROJECTION_CASE_CAP)} cases"


def test_the_bounded_projection_is_the_fewest_cases_whose_interval_clears() -> None:
    """With no true difference the interval may reach the whole 10-point margin below its estimate; as observed, the
    margin less the 2.78-point drop. The count is the fewest repeated cases at which it does: searched no further than
    one case fewer, it is not reached. Scaling the 12-case bounded interval instead would have said 158 and 302, and
    the order the cases are listed in changes nothing."""
    margins = {"none": 0.10, "observed": 0.10 - 1 / 36}
    found = {
        side: bounded_cases_to_clear(
            CONTROL, CANDIDATE, paired=True, value_range=(0.0, 1.0), confidence=LEVEL, room=room
        )
        for side, room in margins.items()
    }
    assert found == {"none": 121, "observed": 223}
    for side, room in margins.items():
        cases = found[side]
        assert cases is not None
        short = bounded_cases_to_clear(
            CONTROL, CANDIDATE, paired=True, value_range=(0.0, 1.0), confidence=LEVEL, room=room, cap=cases - 1
        )
        assert short == cases, f"{side}: {cases - 1} cases do not clear"
    shuffled = (CONTROL[::-1], CANDIDATE[::-1])
    assert bounded_cases_to_clear(*shuffled, paired=True, value_range=(0.0, 1.0), confidence=LEVEL, room=0.10) == 121
    assert BOUNDED is not None
    reach = 100 * (-1 / 36 - BOUNDED[0])
    assert (cases_to_clear(reach, 12, 10.0), cases_to_clear(reach, 12, 10.0 - 100 / 36)) == (158, 302)


def test_at_the_nominal_level_a_floor_needs_fewer_cases_than_the_family_s_level_would() -> None:
    """A floor reads its interval at 95%, uncorrected: the counts the page states, fewer than at the family's 97.5%."""
    nominal = project_rate(replace(CHARACTER.rates[0], confidence=INTERVAL_LEVEL), cases=12, margin=10.0)
    family = project_rate(CHARACTER.rates[0], cases=12, margin=10.0)
    assert nominal is not None and family is not None
    assert (nominal.if_none.cases, nominal.if_observed.cases) == NOMINAL
    assert (family.if_none.cases, family.if_observed.cases) == (238, 447)


def test_a_rate_is_projected_at_the_one_size_every_reading_of_it_has() -> None:
    """The size rule itself, on the spread of one case's change, at the level the rate is held at, in four reruns of
    five; and under a plan of looks at the tighter level that holds it there."""
    spread = CHARACTER.rates[0].case_spread()
    assert spread == pytest.approx(41.337, abs=1e-3)
    for looks, level in ((None, LEVEL), (2, 1 - (1 - LEVEL) / 2)):
        projection = project_rate(replace(CHARACTER.rates[0], looks=looks), cases=12, margin=10.0)
        assert projection is not None
        for need, change in ((projection.if_none, 0.0), (projection.if_observed, -100 / 36)):
            size = reading_cases_to_settle(spread, change, -10.0, level, sided=2, power=POWER)
            assert need == CasesNeeded("more", size), (looks, change)


def test_a_floor_whose_every_case_reads_alike_states_the_fewest_cases_that_could_show_it_holds() -> None:
    """Twelve cases every one of which passes on both arms say nothing of how far new ones will vary, so no share of
    reruns is promised: the count is the fewest the strict test could show it on, printed as "at least", and one case
    fewer of the same leaves the interval short of the margin."""
    alike = replace(
        CHARACTER,
        rates=(
            replace(
                CHARACTER.rates[0],
                control_passed=36,
                candidate_passed=36,
                interval=bounded_difference_interval(
                    [1.0] * 12, [1.0] * 12, paired=True, value_range=(0.0, 1.0), confidence=INTERVAL_LEVEL
                ),
                samples=((1.0,) * 12, (1.0,) * 12),
                confidence=INTERVAL_LEVEL,
            ),
        ),
    )
    projection = floors_projection(_read(RULE, alike), per_case_usd=PER_CASE)
    assert projection is not None and projection.if_none == projection.if_observed == CasesNeeded("more", 41, True)
    assert projected_cell(projection, projection.if_none, forms=PageForms.off_page()) == "at least 41 cases, $1.05"
    note = projection_note([projection], run_cases=12, forms=PageForms.off_page())
    assert (
        'An "at least" means every case here read alike: that many settle it if new ones do too, and one that reads '
        "apart takes more." in note
    )
    assert lint_prose(note) == []
    for cases, held in ((40, False), (41, True)):
        interval = bounded_difference_interval(
            [1.0] * cases, [1.0] * cases, paired=True, value_range=(0.0, 1.0), confidence=INTERVAL_LEVEL
        )
        assert interval is not None and (interval[0] > -0.10) is held, cases


def test_a_character_shaped_floor_projects_its_cases_with_their_cost() -> None:
    """238 cases at $0.02557 a case are $6.09; 447 are $11.43."""
    (verdict,) = _read(RULE, CHARACTER)
    assert verdict.outcome == "unclear"
    projection = floor_projection(verdict, per_case_usd=PER_CASE)
    assert projection == SampleProjection(
        cases=12, if_none=CasesNeeded("more", 238), if_observed=CasesNeeded("more", 447), per_case_usd=PER_CASE
    )
    assert floors_projection([verdict], per_case_usd=PER_CASE) == projection
    assert projected_cell(projection, projection.if_none, forms=PageForms.off_page()) == "238 cases, $6.09"
    assert projected_cell(projection, projection.if_observed, forms=PageForms.off_page()) == "447 cases, $11.43"


def test_the_note_says_each_count_is_about_and_more_than_the_run_used() -> None:
    projection = floors_projection(_read(RULE, CHARACTER), per_case_usd=PER_CASE)
    assert projection is not None
    note = projection_note([projection], run_cases=12, forms=PageForms.off_page())
    assert note == (
        "Each count is about: four runs in five of that many cases in all show it, if new cases vary as these did and "
        "lose no trial. Where a floor reads several rates still open, it is the count for the one that needs most. "
        "Repeats of a case narrow an interval far less than new cases. This run used 12 cases; showing the floors "
        "hold needs about 238 to 447, more than it ran."
    )
    assert lint_prose(note) == []


def test_a_drop_past_the_margin_says_no_number_of_cases_shows_it_within() -> None:
    """The candidate passing one trial in three where production passes all: a 66.7-point drop, past 10 on any count."""
    rate = RateReading(
        "the pass rate", 36, 36, 12, 36, samples=((1.0,) * 12, (1 / 3,) * 6 + (1 / 3,) * 6), confidence=LEVEL
    )
    projection = project_rate(rate, cases=12, margin=10.0)
    assert projection is not None and projection.if_observed == CasesNeeded("never")
    assert projection.if_none.kind == "more" and projection.if_none.cases > 12
    assert projected_cell(projection, projection.if_observed, forms=PageForms.off_page()) == "none would"


def test_a_floor_kept_open_by_lost_trials_says_so_never_fewer_cases_than_the_run() -> None:
    """Sixty cases a side, every usable trial passing, the candidate losing 30 of its 180 trials: the interval keeps the
    drop within 8 points, but had every lost trial failed the drop would be 16.7. More cases are not what is missing,
    and no count says fewer cases than the run had (the defect: "about 5 … 7 if as observed" after 12 had run)."""
    readings = FloorReadings(
        rates=(
            RateReading(
                "the pass rate",
                180,
                180,
                150,
                150,
                0,
                30,
                interval=bounded_difference_interval(
                    [1.0] * 60, [1.0] * 60, paired=True, value_range=(0.0, 1.0), confidence=LEVEL
                ),
                samples=((1.0,) * 60, (1.0,) * 60),
                confidence=LEVEL,
            ),
        ),
        control_cases=60,
        candidate_cases=60,
    )
    (verdict,) = _read(RULE, readings)
    assert verdict.outcome == "unclear"
    projection = floors_projection([verdict])
    assert projection is not None
    assert (projection.if_none, projection.if_observed) == (CasesNeeded("enough", 60), CasesNeeded("lost"))
    assert projected_cell(projection, projection.if_none, forms=PageForms.off_page()) == "this run's 60 cases"
    assert projected_cell(projection, projection.if_observed, forms=PageForms.off_page()) == "re-run the lost trials"
    # A count is always past the run's own: a search that clears below it reads as more than the run, at the floor.
    assert project_sample(half_width=4.0, cases=12, margin=10.0, observed=8.0).if_observed == CasesNeeded("more", 92)
    assert project_sample(half_width=1.0, cases=3, margin=10.0, observed=0.0).if_none == CasesNeeded("more", 5)


def test_the_projection_counts_cases_and_reads_their_shares_not_their_trial_counts() -> None:
    """What this proves, and no more: the projection reads each case's share and how many cases there are. Three times
    the trials at the same shares (90 of 108 to 87) is the same projection, since no trial count enters it. Repeats do
    narrow an interval, by making each case's share less noisy: a sample whose shares sit nearer each other, as more
    repeats of the same cases would leave them, needs fewer cases. New cases narrow it far more."""
    tripled = replace(
        CHARACTER,
        rates=(replace(CHARACTER.rates[0], control_passed=90, control_n=108, candidate_passed=87, candidate_n=108),),
    )
    once = floors_projection(_read(RULE, CHARACTER))
    thrice = floors_projection(_read(RULE, tripled))
    assert once is not None and thrice == once
    # Each case's share pulled a third of the way toward the arm's mean: the noise more repeats take out.
    steadier = tuple(tuple(share + (sum(arm) / 12 - share) / 3 for share in arm) for arm in (CONTROL, CANDIDATE))
    calmer = project_rate(replace(CHARACTER.rates[0], samples=(steadier[0], steadier[1])), cases=12, margin=10.0)
    assert calmer is not None and calmer.if_none.cases < once.if_none.cases


# =============================================================================
# 2. A floor broken or held projects nothing
# =============================================================================


def test_a_held_floor_renders_no_projection() -> None:
    held = replace(CHARACTER, rates=(replace(CHARACTER.rates[0], interval=(-0.06, 0.05)),))
    (verdict,) = _read(RULE, held)
    assert verdict.outcome == "held"
    assert floor_projection(verdict, per_case_usd=PER_CASE) is None
    assert floors_projection([verdict], per_case_usd=PER_CASE) is None


def test_a_broken_cost_floor_projects_nothing_and_its_open_rate_floor_still_does() -> None:
    """A cost shown higher on its whole interval has broken the cost floor: more cases would not show it held. The
    rate floor beside it is unclear on its own, so its cases are still projected; floors are read one by one, never
    as a rule."""
    floors = (RateDrop(max_points=10), CostLower())
    costly = replace(
        CHARACTER, control_cost=0.003, candidate_cost=0.004, cost_interval=(0.0005, 0.0015), cost_compared=True
    )
    rate, cost = _read(floors, costly)
    assert (rate.outcome, cost.outcome) == ("unclear", "broken")
    assert floor_projection(cost, per_case_usd=PER_CASE) is None
    assert floors_projection([rate, cost], per_case_usd=PER_CASE) == floor_projection(rate, per_case_usd=PER_CASE)


def test_an_open_cost_floor_beside_an_open_rate_floor_needs_the_most_either_needs() -> None:
    """Cost has no margin: arms that do not differ are never shown cheaper, so the no-difference count is none.

    The cost interval is −1.5 to 0.5 cents around −0.5: a t half-width of 1 over 12 cases fits in half a cent at
    12 × (1 / 0.5)² = 48, which half of reruns would show, and four in five need 92 (room for the difference's own luck
    beside the half-width). That is fewer than the rate's 447, so both need 447 as observed and none with no difference.
    The note reads the arm's projection over its floors, not each floor's, so it never mixes the cost's 92 into its
    range.
    """
    floors = (RateDrop(max_points=10), CostLower())
    cheaper = replace(
        CHARACTER, control_cost=0.02, candidate_cost=0.015, cost_interval=(-0.015, 0.005), cost_compared=True
    )
    verdicts = _read(floors, cheaper)
    assert [verdict.outcome for verdict in verdicts] == ["unclear", "unclear"]
    cost = floor_projection(verdicts[1])
    assert cost is not None and (cost.if_none, cost.if_observed) == (CasesNeeded("never"), CasesNeeded("more", 92))
    projection = floors_projection(verdicts)
    assert projection is not None
    assert (projection.if_none, projection.if_observed) == (CasesNeeded("never"), CasesNeeded("more", 447))
    note = projection_note([projection], run_cases=12, cost_clause=True, forms=PageForms.off_page())
    assert "A cost floor has no margin, so arms that do not differ are never shown cheaper" in note
    assert note.endswith("This run used 12 cases; showing the floors hold needs about 447, more than it ran.")


def test_a_rate_with_nothing_to_project_from_projects_nothing() -> None:
    bare = replace(CHARACTER, rates=(replace(CHARACTER.rates[0], samples=None),))
    (verdict,) = _read(RULE, bare)
    assert verdict.outcome == "unclear"
    assert floors_projection([verdict], per_case_usd=PER_CASE) is None


def test_a_floor_s_count_is_joined_from_exactly_the_rate_projections_that_name_its_deciding_rate() -> None:
    """One source for a floor's count and the rate deciding it: each unclear rate's projection, joined. Where one
    unclear rate has nothing to project from, the floor has no count and no rate is named for it."""
    check = replace(CHARACTER.rates[0], name="the check's rate", measure="goal_state:reply.ok")
    (verdict,) = _read(RULE, replace(CHARACTER, rates=(CHARACTER.rates[0], check)))
    found = rate_projections(verdict, per_case_usd=PER_CASE)
    assert found is not None and [read.rate.measure for read, _ in found] == [None, "goal_state:reply.ok"]
    joined = found[0][1].joined(found[1][1])
    assert floor_projection(verdict, per_case_usd=PER_CASE) == joined
    bare = replace(check, samples=None)
    (open_rate,) = _read(RULE, replace(CHARACTER, rates=(CHARACTER.rates[0], bare)))
    assert [read.outcome for read in open_rate.rates] == ["unclear", "unclear"]
    assert rate_projections(open_rate, per_case_usd=PER_CASE) is None
    assert floor_projection(open_rate, per_case_usd=PER_CASE) is None


# =============================================================================
# 3. On the page, from the per-case values the bundle carries
# =============================================================================


def _by_case(passes: Sequence[int], cost: float) -> Callable[[Mapping[str, Any]], Coroutine[Any, Any, Answer]]:
    """A runner answering case ``i`` right on its first ``passes[i]`` repeats and wrong after, each at ``cost``."""
    calls: Counter[str] = Counter()

    async def run(case: Mapping[str, Any]) -> Answer:
        calls[case["text"]] += 1
        right = calls[case["text"]] <= passes[int(case["text"].rsplit(" ", 1)[1])]
        return Answer(
            case["label"] if right else "skipped", model="m", input_tokens=100, output_tokens=10, cost_usd=cost
        )

    return run


async def _ruled(
    k: int = 3,
    *,
    control: Sequence[int] = CONTROL_PASSES,
    candidate: Sequence[int] = CANDIDATE_PASSES,
    third: bool = False,
) -> tuple[Result, AnalysisContextBundle]:
    """The cases × ``k`` repeats, each arm passing the same share of each case's repeats at any ``k``, with the
    question and its floor declared before the bundle is assembled, so its family carries what the floor reads;
    ``third`` adds a second candidate passing as the first does."""
    cases = [{"text": f"queue request {index}", "label": "queued"} for index in range(len(control))]
    scale = k // 3
    arms = {
        "production": _by_case([passes * scale for passes in control], 0.0031),
        "candidate": _by_case([passes * scale for passes in candidate], 0.0021),
    }
    if third:
        arms["other candidate"] = _by_case([passes * scale for passes in candidate], 0.0022)
    comparison = await Eval(cases, arms, ["label"], k=k, name="character").run(store=":memory:")
    storage = comparison.host.storage
    campaign = off_loop(get_campaign, storage, comparison.campaign_id, comparison.scope_id)
    campaign = redeclared(
        campaign,
        question=G2_QUESTION,
        asked_at="2000-01-01T00:00:00+00:00",
        design={"merit_axes": []},
        margin=10.0,
        floors=RULE,
    )
    bundle = off_loop(assemble_context_bundle, campaign, storage=storage, profile=comparison.host.profile)
    return comparison, bundle


def _page(bundle: AnalysisContextBundle) -> Report:
    return build_code_only_report(bundle, assembled_at="2026-10-17T12:00:00+00:00", campaign_name="character")


async def test_the_bundle_carries_what_the_bounded_interval_read() -> None:
    _, bundle = await _ruled()
    (family,) = bundle.multiple_comparisons.families
    # An eval of one label: its pass rate is the label's accuracy case for case, so the family reads it once, alone, and
    # a margin reads its bounded interval at a first look's level, with none planned.
    assert not [comparison for comparison in family.comparisons if comparison.reading == "trial"]
    (passed,) = [comparison for comparison in family.comparisons if comparison.name == "accuracy"]
    level = looks_confidence(INTERVAL_LEVEL, look_parts(None, 1))
    assert passed.case_values is not None and family.bounded_level == level == 0.975
    control, contrast = passed.case_values
    assert sorted(control) == sorted(CONTROL) and sorted(contrast) == sorted(CANDIDATE)
    again = bounded_difference_interval(control, contrast, paired=True, value_range=(0.0, 1.0), confidence=level)
    assert again == passed.bounded_interval


async def test_an_unclear_page_tables_the_cases_holding_needs_with_their_cost_at_the_nominal_level() -> None:
    """The page reads the floor at the nominal 95%, so its counts are the uncorrected interval's: fewer than the 238 and
    447 the family's 97.5% would need."""
    _, bundle = await _ruled()
    report = _page(bundle)
    assert "Showing the floors hold" not in _verdict_line(report), "no floor decides the verdict line"
    table = _projection_table(report)
    assert table is not None and table.title == "To show the floors hold"
    (row,) = table.values()
    assert row["floor"] == "no pass rate drops by more than 10 points"
    assert str(row["none"]).startswith(f"{NOMINAL[0]} cases, $") and str(row["observed"]).startswith(
        f"{NOMINAL[1]} cases, $"
    )
    (note,) = [
        b.text
        for b in report.blocks
        if isinstance(b, DisclosureBlock) and b.section == "decision" and "count is about" in b.text
    ]
    assert note.endswith(
        f"This run used 12 cases; showing the floors hold needs about {NOMINAL[0]} to {NOMINAL[1]}, more than it ran."
    )
    assert lint_page(report_markdown(report), question=G2_QUESTION) == []


async def test_tripling_k_at_the_same_shares_leaves_the_projection_unchanged_on_the_page() -> None:
    """The same twelve cases at k = 9, each passing the same share of its repeats. What this proves: the page reads
    each case's share and the number of cases, never the trial count. Repeats that changed the shares would move it."""
    tables = []
    for k in (3, 9):
        _, bundle = await _ruled(k=k)
        table = _projection_table(_page(bundle))
        assert table is not None
        tables.append([str(row[key]).split(" cases")[0] for row in table.values() for key in ("none", "observed")])
    assert tables[0] == tables[1] == [str(count) for count in NOMINAL]


async def test_a_broken_page_tables_no_projection() -> None:
    """Twenty cases a side, the candidate failing half outright: the drop's whole interval is past the margin."""
    _, bundle = await _ruled(control=[3] * 20, candidate=[3] * 10 + [0] * 10)
    report = _page(bundle)
    assert report_markdown(report).startswith("# ")
    assert "\n**Adopting candidate overrides the 10-point floor it breaks on " in report_markdown(report)
    assert _projection_table(report) is None
    assert "Showing the floors hold" not in report_markdown(report)


def test_a_page_s_projection_reads_no_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    """Twenty production cases against twenty-three of the candidate's, alike in pass rate, over cases of their own: the
    count is the size rule's, from the control's own rate, and no interval is read again to reach it, which is what
    kept a page of such rows from taking half a minute."""
    monkeypatch.setattr(stats, "bounded_difference_interval", _unread)
    control = tuple(float(index % 5 < 3) for index in range(20))
    candidate = tuple(float(index % 23 < 13) for index in range(23))
    rate = RateReading("the pass rate", 12, 20, 13, 23, samples=(control, candidate), paired=False, confidence=0.975)

    projection = project_rate(rate, cases=20, margin=10.0)

    separation_size = separation.reading_cases_to_settle(None, 0.0, -10.0, 0.975, sided=2, power=POWER, rate=60.0)
    assert projection is not None and projection.if_none == CasesNeeded("more", separation_size)
    assert projection.if_observed.cases > projection.if_none.cases, "the candidate read 3.5 points lower"


def _unread(*_: object, **__: object) -> tuple[float, float] | None:
    raise AssertionError("a projection reads no interval again")


def test_an_unpaired_rate_s_repeated_cases_are_read_no_further_than_their_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """The count an older fingerprint digests, of a rate whose arms nothing pairs: no count under the unpaired cap shows
    twenty cases against twenty-three within ten points, so it stops at 500, and never reads an interval over more."""
    read_over: list[int] = []

    def counted(a: Sequence[float], b: Sequence[float], **kwargs: Any) -> tuple[float, float] | None:
        read_over.append(max(len(a), len(b)))
        return bounded_difference_interval(a, b, **kwargs)

    monkeypatch.setattr(stats, "bounded_difference_interval", counted)
    # Values no other test reads, so no interval is a cached one.
    control = tuple(float(index % 5 < 3) for index in range(20))
    candidate = tuple(float(index % 23 < 13) for index in range(23))
    rate = RateReading("the pass rate", 12, 20, 13, 23, samples=(control, candidate), paired=False, confidence=0.975)

    projection = project_rate_by_repeats(rate, cases=20, margin=10.0)

    assert projection is not None and projection.if_none == CasesNeeded("beyond", UNPAIRED_PROJECTION_CAP)
    assert read_over and max(read_over) <= UNPAIRED_PROJECTION_CAP
    assert len(read_over) <= 2 * PROJECTION_ORDERS * 10, "two searches, each a few doublings up to the cap"
    assert f"more than {UNPAIRED_PROJECTION_CAP}" in projected_cell(
        projection, projection.if_none, forms=PageForms.off_page()
    )


def test_an_unpaired_rate_s_repeated_cases_over_more_than_the_cap_are_read_past_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same count over six hundred production cases against six hundred and ten of the candidate's: the unpaired cap
    is four times the cases observed where that is more than 500, so the search starts at the run and never answers
    fewer cases than it read."""
    read_over: list[int] = []

    def counted(a: Sequence[float], b: Sequence[float], **kwargs: Any) -> tuple[float, float] | None:
        read_over.append(max(len(a), len(b)))
        return bounded_difference_interval(a, b, **kwargs)

    monkeypatch.setattr(stats, "bounded_difference_interval", counted)
    control = tuple(float(index % 10 < 7) for index in range(600))
    candidate = tuple(float(index % 61 < 42) for index in range(610))
    rate = RateReading(
        "the pass rate", 420, 600, 420, 610, samples=(control, candidate), paired=False, confidence=0.975
    )

    projection = project_rate_by_repeats(rate, cases=600, margin=2.0)

    assert projection is not None
    cap = 4 * 610
    assert read_over and min(read_over) >= 610 and max(read_over) <= cap
    need = projection.if_none
    assert (need.kind == "more" and 610 < need.cases <= cap) or need == CasesNeeded("beyond", cap), need
    if need.kind == "beyond":
        assert projected_cell(projection, need, forms=PageForms.off_page()) == f"more than {format_number(cap)} cases"


def test_a_note_over_a_count_past_another_row_s_cap_never_reads_a_range_ending_below_its_start() -> None:
    """One row counted at 1,500 and 2,000 cases, another stopped at its 500-case cap: the note gives the counts' range
    and says the cap apart, never "about 1500 to more than 500"."""
    counted = SampleProjection(cases=20, if_none=CasesNeeded("more", 2000), if_observed=CasesNeeded("more", 1500))
    stopped = SampleProjection(cases=20, if_none=CasesNeeded("beyond", 500), if_observed=CasesNeeded("never"))

    note = projection_note([counted, stopped], run_cases=20, forms=PageForms.off_page())

    assert "to more than 500" not in note
    assert "showing the floors hold needs about 1500 to 2000, or more than 500 where a search stopped there" in note
    wider = SampleProjection(cases=20, if_none=CasesNeeded("beyond", 10_000), if_observed=CasesNeeded("more", 300))
    said = f"needs about 300 to more than {format_number(10_000)}, more than it ran"
    assert said in projection_note([wider], run_cases=20, forms=PageForms.off_page())
