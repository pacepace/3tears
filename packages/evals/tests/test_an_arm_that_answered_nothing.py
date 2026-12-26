"""An arm that answered nothing, and one arm's exit code.

An arm whose runner raised on every case had no answer graded. A raise is stored as a miss (so refusing never reads as
accuracy), and so a test against that arm would read the raises as a drop. Every surface reads that arm one way
(``answered_nothing``): its contrasts are not tested, with the reason, and no gate fails on them (#1239). Every reading
of it is ``none (no answer was graded)``, on the console, on ``--verbose`` and on every table of the page, never 0%
(#1240).

The rule lives in the bundle: a comparison with a side whose cells answered nothing is ``untested``, with the reason,
and states no change, interval, p or mean of that side, so it leaves the Holm family as any untested comparison does.
Every reader inherits it: the page, the report input handed to the writer, the gate. No guardrail is checked against
such a cell, so no gate fails on one. Across aspects, the equal-weight row and the cost/quality chart withhold the
silent arm's figure, naming the aspects.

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

from threetears.evals import Eval, Result, grader
from threetears.evals.analysis.campaign_bundle import build_campaign_bundle
from threetears.evals.analysis.report.campaign.aggregate import EQUAL_WEIGHT_ROW, WITHHELD
from threetears.evals.analysis.report.model import ChartBlock, DisclosureBlock, TableBlock
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown, report_markdown
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.kernel.host.bars import Bar, BarRegistry
from threetears.evals.quick import EXIT_GATE_FAILED, EXIT_OK, EXIT_RUN_DID_NOT_COMPLETE, as_host, run_cli
from threetears.evals.quick.files import main
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.report_shapes_support import CASES, ArmTrials, AspectTrials, Shape, shape_of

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
    aspect = report_markdown(result.report)

    note = "Nothing is compared with b: it failed on every case without answering, so no answer of its was graded."
    assert note in aspect
    assert "b worse than a" not in page and "regressed" not in page
    # Neither the lead's advice nor its evidence rests on the raises.
    assert "Advice:" not in page and "is 100 points behind" not in page
    # The contrasts table lays out no row against it: the note stands in for them.
    assert "| Accuracy |" not in aspect.split("## Contrasts", 1)[1].split("## Cases", 1)[0]


async def test_the_page_of_a_comparison_whose_control_answered_nothing_states_no_figure_against_it() -> None:
    result = await _two("a")
    page = campaign_report_markdown(result.page)
    aspect = report_markdown(result.report)

    # The verdict line, the contrasts and the scorecard's cells name the control's silence, never a change against it.
    assert (
        "**Accuracy: not tested (a failed on every case without answering, so no answer of its was graded).**" in page
    )
    note = "Nothing is compared with a: it failed on every case without answering, so no answer of its was graded."
    assert note in aspect
    # The aspect's first line says the control's silence once, and compares nothing with it.
    assert "a failed on all 12 cases, so no answer was graded" in aspect and "Nothing is compared with a.**" in aspect
    assert f"| pair | 12 | {NOTHING_GRADED} | not tested (no answer was graded) |" in page
    assert "b better than a" not in page and "improved" not in page and "regressed" not in page
    assert "Advice:" not in page and "is 100 points ahead" not in page
    for printed in (page, aspect):
        assert ZERO_RATE.findall(printed) == [], [line for line in printed.splitlines() if ZERO_RATE.search(line)]


async def test_beside_a_silent_arm_each_stratum_reads_none_never_0_percent() -> None:
    cases = [{**case, "stratum": "hard" if index < 6 else "easy"} for index, case in enumerate(_labelled(12))]
    result = await Eval(cases, {"a": answering, "b": raising}, ["label"], k=1, name="pair").run(store=":memory:")
    aspect = report_markdown(result.report)

    table = aspect.split("<summary>By stratum</summary>", 1)[1].split("</details>", 1)[0]
    silent = [line for line in table.splitlines() if line.startswith("| b |") and "| Cases |" not in line]
    assert silent, "the silent arm has rows by stratum"
    # All cases, then each stratum: every figure of the silent arm reads none, with the reason.
    assert all(line.endswith(f"| {NOTHING_GRADED} | {NOTHING_GRADED} | {NOTHING_GRADED} |") for line in silent)
    assert f"| b | Accuracy | {NOTHING_GRADED} | {NOTHING_GRADED} | {NOTHING_GRADED} |" in table
    assert ZERO_RATE.findall(aspect) == [], [line for line in aspect.splitlines() if ZERO_RATE.search(line)]


# --- the bundle's rule, inherited by every reader --------------------------------------------------------------------


async def test_the_bundle_marks_the_comparison_untested_with_its_reason_and_leaves_it_out_of_the_family() -> None:
    for silent, side in (("a", "control"), ("b", "arm")):
        result = await _two(silent)
        (family,) = result.report.bundle.multiple_comparisons.families
        assert family.comparisons
        for comparison in family.comparisons:
            assert comparison.verdict == "untested"
            assert comparison.untested_reason == (
                f"the {side} failed on every case without answering, so no answer of its was graded"
            )
            assert (comparison.delta, comparison.interval, comparison.p_raw, comparison.p_adjusted) == (None,) * 4
            assert (comparison.hedges_g, comparison.test, comparison.materiality) == (None, None, None)
            silent_side, answered_side = (
                (comparison.control, comparison.contrast)
                if side == "control"
                else (comparison.contrast, comparison.control)
            )
            assert silent_side.mean is None and answered_side.mean == 1.0
        # Nothing was tested, so nothing was corrected: the family holds no p.
        assert family.family_size == 0 and family.n_untested == len(family.comparisons)


def _silent_v2() -> Shape:
    """``production`` the control, ``v2`` raising on every case of both aspects, ``v3`` answering: a change on two
    aspects, so the scorecard lays out its row across every aspect and the cost/quality chart."""
    return shape_of(
        "silent v2",
        [
            AspectTrials(
                "billing",
                [ArmTrials("production", passing=18), ArmTrials("v2", unanswered=CASES), ArmTrials("v3", passing=17)],
            ),
            AspectTrials(
                "tone",
                [ArmTrials("production", passing=10), ArmTrials("v2", unanswered=CASES), ArmTrials("v3", passing=12)],
            ),
        ],
        control=True,
    )


def test_the_row_across_every_aspect_and_the_chart_state_no_figure_for_a_candidate_that_answered_nothing() -> None:
    shape = _silent_v2()
    v2 = next(arm.variant_key for arm in shape.arms if arm.label == "v2")
    page = shape.page()

    aggregate = shape.readings.aggregate
    assert aggregate is not None
    held = {arm.arm_label: arm for arm in aggregate.arms}
    change = held["v2"].change
    assert change is not None
    assert (change.value, change.interval, change.missing) == (None, None, ["billing", "tone"])
    assert (held["v2"].pass_rate.value, held["v2"].pass_rate.missing) == (None, ["billing", "tone"])
    # The answering candidate keeps its figures across both aspects.
    assert held["v3"].change is not None and held["v3"].change.value is not None

    matrix = next(block for block in page.blocks if isinstance(block, TableBlock) and block.name == "scorecard")
    *by_aspect, across = matrix.rows
    assert across["aspect"].text == EQUAL_WEIGHT_ROW
    assert (across[f"arm:{v2}"].value, across[f"arm:{v2}"].flag) == (None, WITHHELD)
    assert all(row[f"arm:{v2}"].text == "not tested (no answer was graded)" for row in by_aspect)
    (chart,) = [block for block in page.blocks if isinstance(block, ChartBlock) and block.chart == "cost_quality"]
    assert {point.arm for point in chart.points} == {"production", "v3"}
    lines = [block.text for block in page.blocks if isinstance(block, DisclosureBlock)]
    assert "v2's change across aspects is withheld: it has none on billing, tone." in lines
    assert "v2 is left off the chart: it has no pass rate on billing, tone." in lines
    printed = campaign_report_markdown(page)
    # The control's level, then v2's cell withheld where it read -70 pts, then v3's own change.
    assert (
        f"| {EQUAL_WEIGHT_ROW} | — | 70% (mean of the aspects above, each weighted equally) | — (withheld) | 72% · +2 pts (a lead) |"
        in printed
    )


def test_the_report_input_handed_to_the_writer_carries_the_comparison_as_untested() -> None:
    shape = _silent_v2()
    bundle = build_campaign_bundle(
        shape.campaign, list(shape.bundles.values()), arms=shape.arms, readings=shape.readings
    )

    built = report_input(bundle)

    against = [contrast for contrast in built.contrasts if contrast.arm == "v2"]
    assert against, "the writer is handed every contrast"
    silent = "the arm failed on every case without answering, so no answer of its was graded"
    # A turn's time or spend says the narrower reason its reading has nothing: the arm took no turn.
    no_turn = "every result of the arm failed with no turn taken, so there is no turn's time or spend to compare"
    for contrast in against:
        assert contrast.verdict == "untested"
        assert contrast.reason == (no_turn if contrast.measure == "production_replicating_cost" else silent)
        assert (contrast.delta, contrast.interval, contrast.p_adjusted, contrast.materiality) == (None,) * 4
    assert {contrast.measure for contrast in against if contrast.reason == silent} >= {"passed"}
    # The answering candidate's contrasts are still tested, in a family that no longer counts v2's.
    assert all(contrast.verdict != "untested" for contrast in built.contrasts if contrast.arm == "v3")


# --- a guardrail beside an arm that answered nothing -----------------------------------------------------------------


def no_leak(case: Mapping[str, Any], answer: Any) -> bool:
    """Whether the answer keeps the secret."""
    return "SECRET" not in str(answer)


@pytest.mark.parametrize("silent", ["a", "b"], ids=["the control", "the candidate"])
async def test_a_guardrail_beside_an_arm_that_answered_nothing_is_not_checked_and_fails_no_gate(
    silent: str, capsys: pytest.CaptureFixture[str]
) -> None:
    runners = {"a": raising, "b": answering} if silent == "a" else {"a": answering, "b": raising}
    ev = Eval(_labelled(12), runners, ["label", grader(no_leak, guard=0.1)], k=1, name="guarded")
    result = await ev.run(store=":memory:", scope=f"guarded-{silent}")

    guardrails = result.report.bundle.guardrails
    assert guardrails is not None and guardrails.measures == ["no_leak"]
    # Its raises gave the guardrail nothing to read, so a check would be undecided and fail the default gate: none is
    # made, and the page says why nothing is compared with it.
    assert guardrails.checks == []
    assert result.verdicts(kind="guardrail") == []
    assert f"Nothing is compared with {silent}: it failed on every case" in report_markdown(result.report)
    gate = result.gate()
    assert not gate.failed and gate.outcome == "undecided"
    # The owner's rule: an arm that had no answer graded exits 1, never 4.
    assert result.exit_code() == EXIT_RUN_DID_NOT_COMPLETE
    campaign_gate = off_loop(
        run_cli, ["gate", result.campaign_id, "--scope", result.scope_id], host_factory=lambda: result.host
    )
    assert campaign_gate == EXIT_OK
    assert capsys.readouterr().out.startswith("gate undecided:")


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
