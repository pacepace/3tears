"""What a quick comparison's yes/no readings say beyond their first line, through ``Eval.run`` (owner ruling, 2026-12-24:
better or worse is said only when it is more than luck).

A yes/no reading is read by the bet on which way each case falls (``test_direction_bet.py`` holds the bet itself), and the
page's word, its advice and its decision read that one figure. Held here: a question's margin is still read by its own
test, and both lines that state it name that figure; an arm that lost too many trials for the bet is read as a score is;
a row whose every case moved alike has no interval on any surface, and is never read as one that reaches zero; the
question's lean is no part of a yes/no row; and reading often costs such a reading nothing.
"""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import pytest

from threetears.evals import Eval, Result, grader
from threetears.evals.analysis import AnalysisContextBundle, FamilyComparison, TableBlock
from threetears.evals.analysis.caveats import UnkeptPlan
from threetears.evals.analysis.checks import Looks
from threetears.evals.analysis.report.keys.vocabulary import plan_unshown
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA
from threetears.evals.quick import measure

_QUESTION = "Does v2 pass more often than v1?"

#: An answer no grader can read, so its trial is left out.
_LOST = "lost"


def _passed(case: Mapping[str, Any], answer: Any) -> bool:
    if answer == _LOST:
        raise ValueError("nothing to grade")
    return bool(answer)


def _scored(case: Mapping[str, Any], answer: Any) -> float:
    return float(_passed(case, answer))


def _arm(name: str, passes: Sequence[int], *, read: int | None = None) -> Callable[[Mapping[str, Any]], Any]:
    """A runner that passes case ``n``'s first ``passes[n]`` trials and fails the rest; with ``read``, only a case's first
    ``read`` trials can be graded."""
    calls: Counter[int] = Counter()
    counting = threading.Lock()

    def run(case: Mapping[str, Any]) -> Any:
        index = int(case["n"])
        with counting:
            calls[index] += 1
            call = calls[index]
        return _LOST if read is not None and call > read else call <= passes[index]

    run.__name__ = name
    return run


async def _compared(
    arms: Mapping[str, Callable[[Mapping[str, Any]], Any]], cases: int, graders: Sequence[Any] = (_passed,), **said: Any
) -> Result:
    bank = [{"id": f"c{index:03d}", "n": index} for index in range(cases)]
    return await Eval(bank, dict(arms), list(graders), **{"name": "yes no", "question": _QUESTION, **said}).run(
        store=":memory:"
    )


def _rows(result: Result) -> list[FamilyComparison]:
    (family,) = result.report.bundle.multiple_comparisons.families
    return [row for row in family.comparisons if row.name == family.primary]


async def test_a_margin_is_read_by_its_own_test_and_both_lines_name_that_figure() -> None:
    """Six runs a case, v2 passing one more on seven of nine: which way each case falls is strong evidence that v2 is
    better, while the test of the margin, a claim about the average gap, still allows it to be well behind. The advice
    reads the margin's test, and says so; the evidence line names the same figure beside the interval it is drawn at,
    so a reader never meets two figures with nothing to tell them apart."""
    arms = {"v1": _arm("v1", [1] * 9), "v2": _arm("v2", [2] * 7 + [1] * 2)}
    result = await _compared(arms, 9, k=6, question="Is v2 no worse than v1?", margin=0.05)
    (row,) = _rows(result)
    assert row.basis == "direction" and row.evidence_better is not None and row.evidence_better > 10
    assert row.interval is not None and row.bounded_interval is not None and row.advice == "keep"
    assert row.interval[0] > -0.05 > row.bounded_interval[0]
    advice, proof = str(result).splitlines()[:2]
    assert advice == "yes no: Advice: keep v1. v2 could be up to 28 points behind v1, past the 5 points you allow."
    assert (
        "The interval allows v2 to be as much as 1 point worse or 23 better. The margin is read by its own test, which "
        "allows v2 to be as much as 28 points worse. The evidence that v2 is better is strong (17)."
    ) in proof


async def test_an_arm_that_lost_too_many_trials_is_read_as_a_score_is_and_its_row_says_so() -> None:
    """The bet rests on a case being as likely to fall either way where the versions behave alike, which an arm averaging
    one trial a case beside a control averaging three is not. That arm alone is read by the bet a score is, chosen by how
    many trials ran and never by how they came out."""
    lots = [2, 1, 0] * 6
    arms = {"v1": _arm("v1", lots), "v2": _arm("v2", lots[::-1]), "v3": _arm("v3", lots, read=1)}
    result = await _compared(arms, 18, k=3)
    even, uneven = _rows(result)
    assert (even.basis, even.interval_basis) == ("direction", "direction")
    assert (uneven.basis, uneven.interval_basis) == ("bounded", "bounded")
    (family,) = result.report.bundle.multiple_comparisons.families
    assert even.interval_level is None
    assert family.interval_level == pytest.approx(1 - SIGNIFICANCE_ALPHA / 2)
    assert uneven.interval_level == pytest.approx(1 - SIGNIFICANCE_ALPHA)
    assert "1 of the arms has too different numbers of trials on some cases for that bet" in family.disclosure


async def test_a_trial_nobody_read_counts_against_a_call_on_a_reading_where_lower_is_better_too() -> None:
    """v2 raises on ten of sixteen cases, so whether it would have been flagged there is unknown, and neither version was
    flagged on the rest. Counted as flagged those ten alone would call v2 worse, and counted as clean they say nothing:
    a call needs both, so there is none, and no evidence either way. The same where v1 is the one that raised. Read as if
    higher were better, each side's evidence took the end that favoured it, and the interval ran backwards."""

    @measure(pass_fail=True, value_range=(0.0, 1.0), higher_is_better=False, merit_axis="quality")
    def flagged(case: Mapping[str, Any], answer: Any) -> bool:
        """Whether the answer was flagged."""
        return bool(answer)

    def clean(case: Mapping[str, Any]) -> bool:
        return False

    def raising(case: Mapping[str, Any]) -> bool:
        if int(case["n"]) < 10:
            raise ValueError("no answer")
        return False

    for arms in ({"v1": clean, "v2": raising}, {"v1": raising, "v2": clean}):
        (row,) = _rows(await _compared(arms, 16, [flagged], k=1, question="Is v2 flagged less often than v1?"))
        assert row.higher_is_better is False and row.basis == "direction" and row.unknown_passes is not None
        assert row.verdict == "not_separated"
        assert row.evidence_better is not None and row.evidence_better <= 1
        assert row.evidence_worse is not None and row.evidence_worse <= 1


async def test_a_check_and_a_score_in_one_comparison_are_each_read_by_their_own_bet() -> None:
    """A score has no "which way did it fall" alone to bet on: how far matters, so it keeps the bet that reads how far."""
    graders = [_passed, grader(_scored, range=(0.0, 1.0))]
    result = await _compared({"v1": _arm("v1", [0, 1] * 5), "v2": _arm("v2", [1] * 10)}, 10, graders, k=1)
    (family,) = result.report.bundle.multiple_comparisons.families
    assert {row.name: row.basis for row in family.comparisons if row.reading == "measure"} == {
        "_passed": "direction",
        "_scored": "bounded",
    }


async def test_a_row_with_no_interval_is_drawn_none_and_never_read_as_reaching_zero() -> None:
    """Eight cases that all go v2's way: decided, with nothing to draw an interval from. The program's row, the page's
    table and the bundle read back from its document each hold no interval beside the decision."""
    result = await _compared({"v1": _arm("v1", [0] * 8), "v2": _arm("v2", [1] * 8)}, 8, k=1)
    (row,) = result.contrasts()
    assert (row["outcome"], row["interval"], row["change"]) == ("improved", None, "+100 pts")
    table = next(b for b in result.report.blocks if isinstance(b, TableBlock) and b.name == "comparisons")
    assert "interval" not in {column.key for column in table.columns} or all(
        value["interval"] is None for value in table.values()
    )
    stored = AnalysisContextBundle.model_validate_json(result.report.bundle.model_dump_json())
    (family,) = stored.multiple_comparisons.families
    (kept,) = [one for one in family.comparisons if one.name == family.primary]
    assert (kept.verdict, kept.interval, kept.interval_basis, kept.not_separated_reason) == (
        "improved",
        None,
        None,
        None,
    )
    for said in (str(result), result.report.bundle.model_dump_json()):
        assert "reaches zero" not in said and "reaches either side of zero" not in said


async def test_a_yes_no_question_says_what_worse_needs_too_and_never_points_the_other_way() -> None:
    """Asked whether v2 is better, five cases that all go against it are strong evidence that it is worse, short of the
    20 either side is decided at. The line says that bar after the side v2 leans to, and says nothing of the evidence
    pointing the other way from the question, since the bet leans no way."""
    result = await _compared({"v1": _arm("v1", [1] * 20), "v2": _arm("v2", [0] * 5 + [1] * 15)}, 20, k=1)
    proof = str(result).splitlines()[1]
    assert "The evidence that v2 is worse is strong (11); proving it needs evidence of 20." in proof
    assert "the other way from the question" not in proof


def test_a_yes_no_reading_owes_nothing_for_the_looks_it_had() -> None:
    """The bet holds its level however often it is read, so no page takes a hedge from its looks; a score's test read
    five times with no plan does owe one, whatever else the page reads."""
    looks = Looks(planned=None, taken=5, tests=["t"])
    assert plan_unshown(looks, ["direction"]) is None
    assert plan_unshown(looks, ["direction", "t"]) == UnkeptPlan(None, 5, "sized", ("t",))
