"""One figure is behind every word a campaign's pages say of a gap (owner ruling, 2026-12-24).

A comparison a campaign is decided on is called at 5% or less: how often luck alone would give a gap that big on at least
one of them all, over every read. The word a page prints, the range it draws, the verdict it stores and the token a gate
reads are taken from that figure, so none can say a gap is clearly worse where another calls it nothing. Any other
comparison is a lead: a number, and no word. :func:`test_the_word_the_range_the_verdict_and_the_token_agree` holds it over
campaigns of every state and every fixture page.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from functools import partial

import pytest

from threetears.evals.analysis.gate import gate_verdicts
from threetears.evals.analysis.report.block_spec import block_look
from threetears.evals.analysis.report.blocks import TableBlock
from threetears.evals.analysis.report.doc_page.compare import compare_table
from threetears.evals.analysis.report.doc_page.model import DocCompare
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.grammar import figure_key_grammar
from threetears.evals.analysis.report.keys.luck import ChangeLuck, contrast_luck
from threetears.evals.analysis.report.luck_words import LUCK_WITHHELD
from threetears.evals.analysis.luck import LUCK_EDGE
from threetears.evals.analysis.report.parts.full_results import LaidTable, every_table, laid_out
from threetears.evals.analysis.report_input import Contrast, Reading, ReportInput
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA
from threetears.evals.analysis.style import ADDED_WITH_NO_PLAN, GLOSSARY, lint_prose
from threetears.evals.harness.writer_cases import WriterCaseFile
from threetears.evals.kernel.report_doc import PageCompare

from packages.evals.tests.campaign_moment_support import BEFORE, CHECK, CONTROL, Launch, Moment, campaign_at, raised
from packages.evals.tests.report_doc_support import LATER_DOCS, snapshot_of
from packages.evals.tests.fixtures.writer_cases.export_held_out_cases import HELD_OUT_DIR

#: Two checks a trial has to pass, so the pass rate the campaign is decided on is a reading of its own and each check a lead.
_at = partial(campaign_at, two_checks=True)

_CHECK = f"goal_state:{CHECK}"
_THREE = {"billing": BEFORE, "tone": BEFORE, "refunds": BEFORE}
_TWO = {"billing": BEFORE, "tone": BEFORE}


def _pair(aspect: str, passes: list[int], *, base: int = 8, at: float = 0.0) -> list[Launch]:
    return [Launch(CONTROL, raised(0, base=base), aspect, at), Launch("v2", passes, aspect, at)]


def _dropped(worse: int, *, base: int = 14) -> list[int]:
    """A version that fails ``worse`` of the cases the control passes ``base`` of."""
    return [int(index < base - worse) for index in range(20)]


#: Campaigns of every state a row can be in: called either way, likely and not shown, level, too few cases apart, a drop
#: inside the margin, waiting, late, past its plan, read again with no plan, with a cost it is not decided on, and held for
#: the trials the setup lost, inside a margin too.
_CAMPAIGNS: dict[str, Callable[[], Moment]] = {
    "called and not shown": lambda: _at(
        [*_pair("billing", raised(9)), *_pair("tone", raised(6))], aspects=_THREE, planned=1
    ),
    "worse": lambda: _at(
        [*_pair("billing", _dropped(11), base=14), *_pair("tone", _dropped(6), base=14)], aspects=_TWO, planned=1
    ),
    "level": lambda: _at([*_pair("billing", raised(0)), *_pair("tone", raised(3))], aspects=_TWO, planned=1),
    "inside the margin": lambda: _at(_pair("billing", _dropped(8), base=14), planned=1, margin=80.0),
    "waiting": lambda: _at(
        [
            Launch(CONTROL, raised(0, base=2)),
            replace(Launch("v2", raised(9, base=2)), status="running", landed=14),
        ],
        planned=1,
    ),
    "late": lambda: _at([*_pair("billing", raised(7)), Launch("v9", raised(9), at=200.0)], planned=1),
    "past its plan": lambda: _at([*_pair("billing", raised(9)), *_pair("billing", raised(9), at=300.0)], planned=1),
    "read again": lambda: _at([*_pair("billing", raised(9)), *_pair("billing", raised(9), at=300.0)]),
    "a small drop inside the margin": lambda: _at(_pair("billing", _dropped(2), base=14), planned=1, margin=40.0),
    "several aspects inside and not": lambda: _at(
        [*_pair("billing", _dropped(8), base=14), *_pair("tone", _dropped(2), base=14)],
        aspects=_TWO,
        planned=1,
        margin=60.0,
    ),
    "billed": lambda: _at(_pair("billing", raised(9)), billed=True, planned=1),
    # Six of v2's twenty trials lost against none: too uneven to compare the two, whatever is left shows.
    "held for lost trials": lambda: _at(
        [Launch(CONTROL, raised(0)), Launch("v2", raised(9), lost=range(6))], planned=1
    ),
    "held for lost trials inside the margin": lambda: _at(
        [Launch(CONTROL, raised(0)), Launch("v2", raised(9), lost=range(6))], planned=1, margin=80.0
    ),
}


def _inputs() -> Iterator[tuple[str, Callable[[], ReportInput]]]:
    for name, build in _CAMPAIGNS.items():
        yield name, lambda build=build: build().written_from  # type: ignore[misc]
    for name in LATER_DOCS:
        yield name, lambda name=name: ReportInput.model_validate(snapshot_of(name).report_input)  # type: ignore[misc]
    for path in sorted(HELD_OUT_DIR.glob("*.json.gz")):
        yield (
            path.name.removesuffix(".json.gz"),
            lambda path=path: ReportInput.model_validate(  # type: ignore[misc]
                WriterCaseFile.read(path).snapshot.report_input
            ),
        )


def _ahead(report_input: ReportInput, contrast: Contrast) -> str | None:
    """Which of a choice's two versions its pair's reading says is ahead."""
    pairs = [
        pair
        for one in report_input.aspects
        if contrast.aspect in (None, one.id)
        for pair in one.pairs
        if {*pair.arms} == {contrast.arm, contrast.control}
    ]
    (pair,) = pairs
    return pair.ahead


def _agrees(report_input: ReportInput, read: ChangeLuck, contrast: Contrast) -> None:
    """One comparison's word, range and verdict, each off the one figure."""
    word, called = read.verdict(), contrast.verdict in ("improved", "regressed")
    if read.lead:
        assert not called and "better" not in word and "worse" not in word, "a lead has a number and no word"
        assert contrast.lead and read.range_level == pytest.approx(0.95)
        return
    if read.opposed:
        assert not called and contrast.luck_range is None
        return
    assert read.over is not None and read.luck == contrast.luck
    if contrast.verdict == "untested":
        # With no control its pair's reading is what calls it.
        ahead = _ahead(report_input, contrast)
        called = ahead is not None
        assert not called or read.better is (ahead == contrast.arm)
    assert read.shown == called, f"the figure {read.luck} and the verdict {contrast.verdict}"
    if contrast.interval is not None:
        assert contrast.luck_range == contrast.interval, "the range is the interval it is called on"
    if contrast.luck_range is not None:
        low, high = contrast.luck_range
        assert (not low <= 0 <= high) == called, f"{contrast.luck_range} for a luck of {read.luck}"
    assert read.told or not called, f"called {contrast.verdict}, and the page says {word!r}"
    assert ("not shown" in word) == (read.told and not called and not read.within), f"{word!r}, {contrast.verdict}"
    if called and read.better is not None and not read.spend:
        assert ("better" in word, "worse" in word) == (read.better, not read.better)


@pytest.mark.parametrize("build", [pytest.param(build, id=name) for name, build in _inputs()])
def test_the_word_the_range_the_verdict_and_the_token_agree(build: Callable[[], ReportInput]) -> None:
    report_input = build()
    read = [(contrast_luck(report_input, one), one) for one in report_input.every_contrast]
    for luck, contrast in read:
        if luck is not None:
            _agrees(report_input, luck, contrast)
        else:
            assert contrast.luck_range is None


# --- one state on every surface ------------------------------------------------------------------------------------

#: What a surface comes to on a comparison, by its words: the first of these they hold.
_COMES_TO = (
    ("worse, inside", r"worse.*within the margin"),
    ("inside", r"no worse than the margin"),
    ("not judged", r"not judged|there is no verdict"),
    ("open", r"not shown|no clear difference|too few to tell|no separation|undecided|unclear|no call|not measured"),
    ("better", r"\bbetter\b"),
    ("worse", r"\bworse\b"),
)

#: What the same is typed as, where it is stored: one nobody may judge yet is typed as undecided.
_TYPED = {
    "better": ("improved", "better", "passed"),
    "worse": ("regressed", "worse", "failed"),
    # Typed for a gate as the margin's own, and marked shown worse.
    "worse, inside": ("regressed", "worse", "passed"),
    "inside": ("equivalent", "within_margin", "passed"),
    "open": ("not_separated", "unclear", "undecided"),
    "not judged": ("not_separated", "unclear", "undecided"),
}


def _comes_to(text: str) -> str:
    found = next((state for state, said in _COMES_TO if re.search(said, text, re.IGNORECASE)), None)
    assert found is not None, f"no state in {text!r}"
    return found


def _on_the_pass(report_input: ReportInput) -> list[tuple[Contrast, Reading]]:
    """Each comparison of the pass rate a campaign is decided on, with its row."""
    rows = {(one.id, row.arm): row for one in report_input.aspects for row in one.readings}
    (only,) = (one.id for one in report_input.aspects) if len(report_input.aspects) == 1 else (None,)
    decides = any(family.decides for family in report_input.contrast_families)
    held = [one for one in report_input.contrasts if one.kind == "trial" and decides]
    return [(one, rows[one.aspect or str(only), one.arm]) for one in held if (one.aspect or str(only), one.arm) in rows]


def _written(report_input: ReportInput, contrast: Contrast) -> dict[str, str]:
    """What page one and the full results come to on one comparison."""
    luck = contrast_luck(report_input, contrast)
    said = {"its word": luck.verdict() if luck is not None else LUCK_WITHHELD[str(contrast.luck_withheld)].head}
    names = [
        str(name).casefold() for one in report_input.aspects if one.id == contrast.aspect for name in (one.id, one.name)
    ]
    table = _table(report_input, "passed", arms=(contrast.arm,))
    (row,) = [
        one
        for group in table.groups
        for one in group.rows
        if one.aspect is None or not names or one.aspect.casefold() in names
    ]
    said["page one"] = row.so
    if table.sure and sum(len(group.rows) for group in table.groups) == 1:
        said["how sure"] = table.sure.split("\n")[0]
    look = block_look(report_input, fact_arms(report_input))
    (full,) = [
        one for one in every_table(report_input, look, forms=PageForms.of(report_input)) if one.name == "contrasts"
    ]
    (cells,) = [
        cells
        for cells in full.rows
        if cells["arm"].text.endswith(row.arm or contrast.arm)
        and cells["measure"].text == "Pass rate"
        and ("aspect" not in cells or cells["aspect"].text.casefold() in names)
    ]
    said["the full results"] = cells["verdict"].text
    return said


def _paged(moment: Moment, aspect: str, arm: str) -> dict[str, str]:
    """What the code-only pages come to on one comparison: the campaign's, and its aspect's."""
    tables = {block.name: block for block in _tables(moment)}
    (row,) = [one for one in tables["aspects"].rows if (one["aspect"].text, one["arm"].text) == (aspect, arm)]
    (column,) = [one.key for one in tables["scorecard"].columns if one.header.startswith(arm)]
    (cell,) = [one[column].text for one in tables["scorecard"].rows if one["aspect"].text == aspect]
    lead = next(line for line in moment.page().splitlines() if line.startswith("**"))
    (first,) = [
        said
        for said in re.split(r"(?=Pass rate(?: on \w+)?: |On \w+: )", lead.removeprefix("**"))
        if re.search(rf"\b{arm}\b", said)
        and re.match(rf"(?:Pass rate )?on {aspect}: |(?!.*?(?<!graded )\bon \w+: )", said, re.I)
    ]
    (page,) = [one for one in moment.report.aspects if one.aspect == aspect]
    (compared,) = [one for one in page.report.blocks if isinstance(one, TableBlock) and one.name == "comparisons"]
    (its,) = [
        one
        for one in compared.rows
        if one["reading"].text == "Pass rate" and ("contrast" not in one or one["contrast"].text == arm)
    ]
    return {
        "the matrix": cell,
        "its fold": row["reading"].text,
        **({"its fold's verdict": row["so"].text} if "so" in row else {}),
        "the first sentence": first,
        "its aspect's page": its["verdict"].text,
    }


@pytest.mark.parametrize("name", _CAMPAIGNS)
def test_every_page_verdict_and_gate_comes_to_the_same_on_a_comparison(name: str) -> None:
    """One comparison comes to one thing wherever it is said: its word, page one with how sure it is, the full results, the
    matrix and its fold, the first sentence, its aspect's page, its row, the verdict stored and whether a build fails."""
    moment = _CAMPAIGNS[name]()
    report_input = moment.written_from
    read = _on_the_pass(report_input)
    assert read
    for contrast, row in read:
        aspect = contrast.aspect or "billing"
        said = {**_written(report_input, contrast), **_paged(moment, aspect, contrast.arm)}
        states = {place: _comes_to(text) for place, text in said.items()}
        (state,) = {*states.values()} if len({*states.values()}) == 1 else (states,)
        assert isinstance(state, str), {place: (states[place], text) for place, text in said.items()}
        (typed,) = [
            one
            for one in moment.verdicts
            if (one.kind, one.name, one.aspect, one.arm) == ("contrast", "passed", aspect, contrast.arm)
        ]
        gate = gate_verdicts([typed], fail_on=["regressed"])
        both = state == "worse, inside"
        assert (contrast.verdict, row.reading, gate.outcome) == _TYPED[state], (state, typed.words)
        assert typed.outcome == ("equivalent" if both else contrast.verdict), typed.words
        assert (contrast.within_margin, typed.shown_worse) == (both, both), typed.words
        strict = gate_verdicts([typed], fail_on=["regressed", "not-separated", "untested"]).outcome
        assert strict == ("passed" if gate.outcome == "passed" else "failed"), (state, typed.words)


@pytest.mark.parametrize("build", [pytest.param(build, id=name) for name, build in _inputs() if name not in _CAMPAIGNS])
def test_page_one_the_full_results_and_the_row_come_to_the_same_on_a_stored_campaign(
    build: Callable[[], ReportInput],
) -> None:
    report_input = build()
    for contrast, row in _on_the_pass(report_input):
        said = _written(report_input, contrast)
        states = {place: _comes_to(text) for place, text in said.items()}
        assert len({*states.values()}) == 1, {place: (states[place], text) for place, text in said.items()}
        assert (contrast.verdict, row.reading) == _TYPED[states["its word"]][:2], said


def test_a_choice_says_the_same_of_a_pair_everywhere() -> None:
    """Which of two versions is ahead, where a campaign names no control: the pair's reading, its word, the matrix, the pairs'
    fold, the first sentence and the full results."""
    named = {CONTROL: BEFORE, "v2": BEFORE, "v3": BEFORE}
    launches = [Launch(CONTROL, raised(0)), Launch("v2", raised(9)), Launch("v3", raised(6))]
    moment = _at(launches, choice=True, arms=named)
    report_input = moment.written_from
    tables = {block.name: block for block in _tables(moment)}
    lead = next(line for line in moment.page().splitlines() if line.startswith("**"))
    (matrix,) = [row for row in tables["scorecard"].rows if row["aspect"].text == "billing"]
    of = {one.header.split(" ")[0]: matrix[one.key].text for one in tables["scorecard"].columns if one.key in matrix}
    look = block_look(report_input, fact_arms(report_input))
    (full,) = [
        one for one in every_table(report_input, look, forms=PageForms.of(report_input)) if one.name == "exploratory"
    ]
    ((pairs, held),) = [(one.pairs, one) for one in report_input.aspects]
    assert [pair.ahead for pair in pairs] == ["v2", None, None], held.id
    for pair in pairs:
        first, second = pair.arms
        (contrast,) = [
            one for one in report_input.exploratory if one.kind == "trial" and {one.arm, one.control} == {first, second}
        ]
        luck = contrast_luck(report_input, contrast)
        assert luck is not None and not luck.lead
        (fold,) = [one for one in tables["pairs"].rows if (one["first"].text, one["second"].text) == (first, second)]
        (row,) = [
            one
            for one in full.rows
            if one["measure"].text == "Pass rate" and one["arm"].text == f"{contrast.arm} against {contrast.control}"
        ]
        assert row["verdict"].text.lower() == luck.verdict().lower()
        assert fold["ahead"].text == (pair.ahead or "no separation")
        other = second if pair.ahead == first else first
        if pair.ahead is None:
            assert not luck.shown and _comes_to(luck.verdict()) == "open"
            assert f"leaves {first} and {second} undecided" in lead
            assert f"ahead of {second}" not in of[first] and f"ahead of {first}" not in of[second]
        else:
            assert _comes_to(luck.verdict()) == ("better" if pair.ahead == contrast.arm else "worse")
            assert f"{pair.ahead} ahead of {other}" in lead and f"ahead of {other}" in of[pair.ahead]


def _tables(moment: Moment) -> list[TableBlock]:
    return [block for block in moment.report.blocks if isinstance(block, TableBlock)]


# --- a row on which no case moved ----------------------------------------------------------------------------------


def _reads(moment: Moment, aspect: str = "billing", arm: str = "v2") -> str:
    """What the campaign page's fold says a row shows."""
    (table,) = [block for block in _tables(moment) if block.name == "aspects"]
    (row,) = [one for one in table.rows if (one["aspect"].value, one["arm"].value) == (aspect, arm)]
    return str(row["reading"].value)


def test_a_row_on_which_no_case_moved_was_read_and_is_no_call() -> None:
    """No case came out differently, so there is no gap to put an interval on; the row was read all the same."""
    moment = campaign_at([*_pair("billing", raised(0)), *_pair("tone", raised(3))], aspects=_TWO, planned=1)
    row = moment.row()
    assert (row.interval, row.change, row.reading, row.alike) == (None, 0, "unclear", True)
    assert _reads(moment) == _reads(moment, "tone") == "No call"


@pytest.mark.parametrize(
    ("moment", "arm", "said"),
    [
        (
            lambda: campaign_at(
                [Launch(CONTROL, raised(0)), replace(Launch("v2", raised(0)), status="running", landed=14)], planned=1
            ),
            "v2",
            "not judged yet: a run has not finished",
        ),
        # Its matrix cell and the fold's own verdict column say why.
        (
            lambda: campaign_at([*_pair("billing", raised(9)), Launch("v9", raised(0), at=200.0)], planned=1),
            "v9",
            "not judged",
        ),
        (
            lambda: campaign_at([*_pair("billing", raised(0)), Launch("v2", raised(0), at=300.0)], planned=1),
            "v2",
            "not judged: read past the last look planned",
        ),
    ],
    ids=["waiting", "late", "past its plan"],
)
def test_a_level_row_nothing_was_read_of_keeps_its_own_reason(
    moment: Callable[[], Moment], arm: str, said: str
) -> None:
    held = moment()
    row = held.row(arm)
    assert (row.change, row.interval, row.alike) == (0, None, False)
    assert _reads(held, arm=arm) == said, row.reason
    assert row.reason


# --- what page one says ---------------------------------------------------------------------------------------------


def _table(report_input: ReportInput, *measures: str, arms: Sequence[str] = ("v2",)) -> DocCompare:
    look = block_look(report_input, fact_arms(report_input))
    compare = PageCompare.model_validate({"arms": list(arms), "measures": list(measures)})
    found = compare_table(report_input, compare, look, forms=PageForms.of(report_input))
    assert found is not None
    return found


def _promise(table: DocCompare) -> str:
    """What "shown" promises, which stands once, right under what luck is."""
    (at,) = [at for at, note in enumerate(table.notes) if note.startswith("A gap is shown when")]
    assert "“Luck” is how often" in table.notes[at - 1]
    return table.notes[at]


def test_page_one_says_what_shown_means_once_and_what_the_call_stands_on() -> None:
    table = _table(_CAMPAIGNS["called and not shown"]().written_from, "passed")
    assert _promise(table) == (
        "A gap is shown when its luck is 5% or less: if the versions behaved alike, at most 1 campaign in 20 would show any. "
        "With 20 cases, a kind of case rarer than about 1 in 7 may be missing, and this cannot speak for it."
    )
    assert lint_prose(_promise(table)) == []
    strong, stands = table.sure.split("\n")
    assert strong == "**Quality: partly shown.** Likely better on 1 of 2 tests, likely better, not shown on 1."
    assert stands == "Billing: luck alone would do this 1% of the time, over 3 comparisons. 20 cases, each run once."
    assert [(row.so, row.shown) for group in table.groups for row in group.rows] == [
        ("v2 likely better", True),
        ("v2 likely better, not shown", False),
    ]


def test_a_reading_the_campaign_is_not_decided_on_gives_its_luck_as_a_number() -> None:
    held = _CAMPAIGNS["called and not shown"]().written_from
    table = _table(held, _CHECK, "passed")
    assert table.sure.index("**Pass rate:") < table.sure.index("a lead"), "what the campaign is decided on comes first"
    checked, passed = table.groups
    assert {(row.strength, row.so) for row in checked.rows} == {("lead", "v2, a lead")}
    assert [row.luck for row in checked.rows] == ["0.4% of the time", "3% of the time"], "each its own"
    assert [row.strength for row in passed.rows] == ["likely", "likely"]


def test_an_unplanned_read_says_which_it_is() -> None:
    table = _table(_CAMPAIGNS["read again"]().written_from, "passed")
    assert "Read twice with no plan, which raises the figure." in table.sure
    note = next(one for one in table.notes if "“Luck” is how often" in one)
    assert "counting every time it may be read" in note
    once = _table(_CAMPAIGNS["billed"]().written_from, "passed")
    assert not any("every time" in one for one in once.notes), "a plan of one look raises nothing"


def test_a_version_nothing_is_claimed_of_is_named_and_says_it_is_not_judged() -> None:
    """The one beside it was judged, so the line is of the version held back, never of the whole aspect."""
    table = _table(_CAMPAIGNS["late"]().written_from, "passed", arms=("v2", "v9"))
    assert table.sure.split("\n")[1] == "v9: **quality: not judged**."
    assert [note for note in table.notes if note.startswith("Nothing is claimed")] == [
        "Nothing is claimed of v9 on Billing, added after the campaign's first results."
    ]


def test_a_cost_shown_higher_and_within_its_margin_says_by_how_much() -> None:
    held = ReportInput.model_validate(snapshot_of("prototype3/kairo").report_input)
    (dearer, *_) = [one for one in held.contrasts if "cost" in one.measure and one.verdict == "regressed"]
    inside = dearer.model_copy(update={"within_margin": True})
    luck = contrast_luck(held, inside)
    assert luck is not None
    assert re.fullmatch(r"costs \d+% more, within the margin", luck.verdict())
    assert re.match(r"it costs \d+% more than the control, within the margin \(", luck.clause("it", "the control"))


# --- the full results ------------------------------------------------------------------------------------------------


def _laid(report_input: ReportInput, name: str) -> LaidTable:
    look = block_look(report_input, fact_arms(report_input))
    (table,) = [one for one in every_table(report_input, look, forms=PageForms.of(report_input)) if one.name == name]
    return laid_out(table)


def test_the_fold_of_what_is_called_counts_every_comparison_tested_and_goes_where_it_adds_nothing() -> None:
    """A row whose interval is its range is counted all the same, so the fold never says nothing was called over a table
    that says what was."""
    held = _CAMPAIGNS["called and not shown"]().written_from
    assert [part.fold for part in _laid(held, "contrasts").parts] == ["", ""], "every range is the interval called on"

    def ranged(verdict: str) -> ReportInput:
        """The campaign with one row's range another than the interval it is called on."""
        moved = [
            one.model_copy(update={"luck_range": (-0.1, 0.9)}) if one.verdict == verdict else one
            for one in held.contrasts
        ]
        return held.model_copy(update={"contrasts": moved})

    assert not any(part.fold for part in _laid(ranged("not_separated"), "contrasts").parts), "no call is left to print"
    *_, fold = _laid(ranged("improved"), "contrasts").parts
    assert (fold.heading, fold.fold) == ("What is called better or worse", "1 of 2 called")
    assert fold.table is not None and [row["called"].text for row in fold.table.rows] == ["Better"]
    assert "at a luck of 5% or less, which already allows for every comparison" in fold.lead[0]


def test_what_a_choice_is_decided_on_stands_before_its_leads_and_outside_their_lines() -> None:
    held = _at(
        [Launch(CONTROL, raised(0)), Launch("v2", raised(9)), Launch("v3", raised(6))],
        choice=True,
        arms={CONTROL: BEFORE, "v2": BEFORE, "v3": BEFORE},
    ).written_from
    laid = _laid(held, "exploratory")
    decided, first_lead, *_ = laid.parts
    assert laid.lead == () and decided.lead == ()
    assert decided.table is not None and [row["measure"].text for row in decided.table.rows] == ["Pass rate"] * 3
    assert first_lead.lead[0] == "Leads to follow up: the question was not decided on any of these."
    leads = [one for one in held.every_contrast if one.kind != "trial"]
    assert f"of these {len(leads)} a luck of 5% or less" in first_lead.lead[1], (
        "what the choice is decided on is no lead"
    )
    assert laid.said.startswith(f"{3 + len(leads)} comparisons: ") and laid.said.endswith(f"{len(leads)} leads")


def test_a_lead_prints_one_range() -> None:
    laid = _laid(_CAMPAIGNS["called and not shown"]().written_from, "exploratory")
    ranged = [
        [column.key for column in part.table.columns if column.key in ("range", "interval")]
        for part in laid.parts
        if part.table is not None
    ]
    assert ranged and all(held == ["range"] for held in ranged)


# --- what a page promises ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("added", "rate"), [(0, "5%"), (5, "8%")])
def test_a_choice_says_how_often_luck_alone_would_put_any_version_ahead(added: int, rate: str) -> None:
    """The same promise a page with a control makes, and why the rate is over 5% where versions joined with no plan."""
    moment = _at(
        [
            Launch(CONTROL, raised(0)),
            Launch("v2", raised(9)),
            *(Launch(f"v{at}", raised(1), at=100.0 * at) for at in range(3, 3 + added)),
        ],
        choice=True,
        arms={CONTROL: BEFORE, "v2": BEFORE},
    )
    (said,) = [line for line in moment.page().splitlines() if "wrongly shown ahead" in line]
    assert said.startswith(
        "If the versions behave alike on every case, the chance that anything is wrongly shown ahead"
    )
    assert f"is at most {rate}." in said
    assert (ADDED_WITH_NO_PLAN in said) == (added > 0)


@pytest.mark.parametrize(
    "said",
    [
        GLOSSARY["likely range"],
        str(Contrast.model_fields["luck_range"].description),
        figure_key_grammar(forms_of=PageForms.of),
    ],
    ids=["glossary", "schema", "key"],
)
def test_every_account_of_the_range_gives_the_line_a_gap_is_called_at(said: str) -> None:
    shown, quick = f"{SIGNIFICANCE_ALPHA:.0%} or less", f"{LUCK_EDGE:.0%}"
    (line,) = re.findall(r"leav(?:es|ing) out zero exactly where [^.;]*quick comparison", said)
    assert shown in line.partition(quick)[0], "10% is a quick comparison's line alone"
    assert "over 10%" not in line


def test_versions_that_ran_at_different_times_say_what_that_assumes() -> None:
    said = "It assumes nothing else changed between the runs."
    together = _at(_pair("billing", raised(9)), planned=1).written_from
    apart = _at([Launch(CONTROL, raised(0)), Launch("v2", raised(9), at=500.0)], planned=1).written_from
    assert (together.meta.ran_apart, apart.meta.ran_apart) == (False, True)
    assert not _promise(_table(together, "passed")).endswith(said)
    assert _promise(_table(apart, "passed")).endswith(said)


def test_comparisons_added_with_no_plan_say_the_higher_rate_and_why() -> None:
    added = _at(
        [*_pair("billing", raised(9)), *(Launch(f"v{at}", raised(1), at=100.0 * at) for at in range(3, 8))]
    ).written_from
    assert added.meta.called_at_most is not None and added.meta.called_at_most > 0.05
    promised = _promise(_table(added, "passed"))
    assert re.search(r"if the versions behaved alike, at most [\d.]+% of campaigns would show any\.", promised)
    assert ADDED_WITH_NO_PLAN in promised


def test_no_rate_is_promised_where_when_a_comparison_came_is_not_recorded() -> None:
    untimed = _at(_pair("billing", raised(12)), arms={CONTROL: BEFORE, "v2": BEFORE, "v3": None}).written_from
    assert (untimed.meta.called_at_most, untimed.meta.called_unknown) == (None, "untimed")
    assert "is not known: when each comparison was added is not recorded" in _promise(_table(untimed, "passed"))


def test_a_figure_names_its_measure_where_the_call_stands_on_two() -> None:
    held = _at(_pair("billing", raised(9)), asks=["cost"], billed=True, planned=1).written_from
    spend = next(one.measure for one in held.contrasts if "cost" in one.measure)
    assert "Pass rate: luck alone would do this" in _table(held, "passed", spend).sure
    assert "Pass rate: luck" not in _table(held, "passed").sure
