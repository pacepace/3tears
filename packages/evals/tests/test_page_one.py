"""Page one of a written report: the comparison code draws, and the caveats code ranks, words and folds.

The evidence is Kairo's stored snapshot (a control and two candidates on one aspect) with what each test turns on
planted in it, so every rule is read on an input a campaign could hold and none on one campaign's names.

- **The table**: each value is the page's own spelling of the input's figure, the verdict is the luck's words, and a
  row with no figure or no luck states no verdict.
- **The order**: a caveat is placed by what it could do to the call, read off the arms and measures it touches.
- **One cause, one line**: criteria set late, and settings that changed together, each read as one sentence.
- **Every form says the same**: HTML, Markdown and the page text hold each part, and the HTML's fold is a
  ``<details>`` that needs no script.
"""

from __future__ import annotations

import copy
import html
import json
import re
from collections.abc import Callable
from functools import cache
from typing import Any

import pytest

from packages.evals.tests.report_doc_support import converted_doc, read_against_no_margin, snapshot_of
from threetears.evals.analysis.report.doc_page.build import build
from threetears.evals.analysis.report.doc_page.html import doc_page_html
from threetears.evals.analysis.report.doc_page.markdown import doc_page_markdown
from threetears.evals.analysis.report.doc_page.model import DocCompareRow, DocPage
from threetears.evals.analysis.report.doc_page.prose import split_sentences
from threetears.evals.analysis.report.doc_page.store import doc_verdicts
from threetears.evals.analysis.report.doc_page.text import above_appendix_text, doc_page_text
from threetears.evals.analysis.report.doc_page.words import APPENDIX_TITLE, SURE_SAID
from threetears.evals.analysis.report.figure_keys import render
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.luck_words import LUCK_UNKNOWN, how_to_read_luck, shown_means
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.kernel.report_doc import ReportDoc

_KAIRO = "prototype3/kairo"
_LEAD = "character adherence (v2)"

#: Kairo's arms: the control, and its two candidates.
_CONTROL, _QWEN, _OTHER = "September", "qwen3.8-flash", "1017"

_Change = Callable[[dict[str, Any]], None]


@cache
def _raw_input() -> str:
    return ReportInput.model_validate(snapshot_of(_KAIRO).report_input).model_dump_json(by_alias=True)


def _page(doc_change: _Change | None = None, input_change: _Change | None = None) -> DocPage:
    held = ReportInput.model_validate_json(_raw_input()).model_dump(mode="json", by_alias=True)
    doc = converted_doc(_KAIRO)
    if input_change is not None:
        input_change(held)
    if doc_change is not None:
        doc_change(doc)
    return build(ReportDoc.model_validate(doc), ReportInput.model_validate(held), strict=False)


def _comparing(arms: list[str], measures: list[str]) -> _Change:
    def change(doc: dict[str, Any]) -> None:
        doc["compare"] = {"arms": arms, "measures": measures}

    return change


def _rows(page: DocPage) -> list[DocCompareRow]:
    assert page.compare is not None
    return [row for group in page.compare.groups for row in group.rows]


def _contrast(arm: str, measure: str, luck: float | None, delta: float, aspect: str = _LEAD) -> dict[str, Any]:
    return {
        "arm": arm,
        "control": _CONTROL,
        "kind": "measure",
        "measure": measure,
        "aspect": aspect,
        "verdict": "not_separated",
        "delta": delta,
        **({} if luck is None else {"luck": luck}),
    }


def _another_aspect(held: dict[str, Any], aspect: str) -> None:
    """The lead aspect's figures again, on another: its board, which an input keeps at its top for the lead alone."""
    held["aspects"].append(
        copy.deepcopy(held["aspects"][0])
        | {"id": aspect, "name": None, "asked": True, "scoreboard": held["scoreboard"]}
    )


def _body(page: DocPage) -> str:
    """The HTML page without its styles, whose comments are no reader's."""
    return doc_page_html(page).split("</style>")[-1]


def _luck(arm: str, luck: float | None, delta: float) -> _Change:
    """Kairo's pass-rate contrast for one arm, its luck and change replaced, and read against no margin."""

    def change(held: dict[str, Any]) -> None:
        read_against_no_margin(held)
        for contrast in held["contrasts"]:
            if (contrast["arm"], contrast["measure"]) == (arm, "passed"):
                contrast.pop("luck", None)
                contrast["delta"] = delta
                if luck is not None:
                    contrast["luck"] = luck

    return change


def _check(apart: float) -> dict[str, Any]:
    """An A/A check of the control set up twice, which speaks for both candidates' comparisons with it."""
    return {
        "instrument": "rig",
        "against": "identical_arms",
        "result": "undecided",
        "delta": apart,
        "covers_arms": [_QWEN, _OTHER],
    }


# --- the comparison table ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("luck", "delta", "said", "so", "strength"),
    [
        (0.0004, -0.08, "under 0.1% of the time", "1017 shown worse", "shown"),
        (0.05, -0.03, "5% of the time", "1017 shown worse", "shown"),
        (0.0501, -0.03, "6% of the time", "1017 likely worse, not shown", "likely"),
        (0.2, -0.02, "20% of the time", "no clear difference", "chance"),
        # Over the campaign's sixteen comparisons a figure past half is a bound that stops at 1, so no share is said.
        (1.0, 0.0, "often", "no clear difference", "chance"),
    ],
)
def test_a_row_says_its_luck_and_what_it_comes_to(luck: float, delta: float, said: str, so: str, strength: str) -> None:
    (row,) = _rows(_page(_comparing([_OTHER], ["passed"]), _luck(_OTHER, luck, delta)))

    assert (row.control_value, row.value) == ("85.3%", "82.3%"), "the options table's own spelling of each rate"
    assert (row.luck, row.so, row.strength) == (said, so, strength)


def test_a_contrast_with_no_luck_gives_the_engine_s_verdict_and_range_and_the_page_explains_no_luck() -> None:
    """The arms were not paired case by case: the figure is not measured, and what the engine's own test came to is
    said with its range rather than denied. Luck is then no guide to how sure the call is, so the page says that."""
    page = _page(_comparing([_OTHER], ["passed"]), _luck(_OTHER, None, -0.03))
    (row,) = _rows(page)

    assert (row.luck, row.so, row.strength) == (LUCK_UNKNOWN, "undecided (-7.4 to +2.6 pts)", "none")
    assert page.compare is not None and "Luck" not in " ".join(page.compare.notes)
    assert page.confidence.sure == SURE_SAID["high_if_immaterial"]
    assert _page(_comparing([_OTHER], ["passed"])).confidence.sure == "", "the table's luck says it, gap by gap"


def test_luck_withheld_for_unequal_repeats_is_explained_once_under_the_table() -> None:
    def withheld(held: dict[str, Any]) -> None:
        for contrast in held["contrasts"]:
            contrast.pop("luck", None)
            contrast.update(luck_withheld="repeats", luck_range=None)

    page = _page(_comparing([_QWEN, _OTHER], ["passed"]), withheld)

    assert [row.luck for row in _rows(page)] == [LUCK_UNKNOWN] * 2
    assert page.compare is not None
    said = "No luck figure for Character adherence (v2): the two ran different numbers of repeats."
    assert [note for note in page.compare.notes if "repeats" in note] == [said]


def test_under_the_table_one_line_says_what_its_drawn_line_and_luck_are_then_the_scale() -> None:
    """It opens on the fact, with no lead-in. How far the control run twice read apart is the scale a reader weighs a
    gap by: a range over the aspects, its unit once. What a pass is and what each rate stands on head its columns: the
    cases and how often each was tried, never their product, which reads as that many separate cases."""

    def twice(held: dict[str, Any]) -> None:
        _another_aspect(held, "arrival")
        found = [c for c in held["contrasts"] if (c["arm"], c["measure"]) == (_OTHER, "passed")]
        found.append({**found[0], "aspect": "arrival"})
        held["contrasts"].append(found[1])
        for contrast, apart in zip(found, (-0.03, 0.07), strict=True):
            contrast["aa"] = _check(apart)

    once, scaled = _page(_comparing([_OTHER], ["passed"])), _page(_comparing([_OTHER], ["passed"]), twice)
    line = (
        "The magenta line is the change's likely range (adjusted for 16 comparisons); the upright line is no change. "
        f"{how_to_read_luck(16, rereads=True)}"
    )
    # Kairo's aspect and control were set after its first results, so how often luck would show a gap is not known.
    promised = shown_means(None, fewest=299, unknown="chosen")

    assert once.compare is not None and once.compare.notes == [line, promised]
    assert once.compare.groups[0].head == "Passed every check, 299 cases tried 3 times each"
    assert scaled.compare is not None
    assert scaled.compare.notes == [f"{line} {_CONTROL} run twice differed by 3.0 to 7.0 points.", promised]
    drawn = doc_page_html(scaled)
    assert drawn.count('<p class="how">') == 2 and "How to read" not in drawn


def test_every_figure_on_page_one_s_table_is_the_appendix_s_for_that_arm_aspect_and_measure() -> None:
    """Round B's character cost read $1.76 on page one and $1.69 in the appendix: a comparison counts each shared case
    once, and three trials had returned no cost. One arm has one figure on the page."""

    def trials_lost(held: dict[str, Any]) -> None:
        for contrast in held["contrasts"]:
            # The comparison's own level, a little off the arms' figures, over every case each of them covers.
            contrast.update(baseline=(contrast.get("baseline") or 0.5) * 1.04, baseline_n_cases=299)

    measures = ["passed", "production_replicating_cost"]
    page = _page(_comparing([_QWEN, _OTHER], measures), trials_lost)
    assert page.compare is not None and [len(group.rows) for group in page.compare.groups] == [2, 2]
    record = doc_page_text(page).split(APPENDIX_TITLE)[1]
    arms: dict[str, str] = {}
    for line in (line for line in record.splitlines() if line.startswith("|") and " · " in line[:20]):
        name = line.split("|")[1].split(" · ")[-1].strip()
        arms[name] = f"{arms.get(name, '')}\n{line}"
    for group in page.compare.groups:
        for row in group.rows:
            assert row.over == ""
            for arm, value in ((_CONTROL, row.control_value), (row.arm, row.value)):
                assert re.search(rf"(?<![\d.]){re.escape(value)}(?![\d.])", arms[arm]), (arm, group.measure, value)


@pytest.mark.parametrize("why", ["cases one arm never returned", "the figures run the other way"])
def test_a_row_whose_own_figures_would_mislead_is_over_the_shared_cases_and_says_so(why: str) -> None:
    def misleading(held: dict[str, Any]) -> None:
        contrast = next(c for c in held["contrasts"] if (c["arm"], c["measure"]) == (_OTHER, "passed"))
        shared = 280 if why == "cases one arm never returned" else 299
        contrast.update(baseline=0.8, baseline_n_cases=shared, delta=-0.03 if shared == 280 else 0.05, luck=0.004)

    page = _page(_comparing([_OTHER], ["passed"]), misleading)
    (row,) = _rows(page)

    one_side = why == "cases one arm never returned"
    assert (row.control_value, row.value) == ("80.0%", "77.0%" if one_side else "85.0%")
    assert row.over == f"over the {280 if one_side else 299} cases both ran"
    for form in (doc_page_html(page), doc_page_markdown(page), above_appendix_text(page)):
        assert row.over in form


@pytest.mark.parametrize(
    ("delta", "lost", "said"),
    [
        (
            0.05,
            (0, 60),
            "60 of 1017's 897 trials were not graded, and none of September's. If they failed, 1017 passes 82.3%, not "
            "88.2%.",
        ),
        (
            -0.05,
            (60, 0),
            "60 of September's 897 trials were not graded, and none of 1017's. If they failed, September passes 85.3%, "
            "not 91.4%.",
        ),
        (0.05, (60, 60), None),
        (0.05, (60, 0), None),
        (-0.05, (0, 60), None),
    ],
    ids=["better", "worse", "as many each", "the other lost more", "the one called worse lost more"],
)
def test_a_call_that_favours_the_version_that_lost_more_trials_says_what_they_could_have_been(
    delta: float, lost: tuple[int, int], said: str | None
) -> None:
    def losing(held: dict[str, Any]) -> None:
        _luck(_OTHER, 0.004, delta)(held)
        for arm, count in zip((_CONTROL, _OTHER), lost, strict=True):
            row = held["scoreboard"][arm]
            row.update(usable=row["ran"] - count, lost={"infra": count} if count else {})

    page = _page(_comparing([_OTHER], ["passed"]), losing)
    (row,) = _rows(page)
    assert row.shown and row.so == f"1017 shown {'better' if delta > 0 else 'worse'}"
    for form in (doc_page_html(page), doc_page_markdown(page), above_appendix_text(page)):
        assert "If they failed, " not in form if said is None else said in html.unescape(form)


def test_a_long_table_names_the_rows_luck_gives_at_least_half_the_time_in_one_line() -> None:
    """Five aspects by two arms: past eight rows, the arms on which luck gives the gap half the time or more are named
    by aspect, and one that reads "no clear difference" under that keeps its row and its figure. At eight or fewer every
    row is drawn."""

    def aspects(count: int, *, first: float = 0.7) -> _Change:
        def change(held: dict[str, Any]) -> None:
            read_against_no_margin(held)
            passed = [c for c in held["contrasts"] if c["measure"] == "passed"]
            for at in range(1, count):
                _another_aspect(held, f"place {at}")
                luck = first if at == 1 else 0.7
                held["contrasts"] += [{**c, "aspect": f"place {at}", "luck": luck} for c in passed]

        return change

    comparing = _comparing([_QWEN, _OTHER], ["passed"])
    short, long = _page(comparing, aspects(4)), _page(comparing, aspects(5))

    assert short.compare is not None and long.compare is not None
    assert len(_rows(short)) == 8 and short.compare.groups[0].quiet == ""
    assert [(row.aspect, row.arm) for row in _rows(long)] == [
        ("Character adherence (v2)", _QWEN),
        ("Character adherence (v2)", _OTHER),
    ]
    both = f"({_QWEN} and {_OTHER})"
    places = f"Place 1 {both}, Place 2 {both}, Place 3 {both} and Place 4 {both}"
    said = (
        "Left out here: {places}, where luck alone would give each gap at least half the time. The full results give "
        "each figure and how big a difference could still be."
    )
    assert long.compare.groups[0].quiet == said.format(places=places)
    for form in (html.unescape(doc_page_html(long)), doc_page_markdown(long), above_appendix_text(long)):
        assert "Left out here: Place 1" in form and "Place 4" in form

    under = _page(comparing, aspects(5, first=0.4951))
    assert under.compare is not None
    kept = [(row.arm, row.luck, row.so) for row in _rows(under) if row.aspect == "Place 1"]
    assert kept == [(arm, "49% of the time", "no clear difference") for arm in (_QWEN, _OTHER)]
    assert under.compare.groups[0].quiet == said.format(places=places.removeprefix(f"Place 1 {both}, "))


def test_an_arm_that_did_not_run_on_an_aspect_says_so_and_an_aspect_nobody_was_read_on_has_no_row() -> None:
    def second(held: dict[str, Any]) -> None:
        board = {_CONTROL: held["scoreboard"][_CONTROL]}
        held["aspects"].append({"id": "arrival", "asked": True, "readings": [], "scoreboard": board})
        held["aspects"].append({"id": "queue", "asked": True, "readings": [], "scoreboard": {}})

    rows = {row.aspect: row for row in _rows(_page(_comparing([_OTHER], ["passed"]), second))}

    assert list(rows) == ["Character adherence (v2)", "Arrival"]
    assert (rows["Arrival"].control_value, rows["Arrival"].value) == ("85.3%", "not run")
    assert (rows["Arrival"].luck, rows["Arrival"].so) == ("", "not compared")


def test_two_measures_are_two_groups_each_naming_its_unit_once_and_money_spent_says_how_much_more() -> None:
    def costed(held: dict[str, Any]) -> None:
        held["exploratory"] = [_contrast(_OTHER, "production_replicating_cost", 0.0001, 0.0005)]
        held["contrasts"] = [row for row in held["contrasts"] if row["measure"] != "production_replicating_cost"]

    page = _page(_comparing([_OTHER], ["passed", "production_replicating_cost"]), costed)
    assert page.compare is not None
    passed, cost = page.compare.groups

    assert (passed.measure, cost.measure) == ("Pass rate", "Production cost, per 1,000 replies")
    (row,) = cost.rows
    assert re.fullmatch(r"\$[\d.]+", row.control_value) and re.fullmatch(r"\$[\d.]+", row.value)
    assert re.fullmatch(r"costs [\d.]+(×|%) (as much|more) \((shown|likely, not shown)\)", row.so), row.so
    drawn = doc_page_html(page).split('data-part="compare"')[1].split("</table>")[0]
    assert drawn.count('scope="colgroup"') == 2 and drawn.count("per 1,000 replies") == 1


def test_two_arms_each_name_their_row_and_one_arm_heads_its_column() -> None:
    two, one = _page(_comparing([_QWEN, _OTHER], ["passed"])), _page(_comparing([_OTHER], ["passed"]))

    drawn = [doc_page_html(page).split('data-part="compare"')[1].split("</table>")[0] for page in (two, one)]
    assert [re.sub("<[^>]+>", " ", head).split() for head in re.findall(r'<th scope="row">.*?</th>', drawn[0])] == [
        [_QWEN],
        [_OTHER],
    ]
    (block,) = re.findall(r'<th scope="rowgroup".*?</th>', drawn[0])
    said = " ".join(re.sub("<[^>]+>", " ", block).split())
    assert said == f"Character adherence (v2) Against {_CONTROL}: 85.3%", "its figure once, over the block"
    assert f">{_OTHER}</th>" in drawn[1].split("</thead>")[0] and ">Candidate</th>" in drawn[0].split("</thead>")[0]


# --- the caveats' order --------------------------------------------------------------------------------------------


def _conditions(*caveats: tuple[str, str], claim: tuple[str, ...] = ()) -> _Change:
    """A confidence holding these caveats alone, each its id and condition, ``claim`` named beside the lead claim."""

    def change(doc: dict[str, Any]) -> None:
        doc["confidence"]["caveats"] = [
            {
                "id": caveat,
                "material_if": condition,
                **({"label": caveat.removeprefix("analyst:").capitalize()} if caveat.startswith("analyst:") else {}),
            }
            for caveat, condition in caveats
        ]
        doc["claims"][0]["caveats"] = list(claim)

    return change


def _settings(**by_arm: dict[str, str]) -> _Change:
    def change(held: dict[str, Any]) -> None:
        for arm in held["arms"]:
            arm["settings"].update(by_arm.get(arm["id"].replace(".", "_").replace("-", "_"), {}))
        held["caveats"]["confounds"] = {"model": "a lever", "routing": "a lever"}
        for contrast in held["contrasts"]:
            contrast["confounds"] = []

    return change


def test_the_unchecked_judge_leads_where_a_compared_measure_is_judged_and_sinks_where_none_is() -> None:
    """The pass rate counts judged dimensions; the production cost is read by code, whoever the judge is."""
    caveats = _conditions(("late:aspect", "it was picked late"), ("judge_uncalibrated", "it favours one arm"))

    def judged(doc: dict[str, Any]) -> None:
        caveats(doc)
        _comparing([_OTHER], ["passed"])(doc)

    def read_by_code(doc: dict[str, Any]) -> None:
        caveats(doc)
        _comparing([_OTHER], ["production_replicating_cost"])(doc)

    leads, rest = (lambda page: (page.confidence.leads, page.confidence.rest))(_page(judged))
    late = "One choice was made after the results were in: which aspects to test"
    assert [line.label for line in leads] == ["We have no record of a person checking the judge's scoring"]
    assert [line.label for line in rest] == [late]

    leads, rest = (lambda page: (page.confidence.leads, page.confidence.rest))(_page(read_by_code))
    assert [line.label for line in leads] == [late], "nothing could reverse the call"
    assert [line.label for line in rest] == ["We have no record of a person checking the judge's scoring"]


def test_settings_that_changed_together_on_an_arm_page_one_leaves_out_are_one_line_that_sinks() -> None:
    """qwen3.8-flash ran another model and another routing; 1017 another model alone, which is what its comparison
    tests. Comparing 1017, the tangle is qwen's; comparing qwen, it could reverse the call."""
    settings = _settings(qwen3_8_flash={"routing": "pinned"})
    caveats = _conditions(("confound:model", "it is weighed"), ("confound:routing", "it is weighed"))

    def doc(arm: str) -> _Change:
        def change(raw: dict[str, Any]) -> None:
            caveats(raw)
            raw["recommends"] = []
            _comparing([arm], ["passed"])(raw)

        return change

    aside = _page(doc(_OTHER), settings).confidence
    assert aside.leads == []
    (line,) = aside.rest
    assert (line.label, line.text) == ("qwen3.8-flash only: model and routing changed together", "it is weighed")

    page = _page(doc(_QWEN), settings)
    (lead,) = page.confidence.leads
    assert lead.label == "Model and routing changed together on qwen3.8-flash"
    assert (page.strip[-1].text, lead.text) == ("If it is weighed.", ""), "said once, as what would change the call"


def test_what_differed_unasked_is_said_in_plain_words_with_why_it_matters() -> None:
    """The input names it ``observed:reasoning_ratio``; a reader is told what that is and what it could do."""
    landed = _conditions(("confound:observed:reasoning_ratio", "1017 comes back into the choice"))

    held = _page(landed).confidence

    assert [line.label for line in (*held.leads, *held.rest)] == [
        "The share of output spent reasoning also differed on 1017, so part of any difference may come from that"
    ]


def test_an_analyst_s_caveat_is_ranked_by_the_claim_it_is_named_beside() -> None:
    """Beside evidence on a compared arm and measure it could reverse the call; beside other evidence it is of the
    rest; beside none it bears on the call as a whole."""

    def placed(measures: list[str], claim: tuple[str, ...]) -> tuple[list[str], list[str]]:
        def change(doc: dict[str, Any]) -> None:
            _conditions(("late:aspect", "a"), ("analyst:hosts", "b"), claim=claim)(doc)
            _comparing([_OTHER], ["passed"])(doc)
            for evidence in doc["claims"][0]["evidence"]:
                evidence["query"].update(measures=measures, arms=[])

        confidence = _page(change).confidence
        return [line.label for line in confidence.leads], [line.label for line in confidence.rest]

    late = "One choice was made after the results were in: which aspects to test"
    assert placed(["passed"], ("analyst:hosts",)) == (["Hosts"], [late])
    assert placed(["production_replicating_cost"], ("analyst:hosts",)) == ([late], ["Hosts"])
    assert placed(["production_replicating_cost"], ()) == ([late], ["Hosts"])


def test_at_most_two_caveats_lead_and_the_rest_are_counted_in_every_form() -> None:
    names = ("one", "two", "three", "four")
    ids = tuple(f"analyst:{name}" for name in names)

    def change(doc: dict[str, Any]) -> None:
        _conditions(*((caveat, f"{caveat[8:]} holds") for caveat in ids), claim=ids)(doc)
        _comparing([_OTHER], ["passed"])(doc)
        doc["claims"][0]["evidence"][0]["query"].update(measures=["passed"], arms=[])

    page = _page(change)
    assert [line.label for line in page.confidence.leads] == ["One", "Two"]
    written, markdown, text = _body(page), doc_page_markdown(page), above_appendix_text(page)
    for form in (written, markdown, text):
        # Each could reverse the call, so the fold does not call the ones it holds smaller.
        assert "2 more caveats" in form and "smaller" not in form
        assert form.index("If one holds.") < form.index("Two, which matters") < form.index("2 more caveats")
        assert form.index("2 more caveats") < form.index("Three")
    static = doc_page_html(page, static=True)
    for drawn in (written, static, markdown):
        fold = drawn.split("2 more caveats")[0].rsplit("<", 1)[1] + drawn.split("2 more caveats</summary>")[1]
        assert fold.startswith("summary>") and "Four" in fold.split("</details>")[0]
    assert "<details open" not in written


def _clearing(*criteria: tuple[str, float]) -> _Change:
    """Gates every arm clears: on the pass rate's own line, whose interval then crosses it, or on a cost with none."""

    def change(held: dict[str, Any]) -> None:
        for measure in held["measures"].values():
            for stat in measure["per_arm"].values():
                stat.update(ci=None, half_width=None)
        held["criteria"] = [
            {
                "id": name,
                "kind": "gate",
                "measure": "production_replicating_cost",
                "direction": "lower_is_better",
                "threshold": threshold,
                "scope": "overall",
                "label": name.capitalize(),
            }
            for name, threshold in criteria
        ]

    return change


def test_a_gate_cleared_on_its_line_leads_before_the_judge_and_is_said_as_a_person_would() -> None:
    def doc(raw: dict[str, Any]) -> None:
        _conditions(("judge_uncalibrated", "it favours one arm"), ("point_estimate:budget", "it is over"))(raw)
        _comparing([_OTHER], ["passed"])(raw)

    leads = _page(doc, _clearing(("budget", 0.01))).confidence.leads

    assert [line.label for line in leads] == [
        "September, qwen3.8-flash and 1017 clear the line for “Budget”, but nothing measured how firmly",
        "We have no record of a person checking the judge's scoring",
    ]


def test_a_caveat_landed_only_on_a_claim_is_ranked_and_a_claim_repeats_none_page_one_says() -> None:
    """The judge is named beside a claim alone, with no condition of its own: it still leads, with code's condition,
    and the claim it was landed on does not say it again. One the page folds is said beside the first claim it
    qualifies, and beside no later one."""

    def doc(raw: dict[str, Any]) -> None:
        _conditions(("late:aspect", "it was picked late"), claim=("judge_uncalibrated", "late:aspect"))(raw)
        raw["claims"][1]["caveats"] = ["judge_uncalibrated", "late:aspect"]
        _comparing([_OTHER], ["passed"])(raw)

    page = _page(doc)
    (lead,) = page.confidence.leads

    assert (lead.label, lead.text) == (
        "We have no record of a person checking the judge's scoring",
        "the judge favours one arm",
    )
    late = "One choice was made after the results were in: which aspects to test"
    assert [claim.caveats for claim in page.claims[:2]] == [[late], []]


# --- the caveats' words --------------------------------------------------------------------------------------------


def test_criteria_set_late_are_one_sentence_naming_each_with_its_aspects() -> None:
    def late(held: dict[str, Any]) -> None:
        held["aspects"].append({"id": "arrival", "asked": True, "readings": []})
        held["caveats"]["late_criteria"] = [
            {"criterion": "aspect", "set_at": "1 Dec 2026", "aspects": [_LEAD]},
            {"criterion": "control", "set_at": "1 Dec 2026"},
        ]

    page = _page(
        _conditions(("late:aspect", "only if picked for it."), ("late:control", "if another were named")), late
    )
    (line,) = [*page.confidence.leads, *page.confidence.rest]

    assert line.label == (
        "Two choices were made after the results were in: which aspects to test (character adherence (v2)) and what to "
        "compare against"
    )
    assert line.text == "picked for it, or if another were named", "each condition finishes the page's own sentence"


def test_a_condition_reads_as_one_sentence_with_its_fact_in_every_form() -> None:
    """An entry says what would change the call here, so the caveat's own condition stays with the caveat."""

    def said_apart(doc: dict[str, Any]) -> None:
        _conditions(("judge_uncalibrated", "Only if it favours one arm."))(doc)
        _entries("where_it_flips")(doc)

    page = _page(said_apart)
    said = "e have no record of a person checking the judge's scoring, which matters if it favours one arm."

    plain = html.unescape(re.sub(r"<[^>]+>", "", doc_page_html(page)))
    # In a column of its own beside its label on the page, so it opens as a sentence; run in after its bold lead-in in
    # Markdown, where its first word no longer opens one.
    assert f"Before relying on this:W{said}" in plain
    assert f"**Before relying on this:** w{said}" in doc_page_markdown(page)
    assert f"- W{said}" in above_appendix_text(page)


def test_low_confidence_is_said_under_the_headline_and_the_other_forms_with_the_caveats() -> None:
    def form(name: str) -> str:
        def change(doc: dict[str, Any]) -> None:
            doc["confidence"]["form"] = name

        return above_appendix_text(_page(change))

    low, open_ = form("low"), form("high_if_immaterial")
    assert low.index("Low confidence") < low.index("How sure") < low.index("Passed every check")
    assert "Low confidence" not in open_ and "The answer stands" not in low
    assert "High, " not in low + open_, "the table's luck says how sure"
    assert open_.index("Before relying on this") < open_.index("The answer stands if none of these turns out to matter")
    assert "aren't material" not in low + open_


# --- the page's order and its claims -------------------------------------------------------------------------------


def test_a_page_with_no_caveat_and_no_table_prints_no_empty_part() -> None:
    def bare(doc: dict[str, Any]) -> None:
        doc["confidence"] = {"form": "high", "caveats": []}
        doc["compare"] = doc["also_tested"] = None
        for claim in doc["claims"]:
            claim["caveats"] = []

    page = _page(bare)
    drawn = _body(page)

    for form in (drawn, doc_page_markdown(page), above_appendix_text(page)):
        assert "Before relying on this" not in form and "caveats" not in form.split(page.claims[0].text)[0].lower()
        assert SURE_SAID["high"] in form, "no table says how sure, so the page does"
    assert "<ul></ul>" not in drawn and "<details><summary></summary>" not in drawn and 'data-part="also"' not in drawn


def test_a_writer_s_line_takes_its_own_direction() -> None:
    """A report may be written in a script read right to left; each line of prose sets its own direction."""
    drawn = doc_page_html(_page())

    assert re.search(r'<h1 dir="auto">', drawn) and re.search(r'<h2 dir="auto">', drawn)
    entries = re.findall(r"<div data-slot=.*?</div>", drawn)
    assert entries and all('<dt dir="auto">' in entry and '<dd dir="auto">' in entry for entry in entries)
    assert re.search(r'<dt dir="auto">Before relying on this<.*?</dt><dd dir="auto">', drawn)


def test_page_one_reads_in_one_order_in_every_form() -> None:
    def said(doc: dict[str, Any]) -> None:
        doc["also_tested"] = "Another arm was also tested."
        _conditions(("judge_uncalibrated", "it favours one arm"), ("late:aspect", "it was picked late"))(doc)
        doc["decision"] = [
            {"slot": "what_explains_it", "title": "Why it costs more:", "text": "it answers at length."},
            {"slot": "against_it", "text": "it wanders."},
        ]

    page = _page(said)
    order = ["Keep September", "What to do", "How sure", "What switching costs", "What would change this"]
    order += [
        "Passed every check",
        "of the time",
        how_to_read_luck(16, rereads=True),
        shown_means(None, fewest=299, unknown="chosen"),
        "Another arm was also tested",
    ]
    # What is lost comes before what explains it, whatever order the document names them in: it is the headline's reason.
    order += [
        "What switching from September would change",
        "What gets worse:",
        "Why it costs more:",
        "Before relying on this",
        "smaller caveat",
        page.claims[0].text,
    ]
    plain = html.unescape(re.sub(r"<[^>]+>", "", doc_page_html(page).split("<body>")[1]))
    for form in (plain, doc_page_markdown(page).replace("**", ""), above_appendix_text(page)):
        # The strip says a figure too: the one here is the table's.
        table = form.index("Passed every check")
        places = [form.index(part, table if part == "of the time" else 0) for part in order]
        assert places == sorted(places)
        assert "Why it costs more::" not in form


def _entries(*slots: str) -> _Change:
    def change(doc: dict[str, Any]) -> None:
        doc["decision"] = [{"slot": slot, "text": f"It says {slot.replace('_', ' ')}."} for slot in slots]

    return change


def _no_control(held: dict[str, Any]) -> None:
    for arm in held["arms"]:
        if arm.get("role") == "control":
            arm.update(role="challenger", reference=True)


def _named_by_the_document(change: _Change) -> _Change:
    """A campaign that names no control and marks no reference, so its document says which arm the table reads against."""

    def unmarked(held: dict[str, Any]) -> None:
        change(held)
        for arm in held["arms"]:
            arm.update(role="challenger", reference=False)

    return unmarked


def _against_september(doc: dict[str, Any]) -> None:
    doc["recommends"] = []
    doc["compare"] = {"arms": [_OTHER], "measures": ["passed"], "against": _CONTROL}


def _caveat_labels(page: DocPage) -> list[str]:
    return [line.label for line in (*page.confidence.leads, *page.confidence.rest)]


def test_with_no_control_the_setting_compared_is_no_caveat_and_one_on_some_arms_names_them() -> None:
    """1017 runs another model than September, which is the comparison; qwen3.8-flash another model at another host,
    reasoning far less. Mutation checked: reading the settings against the reference alone prints "Model also differed
    between the arms"."""

    def held(raw: dict[str, Any]) -> None:
        _settings(qwen3_8_flash={"routing": "pinned"})(raw)
        raw["caveats"]["confounds"]["observed:reasoning_ratio"] = "a covariate"
        shares = {_CONTROL: 0.6, _OTHER: 0.7, _QWEN: 0.3}
        for arm in raw["arms"]:
            arm["reasoning_ratio"] = shares[arm["id"]]

    def doc(*settings: str) -> _Change:
        def change(raw: dict[str, Any]) -> None:
            _conditions(*((f"confound:{one}", "it is weighed") for one in settings))(raw)
            _against_september(raw)

        return change

    all_three = _caveat_labels(_page(doc("model", "routing", "observed:reasoning_ratio"), _named_by_the_document(held)))
    (line,) = all_three
    assert line.startswith("qwen3.8-flash only: ") and "between the arms" not in line
    assert "model and routing changed together" in line and "the share of output spent reasoning also differed" in line


@pytest.mark.parametrize("compared", [True, False])
def test_a_model_that_is_all_that_moved_is_never_a_caveat_and_no_document_need_list_it(compared: bool) -> None:
    """Whether or not the document says which arm the table reads the others against."""
    model_alone = _named_by_the_document(_settings())

    def doc(*landed: str) -> _Change:
        def change(raw: dict[str, Any]) -> None:
            _conditions(*((one, "it is weighed") for one in landed), claim=landed)(raw)
            _against_september(raw)
            if not compared:
                raw["compare"] = None

        return change

    page = _page(doc("confound:model", "no_control"), model_alone)
    assert _caveat_labels(page) == ["No arm is the control"]
    assert "Model also differed" not in doc_page_markdown(page)
    assert not _left_out(doc("no_control"), model_alone, "confound:model")


def _left_out(doc_change: _Change, input_change: _Change, caveat: str) -> bool:
    """Whether the check on a draft asks for the caveat."""
    raw = ReportInput.model_validate_json(_raw_input()).model_dump(mode="json", by_alias=True)
    doc = converted_doc(_KAIRO)
    input_change(raw)
    doc_change(doc)
    verdicts = doc_verdicts(ReportDoc.model_validate(doc), ReportInput.model_validate(raw))
    return any("leaves out the caveat" in verdict.fault and repr(caveat) in verdict.fault for verdict in verdicts)


def test_a_pick_is_called_the_best_of_several_only_where_the_page_picks_one() -> None:
    def picking(arm: str | None, slot: str = "watch", *, landed: bool = True) -> _Change:
        def change(raw: dict[str, Any]) -> None:
            _conditions(*([("best_of_n", "it is weighed")] if landed else []))(raw)
            _against_september(raw)
            _entries(slot)(raw)
            raw["recommends"] = [arm] if arm is not None else []

        return change

    none_marked = _named_by_the_document(_settings())
    said = ["The pick is the best of several candidates"]
    assert _caveat_labels(_page(picking(_OTHER), none_marked)) == said
    assert _caveat_labels(_page(picking(None, "our_lean"), none_marked)) == said, "a lean is a pick"
    assert _caveat_labels(_page(picking(None), none_marked)) == []
    # What the page would not print, no document is sent back for leaving out.
    assert _left_out(picking(_OTHER, landed=False), none_marked, "best_of_n")
    assert not _left_out(picking(None, landed=False), none_marked, "best_of_n")


@pytest.mark.parametrize(
    ("arms", "input_change", "heading", "better", "worse"),
    [
        ([_QWEN], None, f"What switching to {_QWEN} would change", "What gets better", "What gets worse"),
        ([_QWEN, _OTHER], None, f"What switching from {_CONTROL} would change", "What gets better", "What gets worse"),
        ([_QWEN, _OTHER], _no_control, "How the options differ", "In favour", "Against"),
    ],
)
def test_the_entries_say_what_they_are_read_about_in_every_campaign_shape(
    arms: list[str], input_change: _Change | None, heading: str, better: str, worse: str
) -> None:
    """Mutation checked: heading any control's campaign as one candidate's switch turns the second red; reading a
    reference arm as a control, the third."""

    def said(doc: dict[str, Any]) -> None:
        _comparing(arms, ["passed"])(doc)
        _entries("watch", "against_it", "in_its_favour")(doc)

    page = _page(said, input_change)

    assert page.decision_title == heading
    assert [entry.title for entry in page.decision] == [better, worse, "Watch"], "gains, losses, then the rest"
    assert f"<h2>{heading}</h2><dl>" in re.sub(r'<span class="id">(.*?)</span>', r"\1", _body(page))
    assert f"## {heading}\n" in doc_page_markdown(page) and f"## {heading}\n" in above_appendix_text(page)


@pytest.mark.parametrize(
    ("arms", "heading"),
    [
        (["an arm nobody ran"], f"What switching from {_CONTROL} would change"),
        ([_QWEN, "an arm nobody ran"], f"What switching to {_QWEN} would change"),
    ],
)
def test_an_arm_the_snapshot_does_not_hold_leaves_the_heading_to_the_arms_that_are_there(
    arms: list[str], heading: str
) -> None:
    """An unknown arm in ``compare.arms`` is the comparison's fault to report, so the heading over the entries is read
    over the arms the snapshot holds, and the draft's check answers a verdict where it raised a KeyError."""

    def said(doc: dict[str, Any]) -> None:
        _comparing(arms, ["passed"])(doc)
        _entries("in_its_favour")(doc)

    assert _page(said).decision_title == heading

    doc = converted_doc(_KAIRO)
    said(doc)
    held = ReportInput.model_validate_json(_raw_input())
    verdicts = doc_verdicts(ReportDoc.model_validate(doc), held)
    assert any(verdict.path.startswith("compare.arms[") for verdict in verdicts), [v.path for v in verdicts]


def test_entries_that_name_no_gain_or_loss_promise_no_change() -> None:
    page = _page(_entries("what_is_tangled", "next"))

    assert page.decision_title == "" and "What switching from" not in _body(page)
    assert '<div class="points" data-part="decision"><dl>' in _body(page)


def test_one_arm_alone_has_nothing_to_switch_to() -> None:
    name = "prototype2/s3"
    doc = converted_doc(name)
    _entries("against_it")(doc)
    held = ReportInput.model_validate(snapshot_of(name).report_input)
    assert len(held.arms) == 1, "the control: one arm ran"

    page = build(ReportDoc.model_validate(doc), held, strict=False)
    assert [entry.key for entry in page.decision] == ["against_it"] and page.decision_title == ""


def test_an_entry_of_the_analyst_s_own_title_keeps_it_under_the_heading() -> None:
    def said(doc: dict[str, Any]) -> None:
        doc["decision"] = [{"slot": "against_it", "title": "What listeners lose:", "text": "It wanders."}]

    (entry,) = _page(said).decision
    assert entry.title == "What listeners lose"


def test_a_row_of_panels_fills_its_width() -> None:
    """Three panels in a grid that keeps an empty fourth column are drawn a quarter narrower than their room."""
    page = doc_page_html(_page())
    grids = re.findall(r"repeat\(auto-(fill|fit),minmax\(min\(100%,[^)]*rem\),1fr\)\)", page)
    assert len(grids) >= 3 and set(grids) == {"fit"}


def test_a_claim_s_first_sentence_heads_it_and_the_rest_is_text_under_it() -> None:
    def said(doc: dict[str, Any]) -> None:
        doc["claims"][0]["text"] = "It costs more vs. the control. 1017 checks facts more often. It gains nothing."

    page = _page(said)
    lead = page.claims[0]

    assert (lead.text, lead.body) == (
        "It costs more vs. the control",
        "1017 checks facts more often. It gains nothing.",
    )
    assert f'<h2 dir="auto">{lead.text}</h2><p class="body" dir="auto">{lead.body}</p>' in doc_page_html(page)
    assert f"## {lead.text}\n\n{lead.body}\n" in doc_page_markdown(page)


def test_a_sentence_says_what_its_costs_are_per_once_and_the_next_sentence_says_it_again() -> None:
    held = ReportInput.model_validate_json(_raw_input())
    cost = "{scoreboard.%s.reply_cost_usd|usd_per_1k}"
    text = (
        f"It costs {cost % _QWEN} against {cost % _CONTROL}; {cost % _OTHER} for the other. It was {cost % _CONTROL}."
    )

    said = render(text, {}, forms=PageForms.of(held))

    assert (
        said == "It costs $2.43 per 1,000 replies against $1.89; $2.41 for the other. It was $1.89 per 1,000 replies."
    )


def test_a_block_is_titled_by_its_caption_above_it_and_what_its_lines_are_for_is_said_once_on_the_page() -> None:
    def twice(doc: dict[str, Any]) -> None:
        forest = next(e for claim in doc["claims"] for e in claim["evidence"] if e["block"] == "forest")
        # A drawn margin is read on the stricter test's interval, whose lines are then said to be that.
        query = {**forest["query"], "source": "readings", "measures": [], "arms": [], "strata": []}
        strict = {**forest, "query": query, "reference": "margin"}
        doc["claims"][0]["evidence"] = [{**strict, "caption": "First look."}, {**strict, "caption": "Second look."}]

    page = _page(twice, _luck(_OTHER, 0.02, -0.03))
    written, markdown, text = doc_page_html(page), doc_page_markdown(page), above_appendix_text(page)
    for form in (written, markdown, text):
        first, second = form.index("First look."), form.index("Second look.")
        told = form.index("the margin is read by a test of its own")
        assert first < told < second and form.count("the margin is read by a test of its own") == 1
    drawn = written[written.index("First look.") - 40 :]
    assert drawn.index("First look.") < drawn.index("<figure") < drawn.index("the margin is read by a test of its own")


@pytest.mark.parametrize(
    ("text", "first", "count"),
    [
        ("It holds. qwen3.8-flash does not.", "It holds.", 2),
        ("It costs $1.5 vs. $2 here.", "It costs $1.5 vs. $2 here.", 1),
        ("Use Few-shot (12 ex.) for the router. It holds.", "Use Few-shot (12 ex.) for the router.", 2),
        ('It said "no." Then it left.', 'It said "no."', 2),
        ("One line\nand another", "One line", 2),
        ("It failed in the U.S. twice. It holds.", "It failed in the U.S. twice.", 2),
        ("Ask Dr. Lee first. It holds.", "Ask Dr. Lee first.", 2),
        ("它更差。它也更贵！真的吗？", "它更差。", 3),
        ("यह बेहतर है। यह सस्ता है।", "यह बेहतर है।", 2),
        ("", "", 0),
    ],
)
def test_a_sentence_ends_at_its_stop_never_at_an_abbreviation_s(text: str, first: str, count: int) -> None:
    said, _rest, found = split_sentences(text)

    assert (said, found) == (first, count)


def test_an_arm_s_label_the_page_prints_by_its_short_name_is_printed_nowhere_above_the_appendix() -> None:
    """#1632: the masthead printed the control's label where the page prints its short name, which the page's own check
    refuses, so an analyst was bounced for words code wrote."""

    def labelled(held: dict[str, Any]) -> None:
        control = next(arm for arm in held["arms"] if arm["role"] == "control")
        control.update(name="September (Kairo 2 today)", short_name="September")

    text = above_appendix_text(_page(input_change=labelled))

    assert "September vs 2 candidates" in text and "(Kairo 2 today)" not in text


def test_a_stored_reason_names_its_arms_as_the_page_does() -> None:
    """The pipeline's sentences name an arm by its label, and a key or a tooltip printing one is code's to mend: a label
    the page's own check refuses is said by the arm's name, and one a reader may see is left as it is."""
    data = ReportInput.model_validate_json(_raw_input()).model_dump(mode="json", by_alias=True)
    long, reason = "1017 (Kairo today)", "its interval holds {} beside {}, and x-1017 is another run"
    text = json.dumps(data).replace(f'"{_OTHER}"', f'"{long}"')
    data = json.loads(text)
    next(arm for arm in data["arms"] if arm["id"] == long).update(name=long, short_name=_OTHER)
    contrast = next(one for one in data["contrasts"] if one["arm"] == long and one["measure"] == "passed")
    contrast["reason"] = reason.format(long, _CONTROL)
    held = ReportInput.model_validate(data)

    said = render(f"{{contrast.{long}.passed.reason}}", {}, forms=PageForms.of(held))

    assert said == reason.format(_OTHER, _CONTROL)
