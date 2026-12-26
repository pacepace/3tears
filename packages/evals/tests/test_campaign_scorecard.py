"""What code read on each aspect of a campaign's page, in its Scorecard, by its kind: one matrix of aspects, a
change's against its candidates, a choice's against its arms and a measurement's against its measures; the long form
folded under it; the lines under a change's, and one table of what would settle each unclear reading; a choice's
frontier."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import replace

import pytest

from threetears.evals.analysis import AnalysisContextBundle, CampaignReadings, build_code_only_report, campaign_readings
from threetears.evals.analysis.report.campaign.page import build_campaign_report
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown
from threetears.evals.analysis.campaign_readings import AggregateFigure, reading_name
from threetears.evals.analysis.lenses.frontier import FrontierCostDecision, FrontierCostTie, FrontierVerdict
from threetears.evals import Answer, Eval
from threetears.evals.analysis.quantities import MONEY, PERCENT, POINTS
from threetears.evals.analysis.report.campaign import aggregate
from threetears.evals.analysis.report.campaign_page import CHOICE_NOTE, AspectNames, campaign_verdict
from threetears.evals.analysis.report.campaign.scorecard import aspect_shows
from threetears.evals.kernel.numbers import round_half_even
from threetears.evals.analysis.report.words import disclosure_words, reason_words
from threetears.evals.analysis.report.model import (
    CampaignReport,
    ChartBlock,
    DisclosureBlock,
    TableBlock,
    TableCell,
)

from packages.evals.tests.campaign_support import (
    ASSEMBLED_AT,
    CANDIDATE_LABEL,
    CONTROL_LABEL,
    MeasuredKind,
)

from packages.evals.tests.campaign_page_support import (
    campaign_fixture,
    first_screen_markdown,
    kind_fixture,
    kind_page_of,
    page_of,
)
from packages.evals.tests.report_shapes_support import SHAPES, Shape, s1_change, s2_choice, s3_measurement, s4_change
from packages.evals.tests.style_support import lint_page


def _scorecard(page: CampaignReport) -> str:
    """The page's Scorecard section in Markdown: its heading up to the next one."""
    markdown = campaign_report_markdown(page)
    start = markdown.index("\n## Scorecard\n")
    end = markdown.find("\n## ", start + 1)
    return markdown[start:] if end == -1 else markdown[start:end]


def _methods(page: CampaignReport) -> str:
    """The page's own Methods section in Markdown (after the aspects' folds), where how its intervals were read is
    said: its heading up to the next one."""
    markdown = campaign_report_markdown(page)
    start = markdown.index("\n## Methods\n")
    end = markdown.find("\n## ", start + 1)
    return markdown[start:] if end == -1 else markdown[start:end]


def _table(page: CampaignReport, name: str) -> TableBlock:
    return next(block for block in page.blocks if isinstance(block, TableBlock) and block.name == name)


def _by_arm(table: TableBlock, row: Mapping[str, TableCell]) -> dict[str, TableCell]:
    """A matrix row's cells by the arm heading each column (the control's mark, and its measure or unit, left off)."""
    return {
        column.header.removeprefix("▸ ").split(" · ")[0].rsplit(" (", 1)[0]: row[column.key]
        for column in table.columns
        if column.key not in ("aspect", "cases")
    }


def _unasked(label: str) -> Callable[[AnalysisContextBundle], AnalysisContextBundle]:
    """A bundle change asking ``label`` no question, so every reading on it is a lead."""

    def change(bundle: AnalysisContextBundle) -> AnalysisContextBundle:
        if bundle.aspect != label:
            return bundle
        scope = bundle.reading_scope.model_copy(update={"questions_declared": False})
        return bundle.model_copy(update={"reading_scope": scope})

    return change


async def test_an_aspect_asked_nothing_has_its_drop_read_against_zero_and_no_row_to_settle() -> None:
    """An aspect asked nothing reads its pass rate as every other does, over every comparison the campaign is decided on
    (owner ruling, 2026-12-24), so what it shows is shown, as the page's first line says, and no lead (2026-12-25)."""
    page = await page_of("billing", "tone", margins={"billing": None}, bundle=_unasked("billing"))
    said = _scorecard(page)
    (billing,) = page.readings.on_aspect("billing")
    assert (billing.reading, billing.margin) == ("worse", None)
    assert "30% · -60 pts (shown worse, luck under 0.1%; floor broken)" in said
    assert "cannot tell a drop of any size" not in said
    # Its row would be a row of dashes under "To settle": it has no margin to show it within, and its floor is broken.
    assert not [block for block in page.blocks if isinstance(block, TableBlock) and block.name == "to_settle"]
    assert "To settle" not in said


async def test_a_row_open_against_its_margin_is_still_to_settle_beside_one_without() -> None:
    """A drop shown worse and not shown inside its margin still has that to show, and more cases could show it."""

    def tone_unclear(readings: CampaignReadings) -> CampaignReadings:
        rows = [
            row.model_copy(update={"reading": "unclear"}) if row.aspect == "tone" else row for row in readings.readings
        ]
        return readings.model_copy(update={"readings": rows})

    page = await page_of("billing", "tone", margins={"billing": 70.0, "tone": None}, readings=tone_unclear)
    assert {row.aspect: (row.reading, row.margin) for row in page.readings.readings} == {
        "billing": ("worse", 70.0),
        "tone": ("unclear", None),
    }
    settle = next(block for block in page.blocks if isinstance(block, TableBlock) and block.name == "to_settle")
    assert [row["aspect"].text for row in settle.rows] == ["billing"]


async def test_a_floor_broken_beside_a_row_is_marked_on_its_cell_and_no_sentence_recites_it() -> None:
    """A16: a sentence saying the floor reads "its pass rate" while the row reads "only the pass rate" read as a
    contradiction. The cell says the floor's status beside the row's reading instead."""
    # A 70-point margin on billing: its 60-point drop is shown, not past the margin, and breaks the 10-point floor. A
    # drop is called against zero whatever the margin (owner ruling, 2026-12-24).
    page = await page_of("billing", "tone", margins={"billing": 70.0})
    (row,) = page.readings.on_aspect("billing")
    assert row.reading == "worse" and not row.within_margin
    matrix = _table(page, "scorecard")
    billing = next(cells for cells in matrix.rows if cells["aspect"].text == "billing")
    # Its level, then its change signed in points, at the pass rate's places (C-15, N-4; visual pass V2).
    assert _by_arm(matrix, billing)[CANDIDATE_LABEL].text == (
        "30% · -60 pts (shown worse, luck under 0.1%; floor broken)"
    )
    assert "The floor broken on" not in campaign_report_markdown(page)


async def test_an_open_row_s_cases_show_it_no_worse_than_the_margin_and_not_better() -> None:
    page = await page_of("billing", "tone", margins={"billing": 70.0})
    settle = _table(page, "to_settle")
    assert settle.title == "To settle"
    assert [(cells["shows"].text, cells["decided_by"].text) for cells in settle.rows] == [
        ("no worse than the 70-point margin", "Pass rate")
    ]
    note = page.blocks[page.blocks.index(settle) + 1]
    assert isinstance(note, DisclosureBlock)
    assert "it would not show an arm better" in note.text


async def test_a_row_no_worse_than_the_margin_reads_so_beside_its_held_floor_and_has_nothing_to_settle() -> None:
    page = await page_of("steady", "tone", margins={"steady": 30.0})
    (row,) = page.readings.on_aspect("steady")
    (status,) = page.readings.floors
    assert row.reading == "within_margin" and status.status == "held"
    table = next(block for block in page.blocks if isinstance(block, TableBlock) and block.name == "aspects")
    readings = {cells["aspect"].text: cells["reading"].text for cells in table.rows}
    assert readings == {"steady": "no worse than the margin", "tone": "shown better"}
    # The row is read at what this look may spend and the floor at 95%, and both are shown, so nothing is to settle.
    assert not any(isinstance(block, TableBlock) and block.name == "to_settle" for block in page.blocks)
    said = _methods(page)
    # How the intervals were read is one paragraph, in the page's methods (P5): the level, the error rate, then the
    # rows no worse. Every comparison the campaign is decided on is one family, over its aspects and its arms alike
    # (owner ruling, 2026-12-24), so the error rate is the campaign's; it is said whatever the rows read.
    assert (
        "The 2 comparisons the campaign is decided on are adjusted together, so each likely range of theirs is read at 97.5%. "
        "If the versions behave alike on every case, the chance that anything is wrongly shown better or worse is at most "
        "5%. A row no worse than the margin reads 97.5%, uncorrected: an arm is no worse only where it holds on every "
        "asked aspect at once." in said
    )
    assert "Where such an interval sits above zero" not in said
    markdown = campaign_report_markdown(page)
    steady = markdown[markdown.index("## steady") : markdown.index("## tone")]
    assert "v2 no worse than the margin." in steady
    assert (
        campaign_verdict(page.readings, ["steady", "tone"], AspectNames.of(fold.report.bundle for fold in page.aspects))
        == "steady: v2 no worse than the margin; tone: v2 shown better"
    )


async def test_a_page_whose_every_row_is_no_worse_still_states_the_campaign_s_error_rate() -> None:
    def all_within(readings: CampaignReadings) -> CampaignReadings:
        rows = [
            row.model_copy(update={"reading": "within_margin", "within_interval": (1.3, 62.7), "projection": None})
            for row in readings.readings
        ]
        return readings.model_copy(update={"readings": rows + [rows[0].model_copy(update={"arm": "v3"})]})

    page = await page_of("steady", "tone", planned=1, readings=all_within)
    said = _methods(page)
    assert "interval is read at" not in said and "corrected together" not in said
    # Two arms, one error rate: the correction runs across them (owner ruling, 2026-12-24).
    assert (
        "If the versions behave alike on every case, the chance that anything is wrongly shown better or worse is at "
        "most 5%." in said
    )
    assert "across the 2 arms" not in said
    # The clause that the recommendation does not rest on it is wrong: a recommendation can rest on a corrected gain.
    assert "does not rest on it" not in said and "do not rest on it" not in said
    assert "Where such an interval sits above zero, as for v2 on steady" in said
    assert "that is not a gain shown: a gain is read on the corrected interval, which reaches zero." in said


async def test_a_floor_held_beside_a_row_left_unclear_is_marked_on_its_cell_and_only_the_row_is_to_settle() -> None:
    # The same interval against a 10-point margin is unclear while the 20-point floor holds.
    page = await page_of("steady", planned=1, margins={"steady": 10.0})
    (row,) = page.readings.on_aspect("steady")
    (status,) = page.readings.floors
    assert row.reading == "unclear" and status.status == "held"
    matrix = _table(page, "scorecard")
    (steady,) = matrix.rows
    assert _by_arm(matrix, steady)[CANDIDATE_LABEL].flag == (
        "no clear difference, luck 50% or more; unclear against the margin; floor held"
    )
    assert "The floor held on" not in campaign_report_markdown(page)
    # The held floor has nothing left to show: only the row is to settle.
    settle = _table(page, "to_settle")
    assert [(cells["aspect"].text, cells["shows"].text) for cells in settle.rows] == [
        ("steady", "no worse than the 10-point margin")
    ]
    note = page.blocks[page.blocks.index(settle) + 1]
    assert isinstance(note, DisclosureBlock)
    # The one look planned is taken, so a count is a new campaign's, and how often a run of it settles the row is said.
    assert note.text.startswith(
        "Each count is the cases a run needs in a new campaign that plans one look, since this one can no longer settle the "
        "margin. Four runs in five of that many rule out a drop past the margin"
    )
    # Every case of both arms passed, so no share of reruns can be promised: the counts are the fewest that could.
    assert {(cells["none"].text, cells["observed"].text) for cells in settle.rows} == {
        ("at least 41 cases, $0.49", "at least 41 cases, $0.49")
    }
    assert "that many settle it if new ones do too, and one that reads apart takes more." in note.text
    # A18: the sentence promising a floor's count and a row's agree held only for a floor reading one rate.
    assert "same count" not in note.text


async def test_with_no_question_the_page_says_once_it_is_an_exploratory_comparison() -> None:
    page = await page_of("billing", "tone", question="")
    # Asking nothing makes every reading a lead: the page says what it is once, in the question's place on the first
    # screen, and no reading says "a lead" again.
    line = "Exploratory comparison."
    assert line in first_screen_markdown(page).splitlines() and "a lead" not in first_screen_markdown(page)
    assert line not in _scorecard(page) and campaign_report_markdown(page).count(line) == 1


async def test_a_choice_shows_an_arm_ahead_on_one_aspect_and_no_separation_on_another() -> None:
    page = await kind_page_of("tone", "billing")
    assert page.readings.kind == "choice"
    table = _table(page, "pairs")
    assert table.details
    assert [(row["aspect"].text, row["ahead"].text) for row in table.rows] == [
        ("tone", "alpha shown better"),
        ("billing", "no clear difference"),
    ]
    # The matrix marks the arm ahead in its own cell, and no other; each aspect's rate carries the count it is computed
    # over, first (a first-screen rate carries its count).
    matrix = _table(page, "scorecard")
    marks = {row["aspect"].text: {arm: cell.flag for arm, cell in _by_arm(matrix, row).items()} for row in matrix.rows}
    assert marks == {
        "tone": {"alpha": "57 of 60 trials, 20 cases; shown better than beta", "beta": "18 of 60 trials, 20 cases"},
        "billing": {"alpha": "30 of 60 trials, 20 cases", "beta": "27 of 60 trials, 20 cases"},
        # Two aspects: each arm's pass rate across them closes the matrix, marking nothing.
        aggregate.EQUAL_WEIGHT_ROW: {"alpha": None, "beta": None},
    }
    said = _scorecard(page)
    assert CHOICE_NOTE in said
    # The scorecard after the first screen; no control-based table.
    markdown = campaign_report_markdown(page)
    assert "<summary>By aspect, pair by pair</summary>" in said and "▸" not in said
    assert (
        "**alpha shown better than beta on tone**. Pass rate 30% → 95% against beta on tone (luck under 0.1%)."
        in markdown
    )
    assert "| billing | alpha | beta |" in markdown and "\nNothing else is shown; see the table.\n" in markdown


async def test_a_choice_with_nothing_separated_says_so_on_every_pair() -> None:
    page = await kind_page_of("billing", "refunds")
    table = next(block for block in page.blocks if isinstance(block, TableBlock) and block.name == "pairs")
    assert {row["ahead"].text for row in table.rows} == {"no clear difference"}
    assert all(pair.ahead is None for pair in page.readings.pairs)


_UNREAD = (
    "The campaign names no control, so a margin of 5 points and floor tone/rate_drop/* declared on tone are read "
    "against nothing and not read; its arms are held to its bars."
)


def _unread(bundle: AnalysisContextBundle) -> AnalysisContextBundle:
    assert bundle.declared is not None
    return bundle.model_copy(
        update={"declared": bundle.declared.model_copy(update={"unread_without_control": _UNREAD})}
    )


async def test_a_margin_and_floors_stored_without_a_control_are_said_unread_on_both_pages() -> None:
    page = await kind_page_of("tone", bundle=_unread)
    assert _UNREAD in _scorecard(page)
    (fold,) = page.aspects
    decision = [block for block in fold.report.blocks if block.section == "decision"]
    assert [block.text for block in decision if isinstance(block, DisclosureBlock)] == [_UNREAD]


def _frontier(
    tone: MeasuredKind, decision: FrontierCostDecision, tied: bool
) -> Callable[[AnalysisContextBundle], AnalysisContextBundle]:
    """The tone bundle with its frontier reading alpha as clearing the bar, by ``decision``, beta beside it when tied."""

    def change(bundle: AnalysisContextBundle) -> AnalysisContextBundle:
        ties = (
            [
                FrontierCostTie(
                    variant_key=tone.keys["beta"],
                    model="beta",
                    variant_identity_version=1,
                    production_replicating_cost=0.0005,
                )
            ]
            if tied
            else []
        )
        verdict = FrontierVerdict(
            variant_key=tone.keys["alpha"],
            model="alpha",
            pass_hat_k=0.95,
            variant_identity_version=1,
            cost_decision=decision,
            tied_with=ties,
        )
        (subject,) = bundle.frontier.subjects
        frontier = bundle.frontier.model_copy(update={"subjects": [subject.model_copy(update={"verdict": verdict})]})
        return bundle.model_copy(update={"frontier": frontier})

    return change


@pytest.mark.parametrize(
    ("decision", "tied", "said"),
    [
        (
            "not_separated",
            True,
            "Arms shown to clear the bar on tone: alpha and beta; none is shown cheaper than the rest.",
        ),
        (
            "untested",
            True,
            "Arms shown to clear the bar on tone: alpha and beta; too few priced cases to show any of them cheaper.",
        ),
        (
            "shown_cheapest",
            False,
            "Cheapest arm shown to clear the bar on tone: alpha, shown cheaper than every other that cleared.",
        ),
        ("only_cleared", False, "Only arm shown to clear the bar on tone at a known cost: alpha."),
    ],
)
async def test_the_frontier_line_says_what_the_frontier_read_and_names_every_tied_arm(
    decision: FrontierCostDecision, tied: bool, said: str
) -> None:
    tone = await kind_fixture("tone")
    page = await kind_page_of("tone", bundle=_frontier(tone, decision, tied))
    lines = [
        block.text for block in page.blocks if isinstance(block, DisclosureBlock) and "clear the bar" in block.text
    ]
    assert lines == [said]


async def test_a_change_whose_control_alone_ran_says_its_margin_and_floors_wait_for_a_candidate() -> None:
    campaign, (billing,) = await campaign_fixture("billing")
    control = campaign.control
    assert control is not None
    read = campaign_readings(campaign, {"billing": billing.bundle}, arms=[control])
    assert read.kind == "measurement"
    report = build_code_only_report(billing.bundle, assembled_at=ASSEMBLED_AT, campaign_name="support")
    page = build_campaign_report(campaign, read, {"billing": report})
    said = f"Only the control, {CONTROL_LABEL}, has run, so the margin on billing and 1 floor are read once a candidate runs."
    assert said in _scorecard(page)


async def test_a_measurement_states_its_pass_rate_as_a_count_and_each_rig_apart() -> None:
    def two_rigs(bundle: AnalysisContextBundle) -> AnalysisContextBundle:
        moved = [cell.model_copy(update={"apparatus_class_id": "f" * 64}) for cell in bundle.cell_measures]
        return bundle.model_copy(update={"cell_measures": [*bundle.cell_measures, *moved]})

    one = await kind_page_of("solo")
    table = _table(one, "measures")
    assert "setup" not in {column.key for column in table.columns}
    # A17: the count is of trials, said so where they are not the cases beside it.
    assert (table.rows[0]["value"].text, table.rows[0]["cases"].text) == ("45 of 60 trials", "20")
    assert table.rows[0]["interval"].text.endswith("%") and " to " in table.rows[0]["interval"].text
    page = await kind_page_of("solo", bundle=two_rigs)
    table = _table(page, "measures")
    setups = [row["setup"].text for row in table.rows]
    assert setups[0] == "every setup" and len(set(setups[1:])) == 2
    # The matrix holds one figure a cell: a measure read under two setups is marked, its figures in the fold. One arm's
    # matrix is turned, a row per measure on its one aspect (visual pass V2).
    rows = _table(page, "scorecard").rows
    assert {row["aspect"].text for row in rows} == {"solo"}
    split = {row["value"].text for row in rows if row["value"].value is None}
    assert split == {"— (split by setup)"}


# =============================================================================
# The matrix by kind, over the shared shapes
# =============================================================================


@pytest.mark.parametrize(
    ("build", "rows", "columns"),
    [
        # A change: aspects × candidates, the control's rate and the cases beside each aspect, each head naming the
        # measure and a candidate's the control its change is against (visual pass V2).
        # Over two or more aspects, each arm's figure across them closes the matrix.
        (
            s1_change,
            ["billing", "tone", "refunds", aggregate.EQUAL_WEIGHT_ROW],
            [
                "Aspect",
                "Cases",
                "▸ production · pass rate",
                "v2 · pass rate vs production",
                "v3 · pass rate vs production",
                "v4 · pass rate vs production",
            ],
        ),
        # A choice: aspects × arms.
        (s2_choice, ["answers"], ["Aspect", "Cases", "alpha (%)", "beta (%)", "gamma (%)"]),
        # A measurement of one arm: turned, a row per measure on each aspect, its one arm named in the title.
        (
            s3_measurement,
            ["accuracy"] * 3 + ["clarity"] * 3,
            ["Aspect", "Measure", "Value", "Interval", "Cases"],
        ),
        # One candidate on one aspect: a one-row matrix.
        (s4_change, ["billing"], ["Aspect", "Cases", "▸ production · pass rate", "v2 · pass rate vs production"]),
    ],
    ids=["s1", "s2", "s3", "s4"],
)
def test_the_scorecard_is_one_matrix_of_aspects_by_the_kind_s_columns_with_its_rows_folded_under_it(
    build: Callable[[], Shape], rows: list[str], columns: list[str]
) -> None:
    shape = build()
    page = shape.page()
    matrix = _table(page, "scorecard")
    assert matrix.section == "scorecard" and not matrix.details
    assert [row["aspect"].text for row in matrix.rows] == rows
    assert [column.header for column in matrix.columns] == columns
    if shape.readings.kind == "measurement":
        assert matrix.title == "solo by aspect"
        assert [row["measure"].text for row in matrix.rows][:1] == ["Pass rate"]
    # The long form is folded, under the matrix, in the same section.
    folded = [
        block
        for block in page.blocks
        if isinstance(block, TableBlock) and block.details and block.section == "scorecard"
    ]
    assert [block.name for block in folded] == [
        {"change": "aspects", "choice": "pairs", "measurement": "measures"}[shape.readings.kind]
    ]
    assert page.blocks.index(matrix) < page.blocks.index(folded[0])
    # None of the scorecard's tables sits on the first screen's scoreboard any more, and no chart is drawn for it: the
    # one chart in the section is the cost/quality chart across arms.
    owned = {"scorecard", "aspects", "pairs", "measures", "to_settle", "bars"}
    assert not [
        block
        for block in page.blocks
        if isinstance(block, TableBlock) and block.name in owned and block.section != "scorecard"
    ]
    assert not [
        block
        for block in page.blocks
        if isinstance(block, ChartBlock) and block.section == "scorecard" and block.chart != "cost_quality"
    ]


def test_a_change_s_cell_is_its_change_its_interval_against_the_margin_and_its_reading() -> None:
    shape = s1_change()
    matrix = _table(shape.page(), "scorecard")
    billing = _by_arm(matrix, matrix.rows[0])
    (v2,) = [row for row in shape.readings.on_aspect("billing") if row.arm_label == "v2"]
    # Its level, then its change from the control's signed in points (visual pass V2).
    # A shown drop says nothing of a floor, so its broken one is marked beside it (owner ruling, 2026-12-24).
    # Its luck is its call's: over the campaign's 18 comparisons.
    assert billing["v2"].text == "30% · -60 pts (shown worse, luck 2%; floor broken)"
    assert (billing["v2"].low, billing["v2"].high) == v2.interval
    assert billing["v2"].margin == 10 and billing["v2"].zero_line
    # The control's rate carries the count it is computed over.
    assert billing["production"].text == "90% (18 of 20 cases)"
    assert matrix.rows[0]["cases"].text == "20"


def test_a_cell_is_marked_with_its_floor_s_status_only_where_the_floor_reads_otherwise() -> None:
    """A16 on S1: tone's floor reads `reply.cites_policy` alone, so v4 breaks it while its pass rate is unclear, and v2
    holds its margin while that check leaves the floor unclear. v2's drop on billing is shown and breaks its floor."""
    matrix = _table(s1_change().page(), "scorecard")
    flags = {row["aspect"].text: {arm: cell.flag for arm, cell in _by_arm(matrix, row).items()} for row in matrix.rows}
    assert flags["tone"] == {
        # The control's cell carries its count, never a floor's status.
        "production": "10 of 20 cases",
        # Luck read alone gives its gain 0.8% of the time, and over the campaign's 18 comparisons 25%.
        "v2": "no worse than the margin, luck 25%; floor unclear",
        # v3 ran each case twice where production ran it once, so its luck is withheld.
        "v3": "unclear, no luck figure",
        "v4": "only 2 of 20 cases differed, too few to tell, luck 50% or more; unclear against the margin; floor broken",
    }
    assert flags["billing"] == {
        "production": "18 of 20 cases",
        # Worse is against zero (owner ruling, 2026-12-24), so the cell says beside it that the drop breaks the floor.
        "v2": "shown worse, luck 2%; floor broken",
        "v3": "only 1 of 20 cases differed, too few to tell, luck 50% or more; unclear against the margin",
        "v4": "only 1 of 20 cases differed, too few to tell, luck 50% or more; unclear against the margin",
    }


def test_a_control_that_cannot_move_is_marked_and_one_that_can_is_not() -> None:
    """R8 on S1: production passes no refunds case, so with a 10-point margin no drop past it can show; at 90% and 50%
    on billing and tone it can move either way."""
    matrix = _table(s1_change().page(), "scorecard")
    controls = {row["aspect"].text: _by_arm(matrix, row)["production"].text for row in matrix.rows}
    # Each with the count it is computed over, then its mark.
    assert controls == {
        "billing": "90% (18 of 20 cases)",
        "tone": "50% (10 of 20 cases)",
        "refunds": "0% (0 of 20 cases; cannot show a drop)",
        # Its pass rate across the aspects reads no margin, so it is marked neither way.
        # The control's level reads at one decimal, the mean of its cells above, as every change read from it does
        # (visual pass V2).
        aggregate.EQUAL_WEIGHT_ROW: "47% (mean of the aspects above, each weighted equally)",
    }


async def test_a_control_passing_every_trial_cannot_show_a_gain() -> None:
    page = await page_of("steady")
    matrix = _table(page, "scorecard")
    (row,) = matrix.rows
    # At 100% against a 20-point margin a drop can still show, so only the gain is marked.
    assert _by_arm(matrix, row)[CONTROL_LABEL].text == "100% (60 of 60 trials, 20 cases; cannot show a gain)"


def _uneven_control(shares: list[float], passed: int, trials: int) -> Shape:
    """S4 with a 6-point margin and its control's pass rate read over uneven trials per case: ``shares`` its per-case
    shares on ten cases, ``passed`` of ``trials`` its trial count; v2 fails every case."""
    shape = s4_change()
    bundle = shape.bundles["billing"]
    contrasts = [
        contrast.model_copy(
            update={"case_values": (shares, [0.0] * len(shares)), "case_trials": None, "case_passed": None}
        )
        if contrast.reading == "trial"
        else contrast
        for contrast in bundle.floor_contrasts
    ]
    changed = bundle.model_copy(update={"floor_contrasts": contrasts})
    (row,) = shape.readings.readings
    read = row.model_copy(
        update={"margin": 6.0, "control_passed": passed, "control_trials": trials, "control_cases": 10}
    )
    return replace(
        shape,
        readings=shape.readings.model_copy(update={"readings": [read]}),
        reports={"billing": shape.reports["billing"].model_copy(update={"bundle": changed})},
    )


def test_cannot_show_a_drop_is_decided_on_the_per_case_shares_a_drop_is_read_on() -> None:
    """The review's case: ten control cases on a 6-point margin, one with a single trial that passed and nine with two
    failing trials each. Its trial rate is 1 of 19, about 5.3%, at or below the margin, but its per-case shares
    average 10%, so a candidate failing every case drops 10 points: a drop past the margin can show, and the cell is
    not marked. With every share nought, none can. The cell prints the per-case mean, the level the change is read
    from, and says what it is a mean of (visual pass V2)."""
    uneven = _uneven_control([1.0] + [0.0] * 9, passed=1, trials=19)
    (row,) = _table(uneven.page(), "scorecard").rows
    assert _by_arm(_table(uneven.page(), "scorecard"), row)["production"].text == "10% (mean of 10 cases)"
    nothing = _uneven_control([0.0] * 10, passed=0, trials=19)
    matrix = _table(nothing.page(), "scorecard")
    assert _by_arm(matrix, matrix.rows[0])["production"].text == "0% (0 of 19 trials, 10 cases; cannot show a drop)"


def test_a_floor_whose_unclear_rate_has_nothing_to_project_names_no_rate_and_no_count() -> None:
    """S1's billing floor reads every rate. With v4's `reply.cites_policy` contrast carrying no per-case values, that
    rate cannot be projected, so the floor has no count, and the table names no deciding rate beside blank counts."""
    shape = s1_change()
    key = shape.key("v4")
    bundle = shape.bundles["billing"]
    # The check is a lead here: a floor reads its values wherever the bundle holds the contrast.
    family, leads = (
        family.model_copy(
            update={
                "comparisons": [
                    comparison.model_copy(update={"case_values": None, "bounded_interval": None})
                    if comparison.name.endswith("reply.cites_policy") and comparison.contrast.variant_key == key
                    else comparison
                    for comparison in family.comparisons
                ]
            }
        )
        for family in bundle.multiple_comparisons.stated_families()
    )
    stripped = bundle.multiple_comparisons.model_copy(update={"families": [family], "exploratory": leads})
    changed = bundle.model_copy(update={"multiple_comparisons": stripped})
    reports = {**shape.reports, "billing": shape.reports["billing"].model_copy(update={"bundle": changed})}
    page = build_campaign_report(shape.campaign, shape.readings, reports)
    rows = {(row["aspect"].text, row["arm"].text, row["shows"].text): row for row in _table(page, "to_settle").rows}
    floor = rows[("billing", "v4", "the 10-point floor holds")]
    assert (floor["decided_by"].value, floor["none"].value, floor["observed"].value) == (None, None, None)
    assert floor["why"].value  # the floor's own reason, so the row still says why it is open


async def test_the_level_line_counts_every_comparison_the_campaign_is_decided_on() -> None:
    """An aspect with no margin, or asked nothing, reads its pass rate in the one family the campaign is decided on (owner
    ruling, 2026-12-24)."""
    said = _methods(await page_of("billing", "tone", margins={"billing": None}, bundle=_unasked("billing")))
    assert "The 2 comparisons the campaign is decided on are adjusted together" in said


async def test_an_asked_aspect_with_no_margin_reads_its_drop_against_zero_and_never_says_it_cannot_be_worse() -> None:
    """A superiority question (asked with no margin): billing's drop is read against zero in the campaign's one family,
    no line says billing is never shown worse, and its row reads in the superiority question's words."""
    page = await page_of("billing", "tone", margins={"billing": None})
    assert "On billing, the evidence cannot tell a drop of any size from no change" not in _scorecard(page)
    assert "The 2 comparisons the campaign is decided on are adjusted together" in _methods(page)
    (billing,) = page.readings.on_aspect("billing")
    assert billing.confirmatory and billing.margin is None and billing.p is not None
    # The fold's heading says what the row read, in the superiority question's words.
    assert (
        aspect_shows(page.readings, "billing")
        == {
            "better": "v2 shown better",
            "worse": "v2 shown worse",
            "unclear": "the evidence leaves v2 and production undecided",
        }[billing.reading]
    )
    # A superiority row that read no interval, or too few cases, separated nothing either way: it stays unclear.
    unread = billing.model_copy(update={"reading": "unclear", "interval": None})
    few = billing.model_copy(update={"reading": "unclear", "control_cases": 2, "arm_cases": 2})
    for row in (unread, few):
        rows = [row if other.aspect == "billing" else other for other in page.readings.readings]
        assert aspect_shows(page.readings.model_copy(update={"readings": rows}), "billing") == "v2 unclear"


async def test_several_undecided_arms_read_as_one_clause_and_a_decided_arm_after_it() -> None:
    """Finding C-6: three candidates with no luck figure, undecided against the control, read as one clause, never one clause per
    arm joined by commas; a decided arm's clause follows it, after a semicolon."""
    page = await page_of("billing", "tone", margins={"billing": None})
    (billing,) = page.readings.on_aspect("billing")
    unclear = billing.model_copy(update={"reading": "unclear"})
    arms = [unclear.model_copy(update={"arm_label": label}) for label in ("v2", "v3", "v4")]
    better = billing.model_copy(update={"reading": "better", "arm_label": "v5"})
    rows = [*arms, better, *(other for other in page.readings.readings if other.aspect != "billing")]
    said = aspect_shows(page.readings.model_copy(update={"readings": rows}), "billing")
    assert said == "the evidence leaves v2, v3 or v4 against production undecided; v5 shown better"
    assert said.count("the evidence leaves") == 1


def test_cases_and_trials_are_stated_apart_where_an_arm_ran_a_case_more_than_once() -> None:
    """A17: v3 ran tone twice per case, so its passes are of 40 trials over the row's 20 cases; every other arm ran
    once, and its count reads as before. A choice's pairs say it the same way."""
    rows = {(row["aspect"].text, row["arm"].text): row for row in _table(s1_change().page(), "aspects").rows}
    assert (rows[("tone", "v3")]["cases"].text, rows[("tone", "v3")]["passed"].text) == ("20", "20 of 40 trials")
    assert rows[("tone", "v3")]["control"].text == "10 of 20"
    assert rows[("billing", "v2")]["passed"].text == "6 of 20"
    (first, *_) = _table(s2_choice().page(), "pairs").rows
    assert (first["cases"].text, first["first_passed"].text) == ("20", "53 of 60 trials")


def test_one_sizing_table_holds_the_row_s_count_and_the_floor_s_with_the_rate_that_decides_it() -> None:
    """A18 on S1: billing's floor reads every rate, so for v4 it is decided by the Reply cites policy check and
    needs more cases as observed than v4's pass rate alone; one look is planned, so a margin and a floor are read alike, and for v3 the pass rate decides both at the margin's own
    points, so the two are one quantity and one row, saying both. The floor's counts are the aspect fold's own. Every
    case of that check passed in both arms, so its count is the fewest that could settle it."""
    page = s1_change(planned=1).page()
    settle = _table(page, "to_settle")
    rows = {(row["aspect"].text, row["arm"].text, row["shows"].text): row for row in settle.rows}
    row, floor = (
        rows[("billing", "v4", "no worse than the 10-point margin")],
        rows[("billing", "v4", "the 10-point floor holds")],
    )
    assert (row["decided_by"].text, row["observed"].text) == ("Pass rate", "40 cases, $0.12")
    # The check by its name, never its expression (owner ruling, 2026-11-07): S1 names no check, so by what it tests.
    assert (floor["decided_by"].text, floor["observed"].text) == (
        "Reply cites policy check",
        "at least 41 cases, $0.12",
    )
    v3 = [key for key in rows if key[:2] == ("billing", "v3")]
    assert v3 == [("billing", "v3", "no worse than the 10-point margin, and the 10-point floor holds")]
    merged = rows[v3[0]]
    assert (merged["decided_by"].text, merged["none"].text, merged["observed"].text) == (
        "Pass rate",
        "107 cases, $0.43",
        "352 cases, $1.41",
    )
    (fold,) = [fold for fold in page.aspects if fold.aspect == "billing"]
    projected = next(
        block for block in fold.report.blocks if isinstance(block, TableBlock) and block.name == "projection"
    )
    folded = {row["arm"].text: (row["none"].text, row["observed"].text) for row in projected.rows}
    assert folded["v4"] == (floor["none"].text, floor["observed"].text)
    assert "same count" not in campaign_report_markdown(page)
    # A row already settled is never to settle, and a held floor has nothing left to show.
    assert ("billing", "v2", "no worse than the 10-point margin") not in rows
    assert not [key for key in rows if key[:2] == ("refunds", "v2")]


@pytest.mark.parametrize(
    ("build", "level"),
    [
        # Three aspects by three arms, and tone's other declared readings: every one is in the family, over arms and
        # aspects alike, one arm's cost that cannot be compared among them. A level as text reads its distance from 100% to two significant figures (owner ruling,
        # 2026-11-14).
        (
            s1_change,
            "The 18 comparisons the campaign is decided on are adjusted together, so each likely range of theirs is read at "
            "99.84%.",
        ),
        # One candidate on one aspect corrects nothing, and a first look with none planned spends half of the 5%.
        (
            s4_change,
            "Each likely range is read on its own, at 97.5%. A lead's likely range is read on its own, at 95%. The 97.5% is "
            "above 95% because a look may spend only its part of the 5% chance of a false call.",
        ),
    ],
    ids=["s1", "s4"],
)
def test_the_level_lines_are_counted_off_the_comparisons_the_campaign_is_decided_on(
    build: Callable[[], Shape], level: str
) -> None:
    said = _methods(build().page())
    assert level in said
    assert "the chance that anything is wrongly shown better or worse is at most 5%" in said
    assert "Each arm's" not in said and "across the 3 arms" not in said
    assert "does not rest on it" not in said


def test_a_row_reads_what_its_own_contrast_reads_so_the_page_reconciles_nothing() -> None:
    """A19, by the owner's ruling of 2026-12-24: a row is its aspect's pass-rate contrast read once, so the two state one
    verdict, one figure and one interval, and no line on the page explains how they differ."""
    shape = s1_change()
    read = 0
    for row in shape.readings.readings:
        (contrast,) = [
            comparison
            for family in shape.bundles[row.aspect].multiple_comparisons.families
            for comparison in family.comparisons
            if comparison.reading == "trial" and comparison.contrast.variant_key == row.arm
        ]
        called = {"improved": "better", "regressed": "worse"}.get(contrast.verdict)
        assert called == (row.reading if row.reading in ("better", "worse") else None), (row.aspect, row.arm_label)
        assert (row.p, row.p_holm) == (contrast.p_raw, contrast.p_adjusted)
        if contrast.interval is None:
            assert row.interval is None
        else:
            assert row.interval == pytest.approx([100 * end for end in contrast.interval])
        read += called is not None
    assert read, "the shape shows a row"
    assert "same per-case values" not in _scorecard(shape.page())


# =============================================================================
# The seam with the aggregates: the equal-weight row
# =============================================================================


@pytest.mark.parametrize("name", ["s1", "s2"])
def test_the_equal_weight_row_closes_the_matrix_each_arm_s_cell_in_its_own_column(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    shape = SHAPES[name]()
    figures = {arm.label: float(index) for index, arm in enumerate(shape.arms)}
    handed = {shape.key(label): (_figure(value), _unit(shape, label)) for label, value in figures.items()}
    monkeypatch.setattr(aggregate, "equal_weight_figures", lambda campaign, readings, reports: handed)
    matrix = _table(shape.page(), "scorecard")
    *aspects, across = matrix.rows
    assert [row["aspect"].text for row in aspects] == [aspect.label for aspect in shape.campaign.aspects]
    assert across["aspect"].text == aggregate.EQUAL_WEIGHT_ROW and across["cases"].value is None
    placed_figures = {arm: cell.value for arm, cell in _by_arm(matrix, across).items()}
    if name == "s2":
        assert placed_figures == figures
    else:
        # A change's control reads the mean of its cells above, the changes' own basis (visual pass V2); each
        # candidate's change is the one handed in.
        control = next(arm.label for arm in shape.arms if arm.role == "control")
        above = [float(_by_arm(matrix, row)[control].value) for row in aspects]  # type: ignore[arg-type]
        # At the places the cells above read at, the pass rate's one precision.
        decimals = re.search(r"\.(\d+)%", _by_arm(matrix, aspects[0])[control].figure)
        places = len(decimals.group(1)) if decimals is not None else 0
        mean = float(round_half_even(sum(above) / len(above), places))
        assert placed_figures == {**figures, control: mean}
    # Each figure prints as the column's other cells do: placed bare under a head that names its unit (a choice's), or
    # in its unit at the pass rate's places, a change signed, under one that names none (a change's, visual pass V2).
    placed = {
        arm: (cell.unit, cell.figure.rpartition(" · ")[2].startswith("+"))
        for arm, cell in _by_arm(matrix, across).items()
    }
    if name == "s2":
        assert placed == {label: ("", False) for label in figures}
    else:
        assert placed == {label: (_unit(shape, label), _unit(shape, label) == POINTS) for label in figures}
    # The long form holds no such row: the figure across aspects is the matrix's alone.
    folded = _table(shape.page(), "aspects" if name == "s1" else "pairs")
    assert aggregate.EQUAL_WEIGHT_ROW not in {row["aspect"].text for row in folded.rows}


@pytest.mark.parametrize("name", ["s1", "s2"])
def test_an_equal_weight_cell_for_an_arm_the_matrix_has_no_column_for_is_refused_not_dropped(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    shape = SHAPES[name]()
    handed = {shape.arms[0].variant_key: (_figure(1.0), PERCENT), "not-an-arm": (_figure(2.0), PERCENT)}
    monkeypatch.setattr(aggregate, "equal_weight_figures", lambda campaign, readings, reports: handed)
    with pytest.raises(ValueError, match="names arm\\(s\\) not-an-arm"):
        shape.page()


def _figure(value: float) -> AggregateFigure:
    """A figure across the aspects, with an interval a point either side of it."""
    return AggregateFigure(value=value, interval=(value - 1.0, value + 1.0), missing=[])


def _unit(shape: Shape, label: str) -> str:
    """The unit an arm's column holds: a change's control and a choice's arms a pass rate in percent, a change's
    candidates a change in points."""
    control = next((arm.label for arm in shape.arms if arm.role == "control"), None)
    return PERCENT if shape.readings.kind == "choice" or label == control else POINTS


@pytest.mark.parametrize(("name", "label"), [("s1", "production"), ("s1", "v2"), ("s2", "alpha")])
def test_an_equal_weight_cell_in_another_unit_than_its_column_is_refused(
    name: str, label: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass rate under a change's points column, or a change under a percent column, would print under the wrong
    unit: the matrix refuses it, and refuses a figure stating none."""
    shape = SHAPES[name]()
    wrong = POINTS if _unit(shape, label) == PERCENT else PERCENT
    for unit in (wrong, ""):
        monkeypatch.setattr(
            aggregate,
            "equal_weight_figures",
            lambda campaign, readings, reports, u=unit: {shape.key(label): (_figure(1.0), u)},
        )
        with pytest.raises(ValueError, match=f"cell for arm {shape.key(label)} states"):
            shape.page()
    # A figure withheld carries no value, and is placed as a dash.
    withheld = (AggregateFigure(value=None, interval=None, missing=["tone"]), _unit(shape, label))
    monkeypatch.setattr(
        aggregate, "equal_weight_figures", lambda campaign, readings, reports: {shape.key(label): withheld}
    )
    matrix = _table(shape.page(), "scorecard")
    assert _by_arm(matrix, matrix.rows[-1])[label].text == "— (withheld)"


@pytest.mark.parametrize("name", ["s1", "s2", "s3"])
def test_an_equal_weight_cell_where_no_matrix_holds_arms_is_refused_not_dropped(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A measurement's matrix holds measures, and a change or a choice with nothing read lays out none: a figure
    across aspects handed back there is refused."""
    shape = SHAPES[name]()
    if shape.readings.kind != "measurement":
        emptied = shape.readings.model_copy(update={"readings": [], "pairs": [], "floors": []})
        shape = replace(shape, readings=emptied)
    key = shape.arms[0].variant_key
    monkeypatch.setattr(
        aggregate, "equal_weight_figures", lambda campaign, readings, reports: {key: (_figure(1.0), PERCENT)}
    )
    with pytest.raises(ValueError, match="lays out no matrix to hold it"):
        shape.page()


def test_with_no_equal_weight_cell_the_matrix_has_only_its_aspects() -> None:
    shape = s4_change()
    assert aggregate.equal_weight_figures(shape.campaign, shape.readings, shape.reports) == {}
    assert aggregate.EQUAL_WEIGHT_ROW not in {row["aspect"].text for row in _table(shape.page(), "scorecard").rows}


@pytest.mark.parametrize("name", sorted(SHAPES))
def test_every_line_the_scorecard_writes_keeps_the_style_rules(name: str) -> None:
    shape = SHAPES[name]()
    labels = [arm.label for arm in shape.arms]
    # An arm's label and a measure's declared name head a column as names, never as a header's words.
    # The readings hold each measure by its key (bundle shape 66); a page names it at render (reading_name).
    measures = {reading_name(shape.bundles[reading.aspect], reading.measure) for reading in shape.readings.measures}
    names = [*labels, *(f"▸ {label}" for label in labels), *measures]
    assert lint_page(_scorecard(shape.page()), names=names) == []


#: Cases a one-arm eval measures, each answered at a fraction of a cent.
_PRICED = [{"n": index} for index in range(12)]


async def _priced(case: Mapping[str, int]) -> Answer:
    """Answers right, at a cost under a cent that grows with the case."""
    return Answer("right", model="m-1", cost_usd=(20 + case["n"]) * 1e-6)


def _right(case: Mapping[str, int], answer: str) -> bool:
    """Whether the answer is right."""
    return answer == "right"


async def test_a_measurement_s_money_reads_per_a_million_replies_in_one_form_never_a_bare_figure() -> None:
    """A measurement's spend under a cent a reply carries its form (the money ruling of 2026-11-07): drawn per
    1,000,000 replies (two to three cents per 1,000 say too little) with the count in its header, never a mark on the
    figure, its interval's ends in the same form, in the matrix and in the fold alike, never ``0.0003`` or ``0``."""
    result = await Eval(_PRICED, _priced, [_right], k=1).run(store=":memory:")
    matrix = _table(result.page, "scorecard")
    # One arm's matrix is turned: a row per measure, its value in a column of its own (visual pass V2).
    (row,) = [
        line for line in matrix.rows if line["measure"].text == "Measuring spend, all roles, per 1,000,000 replies"
    ]
    cell = row["value"]
    spelled = re.fullmatch(r"\$\d+\.(\d+)", cell.text)
    assert cell.unit == MONEY and spelled is not None, cell.text
    assert cell.text == f"${cell.value:.{len(spelled.group(1))}f}" and "/1000" not in cell.text
    assert re.fullmatch(r"\$\d+\.\d+ to \$\d+\.\d+", str(row["interval"].value))
    measures = _table(result.page, "measures")
    (folded,) = [
        line for line in measures.rows if line["measure"].text == "Measuring spend, all roles, per 1,000,000 replies"
    ]
    assert folded["value"].text == cell.text
    assert folded["interval"].text == row["interval"].text
    assert re.fullmatch(r"\$\d+\.\d+ to \$\d+\.\d+", str(folded["interval"].value))
    # Only the money measures carry money's form; every other figure keeps the number rule.
    assert {line["measure"].text for line in matrix.rows if line["value"].unit == MONEY} == {
        "Measuring spend, all roles, per 1,000,000 replies",
        "Production cost, per 1,000,000 replies",
    }


def test_a_choice_s_pairs_state_their_joint_guarantee_and_the_methods_each_pair_s_own_level_once() -> None:
    """s2's pairs are read at their own level; the package's words under the table state what the family is called at
    together, a head says how many comparisons a range is adjusted for, and the Methods state each pair's own level, once
    (owner ruling, 2026-12-25)."""
    said = campaign_report_markdown(s2_choice().page())
    assert "Which arm is shown better is read at 95% (adjusted for 3 comparisons)." in said.splitlines()
    stated = (
        "The 3 comparisons the campaign is decided on are adjusted together, so each likely range of theirs is read at "
    )
    assert f"{stated}98.8%." in said.split("\n## Methods\n")[1]
    assert said.count("98.8%") == 1 and "tested at, from" not in said


def test_a_page_says_what_a_corrected_interval_guarantees_never_its_own_level() -> None:
    """A stored reason and a family's stored disclosure name each interval's adjusted level; a page says what the
    correction does instead, and leaves that level to the Method and the glossary (owner ruling, level in headings)."""
    stored = "v2's drop clears zero at 95%, not at the 97.5% its drops are read at, corrected across v2's aspects"
    assert reason_words(stored) == "v2's drop clears zero at 95% on its own, not once corrected across v2's aspects"
    disclosure = (
        "11 comparisons this question asks about carried a p and were corrected together by Holm's method at α=0.05; "
        "a separation stands only where the adjusted p is below it and the interval excludes zero. Each interval is at "
        "99.55%, so the family's intervals hold together at 95%."
    )
    assert disclosure_words(disclosure).endswith("excludes zero. The family's intervals hold together at 95%.")
