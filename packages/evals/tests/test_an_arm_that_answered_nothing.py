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

from collections.abc import Mapping
from typing import Any

import pytest

from threetears.evals import Eval, Result
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown, report_markdown
from threetears.evals.quick import EXIT_OK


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
    # A raise stored as a miss read as a real drop failed the gate and exited 4; nothing is compared now.
    assert not result.gate().failed
    assert result.exit_code() == EXIT_OK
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
