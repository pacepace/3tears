"""What a quick comparison's yes/no readings say beyond their first line, through ``Eval.run`` (owner ruling, 2026-12-24:
better or worse is said only when it is more than luck).

A yes/no reading is read by the bet on which way each case falls (``test_direction_bet.py`` holds the bet itself), and the
page's word, its advice and its decision read that one figure. Held here: a question's margin is still read by its own
test, and both lines that state it name that figure; an arm that lost too many trials for the bet is read as a score is;
a row whose gap the trials the setup lost could close waits for them, and says how to have them;
a row whose every case moved alike has no interval on any surface, and is never read as one that reaches zero; the
question's lean is no part of a yes/no row; and reading often costs such a reading nothing.
"""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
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

#: Why a row waits whose lost trials could close its gap.
_WAITS = "the trials the setup lost could close this gap; run it again under a new name to settle it"


def _passed(case: Mapping[str, Any], answer: Any) -> bool:
    if answer == _LOST:
        raise ValueError("nothing to grade")
    return bool(answer)


def _scored(case: Mapping[str, Any], answer: Any) -> float:
    return float(_passed(case, answer))


def _arm(
    name: str, passes: Sequence[int], *, read: int | None = None, lost: Collection[int] = ()
) -> Callable[[Mapping[str, Any]], Any]:
    """A runner that passes case ``n``'s first ``passes[n]`` trials and fails the rest; with ``read``, only a case's first
    ``read`` trials can be graded, and none of a case in ``lost``."""
    calls: Counter[int] = Counter()
    counting = threading.Lock()

    def run(case: Mapping[str, Any]) -> Any:
        index = int(case["n"])
        with counting:
            calls[index] += 1
            call = calls[index]
        return _LOST if index in lost or (read is not None and call > read) else call <= passes[index]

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
    many trials ran and never by how they came out. Its gap is too wide for the trials it lost to close, so it does not
    wait for them."""
    arms = {"v1": _arm("v1", [3] * 18), "v2": _arm("v2", [2, 1, 0] * 6), "v3": _arm("v3", [0] * 18, read=1)}
    result = await _compared(arms, 18, k=3)
    even, uneven = _rows(result)
    assert (even.basis, even.interval_basis) == ("direction", "direction")
    assert (uneven.basis, uneven.interval_basis) == ("bounded", "bounded")
    (family,) = result.report.bundle.multiple_comparisons.families
    assert even.interval_level is None
    assert family.interval_level == pytest.approx(1 - SIGNIFICANCE_ALPHA / 2)
    assert uneven.interval_level == pytest.approx(1 - SIGNIFICANCE_ALPHA)
    assert "1 of the arms has too different numbers of trials on some cases for that bet" in family.disclosure


async def test_a_lead_only_the_control_s_lost_trials_give_waits_for_them() -> None:
    """v2 passes the six cases v1 fails, and fails six more whose trial on v1 the setup lost: had v1 passed those, the two
    would be level. The row makes no call and advises no switch, says what it waits for and how to have it, and the page
    counts what each version lost."""
    arms = {"v1": _arm("v1", [0] * 6 + [1] * 34, lost=range(34, 40)), "v2": _arm("v2", [1] * 34 + [0] * 6)}
    result = await _compared(arms, 40, k=1)
    (row,) = _rows(result)
    assert row.basis == "direction" and row.sample is not None and len(row.sample[0]) == 34
    assert (row.verdict, row.held_back, row.advice) == ("not_separated", "lost", "keep")
    assert row.interval is None and row.decided_at_cases is None and row.not_separated_reason == _WAITS
    advice, proof = str(result).splitlines()[:2]
    assert advice == "yes no: Advice: keep v1. v2 is ahead, but the trials the setup lost could close that gap."
    assert f"v2 ahead of v1, proof pending ({_WAITS}). " in proof
    assert "v1's figures are over its graded trials: 6 of 40 were not graded." in proof
    assert "proving it needs" not in proof and "no interval is drawn" not in proof
    (board,) = [block for block in result.report.blocks if isinstance(block, TableBlock) and block.name == "scoreboard"]
    assert [line["lost"].value for line in board.rows] == [6, 0]
    assert result.exit_code() == 0


async def test_a_lead_the_lost_trials_could_not_close_stands() -> None:
    """Twenty cases all falling v2's way, one of them lost on each side: the gap is there whatever the two had been, and
    the page counts them all the same."""
    arms = {"v1": _arm("v1", [0] * 20, lost=[3]), "v2": _arm("v2", [1] * 20, lost=[11])}
    result = await _compared(arms, 20, k=1)
    (row,) = _rows(result)
    assert (row.verdict, row.held_back, row.advice) == ("improved", None, "switch")
    (board,) = [block for block in result.report.blocks if isinstance(block, TableBlock) and block.name == "scoreboard"]
    assert [line["lost"].value for line in board.rows] == [1, 1]


async def test_a_drop_the_arm_s_lost_trials_could_close_waits_where_lower_is_better_too() -> None:
    """v2 is flagged on the six cases v1 is not, and its trial on six more was lost, where v1 was flagged."""

    @measure(pass_fail=True, value_range=(0.0, 1.0), higher_is_better=False, merit_axis="quality")
    def flagged(case: Mapping[str, Any], answer: Any) -> bool:
        """Whether the answer was flagged."""
        return _passed(case, answer)

    arms = {"v1": _arm("v1", [0] * 6 + [1] * 34), "v2": _arm("v2", [1] * 40, lost=range(34, 40))}
    (row,) = _rows(await _compared(arms, 40, [flagged], k=1, question="Is v2 flagged less often than v1?"))
    assert row.higher_is_better is False and row.evidence_worse is not None and row.evidence_worse > 20
    assert (row.verdict, row.held_back, row.not_separated_reason) == ("not_separated", "lost", _WAITS)


async def test_a_margin_stands_on_a_row_that_waits_and_its_advice_says_what_could_change() -> None:
    """No worse than a margin is a claim of its own, which a campaign's lost trials do not hold back either. The advice it
    gives names the gap they could close, never how far ahead v2 is at worst."""
    arms = {"v1": _arm("v1", [0] * 6 + [1] * 34, lost=range(34, 40)), "v2": _arm("v2", [1] * 34 + [0] * 6)}
    result = await _compared(arms, 40, k=1, question="Is v2 no worse than v1?", margin=0.10)
    (row,) = _rows(result)
    assert (row.held_back, row.advice) == ("lost", "switch")
    assert str(result).splitlines()[0] == (
        "yes no: Advice: switch to v2. v2 is ahead, but the trials the setup lost could close that gap."
    )


async def test_an_arm_read_as_a_score_is_waits_for_its_lost_trials_too() -> None:
    """v3 lost two trials of every case's three, so the bet a score is read by reads it. All it kept passed where the
    control's failed, and what it lost could have failed too: that is no more a call for being read by another bet."""
    arms = {"v1": _arm("v1", [1] * 30), "v2": _arm("v2", [1] * 30), "v3": _arm("v3", [1] * 30, read=1)}
    _, short = _rows(await _compared(arms, 30, k=3))
    assert short.basis == "bounded" and short.evidence_better is not None and short.evidence_better > 40
    assert (short.verdict, short.held_back, short.advice) == ("not_separated", "lost", "keep")
    assert short.interval is None and short.not_separated_reason == _WAITS


async def test_trials_that_went_unread_are_never_said_to_be_lost() -> None:
    """Nothing here was lost: v2 raised on two cases, which it counts against, and that alone holds the row."""

    def raising(case: Mapping[str, Any]) -> bool:
        if int(case["n"]) >= 6:
            raise ValueError("no answer")
        return True

    (row,) = _rows(await _compared({"v1": _arm("v1", [0] * 6 + [1] * 2), "v2": raising}, 8, k=1))
    assert row.verdict == "not_separated" and row.held_back is None
    assert row.not_separated_reason == "2 of the arm's 8 trials went unread on it, enough to change this"


async def test_only_a_new_name_runs_a_lost_trial_again(tmp_path: Path) -> None:
    """Why a row that waits names a new name: continued, a comparison plays none of its recorded trials again, the ones
    the setup lost among them; under a new name it plays every one."""
    played: Counter[str] = Counter()

    def counted(name: str, answer: Callable[[Mapping[str, Any]], Any]) -> Callable[[Mapping[str, Any]], Any]:
        def run(case: Mapping[str, Any]) -> Any:
            played[name] += 1
            return answer(case)

        run.__name__ = name
        return run

    bank = [{"id": f"c{index:03d}", "n": index} for index in range(8)]
    arms = {
        "v1": counted("v1", lambda case: _LOST if case["n"] < 3 else False),
        "v2": counted("v2", lambda case: True),
    }
    store = str(tmp_path / "evals.sqlite")
    for name, plays in (("first", 8), ("first", 8), ("second", 16)):
        await Eval(bank, arms, [_passed], k=1, name=name, question=_QUESTION).run(store=store, scope="lost")
        assert played == {"v1": plays, "v2": plays}, name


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


@measure(pass_fail=True, value_range=(0.0, 1.0), higher_is_better=True, merit_axis="quality")
def _held(case: Mapping[str, Any], answer: Any) -> bool:
    """Whether the answer held."""
    return _passed(case, answer)


@measure(pass_fail=True, value_range=(0.0, 1.0), higher_is_better=False, merit_axis="quality")
def _broke(case: Mapping[str, Any], answer: Any) -> bool:
    """Whether the answer broke."""
    return not _passed(case, answer)


def _raising(name: str, passes: Sequence[int], *, at: Collection[int]) -> Callable[[Mapping[str, Any]], Any]:
    """:func:`_arm`, raising on the cases ``at``, so nobody reads its trials there."""
    answered = _arm(name, passes)

    def run(case: Mapping[str, Any]) -> Any:
        if int(case["n"]) in at:
            raise ValueError("no answer")
        return answered(case)

    run.__name__ = name
    return run


@pytest.mark.parametrize(
    ("arms", "said", "called"),
    [
        (lambda: (_arm("v1", [3] * 12 + [1] * 18), _arm("v2", [1] * 30)), {"k": 3}, "regressed"),
        (lambda: (_arm("v1", [0] * 9 + [1] * 21), _raising("v2", [1] * 30, at=(28, 29))), {"k": 1}, "not_separated"),
        (lambda: (_raising("v1", [0] * 9 + [1] * 21, at=(28, 29)), _arm("v2", [1] * 30)), {"k": 1}, "improved"),
        (
            lambda: (_arm("v1", [2] * 30), _arm("v2", [2] * 24 + [1] * 3 + [3] * 3)),
            {"k": 3, "margin": 0.1},
            "not_separated",
        ),
        (lambda: (_arm("v1", [0] * 5 + [1] * 25, lost=range(25, 30)), _arm("v2", [1] * 25 + [0] * 5)), {"k": 1}, None),
    ],
    ids=["a drop", "the arm's unread", "the control's unread", "a margin", "the control's lost"],
)
async def test_a_reading_where_lower_is_better_reads_as_its_mirror_does(
    arms: Callable[[], tuple[Any, Any]], said: Mapping[str, Any], called: str | None
) -> None:
    """The same answers, graded on whether each held and on whether each broke: one comparison, said both ways, so every
    figure is the other's, and each interval the other's turned round."""
    rows = []
    for graded in (_held, _broke):
        control, contrast = arms()
        rows.append(_rows(await _compared({"v1": control, "v2": contrast}, 30, [graded], **said))[0])
    up, down = rows
    assert (up.higher_is_better, down.higher_is_better) == (True, False) and up.basis == down.basis == "direction"
    assert called is None or up.verdict == called
    for name in ("verdict", "advice", "held_back", "not_separated_reason", "decided_at_cases"):
        assert getattr(up, name) == getattr(down, name), name
    for name in ("evidence_better", "evidence_worse", "p_raw", "equivalence_p_raw"):
        assert getattr(up, name) == pytest.approx(getattr(down, name)), name
    for name in ("interval", "bounded_interval"):
        drawn, mirrored = getattr(up, name), getattr(down, name)
        assert (drawn is None) == (mirrored is None), name
        if drawn is not None:
            assert drawn == pytest.approx((-mirrored[1], -mirrored[0])), name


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
