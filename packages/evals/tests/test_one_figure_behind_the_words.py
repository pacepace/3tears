"""One figure is behind every word a campaign's pages say of a gap (owner ruling, 2026-12-24).

A comparison a campaign is decided on is called at 5% or less: how often luck alone would give a gap that big on at least
one of them all, over every read. The word a page prints, the range it draws, the verdict it stores and the token a gate
reads are taken from that figure, so none can say a gap is clearly worse where another calls it nothing. Any other
comparison is a lead: a number, and no word. :func:`test_the_word_the_range_the_verdict_and_the_token_agree` holds it over
campaigns of every state and every fixture page.

What each surface comes to on a comparison is held to one state too: over a campaign built here in every state, and over each
stored one that is decided on a pass rate.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from functools import partial
from typing import Any

import pytest

from threetears.evals import Answer, Eval, Result, grader
from threetears.evals.analysis import build_code_only_report
from threetears.evals.analysis.gate import gate_verdicts
from threetears.evals.analysis.caveats import from_states
from threetears.evals.analysis.checks import Looks
from threetears.evals.analysis.report.block_spec import block_look
from threetears.evals.analysis.report.blocks import TableBlock
from threetears.evals.analysis.report.call import every_caveat
from threetears.evals.analysis.report.doc_page.caveats import caveat_label
from threetears.evals.analysis.report.doc_page.compare import compare_table
from threetears.evals.analysis.report.doc_page.model import DocCompare
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.grammar import figure_key_grammar
from threetears.evals.analysis.report.keys.luck import ChangeLuck, change_luck, contrast_luck, contrast_said
from threetears.evals.analysis.report.keys.resolve import resolve
from threetears.evals.analysis.report.luck_words import LUCK_WITHHELD
from threetears.evals.analysis.report.model import DisclosureBlock
from threetears.evals.analysis.luck import LUCK_EDGE
from threetears.evals.analysis.report.parts.full_results import LaidTable, every_table, laid_out
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown, report_markdown
from threetears.evals.analysis.report_input import Contrast, Reading, ReportInput
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA
from threetears.evals.analysis.style import COUNTED_SINCE, GLOSSARY, lint_prose
from threetears.evals.harness.writer_cases import WriterCaseFile
from threetears.evals.kernel.declaration import RateDrop
from threetears.evals.schema.models import EvalRunStatus
from threetears.evals.kernel.report_doc import PageCompare

from packages.evals.tests.campaign_moment_support import BEFORE, CHECK, CONTROL, Launch, Moment, campaign_at, raised
from packages.evals.tests.report_doc_support import LATER_DOCS, snapshot_of
from packages.evals.tests.report_shapes_support import ArmTrials, AspectTrials, shape_of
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


def _beside(status: EvalRunStatus, worse: int = 9, *, base: int = 14, landed: int = 14) -> list[Launch]:
    """A version whose run finished, ``worse`` cases down on the control, beside one whose run did not."""
    return [
        *_pair("billing", _dropped(worse, base=base), base=base),
        replace(Launch("v3", _dropped(0, base=base)), status=status, landed=landed),
    ]


#: Campaigns of every state a row can be in: called either way, likely and not shown, level, too few cases apart, a drop
#: inside the margin, waiting, beside one that waits, late, past its plan with a margin and without, read again with no
#: plan, with a cost it is not decided on, and held for the trials the setup lost, inside a margin too.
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
    **{
        f"one judged, one {status}": lambda status=status: _at(_beside(status), planned=1)  # type: ignore[misc]
        for status in ("running", "failed", "cancelled", "budget_stopped")
    },
    "one better, one with no result yet": lambda: _at(_beside("running", -9, base=8, landed=0), planned=1),
    "one judged on each aspect, one waiting on the first": lambda: _at(
        [*_beside("running"), *_pair("tone", _dropped(9), base=14), Launch("v3", _dropped(0), "tone")],
        aspects=_TWO,
        planned=1,
    ),
    "a small drop past its plan": lambda: _at(
        [*_pair("billing", _dropped(2), base=14), *_pair("billing", _dropped(2), base=14, at=300.0)],
        planned=1,
        margin=80.0,
    ),
    "a large drop past its plan": lambda: _at(
        [*_pair("billing", _dropped(9), base=14), *_pair("billing", _dropped(9), base=14, at=300.0)],
        planned=1,
        margin=80.0,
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
    ("worse, inside", r"worse.*within the (?:\S+-\w+ )?margin"),
    # A lead of lines says of a reading that is neither only that it is left to the table.
    ("open", r"^Nothing else is shown; see the table|^\w+ is shown neither better nor worse than \w+; see the table"),
    ("inside", r"no worse than the margin|no more than \S+ \S+ worse(?: than \S+)?, the most you accept"),
    ("not judged", r"not judged|there is no verdict"),
    ("open", r"not shown|no clear difference|too few to tell|no separation|undecided|unclear|no call|not measured"),
    ("better", r"\bbetter\b|\bimproved\b"),
    ("worse", r"\bworse\b|\bregressed\b"),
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


def _decides(report_input: ReportInput) -> bool:
    """Whether the campaign's comparisons are called over all of them together: every one is but those frozen before."""
    return any(family.decides for family in report_input.contrast_families)


def _on_the_pass(report_input: ReportInput) -> list[tuple[Contrast, Reading]]:
    """Each comparison of the pass rate a campaign is decided on, with its row; a lead is none."""
    rows = {(one.id, row.arm): row for one in report_input.aspects for row in one.readings}
    (only,) = (one.id for one in report_input.aspects) if len(report_input.aspects) == 1 else (None,)
    held = [one for one in report_input.contrasts if one.kind == "trial"]
    return [(one, rows[one.aspect or str(only), one.arm]) for one in held if (one.aspect or str(only), one.arm) in rows]


def _written(report_input: ReportInput, contrast: Contrast) -> dict[str, str]:
    """What page one and the full results come to on one comparison."""
    luck, withheld = contrast_luck(report_input, contrast), contrast.luck_withheld
    if luck is not None:
        said = {"its word": luck.verdict()}
    else:
        said = {"its word": contrast_said(report_input, contrast) if withheld is None else LUCK_WITHHELD[withheld].head}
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


def _first_said(moment: Moment, aspect: str, arm: str) -> str:
    """What the page's first lines say of one comparison: its clause of the version's line, or the line that leaves it to
    the table; the whole sentence on a page of one comparison."""
    (lead,) = [
        block.text
        for block in moment.report.blocks
        if isinstance(block, DisclosureBlock) and block.source == "verdict" and "there is no verdict" not in block.text
    ] or [next(line for line in moment.page().splitlines() if line.startswith("**"))]
    if len(moment.written_from.aspects) == 1 and len(moment.readings.arm_labels()) == 2:
        return lead
    several = len(moment.written_from.aspects) > 1
    own = [line for line in lead.split("\n") if re.match(rf"{arm}\b", line)]
    for line in own:
        for clause in re.split(r"; (?!see )|, (?=shown |likely )", line.partition(". ")[0]):
            if not several or re.search(rf"\bon (?:[\w, ]+ and )?{aspect}\b|\bon {aspect}\b", clause):
                # "no more than N points worse on tone, the most you accept" reads whole without the aspect.
                return clause.replace(f" on {aspect}", "")
    (left,) = [line for line in lead.split("\n") if line.endswith("; see the table.")]
    return left


def _paged(moment: Moment, aspect: str, arm: str) -> dict[str, str]:
    """What the code-only pages come to on one comparison: the campaign's, and its aspect's."""
    tables = {block.name: block for block in _tables(moment)}
    (row,) = [one for one in tables["aspects"].rows if (one["aspect"].text, one["arm"].text) == (aspect, arm)]
    (column,) = [one.key for one in tables["scorecard"].columns if one.header.startswith(arm)]
    (cell,) = [one[column].text for one in tables["scorecard"].rows if one["aspect"].text == aspect]
    first = _first_said(moment, aspect, arm)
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


#: The stored campaigns decided on a pass rate against a control. Every other names no control, or has it as a lead alone.
_ON_A_PASS_RATE = re.compile(r"(prototype\d/)?(s1|s4|kairo)|hot-path-scaled|discodon-.+")


@pytest.mark.parametrize(
    ("name", "build"), [pytest.param(name, build, id=name) for name, build in _inputs() if name not in _CAMPAIGNS]
)
def test_page_one_the_full_results_and_the_row_come_to_the_same_on_a_stored_campaign(
    name: str, build: Callable[[], ReportInput]
) -> None:
    """The written page over a campaign as it was frozen: s1, s4, kairo, the scaled hot path and the seven of Discodon's.
    Discodon's were frozen before a campaign's comparisons were called together, so a drop inside its margin was typed as
    undecided beside a row that read it inside."""
    report_input = build()
    read = _on_the_pass(report_input)
    assert bool(read) == (_ON_A_PASS_RATE.fullmatch(name) is not None)
    for contrast, row in read:
        said = _written(report_input, contrast)
        states = {place: _comes_to(text) for place, text in said.items()}
        assert len({*states.values()}) == 1, {place: (states[place], text) for place, text in said.items()}
        verdict, reading, _ = _TYPED[states["its word"]]
        inside = not _decides(report_input) and reading == "unclear" and row.reading == "within_margin"
        assert contrast.verdict == verdict and (row.reading == reading or inside), said


@pytest.mark.parametrize("planned", [None, 1, 3])
@pytest.mark.parametrize(
    ("passed", "ahead", "alike"),
    [
        pytest.param((8, 17, 14), ["v2", None, None], [], id="cases that moved apart"),
        pytest.param((20, 0), [CONTROL], [0], id="every case moved alike"),
        pytest.param((0, 20), ["v2"], [0], id="every case moved alike, up"),
        pytest.param((20, 0, 10), [CONTROL, CONTROL, "v3"], [0], id="one pair of three moved alike"),
        pytest.param((20, 20, 8), [None, CONTROL, "v2"], [0], id="two versions that read the same"),
    ],
)
def test_a_choice_says_the_same_of_a_pair_everywhere(
    passed: tuple[int, ...], ahead: list[str | None], alike: list[int], planned: int | None
) -> None:
    """Which of two versions is ahead, where a campaign names no control: the pair's reading and its reason, its word, the
    matrix, the pairs' fold, the first sentence and the full results. ``alike`` are the pairs whose every case moved by one
    amount, which have no interval to speak of."""
    named = dict.fromkeys((CONTROL, "v2", "v3")[: len(passed)], BEFORE)
    launches = [Launch(arm, raised(0, base=base)) for arm, base in zip(named, passed, strict=True)]
    moment = _at(launches, choice=True, arms=named, planned=planned)
    report_input = moment.written_from
    tables = {block.name: block for block in _tables(moment)}
    (lead,) = [
        block.text for block in moment.report.blocks if isinstance(block, DisclosureBlock) and block.source == "verdict"
    ]
    # Two versions are one sentence; of three, each has a line of what it is shown better than.
    of_arm = {line.split(" ")[0]: line for line in lead.split("\n")}
    (matrix,) = [row for row in tables["scorecard"].rows if row["aspect"].text == "billing"]
    of = {one.header.split(" ")[0]: matrix[one.key].text for one in tables["scorecard"].columns if one.key in matrix}

    def beats(arm: str, other: str) -> bool:
        """Whether the matrix says the one is shown better than the other, alone or in a list."""
        return re.search(rf"shown better than (\w+ and )?{other}\b", of[arm]) is not None

    look = block_look(report_input, fact_arms(report_input))
    (full,) = [
        one for one in every_table(report_input, look, forms=PageForms.of(report_input)) if one.name == "exploratory"
    ]
    ((pairs, held),) = [(one.pairs, one) for one in report_input.aspects]
    assert [pair.ahead for pair in pairs] == ahead, held.id
    assert [index for index, pair in enumerate(pairs) if pair.interval is None] == alike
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
        higher, lower = (first, second) if pair.change >= 0 else (second, first)
        from_it = change_luck(report_input, higher, lower, "passed", abs(pair.change), aspect=held.id, kind="trial")
        assert from_it is not None and fold["ahead"].text == from_it.verdict(higher)
        assert fold["luck"].text == from_it.figure
        if len(passed) == 2:
            assert from_it.beside(from_it.clause(higher, lower, figure=False)) in lead
        if pair.ahead is None:
            assert not luck.shown and _comes_to(luck.verdict()) == "open"
            assert not beats(first, second) and not beats(second, first)
            likely = f"likely better than {lower}, not shown" in of_arm.get(higher, "")
            assert likely == (from_it.band == "likely")
            assert likely or lead.endswith("Nothing else is shown; see the table.")
            assert not re.search(rf"shown better than (\w+ and )?{lower}\b", of_arm.get(higher, ""))
            assert pair.why == (
                f"no separation: every case read the same on {first} and {second}"
                if pair.interval is None
                else f"no separation: the interval between {first} and {second} reaches zero"
            )
        else:
            assert pair.why == f"{higher} is ahead of {lower}: " + (
                "it did better on every case, by the same amount"
                if pair.interval is None
                else "the whole interval on the difference is one side of zero"
            )
            assert pair.ahead == higher
            assert _comes_to(luck.verdict()) == ("better" if higher == contrast.arm else "worse")
            assert beats(higher, lower)
            if len(passed) == 2:
                assert f"{higher} shown better than {lower} (luck " in lead
            else:
                assert re.match(rf"{higher} shown better than (\w+ and )?{lower}\b", of_arm[higher])
                assert re.search(
                    rf"\d% → \d+% against {lower} \(luck {re.escape(from_it.figure.split(' of ')[0])}\)", lead
                )
    # The figure in the first sentence is explained under it, among as many as were read together.
    assert (f"on any of the campaign's {len(pairs)} deciding comparisons" in moment.page()) == (len(pairs) > 1)
    assert "at most 1 campaign in 20 would show any gap" in moment.page()


def test_a_choice_that_asks_nothing_says_its_pairs_as_it_is_decided_on_them() -> None:
    """With no control and no question the campaign is still decided on its pairs, so neither its first sentence nor its
    table calls one a lead."""
    named = {CONTROL: BEFORE, "v2": BEFORE}
    launches = [Launch(CONTROL, raised(0)), Launch("v2", raised(9))]
    page = _at(launches, choice=True, arms=named, question="").page()
    lead = next(line for line in page.splitlines() if line.startswith("**"))
    assert (
        lead.startswith(f"**v2 shown better than {CONTROL} (luck ")
        or f", v2 shown better than {CONTROL} (luck " in lead
    )
    assert f"shown better than {CONTROL}" in next(line for line in page.splitlines() if line.startswith("| billing |"))
    before_the_folds = page[: page.index("## Design & provenance")]
    assert "a lead" not in before_the_folds


def test_a_choice_past_its_plan_judges_no_pair_and_says_so_once() -> None:
    """A plan with no reads left calls no pair, however far apart its versions are: the first line says which read this is and
    what to do, no pair has a luck figure, and nothing says what a call would be read at."""
    named = {CONTROL: BEFORE, "v2": BEFORE, "v3": BEFORE}
    once = [Launch(CONTROL, raised(0)), Launch("v2", raised(9)), Launch("v3", raised(4))]
    twice = [replace(one, at=200.0 * look, starts=20 * look) for look in range(2) for one in once]
    read, spent = (_at(launches, choice=True, arms=named, planned=1) for launches in (once, twice))
    assert _first(spent) == (
        "**No pair is judged, since this is read 2 of a plan of 1. Ask the question again in a new campaign.**"
    )
    (pairs,) = [one for one in _tables(spent) if one.name == "pairs"]
    assert [(row["luck"].text, row["ahead"].text) for row in pairs.rows] == [
        ("not measured", "not judged: read past the last look planned")
    ] * 3
    for said in ("no clear difference", "“Luck” is how often", "Which arm is shown better is read at"):
        assert (said in read.page().replace("No clear", "no clear")) and said not in spent.page(), said


@pytest.mark.parametrize("status", ["running", "failed", "cancelled"])
def test_a_choice_says_which_pair_it_calls_beside_the_ones_that_wait(status: EvalRunStatus) -> None:
    """A run of one version that did not finish holds back the pairs it is in, and no other."""
    moment = _at(_beside(status), choice=True, arms={CONTROL: BEFORE, "v2": BEFORE, "v3": BEFORE})
    (first,) = [
        block.text for block in moment.report.blocks if isinstance(block, DisclosureBlock) and block.source == "verdict"
    ]
    called, waits = first.split("\n")
    assert called.startswith(f"{CONTROL} shown better than v2. Pass rate 25% → 70% against v2 (luck ")
    assert waits == f"{CONTROL} against v3 and v2 against v3 not judged yet (a run has not finished)."


def test_where_no_version_is_judged_the_first_sentence_is_what_stopped_it() -> None:
    """One aspect with nothing judged says so and why, beside another that is judged."""
    waits = [Launch(CONTROL, _dropped(0)), replace(Launch("v2", _dropped(9)), status="failed", landed=14)]
    moment = _at([*waits, *_pair("tone", _dropped(9), base=14)], aspects=_TWO, planned=1)
    page = moment.page()
    assert "On billing: v2's run failed, so there is no verdict" in page
    assert "v2 shown worse than production on tone. Pass rate 70% → 25% on tone (luck " in page
    alone = _at([replace(waits[0], status="running", landed=14), replace(waits[1], status="completed", landed=None)])
    assert "production's run has not finished, so there is no verdict" in alone.page()


def test_an_unfinished_run_whose_version_holds_no_result_is_named_under_the_verdict() -> None:
    """No reading holds that version, so nothing else on the page would say that one was still to come."""
    lines = _CAMPAIGNS["one better, one with no result yet"]().page().splitlines()
    lead = next(at for at, line in enumerate(lines) if line.startswith("**"))
    said = "Run run-billing-v3-0-0 has not finished, so there is no verdict on its version."
    assert "v2 is 45 points higher than production, shown better" in lines[lead] and lines[lead + 2] == said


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
    """What "shown" promises, which stands once, right under what luck is and when a gap is shown."""
    (at,) = [
        at
        for at, note in enumerate(table.notes)
        if "At 5% or less, a gap is shown. Over 5% and up to 10% it is likely better or worse" in note
    ]
    assert "“Luck” is how often" in table.notes[at]
    return table.notes[at + 1]


def test_page_one_says_what_shown_means_once_and_what_the_call_stands_on() -> None:
    table = _table(_CAMPAIGNS["called and not shown"]().written_from, "passed")
    assert _promise(table) == (
        "If the versions behaved alike, at most 1 campaign in 20 would show any gap. "
        "With 20 cases, a kind of case rarer than about 1 in 7 may be missing, and this cannot speak for it."
    )
    assert lint_prose(_promise(table)) == []
    strong, stands = table.sure.split("\n")
    assert strong == "**Quality: shown better** on 1 of 2 tests; the other leans better but is not shown."
    assert stands == "Billing: luck alone would do this 1% of the time, over 3 comparisons. 20 cases, each run once."
    assert [(row.so, row.shown) for group in table.groups for row in group.rows] == [
        ("v2 shown better", True),
        ("v2 likely better, not shown", False),
    ]


def test_a_reading_the_campaign_is_not_decided_on_gives_its_luck_as_a_number() -> None:
    held = _CAMPAIGNS["called and not shown"]().written_from
    table = _table(held, _CHECK, "passed")
    assert table.sure.index("**Pass rate:") < table.sure.index("a lead"), "what the campaign is decided on comes first"
    checked, passed = table.groups
    assert {(row.strength, row.so) for row in checked.rows} == {("lead", "v2, a lead")}
    assert [row.luck for row in checked.rows] == ["0.4% of the time", "3% of the time"], "each its own"
    assert [row.strength for row in passed.rows] == ["shown", "likely"]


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
    assert table.sure.split("\n")[1] == "Candidate v9: **quality not judged.**"
    assert [note for note in table.notes if note.startswith("Nothing is claimed")] == [
        "Nothing is claimed of v9 on Billing, added after the campaign's first results."
    ]


def test_a_cost_shown_higher_and_within_its_margin_says_by_how_much() -> None:
    held = ReportInput.model_validate(snapshot_of("prototype3/kairo").report_input)
    (dearer, *_) = [one for one in held.contrasts if "cost" in one.measure and one.verdict == "regressed"]
    inside = dearer.model_copy(update={"within_margin": True})
    luck = contrast_luck(held, inside)
    assert luck is not None
    assert re.fullmatch(r"costs \d+% more \(shown\), within the margin", luck.verdict())
    assert re.match(
        r"it costs \d+% more than the control: shown, and within the margin \(", luck.clause("it", "the control")
    )


def test_a_reading_the_campaign_is_decided_on_that_no_test_can_read_is_no_lead() -> None:
    """Every case costs half as much on a measure that declares no range, so no test here can set it against luck. It is
    still one of the two the question is decided on: not judged, and why, with its change beside."""
    halved = [Launch(CONTROL, raised(0)), Launch("v2", raised(9), cost=0.001)]
    moment = campaign_at(halved, asks=["cost"], planned=1)
    held = moment.written_from
    (cost,) = [one for one in held.contrasts if one.kind != "trial"]
    assert (cost.luck, cost.luck_withheld, cost.lead) == (None, "constant", False)
    table = _table(held, cost.measure)
    (row,) = [row for group in table.groups for row in group.rows]
    assert (row.strength, row.so) == ("none", "not judged")
    assert [note.split(". ")[-1] for note in table.notes] == [
        "Nothing is claimed of Billing: every case changed by the same amount, which no test here can set against luck."
    ]
    laid = _laid(held, "contrasts")
    assert laid.said == "2 comparisons: 1 shown; 1 not measured", "it was once counted as a lead"
    (cells,) = [
        cells for part in laid.parts if part.table for cells in part.table.rows if "cost" in cells["measure"].text
    ]
    assert cells["verdict"].text == "Not judged (every case changed by the same amount)"
    assert "| not judged (every case changed by the same amount) |" in moment.page()


def _answering(name: str, wrong: Sequence[int], unanswered: Sequence[int]) -> Callable[[Mapping[str, Any]], Any]:
    """A version that gets the cases in ``wrong`` wrong on one run of two, and has no answer on ``unanswered``."""
    turns = {index: iter(range(2)) for index in wrong}

    def answer(case: Mapping[str, Any]) -> bool:
        index = int(case["n"])
        if index in unanswered:
            raise ValueError("no answer")
        return index not in turns or next(turns[index]) == 1

    answer.__name__ = name
    return answer


def _right(case: Mapping[str, Any], answer: Any) -> bool:
    return bool(answer)


@pytest.mark.parametrize(
    ("wrong", "unanswered", "advice", "verdict", "reads"),
    [
        ((range(3), range(5)), (), "switch", "equivalent", "no worse than the margin"),
        ((range(12), range(12, 32)), (), "keep", "not_separated", "unclear"),
        # The question is asked of the check, which a trial with no answer leaves unread; the pass rate counts it failed.
        ((range(3), range(9)), (57, 58, 59), "keep", "not_separated", "unclear"),
    ],
    ids=["met", "not met", "not met, asked of a check the pass rate parts from"],
)
async def test_a_quick_question_with_a_margin_gives_one_figure_wherever_it_is_said(
    wrong: tuple[Sequence[int], Sequence[int]], unanswered: Sequence[int], advice: str, verdict: str, reads: str
) -> None:
    """A quick comparison's margin is read by its bet, which holds however often it is read, and never by the test a
    campaign's pays for its looks by. Whether v2 is within the 10 points allowed is one answer in its verdict, its advice,
    its gate, its page's row and the word there, and how far behind it could be is one figure in all that say it: the
    page's method, and why it is not met. The first lines give the likely range's worst case alone."""
    arms = {"v1": _answering("v1", wrong[0], ()), "v2": _answering("v2", wrong[1], unanswered)}
    result = await Eval(
        [{"id": f"c{index:02d}", "n": index} for index in range(60)],
        arms,
        [_right],
        k=2,
        name="yes no",
        question="Is v2 no worse than v1?",
        margin=0.10,
    ).run(store=":memory:")
    (family,) = result.report.bundle.multiple_comparisons.families
    (asked,) = [one for one in family.comparisons if one.advice is not None]
    (passes,) = [one for one in family.comparisons if one.reading == "trial" or one.whole_pass]
    assert (passes is asked) == (not unanswered) and passes.bounded_interval is not None

    met = reads != "unclear"
    (row,) = result.page.readings.readings
    assert (asked.verdict, asked.advice, result.gate().failed) == (verdict, advice, False)
    assert (row.within_margin, row.reading) == (met, "within_margin" if met else "unclear")
    ends = [100 * end for end in passes.bounded_interval]
    assert row.within_interval == pytest.approx(ends) and row.within_level == family.bounded_level

    page = campaign_report_markdown(result.page)
    (cells,) = [line for line in page.splitlines() if re.match(r"\| yes no \| v2 \| 60 \| \d+ of ", line)]
    assert cells.endswith(f"| 10 | {reads} |")
    behind = [
        *re.findall(r"own test, which allows v2 to be as much as ([\d.]+) points worse\.", page),
        *re.findall(r"it could be as much as ([\d.]+)\)", page),
    ]
    assert len(behind) == 2 - met, behind
    assert "own test" not in str(result) and str(result).count("as much as") == 1
    assert {round(float(one)) for one in behind} == {round(-ends[0])}, behind


def _bright(case: Mapping[str, Any], answer: Any) -> bool:
    """A second check, which every answer passes."""
    return answer is not None


def _brisk(case: Mapping[str, Any], answer: Any) -> bool:
    """A second check, which right answers fail on every fifth case and wrong ones on none."""
    return not answer or int(case["n"]) % 5 != 0


def _passing(name: str, right: int) -> Callable[[Mapping[str, Any]], bool]:
    """A version right on its first ``right`` cases."""

    def answer(case: Mapping[str, Any]) -> bool:
        return int(case["n"]) < right

    answer.__name__ = name
    return answer


def _failing_once(name: str, right: int) -> Callable[[Mapping[str, Any]], bool]:
    """:func:`_passing`, whose first try at the last case, which it gets wrong, raises instead of answering."""
    tries: list[int] = []
    answered = _passing(name, right)

    def answer(case: Mapping[str, Any]) -> bool:
        tries.append(int(case["n"]))
        if int(case["n"]) == 19 and tries.count(19) == 1:
            raise ValueError("no answer")
        return answered(case)

    answer.__name__ = name
    return answer


async def _of_three(
    second: Callable[..., bool] | None, question: str | None, *, once: bool = False
) -> tuple[Result, str]:
    """``v2`` right on 17 cases of 20 and ``v3`` on 13, against 8, each graded on :func:`_right` and a ``second`` check;
    ``once`` runs each case three times, one of ``v2``'s failing with no answer to grade."""
    result = await Eval(
        [{"id": f"c{index:02d}", "n": index} for index in range(20)],
        {"v1": _passing("v1", 8), "v2": (_failing_once if once else _passing)("v2", 17), "v3": _passing("v3", 13)},
        [_right, *([second] if second is not None else [])],
        k=3 if once else 1,
        name="yes no",
        question=question,
    ).run(store=":memory:")
    return result, campaign_report_markdown(result.page)


@pytest.mark.parametrize("question", ["Is any version better than v1?", None], ids=["asked", "asked nothing"])
@pytest.mark.parametrize("second", [None, _bright], ids=["one check", "a second that every answer passes"])
async def test_a_pass_rate_that_is_the_reading_called_on_every_trial_takes_its_call_and_its_word(
    second: Callable[..., bool] | None, question: str | None
) -> None:
    """The first sentence, the main table, the fold's head and the table of comparisons say one thing of one gap: where
    every trial passed exactly where the reading called did, the two are one comparison, whatever else was graded."""
    result, page = await _of_three(second, question)
    assert "Right score: v2 shown better than v1, decided at" in page.split("\n## ")[0]
    (family,) = result.report.bundle.multiple_comparisons.families
    called = [one for one in family.comparisons if one.name == "_right"]
    assert [one.whole_pass for one in called] == [True, True] and not [
        r for r in family.comparisons if r.reading == "trial"
    ]
    (cells,) = [line for line in page.splitlines() if line.startswith("| yes no | 20 | ")]
    changes = r"\+45 pts \(shown better, luck \d%\) \| 65% · \+25 pts \(ahead, could be chance, luck \d+%\) \|$"
    assert re.search(changes, cells), cells
    assert re.search(
        r"^v2 shown better; v3 ahead of v1, but that could be chance \(luck [\w ]+ \d+% of the time\)\.$", page, re.M
    )
    rows = [line for line in page.splitlines() if re.match(r"\| yes no \| v[23] \|", line)]
    assert [line.rsplit("|", 2)[1].strip() for line in rows] == ["shown better", "No call"]


async def test_a_pass_rate_that_parts_from_the_reading_asked_about_is_a_lead_that_says_what_decides() -> None:
    """The pass rate takes a second check here, which some right answers fail, so it is another figure than the question's:
    a number, and beside it what the question is decided on, once where one line speaks of both versions."""
    result, page = await _of_three(_brisk, "Is any version better than v1?")
    (family,) = result.report.bundle.multiple_comparisons.families
    assert not any(one.whole_pass for one in family.comparisons)
    (cells,) = [line for line in page.splitlines() if line.startswith("| yes no | 20 | ")]
    assert len(re.findall(r"\(a lead, luck \d+%; the question is decided on Right score\)", cells)) == 2, cells
    (head,) = [line for line in page.splitlines() if line.startswith("v2 reads higher than v1, a lead")]
    assert head.endswith("; the question is decided on Right score.") and head.count("is decided on") == 1


async def test_a_run_the_pass_rate_counts_as_failed_and_the_check_never_read_parts_the_two() -> None:
    """Every case comes out alike on both, and still one trial of ``v2``'s has a pass and no reading: its pass rate is a
    lead, and ``v3``'s, read on every trial, is the reading's own."""
    result, page = await _of_three(_bright, "Is any version better than v1?", once=True)
    (family,) = result.report.bundle.multiple_comparisons.families
    assert [one.whole_pass for one in family.comparisons if one.name == "_right"] == [False, True]
    (cells,) = [line for line in page.splitlines() if line.startswith("| yes no | 20 | ")]
    assert len(re.findall(r"\(a lead, luck \d+%; the question is decided on Right score\)", cells)) == 1, cells
    assert cells.endswith("(ahead, could be chance, luck 18%) |"), cells


@pytest.mark.parametrize("choice", [False, True], ids=["a change", "a choice"])
@pytest.mark.parametrize("fell", [False, True], ids=["ahead", "behind"])
def test_a_campaign_s_call_says_what_the_version_it_favours_would_pass_had_its_lost_trials_failed(
    choice: bool, fell: bool
) -> None:
    """The setup lost three of the twenty trials of the version that is called ahead, too few to hold the row. Whichever
    version that is, the lead says what it would pass had they failed, and says it of no other version."""
    full, short = (Launch(CONTROL, raised(0)), Launch("v2", raised(11), lost=range(17, 20)))
    if fell:
        full, short = Launch("v2", raised(0)), Launch(CONTROL, raised(11), lost=range(17, 20))
    moment = campaign_at([full, short] if not fell else [short, full], planned=1, choice=choice)
    lead = moment.page()
    if choice:
        (pair,) = moment.readings.pairs
        assert pair.ahead_label == short.arm
    else:
        assert moment.comparison().verdict == ("regressed" if fell else "improved")
    assert (
        f"3 of {short.arm}'s 20 trials were not graded, and none of {full.arm}'s. If they failed, {short.arm} passes 85%, "
        "not 100%."
    ) in lead
    assert lead.count("If they failed, ") == 1 and "figures are over its graded trials" not in lead


def test_an_interval_nobody_computed_names_the_version_it_is_of_where_another_has_one() -> None:
    late = _CAMPAIGNS["late"]().page()
    assert "No interval drawn for Pass rate on v9: added after the first results." in late


def test_the_caveat_on_a_margin_names_the_versions_whose_loss_may_pass_it() -> None:
    """Page one says beside it that another version is no worse than that margin."""
    both = [Launch(CONTROL, _dropped(0)), Launch("v2", _dropped(1)), Launch("v3", _dropped(5))]
    held = _at(both, planned=1, margin=50.0).written_from
    assert [row.within_margin for one in held.aspects for row in one.readings] == [True, False]
    (caveat,) = [one for one in every_caveat(held) if one.kind == "unsettled"]
    said = caveat_label([caveat], held, block_look(held, fact_arms(held)))
    assert said == "On billing, a loss bigger than the declared margin is not ruled out for v3"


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
    assert fold.table is not None and [row["called"].text for row in fold.table.rows] == ["Shown better"]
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
    assert f"of these {len(leads)} to reach a luck of 5% or less" in first_lead.lead[1], (
        "what the choice is decided on is no lead"
    )
    assert laid.said.startswith(f"{3 + len(leads)} comparisons: ") and laid.said.endswith(f"{len(leads)} leads")


def test_a_lead_prints_one_range() -> None:
    moment = _CAMPAIGNS["called and not shown"]()
    folds = {
        block.name: {column.key for column in block.columns}
        for page in moment.report.aspects
        for block in page.report.blocks
        if isinstance(block, TableBlock)
    }
    assert "interval" in folds["comparison_statistics"], "the one a comparison is called on"
    assert "interval" not in folds["exploratory_comparison_statistics"], "a lead's row gives its range"
    laid = _laid(moment.written_from, "exploratory")
    ranged = [
        [column.key for column in part.table.columns if column.key in ("range", "interval")]
        for part in laid.parts
        if part.table is not None
    ]
    assert ranged and all(held == ["range"] for held in ranged)


# --- what a page promises ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("question", ["Is v2 better?", ""], ids=["asked", "not asked"])
@pytest.mark.parametrize(
    ("control_at", "aspect_at", "chosen"),
    [
        (BEFORE, BEFORE, None),
        (500.0, BEFORE, "The control on billing was set after"),
        (BEFORE, 500.0, "The aspect billing was chosen after"),
    ],
    ids=["both before", "the control after", "the aspect after"],
)
def test_what_is_compared_chosen_after_the_results_is_said_and_no_rate_is_promised(
    control_at: float, aspect_at: float, chosen: str | None, question: str
) -> None:
    """Whichever version reads worst could be named the control once the results are in, so nothing says how often luck alone
    would then show a gap. The page says it was chosen late and states no rate, whether or not a question is asked: the
    pass rate is called either way."""
    moment = campaign_at(
        _pair("billing", raised(9)),
        aspects={"billing": aspect_at},
        arms={CONTROL: control_at, "v2": BEFORE},
        question=question,
        planned=1,
    )
    page, promised = moment.page(), moment.written_from.meta
    assert "v2 is 45 points higher than production, shown better" in page
    first, methods = page.split("\n## Scorecard\n")[0], page.split("\n## Methods\n")[1]
    unknown = "is not known: what is compared was chosen after the results."
    if chosen is None:
        assert "in advance" not in page and "chosen after" not in page
        assert "at most 1 campaign in 20 would show any gap." in first
        assert "wrongly shown better or worse is at most 5%." in methods
        assert (promised.called_at_most, promised.called_unknown) == (0.05, None)
    else:
        assert chosen in page
        assert f"How often luck alone would show a gap here {unknown}" in first and "1 campaign in 20" not in page
        assert f"How often luck alone would show a gap here {unknown}" in methods and "wrongly shown" not in methods
        assert (promised.called_at_most, promised.called_unknown) == (None, "chosen")


def _alone(moment: Moment, aspect: str) -> str:
    """One aspect's own page, as a host lays it out from that aspect's evidence with nothing of the others."""
    return report_markdown(build_code_only_report(moment.bundles[aspect], assembled_at="2026-01-01T00:00:00+00:00"))


def test_an_aspect_s_own_page_promises_nothing_the_campaign_s_page_does_not() -> None:
    """Tone was added after its results, so the campaign cannot say how often luck alone would show a gap. Billing was declared
    before its own, and its page holds nothing of tone: it leaves the rate out rather than give one the campaign's page takes
    back. An aspect that is the whole campaign gives it."""
    two = [*_pair("billing", raised(9)), *_pair("tone", raised(4))]
    late = campaign_at(two, aspects={"billing": BEFORE, "tone": 500.0}, planned=1)
    unknown = "How often luck alone would show a gap here is not known: what is compared was chosen after the results."
    assert unknown in late.page() and unknown in _alone(late, "tone")
    for moment in (late, campaign_at(two, aspects={"billing": BEFORE, "tone": BEFORE}, planned=1)):
        billing = _alone(moment, "billing")
        assert "would show any gap" not in billing and "“Luck” is how often" in billing
        assert "With 20 cases, a kind of case rarer than about 1 in 7 may be missing" in billing
    whole = _alone(campaign_at(_pair("billing", raised(9)), planned=1), "billing")
    assert "If the versions behaved alike, at most 1 campaign in 20 would show any gap." in whole


def test_a_campaign_with_no_question_says_once_for_each_aspect_that_its_pass_rate_decides_it() -> None:
    launches = [*_pair("billing", raised(9)), *_pair("tone", raised(4))]
    page = campaign_at(launches, aspects={"billing": BEFORE, "tone": BEFORE}, question="", planned=1).page()

    decided = (
        "This campaign asks no question of this aspect, so its pass rate decides it. Every other reading is a lead."
    )
    assert page.count(decided) == 2 == page.count("asks no question of this aspect")
    assert "every comparison it holds" not in page


def test_an_analysis_stored_before_a_late_control_was_recorded_says_nothing_new_of_it() -> None:
    """One stored when a late control was recorded only under a question holds no word of it: its page says what it said, and
    never that the control was chosen in time."""
    moment = campaign_at(_pair("billing", raised(9)), arms={CONTROL: 500.0, "v2": BEFORE}, question="", planned=1)
    held = moment.bundles["billing"]
    assert [one.criterion for one in held.reading_scope.late_criteria] == ["control"]
    scope = held.reading_scope.model_copy(update={"late_criteria": []})
    page = replace(moment, bundles={"billing": held.model_copy(update={"reading_scope": scope})}).page()
    assert "at most 1 campaign in 20 would show any gap." in page
    assert "in advance" not in page and "chosen" not in page.split("\n## Methods\n")[0]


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
    (said,) = [line for line in moment.page().splitlines() if "wrongly shown better" in line]
    assert said.startswith(
        "If the versions behave alike on every case, the chance that anything is wrongly shown better"
    )
    assert f"is at most {rate}." in said
    assert (COUNTED_SINCE in said) == (added > 0)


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
    assert re.search(r"[Ii]f the versions behaved alike, at most [\d.]+% of campaigns would show any gap\.", promised)
    assert COUNTED_SINCE in promised


# --- what the first lines say, and what to do next ------------------------------------------------------------------


def _first(moment: Moment) -> str:
    """The first bold line of the page: what it found, and what to do next."""
    return next(line for line in moment.page().splitlines() if line.startswith("**"))


@pytest.mark.parametrize(
    ("planned", "where"), [(1, "in a new campaign that plans one look"), (None, "in all")], ids=["one look", "no plan"]
)
def test_a_likely_gap_says_how_many_cases_would_show_it_as_a_written_report_counts_them(
    planned: int | None, where: str
) -> None:
    """The first line sizes the run that would show the gap, from the row's own spread, and the key a writer cites the
    count by gives the same one. A plan already spent needs a campaign of its own."""
    moment = campaign_at(_pair("billing", raised(5 if planned else 6)), planned=planned, billed=True)
    said = re.search(
        rf"To show v2 better four times in five takes about (\d+) cases {where} \(\$0\.\d+\), if it differs as it did here\.",
        _first(moment),
    )
    assert said is not None, _first(moment)
    cited = resolve("settle.passed.billing.v2.production.cases_needed_80", moment.written_from).value
    assert int(said[1]) == cited


def _settling(page: str) -> str:
    """The sentences under a page's To settle table, in the order printed."""
    return page.split("Each count is ", 1)[1].split("\n")[0]


def test_a_spent_plan_s_margin_is_settled_in_a_new_campaign_as_its_gap_is() -> None:
    """The one look planned is taken, so cases added here are judged on neither aspect. The first lines send the likely gap's
    run to a new campaign, and the note under To settle the margin's: neither says the cases can be this campaign's."""
    page = shape_of(
        "a likely gap beside an open margin",
        [
            AspectTrials(
                "billing", [ArmTrials("production", k=1, passing=20), ArmTrials("v2", k=1, passing=14)], margin=None
            ),
            AspectTrials(
                "tone", [ArmTrials("production", k=1, passing=10), ArmTrials("v2", k=1, passing=12)], margin=10.0
            ),
        ],
        control=True,
        planned=1,
    ).page()
    said = campaign_report_markdown(page)
    first = said[: said.index("## Scorecard")]
    # The likely gap says its cases in the first lines; the margin's are the table's.
    assert re.findall(r"To show v2 (.+?) four times in five takes about \d+ cases (in .+?) \(", first) == [
        ("worse on billing", "in a new campaign that plans one look"),
    ]
    assert "cases in all" not in first
    (step,) = [line for line in first.splitlines() if line.startswith("To show")]
    assert not lint_prose(step), "it is one plain sentence"
    assert _settling(said).startswith(
        "the cases a run needs in a new campaign that plans one look, since this one can no longer settle the margin. Four "
        "runs in five of that "
    )
    assert "in all" not in _settling(said)


def test_a_floor_this_campaign_can_still_settle_is_not_sent_to_a_new_one_with_its_margin() -> None:
    """A floor is read whatever looks were planned, so its count is a whole run's here, beside a margin only a new campaign can
    settle."""
    launches = _pair("billing", _dropped(1), base=14)
    page = campaign_at(launches, planned=1, margin=20.0, floors=[RateDrop(max_points=15.0)]).page()
    assert "no worse than the 20-point margin |" in page and "the 15-point floor holds |" in page
    assert _settling(page).startswith(
        "the cases a run needs in all, not cases to add. A count against the margin is one in a new campaign that plans one "
        "look, since this one can no longer settle it. Four runs in five of that "
    )


def test_a_margin_s_run_in_a_new_campaign_is_sized_for_the_one_look_it_is_said_to_plan() -> None:
    """The look planned is taken, or the control was chosen after the results, so the run is a new campaign's.
    Its one look may spend all of what this one splits, so the count is the one a plan of one look gives."""
    launches = _pair("billing", _dropped(1), base=14)

    def cases(**kinds: Any) -> str:
        said = re.search(r"takes about (\d+) cases (in .+?) \(", _first(campaign_at(launches, margin=20.0, **kinds)))
        assert said is not None and said[2] == "in a new campaign that plans one look"
        return said[1]

    assert cases(planned=1) == cases(arms={CONTROL: 500.0, "v2": BEFORE}) == "72"


def test_a_margin_the_next_look_can_settle_counts_this_campaign_s_cases() -> None:
    page = campaign_at(_pair("billing", _dropped(1), base=14), planned=3, margin=20.0).page()
    assert re.search(r"four times in five takes about \d+ cases in all \(\$0\.\d+\), if it differs as here\.", page)
    assert _settling(page).startswith("the cases a run needs in all, not cases to add. Four runs in five of that ")
    assert "in a new campaign" not in page


def test_a_spent_plan_is_named_for_what_it_is_with_what_to_do_next_said_once() -> None:
    """Two aspects read twice on a plan of one: neither is judged, which read this is and of how many is said of both, and
    what to do about it stands once, last."""
    twice = [
        replace(one, at=200.0 * look, starts=20 * look)
        for look in range(2)
        for aspect in ("billing", "tone")
        for one in _pair(aspect, raised(9))
    ]
    moment = campaign_at(twice, aspects=_TWO, planned=1)
    first = _first(moment)
    assert "Its design planned one look and this is look 2, so " in moment.page()
    assert first.startswith("**v2 not judged on billing and tone: this is read 2 of a plan of 1. ")
    assert first.endswith("Ask the question again in a new campaign.**")
    assert first.count("new campaign") == 1 and "luck" not in first


def test_what_would_settle_open_margins_of_several_aspects_is_the_table_s_to_say() -> None:
    """The first line says that neither aspect is shown to be anything, the margin among it, and points at the table. What
    would settle each is under To settle, which says on which aspect no number of cases would: nobody pays for a run that
    cannot settle it."""
    launches = [*_pair("billing", _dropped(5), base=14), *_pair("tone", _dropped(1), base=14)]
    moment = campaign_at(launches, aspects=_TWO, planned=1, margin=20.0)
    assert _first(moment) == (
        "**v2 is shown neither better nor worse than production, nor within the margin you accept; see the table.**"
    )
    (settle,) = [block for block in _tables(moment) if block.name == "to_settle"]
    within = {
        row["aspect"].text: row["observed"].text for row in settle.rows if row["shows"].text.startswith("no worse")
    }
    assert within["billing"] == "none would" and re.match(r"\d+ cases\b", within["tone"]), within


@pytest.mark.parametrize(
    ("worse", "margin", "first_said", "cell"),
    [
        (8, 80.0, "shown worse, within the 80-point margin you accept: ", "shown worse, within the margin, luck 0.8%"),
        (1, 40.0, "no more than 40 points worse, the most you accept. ", "no worse than the margin, luck 50% or more"),
    ],
    ids=["shown worse", "not shown worse"],
)
def test_the_first_line_says_how_big_the_margin_is_and_a_cell_names_it(
    worse: int, margin: float, first_said: str, cell: str
) -> None:
    """A reader meets the margin in the first line, so it says how much worse you said you would accept; a cell has no room,
    and the glossary says what a margin is."""
    moment = campaign_at(_pair("billing", _dropped(worse), base=14), planned=1, margin=margin)
    assert first_said in _first(moment) and f"({cell})" in moment.page()
    assert GLOSSARY["margin"] == "The biggest drop you said you would accept, declared before the run."


def test_a_gain_inside_the_margin_is_never_said_to_be_worse() -> None:
    """v2 passes 5 more of 20 cases, too few to show it better, and the margin's own test shows it no worse than the margin.
    "Higher, no more than 40 points worse" would say it is both."""
    first = _first(campaign_at(_pair("billing", raised(5)), planned=1, margin=40.0))
    assert (
        "v2 is 25 points higher than production, and shown not to be worse by more than the 40 points you accept. "
        in first
    )
    assert "points worse, the most you accept" not in first


def test_a_gap_over_too_few_cases_apart_says_how_many_of_how_many() -> None:
    """Three of twenty cases came out differently, which no luck could call: the line and the cell both count them out of all
    the cases, so nobody reads three as the size of the test."""
    moment = campaign_at(_pair("billing", raised(3)), planned=1)
    assert "but only 3 of 20 cases came out differently, too few to tell: luck alone would do this" in _first(moment)
    assert "(only 3 of 20 cases differed, too few to tell, luck " in moment.page()


def _scored(wrong: int, *, question: str | None = None, tied: bool = False) -> str:
    """The page of a quick comparison whose graders all give numbers, so no row of it holds a pass rate: v2 answers ``wrong``
    of 20 cases worse than v1 does; ``tied`` grades first on a score both reach everywhere."""

    def answers(name: str, below: int) -> Callable[[Mapping[str, Any]], str]:
        def run(case: Mapping[str, Any]) -> str:
            return "wrong" if case["n"] < below else "right"

        run.__name__ = name
        return run

    def correct(case: Mapping[str, Any], answer: str) -> float:
        return float(answer == "right")

    def polite(case: Mapping[str, Any], answer: str) -> float:
        return 1.0

    graders = [grader(one, range=(0.0, 1.0)) for one in ((polite, correct) if tied else (correct,))]
    arms = {"v1": answers("v1", 0), "v2": answers("v2", wrong)}
    cases = [{"id": f"c{at:02d}", "n": at} for at in range(20)]
    result = asyncio.run(Eval(cases, arms, graders, k=1, name="arms", question=question).run(store=":memory:"))
    return campaign_report_markdown(result.page)


@pytest.mark.parametrize(
    ("page", "said"),
    [
        (lambda: campaign_at(_pair("billing", raised(9)), planned=1).page(), "luck alone would do this"),
        (
            lambda: campaign_at(
                [
                    replace(one, at=200.0 * look, starts=20 * look)
                    for look in (0, 1)
                    for one in _pair("billing", raised(9))
                ],
                planned=1,
            ).page(),
            None,
        ),
        (
            lambda: campaign_at(
                [Launch(CONTROL, raised(0)), replace(Launch("v2", raised(9)), status="running")], planned=1
            ).page(),
            None,
        ),
        (lambda: _scored(6), "v2 likely worse than v1, not shown"),
        (lambda: _scored(5), "v2 behind v1, but that could be chance"),
        (lambda: _scored(5, question="Is v2 better than v1?", tied=True), "luck alone would do this"),
        (lambda: _scored(0), None),
    ],
    ids=[
        "judged",
        "past its plan",
        "still running",
        "a score, likely",
        "a score that could be chance",
        "a score beside a tie",
        "scores that tie",
    ],
)
def test_luck_is_explained_only_where_a_figure_of_it_stands_above_the_folds(
    page: Callable[[], str], said: str | None
) -> None:
    """A reader told what luck is looks for the figure: a page that judges nothing prints none, and leaves the line out. A page
    whose first line gives one, or says a gap is likely or could be chance, says what that means, whatever its graders give."""
    first = page().split("\n## Scorecard\n")[0]
    line = next(one for one in first.splitlines() if one.startswith("**"))
    assert ("“Luck” is how often" in first) == (said is not None)
    if said is None:
        assert "luck alone would do this" not in first and "chance" not in line and "likely worse" not in line
    else:
        assert said in line


@pytest.mark.parametrize("question", [None, "Is v2 cheaper than v1?"], ids=["not asked", "asked"])
async def test_a_quick_cost_that_changed_alike_on_every_case_is_not_judged_and_prints_no_luck(
    question: str | None,
) -> None:
    """v2 costs twice what v1 does on every case, and the measure declares no range, so no test can set that against luck.
    The print, its page and both of that row's cells say so in the same few words, question or none, with no figure."""

    def spends(name: str, cost: float) -> Callable[[Mapping[str, Any]], Answer]:
        def run(case: Mapping[str, Any]) -> Answer:
            return Answer(value=case["n"] % 4 > 0, model="m-1", cost_usd=cost)

        run.__name__ = name
        return run

    cases = [{"id": f"c{at:02d}", "n": at} for at in range(20)]
    result = await Eval(
        cases, {"v1": spends("v1", 0.001), "v2": spends("v2", 0.002)}, [_bright], k=1, name="spend", question=question
    ).run(store=":memory:")
    held = "not judged (every case changed by the same amount)"
    page = campaign_report_markdown(result.page)
    assert f"on every reading but cost; Production cost: v2 costs 2.0× as much as v1, {held}." in str(result)
    (row,) = [line for line in page.splitlines() if line.startswith("| Production cost, per 1,000 replies |")]
    assert [cell.strip() for cell in row.split("|")][5:7] == ["not measured", held]
    for text in (str(result), page):
        assert "luck alone would do this under" not in text and "under 0.1%" not in text
        assert "declare value_range" not in text


def test_no_rate_is_promised_where_when_a_comparison_came_is_not_recorded() -> None:
    untimed = _at(_pair("billing", raised(12)), arms={CONTROL: BEFORE, "v2": BEFORE, "v3": None}).written_from
    assert (untimed.meta.called_at_most, untimed.meta.called_unknown) == (None, "untimed")
    assert "is not known: when each comparison was added is not recorded" in _promise(_table(untimed, "passed"))


@pytest.mark.parametrize(("planned", "looks"), [(2, 2), (3, 3), (None, 2)])
def test_a_cost_nothing_is_decided_on_does_not_make_the_promise_unknown(planned: int | None, looks: int) -> None:
    """A cost is read by a test never measured over two planned looks. It is a lead beside the pass rate the campaign is
    decided on, whose own test keeps its level, so page one promises what the Methods state."""
    launches = [
        replace(one, at=200.0 * look, starts=20 * look) for look in range(looks) for one in _pair("billing", raised(8))
    ]
    moment = campaign_at(launches, planned=planned, billed=True, margin=10)
    assert "t" in (moment.bundles["billing"].reading_scope.looks or Looks()).tests, "the cost is read beside it"
    meta = moment.written_from.meta
    assert (meta.called_at_most, meta.called_unknown) == (SIGNIFICANCE_ALPHA, None)
    page = moment.page()
    assert "If the versions behaved alike, at most 1 campaign in 20 would show any gap." in page
    assert "is not known" not in page
    # A written report says the same of the level its calls are held to, and warns of no call.
    assert "at each look" not in str(resolve("family.level", moment.written_from).value)
    warned = [one.reach for one in from_states(moment.written_from) if one.kind == "looks"]
    assert warned == ([] if planned else ["method"])


def test_an_aspect_past_its_plan_leaves_the_promise_of_the_others_as_it_is() -> None:
    """One look was planned. Billing was read twice, so nothing is called on it and it adds no chance of a wrong call; tone
    was read once and is shown better. The Methods hold the calls to the level page one promises."""
    twice = [
        replace(one, at=200.0 * look, starts=20 * look) for look in range(2) for one in _pair("billing", raised(8))
    ]
    moment = campaign_at([*twice, *_pair("tone", raised(9))], aspects=_TWO, planned=1)
    looks = [moment.bundles[aspect].reading_scope.looks or Looks() for aspect in ("billing", "tone")]
    assert [one.past_plan for one in looks] == [(2, 1), None]
    meta = moment.written_from.meta
    assert (meta.called_at_most, meta.called_unknown) == (SIGNIFICANCE_ALPHA, None)
    page = moment.page()
    assert "If the versions behaved alike, at most 1 campaign in 20 would show any gap." in page
    methods = page[page.index("## Methods") :]
    assert "the chance that anything is wrongly shown better or worse is at most 5%." in methods
    assert "not shown to hold" not in methods


def test_a_figure_names_its_measure_where_the_call_stands_on_two() -> None:
    held = _at(_pair("billing", raised(9)), asks=["cost"], billed=True, planned=1).written_from
    spend = next(one.measure for one in held.contrasts if "cost" in one.measure)
    assert "Pass rate: luck alone would do this" in _table(held, "passed", spend).sure
    assert "Pass rate: luck" not in _table(held, "passed").sure
