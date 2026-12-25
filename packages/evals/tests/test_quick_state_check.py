"""A check of the world's state is a grader like any other: a question asked of it is called, with advice.

An eval lists a check as its text (``state.lit == "yes"``), its design files that text, and its evidence reads the
check's rate under the name the engine mints for it. A question is decided on the first grader listed, so the two are
one reading everywhere: the first line, the page, each row, the gate and what a program filters by. Each is held to what
a function reading the same trials says.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import pytest
from pydantic import BaseModel, Field

from threetears.evals import Eval, Result, World, grader
from threetears.evals.analysis import campaign_report
from threetears.evals.analysis.campaigns import get_campaign
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown
from threetears.evals.kernel.metrics import goal_check_measure

from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.report_shapes_support import CHECKS, ArmTrials, AspectTrials, shape_of

_LIT = 'state.lit == "yes"'
_QUESTION = "Does v2 light it more often than v1?"


class _Light(BaseModel):
    """What the agents act on."""

    lit: Literal["yes", "no"] = Field(description="Whether the light is lit.")


def _set_light(state: _Light, to: Literal["yes", "no"]) -> str:
    """Turn the light on or off."""
    state.lit = to
    return to


def lit(case: Mapping[str, Any], out: Any) -> bool:
    """What :data:`_LIT` reads, read by a function."""
    return bool(out.answer == "lit")


def answered(case: Mapping[str, Any], out: Any) -> bool:
    """Whether the agent said anything, which every one does."""
    return bool(out.answer)


def _eval(
    arms: Mapping[str, int], graders: list[Any], *, cases: int = 20, played: list[int] | None = None, **asked: Any
) -> Eval:
    """An eval of agents that each light the first so many of its cases (``arms``), and say so; ``played`` collects the
    cases each agent is given."""
    world = World(_Light, tools=[_set_light])

    def arm(right: int) -> Any:
        async def act(case: Mapping[str, Any], light: Any) -> str:
            if played is not None:
                played.append(case["n"])
            if case["n"] >= right:
                return "dark"
            await light["_set_light"](to="yes")
            return "lit"

        return world(act)

    rows = [{"n": index, "world": {"lit": "no"}} for index in range(cases)]
    return Eval(rows, {name: arm(right) for name, right in arms.items()}, graders, k=1, name="the light", **asked)


def _lead(page: str) -> str:
    """What a page opens with."""
    return next(line for line in page.splitlines() if line.startswith("**"))


def _told(result: Result) -> dict[str, Any]:
    """What a result tells a reader and a program of its first grader, whichever of the two it is."""
    first = result.grader_readings[0]
    (family,) = result.report.bundle.multiple_comparisons.families
    printed = str(result).split("\nv1 (control): ")[0]
    page = _lead(campaign_report_markdown(result.page))
    rows = result.contrasts(first)
    assert rows and all(row["measure_id"] == first for row in rows), "a grader listed is one a program can ask for"
    return {
        "print": printed.replace("Lit score", "Lit check"),
        "page": page.replace("Lit score", "Lit check"),
        "rows": [{key: value for key, value in row.items() if key not in ("measure_id", "reading")} for row in rows],
        "decided on it": family.primary == first,
        "gate": (result.gate().failed, result.gate().passed, result.exit_code()),
    }


async def test_a_question_asked_of_a_check_of_the_world_s_state_is_called_and_advised() -> None:
    """17 of 20 against 8 of 20 is more than luck, and the print, the page and the row say so and what to do."""
    result = await _eval({"v1": 8, "v2": 17}, [_LIT], question=_QUESTION).run(store=":memory:")
    first, second, *_ = str(result).splitlines()
    assert first.startswith("the light: Advice: switch to v2.")
    assert "Lit check: v2 shown better than v1, decided at " in f"{first} {second}"
    page = campaign_report_markdown(result.page)
    assert _lead(page).startswith("**Advice: switch to v2.")
    assert "Lit check: v2 shown better than v1, decided at " in _lead(page) and "a lead" not in _lead(page)
    ((outcome, advice, held),) = [(row["outcome"], row["advice"], row["measure_id"]) for row in result.contrasts()]
    assert (outcome, advice) == ("improved", "switch")
    (family,) = result.report.bundle.multiple_comparisons.families
    assert family.primary == held, "the question's reading and its row are one name"
    assert result.gate().passed and not result.gate().failed


@pytest.mark.parametrize(
    ("arms", "asked"),
    [
        pytest.param({"v2": 17}, {"question": _QUESTION}, id="better"),
        pytest.param({"v2": 12}, {"question": _QUESTION}, id="still open"),
        pytest.param({"v2": 17}, {}, id="nothing asked"),
        pytest.param({"v2": 17, "v3": 9}, {"question": _QUESTION}, id="two candidates"),
        pytest.param({"v2": 15}, {"question": _QUESTION, "undo": "hard"}, id="hard to undo"),
        pytest.param({"v2": 0}, {"question": _QUESTION}, id="worse"),
        pytest.param({"v2": 0}, {"question": _QUESTION, "margin": 0.1}, id="worse than the margin"),
        pytest.param({"v2": 9}, {"question": _QUESTION, "margin": 0.4}, id="inside the margin"),
    ],
)
@pytest.mark.parametrize("beside", [(), (grader(answered, guard=0.05),)], ids=["alone", "beside a guardrail"])
async def test_a_check_says_what_a_function_reading_the_same_trials_says(
    arms: Mapping[str, int], asked: Mapping[str, Any], beside: tuple[Any, ...]
) -> None:
    """The same agents over the same cases, read by the check and by a function, whichever is listed first: one print,
    one page, one set of rows and one gate, but for the name the first is read under. Both evals list both, so they run
    one case set, whose order their figures depend on."""
    checked, function = [
        await _eval({"v1": 8, **arms}, [*first, *beside], cases=40 if "margin" in asked else 20, **asked).run(
            store=":memory:"
        )
        for first in ((_LIT, lit), (lit, _LIT))
    ]
    told = _told(checked)
    assert told == _told(function)
    assert told["decided on it"] is ("question" in asked)
    assert all(row["advice"] in ("switch", "keep") for row in told["rows"])


async def test_a_check_listed_after_a_grader_every_version_meets_leads_as_a_function_there_does() -> None:
    """A first grader every version meets tells none apart, so the first line passes over it to the next one listed, a
    check as readily as a function, and marks it as no answer to the question."""
    checked, function = [
        await _eval({"v1": 8, "v2": 17}, [answered, *second], question=_QUESTION).run(store=":memory:")
        for second in ((_LIT, lit), (lit, _LIT))
    ]
    assert _told(checked) == _told(function)
    assert (
        "Lit check: v2 reads higher than v1, a lead (luck alone would do this 0.6% of the time); the question is decided "
        "on Answered score."
    ) in str(checked)


@pytest.mark.parametrize("check", [_LIT, 'state.lit == "yes" or state.lit == "{|%}"'], ids=["plain", "escaped"])
async def test_a_program_asks_for_a_check_as_the_eval_lists_it_or_by_its_key(check: str) -> None:
    """The eval's author wrote the check's text, so that names its rows, its verdicts and its gate, as its key does. It
    named none of them, and an empty list read as nothing tested."""
    result = await _eval({"v1": 8, "v2": 17}, [check], question=_QUESTION).run(store=":memory:")
    assert result.grader_readings == (goal_check_measure(check),)
    for named in (check, *result.grader_readings, "Lit check"):
        assert [row["outcome"] for row in result.contrasts(named)] == ["improved"], named
        assert [verdict.outcome for verdict in result.verdicts(named)] == ["improved"], named
        assert result.gate(readings=[named]).passed, named
    assert result.contrasts("state.lit") == [] == result.verdicts("state.lit")


async def test_a_comparison_stored_with_its_check_s_text_is_decided_when_read_again(tmp_path: Path) -> None:
    """A campaign files the check's text, as every one stored has, so one filed before is called when it is read again,
    is continued with only its new cases run, and can be read against another control."""
    store = tmp_path / "light.db"
    first = await _eval({"v1": 8, "v2": 17}, [_LIT], question=_QUESTION).run(store=store)
    filed = off_loop(get_campaign, first.host.storage, first.campaign_id, first.scope_id)
    (aspect,) = filed.aspects
    assert aspect.design is not None and aspect.design.measure_order == [_LIT]
    read = off_loop(campaign_report, first.host, first.campaign_id, first.scope_id)
    assert _lead(campaign_report_markdown(read)) == _lead(campaign_report_markdown(first.page))
    assert "Lit check: v2 shown better than v1" in _lead(campaign_report_markdown(read))

    played: list[int] = []
    more = _eval({"v1": 8, "v2": 17}, [_LIT], cases=24, played=played, question=_QUESTION)
    again = await more.run(store=store)
    assert sorted(played) == [20, 20, 21, 21, 22, 22, 23, 23], "only the cases added are run"
    ((outcome, advice),) = [(row["outcome"], row["advice"]) for row in again.contrasts(_LIT)]
    assert (outcome, advice) == ("improved", "switch")

    other = await again.against("v2")
    ((outcome, advice),) = [(row["outcome"], row["advice"]) for row in other.contrasts(_LIT)]
    assert (outcome, advice) == ("regressed", "keep")


def test_a_campaign_whose_design_lists_a_check_leads_on_it() -> None:
    """An engine campaign's page leads on the first reading its design lists, and a design lists a check by its text: it
    led on the pass rate, over a question decided on that check."""
    check, _ = CHECKS
    arms = [ArmTrials(label="v1", passing=8, second=15), ArmTrials(label="v2", passing=17, second=15)]
    decided = AspectTrials(label="extract", arms=arms, primary=[check], measure_order=[check])
    shape = shape_of("campaign", [decided], control=True, question="Does v2 total better than v1?")
    page = campaign_report_markdown(shape.page())
    assert "Reply total check: v2 shown better than v1." in _lead(page)
    assert "Of 20 trials each, Reply total check was met on 8 for v1 and 17 for v2." in _lead(page)
