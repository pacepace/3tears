"""A campaign's page quotes its question, says once that criteria were set after the readings they judge were visible,
and dates each in Design & provenance, or says none is recorded; the readings read as any others. Every report-wide
disclosure is one line on the first screen and its rows there, never one per aspect."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence

import pytest
from pydantic import ValidationError

from threetears.evals.analysis import (
    AnalysisContextBundle,
    CampaignReport,
    build_code_only_report,
    campaign_report_html,
)
from threetears.evals.analysis.report.campaign.page import build_campaign_report
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown
from threetears.evals.analysis.report.serialize_md import report_markdown
from threetears.evals.analysis.bundle.schema import CellCoordinate, CriterionKind, LateCriterion
from threetears.evals.analysis.style import lint_prose
from threetears.evals.analysis.report.campaign.provenance import COST_ROUTING_CAVEAT
from threetears.evals.analysis.report.model import (
    CAMPAIGN_JSON_SHAPE,
    DisclosureBlock,
    TableBlock,
)

from packages.evals.tests.campaign_support import (
    ASSEMBLED_AT,
    QUESTION,
)

from packages.evals.tests.campaign_page_support import (
    aspect_fixture,
    first_screen_markdown,
    page_of,
)
from packages.evals.tests.report_shapes_support import SHAPES


#: When a criterion is flagged as set below: after its aspect's readings were visible, which these tests take as given.
_SET = "2099-01-01T00:00:00+00:00"


def _set_late(
    *late: tuple[CriterionKind, str | None, str | None], on: Sequence[str] = ("billing",)
) -> Callable[[AnalysisContextBundle], AnalysisContextBundle]:
    """The bundles of the aspects ``on``, each with ``late`` (kind, name, time) as its criteria set after its
    readings were visible."""

    def change(bundle: AnalysisContextBundle) -> AnalysisContextBundle:
        if bundle.aspect not in on:
            return bundle
        criteria = [LateCriterion(criterion=kind, name=name, set_at=at) for kind, name, at in late]
        scope = bundle.reading_scope.model_copy(update={"late_criteria": criteria})
        return bundle.model_copy(update={"reading_scope": scope})

    return change


def _timing(page: CampaignReport) -> list[str]:
    """The first screen's caveat lines on when criteria were set, in order."""
    return [
        block.text
        for block in page.blocks
        if isinstance(block, DisclosureBlock) and block.section == "warnings" and block.source == "timing"
    ]


def _criteria(page: CampaignReport) -> list[tuple[str, str, str]]:
    """Design & provenance's rows of criteria set late: criterion, when, and the aspects whose results existed."""
    tables = [block for block in page.blocks if isinstance(block, TableBlock) and block.name == "criteria_set"]
    if not tables:
        return []
    (table,) = tables
    assert table.section == "provenance"
    return [(row["criterion"].text, row["set_on"].text, row["aspects"].text) for row in table.rows]


def _one(aspect: str, what: str) -> str:
    """The one line a page says where criteria on ``aspect`` were set late and the aspect itself was not, what was set
    late named first."""
    if " and " not in what and "," not in what:
        return f"{what} on {aspect} was set after the results there existed, so it was not fixed in advance."
    return f"{what} on {aspect} were set after the results there existed, so they were not fixed in advance."


#: The line where the aspect itself was put to the question late: what a reader is told was chosen is the aspect, by name.
_LATE_AND_MARGIN = (
    "The aspect late and its margin were chosen after its results existed, so they were not fixed in advance."
)


async def test_a_margin_late_on_some_aspects_is_one_caveat_line_and_one_row_naming_them() -> None:
    page = await page_of("billing", "tone", bundle=_set_late(("margin", None, _SET), on=("tone",)))
    assert _timing(page) == [_one("tone", "The margin")]
    assert _criteria(page) == [("Margin", "1 Jan 2099", "tone")]
    # Billing's margin came before its first result: nothing is said of it.
    assert "billing" not in [aspects for *_, aspects in _criteria(page)]


async def test_an_aspect_set_after_its_readings_reads_as_asked_and_its_timing_is_said_once() -> None:
    """Owner rulings (2026-10-21, 2026-10-23, 2026-10-24): disclosed, not enforced, and said once. Its row reads as
    tone's, set in time, does: no lead. The first screen says one line for the whole report, under the answer, and
    Design & provenance holds each criterion set late, with its time; no line names the question or when the runs
    began."""
    page = await page_of("billing", "late")
    first = first_screen_markdown(page)
    said = _timing(page)
    # The campaign has one control, named in time on billing, so what came late on this aspect is it and its margin.
    late_on = _LATE_AND_MARGIN
    assert said == [late_on]
    # Criteria set at one time on one aspect share a row.
    assert _criteria(page) == [
        ("Aspect; margin", "1 Jan 2099", "late"),
    ], "billing was set in time, so the row names the aspect it holds on"
    assert first.index(QUESTION) < first.index(late_on)
    assert "a lead" not in first
    assert "The question" not in " ".join(said) and "began" not in first and "after the runs" not in first
    (late,) = page.readings.on_aspect("late")
    assert late.confirmatory and late.reading == "better"
    (tone,) = (await page_of("billing", "tone")).readings.on_aspect("tone")
    assert (late.reading, late.change, late.interval) == (tone.reading, tone.change, tone.interval)
    timely = await page_of("billing", "tone")
    assert _timing(timely) == [] and _criteria(timely) == [], "set in time: nothing said"


async def test_a_criterion_with_no_recorded_time_says_so_and_never_guesses() -> None:
    page = await page_of(
        "billing", "tone", bundle=_set_late(("aspect", None, None), ("control", None, None), ("margin", None, None))
    )
    assert _timing(page) == [
        "The aspect billing, its control and its margin were chosen after its results existed or have no recorded "
        "time, so they are not shown fixed in advance."
    ]
    assert [violation for line in _timing(page) for violation in lint_prose(line)] == []
    assert _criteria(page) == [("Aspect; control; margin", "not recorded", "billing")]


async def test_a_bar_and_a_floor_set_after_their_readings_are_each_named_by_what_they_hold() -> None:
    (floor,) = (await aspect_fixture("billing")).campaign.floors
    page = await page_of("billing", "tone", bundle=_set_late(("bar", "cost_usd", _SET), ("floor", floor.key, _SET)))
    ((named, at, on),) = _criteria(page)
    bar, floored = named.split("; floor that ")
    assert bar.startswith("Bar on ") and (at, on) == ("1 Jan 2099", "billing")
    assert floored == "no pass rate drops by more than 10 points"
    assert _timing(page) == [_one("billing", "The bar and floor")]


async def test_a_criterion_late_on_every_aspect_is_one_row_never_one_per_aspect() -> None:
    page = await page_of(
        "billing", "tone", bundle=_set_late(("aspect", None, _SET), ("margin", None, _SET), on=("billing", "tone"))
    )
    assert _timing(page) == [
        "Each aspect and its margin were chosen after its results existed, so they were not fixed in advance."
    ]
    assert _criteria(page) == [("Aspect; margin", "1 Jan 2099", "every aspect")]
    # The control, which the whole campaign shares, named late: one line, one row for every aspect.
    control = await page_of("billing", "tone", bundle=_set_late(("control", None, _SET), on=("billing", "tone")))
    assert _timing(control) == [_one("every aspect", "The control")]
    assert _criteria(control) == [("Control", "1 Jan 2099", "every aspect")]


@pytest.mark.parametrize(
    ("aspects", "on", "said"),
    [
        (
            ("billing", "tone"),
            ("billing",),
            "The aspect billing was chosen after its results existed, so it was not fixed in advance.",
        ),
        (
            ("billing", "tone"),
            ("billing", "tone"),
            "Each aspect was chosen after its results existed, so it was not fixed in advance.",
        ),
        (
            ("billing", "tone", "steady"),
            ("billing", "tone"),
            "2 of 3 aspects (billing and tone) were chosen after their results existed, so they were not fixed in advance.",
        ),
    ],
)
async def test_an_aspect_chosen_late_is_named_as_what_was_chosen(
    aspects: tuple[str, ...], on: tuple[str, ...], said: str
) -> None:
    """What is recorded late of an aspect is that it was put to the question, so the line says it was chosen, by name, and
    never of something set "on every aspect"."""
    page = await page_of(*aspects, bundle=_set_late(("aspect", None, _SET), on=on))

    assert _timing(page) == [said]
    assert lint_prose(said) == []


async def test_an_aspect_chosen_in_time_is_never_said_to_be_chosen_late_beside_one_that_was() -> None:
    """Billing itself was chosen late, and on tone its margin alone: one line holds both, and names neither as the other."""
    late = {"billing": _set_late(("aspect", None, _SET)), "tone": _set_late(("margin", None, _SET), on=("tone",))}
    page = await page_of("billing", "tone", bundle=lambda bundle: late[bundle.aspect](bundle))

    assert _timing(page) == [
        "Criteria on every aspect were set after the results there existed, so they were not fixed in advance."
    ]
    assert _criteria(page) == [("Aspect", "1 Jan 2099", "billing"), ("Margin", "1 Jan 2099", "tone")]


@pytest.mark.parametrize("on", [("billing",), ("billing", "tone")])
async def test_late_criteria_on_k_of_n_aspects_are_one_timing_line_and_the_table_lists_the_k(
    on: tuple[str, ...],
) -> None:
    page = await page_of("billing", "tone", bundle=_set_late(("margin", None, _SET), on=on))
    assert len(_timing(page)) == 1
    listed = {aspects for *_, aspects in _criteria(page)}
    assert listed == ({"billing"} if len(on) == 1 else {"every aspect"})
    markdown = campaign_report_markdown(page)
    assert markdown.count(_timing(page)[0]) == 1, "said once, on the first screen"
    assert markdown.index("## Design & provenance") < markdown.index("**Criteria set late**")
    html = campaign_report_html(page)
    assert html.index('<section id="provenance">') < html.index('data-table="criteria_set"')
    if len(on) == 1:
        assert '<a href="#aspect-billing">billing</a>' in html[html.index('data-table="criteria_set"') :]


async def test_the_one_aspect_page_says_one_timing_line_and_the_campaign_s_fold_none() -> None:
    page = await page_of("billing", "late")
    own = build_code_only_report((await aspect_fixture("late")).bundle, assembled_at=ASSEMBLED_AT)
    own_timing = [
        block.text
        for block in own.blocks
        if isinstance(block, DisclosureBlock) and block.section == "header" and block.source == "timing"
    ]
    assert own_timing == [
        "The aspect late, its control and its margin were chosen after its results existed, so they were not fixed in "
        "advance."
    ]
    fold = next(fold for fold in page.aspects if fold.aspect == "late")
    assert not [block for block in fold.head if isinstance(block, DisclosureBlock) and block.source == "timing"]
    fold_markdown = campaign_report_markdown(page).split("## late", 1)[1]
    assert "not fixed in advance" not in fold_markdown and "**Criteria set late**" not in fold_markdown
    # The aspect's own page dates each criterion once, in its methods: the detail its one line points at.
    (table,) = [block for block in own.blocks if isinstance(block, TableBlock) and block.name == "criteria_set"]
    assert table.section == "methods"
    assert [(row["criterion"].text, row["set_on"].text, row["aspects"].text) for row in table.rows] == [
        ("Aspect; control; margin", "1 Jan 2099", "late"),
    ]
    assert report_markdown(own).count("**Criteria set late**") == 1


def test_a_late_criterion_is_dated_in_its_own_offset_as_the_rest_of_the_page_dates_it() -> None:
    """The Methods row dates the design's freeze in the stamp's own offset; a late criterion's line dates its instant
    the same way, so one page never prints one instant as two days."""
    assert LateCriterion(criterion="margin", set_at="2026-10-16T23:30:00-05:00").page_date() == "16 Oct 2026"
    assert LateCriterion(criterion="margin", set_at="2026-10-14T23:30:00-05:00").page_date() == "14 Oct 2026"
    assert LateCriterion(criterion="margin", set_at=None).page_date() is None


@pytest.mark.parametrize("stamp", ["sometime in October", "2026-10-14T09:30:00"])
def test_a_late_criterion_whose_time_cannot_be_ordered_is_refused_not_printed_raw(stamp: str) -> None:
    with pytest.raises(ValidationError, match=rf"a late criterion's set_at is stamped {re.escape(repr(stamp))}"):
        LateCriterion(criterion="margin", set_at=stamp)
    assert LateCriterion(criterion="margin", set_at="2026-10-20T15:00:00+00:00").page_date() == "20 Oct 2026"


@pytest.mark.parametrize("late", [False, True])
async def test_the_methods_name_the_design_without_its_timing(late: bool) -> None:
    bundle = (await aspect_fixture("billing")).bundle
    if late:
        bundle = _set_late(("aspect", None, _SET))(bundle)
    report = build_code_only_report(bundle, assembled_at=ASSEMBLED_AT)
    (methods,) = [block for block in report.blocks if isinstance(block, TableBlock) and block.name == "methods"]
    (design,) = [str(row["value"].value) for row in methods.rows if row["item"].value == "Design"]
    assert design.startswith("question declared, frozen ")


async def test_the_page_json_carries_each_aspect_s_late_criteria_beside_its_readings() -> None:
    page = await page_of("billing", "tone", bundle=_set_late(("margin", None, _SET)))
    aspects = page.json_document()["aspects"]
    assert isinstance(aspects, list)
    assert CAMPAIGN_JSON_SHAPE == 7
    assert [aspect["late_criteria"] for aspect in aspects] == [
        [{"criterion": "margin", "name": None, "set_at": _SET}],
        [],
    ]


async def test_the_lines_naming_late_criteria_show_no_field_name() -> None:
    page = await page_of("billing", "late")
    said = _timing(page) + [cell for row in _criteria(page) for cell in row]
    assert said and not any("_" in line for line in said)
    assert "late_criteria" not in campaign_report_html(page)


def _shape_page(name: str, change: Callable[[AnalysisContextBundle], AnalysisContextBundle]) -> CampaignReport:
    """The page of shape ``name`` with each aspect's evidence changed by ``change``, each aspect's own page built over
    the changed evidence as the shape builds it."""
    shape = SHAPES[name]()
    labels = shape.readings.arm_labels()
    reports = {
        label: build_code_only_report(
            change(bundle), assembled_at=ASSEMBLED_AT, campaign_name=shape.name, arm_labels=labels
        )
        for label, bundle in shape.bundles.items()
    }
    return build_campaign_report(shape.campaign, shape.readings, reports)


@pytest.mark.parametrize("name", ["s1", "s2", "s4"])
def test_on_any_shape_late_criteria_on_k_aspects_are_one_line_and_k_listed(name: str) -> None:
    first = SHAPES[name]().campaign.aspects[0].label
    page = _shape_page(name, _set_late(("margin", None, _SET), ("aspect", None, _SET), on=(first,)))
    said = (
        f"The aspect {first} and its margin were chosen after its results existed, so they were not fixed in advance."
    )
    assert _timing(page) == [said]
    assert {aspects for *_, aspects in _criteria(page)} == {first}
    assert campaign_report_markdown(page).count(said) == 1


#: An aspect's own sentence for latency read under concurrency on part of its results, as the bundle writes it.
_SOME_CONTENDED = (
    "Latency is not compared here: the latency of 20 of 40 results in 1 of 2 cells was read while other cells or runs "
    "executed beside it (execution_mode `concurrent`), so it is left out of every comparison, bar and ranking, and the "
    "latency shown is read only from results measured serially. Launch with measure_latency=True to read latency clean."
)

#: An aspect's own sentence for request settings not confirmed as sent, naming the role and what was sent.
_SETTINGS = (
    "Request settings not confirmed as asked: the judge sent temperature 1 (asked 0). A client may send the closest "
    "setting a model accepts."
)


def _contended(bundle: AnalysisContextBundle) -> AnalysisContextBundle:
    """``bundle`` with part of its latency read under concurrency, on its first arm alone, and its request settings
    not confirmed."""
    first = bundle.scoreboard[0].variant_key
    cell = next(cell for cell in bundle.cell_measures if cell.variant_key == first)
    cells = [CellCoordinate(variant_key=first, apparatus_class_id=cell.apparatus_class_id)]
    return bundle.model_copy(
        update={
            "latency_contended": _SOME_CONTENDED,
            "latency_contended_cells": cells,
            "request_settings_disclosure": _SETTINGS,
        }
    )


@pytest.mark.parametrize("name", ["s1", "s3"])
def test_latency_and_settings_are_one_caveat_line_each_their_detail_exact_once_and_no_fold_repeats_them(
    name: str,
) -> None:
    shape = SHAPES[name]()
    page = _shape_page(name, _contended)
    caveats = [
        block.text
        for block in page.blocks
        if isinstance(block, DisclosureBlock)
        and block.section == "warnings"
        and block.anchor in ("caveat-latency", "caveat-settings")
    ]
    assert caveats == [
        "Latency read while other runs executed beside it is left out of every comparison on every aspect; launching "
        "with `measure_latency=True` reads it clean.",
        "Request settings on every aspect were not confirmed as sent, so the judge or the simulated user there may "
        "have run on other settings than asked.",
    ]
    assert [violation for line in caveats for violation in lint_prose(line)] == []
    setup = next(block for block in page.blocks if isinstance(block, TableBlock) and block.name == "test_setup")
    # The detail is each aspect's own sentence, its execution mode's id left out and its launch setting as code
    # (no ids or key=value in prose), with the arms the latency holds for where not
    # every arm.
    first = shape.readings.arm_labels()[next(iter(shape.bundles.values())).scoreboard[0].variant_key]
    several = len(shape.arms) > 1
    latency = _SOME_CONTENDED.replace(" (execution_mode `concurrent`)", "").replace(
        "measure_latency=True", "`measure_latency=True`"
    ) + (f" Read under concurrency: {first}." if several else "")
    rows = [(row["setup"].text, row["detail"].text, row["aspects"].text) for row in setup.rows]
    assert rows[:2] == [
        ("Latency read under concurrency", latency, "every aspect"),
        ("Request settings not confirmed", _SETTINGS, "every aspect"),
    ]
    # After them, the report-wide disclosures this change does not touch: s3's unlabelled judge, and the cost's
    # routing, a row here and never a first-screen line.
    assert [row[0] for row in rows[2:]] == [*(["Judge scores directional"] if name == "s3" else []), "Cost as routed"]
    for rendered in (campaign_report_markdown(page), campaign_report_html(page)):
        # Each stated once, in Design & provenance; no fold says them again.
        assert rendered.count("20 of 40 results in 1 of 2 cells") == 1
        assert rendered.count("the judge sent temperature 1 (asked 0)") == 1
    for fold in page.aspects:
        assert not [block for block in fold.report.blocks if isinstance(block, DisclosureBlock) and block.anchor]
    # The aspect's own page says each once too: its caveat line under the verdict, its detail in its methods.
    own = build_code_only_report(
        _contended(next(iter(shape.bundles.values()))),
        assembled_at=ASSEMBLED_AT,
        arm_labels=shape.readings.arm_labels(),
    )
    said = [block for block in own.blocks if isinstance(block, DisclosureBlock)]
    lines = [b for b in said if b.text.startswith(("Latency read while", "Request settings on"))]
    assert [(b.section, b.anchor) for b in lines] == [("header", "caveat-latency"), ("header", "caveat-settings")]
    # The cost's routing is one more methods line, never a first-screen one.
    assert [b.text for b in said if b.section == "methods" and b.anchor is not None] == [
        _SETTINGS,
        COST_ROUTING_CAVEAT,
        latency,
        # What a campaign's page says once for every aspect, in its own methods, so no fold repeats it (above).
        *(
            [
                "The 18 comparisons the campaign is decided on are adjusted together, so each likely range of theirs is read "
                "at 99.84%. A lead's likely range is read on its own, at 95%."
            ]
            if name != "s3"  # which compares nothing, so holds no range of a change
            else []
        ),
    ]
    markdown = report_markdown(own)
    assert markdown.count("20 of 40 results in 1 of 2 cells") == 1 and markdown.count(_SETTINGS) == 1


def test_a_page_with_nothing_report_wide_has_no_caveat_and_only_its_cost_s_routing_in_design_and_provenance() -> None:
    page = SHAPES["s4"]().page()
    assert _timing(page) == [] and not [block for block in page.blocks if block.section == "warnings"]
    # Its arms are priced, so Design & provenance holds the one row saying each cost is its routing's, and no other.
    (setup,) = [block for block in page.blocks if block.section == "provenance"]
    assert isinstance(setup, TableBlock) and [row["setup"].text for row in setup.rows] == ["Cost as routed"]
