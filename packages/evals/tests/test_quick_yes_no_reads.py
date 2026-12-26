"""What a quick comparison's yes/no readings say beyond their first line, through ``Eval.run`` (owner ruling, 2026-12-24:
better or worse is said only when it is more than luck).

A yes/no reading is read by the bet on which way each case falls (``test_direction_bet.py`` holds the bet itself), and the
page's word, its advice and its decision read that one figure. Held here: a question's margin is still read by its own
test, and both lines that state it name that figure; an arm that lost too many trials for the bet is read as a score is;
a row the trials the setup lost leave open is held wherever it would be called or advised, and says how to have them;
a row has one luck and one range, those it is called by; the question's lean is no part of a yes/no row; and reading often
costs such a reading nothing.
"""

from __future__ import annotations

import asyncio
import re
import threading
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

import pytest
from pydantic import BaseModel, Field

from threetears.evals import Eval, Result, World, grader
from threetears.evals.analysis import (
    AnalysisContextBundle,
    CampaignReport,
    FamilyComparison,
    TableBlock,
    campaign_report,
    create_campaign,
)
from threetears.evals.analysis.bundle.trials import committed_order
from threetears.evals.analysis.campaign_readings import held_open
from threetears.evals.analysis.analyst.snapshot import analyst_input
from threetears.evals.analysis.caveats import UnkeptPlan, plan_of, plan_unshown
from threetears.evals.analysis.checks import Looks
from threetears.evals.analysis.errors import UnstatedFigure
from threetears.evals.analysis.report.figure_keys import resolve
from threetears.evals.analysis.report.aspect.contrasts import aspect_verdict
from threetears.evals.analysis.report.block_spec import block_look
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.parts.full_results import every_table, laid_out
from threetears.evals.analysis.report.keys.luck import ChangeLuck, comparison_change
from threetears.evals.analysis.report.luck_words import LUCK_WITHHELD, how_to_read_luck, quick_luck
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown, report_markdown
from threetears.evals.analysis.report_input import CaveatEntry
from threetears.evals.analysis.service import assemble_campaign_bundle
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA, direction_bet
from threetears.evals.analysis.style import as_sentence
from threetears.evals.kernel.candidate_kind import QUICK_PATH_FILER
from threetears.evals.kernel.seeded_draw import SeededDraw
from threetears.evals.providers import ProviderError
from threetears.evals.quick import measure
from threetears.evals.storage import InMemoryDocumentStore

from packages.evals.tests.campaign_moment_support import called_columns
from packages.evals.tests.null_newcomers import stored
from packages.evals.tests.off_loop import off_loop

_QUESTION = "Does v2 pass more often than v1?"

#: An answer no grader can read, so its trial is left out.
_LOST = "lost"

#: What a row held for its lost trials says of the ones no grader could read, and how it is settled, wherever its runs are
#: kept.
_AGAIN = "an answer its grader could not read counts as not graded; fix why, and run it again as a new comparison to settle it"

#: Why a row is held whose control lost six of forty trials and whose arm lost none.
_SIX = "6 of the control's 40 trials were not graded and none of the arm's, too uneven a loss to compare the two"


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
    arms: Mapping[str, Callable[[Mapping[str, Any]], Any]],
    cases: int,
    graders: Sequence[Any] = (_passed,),
    *,
    store: Any = ":memory:",
    **said: Any,
) -> Result:
    bank = [{"id": f"c{index:03d}", "n": index} for index in range(cases)]
    compared = Eval(bank, dict(arms), list(graders), **{"name": "yes no", "question": _QUESTION, **said})
    return await compared.run(store=store)


def _joined(results: Mapping[str, Result]) -> CampaignReport:
    """One page of several quick comparisons of ``v1`` and ``v2`` kept in one store, each an aspect of it under its name,
    with what each asked and when."""
    held = list(results.values())
    host, scope_id = held[0].host, held[0].scope_id
    arms = [
        {"label": arm, "role": role, "from_run_ids": [result.arms[arm].run_id for result in held]}
        for arm, role in (("v1", "control"), ("v2", "candidate"))
    ]
    adopted = [{"campaign_id": result.campaign_id, "label": name} for name, result in results.items()]
    campaign = create_campaign(
        host.storage,
        {"name": "both", "subject_id": "both", "behavior": "both", "arms": arms},
        aspects_from=adopted,
        scope_id=scope_id,
        created_by=QUICK_PATH_FILER,
        profile=host.profile,
    )
    return campaign_report(host, campaign.id, scope_id)


def _rows(result: Result) -> list[FamilyComparison]:
    (family,) = result.report.bundle.multiple_comparisons.families
    return [row for row in family.comparisons if row.name == family.primary]


#: Why a row is called nothing whose cases show one change early and another late, and what a comparison decided on that row
#: alone closes on.
_DISAGREE = "the cases disagree: the earlier ones and the later ones show different changes"
_RESTART = (
    "The earlier cases and the later ones show different changes, which adding more cannot settle: run it again as a new "
    "comparison."
)


async def _continued(
    first: tuple[int, int], then: tuple[int, int], tmp_path: Path, graded: Any = _passed, **said: Any
) -> tuple[Result, Result]:
    """A comparison of ``v1`` and ``v2`` read at its first cases and again with more added, on cases run once: how many of
    each batch v2 wins, then how many it loses, v1 the other way round."""
    won = [True] * first[0] + [False] * first[1] + [True] * then[0] + [False] * then[1]
    arms = {"v1": _arm("v1", [int(not one) for one in won]), "v2": _arm("v2", [int(one) for one in won])}
    bank = [{"id": f"c{index:03d}", "n": index} for index in range(len(won))]
    early, late = [
        await Eval(
            bank[:count],
            dict(arms),
            [graded],
            k=1,
            **{"name": "yes no", "question": _QUESTION, **said},
        ).run(store=str(tmp_path / f"{len(won)}.sqlite"), scope="continued")
        for count in (sum(first), len(won))
    ]
    return early, late


@pytest.mark.parametrize("graded", [_passed, grader(_scored, range=(0.0, 1.0))], ids=["yes/no", "a score"])
@pytest.mark.parametrize("wins", [True, False], ids=["wins first", "loses first"])
async def test_cases_that_disagree_are_called_neither_way(tmp_path: Path, wins: bool, graded: Any) -> None:
    """v2 wins its first ten cases, enough to call it better, and then loses forty; and the same the other way round. The
    earlier cases cannot be left to speak for all fifty, nor the later ones, so nothing is called, the control is kept, and
    the page says why in place of an interval no gap is left in."""
    early, late = await _continued((10, 0) if wins else (0, 10), (0, 40) if wins else (40, 0), tmp_path, graded)
    (called,), (row,) = _rows(early), _rows(late)
    assert called.verdict == ("improved" if wins else "regressed") and called.decided_at_cases is not None
    assert (row.verdict, row.held_back, row.advice) == ("not_separated", "disagree", "keep")
    assert row.interval is None and row.decided_at_cases is None and row.decided_evidence is None
    assert row.not_separated_reason == _DISAGREE
    advice, proof = str(late).splitlines()[:2]
    assert advice == "yes no: Advice: keep v1. The cases disagree: run it again as a new comparison."
    assert f"undecided ({_DISAGREE})" in proof
    assert "proving it needs" not in proof and "decided at" not in proof and "interval" not in proof
    assert late.exit_code() == 0
    # More cases of this comparison settle nothing, so no surface asks for them.
    (family,) = late.report.bundle.multiple_comparisons.families
    assert family.disclosure.endswith(_RESTART) and _RESTART in str(late)
    for said in (str(late), campaign_report_markdown(late.page)):
        assert "add cases" not in said.lower() and "as often as you like" not in said
    # No number of later cases undoes it either, so what plans a rerun of its pass rate is told so and sizes none.
    for reading in late.page.readings.readings:
        assert held_open(reading, late.report.bundle) == "disagree"
    assert late.page.readings.readings or graded is not _passed


@pytest.mark.parametrize("margin", [0.05, 0.3], ids=["past the margin", "inside it"])
async def test_cases_that_disagree_ask_for_a_new_comparison_on_a_question_with_a_margin_too(
    tmp_path: Path, margin: float
) -> None:
    """v2 wins its first twenty cases, then loses thirty of thirty-four. The page's table of what would settle it gives no
    number of cases, since none would, and a rerun's plan and a settle figure of the same row give none either."""
    said: dict[str, Any] = {"question": "Is v2 no worse than v1?", "margin": margin}
    _, late = await _continued((20, 0), (4, 30), tmp_path, **said)
    (row,) = _rows(late)
    assert (row.verdict, row.held_back, row.within_margin) == ("not_separated", "disagree", False)
    assert str(late).startswith("yes no: Advice: keep v1. The cases disagree: run it again as a new comparison.")
    (reading,) = late.page.readings.readings
    projection = reading.projection
    assert projection is not None and (projection.if_none.kind, projection.if_observed.kind) == ("disagree", "disagree")
    page = campaign_report_markdown(late.page)
    (settles,) = [line for line in page.splitlines() if "| a new comparison |" in line]
    assert settles.startswith("| v2 | a new comparison | a new comparison |") and _DISAGREE in settles
    assert 'A "new comparison" means' in page and _RESTART in page and "as often as you like" not in page
    held = analyst_input(off_loop(assemble_campaign_bundle, late.host, late.campaign_id, late.scope_id))
    ((aspect, read),) = [(aspect, read) for aspect in held.aspects for read in aspect.readings]
    with pytest.raises(UnstatedFigure, match="Run it again as a new comparison"):
        resolve(f"settle.margin.{aspect.id}.{read.arm}.cases_needed_80", held)
    unsettled = CaveatEntry(
        id=f"unsettled:{aspect.id}",
        kind="unsettled",
        reach="report",
        arms=[read.arm],
        readings=[f"{aspect.id}/passed"],
    )
    plan = plan_of(held, unsettled)
    assert plan is not None and (plan.unsized, plan.cases) == ("cases_disagree", None)


async def test_one_version_whose_cases_disagree_leaves_the_others_theirs_to_add(tmp_path: Path) -> None:
    """v2 wins its first ten cases and loses the forty after; v3 passes what v1 does. More cases may still tell v3 from v1,
    so the page asks for them, and says that v2 needs a comparison of its own."""
    won = [1] * 10 + [0] * 40
    arms = {
        "v1": _arm("v1", [1 - one for one in won]),
        "v2": _arm("v2", won),
        "v3": _arm("v3", [1 - one for one in won]),
    }
    bank = [{"id": f"c{index:03d}", "n": index} for index in range(50)]
    results = [
        await Eval(bank[:count], arms, [_passed], k=1, name="yes no", question=_QUESTION).run(
            store=str(tmp_path / "evals.sqlite"), scope="three"
        )
        for count in (10, 50)
    ]
    assert [row.held_back for row in _rows(results[-1])] == ["disagree", None]
    (family,) = results[-1].report.bundle.multiple_comparisons.families
    assert (
        "1 of the arms has cases that disagree, which adding more cannot settle: read it in a new comparison. "
        in family.disclosure
    )
    assert "as often as you like" in family.disclosure and _RESTART not in str(results[-1])


async def test_trials_nobody_read_that_could_make_the_cases_disagree_hold_a_call(tmp_path: Path) -> None:
    """v2 wins ten cases, enough to call it better, and raises on the twelve after, which v1 passes. Counted as fails, those
    twelve make the change over all the cases one the first ten ruled out, so the call waits for them; left out, they
    leave it standing."""
    arms = {
        "v1": _arm("v1", [0] * 10 + [1] * 12),
        "v2": _raising("v2", [1] * 22, at=range(10, 22)),
    }
    bank = [{"id": f"c{index:03d}", "n": index} for index in range(22)]
    early, late = [
        await Eval(bank[:count], arms, [_held], k=1, name="yes no", question=_QUESTION).run(
            store=str(tmp_path / "evals.sqlite"), scope="unread"
        )
        for count in (10, 22)
    ]
    assert _rows(early)[0].verdict == "improved"
    (row,) = _rows(late)
    assert row.unknown_passes is not None and row.unknown_passes.contrast == 12
    assert (row.verdict, row.held_back, row.advice) == ("not_separated", "unread", "keep")


async def test_a_comparison_with_a_case_still_to_run_reads_every_figure_over_the_same_cases(tmp_path: Path) -> None:
    """v2 wins its first ten cases and loses the twelve added after them, but the call for the fourth of the twelve is
    refused, so the bet reads the cases in their order up to that one and no further. The change, its evidence, its
    interval and its counts are read over those cases alone, and the row says how many wait. Read over every case both ran,
    the change would be a drop beside an interval of gains. Run again, the refused case is filled in and every case is
    read."""
    turned_away, landed = [True], asyncio.Event()
    beaten, answered = _arm("v2", [1] * 10 + [0] * 12), set[int]()

    async def refused_once(case: Mapping[str, Any]) -> Any:
        if case["n"] == 21 and turned_away[0]:
            # A refusal starts no further case, so it lands once every other case of its launch has.
            await landed.wait()
            raise ProviderError("openai", 401, "turned away")
        answered.add(case["n"])
        if answered >= set(range(10, 21)):
            landed.set()
        return beaten(case)

    refused_once.__name__ = "v2"
    arms = {"v1": _arm("v1", [0] * 10 + [1] * 12), "v2": refused_once}
    bank = [{"id": f"c{index:03d}", "n": index} for index in range(22)]

    async def read(count: int) -> Result:
        return await Eval(bank[:count], dict(arms), [_passed], k=1, name="yes no", question=_QUESTION).run(
            store=str(tmp_path / "evals.sqlite"), scope="refused"
        )

    await read(10)
    (row,) = _rows(await read(22))
    lost = row.control.n_cases - 10
    assert lost == 3, "the refused case is the fourth of those added, in the order the comparison plays them"
    bet = direction_bet([0] * 10 + [1] * lost, [1] * 10 + [0] * lost)
    assert (row.evidence_better, row.evidence_worse) == pytest.approx(bet.evidence)
    assert row.delta == pytest.approx((10 - lost) / (10 + lost)) and row.interval == pytest.approx(bet.interval(20.0))
    assert row.case_observations is not None and [len(side) for side in row.case_observations] == [10 + lost] * 2
    assert [side.n_left_waiting for side in (row.control, row.contrast)] == [11 - lost] * 2
    turned_away[0] = False
    finished = await read(22)
    (row,) = _rows(finished)
    assert row.control.n_cases == 22 and row.control.n_left_waiting == 0


async def test_a_call_stands_while_the_change_over_all_the_cases_is_one_every_read_allows(tmp_path: Path) -> None:
    """v2 wins its first eight cases, which calls it better at six. Six losses after them leave it 14 points ahead, inside
    what every read so far allows: the call stands, beside an interval that leaves zero out, and the page says where the
    change is over all the cases and not how the evidence for it has fallen since. A seventh loss puts the change outside
    it, and the cases disagree."""
    for losses, verdict in ((6, "improved"), (7, "not_separated")):
        _, late = await _continued((8, 0), (0, losses), tmp_path)
        (row,) = _rows(late)
        assert row.verdict == verdict
        if verdict == "not_separated":
            assert row.held_back == "disagree"
            continue
        assert row.evidence_better is not None and row.evidence_better < 1
        assert row.decided_at_cases == 6 and row.interval is not None and row.interval[0] > 0
        assert row.delta is not None and row.interval[0] <= row.delta <= row.interval[1]
        advice, proof = str(late).splitlines()[:2]
        assert advice == "yes no: Advice: switch to v2. At worst it is 13 points ahead of v1."
        assert "v2 shown better than v1, decided at 6 cases when the evidence reached 21. " in proof
        assert "Over 14 paired cases, v2 is 14 points ahead of v1. The likely range puts v2 between " in proof
        assert "Now," not in proof and "The evidence that" not in proof


async def test_a_decision_the_later_cases_bear_out_reads_as_one_read_once_does(tmp_path: Path) -> None:
    """The same twenty cases, read at eight and again, or once: one call, made at the same case, and one interval."""
    _, late = await _continued((8, 0), (10, 2), tmp_path)
    (row,) = _rows(late)
    assert (row.verdict, row.held_back, row.advice, row.decided_at_cases) == ("improved", None, "switch", 6)
    assert row.interval is not None and row.interval[0] > 0
    assert "Now," not in str(late) and "The evidence that" not in str(late).splitlines()[1]


async def test_a_margin_is_read_by_its_own_test_whose_figure_is_the_method_s() -> None:
    """Six runs a case, v2 passing one more on seven of nine: which way each case falls is strong evidence that v2 is
    better, while the test of the margin, a claim about the average gap, still allows it to be well behind. The advice
    reads the margin's test. The first lines give one worst case, the likely range's, so a reader never meets two there;
    how far the margin's own test reaches is the page's method."""
    arms = {"v1": _arm("v1", [1] * 9), "v2": _arm("v2", [2] * 7 + [1] * 2)}
    result = await _compared(arms, 9, k=6, question="Is v2 no worse than v1?", margin=0.05)
    (row,) = _rows(result)
    assert row.basis == "direction" and row.evidence_better is not None and row.evidence_better > 10
    assert row.interval is not None and row.bounded_interval is not None and row.advice == "keep"
    assert row.interval[0] < row.bounded_interval[0] < -0.05
    advice, proof = str(result).splitlines()[:2]
    assert advice == "yes no: Advice: keep v1. v2 could be worse by more than the 5 points you accept."
    assert (
        "The likely range allows v2 to be as much as 34 points worse or 49 better. The evidence that v2 is better is strong "
        "(17); proving it needs evidence of 20."
    ) in proof
    own = "The margin is read by its own test, which allows v2 to be as much as 28 points worse."
    before, methods = campaign_report_markdown(result.page).split("\n### Aspect methods\n")
    assert own in methods and "28 points" not in before and "28 points" not in str(result)


async def test_an_arm_that_lost_too_many_trials_is_read_as_a_score_is_and_its_row_says_so() -> None:
    """The bet rests on a case being as likely to fall either way where the versions behave alike, which an arm averaging
    one trial a case beside a control averaging three is not. That arm alone is read by the bet a score is, chosen by how
    many trials ran and never by how they came out. It fails every trial it has, so its evidence calls it worse; and
    losing two trials in three where the control lost none, it is held for them."""
    arms = {"v1": _arm("v1", [3] * 18), "v2": _arm("v2", [2, 1, 0] * 6), "v3": _arm("v3", [0] * 18, read=1)}
    result = await _compared(arms, 18, k=3)
    even, uneven = _rows(result)
    assert (even.basis, even.interval_basis) == ("direction", "direction")
    assert (uneven.basis, uneven.held_back, uneven.interval) == ("bounded", "lost", None)
    (family,) = result.report.bundle.multiple_comparisons.families
    assert even.interval_level is None
    assert family.interval_level == pytest.approx(1 - SIGNIFICANCE_ALPHA / 2)
    assert uneven.evidence_worse is not None and uneven.evidence_worse > 40
    assert "1 of the arms has too different numbers of trials on some cases for that bet" in family.disclosure


async def test_a_margin_advises_no_switch_its_lost_trials_could_take_past_it() -> None:
    """v1 is right on 59 of 60 cases and v2 on 43, whose 17 wrong answers the grader raises on, so every answer left of v2's
    is right. A question with a margin is no way round what they leave open: the control is kept, the version is never
    typed no worse, and the page says why. The same answers graded as wrong are a drop, shown."""
    asked: dict[str, Any] = {"question": "Is v2 no worse than v1?", "margin": 0.10}
    right = [1] * 43 + [0] * 17
    v1 = [0] + [1] * 59
    raising = await _compared({"v1": _arm("v1", v1), "v2": _arm("v2", right, lost=range(43, 60))}, 60, k=1, **asked)
    wrong = await _compared({"v1": _arm("v1", v1), "v2": _arm("v2", right)}, 60, k=1, **asked)
    ((row,), (shown,)) = _rows(raising), _rows(wrong)
    assert (row.advice, row.verdict, row.held_back) == ("keep", "not_separated", "lost") and not row.within_margin
    advice, proof = str(raising).splitlines()[:2]
    assert advice == (
        "yes no: Advice: keep v1. The trials that were not graded leave open whether v2 is within the 10 points you accept."
    )
    assert "17 of the arm's 60 trials were not graded and none of the control's" in proof
    assert (shown.advice, shown.verdict) == ("keep", "regressed")


@pytest.mark.parametrize(
    ("lost", "advice"),
    # v2 fails one of a hundred. Had it failed every lost trial too it would be 4 points behind, or 6.
    [(3, "switch"), (5, "keep")],
)
async def test_a_margin_s_switch_waits_only_for_trials_that_could_take_it_past(lost: int, advice: str) -> None:
    """What the lost trials of a question with a margin have to leave open is the margin. v2 trails a control that lost none,
    so its lost trials could never give the lead away, and the advice waits for them only where they could make it more than
    5 points behind."""
    arms = {
        "v1": _arm("v1", [1] * 100),
        "v2": _arm("v2", [1] * (99 - lost) + [0] * (1 + lost), lost=range(100 - lost, 100)),
    }
    result = await _compared(arms, 100, k=1, question="Is v2 no worse than v1?", margin=0.05)
    (row,) = _rows(result)
    assert (row.advice, row.held_back) == (advice, None if advice == "switch" else "lost")


_INSIDE = ("equivalent", False, "within_margin", True, "switch", False)
_DROP_INSIDE = ("regressed", True, "worse", True, "switch", False)
_OPEN = ("not_separated", False, "unclear", False, "keep", False)
_WORSE = ("regressed", False, "worse", False, "keep", True)


@pytest.mark.parametrize(
    ("v1", "v2", "lost", "margin", "reads", "says"),
    [
        ([1] * 100, [1] * 100, ((), ()), 0.05, _INSIDE, "v2 no more than 5 points worse than v1, the most you accept"),
        (
            [1] * 300,
            [0] * 9 + [1] * 291,
            ((), ()),
            0.05,
            _DROP_INSIDE,
            "v2 shown worse than v1, within the 5-point margin you accept",
        ),
        (
            [0] * 10 + [1] * 90,
            [1] * 88 + [0] * 12,
            ((), ()),
            0.10,
            _OPEN,
            "v2 behind v1, but that could be chance; proof pending",
        ),
        # Every answer of v2's that was graded is right, and the grader could not read the twelve that were not.
        ([1] * 60, [1] * 48 + [0] * 12, ((), range(48, 60)), 0.10, _OPEN, "12 of the arm's 60 trials were not graded"),
        # As many lost on each side, enough of them to take a drop that is shown past the margin.
        (
            [1] * 800,
            [0] * 48 + [1] * 752,
            (range(700, 744), range(300, 344)),
            0.11,
            _WORSE,
            "v2 shown worse than v1, decided at",
        ),
    ],
    ids=["every case alike", "a drop inside", "open", "one side lost its wrong answers", "both lost, past it"],
)
async def test_a_question_with_a_margin_is_one_reading_wherever_it_is_said(
    v1: list[int],
    v2: list[int],
    lost: tuple[Collection[int], Collection[int]],
    margin: float,
    reads: tuple[Any, ...],
    says: str,
) -> None:
    """Its verdict, its row on the page, its advice and its gate are read off the margin's one test, and never one of them
    off another: a page that says "no worse than the margin" beside a print that says undecided, or a switch advised by a
    build that fails, are two answers to one question."""
    arms = {"v1": _arm("v1", v1, lost=lost[0]), "v2": _arm("v2", v2, lost=lost[1])}
    result = await _compared(arms, len(v1), k=1, question="Is v2 no worse than v1?", margin=margin)
    ((row,), (on_page,)) = _rows(result), result.page.readings.readings
    failed = result.gate().failed
    assert (row.verdict, row.within_margin, on_page.reading, on_page.within_margin, row.advice, failed) == reads
    assert says in str(result) and result.exit_code() == (4 if failed else 0)
    assert (reads is _INSIDE) == ("v2 no worse than the margin." in campaign_report_markdown(result.page))
    assert "No margin is declared on these" not in campaign_report_markdown(result.page)


async def test_a_drop_shown_stays_shown_where_lost_trials_leave_only_its_margin_open() -> None:
    """v2 breaks 9 cases v1 gets right, and its 4 lost trials could only make that worse: too few to look uneven, enough to
    take it past a margin of 4.2 points. It is called worse and fails its build, as it does with no margin, and the control
    is kept. With none lost the same drop is inside the margin."""
    drop = [0] * 9 + [1] * 291
    read = []
    for lost, margin in ((range(296, 300), None), (range(296, 300), 0.042), (range(0), 0.042)):
        arms = {"v1": _arm("v1", [1] * 300), "v2": _arm("v2", drop, lost=lost)}
        result = await _compared(arms, 300, k=1, question="Is v2 no worse than v1?", margin=margin)
        (row,) = _rows(result)
        read.append((row.verdict, row.advice, row.within_margin, result.gate().failed))
    assert read == [
        ("regressed", "keep", False, True),
        ("regressed", "keep", False, True),
        ("regressed", "switch", True, False),
    ]


async def test_a_lead_only_the_control_s_lost_trials_give_waits_for_them() -> None:
    """v2 passes the six cases v1 fails, and fails six more whose trial on v1 the setup lost: had v1 passed those, the two
    would be level. The row makes no call and advises no switch, says what it waits for and how to have it, and the page
    counts what each version lost."""
    arms = {"v1": _arm("v1", [0] * 6 + [1] * 34, lost=range(34, 40)), "v2": _arm("v2", [1] * 34 + [0] * 6)}
    result = await _compared(arms, 40, k=1)
    (row,) = _rows(result)
    assert row.basis == "direction" and row.sample is not None and len(row.sample[0]) == 34
    assert (row.verdict, row.held_back, row.advice) == ("not_separated", "lost", "keep")
    assert row.interval is None and row.decided_at_cases is None and row.not_separated_reason == f"{_SIX}; {_AGAIN}"
    advice, proof = str(result).splitlines()[:2]
    assert advice == "yes no: Advice: keep v1. v2 is ahead, but the trials that were not graded leave that open."
    assert f"v2 ahead of v1, proof pending ({_SIX}; {_AGAIN}). " in proof
    assert _AGAIN in campaign_report_markdown(result.page) and "new name" not in campaign_report_markdown(result.page)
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
    assert (row.verdict, row.held_back) == ("not_separated", "lost")
    assert row.not_separated_reason == (
        "6 of the arm's 40 trials were not graded and none of the control's, too uneven a loss to compare the two; "
        f"{_AGAIN}"
    )


@pytest.mark.parametrize(
    ("v2_lost", "advice", "line"),
    [
        # Six of forty against one is no clearer than chance, and had all six passed v1 would lead by a case: v2's lead is
        # open, and its place within the margin is not. Its graded trials alone would put it a point ahead at worst.
        (
            [33],
            "switch",
            "switch to v2. The trials that were not graded could not take v2 past the 10 points you accept.",
        ),
        # Six against none is clearly more, and no figure read past them says how the two compare.
        (
            [],
            "keep",
            "keep v1. The trials that were not graded leave open whether v2 is within the 10 points you accept.",
        ),
    ],
    ids=["six against one", "six against none"],
)
async def test_a_margin_stands_on_a_lead_that_waits_where_no_lost_trial_could_pass_it(
    v2_lost: list[int], advice: str, line: str
) -> None:
    """No worse than a margin is a claim of its own. v2 is called better, and the control's lost trials could close that gap:
    its lead waits for them either way, and the margin's advice only where they leave the margin open too."""
    v2 = _arm("v2", [1] * 34 + [0] * 6, lost=v2_lost)
    arms = {"v1": _arm("v1", [0] * 6 + [1] * 34, lost=range(34, 40)), "v2": v2}
    result = await _compared(arms, 40, k=1, question="Is v2 no worse than v1?", margin=0.10)
    (row,) = _rows(result)
    assert (row.verdict, row.held_back, row.advice) == ("not_separated", "lost", advice)
    assert str(result).splitlines()[0] == f"yes no: Advice: {line}"


async def test_an_arm_read_as_a_score_is_waits_for_its_lost_trials_too() -> None:
    """v3 lost two trials of every case's three, so the bet a score is read by reads it. All it kept passed where the
    control's failed, and what it lost could have failed too: that is no more a call for being read by another bet. Its row
    counts them, and the page says a stricter bar reads it, promising no figure the row does not print."""
    arms = {"v1": _arm("v1", [1] * 30), "v2": _arm("v2", [1] * 30), "v3": _arm("v3", [1] * 30, read=1)}
    result = await _compared(arms, 30, k=3)
    _, short = _rows(result)
    assert short.basis == "bounded" and short.evidence_better is not None and short.evidence_better > 40
    assert (short.verdict, short.held_back, short.advice) == ("not_separated", "lost", "keep")
    assert short.interval is None and short.not_separated_reason == (
        "60 of the arm's 90 trials were not graded and none of the control's, too uneven a loss to compare the two; "
        f"{_AGAIN}"
    )
    (family,) = result.report.bundle.multiple_comparisons.families
    assert "a stricter one that holds there reads it. " in family.disclosure and "says its own" not in family.disclosure


async def test_trials_that_went_unread_are_never_said_to_be_lost() -> None:
    """Nothing here was lost: v2 raised on two cases, which it counts against, and that alone holds the row."""

    def raising(case: Mapping[str, Any]) -> bool:
        if int(case["n"]) >= 6:
            raise ValueError("no answer")
        return True

    (row,) = _rows(await _compared({"v1": _arm("v1", [0] * 6 + [1] * 2), "v2": raising}, 8, k=1))
    assert row.verdict == "not_separated" and row.held_back is None
    assert row.not_separated_reason == "2 of the arm's 8 trials went unread on it, enough to change this"


async def test_only_a_new_comparison_runs_a_lost_trial_again(tmp_path: Path) -> None:
    """Why a row that waits asks for a new comparison: continued, a comparison plays none of its recorded trials again, the ones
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


async def test_cases_that_all_move_alike_have_an_interval_beside_their_call() -> None:
    """Eight cases that all go v2's way: decided, and the interval every surface holds leaves zero out."""
    result = await _compared({"v1": _arm("v1", [0] * 8), "v2": _arm("v2", [1] * 8)}, 8, k=1)
    (row,) = result.contrasts()
    assert (row["outcome"], row["change"]) == ("improved", "+100 pts (+13 to +100 pts at 95%)")
    stored = AnalysisContextBundle.model_validate_json(result.report.bundle.model_dump_json())
    (family,) = stored.multiple_comparisons.families
    (kept,) = [one for one in family.comparisons if one.name == family.primary]
    assert kept.verdict == "improved" and kept.interval is not None and kept.interval[0] > 0 and kept.interval[1] == 1
    assert "none computed" not in report_markdown(result.report)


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


async def test_a_switch_the_evidence_has_fallen_back_from_says_when_it_was_reached(tmp_path: Path) -> None:
    """The advice stands once its evidence has reached the 3 a switch needs, as at three of these cases. The two after them
    leave it weak, and beside that figure the line says when it was reached, not how far behind v2 could be."""
    _, late = await _continued((4, 0), (0, 2), tmp_path)
    (row,) = _rows(late)
    assert (row.verdict, row.advice, row.advised_at_cases) == ("not_separated", "switch", 3)
    assert row.evidence_better is not None and row.evidence_better < 1
    assert str(late).splitlines()[0] == (
        "yes no: Advice: switch to v2, though the gap could still be luck. Its evidence reached the 3 a switch needs at 3 "
        "cases, and has fallen since."
    )


def _second(case: Mapping[str, Any], answer: Any) -> bool:
    return _passed(case, answer)


@pytest.mark.parametrize("graders", [(_passed,), (_passed, _second)], ids=["one check", "two checks"])
async def test_a_switch_waits_for_the_lost_trials_its_evidence_leaves_out(graders: Sequence[Any]) -> None:
    """v2 passes five cases v1 fails, and fails the five whose trial on v1 was lost: had v1 passed those the two would be
    level. Nothing is called on one check, and on two each needs twice the evidence, a switch too, so on both only the
    advice could act on it. It waits either way."""
    arms = {"v1": _arm("v1", [0] * 5 + [1] * 20, lost=range(20, 25)), "v2": _arm("v2", [1] * 20 + [0] * 5)}
    result = await _compared(arms, 25, graders, k=1, question=None)
    (family,) = result.report.bundle.multiple_comparisons.families
    advised = [row for row in family.comparisons if row.advice is not None]
    assert [(row.name, row.advice, row.held_back) for row in advised] == [("_passed", "keep", "lost")]
    assert str(result).startswith("yes no: Advice: keep v1. v2 is ahead, but the trials that were not graded")


async def test_a_switch_reached_early_waits_for_the_trials_lost_since(tmp_path: Path) -> None:
    """v2 wins four cases, loses six and wins eight more, so its evidence reached the 3 a switch needs and has fallen under
    1; and v1 lost its trial on the last six. The advice stands on what was reached, so it waits on those trials all the
    same, and never says switch beside how far behind v2 could be."""
    won = [1] * 4 + [0] * 6 + [1] * 8 + [1] * 6
    arms = {"v1": _arm("v1", [1 - one for one in won], lost=range(18, 24)), "v2": _arm("v2", won)}
    bank = [{"id": f"c{index:03d}", "n": index} for index in range(24)]
    early, result = [
        await Eval(bank[:count], arms, [_passed], k=1, name="yes no", question=_QUESTION).run(
            store=str(tmp_path / "evals.sqlite"), scope="lost"
        )
        for count in (4, 24)
    ]
    assert _rows(early)[0].advice == "switch"
    (row,) = _rows(result)
    assert row.evidence_better is not None and row.evidence_better < 1
    assert (row.verdict, row.advice, row.held_back, row.advised_at_cases) == ("not_separated", "keep", "lost", None)
    advice, proof = str(result).splitlines()[:2]
    assert advice == "yes no: Advice: keep v1. v2 is ahead, but the trials that were not graded leave that open."
    assert "fix why, and run it again as a new comparison to settle it" in proof


@pytest.mark.parametrize(
    ("v1", "v2", "verdict", "said"),
    [
        # v2 is called better, and lost the four it would have failed.
        (
            ([0] * 6 + [1] * 34, ()),
            ([1] * 40, range(36, 40)),
            "improved",
            "4 of v2's 40 trials were not graded, and none of v1's. If they failed, v2 passes 90%, not 100%.",
        ),
        (
            ([0] * 12 + [1] * 28, [0]),
            ([1] * 40, range(36, 40)),
            "improved",
            "4 of v2's 40 trials were not graded, and 1 of v1's. If they failed, v2 passes 90%, not 100%.",
        ),
        # v2 is called worse, so it is v1 the losses favour.
        (
            ([1] * 40, range(36, 40)),
            ([0] * 14 + [1] * 26, ()),
            "regressed",
            "4 of v1's 40 trials were not graded, and none of v2's. If they failed, v1 passes 90%, not 100%.",
        ),
        # The version called better lost no more than the other, or fewer.
        (([0] * 12 + [1] * 28, [30]), ([1] * 40, [31]), "improved", None),
        (([0] * 12 + [1] * 28, [30, 32]), ([1] * 40, [31]), "improved", None),
        # Nothing is called, and nothing advised.
        (([0] * 2 + [1] * 38, ()), ([1] * 38 + [0] * 2, [39]), "not_separated", None),
    ],
    ids=["better", "one lost there too", "worse", "alike", "the other lost more", "no call"],
)
async def test_a_call_says_what_the_version_it_favours_would_pass_had_its_lost_trials_failed(
    v1: tuple[list[int], Collection[int]], v2: tuple[list[int], Collection[int]], verdict: str, said: str | None
) -> None:
    """A grader that raises on a malformed answer leaves out answers that were wrong. Too few to hold the row, they still
    flatter the version that gave them, so the print and the page say by how much, and no call moves for it."""
    arms = {"v1": _arm("v1", v1[0], lost=v1[1]), "v2": _arm("v2", v2[0], lost=v2[1])}
    result = await _compared(arms, 40, k=1)
    (row,) = _rows(result)
    assert (row.verdict, row.held_back) == (verdict, None)
    for form in (str(result), campaign_report_markdown(result.page)):
        assert "If they failed, " not in form if said is None else said in form


async def test_malformed_answers_do_not_make_an_arm_the_better_one() -> None:
    """Forty cases run once: v1 gets 26 right, and v2 28 with twelve answers so malformed its grader raises. Left out, they
    make v2 perfect on what is left. v2 lost twelve trials to none, so nothing is called and the control is kept."""
    arms = {
        "v1": _arm("v1", [1] * 20 + [0] * 8 + [1] * 6 + [0] * 6),
        "v2": _arm("v2", [1] * 40, lost=range(28, 40)),
    }
    result = await _compared(arms, 40, k=1)
    (row,) = _rows(result)
    assert row.evidence_better is not None and row.evidence_better > 20
    assert (row.verdict, row.held_back, row.advice) == ("not_separated", "lost", "keep")
    assert (
        "12 of the arm's 40 trials were not graded and none of the control's, too uneven a loss to compare the two; an "
        "answer its grader could not read counts as not graded"
    ) in str(row.not_separated_reason)


@pytest.mark.parametrize(
    ("margin", "within"), [(0.25, True), (0.09, False), (0.05, False)], ids=["inside", "nearly inside", "past"]
)
async def test_a_margin_question_s_drop_is_judged_by_the_margin_everywhere(margin: float, within: bool) -> None:
    """Sixty cases six times each, 360 of 360 against 346: v2 is shown worse, and by 4 points. Allowed 25, it is within the
    margin, and the advice, the page and the build all go by that while the page still says it is worse. Allowed 5, its own
    test leaves it up to 10, so the control is kept and the build fails. Allowed 9, that test holds evidence enough to advise
    a switch and too little to show the drop inside: the build fails, so the advice keeps the control there too."""
    arms = {"v1": _arm("v1", [6] * 60), "v2": _arm("v2", [5] * 14 + [6] * 46)}
    result = await _compared(arms, 60, k=6, question="Is v2 no worse than v1?", margin=margin)
    (row,) = _rows(result)
    assert (row.verdict, row.within_margin) == ("regressed", within)
    advice, proof = str(result).splitlines()[:2]
    if within:
        assert advice == "yes no: Advice: switch to v2. It is worse, but by less than the 25 points you accept."
        assert "v2 shown worse than v1, within the 25-point margin you accept, decided at " in proof
    else:
        accepted = f"the {100 * margin:.0f} points you accept"
        assert advice == f"yes no: Advice: keep v1. v2 could be worse by more than {accepted}."
        assert "v2 shown worse than v1, decided at " in proof and "within the margin" not in proof
    assert row.advice == ("switch" if within else "keep") and result.exit_code() == (0 if within else 4)
    # Its two columns headed "Called" say it alike.
    arm_by_arm, in_folds = called_columns(result.page, {"yes no": result.report})
    assert arm_by_arm == {"yes no": "shown worse, within the margin" if within else "shown worse"}
    assert {on: said.lower() for on, said in in_folds.items()} == arm_by_arm


def _held_too(case: Mapping[str, Any], answer: Any) -> bool:
    """A second check, which passes two wrong answers of every three, and a right one on every case but the last two."""
    return bool(case["n"] < 38 if answer else case["n"] % 3 != 0)


@pytest.mark.parametrize("margin", [None, 0.1], ids=["no margin", "a margin"])
@pytest.mark.parametrize("parted", ["no answer", "two checks"])
async def test_a_pass_rate_the_question_is_not_asked_of_is_a_lead(parted: str, margin: float | None) -> None:
    """A question asked of a check is not asked of a pass rate that is more than that check: v2 has no answer on 14 cases,
    which the check leaves unread and the pass rate counts as failed, or a pass takes a second check too, which some right
    answers fail. However rare the rate's drop is by luck, it is a number and no word on the page and to a writer, and the
    page says beside it what the question is decided on."""
    broke = _raising("v2", [1] * 40, at=range(14)) if parted == "no answer" else _arm("v2", [0] * 14 + [1] * 26)
    graders = (_passed,) if parted == "no answer" else (_passed, _held_too)
    arms = {"v1": _arm("v1", [1] * 40), "v2": broke}
    result = await _compared(arms, 40, graders, k=1, question="Is v2 no worse than v1?", margin=margin)
    (rate,) = [
        row for row in result.report.bundle.multiple_comparisons.families[0].comparisons if row.reading == "trial"
    ]
    assert rate.verdict == "not_separated" and rate.bet_luck is not None and rate.bet_luck < 0.001
    luck = comparison_change(result.report.bundle, rate)
    assert luck is not None and (luck.lead, luck.at_most, luck.said) == (True, True, "a lead")
    # Its range is the interval its bet leaves, at that interval's level, as a decided row's is.
    assert luck.range == rate.interval and luck.range_level == pytest.approx(0.95)

    page = campaign_report_markdown(result.page)
    against = "; unclear against the margin" if margin is not None else ""
    level = "65%" if parted == "no answer" else "60%"
    decides = "; the question is decided on Passed score"
    assert f"{level} · -35 pts (a lead, luck under 0.1%{against}{decides})" in page
    assert "| -35 pts | under 0.1% of the time | a lead | -61 to -9 pts |" in page
    assert (
        f"v2 reads lower than v1, a lead (luck alone would do this under 0.1% of the time){against}{decides}." in page
    )
    # The statistics' own row is the same lead, in the same words.
    assert f"| No call: a lead{decides} |" in page and "leaves open" not in page
    # What the question is asked of keeps its word, where it is called.
    shown = [line for line in page.splitlines() if line.startswith("| ") and "shown worse" in line]
    assert all(line.startswith("| Passed score |") for line in shown)
    assert bool(shown) == (parted == "two checks")

    held = analyst_input(off_loop(assemble_campaign_bundle, result.host, result.campaign_id, result.scope_id))
    (read,) = [one for one in held.contrasts if one.kind == "trial"]
    assert read.lead and read.luck == rate.bet_luck


async def test_a_lead_beside_a_quick_question_keeps_its_interval_s_level_and_out_of_what_luck_would_give() -> None:
    """With two versions compared every interval is at 97.5%, the lead's too. And the line on how many of the comparisons
    luck alone would give a luck a gap is shown at counts none that is given no such word."""
    broke = [0] * 14 + [1] * 26
    arms = {"v1": _arm("v1", [1] * 40), "v2": _arm("v2", broke), "v3": _arm("v3", broke)}
    result = await _compared(arms, 40, (_passed, _held_too), k=1, question="Is any version better than v1?")
    bundle = result.report.bundle
    (family,) = bundle.multiple_comparisons.families
    rates = [comparison_change(bundle, row) for row in family.comparisons if row.reading == "trial"]
    assert family.interval_level == pytest.approx(0.975) and len(rates) == 2
    assert [None if luck is None else luck.range_level for luck in rates] == [family.interval_level] * 2

    held = analyst_input(off_loop(assemble_campaign_bundle, result.host, result.campaign_id, result.scope_id))
    look = block_look(held, fact_arms(held))
    (table,) = [one for one in every_table(held, look, forms=PageForms.of(held)) if one.name == "contrasts"]
    laid = laid_out(table)
    assert (
        laid.said == "6 comparisons: 2 shown; 4 leads"
        and "fewer than 1 of these 2 to reach a luck of 5% or less. 2 did." in " ".join(laid.lead)
    )


@pytest.mark.parametrize(
    ("graded", "question"),
    [(_passed, "Does v2 pass more often than v1?"), (grader(_scored, range=(0.0, 1.0)), None)],
    ids=["yes/no", "a score"],
)
async def test_a_ceiling_that_rules_nothing_out_is_printed_as_no_figure(graded: Any, question: str | None) -> None:
    """Two versions that pass as often leave no evidence either way, so the most luck could do is all of it: "luck 100%"
    beside "no clear difference", or "almost always", would be said of a figure that measured nothing."""
    arms = {"v1": _arm("v1", [1, 0] * 10), "v2": _arm("v2", [1, 0] * 10)}
    result = await _compared(arms, 20, (graded,), k=1, question=question)
    ((row,),) = [family.comparisons for family in result.report.bundle.multiple_comparisons.families]
    assert row.verdict == "not_separated" and row.bet_luck == 1.0
    page = campaign_report_markdown(result.page)
    assert "| 0 pts | — | no clear difference between v2 and v1" in page
    # The pass rate's own row says it in the scorecard's words, with no bracket after them.
    assert ("50% · 0 pts (no clear difference) |" in page) == (question is not None)
    for figure in ("luck 100%", "100% of the time", "almost always"):
        assert figure not in page, figure
    held = analyst_input(off_loop(assemble_campaign_bundle, result.host, result.campaign_id, result.scope_id))
    (read,) = [one for one in held.contrasts if one.luck_at_most]
    assert read.luck == 1.0
    with pytest.raises(UnstatedFigure, match="rules nothing out"):
        resolve(f"contrast.{read.arm}.{read.measure}.luck", held)


async def test_a_margin_a_tie_could_still_be_past_says_so_and_the_method_how_far() -> None:
    """Thirty cases both versions pass: nothing to call, and the margin's own test still allows v2 to be further behind than
    the question does, which is why the control is kept."""
    arms = {"v1": _arm("v1", [1] * 30), "v2": _arm("v2", [1] * 30)}
    result = await _compared(arms, 30, k=1, question="Is v2 no worse than v1?", margin=0.05)
    assert str(result).splitlines()[0] == (
        "yes no: Advice: keep v1. v2 could be worse by more than the 5 points you accept."
    )
    methods = campaign_report_markdown(result.page).split("\n### Aspect methods\n")[1]
    assert "its own test, which allows v2 to be as much as 13 points worse." in methods


async def test_a_drop_the_later_cases_undid_is_no_drop_for_a_margin_either(tmp_path: Path) -> None:
    """Ten cases call v2 worse, and twenty more it wins or ties leave it behind on fewer than half of them: the cases
    disagree, so nothing says its drop is shown, on the print or on the page."""
    won = [0] * 10 + [1] * 7 + [1] * 13
    other = [1] * 10 + [0] * 7 + [1] * 13
    bank = [{"id": f"c{index:03d}", "n": index} for index in range(30)]
    arms = {"v1": _arm("v1", other), "v2": _arm("v2", won)}
    early, late = [
        await Eval(
            bank[:count], arms, [_passed], k=1, name="yes no", question="Is v2 no worse than v1?", margin=0.05
        ).run(store=str(tmp_path / "evals.sqlite"), scope="margin")
        for count in (10, 30)
    ]
    (called,), (row,) = _rows(early), _rows(late)
    assert called.verdict == "regressed" and early.exit_code() == 4
    assert (row.verdict, row.held_back, row.within_margin) == ("not_separated", "disagree", False)
    assert late.exit_code() == 0
    page = campaign_report_markdown(late.page)
    assert "whole interval" not in page and "is shown:" not in page


def _luck_of(result: Result) -> list[tuple[FamilyComparison, ChangeLuck | None]]:
    bundle = result.report.bundle
    return [(row, comparison_change(bundle, row)) for row in _rows(result)]


@pytest.mark.parametrize("graded", [_passed, grader(_scored, range=(0.0, 1.0))], ids=["yes/no", "a score"])
@pytest.mark.parametrize(("wins", "called"), [(10, True), (3, False)], ids=["called", "not called"])
async def test_a_row_s_luck_is_that_of_the_strongest_evidence_it_has_reached(
    tmp_path: Path, wins: int, called: bool, graded: Any
) -> None:
    """v2 wins its first cases and then loses some, so its evidence rises and fades. Its luck stays where the evidence was
    strongest, called or not, while the evidence printed beside it is what it holds now; and its range is the interval that
    leaves zero out exactly where it is called. No second figure reads the cases as if nobody had looked before."""
    early, late = await _continued((wins, 0), (0, wins // 2), tmp_path, graded, question=None)
    ((strongest, first),), ((row, luck),) = _luck_of_all(early), _luck_of_all(late)
    assert _evidence_now(row) < _evidence_now(strongest)
    assert first is not None and luck is not None
    assert luck.luck == first.luck == pytest.approx(1 / _evidence_now(strongest))
    assert (row.verdict == "improved") == called == (luck.luck <= SIGNIFICANCE_ALPHA)
    assert luck.range == row.interval and luck.range_level == pytest.approx(0.95)


@pytest.mark.parametrize("graded", [_passed, grader(_scored, range=(0.0, 1.0))], ids=["yes/no", "a score"])
@pytest.mark.parametrize("wins", [5, 6], ids=["level", "ahead"])
async def test_a_row_s_luck_is_read_on_the_side_its_change_points_to(tmp_path: Path, wins: int, graded: Any) -> None:
    """v2 loses its first five cases and then wins as many or one more. The strongest evidence the row ever held was that v2
    is worse, which is no reason to say that v2 is ahead by more than luck: its luck counts the evidence for the way it now
    points, and a row that points no way has none."""
    early, late = await _continued((0, 5), (wins, 0), tmp_path, graded, question=None)
    ((worse, before),), ((row, luck),) = _luck_of_all(early), _luck_of_all(late)
    assert before is not None and before.luck == pytest.approx(1 / _evidence_now(worse)) and before.luck < 0.15
    assert row.delta == pytest.approx((wins - 5) / (wins + 5)) and row.held_back is None
    assert luck is not None and luck.luck == 1.0
    assert "likely better" not in campaign_report_markdown(late.page).replace(how_to_read_luck(None), "")


async def test_a_called_row_s_page_says_its_luck_once(tmp_path: Path) -> None:
    """The luck a call stands on is the one luck every surface gives: none reads the same cases once more, as if nobody had
    looked before."""
    _, late = await _continued((8, 0), (0, 6), tmp_path)
    for page in (campaign_report_markdown(late.page), report_markdown(late.report)):
        assert "shown better" in page
        assert "no clear difference" not in page and "79%" not in page and "Interval it is called on" not in page


async def test_a_difference_on_every_case_prints_the_luck_of_all_of_them() -> None:
    """One of two candidates loses all thirty cases. It was called at a handful of them, and every case since made luck less
    likely, so the page prints that luck beside "shown worse", never the one its call began at."""
    arms = {"v1": _arm("v1", [1] * 30), "v2": _arm("v2", [0] * 30), "v3": _arm("v3", [1] * 30)}
    result = await _compared(arms, 30, k=1)
    row, luck = _luck_of(result)[0]
    assert row.decided_at_cases is not None and row.decided_at_cases < 30
    assert luck is not None and luck.luck < 0.001
    assert "| under 0.1% of the time | shown worse" in campaign_report_markdown(result.page)


@pytest.mark.parametrize("graded", [_passed, grader(_scored, range=(0.0, 1.0))], ids=["yes/no", "a score"])
@pytest.mark.parametrize("arms", [1, 3])
async def test_a_row_has_one_luck_and_it_is_five_in_a_hundred_or_less_exactly_where_it_is_called(
    arms: int, graded: Any
) -> None:
    """However the cases fall, a row's luck, its range and its call say one thing: called, its luck is 5% or less and its
    range leaves zero out; not called, its luck is over 5% and its range holds zero. It is never more than the evidence printed
    beside it comes to, over every arm it is read with: that evidence may have been stronger, and never was weaker."""
    draws = SeededDraw(f"one luck, {arms}")
    called = 0
    for wins in (0.1, 0.3, 0.6, 1.0):
        falls = [[int(draws.below(100) < 100 * wins) for _ in range(30)] for _ in range(arms)]
        compared = {"v1": _arm("v1", [0] * 30), **{f"v{n + 2}": _arm(f"v{n + 2}", one) for n, one in enumerate(falls)}}
        result = await _compared(compared, 30, [graded], k=1, question=None)
        for row, luck in _luck_of_all(result):
            assert luck is not None and luck.range == row.interval and row.interval is not None
            decided = row.verdict in ("improved", "regressed")
            called += decided
            assert (luck.luck <= SIGNIFICANCE_ALPHA) == decided == (not row.interval[0] <= 0 <= row.interval[1])
            assert luck.luck <= min(1.0, arms / _evidence_now(row)) * (1 + 1e-9)
    assert called


def _evidence_now(row: FamilyComparison) -> float:
    """The evidence a row's bet holds, as its decision weighs the two sides it prints: the stronger of them where the bet is on
    which way each case falls, whose sides each start at a half, and their even split on the mixture bet's."""
    better, worse = row.evidence_better, row.evidence_worse
    assert better is not None and worse is not None
    return max(better, worse) if row.basis == "direction" else (better + worse) / 2


def _luck_of_all(result: Result) -> list[tuple[FamilyComparison, ChangeLuck | None]]:
    bundle = result.report.bundle
    (family,) = bundle.multiple_comparisons.families
    return [(row, comparison_change(bundle, row)) for row in family.comparisons if row.reading == "measure"]


async def test_a_row_held_back_prints_no_luck_and_no_range(tmp_path: Path) -> None:
    """Whether its cases disagree or its lost trials leave it open, nothing is claimed of its change: every page says there
    is no figure, and why."""
    _, disagree = await _continued((10, 0), (0, 40), tmp_path)
    arms = {"v1": _arm("v1", [0] * 6 + [1] * 34, lost=range(34, 40)), "v2": _arm("v2", [1] * 34 + [0] * 6)}
    for result, why in ((disagree, LUCK_WITHHELD["disagree"]), (await _compared(arms, 40, k=1), LUCK_WITHHELD["lost"])):
        ((_, luck),) = _luck_of(result)
        assert luck is None
        for page in (campaign_report_markdown(result.page), report_markdown(result.report)):
            assert "of the time" not in page and "likely better" not in page
            assert not [line for line in page.splitlines() if "| shown " in line or "v2 shown " in line]
        page = campaign_report_markdown(result.page)
        assert f"({why.short})" in page and why.long.format(which="these changes") in page


async def test_a_quick_page_says_its_luck_is_a_ceiling_over_every_read() -> None:
    """The line that says what luck is says too what this one is: the most it can be, however often the comparison is
    read."""
    result = await _compared({"v1": _arm("v1", [1] * 20), "v2": _arm("v2", [0] * 5 + [1] * 15)}, 20, k=1)
    assert f"{how_to_read_luck(None)} {quick_luck()}" in campaign_report_markdown(result.page)


@pytest.mark.parametrize(
    ("passes", "said", "print_says"),
    [
        ([1] * 15 + [0] * 5, "likely worse, not shown, luck 9%", "v2 likely worse than v1, not shown; proof pending"),
        ([1] * 10 + [0] * 10, "shown worse, luck 0.3%", "v2 shown worse than v1, decided at"),
    ],
    ids=["short of its bar", "called"],
)
async def test_a_quick_gap_is_shown_exactly_where_it_is_called_and_the_page_says_when_once(
    passes: list[int], said: str, print_says: str
) -> None:
    """One word for a gap that is called, on the print and the page (owner ruling, 2026-12-25): "shown", and nowhere
    "clear", "clearly" or "likely" on its own. What makes a gap shown is said once."""
    result = await _compared({"v1": _arm("v1", [1] * 20), "v2": _arm("v2", passes)}, 20, k=1)
    page = campaign_report_markdown(result.page)
    assert f" pts ({said}) |" in page and print_says in str(result).splitlines()[1]
    assert page.count("At 5% or less, a gap is shown.") == 1
    for text in (str(result), page):
        unshown = r"(?: than v1)?, not shown| or worse, but not shown"
        assert not re.search(rf"\bclearly\b|\bis clear\b|\blikely (?:better|worse)\b(?!{unshown})", text)


@pytest.mark.parametrize("asked", [_QUESTION, None], ids=["a question", "no question"])
@pytest.mark.parametrize(
    ("cases", "v1", "v2", "clause", "cell", "luck"),
    [
        (20, 8, 12, "v2 ahead of v1, but that could be chance", "ahead, could be chance", "18%"),
        (20, 12, 8, "v2 behind v1, but that could be chance", "behind, could be chance", "18%"),
        # A ceiling so high that it rules nothing out prints no figure.
        (20, 8, 9, "v2 ahead of v1, but that could be chance", "ahead, could be chance", None),
        (20, 8, 13, "v2 likely better than v1, not shown", "likely better, not shown", "9%"),
        (20, 13, 8, "v2 likely worse than v1, not shown", "likely worse, not shown", "9%"),
        (5, 1, 3, "only 5 cases, too few to tell v2 from v1", "only 5 cases, too few to tell", "62%"),
    ],
    ids=["ahead", "behind", "no figure", "likely better", "likely worse", "few cases"],
)
async def test_a_comparison_still_open_is_said_one_way_on_the_print_and_all_over_the_page(
    cases: int, v1: int, v2: int, clause: str, cell: str, luck: str | None, asked: str | None
) -> None:
    """The page opened on "v3 ahead of v1, proof pending" over a table that said "no clear difference" of the same gap.
    What the first sentence, the main table, the fold's head and the table of comparisons say of it is one thing, its
    direction with how sure it is, in the bands the owner ruled on (2026-12-25), and only a question has a proof to wait
    for."""
    arms = {name: _arm(name, [1] * right + [0] * (cases - right)) for name, right in (("v1", v1), ("v2", v2))}
    result = await _compared(arms, cases, k=1, question=asked)
    ((row, read),) = _luck_of_all(result)
    assert row.verdict == "not_separated" and read is not None and not read.shown
    page = campaign_report_markdown(result.page)
    opens, pending = ("", "; proof pending") if asked else ("Exploratory: ", "")

    assert f"yes no: {opens}Passed score: {clause}{pending}. Over {cases} paired cases, " in str(result)
    assert f"Passed score: {clause}{pending}. Over {cases} paired cases, " in page.split("\n## ")[0]
    assert f" pts ({cell}{f', luck {luck}' if luck else ''}) |" in page
    aside = f" (luck alone would do this {luck} of the time)" if luck else ""
    assert f"\n{as_sentence(clause)}{aside}.\n" in page
    assert f"| {clause}{pending} |" in page and f"| {cell} |" in page
    assert not re.search(r"no clear difference|undecided[^.]*\|", page.split("Glossary")[0])


@pytest.mark.parametrize(
    ("checks", "scored", "wins", "grade", "cell"),
    [
        (1, False, 13, "strong (11)", "likely better, not shown, luck 9%"),
        (2, False, 13, "moderate (11)", "ahead, could be chance, luck 18%"),
        (4, False, 13, "weak (11)", "ahead, could be chance, luck 37%"),
        (4, False, 14, "moderate (21)", "ahead, could be chance, luck 19%"),
        (4, False, 15, "strong (41)", "likely better, not shown, luck 10%"),
        (1, True, 13, "moderate (13)", "ahead, could be chance, luck 15%"),
        (1, True, 14, "strong (24)", "likely better, not shown, luck 8%"),
    ],
)
async def test_the_evidence_s_word_counts_what_the_luck_beside_it_counts(
    checks: int, scored: bool, wins: int, grade: str, cell: str
) -> None:
    """With nothing asked, every reading is tested together. The evidence was called strong over the candidates alone, in one
    paragraph with a gap that "could be chance", whose luck counts every reading."""

    def another(name: str) -> Any:
        def check(case: Mapping[str, Any], answer: Any) -> bool:
            return bool(answer)

        check.__name__ = check.__qualname__ = name
        return check

    first = grader(_scored, range=(0.0, 1.0)) if scored else _passed
    arms = {"v1": _arm("v1", [1] * 8 + [0] * 12), "v2": _arm("v2", [1] * wins + [0] * (20 - wins))}
    graders = [first, *(another(f"also_{index}") for index in range(1, checks))]
    result = await _compared(arms, 20, graders, k=1, question=None)
    assert f"The evidence that v2 is better is {grade}" in str(result), str(result)
    luck = _luck_of_all(result)[0][1]
    assert luck is not None and f"{luck.verdict()}, luck {luck.figure}" == f"{cell} of the time"
    # Strong is where the gap is at least likely, and moderate where luck gives it a third of the time or less.
    assert grade.split(" ")[0] == ("strong" if luck.luck <= 0.1 else "moderate" if luck.luck <= 1 / 3 else "weak")


async def test_with_no_question_a_quick_page_says_once_that_every_reading_decides_it() -> None:
    """A quick comparison is not decided by its pass rate alone, as a campaign that asks nothing is, so it never says so."""
    arms = {"v1": _arm("v1", [1] * 8 + [0] * 12), "v2": _arm("v2", [1] * 13 + [0] * 7)}
    result = await _compared(arms, 20, (_passed, _held_too), k=1, question=None)

    page = campaign_report_markdown(result.page)
    assert page.count("This comparison asks no question, so every reading decides it, all corrected together.") == 1
    assert "This campaign asks no question" not in page and "every comparison it holds" not in page


@pytest.mark.parametrize("asked", [_QUESTION, None], ids=["a question", "no question"])
async def test_two_versions_that_read_alike_are_ahead_of_each_other_nowhere(asked: str | None) -> None:
    """A gap of nothing runs no way: beside a version that is ahead, one level with the control has no clear difference,
    on the first sentence as in its row."""
    arms = {name: _arm(name, [1] * right + [0] * (20 - right)) for name, right in (("v1", 8), ("v2", 17), ("v3", 8))}
    result = await _compared(arms, 20, k=1, question=asked)
    pending = "; proof pending" if asked else ""
    for said in (str(result), campaign_report_markdown(result.page)):
        # The page sets the decision in bold, on a line of its own.
        assert f"Passed score: no clear difference between v3 and v1{pending}. " in said.replace("**", "")
        assert "v3 level with v1" not in said and "v3 ahead" not in said and "v3 behind" not in said
    assert "| 40% · 0 pts (no clear difference) |" in campaign_report_markdown(result.page)


class _Light(BaseModel):
    """What the agents of the next test act on."""

    lit: Literal["yes", "no"] = Field(description="Whether the light is lit.")


def _set_light(state: _Light, to: Literal["yes", "no"]) -> str:
    """Turn the light on or off."""
    state.lit = to
    return to


@pytest.mark.parametrize(
    ("v2", "clause"),
    [
        (12, "v2 ahead of v1, but that could be chance"),
        (5, "v2 behind v1, but that could be chance"),
        (13, "v2 likely better than v1, not shown"),
    ],
)
async def test_a_check_of_the_world_still_open_is_said_one_way_too(v2: int, clause: str) -> None:
    """A check of the world's state leads the print and the page as any first grader does. Evidence whose design lists no
    graders leads on none, so its line names the closest to shown, never that it leaves the two undecided beside a row
    that says how it leans."""
    world = World(_Light, tools=[_set_light])

    def arm(right: int) -> Any:
        async def act(case: Mapping[str, Any], light: Any) -> str:
            if case["n"] < right:
                await light["_set_light"](to="yes")
            return "done"

        return world(act)

    cases = [{"n": index, "world": {"lit": "no"}} for index in range(20)]
    compared = Eval(cases, {"v1": arm(8), "v2": arm(v2)}, ["state.lit == 'yes'"], k=1, name="yes no")
    result = await compared.run(store=":memory:")
    assert f"yes no: Exploratory: Lit check: {clause}. " in str(result)
    page = campaign_report_markdown(result.page)
    assert f"Lit check: {clause}. " in page and f"| {clause} |" in page
    assert "undecided" not in page.split("Glossary")[0]
    unlisted = aspect_verdict(result.report.bundle, arm_labels=result.arm_labels or None).text
    assert unlisted == (
        f"Exploratory: no difference is shown on any reading. The closest to shown is Lit check: {clause}."
    )


async def test_a_score_read_once_and_still_open_is_said_the_same_way() -> None:
    """A question about a score is called by evidence, its luck a figure of one read, which may be under 5% while the
    evidence is short of its bar: the word is the call's there too, and the proof is what it waits for."""
    scored = grader(_scored, range=(0.0, 1.0))
    for v2, clause in (
        (11, "v2 ahead of v1, but that could be chance"),
        (13, "v2 likely better than v1, not shown"),
    ):
        arms = {name: _arm(name, [1] * right + [0] * (20 - right)) for name, right in (("v1", 8), ("v2", v2))}
        result = await _compared(arms, 20, [scored], k=1)
        ((row, read),) = _luck_of(result)
        assert row.verdict == "not_separated" and read is not None and not read.at_most
        page = campaign_report_markdown(result.page)
        assert f"Scored score: {clause}; proof pending. " in str(result), str(result)
        assert f"| {clause}; proof pending |" in page and "no clear difference" not in page.split("Glossary")[0]


@pytest.mark.parametrize("arms", [1, 2])
async def test_a_quick_range_s_head_says_what_it_is_adjusted_for_and_the_methods_its_level(arms: int) -> None:
    """The bar rises with the candidates compared, so with two each range is read at 97.5%: a head says that two
    comparisons share it, and the Methods the level, once (owner ruling, 2026-12-25)."""
    broke = {f"v{n + 2}": _arm(f"v{n + 2}", [1] * 10 + [0] * 10) for n in range(arms)}
    page = campaign_report_markdown((await _compared({"v1": _arm("v1", [1] * 20), **broke}, 20, k=1)).page)
    head, stated = (
        ("Likely range", "Each likely range is read on its own, at 95%.")
        if arms == 1
        else (
            "Likely range (adjusted for 2 comparisons)",
            "Where 2 comparisons are adjusted together, each likely range is read at 97.5%.",
        )
    )
    heads = [line for line in page.splitlines() if line.startswith("| ") and "Likely range" in line]
    assert heads and all(f"| {head} |" in line for line in heads), heads
    assert page.count(stated) == 1 and page.count("each likely range is read") + page.count("Each likely range is") == 1


async def test_a_pass_rate_that_is_no_one_reading_is_a_lead_where_nothing_is_asked() -> None:
    """With no question asked each check is called by its bet and the pass rate by nothing: where it is no check's own rate, a
    second check failing some answers the first passes, it is a number with "a lead", its luck counting one read."""
    arms = {"v1": _arm("v1", [1] * 40), "v2": _arm("v2", [1] * 20 + [0] * 20)}
    result = await _compared(arms, 40, (_passed, _held_too), k=1, question=None)
    page = campaign_report_markdown(result.page)
    (rate,) = [line for line in page.splitlines() if line.startswith("| yes no | 40 |")]
    assert re.search(r"-4\d pts \(a lead, luck [^()]+\) \|$", rate) and "shown" not in rate, rate
    assert "| shown worse, decided at" in page


async def test_a_page_names_the_aspect_whose_luck_is_no_ceiling() -> None:
    """A question about a score leans toward the side it asks about, and its figures are each read once. On a page that also
    holds a pass rate's, the line that calls that one a ceiling says where it is none."""
    store = InMemoryDocumentStore()
    arms = {"v1": _arm("v1", [1] * 20), "v2": _arm("v2", [0] * 5 + [1] * 15)}
    scored = grader(_scored, range=(0.0, 1.0))
    asked = {
        "billing": await _compared(arms, 20, [_passed, scored], k=1, store=store),
        "tone": await _compared(arms, 20, [scored, _passed], k=1, store=store),
    }
    page = off_loop(_joined, asked)
    ceiling = quick_luck().removesuffix(".")
    assert (
        f"{how_to_read_luck(None)} {ceiling}, except on tone, where it counts one read and the evidence is what shows a gap."
        in campaign_report_markdown(page)
    )


async def test_an_arm_with_too_uneven_trials_prints_no_luck_figure() -> None:
    """An arm averaging one trial a case beside a control averaging three is read by another bet, and values that uneven look
    different by luck too often for any figure, so its row gives none. What the page calls a ceiling is every other row's."""
    arms = {"v1": _arm("v1", [2, 1, 3] * 6), "v2": _arm("v2", [2, 1, 0] * 6), "v3": _arm("v3", [1, 1, 0] * 6, read=1)}
    result = await _compared(arms, 18, k=3)
    (_, held), (uneven, none) = _luck_of(result)
    assert held is not None and held.at_most
    assert uneven.basis == "bounded" and uneven.held_back is None and none is None
    page = campaign_report_markdown(result.page)
    assert f"{how_to_read_luck(None)} {quick_luck()}\n" in page and "luck not measured" in page


@pytest.mark.parametrize("asked", [_QUESTION, None], ids=["a question", "no question"])
async def test_every_arm_s_interval_is_drawn_at_the_bar_all_of_them_are_called_at(asked: str | None) -> None:
    """Three candidates each need evidence of 60, so each interval rules out what a bar of 60 does, and leaves zero out
    exactly where its arm's evidence ever got that far. v4's reached the 20 that would call it alone: drawn at that bar its
    interval would leave zero out beside no call, under a level its row does not hold."""
    wins = {"v2": 21, "v3": 30, "v4": 7}
    arms = {"v1": _arm("v1", [0] * 30), **{name: _arm(name, [1] * n + [0] * (30 - n)) for name, n in wins.items()}}
    result = await _compared(arms, 30, k=1, question=asked)
    (family,) = result.report.bundle.multiple_comparisons.families
    rows = [row for row in family.comparisons if row.name == "_passed"]
    assert family.interval_level == pytest.approx(1 - SIGNIFICANCE_ALPHA / 3)
    # Each row's values are in the order of its cases' names, and the reads one after another are in the order bet on.
    (run, *_), _ = off_loop(stored, result.host.storage, result.campaign_id, result.scope_id)
    assert run.template_id is not None
    named = sorted(run.test_case_ids)
    order = [named.index(case) for case in committed_order(run.template_id, [run.test_case_ids])]
    called = {}
    for row in rows:
        assert row.sample is not None and row.interval is not None
        called[sum(row.sample[1])] = row.verdict
        bet = direction_bet(*([side[place] for place in order] for side in row.sample))
        assert row.interval == pytest.approx(bet.interval(3 * 20)) and max(bet.up) > 20
        assert (row.interval[0] > 0) == (max(bet.up) >= 60) == (row.verdict == "improved")
    assert called == {21: "improved", 30: "improved", 7: "not_separated"}
