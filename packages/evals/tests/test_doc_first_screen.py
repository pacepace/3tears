"""The written report's first screen: four answers under the headline, and a table that draws how big a change could be.

The evidence is Kairo's stored snapshot (a control and two candidates on one aspect), with aspects, luck, a volume and
the arms' roles planted where a shape needs them.

- **How sure** is counted from the table's own rows, cost apart from quality, so it never says more than they do.
- **What switching costs** is a range over the tests and never a sum, since one volume does not say how it splits.
- **What to do** and **what would change this** are the document's where it says them; a part nothing supplies is not
  there, so a report stored before the strip still reads.
- **The range** is the input's own; a row that holds none says why.
"""

from __future__ import annotations

import copy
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
from threetears.evals.analysis.report.doc_page.model import DocPage
from threetears.evals.analysis.report.doc_page.text import above_appendix_text
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.kernel.report_doc import ReportDoc

_KAIRO = "prototype3/kairo"
_LEAD = "character adherence (v2)"
_CONTROL, _QWEN, _OTHER = "September", "qwen3.8-flash", "1017"
_COST = "production_replicating_cost"

#: The least a document says, which the strip never takes.
_WATCH = {"slot": "watch", "text": "Its off-lane replies."}

type _Change = Callable[[dict[str, Any]], None]


@cache
def _raw_input() -> str:
    return ReportInput.model_validate(snapshot_of(_KAIRO).report_input).model_dump_json(by_alias=True)


def _page(*changes: _Change, arms: tuple[str, ...] = (_OTHER,), given: tuple[_Change, ...] = ()) -> DocPage:
    """Kairo's page comparing these arms on pass rate and cost, its document and its input changed."""
    held = ReportInput.model_validate_json(_raw_input()).model_dump(mode="json", by_alias=True)
    doc = converted_doc(_KAIRO)
    doc.update(compare={"arms": list(arms), "measures": ["passed", _COST]}, decision=[_WATCH])
    for change in given:
        change(held)
    for change in changes:
        change(doc)
    return build(ReportDoc.model_validate(doc), ReportInput.model_validate(held), strict=False)


def _strip(page: DocPage) -> dict[str, tuple[str, str]]:
    return {part.key: (part.title, part.text) for part in page.strip}


def _entry(slot: str, text: str, title: str | None = None) -> _Change:
    def change(doc: dict[str, Any]) -> None:
        doc["decision"].append({"slot": slot, "text": text, "title": title})

    return change


def _set(**fields: Any) -> _Change:
    return lambda doc: doc.update(fields)


def _tests(*lucks: tuple[float, float], measure: str = "passed") -> _Change:
    """The lead aspect again on as many more as it takes, each test's luck and change on one measure replaced."""

    def change(held: dict[str, Any]) -> None:
        lead = copy.deepcopy(held["aspects"][0])
        cost = held["measures"][_COST]
        contrasts = [c for c in held["contrasts"] if c["arm"] == _OTHER and c["measure"] in ("passed", _COST)]
        for place in range(1, len(lucks)):
            held["aspects"].append(lead | {"id": f"place {place}", "asked": True, "scoreboard": held["scoreboard"]})
            held["contrasts"] += [{**c, "aspect": f"place {place}"} for c in contrasts]
            cost.setdefault("by_aspect", {})[f"place {place}"] = copy.deepcopy(cost["per_arm"])
        found = [c for c in held["contrasts"] if (c["arm"], c["measure"]) == (_OTHER, measure)]
        for contrast, (luck, delta) in zip(found, lucks, strict=True):
            contrast.update(luck=luck, delta=delta)

    return change


def _no_control(held: dict[str, Any]) -> None:
    for arm in held["arms"]:
        if arm.get("role") == "control":
            arm.update(role="challenger", reference=True)


# --- how sure ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lucks", "said"),
    [
        ([(0.05, -0.1), (0.9, 0.01), (0.2, 0.07)], "**Quality: open.** 1 of 3 leans against 1017; 2 could be chance."),
        ([(0.001, -0.1), (0.002, -0.2), (0.003, -0.1)], "**Quality: clear.** 1017 is clearly worse in all 3 tests."),
        ([(0.05, -0.1), (0.04, -0.2)], "**Quality: likely.** It leans against 1017 in both tests."),
        ([(0.001, -0.1), (0.04, 0.2)], "**Quality: partly clear.** 1 of 2 is clearly worse; 1 leans towards 1017."),
        ([(0.6, 0.0), (0.4, 0.1)], "**Quality: open.** Every gap could be chance."),
        ([(0.05, -0.1)], "**Quality: likely.** It leans against 1017."),
    ],
)
def test_how_sure_counts_the_tests_by_the_bands_their_rows_print(lucks: list[tuple[float, float]], said: str) -> None:
    title, text = _strip(_page(given=(_tests(*lucks),)))["sure"]

    assert title == "How sure"
    # Cost has a clear loss on every test, whose size the next part says.
    every = {1: "**Cost: clear.**", 2: "**Cost: clear** in both tests.", 3: "**Cost: clear** in all 3 tests."}
    assert text == f"{every[len(lucks)]} {said}"


def test_how_sure_says_each_of_several_arms_on_a_line_of_its_own() -> None:
    _, text = _strip(_page(arms=(_QWEN, _OTHER)))["sure"]

    assert text.split("\n") == [
        "qwen3.8-flash: **Cost clear.** **Quality clear.** It is clearly worse.",
        "1017: **Cost clear.** **Quality likely.** It is likely worse.",
    ]


def test_a_test_with_no_luck_figure_is_counted_as_one() -> None:
    """Leaving it out of the count would say every test is clear of the ones that are."""

    def unpaired(held: dict[str, Any]) -> None:
        _tests((0.001, -0.1), (0.001, -0.1))(held)
        last = [c for c in held["contrasts"] if (c["arm"], c["measure"]) == (_OTHER, "passed")][-1]
        last.update(luck=None, luck_range=None)

    assert "1 of 2 is clearly worse; 1 has no luck figure." in _strip(_page(given=(unpaired,)))["sure"][1]


def test_where_no_row_holds_a_luck_figure_the_strip_says_the_document_s_confidence() -> None:
    def unpaired(held: dict[str, Any]) -> None:
        for contrast in held["contrasts"]:
            contrast.update(luck=None, luck_range=None)

    assert _strip(_page(given=(unpaired,)))["sure"][1] == "High, unless a caveat turns out to matter."


# --- what switching costs ------------------------------------------------------------------------------------------


def _volume(per_month: float) -> _Change:
    return lambda held: held["meta"].update(volume_per_month=per_month)


def _amount(said: str) -> float:
    found = re.search(r"\$([\d.]+)", said)
    assert found is not None, said
    return float(found[1])


def test_what_switching_costs_is_per_a_round_number_where_no_volume_is_set_and_says_so() -> None:
    title, text = _strip(_page())["cost"]

    assert title == "What switching costs"
    said = r"\*\*\$[\d.]+ more\*\* per 10,000 replies\. Per month: not known, no reply volume is set\."
    assert re.fullmatch(said, text)


def test_what_switching_costs_a_month_is_an_estimate_at_the_volume_set() -> None:
    _, text = _strip(_page(given=(_volume(40_000),)))["cost"]

    said = (
        r"\*\*About \$[\d.]+ more\*\* a month: this eval's cost per reply times the team's estimate of 40,000 replies a "
        r"month\."
    )
    assert re.fullmatch(said, text), text
    ten, month = _amount(_strip(_page())["cost"][1]), _amount(text)
    assert month == pytest.approx(4 * ten, rel=0.05), "four times the 10,000 replies the other page states"


def test_method_says_once_what_a_figure_a_month_multiplies_and_nothing_where_no_volume_is_set() -> None:
    (said,) = [item.text for item in _page(given=(_volume(7_500),)).method if item.term == "Costs a month"]

    assert said.startswith("Each is an estimate: this eval's cost per reply times 7,500 replies a month, the volume")
    assert "never added up over the tests" in said
    assert "Costs a month" not in [item.term for item in _page().method]


def test_over_several_tests_the_cost_is_a_range_and_never_a_sum() -> None:
    def dearer_on_one(held: dict[str, Any]) -> None:
        _tests((0.05, -0.1), (0.05, -0.1), (0.05, -0.1))(held)
        (gap,) = [c for c in held["contrasts"] if (c["arm"], c["measure"], c["aspect"]) == (_OTHER, _COST, "place 1")]
        gap["delta"] *= 2

    one = _amount(_strip(_page())["cost"][1])
    several = _strip(_page(given=(dearer_on_one,)))["cost"][1]

    found = re.match(r"\*\*\$([\d.]+) to \$([\d.]+) more\*\* per 10,000 replies, depending on the test\.", several)
    assert found is not None, several
    assert float(found[1]) == pytest.approx(one, rel=0.02)
    assert float(found[2]) == pytest.approx(2 * one, rel=0.05)


# --- what to do, and what would change this ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("recommends", "said"),
    [
        ([_CONTROL], "Nothing changes: keep September."),
        ([_OTHER], "Switch from September to 1017."),
        ([_CONTROL, _OTHER], "Keep September or switch to 1017: the report recommends each."),
        ([], "Nothing changes yet: the report recommends no version."),
    ],
)
def test_what_to_do_is_read_off_what_the_document_recommends(recommends: list[str], said: str) -> None:
    assert _strip(_page(_set(recommends=recommends)))["do"] == ("What to do", said)


def test_the_document_s_own_plain_entries_are_the_strip_s_and_are_not_said_twice() -> None:
    page = _page(
        _entry("recommendation", "Keep September and price it again in March."),
        _entry("where_it_flips", "A price below September's."),
    )

    assert _strip(page)["do"] == ("What to do", "Keep September and price it again in March.")
    assert _strip(page)["change"] == ("What would change this", "A price below September's.")
    assert [entry.key for entry in page.decision] == ["watch"]


def test_an_entry_with_a_lead_in_of_its_own_stays_among_the_entries() -> None:
    page = _page(_entry("where_it_flips", "Below $2 it wins.", "The price that flips it"))

    assert [entry.title for entry in page.decision] == ["Watch", "The price that flips it"]
    assert _strip(page)["change"][1].startswith("If "), "the caveat that could reverse the call says it"


def test_a_part_nothing_supplies_is_left_out() -> None:
    """A document stored before the strip, comparing nothing and with no caveat open: what it recommends answers the
    first question and its form the second."""
    page = _page(_set(compare=None, also_tested=None, confidence={"form": "high", "caveats": []}))

    assert list(_strip(page)) == ["do", "sure"]
    drawn = doc_page_html(page).split("</style>")[-1]
    assert drawn.count("data-strip=") == 2 and "What switching costs" not in drawn


# --- the table -----------------------------------------------------------------------------------------------------


def _drawn(page: DocPage) -> str:
    return html.unescape(doc_page_html(page).split('data-part="compare"')[1].split("</table>")[0])


def test_a_quality_row_draws_its_likely_range_against_no_change_and_says_it_in_words() -> None:
    page = _page()
    assert page.compare is not None
    (row,) = page.compare.groups[0].rows
    drawn = _drawn(page)

    assert row.range is not None and row.range.low < row.range.change < row.range.high
    assert row.range.text == "-5.4 to -0.6 pts"
    assert "likely -5.4 to -0.6 pts" in drawn and 'class="viz-zero"' in drawn
    assert f"<title>Change {row.change}, likely -5.4 to -0.6 pts</title>" in drawn, "said to who cannot see it"
    for form in (doc_page_markdown(page), above_appendix_text(page)):
        assert "| Likely change |" in form and "-5.4 to -0.6 pts" in form


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"luck": None, "luck_range": None}, "no range: cases not paired"),
        ({"luck": None, "luck_range": None, "luck_withheld": "repeats"}, "no range: uneven repeats"),
        ({"luck_range": None, "n_cases": 4, "baseline_n_cases": 4}, "no range: under 5 cases"),
        ({"luck_range": None}, "no range held"),
    ],
)
def test_a_row_with_no_range_says_why_and_draws_none(change: dict[str, Any], why: str) -> None:
    def without(held: dict[str, Any]) -> None:
        for contrast in held["contrasts"]:
            if (contrast["arm"], contrast["measure"]) == (_OTHER, "passed"):
                contrast.update(change)

    page = _page(given=(without,))

    assert why in _drawn(page) and "viz-glyph" not in _drawn(page)
    assert page.compare is not None and "true change likely lies" not in " ".join(page.compare.notes)
    assert why in doc_page_markdown(page)


def test_two_amounts_of_money_are_drawn_as_two_bars_that_say_themselves() -> None:
    drawn = _drawn(_page())

    (said,) = re.findall(r'<svg class="viz-bars".*?<title>(.*?)</title>', drawn)
    assert re.fullmatch(r"\$[\d.]+ against \$[\d.]+", said)
    assert "(clear)" not in drawn, "the luck under a cost's verdict says its band once"


def test_every_figure_says_whose_it_is_where_a_phone_stacks_the_row() -> None:
    assert re.findall(r'data-of="([^"]+)"', _drawn(_page())) == [
        "September passes",
        "1017 passes",
        "September costs",
        "1017 costs",
    ]
    assert re.findall(r'data-of="([^"]+)"', _drawn(_page(arms=(_QWEN, _OTHER)))) == ["Passes", "Extra"] * 2


def test_how_big_a_gap_would_be_missed_has_a_line_first_under_the_table_and_none_where_nothing_supplies_it() -> None:
    page = _page()
    assert page.compare is not None and page.compare.missed == ""
    said = "Gaps under about 9 points would usually be missed."
    told = page.model_copy(update={"compare": page.compare.model_copy(update={"missed": said})})

    for form in (doc_page_html, doc_page_markdown, above_appendix_text):
        assert said not in form(page)
        assert form(told).index(said) < form(told).index("true change likely lies")


# --- no control ----------------------------------------------------------------------------------------------------


def test_with_no_control_nothing_is_switched_to_and_every_reading_is_a_lead() -> None:
    page = _page(_set(recommends=[], headline="No winner is shown"), arms=(_QWEN, _OTHER), given=(_no_control,))
    strip = _strip(page)

    settles = page.next[0].settles
    assert strip["do"] == ("What a rerun should settle", settles)
    assert strip["sure"][1].startswith("**Leads only**, to confirm in a rerun.\n")
    assert strip["cost"][0] == "What the choice costs" and "Each against September, per 10,000" in strip["cost"][1]
    drawn = _drawn(page)
    assert "How it differs" in drawn and ">Option</th>" in drawn and "Reads clearly worse" in drawn
    code_s = [strip["do"][0], *strip["sure"], *strip["cost"], strip["change"][0], re.sub("<[^>]+>", " ", drawn)]
    first = " ".join(code_s)
    assert not re.search(r"\b(switch\w*|keep|candidate)\b", first, re.I), first


def test_a_choice_its_gates_decide_says_which_to_pick() -> None:
    page = _page(_set(recommends=[_QWEN]), arms=(_QWEN, _OTHER), given=(_no_control,))

    assert _strip(page)["do"] == ("What to do", "Pick qwen3.8-flash.")
