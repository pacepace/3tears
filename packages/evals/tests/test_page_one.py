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

import html
import re
from collections.abc import Callable
from functools import cache
from typing import Any

import pytest

from packages.evals.tests.report_doc_support import converted_doc, snapshot_of
from threetears.evals.analysis.report.doc_page.build import build
from threetears.evals.analysis.report.doc_page.html import doc_page_html
from threetears.evals.analysis.report.doc_page.markdown import doc_page_markdown
from threetears.evals.analysis.report.doc_page.model import DocCompareRow, DocPage
from threetears.evals.analysis.report.doc_page.prose import split_sentences
from threetears.evals.analysis.report.doc_page.text import above_appendix_text
from threetears.evals.analysis.report.figure_keys import render
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.luck_words import HOW_TO_READ_LUCK, LUCK_HEADER, LUCK_UNKNOWN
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


def _luck(arm: str, luck: float | None, delta: float) -> _Change:
    """Kairo's pass-rate contrast for one arm, its luck and change replaced."""

    def change(held: dict[str, Any]) -> None:
        for contrast in held["contrasts"]:
            if (contrast["arm"], contrast["measure"]) == (arm, "passed"):
                contrast.pop("luck", None)
                contrast["delta"] = delta
                if luck is not None:
                    contrast["luck"] = luck

    return change


# --- the comparison table ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("luck", "delta", "said", "so", "strength"),
    [
        (0.0004, -0.08, "under 0.1% of the time", "1017 clearly worse", "clear"),
        (0.05, -0.03, "5% of the time", "1017 likely worse", "likely"),
        (0.2, 0.02, "20% of the time", "1017 maybe better", "chance"),
        (1.0, 0.0, "almost always", "no sign of a difference", "chance"),
    ],
)
def test_a_row_says_its_luck_and_what_it_comes_to(luck: float, delta: float, said: str, so: str, strength: str) -> None:
    (row,) = _rows(_page(_comparing([_OTHER], ["passed"]), _luck(_OTHER, luck, delta)))

    assert (row.control_value, row.value) == ("85.3%", "82.3%"), "the options table's own spelling of each rate"
    assert (row.luck, row.so, row.strength) == (said, so, strength)


def test_a_contrast_with_no_luck_says_so_and_gives_no_verdict_and_the_page_explains_no_luck() -> None:
    page = _page(_comparing([_OTHER], ["passed"]), _luck(_OTHER, None, -0.03))
    (row,) = _rows(page)

    assert (row.luck, row.so, row.strength) == (LUCK_UNKNOWN, "no verdict", "none")
    assert page.compare is not None and page.compare.reading == ""


def test_an_arm_that_did_not_run_on_an_aspect_says_so_and_an_aspect_nobody_was_read_on_has_no_row() -> None:
    def second(held: dict[str, Any]) -> None:
        board = {_CONTROL: held["scoreboard"][_CONTROL]}
        held["aspects"].append({"id": "arrival", "asked": True, "readings": [], "scoreboard": board})
        held["aspects"].append({"id": "queue", "asked": True, "readings": [], "scoreboard": {}})

    rows = {row.aspect: row for row in _rows(_page(_comparing([_OTHER], ["passed"]), second))}

    assert list(rows) == ["Character adherence (v2)", "Arrival"]
    assert (rows["Arrival"].control_value, rows["Arrival"].value) == ("85.3%", "not run")
    assert (rows["Arrival"].luck, rows["Arrival"].so) == ("", "no verdict")


def test_two_measures_are_two_groups_each_naming_its_unit_once_and_money_spent_says_it_costs_more() -> None:
    def costed(held: dict[str, Any]) -> None:
        held["exploratory"] = [_contrast(_OTHER, "production_replicating_cost", 0.0001, 0.0005)]
        held["contrasts"] = [row for row in held["contrasts"] if row["measure"] != "production_replicating_cost"]

    page = _page(_comparing([_OTHER], ["passed", "production_replicating_cost"]), costed)
    assert page.compare is not None
    passed, cost = page.compare.groups

    assert (passed.measure, cost.measure) == ("Pass rate", "Production cost, per 1,000 replies")
    (row,) = cost.rows
    assert re.fullmatch(r"\$[\d.]+", row.control_value) and re.fullmatch(r"\$[\d.]+", row.value)
    assert row.so == "1017 clearly costs more", "a dearer arm, read from the exploratory comparisons"
    drawn = doc_page_html(page).split('data-part="compare"')[1].split("</table>")[0]
    assert drawn.count('scope="rowgroup"') == 2 and drawn.count("per 1,000 replies") == 1


def test_two_arms_each_name_their_row_and_one_arm_heads_its_column() -> None:
    two, one = _page(_comparing([_QWEN, _OTHER], ["passed"])), _page(_comparing([_OTHER], ["passed"]))

    drawn = [doc_page_html(page).split('data-part="compare"')[1].split("</table>")[0] for page in (two, one)]
    assert [re.sub("<[^>]+>", " ", head).split() for head in re.findall(r'<th scope="row">.*?</th>', drawn[0])] == [
        ["Character", "adherence", "(v2)", _QWEN],
        ["Character", "adherence", "(v2)", _OTHER],
    ]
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
    assert [line.label for line in leads] == ["No person has checked the judge's scoring yet"]
    assert [line.label for line in rest] == ["The aspect was set after the results"]

    leads, rest = (lambda page: (page.confidence.leads, page.confidence.rest))(_page(read_by_code))
    assert [line.label for line in leads] == ["The aspect was set after the results"], "nothing could reverse the call"
    assert [line.label for line in rest] == ["No person has checked the judge's scoring yet"]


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
    assert (line.label, line.text) == ("Model and routing changed together on qwen3.8-flash", "it is weighed")

    (lead,) = _page(doc(_QWEN), settings).confidence.leads
    assert lead == line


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

    late = "The aspect was set after the results"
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
    written, markdown, text = doc_page_html(page), doc_page_markdown(page), above_appendix_text(page)
    for form in (written, markdown, text):
        assert "2 smaller caveats" in form and "1 smaller caveat" not in form
        assert form.index("One") < form.index("Two") < form.index("2 smaller caveats") < form.index("Three")
    static = doc_page_html(page, static=True)
    for drawn in (written, static, markdown):
        fold = drawn.split("2 smaller caveats")[0].rsplit("<", 1)[1] + drawn.split("2 smaller caveats</summary>")[1]
        assert fold.startswith("summary>") and "Four" in fold.split("</details>")[0]
    assert "<details open" not in written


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

    assert line.label == "The aspect (character adherence (v2)) and the control were set after the results"
    assert line.text == "picked for it, or if another were named", "each condition finishes the page's own sentence"


def test_a_condition_reads_as_one_sentence_with_its_fact_in_every_form() -> None:
    page = _page(_conditions(("judge_uncalibrated", "Only if it favours one arm.")))
    said = "No person has checked the judge's scoring yet, which matters if it favours one arm."

    plain = html.unescape(re.sub(r"<[^>]+>", "", doc_page_html(page)))
    assert said in plain and said in above_appendix_text(page)
    assert "**No person has checked the judge's scoring yet**, which matters if it favours one arm." in (
        doc_page_markdown(page)
    )


def test_low_confidence_is_said_under_the_headline_and_the_other_forms_with_the_caveats() -> None:
    def form(name: str) -> str:
        def change(doc: dict[str, Any]) -> None:
            doc["confidence"]["form"] = name

        return above_appendix_text(_page(change))

    low, open_ = form("low"), form("high_if_immaterial")
    assert low.index("Low confidence") < low.index("Pass rate") and "Low confidence" not in open_
    assert open_.index("Before relying on this") < open_.index("The answer stands if none of these turns out to matter")
    assert "aren't material" not in low + open_


# --- the page's order and its claims -------------------------------------------------------------------------------


def test_page_one_reads_in_one_order_in_every_form() -> None:
    def said(doc: dict[str, Any]) -> None:
        doc["also_tested"] = "Another arm was also tested."
        doc["decision"] = [
            {"slot": "what_explains_it", "title": "Why it costs more:", "text": "it answers at length."},
            {"slot": "against_it", "text": "it wanders."},
        ]

    page = _page(said)
    order = ["Keep September", LUCK_HEADER, HOW_TO_READ_LUCK, "Another arm was also tested", "Why it costs more:"]
    order += ["Against it:", "Before relying on this", "smaller caveats", page.claims[0].text]
    plain = html.unescape(re.sub(r"<[^>]+>", "", doc_page_html(page).split("<body>")[1]))
    for form in (plain, doc_page_markdown(page).replace("**", ""), above_appendix_text(page)):
        places = [form.index(part) for part in order]
        assert places == sorted(places)
        assert "Why it costs more::" not in form


def test_a_claim_s_first_sentence_heads_it_and_the_rest_is_text_under_it() -> None:
    def said(doc: dict[str, Any]) -> None:
        doc["claims"][0]["text"] = "It costs more vs. the control. 1017 checks facts more often. It gains nothing."

    page = _page(said)
    lead = page.claims[0]

    assert (lead.text, lead.body) == (
        "It costs more vs. the control",
        "1017 checks facts more often. It gains nothing.",
    )
    assert f'<h2>{lead.text}</h2><p class="body">{lead.body}</p>' in doc_page_html(page)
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
        lead = {**forest, "caption": "First look."}
        doc["claims"][0]["evidence"] = [lead, {**forest, "caption": "Second look."}]

    page = _page(twice, _luck(_OTHER, 0.02, -0.03))
    written, markdown, text = doc_page_html(page), doc_page_markdown(page), above_appendix_text(page)
    for form in (written, markdown, text):
        first, second = form.index("First look."), form.index("Second look.")
        told = form.index("read luck for whether there is a difference")
        assert first < told < second and form.count("read luck for whether there is a difference") == 1
    drawn = written[written.index("First look.") - 40 :]
    assert drawn.index("First look.") < drawn.index("<figure") < drawn.index("read luck for whether")


@pytest.mark.parametrize(
    ("text", "first", "count"),
    [
        ("It holds. qwen3.8-flash does not.", "It holds.", 2),
        ("It costs $1.5 vs. $2 here.", "It costs $1.5 vs. $2 here.", 1),
        ("Use Few-shot (12 ex.) for the router. It holds.", "Use Few-shot (12 ex.) for the router.", 2),
        ('It said "no." Then it left.', 'It said "no."', 2),
        ("One line\nand another", "One line", 2),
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
