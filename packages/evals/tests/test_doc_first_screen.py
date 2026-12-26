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

from packages.evals.tests.report_doc_support import (
    LATER_DOCS,
    PROTOTYPE1_DOCS,
    converted_doc,
    make_quick,
    read_against_no_margin,
    snapshot_of,
)
from threetears.evals.analysis.luck import LUCK_EDGE
from threetears.evals.analysis.report.doc_page.build import build
from threetears.evals.analysis.report.doc_page.html import doc_page_html
from threetears.evals.analysis.report.doc_page.markdown import doc_page_markdown
from threetears.evals.analysis.report.doc_page.model import DocPage
from threetears.evals.analysis.report.doc_page.text import above_appendix_text
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.resolve import format_figure, resolve
from threetears.evals.analysis.report.luck_words import how_to_read_luck, quick_luck
from threetears.evals.analysis.report.parts.words import SHARED_CASES, cases_counted
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA, paired_detectable_difference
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


def _input(*changes: _Change) -> ReportInput:
    held = ReportInput.model_validate_json(_raw_input()).model_dump(mode="json", by_alias=True)
    for change in changes:
        change(held)
    return ReportInput.model_validate(held)


def _page(*changes: _Change, arms: tuple[str, ...] = (_OTHER,), given: tuple[_Change, ...] = ()) -> DocPage:
    """Kairo's page comparing these arms on pass rate and cost, its document and its input changed."""
    doc = converted_doc(_KAIRO)
    doc.update(compare={"arms": list(arms), "measures": ["passed", _COST]}, decision=[_WATCH])
    for change in changes:
        change(doc)
    return build(ReportDoc.model_validate(doc), _input(*given), strict=False)


def _strip(page: DocPage) -> dict[str, tuple[str, str]]:
    return {part.key: (part.title, part.text) for part in page.strip}


def _entry(slot: str, text: str, title: str | None = None) -> _Change:
    def change(doc: dict[str, Any]) -> None:
        doc["decision"].append({"slot": slot, "text": text, "title": title})

    return change


def _set(**fields: Any) -> _Change:
    return lambda doc: doc.update(fields)


def _tests(*lucks: tuple[float, float], measure: str = "passed", inside: bool = False) -> _Change:
    """The lead aspect again on as many more as it takes, each test's luck and change on one measure replaced: read
    against no margin, or, ``inside``, each shown within the one its campaign accepts."""

    def change(held: dict[str, Any]) -> None:
        if not inside:
            read_against_no_margin(held)
        lead = copy.deepcopy(held["aspects"][0])
        cost = held["measures"][_COST]
        contrasts = [c for c in held["contrasts"] if c["arm"] == _OTHER and c["measure"] in ("passed", _COST)]
        for place in range(1, len(lucks)):
            held["aspects"].append(lead | {"id": f"place {place}", "asked": True, "scoreboard": held["scoreboard"]})
            held["contrasts"] += [{**c, "aspect": f"place {place}"} for c in contrasts]
            cost.setdefault("by_aspect", {})[f"place {place}"] = copy.deepcopy(cost["per_arm"])
        found = [c for c in held["contrasts"] if (c["arm"], c["measure"]) == (_OTHER, measure)]
        for contrast, (luck, delta) in zip(found, lucks, strict=True):
            shown = luck <= SIGNIFICANCE_ALPHA
            called = ("improved" if delta > 0 else "regressed") if shown else "not_separated"
            contrast.update(luck=luck, delta=delta, verdict=called)
            if inside and shown:
                contrast.update(within_margin=True)

    return change


def _no_control(held: dict[str, Any]) -> None:
    """A choice, which reads its options against no margin."""
    read_against_no_margin(held)
    for arm in held["arms"]:
        if arm.get("role") == "control":
            arm.update(role="challenger", reference=True)


# --- how sure ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("quick", [False, True], ids=["campaign", "quick"])
@pytest.mark.parametrize(
    ("lucks", "said"),
    [
        (
            [(0.05, -0.1), (0.9, 0.01), (0.2, 0.07)],
            "**Quality: shown worse** on 1 of 3 tests, no clear difference on 2.",
        ),
        (
            [(0.07, -0.1), (0.9, 0.01), (0.2, 0.07)],
            "**Quality: undecided.** 1 of 3 tests leans worse but is not shown; no clear difference on 2.",
        ),
        ([(0.001, -0.1), (0.002, -0.2), (0.003, -0.1)], "**Quality: shown worse** in all 3 tests."),
        ([(0.07, -0.1), (0.06, -0.2)], "**Quality: likely worse, not shown,** in both tests."),
        (
            [(0.001, -0.1), (0.07, 0.2)],
            "**Quality: shown worse** on 1 of 2 tests; the other leans better but is not shown.",
        ),
        ([(0.001, -0.1), (0.04, 0.2)], "**Quality: shown worse** on 1 of 2 tests, **shown better** on 1."),
        ([(0.6, 0.0), (0.7, 0.1)], "**Quality: undecided.** No clear difference in either test."),
        (
            [(0.6, 0.0), (0.7, 0.1), (0.5, 0.0)],
            "**Quality: undecided.** No clear difference in any of 3 tests.",
        ),
        ([(0.05, -0.1)], "**Quality: shown worse.**"),
        ([(0.07, -0.1)], "**Quality: likely worse, not shown.**"),
    ],
)
def test_how_sure_counts_the_tests_in_the_words_their_rows_print(
    lucks: list[tuple[float, float]], said: str, quick: bool
) -> None:
    """One word for a gap that is called, on a campaign's page and a quick one's alike, and no word of strength beside it
    (owner ruling, 2026-12-25). A campaign's says under the count what its call stands on (owner ruling, 2026-12-24); a
    quick comparison's, whose figures here count one read each, stands on none."""
    page = _page(given=(_tests(*lucks), *([make_quick] if quick else [])))
    title, sure = _strip(page)["sure"]
    text, *stands = sure.split("\n")

    assert title == "How sure"
    shown = min(luck for luck, _ in lucks) <= 0.05
    assert stands == [] if quick else stands[0].startswith("Pass rate" if shown else "Cost")
    assert quick or stands[0].endswith("% of the time, over 16 comparisons. 299 cases, each run 3 times.")
    # Cost has a clear loss on every test, whose size the next part says.
    every = {1: ".**", 2: "** in both tests.", 3: "** in all 3 tests."}
    assert text == f"**Cost: shown higher{every[len(lucks)]} {said}"
    assert page.compare is not None
    for row in page.compare.groups[0].rows:
        so = row.so.removeprefix("1017 ")
        leans = f"leans {so.split()[1].strip(',')} but is not shown" if so.startswith("likely") else so
        assert so in said.lower() or leans in said, "one result has one wording on the page"


def test_a_quick_page_says_where_its_luck_is_a_ceiling_and_where_it_counts_one_read() -> None:
    """Of two aspects, one is decided by a bet that may be read after every case; the other asks about a score, whose
    figures are each read once. The line that says what luck is says which is which, and names neither where all are one."""

    def ceilings(on: Callable[[str], bool]) -> _Change:
        def change(held: dict[str, Any]) -> None:
            held["aspects"][1]["name"] = "tone"
            for contrast in held["contrasts"]:
                if on(contrast["aspect"]):
                    contrast["luck_at_most"] = True

        return change

    def said(on: Callable[[str], bool]) -> str:
        page = _page(given=(_tests((0.05, -0.1), (0.04, -0.2)), make_quick, ceilings(on)))
        assert page.compare is not None
        return " ".join(page.compare.notes)

    ceiling = quick_luck().removesuffix(".")
    assert ceiling not in said(lambda aspect: False)
    assert (
        f"{how_to_read_luck(None)} {ceiling}, except on Tone, where it counts one read and the evidence is what shows a gap."
        in said(lambda aspect: aspect != "place 1")
    )
    assert f"{how_to_read_luck(None)} {quick_luck()}" in said(lambda aspect: True)


def test_a_written_page_prints_no_figure_for_a_ceiling_that_rules_nothing_out() -> None:
    """A quick comparison's figure is the most luck alone would do. At all of it, "luck: almost always" would say that luck
    did it: the row's words stand alone, whether its question is asked of the measure or it is a lead."""

    def capped(luck: float, *, lead: bool) -> DocPage:
        def change(held: dict[str, Any]) -> None:
            for contrast in held["contrasts"]:
                if (contrast["arm"], contrast["measure"]) == (_OTHER, "passed"):
                    contrast.update(luck_at_most=True, lead=lead)

        return _page(given=(_tests((luck, 0.02)), make_quick, change))

    for lead, so in ((False, "ahead, could be chance"), (True, "a lead")):
        for luck, figure in ((0.6, "60%"), (1.0, None)):
            page = capped(luck, lead=lead)
            assert page.compare is not None
            (row,) = page.compare.groups[0].rows
            assert row.so.removeprefix("1017").removeprefix(", ").strip() == so
            assert row.luck == ("60% of the time" if figure else "—")
            html, sure = doc_page_html(page), _strip(page)["sure"][1]
            assert ("luck: 60% of the time" in html) == bool(figure) and "luck: —" not in html
            assert "100%" not in sure and "always" not in sure and ("60%" in sure) == (lead and bool(figure))


def test_how_sure_says_each_of_several_arms_on_a_line_of_its_own() -> None:
    _, text = _strip(_page(arms=(_QWEN, _OTHER)))["sure"]

    assert text.split("\n") == [
        # Both are inside the 15 points the campaign accepts, and one is shown worse besides (owner ruling, 2026-12-24).
        "Candidate qwen3.8-flash: **cost shown higher**; **quality shown worse, within the margin.** "
        "Pass rate: luck alone would do this under 0.1% of the time, over 16 comparisons.",
        "Candidate 1017: **cost shown higher**; **quality no worse than the margin.** "
        "Cost: luck alone would do this under 0.1% of the time, over 16 comparisons.",
    ]


def test_a_change_no_worse_than_the_margin_stands_on_no_luck_of_its_gap() -> None:
    """ "No worse than the margin. Luck alone would do this 28% of the time" reads as doubt of what the margin's own test
    shows; the table under it holds the gap's figure."""
    page = _page(_set(compare={"arms": [_QWEN, _OTHER], "measures": ["passed"]}))

    assert _strip(page)["sure"][1].split("\n") == [
        "Candidate qwen3.8-flash: **quality shown worse, within the margin.** "
        "Luck alone would do this under 0.1% of the time, over 16 comparisons.",
        "Candidate 1017: **quality no worse than the margin.**",
    ]


@pytest.mark.parametrize(
    ("luck", "quality", "stands"),
    [
        (0.05, "**quality shown worse** on 1 of 3 tests.", "Pass rate: luck alone would do this 5% of the time"),
        (
            0.07,
            "**quality undecided,** 1 of 3 tests leans worse but is not shown.",
            "Cost: luck alone would do this under 0.1% of the time",
        ),
    ],
)
def test_a_line_of_several_arms_keeps_what_is_shown_or_likely(luck: float, quality: str, stands: str) -> None:
    page = _page(arms=(_QWEN, _OTHER), given=(_tests((luck, -0.1), (0.9, 0.01), (0.2, 0.07)),))

    assert _strip(page)["sure"][1].split("\n")[1] == (
        f"Candidate 1017: **cost shown higher** in all 3 tests; {quality} {stands}, over 16 comparisons."
    )


def test_a_line_of_several_arms_says_on_which_test_a_drop_inside_the_margin_is_shown() -> None:
    page = _page(arms=(_QWEN, _OTHER), given=(_tests((0.05, -0.1), (0.9, 0.01), (0.2, 0.07), inside=True),))

    assert (
        "Candidate 1017: **cost shown higher** in all 3 tests; **quality shown worse, within the margin,** on 1 of 3 "
        "tests. " in (_strip(page)["sure"][1])
    )


def test_each_of_several_arms_keeps_its_own_line_in_every_form() -> None:
    page = _page(arms=(_QWEN, _OTHER))

    assert "- **How sure:**\n  - Candidate qwen3.8-flash: **cost " in doc_page_markdown(page)
    assert "\nHow sure:\nCandidate qwen3.8-flash: cost " in above_appendix_text(page)
    drawn = doc_page_html(page).split('data-strip="sure"')[1].split("</dd>")[0]
    assert drawn.count("<p>") == 2


def test_an_arm_no_luck_figure_speaks_for_says_so() -> None:

    def unpaired(held: dict[str, Any]) -> None:
        for contrast in held["contrasts"]:
            if contrast["measure"] == "passed":
                contrast.update(luck=None, luck_range=None)

    lines = _strip(_page(arms=(_QWEN, _OTHER), given=(unpaired,)))["sure"][1].split("\n")
    assert len(lines) == 2 and all("**quality has no luck figure.**" in line for line in lines)


def test_what_no_test_holds_is_said_of_none_of_them() -> None:
    """ "No luck figure in both tests" can be read as one that lacks it in both together."""

    def unpaired(held: dict[str, Any]) -> None:
        _tests((0.6, 0.0), (0.7, 0.1))(held)
        for contrast in held["contrasts"]:
            if contrast["measure"] == "passed":
                contrast.update(luck=None, luck_range=None)

    assert "**Quality: no luck figure** in either test." in _strip(_page(given=(unpaired,)))["sure"][1]


@pytest.mark.parametrize(
    ("lucks", "said"),
    [
        ([(0.18, 0.1)], "**Quality: undecided.** Ahead, could be chance."),
        ([(0.18, 0.1), (0.4, 0.2)], "**Quality: undecided.** Ahead, could be chance, in both tests."),
        (
            [(0.18, 0.1), (0.4, -0.2)],
            "**Quality: undecided.** Ahead, could be chance, on 1 of 2 tests; behind, could be chance, on 1.",
        ),
    ],
)
def test_how_sure_says_which_way_a_quick_comparison_still_open_runs(
    lucks: list[tuple[float, float]], said: str
) -> None:
    """Its bet may still call it, so its row says "ahead, could be chance", and the strip says the same of it."""

    def ceilings(held: dict[str, Any]) -> None:
        for contrast in held["contrasts"]:
            contrast["luck_at_most"] = True

    page = _page(given=(_tests(*lucks), make_quick, ceilings))
    assert _strip(page)["sure"][1].endswith(said), _strip(page)["sure"][1]


@pytest.mark.parametrize("luck", [0.02, 0.3])
def test_a_line_of_several_arms_says_what_each_is(luck: float) -> None:
    """ "1017 cost: shown higher" leaves a reader to guess what 1017 is: the line names it as the table's head does,
    whether it is a candidate for the control's place or, with no control, an option."""

    def lead(held: dict[str, Any]) -> None:
        for contrast in held["contrasts"]:
            if contrast["measure"] == _COST:
                contrast.update(luck=luck, lead=True)
                contrast.pop("luck_over", None)

    for given, noun in (((lead,), "Candidate"), ((_no_control, lead), "Option")):
        page = _page(arms=(_QWEN, _OTHER), given=given)
        text = _strip(page)["sure"][1]
        lines = [line for line in text.split("\n") if line.startswith(f"{noun} ")]
        assert [line.split(":")[0] for line in lines] == [f"{noun} qwen3.8-flash", f"{noun} 1017"], text
        assert all("**cost** is a lead (luck " in line for line in lines), text
        assert not any(re.search(r"\*\*(?:cost|quality):", line) for line in lines), text


def test_a_test_with_no_luck_figure_is_counted_as_one() -> None:
    """Leaving it out of the count would say every test is shown by the ones that are."""

    def unpaired(held: dict[str, Any]) -> None:
        _tests((0.001, -0.1), (0.001, -0.1))(held)
        last = [c for c in held["contrasts"] if (c["arm"], c["measure"]) == (_OTHER, "passed")][-1]
        last.update(luck=None, luck_range=None)

    assert (
        "**Quality: shown worse** on 1 of 2 tests, no luck figure on 1." in _strip(_page(given=(unpaired,)))["sure"][1]
    )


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


def test_what_switching_costs_is_per_what_the_table_s_cost_is_per() -> None:
    """A reader finds the figure between the row's two: the strip and the table count alike."""
    page = _page()
    title, text = _strip(page)["cost"]
    assert page.compare is not None
    ((row,), head) = page.compare.groups[1].rows, page.compare.groups[1].head

    assert title == "What switching costs"
    said = r"\*\*\$[\d.]+ more\*\* per 1,000 replies\.\nPer month: not known, no reply volume is set\."
    assert re.fullmatch(said, text) and head.endswith("per 1,000 replies")
    assert row.change.startswith(f"+${_amount(text)}")


def test_what_switching_costs_a_month_is_an_estimate_at_the_volume_set() -> None:
    _, text = _strip(_page(given=(_volume(40_000),)))["cost"]

    per, month = text.split("\n")
    assert per == _strip(_page())["cost"][1].split("\n")[0], "the table's own count is said first either way"
    said = (
        r"About \$[\d.]+ more a month: this eval's cost per reply times the team's estimate of 40,000 replies a month\."
    )
    assert re.fullmatch(said, month), month
    assert _amount(month) == pytest.approx(40 * _amount(per), rel=0.05), "forty times the 1,000 replies"


def test_method_says_once_what_a_figure_a_month_multiplies_and_nothing_where_no_volume_is_set() -> None:
    (said,) = [item.text for item in _page(given=(_volume(7_500),)).method if item.term == "Costs a month"]

    assert said.startswith("Each is an estimate: this eval's cost per reply times 7,500 replies a month, the volume")
    assert "never added up over the tests" in said
    assert "Costs a month" not in [item.term for item in _page().method]


def test_several_arms_costs_each_have_a_line_with_its_month_and_share_what_they_are_per() -> None:
    lines = _strip(_page(arms=(_QWEN, _OTHER), given=(_volume(40_000),)))["cost"][1].split("\n")

    assert re.fullmatch(r"qwen3\.8-flash: \*\*\$[\d.]+ more\*\*, or about \$[\d.]+ more a month\.", lines[0]), lines[0]
    assert lines[1].startswith("1017: ")
    assert lines[2:] == [
        "Per 1,000 replies.",
        "A month is this eval's cost per reply times the team's estimate of 40,000 replies a month.",
    ]


def test_over_several_tests_the_cost_is_a_range_and_never_a_sum() -> None:
    def dearer_on_one(held: dict[str, Any]) -> None:
        _tests((0.05, -0.1), (0.05, -0.1), (0.05, -0.1))(held)
        (gap,) = [c for c in held["contrasts"] if (c["arm"], c["measure"], c["aspect"]) == (_OTHER, _COST, "place 1")]
        gap["delta"] *= 2

    one = _amount(_strip(_page())["cost"][1])
    several = _strip(_page(given=(dearer_on_one,)))["cost"][1]

    found = re.match(r"\*\*\$([\d.]+) to \$([\d.]+) more\*\* per 1,000 replies, depending on the test\.", several)
    assert found is not None, several
    assert float(found[1]) == pytest.approx(one, rel=0.02)
    assert float(found[2]) == pytest.approx(2 * one, rel=0.05)


def _cost_times(factor: float) -> _Change:
    """The page's cost, its changes and every range on it, times ``factor``."""

    def change(held: dict[str, Any]) -> None:
        measure = held["measures"][_COST]
        for held_arms in (measure["per_arm"], *measure["by_aspect"].values()):
            for stat in held_arms.values():
                stat.update({name: stat[name] * factor for name in ("mean", "sem", "p50", "p95") if stat.get(name)})
        for contrast in held["contrasts"]:
            if contrast["measure"] == _COST:
                contrast.update({name: contrast[name] * factor for name in ("delta", "baseline")})
                for name in ("interval", "luck_range"):
                    contrast[name] = [end * factor for end in contrast[name]] if contrast.get(name) else None

    return change


def _costs(*read: tuple[float | None, float], arm: str = _OTHER) -> _Change:
    """One arm's cost on as many tests as given, each its luck and how much of the first gap it is."""

    def change(held: dict[str, Any]) -> None:
        _tests(*[(0.05, -0.1)] * len(read))(held)
        for aspect in held["aspects"][1:]:
            aspect["name"] = None
        found = [c for c in held["contrasts"] if (c["arm"], c["measure"]) == (arm, _COST)]
        gap = found[0]["delta"]
        for contrast, (luck, part) in zip(found, read, strict=True):
            contrast.update(luck=luck, delta=gap * part, **({} if luck is not None else {"luck_range": None}))

    return change


def test_a_model_of_a_few_cents_per_1000_has_its_gap_in_figures_everywhere_on_the_page() -> None:
    """$0.05 against $0.06 per 1,000 printed "$0.01 more" beside "costs 26% more": the whole page counts per 1,000,000
    instead, its strip, its table, its Full results and its keys alike."""
    given = (_cost_times(1 / 40),)
    page, held = _page(given=given), _input(*given)
    assert page.compare is not None
    group = page.compare.groups[1]
    (row,) = group.rows
    text = _strip(page)["cost"][1]

    assert text.startswith(f"**${_amount(text):.2f} more** per 1,000,000 replies.") and _amount(text) > 5
    assert group.head.endswith("per 1,000,000 replies")
    assert row.change == f"+${_amount(text):.2f}"
    assert row.range is not None and len(set(row.range.text.split(" to "))) == 2
    assert 30 < _amount(row.control_value) < _amount(row.value) < 100
    written = doc_page_markdown(page)
    costs = [
        line
        for line in written.splitlines()
        if line.startswith("|") and ("Production cost" in line or "Cost per" in line)
    ]
    assert costs and all("per 1,000,000 replies" in line for line in costs), costs
    assert "under $0.01" not in written
    forms = PageForms.of(held)
    for key in (f"cost_per_1k.{_OTHER}", f"cost.gap.{_OTHER}.{_CONTROL}.per_1k", f"contrast.{_OTHER}.{_COST}.interval"):
        said = format_figure(resolve(key, held), forms=forms)
        assert said.endswith(" per 1,000,000 replies"), (key, said)


def test_a_change_of_no_size_beside_costs_of_dollars_leaves_the_page_per_1000() -> None:
    """A gap of a hundredth of a cent beside $1.90 is nothing: the page never reads $1,900 for it."""

    def alike(held: dict[str, Any]) -> None:
        for contrast in held["contrasts"]:
            if contrast["measure"] == _COST:
                held["measures"][_COST]["per_arm"][contrast["arm"]]["mean"] = contrast["baseline"] + 1e-7
                contrast.update(delta=1e-7, interval=[-1e-7, 3e-7], luck_range=[-1e-7, 3e-7])
        held["measures"][_COST]["per_arm"][_CONTROL]["mean"] = held["contrasts"][0]["baseline"]

    page = _page(given=(alike,))
    assert page.compare is not None and page.compare.groups[1].head.endswith("per 1,000 replies")
    assert _strip(page)["cost"][1].split("\n")[0].endswith("per 1,000 replies.")


def test_with_no_level_beside_it_the_gap_is_the_difference_of_the_two_figures_the_table_prints() -> None:
    """An input frozen before a comparison held the control's level printed $2.54 and $2.55, and "$0.01 less"."""

    def frozen_before(held: dict[str, Any]) -> None:
        costs = held["measures"][_COST]["per_arm"]
        costs[_CONTROL]["mean"], costs[_OTHER]["mean"] = 0.00254, 0.00255
        for contrast in held["contrasts"]:
            contrast.update(baseline=None, luck=None, luck_range=None)
            if contrast["measure"] == _COST:
                contrast.update(delta=-0.00001, interval=[-0.0003, 0.00027])

    page = _page(given=(frozen_before,))
    assert page.compare is not None
    (row,) = page.compare.groups[1].rows
    assert (row.control_value, row.value, row.change) == ("$2.54", "$2.55", "+$0.01")
    assert _strip(page)["cost"][1].startswith("**$0.01 more** per 1,000 replies.")


@pytest.mark.parametrize(
    ("read", "said"),
    [
        ([(0.001, 1.0), (0.04, 2.0)], ""),
        ([(0.001, 1.0), (0.14, 2.0)], " (not shown on place 1)"),
        ([(0.14, 1.0), (0.3, 2.0)], " (not shown on any test)"),
        ([(0.14, 1.0)], " (not shown)"),
        ([(0.07, 1.0)], " (not shown)"),
        ([(0.001, 1.0), (0.2, 2.0), (0.2, 1.5), (0.2, 1.2)], " (not shown on 3 of 4 tests)"),
    ],
)
def test_what_switching_costs_says_which_test_does_not_show_it(
    read: list[tuple[float | None, float]], said: str
) -> None:
    """In the table's own words: a saving set in bold beside a row that is not shown is no fact yet."""
    page = _page(given=(_costs(*read),))
    first = _strip(page)["cost"][1].split("\n")[0]
    across = ", depending on the test" if len(read) > 1 else ""

    assert first.endswith(f" per 1,000 replies{across}{said}."), first
    assert page.compare is not None
    unshown = [row for row in page.compare.groups[1].rows if not row.so.endswith("(shown)")]
    assert bool(unshown) == bool(said)


def test_each_of_several_arms_says_on_its_own_line_which_test_does_not_show_its_cost() -> None:
    lines = _strip(_page(arms=(_QWEN, _OTHER), given=(_costs((0.001, 1.0), (0.14, 2.0)), _volume(40_000))))["cost"][1]

    qwen, other, *_ = lines.split("\n")
    assert "not shown" not in qwen
    assert re.search(r"\*\* \(not shown on place 1\), or about \$", other), other


def test_gaps_that_print_alike_depend_on_no_test() -> None:
    same = _strip(_page(given=(_costs((0.001, 1.0), (0.001, 1.0)),)))["cost"][1]
    assert " per 1,000 replies.\n" in same

    none = _strip(_page(given=(_costs((1.0, 0.0), (1.0, 0.0)),)))["cost"][1]
    assert none.startswith("**Nothing more** per 1,000 replies.\n")


def test_a_month_of_one_reply_is_said_as_one_and_a_bound_is_not_about() -> None:
    page = _page(given=(_volume(1),))
    month = _strip(page)["cost"][1].split("\n")[1]

    assert month.startswith("Under $0.01 more a month: ") and month.endswith("estimate of 1 reply a month.")
    (method,) = [item.text for item in page.method if item.term == "Costs a month"]
    assert " times 1 reply a month" in method


def test_one_case_both_arms_ran_is_a_case() -> None:
    assert SHARED_CASES.format(cases=cases_counted(1, "1")) == "over the 1 case both ran"
    assert SHARED_CASES.format(cases=cases_counted(20, "20")) == "over the 20 cases both ran"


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


def _weighed(*conditions: str) -> _Change:
    """The two caveats on this page that could reverse the call, first the judge's, each with its condition."""
    ids = ("judge_uncalibrated", "confound:observed:reasoning_ratio")

    def change(doc: dict[str, Any]) -> None:
        doc["confidence"]["caveats"] = [
            {"id": one, "material_if": condition} for one, condition in zip(ids, conditions, strict=True)
        ]

    return change


@pytest.mark.parametrize(
    "remark",
    [
        "Only for the lean, whose range reaches the gate.",
        "only on the same condition as cost",
        "Material to any call: nothing was declared",
        "Material only for claims that one arm beats another",
        "Every gate but latency is judged",
        "Where the lean leads by little",
        "the high applies to the cost reading",
    ],
)
def test_a_condition_that_finishes_no_if_stays_beside_its_caveat_and_the_next_one_is_read(remark: str) -> None:
    """Stored documents hold remarks there. After an "if" one says nothing: "If Only for the lean"."""
    page = _page(_weighed(remark, "1017 spends its limit on reasoning"))

    assert _strip(page)["change"][1] == "If 1017 spends its limit on reasoning."
    judge = page.confidence.leads[0]
    assert (judge.text, judge.remark) == ("", remark[:1].upper() + remark[1:].rstrip("."))
    for form in (doc_page_markdown, above_appendix_text):
        assert f"a person checking the judge's scoring. {judge.remark}." in form(page)
    assert "matters if" not in doc_page_markdown(page).split("Before relying on this")[1].split("\n")[0]
    # With none that finishes one, nothing is said in its place.
    assert "change" not in _strip(_page(_weighed(remark, remark)))


@pytest.mark.parametrize(
    ("written", "said"),
    [
        ("Material if the judge is lenient.", "If the judge is lenient."),
        ("Only if, on new cases, the judge is lenient", "If on new cases, the judge is lenient."),
        ("Material only if the judge is lenient", "If the judge is lenient."),
        ("The judge is lenient", "If the judge is lenient."),
        ("no person would score the replies alike", "If no person would score the replies alike."),
        ("1017 is judged apart", "If 1017 is judged apart."),
    ],
)
def test_a_condition_reads_as_the_clause_after_if_however_it_opens(written: str, said: str) -> None:
    page = _page(_weighed(written, "only for cost"))
    assert _strip(page)["change"][1] == said


@pytest.mark.parametrize("name", [*PROTOTYPE1_DOCS, *LATER_DOCS])
def test_no_stored_document_s_strip_holds_an_if_its_words_do_not_finish(name: str) -> None:
    held = ReportInput.model_validate(snapshot_of(name).report_input)
    page = build(ReportDoc.model_validate(converted_doc(name)), held, strict=False)

    said = " ".join(part.text for part in page.strip)
    assert not re.search(r"\bIf (?:only|material|every|where|when|high|the high|if)\b", said, re.IGNORECASE), said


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
    # The interval the campaign's call is made on (owner ruling, 2026-12-24): it reaches past no change, as the words say.
    assert row.range.text == "-7.4 to +2.6 pts" and row.so == "1017 no worse than the margin"
    assert "likely range -7.4 to +2.6 pts" in drawn and 'class="viz-zero"' in drawn
    assert f"<title>Change {row.change}, likely range -7.4 to +2.6 pts</title>" in drawn, "said to who cannot see it"
    for form in (doc_page_markdown(page), above_appendix_text(page)):
        assert "| Likely range (adjusted for 16 comparisons) |" in form and "-7.4 to +2.6 pts" in form
        assert "line is the change's likely range (adjusted for 16 comparisons); the upright line is no change." in form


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
    assert page.compare is not None and "upright line" not in " ".join(page.compare.notes)
    assert why in doc_page_markdown(page)


def test_two_amounts_of_money_are_drawn_as_two_bars_that_say_themselves() -> None:
    drawn = _drawn(_page())

    (said,) = re.findall(r'<svg class="viz-bars".*?<title>(.*?)</title>', drawn)
    assert re.fullmatch(r"\$[\d.]+ against \$[\d.]+", said)
    assert drawn.count("26% more (shown)") == 1, "the word a pass rate's row says, once"


@pytest.mark.parametrize(
    ("luck", "quick", "figure"),
    [
        (0.46, True, "46% of the time"),
        (0.97, True, "almost always"),
        (0.46, False, "46% of the time"),
        (1.0, False, "often"),
    ],
)
def test_a_row_with_no_clear_difference_prints_its_luck_beside_it_however_high(
    luck: float, quick: bool, figure: str
) -> None:
    """The figure is what keeps the words from reading as "the same" (owner, 2026-12-24). A campaign's, corrected over many
    comparisons, is a bound that stops at 1, so past half the time it says how often and no share."""
    drawn = _drawn(_page(given=(_tests((luck, -0.01)), *([make_quick] if quick else []))))

    assert f'No clear difference<span class="luck">luck: {figure}</span>' in drawn
    assert "luck: under 0.1% of the time" in drawn, "its cost, which is shown, keeps its own"


def test_a_measure_that_is_neither_the_pass_rate_nor_money_is_named_beside_its_figure() -> None:
    """A phone hides the column heads, so a judge's score with nothing before it is a bare number."""

    def judged(doc: dict[str, Any]) -> None:
        doc["compare"]["measures"] = ["__outcome__", _COST]

    page = _page(judged, arms=(_QWEN, _OTHER))
    assert page.compare is not None
    score = page.compare.groups[0].measure
    assert score and re.findall(r'data-of="([^"]*)"', _drawn(page)) == [score, "Extra"] * 2


def test_every_figure_says_whose_it_is_where_a_phone_stacks_the_row() -> None:
    assert re.findall(r'data-of="([^"]*)"', _drawn(_page())) == [
        "September passes",
        "1017 passes",
        "September costs",
        "1017 costs",
    ]
    assert re.findall(r'data-of="([^"]*)"', _drawn(_page(arms=(_QWEN, _OTHER)))) == ["Passes", "Extra"] * 2


def _spreads(*spreads: float | None) -> _Change:
    """How far one case's change spreads on each test, in points; None for a test whose readings state none."""

    def change(held: dict[str, Any]) -> None:
        for aspect, spread in zip(held["aspects"], spreads, strict=True):
            aspect["readings"] = [
                {**reading, "precision": {**(reading.get("precision") or {}), "case_spread": spread}}
                for reading in aspect["readings"]
            ]

    return change


@pytest.mark.parametrize("quick", [False, True], ids=["campaign", "quick"])
@pytest.mark.parametrize(
    ("spreads", "said"),
    [
        ((20.0,), "a real gap in pass rate smaller than about {0} points"),
        ((20.0, 20.0), "a real gap in pass rate smaller than about {0} points"),
        ((20.0, 60.0), "a real gap in pass rate smaller than about {0} to {1} points (depending on the test)"),
        ((60.0, None), "a real gap in pass rate on Character adherence (v2) smaller than about {0} points"),
    ],
)
def test_one_line_first_under_the_table_says_how_big_a_gap_may_not_show_in_the_page_s_words(
    spreads: tuple[float | None, ...], said: str, quick: bool
) -> None:
    """Of the page's own words: a plain paired test where a gap is shown over the campaign's 16 comparisons, or, on a quick
    comparison, at the most luck that reads as likely, which the line names, since a launch estimate reads the same run at another;
    never the stricter test, whose size is in Method under what it reads, a margin (owner ruling, 2026-12-24: it
    no longer decides better or worse)."""
    given = (_tests(*[(0.05, -0.1)] * len(spreads)), _spreads(*spreads), *([make_quick] if quick else []))
    held = _input(*given)
    stated = [one.id for one, spread in zip(held.aspects, spreads, strict=True) if spread]
    prefixes = [f"settle.passed.{aspect}.{_OTHER}.{_CONTROL}" for aspect in stated]
    cases = int(float(str(resolve(f"{prefixes[0]}.cases", held).value)))
    edge = LUCK_EDGE if quick else 0.05 / 16
    gaps = [round(paired_detectable_difference(cases, spread, alpha=edge)) for spread in spreads if spread]
    strict = [round(float(str(resolve(f"{prefix}.detectable_gap_strict", held).value))) for prefix in prefixes]
    ending = "may read here as no clear difference (luck over 10%)" if quick else "may not be shown here"
    line = f"With this many cases, {said.format(*gaps)} {ending}."
    assert LUCK_EDGE == 0.10, "the level the line names is the one its size is read at"

    page = _page(given=given)

    assert page.compare is not None and page.compare.missed == line
    for form in (doc_page_html, doc_page_markdown, above_appendix_text):
        assert form(page).count(line) == 1
        assert form(page).index(line) < form(page).index("the upright line is no change")
    (method,) = [term.text for term in page.method if term.term == "Page one's table"]
    assert "which a margin is read by, would usually call a gap in pass rate" in method
    assert all(f"{points}" in method for points in strict) and (not quick or max(strict) > max(gaps))
    assert "would usually call a gap in pass rate" not in above_appendix_text(page)


def _in_common(shared: int, *, of: int) -> _Change:
    """Every test's change read on the ``shared`` cases both arms ran, of the ``of`` each ran."""

    def change(held: dict[str, Any]) -> None:
        for aspect in held["aspects"]:
            aspect["readings"] = [
                {**reading, "cases": [of, of], "paired_cases": shared} for reading in aspect["readings"]
            ]

    return change


def test_the_gap_a_page_can_miss_is_read_on_the_cases_both_arms_ran() -> None:
    """Two arms of 40 cases with 20 in common are read on those 20 alone, so that is the run the sizes are for, in the
    page's own words and for the test a margin is read by, at a first look's level: 40 cases would tell 19 points, or 20."""
    page = _page(given=(_spreads(30.0), _in_common(20, of=40)))
    assert page.compare is not None and "smaller than about 29 points" in page.compare.missed
    (method,) = [term.text for term in page.method if term.term == "Page one's table"]
    assert "36 points" in method
    assert [round(paired_detectable_difference(cases, 30.0, alpha=0.05 / 16)) for cases in (20, 40)] == [29, 19]


def test_no_line_on_a_missed_gap_where_no_case_s_change_is_stated() -> None:
    page = _page()
    assert page.compare is not None and page.compare.missed == ""


def test_the_missed_gap_is_said_alike_with_no_control_and_the_stricter_test_s_reach_is_not() -> None:
    """The size is read on two arms' paired change, one case at a time, whether or not one of them is the control. A
    campaign with none has no margin to read, so Method states no reach of the test that reads one."""
    given = _spreads(20.0)
    controlled, chosen = _page(given=(given,)), _page(given=(given, _no_control))
    assert controlled.compare is not None and chosen.compare is not None
    assert chosen.compare.missed == controlled.compare.missed != ""
    assert "stricter test" in controlled.compare.aside and "stricter test" not in chosen.compare.aside


def test_a_next_step_prints_what_its_rerun_costs() -> None:
    key = f"settle.passed.{_LEAD}.{_OTHER}.{_CONTROL}"
    text = f"Rerun {{{key}.cases_needed_80}} cases per arm, up from {{{key}.cases}}: about {{{key}.cost_needed_80}}."

    (step,) = _page(_set(next=[{"text": text, "settles": "Whether it holds."}]), given=(_spreads(20.0),)).next

    assert re.fullmatch(r"Rerun \d+ cases per arm, up from 299: about \$\d+\.\d\d\.", step.text)


# --- no control ----------------------------------------------------------------------------------------------------


def test_with_no_control_nothing_is_switched_to_and_one_line_says_the_versions_are_compared_two_at_a_time() -> None:
    """The line stands beside a pair shown worse, so it says how the versions are read and never takes that back."""
    page = _page(_set(recommends=[], headline="September costs less"), arms=(_QWEN, _OTHER), given=(_no_control,))
    strip = _strip(page)

    settles = page.next[0].settles
    assert strip["do"] == ("What a rerun should settle", settles)
    pairs = (
        "No version was named the control before the run, so the versions are compared with each other, two at a time."
    )
    assert strip["sure"][1].startswith(f"{pairs}\n") and above_appendix_text(page).count(pairs) == 1
    assert strip["cost"][0] == "What the choice costs" and "Each against September, per 1,000" in strip["cost"][1]
    drawn = _drawn(page)
    assert "How it differs" in drawn and ">Option</th>" in drawn and "Shown worse" in drawn
    code_s = [strip["do"][0], *strip["sure"], *strip["cost"], strip["change"][0], re.sub("<[^>]+>", " ", drawn)]
    first = " ".join(code_s)
    assert not re.search(r"\b(switch\w*|keep|candidate)\b", first, re.I), first


def test_a_choice_its_gates_decide_says_which_to_pick() -> None:
    page = _page(_set(recommends=[_QWEN]), arms=(_QWEN, _OTHER), given=(_no_control,))

    assert _strip(page)["do"] == ("What to do", "Pick qwen3.8-flash.")
