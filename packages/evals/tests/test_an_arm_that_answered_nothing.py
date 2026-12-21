"""An arm that answered nothing, and one arm's exit code.

An arm whose runner raised on every case had no answer graded. A raise is stored as a miss (so refusing never reads as
accuracy), and so a test against that arm would read the raises as a drop. Every surface reads that arm one way
(``answered_nothing``): its contrasts are not tested, with the reason, and no gate fails on them (#1239). Every reading
of it is ``none (no answer was graded)``, on the console, on ``--verbose`` and on every table of the page, never 0%
(#1240).

One arm has no control, so it is gated on the bars registered for it alone: a bar it misses exits 4. With no bar it
is not gated, and ``--help`` says so: a run with failed cases or cases not graded exits 0, and its first line counts
both (#1214).
"""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from threetears.evals import Eval, Result
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown, report_markdown
from threetears.evals.kernel.host.bars import Bar, BarRegistry
from threetears.evals.quick import EXIT_GATE_FAILED, EXIT_OK, EXIT_RUN_DID_NOT_COMPLETE, as_host
from threetears.evals.quick.files import main

NOTHING_GRADED = "none (no answer was graded)"

#: A rate of zero as any surface would print it (``0%``, ``0.0%``, ``0 %``), never the tail of ``100%`` or ``10%``.
ZERO_RATE = re.compile(r"(?<![\d.])0(?:\.0+)?\s?%")


def _labelled(count: int) -> list[dict[str, Any]]:
    return [{"id": f"c{index}", "text": f"t{index}", "label": "p" if index % 2 else "q"} for index in range(count)]


async def answering(case: Mapping[str, Any]) -> dict[str, Any]:
    """Answer every case right."""
    return {"label": case["label"]}


async def raising(case: Mapping[str, Any]) -> dict[str, Any]:
    """Raise on every case, as a runner does on a key its app lacks."""
    raise LookupError(f"no entry for {case['text']}")


async def _two(silent: str, cases: int = 12) -> Result:
    runners = {"a": raising, "b": answering} if silent == "a" else {"a": answering, "b": raising}
    return await Eval(_labelled(cases), runners, ["label"], k=1, name="pair").run(store=":memory:")


# --- #1239: a contrast against an arm that answered nothing is not tested ---------------------------------------------


@pytest.mark.parametrize("silent", ["a", "b"], ids=["the control", "the candidate"])
async def test_a_contrast_against_an_arm_that_raised_on_every_case_is_not_tested_and_never_exits_4(silent: str) -> None:
    result = await _two(silent)

    contrasts = result.verdicts(kind="contrast")
    assert contrasts, "the comparison holds a contrast to read"
    for verdict in contrasts:
        assert (verdict.outcome, verdict.reason) == ("untested", "untestable")
        assert verdict.reason_detail == (
            f"{silent} failed on every case without answering, so no answer of its was graded"
        )
        assert verdict.words == f"not tested ({verdict.reason_detail})"
        # Nothing was compared, so no figure of a test is stated.
        assert (verdict.delta, verdict.interval, verdict.p_adjusted) == (None, None, None)
    # A raise stored as a miss read as a real drop failed the gate and exited 4; nothing is compared now. An arm that
    # measured nothing still leaves the run undone, so it exits 1 and never reads as a success.
    assert not result.gate().failed
    assert result.exit_code() == EXIT_RUN_DID_NOT_COMPLETE
    assert result.why_failed() is None


@pytest.mark.parametrize("silent", ["a", "b"], ids=["the control", "the candidate"])
async def test_a_program_s_contrast_rows_state_no_figure_against_an_arm_that_answered_nothing(silent: str) -> None:
    result = await _two(silent)

    (row,) = result.contrasts()
    assert row["outcome"] == "untested"
    assert (row["delta"], row["change"], row["interval"], row["p_adjusted"], row["advice"]) == (None,) * 5
    # The silent arm has no mean; the arm that answered keeps its own.
    silent_mean, answered_mean = ("control_mean", "arm_mean") if silent == "a" else ("arm_mean", "control_mean")
    assert row[silent_mean] is None
    assert row[answered_mean] == 100


async def test_the_page_lays_out_no_contrast_against_an_arm_that_answered_nothing_and_says_why() -> None:
    result = await _two("b")
    page = campaign_report_markdown(result.page)

    note = "Nothing is compared with b: it failed on every case without answering, so no answer of its was graded."
    assert note in report_markdown(result.report)
    assert "b worse than a" not in page and "regressed" not in page
    # Neither the lead's advice nor its evidence rests on the raises.
    assert "Advice:" not in page and "is 100 points behind" not in page


# --- #1240: every reading of an arm that answered nothing is none, never 0% ---------------------------------------


async def test_one_arm_that_graded_nothing_reads_none_on_the_verbose_print_and_the_page_never_0_percent() -> None:
    result = await Eval(_labelled(3), raising, ["label"], k=1, name="solo").run(store=":memory:")

    verbose = result.render(full=True)
    page = campaign_report_markdown(result.page)
    aspect = report_markdown(result.report)
    for printed in (verbose, page, aspect):
        assert ZERO_RATE.findall(printed) == [], [line for line in printed.splitlines() if ZERO_RATE.search(line)]
    # The page's scorecard, its fold, its readings and its per-label table each read it, as the console does.
    assert f"| solo | Pass rate | {NOTHING_GRADED} | — |" in page
    assert f"| solo | Accuracy | {NOTHING_GRADED} | — |" in page
    assert f"| solo | raising | Accuracy | {NOTHING_GRADED} | — |" in page
    assert f"| Accuracy | {NOTHING_GRADED} | 3 |" in aspect
    assert f"| p | ▸ raising | {NOTHING_GRADED} | {NOTHING_GRADED} | {NOTHING_GRADED} |" in aspect
    assert f"Accuracy: {NOTHING_GRADED}" in verbose


async def test_beside_an_arm_that_answered_the_silent_arm_reads_none_on_the_verbose_print_and_the_page() -> None:
    result = await _two("b")

    verbose = result.render(full=True)
    page = campaign_report_markdown(result.page)
    aspect = report_markdown(result.report)
    # The control answered every case right: its 100% is the only rate printed, and no 0% is the silent arm's.
    for printed in (verbose, page, aspect):
        assert ZERO_RATE.findall(printed) == [], [line for line in printed.splitlines() if ZERO_RATE.search(line)]
    assert "| not tested (no answer was graded) |" in page
    assert f"| p | b | {NOTHING_GRADED} | {NOTHING_GRADED} | {NOTHING_GRADED} |" in aspect


# --- #1214: one arm's exit code ---------------------------------------------------------------------------------------


def right(case: Mapping[str, Any], out: Any) -> bool:
    return bool(out == case["want"])


async def half(case: Mapping[str, Any]) -> str:
    """Answer the odd cases right and the even ones wrong."""
    return str(case["want"]) if case["n"] % 2 else "nope"


async def every(case: Mapping[str, Any]) -> str:
    """Answer every case right."""
    return str(case["want"])


TWENTY = [{"id": f"c{index}", "n": index, "want": "p"} for index in range(20)]


async def _under_a_bar(runner: Any, threshold: float) -> Result:
    """One arm graded on ``right``, on a host registering a bar on it at ``threshold``."""
    ev = Eval(TWENTY, runner, [right], k=1, name="solo")
    host = as_host([ev], store=":memory:")
    bar = Bar(
        behavior="score",
        measure="right",
        threshold=threshold,
        higher_is_better=True,
        rationale="the share of cases the app must get right to ship",
    )
    registry = BarRegistry([bar], pass_thresholds=host.profile.bars.pass_thresholds)
    return await ev.run(host=replace(host, profile=replace(host.profile, bars=registry)))


async def test_one_arm_that_misses_its_bar_exits_4_naming_the_bar() -> None:
    result = await _under_a_bar(half, 0.9)

    (bar,) = result.verdicts(kind="bar")
    assert bar.outcome == "missed"
    assert result.exit_code() == EXIT_GATE_FAILED
    assert (why := result.why_failed()) is not None
    assert why.startswith("half passed 10 of 20 cases. The gate failed on bar 0.9 on Right score, half: missed")


async def test_one_arm_that_clears_its_bar_exits_0() -> None:
    result = await _under_a_bar(every, 0.5)

    assert [verdict.outcome for verdict in result.verdicts(kind="bar")] == ["cleared"]
    assert result.exit_code() == EXIT_OK


async def test_one_arm_with_failed_cases_and_no_bar_exits_0_and_its_first_line_counts_them() -> None:
    result = await Eval(TWENTY, half, [right], k=1, name="solo").run(store=":memory:")

    assert result.verdicts() == []
    assert result.exit_code() == EXIT_OK
    assert result.render().splitlines()[0].startswith("solo: half passed 10 of 20 cases. Cases that failed a trial: ")


def raises_on_three(case, out):  # type: ignore[no-untyped-def]
    if case["n"] < 3:
        raise TypeError("string indices must be integers")
    return out == case["want"]


@pytest.mark.expect_contained(TypeError, why="the grader raises on three cases on purpose: their cases are not graded")
async def test_one_arm_with_cases_not_graded_and_no_bar_exits_0_and_its_first_line_counts_them() -> None:
    result = await Eval(TWENTY[:10], every, [raises_on_three], k=1, name="solo").run(store=":memory:")

    assert result.exit_code() == EXIT_OK
    assert result.render().splitlines()[0].startswith("solo: every passed 7 of 10 cases; 3 were not graded.")


def test_help_says_what_exit_0_means_for_one_arm_with_failed_or_ungraded_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [*sys.path])
    with pytest.raises(SystemExit):
        main(["--help"])
    printed = " ".join(capsys.readouterr().out.split())

    assert "exit 0: every run completed and no gate failed." in printed
    assert (
        "One arm is gated only on a bar registered for it, so with none it exits 0 though cases failed or were not "
        "graded; its first line counts both." in printed
    )
    assert "4: a gate failed: a comparison's verdict, or a bar one arm missed." in printed
