"""No page states something false about trials it left off or could not grade.

- **A bundle holds a row for at most** :data:`~threetears.evals.analysis.bundle.caps.MAX_TRIALS` **of an aspect's
  trials, and no reading is made of the rows it happens to hold** (#1226). A comparison past the bound once left whole
  cases out of its Cases table and called others ``no usable trial`` when they ran and scored. Every per-case state, every
  name of a case that failed or was not graded and every count is what the same comparison states with no bound; only
  the trials listed differ, and the page says how many of how many and how they were chosen. A bundle stored before it
  said how every trial ended shows no case's state, and says why.
- **A count over graded trials is never alone** (#1211): beside it stands how many ran that nothing graded, on the
  page, the console and a chart's note alike; where every trial was graded, nothing is added.
- **Trials are listed by their cases' stored places** (#1243), never by a number in a case's id, and a version 2
  fingerprint, taken over the earlier order, still matches the same evidence.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from typing import Any

import pytest

from threetears.evals import Eval
from threetears.evals.analysis.bundle import trials as trials_module
from threetears.evals.analysis.bundle.schema import AnalysisContextBundle, evidence_digest
from threetears.evals.analysis.bundle.trials import case_outcomes, pass_count
from threetears.evals.analysis.report.build import build_code_only_report
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown, report_markdown
from threetears.evals.analysis.report.verdict import ungraded_sentence
from threetears.evals.quick.result import Result
from packages.evals.tests.campaign_support import ASSEMBLED_AT
from packages.evals.tests.clock_support import frozen_clock

#: The bound the tests run under, in place of 500: a comparison of 40 cases, two arms and three repeats is 240 trials.
BOUND = 100

CASES = [{"text": str(place), "want": "p"} for place in range(1, 41)]


@pytest.fixture(autouse=True)
def _frozen_clock() -> Iterator[None]:
    """Nothing here asserts on the time."""
    with frozen_clock():
        yield


async def steady(case: Mapping[str, Any]) -> str:
    """Answer every case right."""
    return "p"


async def shaky(case: Mapping[str, Any]) -> str:
    """Answer every fifth case wrong, and the others right in its own spelling, so a grader can tell the arms apart."""
    return "q" if int(case["text"]) % 5 == 0 else "P"


def _comparison(cases: list[dict[str, str]] = CASES) -> Eval:
    """``shaky`` against ``steady``, three repeats; the grader raises once an arm on the cases at 13, 26 and 39, so a
    case with a lost trial has two good ones, past the bound. 240 trials: 24 failed, 6 lost."""
    seen: set[tuple[str, str]] = set()

    def right(case: Mapping[str, Any], out: Any) -> bool:
        key = (case["text"], out)
        if int(case["text"]) % 13 == 0 and key not in seen:
            seen.add(key)
            raise ValueError("no")
        return bool(out.lower() == case["want"])

    return Eval(cases, {"steady": steady, "shaky": shaky}, [right], k=3, name="counted")


@pytest.fixture(scope="module")
async def pair() -> tuple[Result, Result]:
    """One comparison read whole, and read past the bound."""
    with frozen_clock():
        whole = await _comparison().run(store=":memory:")
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(trials_module, "MAX_TRIALS", BOUND)
            bounded = await _comparison().run(store=":memory:")
    return whole, bounded


def _bundle(result: Result) -> AnalysisContextBundle:
    return result.page.aspects[0].report.bundle


def _section(page: str, name: str) -> list[str]:
    """The lines of a section, by its heading, at whatever level the page sets it."""
    return re.split(r"^#+ ", re.split(rf"^#+ {name}\n", page, flags=re.MULTILINE)[1], maxsplit=1, flags=re.MULTILINE)[
        0
    ].splitlines()


def _case_rows(page: str) -> list[list[str]]:
    """The Cases table's rows, each cell stripped."""
    return [[cell.strip() for cell in row.split("|")[1:-1]] for row in _section(page, "Cases") if row.startswith("| ")]


async def test_past_the_bound_every_case_reads_as_it_does_with_none(pair: tuple[Result, Result]) -> None:
    whole, bounded = pair
    assert _bundle(whole).trials_omitted == 0
    assert (len(_bundle(bounded).trials), _bundle(bounded).trials_omitted) == (BOUND, 240 - BOUND)

    full, cut = (campaign_report_markdown(result.page) for result in pair)
    rows = _case_rows(cut)
    # Every case, its flag and each arm's marks, whatever the bound: only the trial ids differ.
    assert [row[:-1] for row in rows] == [row[:-1] for row in _case_rows(full)]
    assert len(rows) == 1 + len(CASES)
    assert not any("no usable trial" in cell or cell == "not run" for row in rows for cell in row)
    # Each row lists the ids the page holds and counts the rest.
    held = {row[0]: row[-1] for row in rows}
    assert held["case 40"].endswith("; 3 not listed") and held["case 38"] == "6 not listed"
    # And no other line of the page states a case's state over the rows held.
    assert _section(cut, "Not tested") == _section(full, "Not tested")
    assert "has no usable trial of" not in cut


async def test_the_page_says_how_many_trials_it_lists_of_how_many_and_how_they_were_chosen(
    pair: tuple[Result, Result],
) -> None:
    whole, bounded = pair
    page = campaign_report_markdown(bounded.page)
    assert (
        "240 trials ran. Of them 210 passed, 24 failed and 6 were lost. This page lists 100 of them, kept in this "
        "order: the lost, the failed, then the passed, each in case order." in page
    )
    assert "_70 of 210 rows shown._" in page, "the passed trials' table, beside the 30 that went wrong"
    assert "This page lists" not in campaign_report_markdown(whole.page)


async def test_the_console_and_the_verdict_line_do_not_move_with_the_bound(pair: tuple[Result, Result]) -> None:
    whole, bounded = pair
    assert bounded.render() == whole.render()


async def test_failures_that_fill_the_bound_hide_no_regression(monkeypatch: pytest.MonkeyPatch) -> None:
    """The measured shape (100 cases, 3 arms, 3 repeats): two arms fail enough to fill the bound, so no row of the
    control, which passed every trial, is held. Its cells read ``not run`` and the page flagged none of 50
    regressions."""
    cases = CASES[:20]

    async def half(case: Mapping[str, Any]) -> str:
        return "p" if int(case["text"]) > 10 else "q"

    async def flags() -> tuple[AnalysisContextBundle, dict[str, str]]:
        arms = {"steady": steady, "half": half, "other half": half}
        result = await Eval(cases, arms, [right], k=3, name="measured").run(store=":memory:")
        rows = _case_rows(campaign_report_markdown(result.page))[1:]
        assert not any(cell == "not run" for row in rows for cell in row)
        return _bundle(result), {row[0]: row[1] for row in rows}

    whole, unbounded = await flags()
    monkeypatch.setattr(trials_module, "MAX_TRIALS", 60)
    bounded, flagged = await flags()

    assert {trial.state for trial in bounded.trials} == {"failed"} and bounded.trials_omitted == 120
    assert whole.trials_omitted == 0
    assert flagged == unbounded
    assert len(flagged) == 20 and list(flagged.values()).count("regression") == 10


def right(case: Mapping[str, Any], out: Any) -> bool:
    """Whether the answer is the wanted one, in any spelling."""
    return bool(out.lower() == case["want"])


async def test_one_arm_past_the_bound_still_names_the_cases_it_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trials_module, "MAX_TRIALS", 20)
    result = await Eval(CASES, shaky, [right], k=1, name="misses").run(store=":memory:")

    assert _bundle(result).trials_omitted == 20
    assert result.render().splitlines()[0] == (
        "misses: shaky passed 32 of 40 cases. Cases that failed a trial: case 5, case 10, case 15, case 20, case 25, "
        "and 3 more."
    )


async def test_a_bundle_that_does_not_say_how_every_trial_ended_shows_no_case_s_state(
    pair: tuple[Result, Result],
) -> None:
    """One stored past the bound before it carried every case's outcomes."""
    stored = _bundle(pair[1]).model_copy(update={"case_outcomes": []})
    page = report_markdown(build_code_only_report(stored, assembled_at=ASSEMBLED_AT))

    assert not _case_rows(page)
    assert (
        "This page's evidence lists only some of the trials, so what each case came to is not shown: analyze the "
        "campaign again to see it." in page
    )
    assert "no usable trial" not in page


async def test_what_the_bundle_carries_for_the_trials_it_lists_no_row_of_is_small(pair: tuple[Result, Result]) -> None:
    whole, bounded = (_bundle(result) for result in pair)
    assert "case_outcomes" not in whole.model_dump(), "a bundle holding every row says it once"
    carried = len(bounded.model_dump_json()) - len(bounded.model_copy(update={"case_outcomes": []}).model_dump_json())
    assert carried < 60 * 240, "under sixty bytes a trial"
    assert AnalysisContextBundle.model_validate_json(bounded.model_dump_json()) == bounded
    assert bounded.fingerprint() == bounded.model_copy(update={"case_outcomes": []}).fingerprint()
    assert [case.arms for case in case_outcomes(bounded)] == [case.arms for case in case_outcomes(whole)]


async def test_where_fewer_lost_cases_are_held_than_were_lost_the_list_ends_and_others() -> None:
    def raises(case: Mapping[str, Any], out: Any) -> bool:
        raise ValueError("no")

    result = await Eval(CASES[:4], steady, [raises], k=1, name="lost").run(store=":memory:")
    bundle = _bundle(result)
    cut = bundle.model_copy(update={"trials": bundle.trials[:2], "trials_omitted": 2})
    (board,) = cut.scoreboard

    assert ungraded_sentence(pass_count(cut, board), str) == (
        f" Not graded: {cut.trials[0].case_id}, {cut.trials[1].case_id} and others (`the grader raises raised "
        "ValueError: no`)."
    )


TEN = CASES[:10]


def raises_on_three(case: Mapping[str, Any], out: Any) -> bool:
    """Grade against ``want``; raise on the first three cases, so three of ten are not graded."""
    if int(case["text"]) <= 3:
        raise ValueError("no")
    return right(case, out)


@pytest.mark.parametrize("arms", [steady, {"steady": steady, "shaky": shaky}], ids=["one arm", "a comparison"])
async def test_every_count_over_graded_trials_has_the_ones_not_graded_beside_it(arms: Any) -> None:
    result = await Eval(TEN, arms, [raises_on_three], k=1, name="ten").run(store=":memory:")
    page = campaign_report_markdown(result.page)

    counts = [
        line for line in [*page.splitlines(), *result.render().splitlines()] if re.search(r"\b[4-7] of 7\b", line)
    ]
    assert len(counts) >= 3, "the scorecard, its fold and the console state one"
    for line in counts:
        assert "not graded" in line, line
    assert "7 of 7 graded, 3 not graded" in page
    assert ": 100%, 7 of 7 trials (3 not graded)" in result.render()


async def test_a_count_over_repeats_is_of_the_graded_trials_never_of_trials_graded() -> None:
    """``12 of 14 trials graded`` reads as fourteen ran and twelve were graded."""
    result = await Eval(TEN, {"steady": steady, "shaky": shaky}, [raises_on_three], k=2, name="ten").run(
        store=":memory:"
    )
    page = campaign_report_markdown(result.page)

    assert "| 14 of 14 graded trials, 6 trials not graded | 10 of 14 graded trials, 6 trials not graded |" in page
    assert not re.search(r"\d trials graded", page)


async def test_a_fully_graded_count_says_nothing_more() -> None:
    result = await Eval(TEN, {"steady": steady, "shaky": shaky}, [right], k=1, name="ten").run(store=":memory:")
    said = campaign_report_markdown(result.page) + result.render()

    assert "not graded" not in said and " graded, " not in said
    assert "10 of 10 cases" in said and "| 8 of 10 |" in said


async def test_a_version_2_fingerprint_reads_the_trials_in_the_order_it_was_taken_over(
    pair: tuple[Result, Result],
) -> None:
    """The same evidence with its cases launched in another order than their ids': the trials are listed by place, and a
    version 2 fingerprint reads them by id, as it always did."""
    document = _bundle(pair[0]).model_dump(mode="json")
    places = {trial["case_id"]: trial["case_place"] for trial in document["trials"]}
    backwards = sorted(document["trials"], key=lambda trial: -places[trial["case_id"]])
    renumbered = [{**trial, "trial_id": f"T{index}"} for index, trial in enumerate(backwards, start=1)]

    assert evidence_digest({**document, "trials": renumbered}, like="v2:") == evidence_digest(document, like="v2:")
