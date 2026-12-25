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
from threetears.evals.analysis.report.keys.luck import ChangeLuck, contrast_luck
from threetears.evals.analysis.report_input import Contrast, ReportInput
from threetears.evals.analysis.style import ADDED_WITH_NO_PLAN, lint_prose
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
#: inside the margin, waiting, late, past its plan, read again with no plan, and with a cost it is not decided on.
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
    "billed": lambda: _at(_pair("billing", raised(9)), billed=True, planned=1),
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


def _agrees(read: ChangeLuck, contrast: Contrast) -> None:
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
        called = read.shown  # With no control the pair's own figure is what calls it.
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
            _agrees(luck, contrast)
        else:
            assert contrast.luck_range is None


@pytest.mark.parametrize("name", _CAMPAIGNS)
def test_a_code_page_s_columns_and_its_gate_s_tokens_agree(name: str) -> None:
    """The row's own word beside its reading on the campaign's page, and whether a build fails on it."""
    moment = _CAMPAIGNS[name]()
    (table,) = [block for block in _tables(moment) if block.name == "aspects"]
    for row in table.rows:
        aspect, arm, reading = (str(row[key].value) for key in ("aspect", "arm", "reading"))
        better, worse = reading.startswith("shown better"), reading.startswith("shown worse")
        if (said := str(row["so"].value) if "so" in row else "").endswith("not shown") or not said:
            assert not (better or worse) or not said, (said, reading)
        elif "better" in said or "worse" in said:
            assert ("better" in said, "worse" in said) == (better, worse), (said, reading)
        else:
            assert not (better or worse), (said, reading)
        its = [one for one in moment.verdicts if (one.kind, one.aspect, one.arm) == ("contrast", aspect, arm)]
        failed = any(gate_verdicts([one], fail_on=["regressed"]).outcome == "failed" for one in its)
        assert failed == (worse and "within the margin" not in reading), (failed, reading)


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
    ("moment", "arm"),
    [
        (
            lambda: campaign_at(
                [Launch(CONTROL, raised(0)), replace(Launch("v2", raised(0)), status="running", landed=14)], planned=1
            ),
            "v2",
        ),
        (lambda: campaign_at([*_pair("billing", raised(9)), Launch("v9", raised(0), at=200.0)], planned=1), "v9"),
        (lambda: campaign_at([*_pair("billing", raised(0)), Launch("v2", raised(0), at=300.0)], planned=1), "v2"),
    ],
    ids=["waiting", "late", "past its plan"],
)
def test_a_level_row_nothing_was_read_of_keeps_its_own_reason(moment: Callable[[], Moment], arm: str) -> None:
    held = moment()
    row = held.row(arm)
    assert (row.change, row.interval, row.alike) == (0, None, False)
    assert _reads(held, arm=arm) == "unclear", row.reason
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
    assert "This is read 2, and no number of reads was planned." in table.sure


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
