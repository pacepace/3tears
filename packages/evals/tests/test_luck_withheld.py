"""Luck is withheld from real uneven repeats, on a comparison and on every part of the same cost alike.

Two arms' per-case values that average too different numbers of trials would make identical arms look different too often
(``threetears.evals.analysis.luck.luck_misled``), so the figure is withheld. Every fixture here is run through the
bundle, never a field set by hand, and is read twice: with the arms' repeats uneven, where nothing states a luck, and with
as many on each side, where everything does. Contracts held here:

- **a comparison** states no luck and no range, and its cells and page one say the repeats are why;
- **the parts of a cost** state none either, nor a share of the gap, which is read by the same luck, and still state every
  change; whether the question asks about cost, and whether the campaign has a control.
"""

from __future__ import annotations

import pytest

from packages.evals.tests.no_control_support import DEAR, FIRST, no_control_bundle
from packages.evals.tests.run_facts_support import (
    ASPECT,
    CASES,
    CHECK,
    Trials,
    aspect_bundle,
    campaign_over,
    result_of,
    run_of,
)
from threetears.evals.analysis.analyst.blocks import block_render
from threetears.evals.analysis.analyst.facts import campaign_overview
from threetears.evals.analysis.analyst.snapshot import analyst_input
from threetears.evals.analysis.bundle.schema import FLOOR_COST_MEASURE, AnalysisContextBundle
from threetears.evals.analysis.comparison_luck import comparison_luck, luck_over_rigs
from threetears.evals.analysis.errors import UnstatedFigure
from threetears.evals.analysis.report.block_spec import block_look
from threetears.evals.analysis.report.build import build_code_only_report
from threetears.evals.analysis.report.doc_page.compare import compare_table
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.figure_keys import resolve
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.cost_sources import COST_SOURCE_NAMES
from threetears.evals.analysis.report.luck_words import LUCK_HEADER, LUCK_UNKNOWN, LUCK_WITHHELD, UNDECIDED_NO_LUCK
from threetears.evals.analysis.report.parts.words import NO_LUCK_FOR_ANY
from threetears.evals.analysis.report.serialize_md import report_markdown
from threetears.evals.analysis.report_input import Contrast, CostSource, ReportInput
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA
from threetears.evals.kernel.chart_query import ChartQuery
from threetears.evals.kernel.metrics import MeritAxis
from threetears.evals.kernel.report_doc import PageCompare
from threetears.evals.schema.models import RoleUsage

#: The arms: the control and the candidate.
BASE, FAST = "base", "fast"

#: The goal check's own reading, level between the arms.
CHECKED = f"goal_state:{CHECK}"

#: How many times each arm runs every case, the control's first: a third as many is past what a luck figure bears.
EVEN, UNEVEN = (3, 3), (3, 1)


def _trials(repeats: tuple[int, int], *, varied: bool = False) -> Trials:
    """The control on its own calls alone, the candidate on a tool's model and a search besides, in every case: the same
    more on each, or ``varied``, a little more on each than on the last."""
    trials = []
    for arm, times in zip((BASE, FAST), repeats, strict=True):
        run = run_of(arm)
        spent = {"candidate": 0.002, **({"inner_agent": 0.001, "external": 0.005} if arm == FAST else {})}
        trials.append(
            (
                run,
                [
                    result_of(
                        run,
                        index,
                        id=f"{run.id}-{index}-{repeat}",
                        k_iteration=repeat,
                        usage=[
                            RoleUsage(
                                role=role,
                                model="m",
                                cost_usd=cost * (1 + index / 100 if varied and arm == FAST else 1),
                                call_count=1,
                            )
                            for role, cost in spent.items()
                        ],
                    )
                    for index in range(CASES)
                    for repeat in range(1, times + 1)
                ],
            )
        )
    return trials


#: The question asks about both, so the check and the cost each decide it: what decides is called, and a cost nobody
#: asked about is a lead (owner ruling, 2026-12-24).
BOTH: tuple[MeritAxis, ...] = ("quality", "cost")


def _input(repeats: tuple[int, int], *, merit_axes: tuple[MeritAxis, ...] = BOTH, varied: bool = False) -> ReportInput:
    return analyst_input(campaign_over(_trials(repeats, varied=varied), merit_axes=merit_axes))


def _contrast(held: ReportInput, arm: str, measure: str) -> Contrast:
    (one,) = [one for one in held.every_contrast if (one.arm, one.measure) == (arm, measure)]
    return one


def _parts(held: ReportInput, arm: str) -> list[CostSource]:
    return [getattr(held.cost_sources[ASPECT][arm], source) for source in COST_SOURCE_NAMES]


def _cells(held: ReportInput, source: str, arm: str, measures: tuple[str, ...] = ()) -> list[str]:
    """What a written page's table of ``source`` says of one arm's luck, a cell per row."""
    query = ChartQuery.model_validate(
        {
            "source": source,
            "aspect": "",
            "measures": list(measures),
            "arms": [arm],
            "strata": [],
            "limit": 0,
            "transform": "none",
            "small_multiples_by": "none",
        }
    )
    table = block_render(held, block_kind="table", query=query)
    (at,) = [place for place, column in enumerate(table.columns) if column == "Luck alone would do this"]
    return [row.cells[at] for row in table.rows]


def _page_one(held: ReportInput, arm: str, measure: str) -> tuple[list[str], list[str]]:
    """The luck page one's table prints of an arm's change, and the lines under it that speak of repeats."""
    look = block_look(held, fact_arms(held))
    compare = PageCompare.model_validate({"arms": [arm], "measures": [measure]})
    table = compare_table(held, compare, look, forms=PageForms.of(held))
    assert table is not None
    return [row.luck for group in table.groups for row in group.rows], [n for n in table.notes if "repeats" in n]


@pytest.mark.parametrize("measure", [CHECKED, FLOOR_COST_MEASURE])
def test_a_comparison_over_uneven_repeats_states_no_luck_and_says_why(measure: str) -> None:
    held = _input(UNEVEN)
    contrast = _contrast(held, FAST, measure)

    assert (contrast.luck, contrast.luck_range, contrast.luck_withheld) == (None, None, "repeats")
    assert (contrast.n_cases, contrast.baseline_n_cases) == (CASES, CASES), "every case was compared"
    assert _cells(held, "contrasts", FAST, (measure,)) == [LUCK_WITHHELD["repeats"].short]
    printed, said = _page_one(held, FAST, measure)
    assert printed == [LUCK_UNKNOWN] and len(said) == 1 and "No luck figure for " in said[0]


@pytest.mark.parametrize("measure", [CHECKED, FLOOR_COST_MEASURE])
def test_a_comparison_over_even_repeats_states_its_luck(measure: str) -> None:
    held = _input(EVEN, varied=True)
    contrast = _contrast(held, FAST, measure)

    assert contrast.luck is not None
    assert contrast.luck == 1.0 if measure == CHECKED else contrast.luck < SIGNIFICANCE_ALPHA
    assert contrast.luck_withheld is None
    (cell,) = _cells(held, "contrasts", FAST, (measure,))
    printed, said = _page_one(held, FAST, measure)
    # Read among several comparisons, half the time and more is said as often.
    assert "%" in cell or cell == "often"
    assert printed != [LUCK_UNKNOWN] and said == []


def test_a_change_every_case_shares_on_a_measure_with_no_range_states_no_luck_and_says_why() -> None:
    """No test here can read it. The campaign is decided on it all the same, so it is not judged and is no lead."""
    held = _input(EVEN)
    contrast = _contrast(held, FAST, FLOOR_COST_MEASURE)

    assert (contrast.luck, contrast.luck_withheld, contrast.lead) == (None, "constant", False)
    assert _cells(held, "contrasts", FAST, (FLOOR_COST_MEASURE,)) == [LUCK_WITHHELD["constant"].short]
    printed, said = _page_one(held, FAST, FLOOR_COST_MEASURE)
    assert printed == [LUCK_UNKNOWN] and said == [], "and its repeats are not why"


@pytest.mark.parametrize("repeats", [UNEVEN, UNEVEN[::-1]], ids=["the candidate run less", "the control run less"])
def test_no_part_of_a_cost_states_a_luck_its_whole_withholds(repeats: tuple[int, int]) -> None:
    held = _input(repeats)

    assert _contrast(held, FAST, FLOOR_COST_MEASURE).luck_withheld == "repeats"
    parts = _parts(held, FAST)
    assert [(part.luck, part.gap_share) for part in parts] == [(None, None)] * 4
    assert [part.change for part in parts] == pytest.approx([0.0, 0.001, 0.005, 0.006])
    assert _cells(held, "cost_sources", FAST) == [LUCK_WITHHELD["repeats"].short] * 3
    assert campaign_overview(held, "snapshot").aspects[0].cost_gap == []
    for field in ("luck", "gap_share"):
        with pytest.raises(UnstatedFigure):
            resolve(f"aspects.{ASPECT}.cost_source.{FAST}.external.{field}", held)


def test_every_part_of_a_cost_over_even_repeats_states_its_luck_and_share() -> None:
    held = _input(EVEN)

    parts = _parts(held, FAST)
    assert [part.luck for part in parts] == pytest.approx([1.0, *[2 / 2**CASES] * 3])
    assert [part.gap_share for part in parts] == pytest.approx([0.0, 1 / 6, 5 / 6, 1.0])
    assert all("not measured" not in cell for cell in _cells(held, "cost_sources", FAST))
    assert len(campaign_overview(held, "snapshot").aspects[0].cost_gap) == 4


@pytest.mark.parametrize(("repeats", "stated"), [(EVEN, True), (UNEVEN, False)])
def test_a_question_that_asks_nothing_of_cost_holds_its_parts_to_the_same_rule(
    repeats: tuple[int, int], stated: bool
) -> None:
    held = _input(repeats, merit_axes=("quality",))

    assert not [one for one in held.every_contrast if one.measure == FLOOR_COST_MEASURE], "its cost is no contrast"
    parts = _parts(held, FAST)
    assert {part.luck is not None for part in parts} == {part.gap_share is not None for part in parts} == {stated}
    assert all(("not measured" not in cell) is stated for cell in _cells(held, "cost_sources", FAST))


@pytest.mark.parametrize(("times", "stated"), [(3, True), (1, False)])
def test_with_no_control_a_cost_s_parts_are_held_to_the_same_rule(times: int, stated: bool) -> None:
    held = analyst_input(no_control_bundle((FIRST, DEAR), repeats={FIRST: 3, DEAR: times}))

    assert held.base_arm is not None and held.base_arm.role != "control"
    contrast = _contrast(held, DEAR, FLOOR_COST_MEASURE)
    assert (contrast.luck is not None, contrast.luck_withheld is None) == (stated, stated)
    own = held.cost_sources[ASPECT][DEAR].candidate
    assert (own.luck is not None, own.gap_share is not None) == (stated, stated)
    assert own.luck == contrast.luck, "its own calls are the whole of its cost"


def _aspect(repeats: tuple[int, int], *, varied: bool = False) -> AnalysisContextBundle:
    """The one aspect's evidence, with the arms run ``repeats`` times a case."""
    return aspect_bundle(_trials(repeats, varied=varied), merit_axes=BOTH)[1]


@pytest.mark.parametrize(("repeats", "withheld"), [(UNEVEN, True), (EVEN, False)])
def test_a_bundle_stored_before_a_comparison_carried_its_counts_is_held_to_the_same_rule(
    repeats: tuple[int, int], withheld: bool
) -> None:
    """Such a bundle's comparisons carry no ``case_observations``: how many trials each value averages is then the pass
    rate's own count, and a comparison stored without its values reads the floor contrast's."""
    aspect = _aspect(repeats, varied=True)
    compared = [one for family in aspect.multiple_comparisons.families for one in family.comparisons]
    assert {one.name for one in compared} == {CHECKED, FLOOR_COST_MEASURE}
    assert any(floor.case_trials is not None for floor in aspect.floor_contrasts), "the pass rate counts its trials"
    older = aspect.model_copy(
        update={
            "floor_contrasts": [
                floor.model_copy(update={"case_observations": None}) for floor in aspect.floor_contrasts
            ]
        }
    )
    for comparison in compared:
        for stored in (
            comparison.model_copy(update={"case_observations": None}),
            comparison.model_copy(update={"case_observations": None, "paired_values": None}),
        ):
            assert stored.case_observations is None
            read = comparison_luck(older, stored)
            if stored.sample is None and comparison.name == CHECKED:
                assert read == {}, "a goal check has no floor contrast to read its values from"
                continue
            assert (read.get("luck_withheld") == "repeats", "luck" in read) == (withheld, not withheld), stored.name


@pytest.mark.parametrize(("repeats", "said"), [(UNEVEN, True), (EVEN, False)])
def test_code_s_own_page_says_why_a_change_holds_no_luck_figure(repeats: tuple[int, int], said: bool) -> None:
    page = report_markdown(build_code_only_report(_aspect(repeats), assembled_at="2026-12-23T00:00:00+00:00"))
    why = LUCK_WITHHELD["repeats"].long.format(which=NO_LUCK_FOR_ANY)

    assert (why in page) is said
    assert (LUCK_HEADER in page) is not said, "the column that holds the figure is drawn only where a row has one"
    assert (UNDECIDED_NO_LUCK in page) is said


@pytest.mark.parametrize(
    ("rigs", "stated"),
    [([EVEN], True), ([EVEN, EVEN], True), ([EVEN, UNEVEN], False), ([UNEVEN, EVEN], False), ([], True)],
    ids=["one rig", "two even", "the second uneven", "the first uneven", "counts not recorded"],
)
def test_a_cost_read_under_several_rigs_states_no_luck_where_any_rig_withholds_it(
    rigs: list[tuple[int, int]], stated: bool
) -> None:
    sample = ([0.002] * CASES, [0.008 + 0.0001 * case for case in range(CASES)])
    observations = [([ours] * CASES, [theirs] * CASES) for ours, theirs in rigs]

    luck = luck_over_rigs(sample, observations)

    assert luck == (pytest.approx(2 / 2**CASES) if stated else None)


@pytest.mark.parametrize(
    ("second", "first_of", "stated"),
    [(EVEN, True, True), (UNEVEN, False, False), (UNEVEN, True, False)],
    ids=["a second rig as even", "a second rig uneven", "an uneven rig first"],
)
def test_the_parts_of_a_cost_the_bundle_compares_under_two_rigs_state_no_luck_where_either_withholds_it(
    second: tuple[int, int], first_of: bool, stated: bool
) -> None:
    """The bundle holds one paired cost contrast of the arm per rig: every one is read, in whichever order."""
    bundle = campaign_over(_trials(EVEN))
    (aspect,) = bundle.aspects
    (cost,) = [one for one in aspect.floor_contrasts if (one.reading, one.name) == ("measure", FLOOR_COST_MEASURE)]
    other = cost.model_copy(update={"case_observations": ([second[0]] * CASES, [second[1]] * CASES)})
    rest = [one for one in aspect.floor_contrasts if one is not cost]
    floors = [*rest, other, cost] if first_of else [*rest, cost, other]
    held = analyst_input(bundle.model_copy(update={"aspects": [aspect.model_copy(update={"floor_contrasts": floors})]}))

    parts = _parts(held, FAST)

    assert {part.luck is not None for part in parts} == {stated}
    assert {part.gap_share is not None for part in parts} == {stated}
