"""The advice beside the proof: what to do on a comparison, read off the evidence its bet holds.

Fast guards on the bars and the rule (each fails if either moves), the first screens it opens with, where it is
stored and served, the ``undo`` input and its timing, and that the gate stays on the proof. The promise itself (a
candidate that is not better is advised at most one time in three, or ten) is certified at size by
``stats_certificate.py``'s ``advice.no-better.*`` claims; here it is held on the rule's own arithmetic.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping, Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any, Literal, cast

import pytest

from threetears.evals import Eval, Result, grader
from threetears.evals.analysis import campaign_report, create_campaign
from threetears.evals.analysis.report.blocks import DisclosureBlock
from threetears.evals.analysis.report.serialize_md import report_markdown
from threetears.evals.kernel.candidate_kind import QUICK_PATH_FILER
from threetears.evals.storage import InMemoryDocumentStore
from threetears.evals.analysis.bundle.comparisons import question_margin
from threetears.evals.analysis.campaigns import get_campaign
from threetears.evals.analysis.report.words import DECIDE_BY_PROOF_SENTENCE
from threetears.evals.analysis.stats import ADVICE_BARS, EVIDENCE_STEPS, advice_path
from threetears.evals.analysis.style import GLOSSARY, UNDO_LOWERING_IGNORED_SENTENCE

from packages.evals.tests import advice_nulls
from packages.evals.tests.style_support import absence_violations

_QUESTION = "Does v2 pass more often than v1?"

#: The held-out-1 on-ramp run's primary, per app (control, candidate) trials met of three, in the plan's order.
_ONRAMP = [
    (0, 3), (2, 3), (3, 3), (3, 3), (2, 3), (1, 2), (3, 3), (2, 1), (3, 3), (3, 3), (3, 3), (1, 2),
    (1, 2), (0, 1), (3, 3), (3, 3), (3, 3), (3, 3), (0, 3), (1, 3), (2, 3), (3, 2), (2, 2), (0, 3),
]  # fmt: skip


def test_the_bars_are_the_evidence_words_own_steps() -> None:
    """Moderate (3) where the switch is easy to undo, strong (10) where it is hard: never drifting from the words."""
    assert dict(ADVICE_BARS) == {"easy": 3.0, "hard": 10.0}
    assert (ADVICE_BARS["easy"], ADVICE_BARS["hard"]) == EVIDENCE_STEPS


def test_the_promise_is_said_where_the_advice_is_defined() -> None:
    assert GLOSSARY["advice"] == (
        "Switch while the candidate leads and the evidence for it is at least moderate, or strong for a switch that is hard "
        "to undo; else keep."
    )
    assert GLOSSARY["advice promise"] == (
        "However often anyone looks, the advice switches to a candidate that matches the control (with a margin, one "
        "worse by more) at most one time in three (one in ten)."
    )


def test_all_wins_switch_once_the_evidence_reaches_each_bar() -> None:
    """Eight wins of eight: moderate evidence from the third case, strong from the fifth."""
    assert advice_path([0] * 8, [1] * 8, value_range=(0, 1), bar=3) == [False, False] + [True] * 6
    assert advice_path([0] * 8, [1] * 8, value_range=(0, 1), bar=10) == [False] * 4 + [True] * 4


def test_the_advice_stands_once_reached_and_withdraws_when_the_arm_is_no_longer_ahead() -> None:
    """Read off the path, as a decision is: six wins reach the bar; ten losses after them bring the arm level at twelve
    cases, and the advice withdraws there."""
    control, candidate = [0] * 6 + [1] * 10, [1] * 6 + [0] * 10
    said = advice_path(control, candidate, value_range=(0, 1), bar=3)
    assert said == [False, False] + [True] * 9 + [False] * 5


def test_a_margin_reads_the_evidence_of_no_worse_than_it() -> None:
    """Forty agreeing cases are evidence the arm is no worse than five points below the control, from the 32nd case;
    against zero they are no evidence it is better."""
    same = [1] * 20 + [0] * 20
    with_margin = advice_path(same, same, value_range=(0, 1), bar=3, margin=0.05)
    assert with_margin is not None and with_margin.index(True) == 31 and with_margin[-1]
    assert advice_path(same, same, value_range=(0, 1), bar=3) == [False] * 40


def test_the_on_ramp_result_reads_switch_at_either_bar() -> None:
    control = [Fraction(a, 3) for a, _ in _ONRAMP]
    candidate = [Fraction(b, 3) for _, b in _ONRAMP]
    for bar in ADVICE_BARS.values():
        path = advice_path(control, candidate, value_range=(0, 1), bar=bar)
        assert path is not None and path[-1], bar


def test_an_arm_eight_cases_ahead_on_moderate_evidence_reads_switch_only_where_easy_to_undo() -> None:
    """The +0.3 sample at eight cases (v1 met 8 of 24 trials, v2 15): its evidence reached 3.5, below strong."""
    control = [Fraction(x, 3) for x in (0, 1, 1, 0, 2, 1, 2, 1)]
    candidate = [Fraction(x, 3) for x in (3, 3, 2, 1, 2, 1, 1, 2)]
    easy = advice_path(control, candidate, value_range=(0, 1), bar=ADVICE_BARS["easy"])
    hard = advice_path(control, candidate, value_range=(0, 1), bar=ADVICE_BARS["hard"])
    assert easy == [False] * 3 + [True] * 5
    assert hard == [False] * 8


@pytest.mark.parametrize(("bar", "margin"), [(1.0, 0.0), (0.5, 0.0), (3.0, -0.1)])
def test_an_unusable_bar_or_margin_is_refused(bar: float, margin: float) -> None:
    with pytest.raises(ValueError):
        advice_path([0, 1], [1, 1], value_range=(0, 1), bar=bar, margin=margin)


def test_a_small_seeded_null_reads_as_the_certificate_counted_it() -> None:
    """A smoke of the certification's claims, 60 not-better comparisons a family read after every case: the counts the
    real path gave on these seeds, so a change to the rule, the bars or the families' draws turns this red on
    the build that makes it. (Sixty is too few to hold the promise's bound; the certification counts 4,000.)"""
    counted = {family: advice_nulls.count(family, range(60)) for family in advice_nulls.FAMILIES}
    assert {family: (totals["ever3"], totals["ever10"]) for family, totals in counted.items()} == _SMOKE


#: The smoke's counts (ever advised at 3, at 10) by family, as advice_nulls.count gave them on seeds 0-59.
_SMOKE = {"passfail": (14, 1), "onramp": (9, 1), "swing": (10, 2), "skewed": (18, 4)}


# --- the first screen ---------------------------------------------------------------------------------------------


def _eval(control: Sequence[int], candidate: Sequence[int], name: str, **declared: Any) -> Eval:
    cases = [{"id": f"c{index:02d}", "a": a, "b": b} for index, (a, b) in enumerate(zip(control, candidate))]

    def v1(case: dict[str, Any]) -> int:
        return int(case["a"])

    def v2(case: dict[str, Any]) -> int:
        return int(case["b"])

    def passed(case: dict[str, Any], out: int) -> bool:
        return out == 1

    return Eval(cases, {"v1": v1, "v2": v2}, passed, k=1, name=name, **declared)


_HALF = [0, 1, 0, 1, 0, 1, 0, 1, 1, 0]


def test_all_wins_opens_on_switch_and_its_proof_below_it() -> None:
    result = asyncio.run(_eval([0] * 8, [1] * 8, "all-wins", question=_QUESTION).run(store=":memory:"))
    first, second = result.render().splitlines()[:2]
    # Every case moved alike, so no interval says how far behind it could be, and the line claims none.
    assert first == "all-wins: Advice: switch to v2. At worst it is 13 points ahead of v1."
    assert second.startswith(
        "all-wins: Passed score: v2 shown better than v1, decided at 6 cases when the evidence reached"
    )
    assert [row["advice"] for row in result.contrasts()] == ["switch"]


def test_moderate_evidence_switches_where_easy_and_keeps_where_hard_to_undo() -> None:
    ahead = [1, 1, 1, 1, 1, 1, 0, 1, 1, 1]
    easy = asyncio.run(_eval(_HALF, ahead, "moderate", question=_QUESTION).run(store=":memory:"))
    hard = asyncio.run(_eval(_HALF, ahead, "moderate-hard", question=_QUESTION, undo="hard").run(store=":memory:"))
    assert easy.render().splitlines()[0] == (
        "moderate: Advice: switch to v2, though the gap could still be luck. At worst it is 18 points behind v1."
    )
    assert hard.render().splitlines()[0] == (
        "moderate-hard: Advice: keep v1. v2 is ahead, but a switch that is hard to undo needs evidence of 10 and this "
        "is moderate (5.7)."
    )
    # The proof line says its proof is pending, and what proving it needs.
    proof = easy.render().splitlines()[1]
    assert "v2 ahead of v1, but that could be chance; proof pending." in proof
    assert "The evidence that v2 is better is moderate (5.7); proving it needs evidence of 20." in proof


def test_a_level_arm_keeps_the_control_and_never_says_there_is_not_enough_to_say() -> None:
    """Each arm passes 5 of 10 cases: the advice keeps the control and says its action alone, since where v2 stands is
    the tie, true but obvious; the proof under it leads on no tied reading, so it says plainly that nothing tells the
    arms apart (owner, 2026-12-10), in the words their row carries, with the one count both passed and how far apart they
    may still be."""
    level = [1, 0, 0, 1, 0, 1, 1, 0, 1, 0]
    result = asyncio.run(_eval(_HALF, level, "level", question=_QUESTION).run(store=":memory:"))
    first, second = result.render().splitlines()[:2]
    assert first == "level: Advice: keep v1."
    assert second == (
        "level: No clear difference between v2 and v1 on any reading the question asks. Passed score was met on 5 of "
        "10 trials for each. The likely range allows v2 to be as much as 86 points worse or 44 better."
    )
    assert "not enough" not in result.render()


def test_a_tied_first_grader_still_gives_the_advice_while_the_lead_moves_on() -> None:
    """The advice reads the reading fixed in advance, the first grader listed, whatever the lead passes over: every arm
    ties on it, so the advice keeps v1, its action alone, while the lead moves on to the later grader v2 wins on every
    case. Moving the advice there after seeing the tie would pick its reading off the data, which its promise (switch
    at most one time in three on an arm that is not better) rules out."""
    cases = [{"id": f"c{index:02d}", "a": index % 2} for index in range(20)]

    def v1(case: dict[str, Any]) -> dict[str, int]:
        return {"first": int(case["a"]), "right": 0}

    def v2(case: dict[str, Any]) -> dict[str, int]:
        return {"first": int(case["a"]), "right": 1}

    def passed(case: dict[str, Any], out: dict[str, int]) -> bool:
        return out["first"] == 1

    def right(case: dict[str, Any], out: dict[str, int]) -> bool:
        return out["right"] == 1

    result = asyncio.run(
        Eval(cases, {"v1": v1, "v2": v2}, [passed, right], k=1, name="fixed", question=_QUESTION).run(store=":memory:")
    )
    first, second = result.render().splitlines()[:2]

    assert first == "fixed: Advice: keep v1."
    assert second.startswith(
        "fixed: Right score: v2 reads higher than v1, a lead (luck alone would do this under 0.1% of the time); the "
        "question is decided on Passed score."
    )
    assert [row["advice"] for row in result.contrasts("right")] == [None], "the later grader is never advised on"


def test_a_gate_reads_its_advice_against_its_margin_and_says_the_one_caveat() -> None:
    same = [1] * 20 + [0] * 20
    result = asyncio.run(
        _eval(same, same, "gate", question="Is v2 no worse than v1?", margin=0.05).run(store=":memory:")
    )
    first, second = result.render().splitlines()[:2]
    assert first == "gate: Advice: switch to v2. It could still be worse by more than the 5 points you accept."
    # The arms read alike on the measure the bet reads, and the margin settles nothing: a switch the bet advises is
    # no proof, so the line after the advice says there is no clear difference, never that one leads.
    assert second == (
        "gate: No clear difference between v2 and v1 on any reading the question asks. Passed score was met on 20 of "
        "40 trials for each. The likely range allows v2 to be as much as 12 points worse or 12 better."
    )


@pytest.mark.parametrize(
    ("scale", "accepted"),
    [
        ((1, 5), "0.20 you accept (5% of its 1 to 5 scale)"),
        ((0, 100), "5 you accept (5% of its 0 to 100 scale)"),
        ((0, 0.5), "0.025 you accept (5% of its 0 to 0.5 scale)"),
    ],
)
def test_a_margin_is_read_on_the_first_grader_s_own_scale(scale: tuple[float, float], accepted: str) -> None:
    """Forty cases alike on a score's two ends are the same evidence as forty alike on pass or fail: five points are 5%
    of whatever the first grader scores on. Read as 0.05 of the score's own unit, a 1 to 5 score was held to a
    twentieth of a point and kept, and a 0 to 0.5 one was allowed a tenth of its whole range (#1279)."""
    low, high = scale
    cases = [{"id": f"c{index:02d}", "score": high if index < 20 else low} for index in range(40)]

    def v1(case: dict[str, Any]) -> float:
        return float(case["score"])

    def v2(case: dict[str, Any]) -> float:
        return float(case["score"])

    def quality(case: Mapping[str, Any], out: Any) -> float:
        return float(out)

    result = asyncio.run(
        Eval(
            cases,
            {"v1": v1, "v2": v2},
            [grader(quality, range=scale)],
            k=1,
            name="graded",
            question="Is v2 no worse than v1?",
            margin=0.05,
        ).run(store=":memory:")
    )
    assert result.render().splitlines()[0] == (
        f"graded: Advice: switch to v2. It could still be worse by more than the {accepted}."
    )


def test_a_question_s_margin_is_its_share_of_the_reading_s_range() -> None:
    assert question_margin(5.0, (0.0, 1.0)) == 0.05
    assert question_margin(5.0, (1.0, 5.0)) == 0.2
    assert question_margin(7.0, (1.0, 5.0)) == 0.28, "the decimal, never a binary residue"
    assert question_margin(5.0, (0.0, 100.0)) == 5.0
    assert question_margin(5.0, (-1.0, 1.0)) == 0.1


def test_the_gate_stays_on_the_proof_whatever_the_advice_says() -> None:
    """Advised to switch, not proven: the gate reads the proof, undecided, never passed."""
    ahead = [1, 1, 1, 1, 1, 1, 0, 1, 1, 1]
    result = asyncio.run(_eval(_HALF, ahead, "gated", question=_QUESTION).run(store=":memory:"))
    assert [row["advice"] for row in result.contrasts()] == ["switch"]
    assert result.gate().outcome == "undecided"
    assert not result.gate().failed


def test_a_bar_raised_after_the_results_is_honoured_and_says_nothing() -> None:
    """A "hard" declared after the results can only make the advice say switch less often, so it is read: the moderate
    evidence that switched at 3 keeps at 10."""
    ahead = [1, 1, 1, 1, 1, 1, 0, 1, 1, 1]

    async def read() -> tuple[str, str, list[float | None]]:
        first = await _eval(_HALF, ahead, "raised", question=_QUESTION).run(store=":memory:")
        again = await first.against("v1", undo="hard")
        bars = [family.advice_bar for family in again.report.bundle.multiple_comparisons.families]
        return first.render(), again.render(), bars

    before, after, bars = asyncio.run(read())
    assert before.splitlines()[0] == (
        "raised: Advice: switch to v2, though the gap could still be luck. At worst it is 18 points behind v1."
    )
    assert after.splitlines()[0].startswith(
        "raised, against v1: Advice: keep v1. v2 is ahead, but a switch that is hard"
    )
    assert bars == [10.0]
    assert UNDO_LOWERING_IGNORED_SENTENCE not in after


def test_a_bar_lowered_after_the_results_is_ignored_and_the_print_and_the_page_say_so() -> None:
    """An "easy" declared after the results over an earlier "hard" would lower the bar once the evidence was seen: the
    "hard" stands, the advice reads 10, and the print and the family's disclosure, which the page states, say so."""
    ahead = [1, 1, 1, 1, 1, 1, 0, 1, 1, 1]

    async def read() -> tuple[str, str, float | None, str]:
        first = await _eval(_HALF, ahead, "lowered", question=_QUESTION, undo="hard").run(store=":memory:")
        again = await first.against("v1", undo="easy")
        (family,) = again.report.bundle.multiple_comparisons.families
        page = report_markdown(again.report)
        return first.render(), again.render(), family.advice_bar, page

    before, after, bar, page = asyncio.run(read())
    assert before.splitlines()[0].startswith("lowered: Advice: keep v1. v2 is ahead, but a switch that is hard")
    assert after.splitlines()[0].startswith(
        "lowered, against v1: Advice: keep v1. v2 is ahead, but a switch that is hard"
    )
    assert bar == 10.0
    assert UNDO_LOWERING_IGNORED_SENTENCE in after.splitlines()
    assert UNDO_LOWERING_IGNORED_SENTENCE in page


def test_an_easy_declared_after_results_that_declared_nothing_lowers_nothing_and_says_nothing() -> None:
    ahead = [1, 1, 1, 1, 1, 1, 0, 1, 1, 1]

    async def read() -> str:
        first = await _eval(_HALF, ahead, "plain", question=_QUESTION).run(store=":memory:")
        return (await first.against("v1", undo="easy")).render()

    after = asyncio.run(read())
    assert after.splitlines()[0] == (
        "plain, against v1: Advice: switch to v2, though the gap could still be luck. At worst it is 18 points behind v1."
    )
    assert UNDO_LOWERING_IGNORED_SENTENCE not in after


def _arms_eval(arms: dict[str, list[int]], name: str, **declared: Any) -> Eval:
    """An eval of several arms over ten cases, each arm passing a case where its list says 1; the first is the
    control."""
    cases = [{"id": f"c{index:02d}", **{arm: values[index] for arm, values in arms.items()}} for index in range(10)]

    def runner(arm: str) -> Any:
        def run(case: dict[str, Any]) -> int:
            return int(case[arm])

        run.__name__ = arm
        return run

    def passed(case: dict[str, Any], out: int) -> bool:
        return out == 1

    return Eval(cases, {arm: runner(arm) for arm in arms}, passed, k=1, name=name, **declared)


#: An arm ahead of the control on moderate evidence: advised switch alone, at 3; kept among three arms, at 9.
_AHEAD_SOME = [1, 1, 0, 1, 1, 1, 0, 1, 1, 1]

#: An arm level with the control.
_LEVEL = [1, 0, 0, 1, 0, 1, 1, 0, 1, 0]


@pytest.mark.parametrize(("undo", "bar"), [("easy", 9.0), ("hard", 30.0)])
def test_several_arms_raise_the_bar_by_their_count(undo: Literal["easy", "hard"], bar: float) -> None:
    """Three arms against one control: the bar is three times the switch's own, so the chance any arm that is not
    better is advised stays one in three (ten). v3, which alone is advised switch at 3, is kept at 9, and its evidence's
    word is graded against the arms too: 3.0 of the 9 it needs is weak."""
    arms = {"v1": _HALF, "v2": _LEVEL, "v3": _AHEAD_SOME, "v4": _LEVEL}
    result = asyncio.run(_arms_eval(arms, f"three-{undo}", question=_QUESTION, undo=undo).run(store=":memory:"))
    (family,) = result.report.bundle.multiple_comparisons.families
    assert family.advice_bar == bar
    assert sorted((row["contrast"], row["advice"]) for row in result.contrasts()) == [
        ("v2", "keep"),
        ("v3", "keep"),
        ("v4", "keep"),
    ]
    if undo == "easy":
        assert result.render().splitlines()[0] == (
            "three-easy: Advice: keep v1. v3 is ahead, but a switch needs evidence of 9 and this is weak (3.0)."
        )
        # What proves it is three times 20, the bar each arm's bet is decided at.
        assert "The evidence that v3 is better is weak (3.0); proving it needs evidence of 60." in result.render()
    alone = asyncio.run(_arms_eval({"v1": _HALF, "v3": _AHEAD_SOME}, "one", question=_QUESTION).run(store=":memory:"))
    assert [(row["contrast"], row["advice"]) for row in alone.contrasts()] == [("v3", "switch")]


def _unasked(better: int, *, scored: bool, undo: Literal["easy", "hard"] = "easy", asked_late: bool = False) -> Result:
    """v2 passes ``better`` of twenty cases more than v1, with no question asked, or one asked after the results: on two
    yes/no checks, the second of which every version passes, or on one score alone."""
    cases = [{"id": f"c{at:02d}", "n": at} for at in range(20)]

    def runner(name: str, below: int) -> Any:
        def run(case: dict[str, Any]) -> str:
            return "wrong" if case["n"] < below else "right"

        run.__name__ = name
        return run

    def right(case: Mapping[str, Any], out: Any) -> bool:
        return bool(out == "right")

    def answered(case: Mapping[str, Any], out: Any) -> bool:
        return bool(out)

    def mark(case: Mapping[str, Any], out: Any) -> float:
        return float(out == "right")

    graders = [grader(mark, range=(0.0, 1.0))] if scored else [right, answered]
    arms = {"v1": runner("v1", better), "v2": runner("v2", 0)}

    async def read() -> Result:
        first = await Eval(cases, arms, graders, k=1, name="unasked", undo=undo).run(store=":memory:")
        return await first.against("v1", question=_QUESTION, undo=undo) if asked_late else first

    return asyncio.run(read())


@pytest.mark.parametrize("asked_late", [False, True], ids=["no question", "a question asked late"])
@pytest.mark.parametrize("undo", ["easy", "hard"])
@pytest.mark.parametrize("better", [4, 5, 6])
@pytest.mark.parametrize("scored", [False, True], ids=["two checks", "a score"])
def test_with_no_question_the_word_for_the_evidence_and_the_advice_go_together(
    scored: bool, better: int, undo: Literal["easy", "hard"], asked_late: bool
) -> None:
    """The bar counts what the word counts: every comparison tested together, twice over on a score nothing leaned toward a
    side before its results. So the page never advises a switch on evidence it calls weak, nor, for one hard to undo, on
    less than strong, and never keeps the control beside evidence of that word."""
    said = _unasked(better, scored=scored, undo=undo, asked_late=asked_late).render()
    word = re.search(r"evidence that v2 is better is (\w+)", said)
    # A gap that is called holds more than strong evidence, and says so instead.
    grade = "strong" if "v2 shown better" in said else word and word[1]
    enough = {"easy": ("moderate", "strong"), "hard": ("strong",)}[undo]
    assert ("Advice: switch to v2" in said) == (grade in enough), said


def test_with_no_question_a_switch_says_the_bar_it_needs_over_every_comparison() -> None:
    """Two checks over one candidate are two comparisons, so 3 is asked of each: 6 of a switch, whose 5.7 is weak. A score
    stakes half on each side, so 6 is asked of one alone, and 20 where the switch is hard to undo."""
    first = _unasked(4, scored=False).render().splitlines()[0]
    assert first == "unasked: Advice: keep v1. v2 is ahead, but a switch needs evidence of 6 and this is weak (5.7)."
    hard = _unasked(5, scored=True, undo="hard").render().splitlines()[0]
    assert hard == (
        "unasked: Advice: keep v1. v2 is ahead, but a switch that is hard to undo needs evidence of 20 and this is moderate "
        "(13)."
    )


def _faded(control: list[int], arm: list[int], name: str, **declared: Any) -> Result:
    """A comparison read at its first eight cases, then continued to all of them in one store."""

    async def read() -> Result:
        store = InMemoryDocumentStore()
        await _eval(control[:8], arm[:8], name, **declared).run(store=store, scope="s")
        return await _eval(control, arm, name, **declared).run(store=store, scope="s")

    return asyncio.run(read())


def test_a_decision_of_better_leads_the_advice_after_its_evidence_fades() -> None:
    """Eight wins decide v2 better at six cases; of eight more it loses two, which leaves its evidence near nothing with
    v2 still ahead by a change every read allowed. The decision stands, so the advice switches with it, and the gate,
    which reads the decision, passes beside it."""
    result = _faded([0] * 14 + [1] * 2, [1] * 8 + [0] * 8, "fade", question=_QUESTION)
    (family,) = result.report.bundle.multiple_comparisons.families
    assert (family.comparisons[0].evidence_better or 0.0) < (family.advice_bar or 0.0)
    first, proof = result.render().splitlines()[:2]
    assert first == "fade: Advice: switch to v2. At worst it is 13 points ahead of v1."
    assert proof.startswith(
        "fade: Passed score: v2 shown better than v1, decided at 6 cases when the evidence reached 21."
    )
    assert [(row["advice"], row["outcome"]) for row in result.contrasts()] == [("switch", "improved")]
    assert result.gate().outcome == "passed"


@pytest.mark.parametrize(
    ("name", "early", "late", "asked", "proof"),
    [
        ("fade", (0, 1), 10, {"question": _QUESTION}, "v2 behind v1"),
        ("rise", (1, 0), 30, {"question": "Is v2 no worse than v1?", "margin": 0.05}, "v2 ahead of v1"),
    ],
)
def test_a_decision_the_later_cases_undo_is_withdrawn_and_the_control_kept(
    name: str, early: tuple[int, int], late: int, asked: dict[str, Any], proof: str
) -> None:
    """Eight cases one way decide v2 better, or worse, at six; the ones after them all go the other way, until the change
    over them all is one an earlier read ruled out. No one change holds then, so nothing is called: the advice keeps v1
    though v2's evidence is past the bar in one of the two, and the gate neither passes nor fails."""
    v1, v2 = early
    result = _faded([v1] * 8 + [v2] * late, [v2] * 8 + [v1] * late, name, **asked)
    first, said = result.render().splitlines()[:2]
    assert first == f"{name}: Advice: keep v1. The cases disagree: run it again as a new comparison."
    assert said.startswith(
        f"{name}: Passed score: {proof}, undecided (the cases disagree: the earlier ones and the later ones show different "
        "changes)."
    )
    assert [(row["advice"], row["outcome"]) for row in result.contrasts()] == [("keep", "not_separated")]
    assert result.gate().outcome == "undecided"


def test_with_several_arms_an_arm_the_proof_decided_better_is_advised_switch_whatever_its_evidence() -> None:
    """Three arms, hard to undo, so a switch needs evidence of 30 and the proof 60. v3 wins its first eight cases, which
    decides it (79), and loses one of the next four, which leaves its evidence under 30 with v3 still ahead. The
    decision leads the advice for every arm, so no row says keep beside an arm the proof decided better, and the gate,
    which passes, never contradicts it."""
    first, then = 8, 4
    arms = {
        "v1": [0] * first + [1, 1, 0, 0],
        "v2": [1] * (first + then),
        "v3": [1] * first + [0, 1, 0, 0],
        "v4": [1] * (first + then),
    }

    def runner(arm: str) -> Any:
        def run(case: dict[str, Any]) -> int:
            return int(case[arm])

        run.__name__ = arm
        return run

    def passed(case: dict[str, Any], out: int) -> bool:
        return out == 1

    async def read() -> Result:
        store = InMemoryDocumentStore()
        for upto in (first, first + then):
            cases = [{"id": f"c{n:02d}", **{arm: values[n] for arm, values in arms.items()}} for n in range(upto)]
            ev = Eval(
                cases,
                {arm: runner(arm) for arm in arms},
                passed,
                k=1,
                name="decided",
                question=_QUESTION,
                undo="hard",
            )
            result = await ev.run(store=store, scope="s")
        return result

    result = asyncio.run(read())
    (family,) = result.report.bundle.multiple_comparisons.families
    assert family.advice_bar == 30.0
    rows = sorted((row["contrast"], row["outcome"], row["advice"]) for row in result.contrasts())
    assert rows == [("v2", "improved", "switch"), ("v3", "improved", "switch"), ("v4", "improved", "switch")]
    # v3 is the one decided on the least evidence now, under the bar: the decision, not its evidence, switches it.
    least = min(comparison.evidence_better or 0.0 for comparison in family.comparisons if comparison.advice)
    assert 1 < least < 30
    assert result.gate().outcome == "passed"


def test_undo_is_stored_on_the_aspect_only_where_hard() -> None:
    ahead = [1, 1, 1, 1, 1, 1, 0, 1, 1, 1]

    def aspect(undo: Literal["easy", "hard"]) -> dict[str, Any]:
        result = asyncio.run(_eval(_HALF, ahead, f"stored-{undo}", question=_QUESTION, undo=undo).run(store=":memory:"))
        campaign = get_campaign(result.host.storage, result.campaign_id, result.scope_id)
        return campaign.aspects[0].model_dump(mode="json")

    easy, hard = aspect("easy"), aspect("hard")
    assert "undo" not in easy
    assert hard["undo"] == "hard"


def test_an_unknown_undo_is_refused() -> None:
    with pytest.raises(ValueError, match='undo= is "easy"'):
        _eval(_HALF, _HALF, "refused", question=_QUESTION, undo="maybe")


def test_a_comparison_continued_with_another_undo_is_a_new_comparison(tmp_path: Path) -> None:
    ahead = [1, 1, 1, 1, 1, 1, 0, 1, 1, 1]
    store = tmp_path / "evals.sqlite"

    async def twice() -> str:
        await _eval(_HALF, ahead, "continued", question=_QUESTION).run(store=store)
        again = await _eval(_HALF, ahead, "continued", question=_QUESTION, undo="hard").run(store=store)
        return again.render()

    assert "how hard the switch is to undo changed" in asyncio.run(twice())


def test_a_page_of_several_aspects_opens_each_aspect_s_sentence_on_its_advice() -> None:
    """Two evals' comparisons read as one campaign: each aspect's advice opens its own sentence, before its proof, at its
    own family's bar, so the same evidence switches where the switch is easy to undo and keeps where it is hard
    (#1280)."""
    ahead = [1, 1, 1, 1, 1, 1, 0, 1, 1, 1]

    async def compared() -> tuple[Result, Result]:
        store = InMemoryDocumentStore()
        easy = await _eval(_HALF, ahead, "support", question=_QUESTION).run(store=store)
        hard = await _eval(_HALF, ahead, "support", question=_QUESTION, undo="hard").run(store=store)
        return easy, hard

    easy, hard = asyncio.run(compared())
    aspects = [
        {
            "label": name,
            "template_id": aspect.template_id,
            "run_ids": aspect.run_ids,
            "design": aspect.design.model_dump(),
            **({"undo": aspect.undo} if aspect.undo is not None else {}),
        }
        for name, result in (("billing", easy), ("refunds", hard))
        for aspect in get_campaign(result.host.storage, result.campaign_id, result.scope_id).aspects
        if aspect.design is not None
    ]
    read = []
    for filed_by in (QUICK_PATH_FILER, "an operator"):
        campaign = create_campaign(
            easy.host.storage,
            {
                "name": "both",
                "subject_id": "both",
                "behavior": "both",
                "question": _QUESTION,
                "aspects": aspects,
                "arms": [
                    {
                        "label": arm,
                        "role": role,
                        "from_run_ids": [easy.arms[arm].run_id, hard.arms[arm].run_id],
                    }
                    for arm, role in (("v1", "control"), ("v2", "candidate"))
                ],
            },
            scope_id=easy.scope_id,
            created_by=filed_by,
            profile=easy.host.profile,
        )
        (lead,) = [
            block.text
            for block in campaign_report(easy.host, campaign.id, easy.scope_id).blocks
            if isinstance(block, DisclosureBlock) and block.source == "verdict"
        ]
        read.append(lead)
    advised, engine = read
    billing = advised.index(
        "Advice on billing: switch to v2, though the gap could still be luck. At worst it is 18 points behind v1. "
        "Passed score on billing: "
    )
    refunds = advised.index(
        "Advice on refunds: keep v1. v2 is ahead, but a switch that is hard to undo needs evidence of 10 and this is "
        "moderate (5.7). Passed score on refunds: "
    )
    assert 0 == billing < refunds
    assert "Advice" not in engine and DECIDE_BY_PROOF_SENTENCE not in engine, "an engine's lead is its proof"


def test_an_engine_campaign_gives_no_advice_and_says_what_to_read() -> None:
    """The same runs filed by an operator are an engine campaign, read once at a fixed count, which keeps no running
    evidence: its first line says to decide by the proof under it, never what is missing (#1282); its rows carry no
    advice."""
    cases = [_HALF * 2, [1, 1, 1, 1, 1, 1, 0, 1, 1, 1] * 2]

    async def engine() -> tuple[list[str], list[Any]]:
        quick = await _eval(*cast("tuple[list[int], list[int]]", cases), "engine", question=_QUESTION).run(
            store=":memory:"
        )
        filed = await quick.against("v1", created_by="an operator")
        opening = [block for block in filed.page.blocks if getattr(block, "source", None) == "verdict"]
        assert opening and absence_violations(opening) == [], "the page's first line states no absence"
        return filed.render().splitlines()[:2], [row["advice"] for row in filed.contrasts()]

    (first, proof), advice = asyncio.run(engine())
    assert first == f"engine, against v1: {DECIDE_BY_PROOF_SENTENCE}"
    assert first.endswith("Decide by what is proven: this comparison is tested at a set number of cases.")
    assert proof.startswith("engine, against v1: Passed score: v2 shown better than v1.")
    assert advice == [None]
