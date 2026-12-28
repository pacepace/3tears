"""A campaign with no control still says how likely luck is, and never lets that read as a verdict.

Most stored campaigns are exploratory: the same cases ran on every arm and no arm is the control. Contracts held here:

- **the bundle** holds each arm's figures case by case (``MultipleComparisons.arm_cases``), where a control's holds none,
  and no family, floor or fingerprint reads them;
- **the report input** compares each arm with the reference arm, or every pair on the opening measures where none is
  marked, each untested and saying why; past eight arms each is read against the first listed;
- **keys, the listing and page one** read those comparisons, the arm they are read against being the reference, or the one
  the document names;
- **too few cases say nothing**, in a verdict and in one line under the table, and the best of several is said to be partly
  the luckiest;
- **what stopped** is one line on what is missing, and Method where nothing is.
"""

from __future__ import annotations

from typing import Any

import pytest

from packages.evals.tests.factories import fixture_variant_key
from packages.evals.tests.fixtures.toyhost.kind import FIELD_COUNT_ERROR
from packages.evals.tests.no_control_support import DEAR, FIRST, LIKE, no_control_bundle
from packages.evals.tests.run_facts_support import ASPECT, campaign_over, result_of
from packages.evals.tests.run_facts_support import run_of as control_run_of
from threetears.evals.analysis.analyst.cited import contrast_key
from threetears.evals.analysis.analyst.facts import contrasts_list
from threetears.evals.analysis.analyst.snapshot import analyst_input
from threetears.evals.analysis.bundle.schema import (
    FLOOR_COST_MEASURE,
    TRIAL_PASS_NAME,
    VersionsCounted,
    evidence_digest,
)
from threetears.evals.analysis.checks import Check
from threetears.evals.analysis.report.block_spec import block_look
from threetears.evals.analysis.report.doc_page.compare import compare_table
from threetears.evals.analysis.report.doc_page.store import doc_verdicts
from threetears.evals.analysis.report.doc_page.model import DocCompare
from threetears.evals.analysis.report.doc_page.stopped import stopped_method, stopped_said
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.figure_keys import render, resolve
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.luck import read_from
from threetears.evals.analysis.report.luck_words import luck_verdict, too_few_cases
from threetears.evals.analysis.report_input import Contrast, ReportInput, StoppedRuns
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.kernel.report_doc import PageCompare, ReportDoc


def _held(arm: str, measure: str, held: ReportInput) -> Contrast:
    (one,) = [c for c in held.every_contrast if (c.arm, c.measure) == (arm, measure)]
    return one


def _table(held: ReportInput, **compare: Any) -> DocCompare | None:
    look = block_look(held, fact_arms(held))
    return compare_table(held, PageCompare.model_validate(compare), look, forms=PageForms.of(held))


# --- the evidence ---------------------------------------------------------------------------------------------------


def test_the_bundle_holds_each_arm_s_cases_and_decides_nothing_by_them() -> None:
    (aspect,) = no_control_bundle().aspects
    comparisons = aspect.multiple_comparisons
    assert comparisons.families == [] and comparisons.exploratory is None and comparisons.withheld
    assert len(comparisons.arm_cases) == 3
    (dear,) = [one for one in comparisons.arm_cases if one.variant_key == fixture_variant_key(DEAR)]
    passed = dict(zip(dear.cases, dear.values["trial"][TRIAL_PASS_NAME], strict=True))
    assert passed["tc-0"] == (0.0, 1) and passed["tc-1"] == (1.0, 1)
    assert {FLOOR_COST_MEASURE, FIELD_COUNT_ERROR} <= set(dear.values["measure"])
    # An earlier build's bundle fingerprints alike, by both versions.
    without = aspect.model_copy(update={"multiple_comparisons": comparisons.model_copy(update={"arm_cases": []})})
    for like in (None, "v2:0"):
        assert evidence_digest(aspect.to_dict(), like=like) == evidence_digest(without.to_dict(), like=like)


def test_a_campaign_with_a_control_holds_no_arm_s_cases_and_compares_with_the_control_alone() -> None:
    trials = [(run, [result_of(run, index) for index in range(6)]) for run in map(control_run_of, ("base", "fast"))]
    bundle = campaign_over(trials)
    assert bundle.aspects[0].multiple_comparisons.arm_cases == []
    assert "arm_cases" not in bundle.aspects[0].multiple_comparisons.model_dump(mode="json")
    held = analyst_input(bundle)
    assert held.base_arm is not None and held.base_arm.role == "control"
    assert {contrast.control for contrast in held.every_contrast} == {"base"}


def test_each_arm_is_read_against_the_reference_untested_with_its_luck_and_range() -> None:
    held = analyst_input(no_control_bundle(cases=20))
    assert held.contrasts == [] and held.contrast_families == []
    assert {(one.arm, one.control) for one in held.every_contrast} == {(DEAR, FIRST), (LIKE, FIRST)}
    passed = _held(DEAR, TRIAL_PASS_NAME, held)
    assert passed.kind == "trial" and passed.delta == pytest.approx(-0.5) and passed.n_cases == 20
    # A choice is decided on every pair of its three arms, and a first look may spend half of the 5% (owner ruling,
    # 2026-12-24): six times its own luck.
    assert (
        passed.luck == pytest.approx(6 * 2.0 ** (1 - 10)) and passed.luck_range is not None and passed.luck_range[1] < 0
    )
    assert {(one.verdict, one.p_adjusted, one.interval) for one in held.every_contrast} == {("untested", None, None)}
    assert all("no control" in (one.reason or "") for one in held.every_contrast)
    # A measure with no better direction is described, as with a control.
    assert [one.measure for one in held.descriptive].count(FIELD_COUNT_ERROR) == 2
    assert FIELD_COUNT_ERROR not in {one.measure for one in held.exploratory}
    cost = held.cost_sources[ASPECT]
    assert cost[DEAR].candidate.change is not None and cost[FIRST].candidate.change is None


def test_a_pair_the_choice_is_decided_on_says_so_and_only_the_rest_are_leads() -> None:
    """A choice is decided on its arms' pass rates, two by two. Such a pair is called, so neither its reason nor its place
    in the listing may say it is a lead; its cost is one."""
    held = analyst_input(no_control_bundle(cases=20))
    passed, cost = _held(DEAR, TRIAL_PASS_NAME, held), _held(DEAR, FLOOR_COST_MEASURE, held)
    assert passed.luck_over and not passed.lead and cost.lead
    assert passed.reason == (
        "The campaign names no control: it is decided on the pass rate of every two arms, and this is one of those."
    )
    assert cost.reason == "The campaign names no control and is not decided on this comparison: a lead."

    listing = contrasts_list(held)
    standings = {(row.measure, row.standing) for row in listing.contrasts if row.arm.value == DEAR}
    assert {(TRIAL_PASS_NAME, "corrected"), (FLOOR_COST_MEASURE, "exploratory")} <= standings
    assert (FIELD_COUNT_ERROR, "descriptive") in standings


@pytest.mark.parametrize("why", ["unfinished", "late"])
def test_a_pair_held_back_says_that_nothing_is_claimed_of_it(why: str) -> None:
    """A version with a run to finish, or one named too late to count: its pair is neither called nor a lead."""
    bundle = no_control_bundle(cases=20)
    (aspect,) = bundle.aspects
    counted = VersionsCounted.model_validate({why: [fixture_variant_key(DEAR)]})
    waiting = bundle.model_copy(update={"aspects": [aspect.model_copy(update={"versions_counted": counted})]})
    held = analyst_input(waiting)
    passed = _held(DEAR, TRIAL_PASS_NAME, held)
    assert passed.luck_withheld == why and not passed.lead and passed.luck_over is None
    assert passed.reason == "The campaign names no control, and nothing is claimed of this comparison."
    (row,) = [one for one in contrasts_list(held, arm_filter=DEAR).contrasts if one.measure == TRIAL_PASS_NAME]
    assert row.standing == "corrected"


def test_the_comparisons_are_the_analyst_s_alone() -> None:
    bare = report_input(no_control_bundle())
    assert bare.every_contrast == [] and bare.caveats.stopped == []


def test_with_no_reference_every_pair_is_read_on_the_opening_measures() -> None:
    held = analyst_input(no_control_bundle(reference=False))
    assert held.base_arm is None
    assert {(one.arm, one.control) for one in held.every_contrast} == {(DEAR, FIRST), (LIKE, FIRST), (LIKE, DEAR)}
    assert {one.measure for one in held.every_contrast} == {TRIAL_PASS_NAME, FLOOR_COST_MEASURE}
    passed = [one for one in held.exploratory if one.measure == TRIAL_PASS_NAME and one.control == DEAR]
    assert [one.delta for one in passed] == [pytest.approx(0.5)]


@pytest.mark.parametrize(("arms", "pairs"), [(8, 28), (9, 8)])
def test_past_eight_arms_each_is_read_against_the_first_listed(arms: int, pairs: int) -> None:
    held = analyst_input(no_control_bundle(tuple(f"arm-{place}" for place in range(arms)), reference=False, cases=2))
    read = {(one.arm, one.control) for one in held.every_contrast}
    assert len(read) == pairs
    if pairs < arms:
        assert {control for _, control in read} == {"arm-0"}


# --- the keys and the listing ---------------------------------------------------------------------------------------


def test_a_key_reads_an_arm_against_the_reference_and_a_pair_names_both() -> None:
    held = analyst_input(no_control_bundle(cases=20))
    key = contrast_key(held, _held(DEAR, TRIAL_PASS_NAME, held))
    assert key == f"aspects.{ASPECT}.contrast.{DEAR}.{TRIAL_PASS_NAME}"
    assert (
        render(f"{{{key}.delta|abs}} points ({{{key}.luck|tag}})", {}, forms=PageForms.of(held)) == "50 points (shown)"
    )
    assert resolve(f"multiples.{DEAR}.{FLOOR_COST_MEASURE}", held).value == pytest.approx(2.0, abs=0.05)
    pairs = analyst_input(no_control_bundle(reference=False, cases=20))
    (one,) = [c for c in pairs.exploratory if (c.arm, c.control, c.measure) == (LIKE, DEAR, TRIAL_PASS_NAME)]
    named = contrast_key(pairs, one)
    assert named == f"aspects.{ASPECT}.contrast.{LIKE}.from.{DEAR}.{TRIAL_PASS_NAME}"
    assert render(f"{{{named}.verdict}}", {}, forms=PageForms.of(pairs)) == "shown better"


def test_the_listing_names_the_arm_each_is_read_against() -> None:
    listing = contrasts_list(analyst_input(no_control_bundle()), arm_filter=DEAR)
    assert {row.standing for row in listing.contrasts} == {"corrected", "exploratory", "descriptive"}
    assert {row.against.value for row in listing.contrasts if row.against is not None} == {FIRST}
    assert all(row.against is not None and row.figures for row in listing.contrasts)


#: What page one says of a best picked from several versions.
_BEST_OF = "The best of several versions usually looks a little better than it is."


# --- page one -------------------------------------------------------------------------------------------------------


def test_the_table_reads_against_the_reference_and_says_what_the_rest_came_to() -> None:
    held = analyst_input(no_control_bundle(cases=20))
    table = _table(held, arms=[DEAR], measures=[TRIAL_PASS_NAME, FLOOR_COST_MEASURE])
    assert table is not None and (table.control, table.arm) == (FIRST, DEAR)
    passed, cost = table.groups
    (row,) = passed.rows
    assert (row.control_value, row.value, row.so) == ("100%", "50%", f"{DEAR} shown worse")
    # A cent or more a reply reads per 1,000 too, the one unit the page's charts draw.
    assert cost.measure.endswith(", per 1,000 replies") and cost.rows[0].control_value.startswith("$2")
    small = " ".join(table.notes)
    assert f"Pass rate of the others against {FIRST}: {LIKE}, no clear difference." in small
    assert _BEST_OF not in small, f"{DEAR} is shown worse, which leaves one other in the running"


def test_a_best_is_said_to_be_flattered_only_where_several_versions_are_still_in_the_running() -> None:
    """The first arm fails a check the reference passes: once it is shown worse it is out, and one is left."""

    def table(luck: float, verdict: str) -> str:
        held = analyst_input(no_control_bundle())
        behind = [
            one.model_copy(update={"luck": luck, "verdict": verdict})
            if (one.arm, one.measure) == (DEAR, TRIAL_PASS_NAME)
            else one
            for one in held.exploratory
        ]
        found = _table(held.model_copy(update={"exploratory": behind}), arms=[DEAR], measures=[TRIAL_PASS_NAME])
        assert found is not None
        return " ".join(found.notes)

    assert _BEST_OF in table(0.06, "not_separated") and _BEST_OF not in table(0.05, "regressed")


def test_a_document_names_the_arm_its_table_reads_against_where_no_reference_is_marked() -> None:
    held = analyst_input(no_control_bundle(reference=False, cases=20))
    assert _table(held, arms=[LIKE], measures=[TRIAL_PASS_NAME]) is None
    # The pair is held the other way round: read from the named arm's side, its sign and values turn together.
    table = _table(held, arms=[FIRST], measures=[TRIAL_PASS_NAME], against=DEAR)
    assert table is not None and table.control == DEAR
    (row,) = table.groups[0].rows
    assert (row.control_value, row.value, row.so) == ("50%", "100%", f"{FIRST} shown better")


@pytest.mark.parametrize("reference", [True, False])
def test_the_table_says_how_big_a_gap_its_cases_could_miss_with_no_control(reference: bool) -> None:
    """Sized as a control's is, over the cases both arms ran and how far one case's change spreads between those two."""
    held = analyst_input(no_control_bundle(reference=reference, cases=20))

    def missed(arm: str, against: str) -> str:
        table = _table(held, arms=[arm], measures=[TRIAL_PASS_NAME], against=against)
        assert table is not None
        return table.missed

    said = missed(DEAR, FIRST)
    assert said.startswith("With this many cases, a real gap in pass rate smaller than about ")
    assert missed(FIRST, DEAR) == missed(DEAR, LIKE) == said, "whichever of the two the table reads against"
    assert not missed(LIKE, FIRST), "two arms that never parted on a case have no spread to size one by"

    (aspect,) = held.aspects
    unread = held.model_copy(update={"aspects": [aspect.model_copy(update={"pairs": []})]})
    table = _table(unread, arms=[DEAR], measures=[TRIAL_PASS_NAME], against=FIRST)
    assert table is not None and not table.missed


def _run_again(held: ReportInput, **apart: float) -> ReportInput:
    """The input with each named arm set up twice, its two copies' pass rates that far apart."""
    keys = {arm.id: arm.variant_key for arm in held.arms}
    checks = [
        Check.model_validate(
            {
                "instrument": "rig",
                "against": "identical_arms",
                "result": "undecided",
                "delta": delta,
                "reading": f"trial:{TRIAL_PASS_NAME}",
                "covers_arms": [keys[arm]],
            }
        )
        for arm, delta in apart.items()
    ]
    (aspect,) = held.aspects
    return held.model_copy(update={"aspects": [aspect.model_copy(update={"aa": checks})]})


def test_the_scale_names_the_arm_that_was_run_twice_and_only_one_the_table_holds() -> None:
    """With no control a check of the rig covers the arm it ran again, and no comparison holds it."""
    held = analyst_input(no_control_bundle())

    def small(**apart: float) -> str:
        table = _table(_run_again(held, **apart), arms=[DEAR], measures=[TRIAL_PASS_NAME])
        assert table is not None
        return " ".join(table.notes)

    assert f"{FIRST} run twice differed by 5 points." in small(**{FIRST: -0.05})
    assert f"{DEAR} run twice differed by 7 points." in small(**{DEAR: 0.07})
    # The arm the others are read against is the scale where both were run twice.
    assert f"{FIRST} run twice differed by 5 points." in small(**{DEAR: 0.07, FIRST: 0.05})
    assert "run twice" not in small(**{LIKE: 0.05}) and "run twice" not in small()


def test_a_comparison_turned_twice_is_itself() -> None:
    held = analyst_input(no_control_bundle())
    one = _held(DEAR, FLOOR_COST_MEASURE, held)
    (turned,) = read_from(held, [one], DEAR)
    assert (turned.arm, turned.control) == (FIRST, DEAR)
    assert turned.delta == pytest.approx(-float(one.delta or 0))
    assert turned.luck == one.luck and turned.luck_range is not None and turned.luck_range[1] < 0
    assert turned.turned().model_dump(exclude={"baseline"}) == one.model_dump(exclude={"baseline"})


def _faults(held: ReportInput, compare: dict[str, Any] | None) -> list[tuple[str, str]]:
    doc = ReportDoc.model_validate(
        {
            "schema": "report-doc/1",
            "story": "decision",
            "headline": "Nothing here settles the choice",
            "compare": compare,
            "recommends": [],
            "decision": [{"slot": "next", "text": "Run it again."}],
            "confidence": {"form": "low", "caveats": []},
            "claims": [
                {
                    "id": "one",
                    "weight": "lead",
                    "text": "The arms ran the same cases.",
                    "evidence": [
                        {
                            "block": "dot_interval",
                            "query": {
                                "source": "measures",
                                "aspect": ASPECT,
                                "measures": [FLOOR_COST_MEASURE],
                                "arms": [],
                                "strata": [],
                                "limit": 0,
                                "transform": "none",
                                "small_multiples_by": "none",
                            },
                            "reference": None,
                            "emphasis": "",
                            "caption": "What each reply cost.",
                        }
                    ],
                    "caveats": [],
                    "durable": True,
                }
            ],
            "explore": [],
            "omitted": [],
            "next": [],
            "method": [{"term": "Cases", "text": "Each arm ran the same cases.", "caveats": []}],
        }
    )
    return [(v.path, v.fault) for v in doc_verdicts(doc, held) if v.path.startswith(("compare", "also_tested"))]


def test_the_check_asks_for_the_table_the_pass_rate_and_an_arm_to_read_against() -> None:
    held, pairs = analyst_input(no_control_bundle()), analyst_input(no_control_bundle(reference=False))
    ((path, fault),) = _faults(held, None)
    assert path == "compare" and "no table" in fault
    assert _faults(held, {"arms": [DEAR], "measures": [TRIAL_PASS_NAME]}) == []
    ((path, fault),) = _faults(held, {"arms": [DEAR], "measures": [FLOOR_COST_MEASURE]})
    assert path == "compare.measures" and "picked for how it came out" in fault
    ((path, _),) = _faults(held, {"arms": [FIRST], "measures": [TRIAL_PASS_NAME]})
    assert path == "compare.arms[0]"
    ((path, _),) = _faults(pairs, {"arms": [LIKE], "measures": [TRIAL_PASS_NAME]})
    assert path == "compare.against"
    assert _faults(pairs, {"arms": [LIKE], "measures": [TRIAL_PASS_NAME], "against": DEAR}) == []


# --- too few cases --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("luck", "cases", "said"),
    [
        (1.0, 5, "only 5 cases, too few to tell"),
        (0.375, 5, "only 5 cases, too few to tell"),
        (0.0625, 5, "likely worse, not shown"),
        (0.375, 8, "no clear difference"),
        (1.0, 8, "no clear difference"),
        (1.0, None, "no clear difference"),
    ],
)
def test_a_gap_so_few_cases_could_never_have_shown_says_nothing(luck: float, cases: int | None, said: str) -> None:
    assert luck_verdict(luck, "", called=False, better=False, up=False, cases=cases) == said


def test_eight_cases_are_the_fewest_whose_luck_can_be_under_1_percent() -> None:
    assert [too_few_cases(cases) for cases in (1, 7, 8)] == [True, True, False]


def test_an_aspect_with_too_few_cases_is_one_line_under_the_table_unless_the_table_is_its() -> None:
    held = analyst_input(no_control_bundle())
    document = held.model_dump(mode="json", by_alias=True)
    small = dict(document["aspects"][0], id="small", name="small", scoreboard=None)
    row = {"ran": 5, "usable": 5, "passed": 0, "cases": 5}
    small["scoreboard"] = {arm: {**document["scoreboard"][arm], **row} for arm in document["scoreboard"]}
    document["aspects"].append(small)
    document["exploratory"].append(
        {
            **_held(DEAR, TRIAL_PASS_NAME, held).model_dump(mode="json"),
            **{"aspect": "small", "delta": 0.0, "luck": 1.0, "luck_range": None, "baseline": 0.0},
            **{"n_cases": 5, "baseline_n_cases": 5},
        }
    )
    table = _table(ReportInput.model_validate(document), arms=[DEAR], measures=[TRIAL_PASS_NAME])
    assert table is not None and [row.aspect for row in table.groups[0].rows] == [ASPECT.capitalize()]
    assert "Small: only 5 cases, too few to tell (every version passed 0 of 5)." in table.notes
    alone = analyst_input(no_control_bundle(cases=5))
    rows = _table(alone, arms=[LIKE], measures=[TRIAL_PASS_NAME])
    assert rows is not None and [row.so for row in rows.groups[0].rows] == ["only 5 cases, too few to tell"]


@pytest.mark.parametrize(("level", "delta", "gathered"), [(0.0, 0.0, True), (1.0, 0.0, True), (0.4, 0.2, False)])
def test_a_measure_every_arm_reads_at_one_end_of_on_few_cases_is_a_line_not_the_first_row(
    level: float, delta: float, gathered: bool
) -> None:
    held = analyst_input(no_control_bundle(cases=5))
    document = held.model_dump(mode="json", by_alias=True)
    for part in ("contrasts", "exploratory"):
        for contrast in document[part]:
            if contrast["measure"] == TRIAL_PASS_NAME:
                contrast.update(delta=delta, luck=1.0, luck_range=None, baseline=level)
    for board in (document["scoreboard"], *(one["scoreboard"] for one in document["aspects"] if one.get("scoreboard"))):
        for arm, row in board.items():
            row["passed"] = round(row["usable"] * (level + (delta if arm == DEAR else 0.0)))
    changed = ReportInput.model_validate(document)
    table = _table(changed, arms=[DEAR], measures=[TRIAL_PASS_NAME, FLOOR_COST_MEASURE])
    assert table is not None and len(table.groups) == (1 if gathered else 2)
    said = f"Pass rate on {ASPECT.capitalize()}: only 5 cases, too few to tell (every version passed "
    assert any(said in note for note in table.notes) is gathered
    assert any("5 cases tried" in note for note in table.notes) is gathered
    assert ("5 cases tried" in table.groups[0].head) is not gathered
    # Alone, it is the table: a page with no row at all says less.
    alone = _table(changed, arms=[DEAR], measures=[TRIAL_PASS_NAME])
    assert alone is not None and len(alone.groups[0].rows) == 1


# --- runs that stopped ----------------------------------------------------------------------------------------------


def _stopped(*held: dict[str, Any]) -> tuple[str, str]:
    given = analyst_input(no_control_bundle())
    caveats = given.caveats.model_copy(update={"stopped": [StoppedRuns.model_validate(one) for one in held]})
    read = given.model_copy(update={"caveats": caveats})
    look, forms = block_look(read, fact_arms(read)), PageForms.of(read)
    return stopped_said(read, look, forms), stopped_method(read, look, forms)


def test_what_stopped_is_one_line_on_what_is_missing_and_its_ids_are_method_s() -> None:
    runs = [{"run": f"id-{place}", "status": "budget_stopped", "ended_because": f"cap ${place}"} for place in range(4)]
    line, method = _stopped({"aspect": ASPECT, "runs": runs, "planned": 120, "missing": 1})
    assert line == "Four runs stopped at their cost cap; one result of 120 is missing."
    assert method.startswith(line) and "id-3 (cap $3)" in method and "resume" in method
    line, method = _stopped({"aspect": ASPECT, "runs": runs[:1], "planned": 120, "missing": 0})
    assert line == "" and "nothing is missing" in method and "resume" not in method
    line, _ = _stopped({"aspect": ASPECT, "runs": [{"run": "a", "status": "running"}]})
    assert line == "One run has not finished; how many results are missing is not known."
