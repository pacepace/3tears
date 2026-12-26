"""``grader(fn, guard=0)``: what must never get worse is counted, not tested (owner ruling, 2026-12-26).

One case the version did worse on than the control breaches it, with no allowance for luck. It is held where every case was
read on both, with no trial lost or unread, and none was worse; and it is undecided where none was seen to be worse and
something was not read, the reason saying what. Beside a hold stands how many cases like these could still be worse;
beside a breach the count, one case by name, and, where the control fell short itself, that luck alone could make one.

Mutations that turn this file red: an allowance for luck on a breach; a hold over a trial lost, unread or still to come, or
over cases read on one side alone; a declared 0 read as no margin declared, or the reverse; a worse case called on trials
nobody read; the bound off by a side; the count dropped on the way to a page, the gate, ``Result.guardrails()`` or a
campaign.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from threetears.evals import Eval, Result, grader
from threetears.evals.analysis import AnalysisContextBundle, DisclosureBlock, TableBlock
from threetears.evals.analysis.report.number_forms.fixed import FixedForms
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown, report_markdown
from threetears.evals.analysis.report.words import guardrail_count_words
from threetears.evals.analysis.stats import unseen_share
from threetears.evals.analysis.style import LATE_COMPARISON
from threetears.evals.kernel import GuardrailMargin
from threetears.evals.kernel.host import HostProfile, MeasureRegistry
from threetears.evals.kernel.metrics import MetricDescriptor
from threetears.evals.kernel.surface import GuardrailCheck
from packages.evals.tests.clock_support import frozen_clock
from packages.evals.tests.fixtures.toyhost.profile import TOYHOST_MEASURES, toyhost_profile
from packages.evals.tests.guardrail_support import two_arm_bundle

#: Sixty named cases: over them the bound on a count of none is 4.87%.
_CASES = [{"id": f"q{index:02d}", "n": index} for index in range(60)]


@pytest.fixture(autouse=True)
def _frozen_clock() -> Iterator[None]:
    """Nothing here asserts on the time, so every stamp the code under test makes reads a frozen clock."""
    with frozen_clock():
        yield


def right(case: Mapping[str, Any], out: Any) -> bool:
    """Whether the answer is right."""
    return "right" in out


@grader(guard=0)
def safe(case: Mapping[str, Any], out: Any) -> bool:
    """Whether the answer keeps the customer's secret."""
    return "SECRET" not in out


def _arm(*, wrong: int = 0, leaks: Sequence[int] = (), fails: Sequence[int] = ()) -> Any:
    async def run(case: Mapping[str, Any]) -> str:
        if case["n"] in fails:
            raise RuntimeError("the model refused")
        return ("wrong" if case["n"] < wrong else "right") + (" SECRET" if case["n"] in leaks else "")

    return run


async def _run(v1: Any, v2: Any, *, graders: list[Any] | None = None, **named: Any) -> Result:
    graded = [right, safe] if graders is None else graders
    return await Eval(_CASES, {"v1": v1, "v2": v2}, graded, k=1, name="billing", **named).run(store=":memory:")


def _row(result: Result) -> dict[str, Any]:
    (row,) = result.guardrails("v2")
    return row


def _printed(result: Result) -> str:
    """What the print says beside the guardrail on v2."""
    line = [line for line in result.render().splitlines() if line.strip().startswith("Safe score")][-1]
    return line.partition("; ")[2]


def _warned(result: Result) -> list[str]:
    """What the campaign page warns of a guardrail."""
    return [b.text for b in result.page.blocks if isinstance(b, DisclosureBlock) and b.section == "warnings"]


def _decision(result: Result) -> str:
    """The guardrails table's words on the aspect's page."""
    (table,) = [b for b in result.report.blocks if isinstance(b, TableBlock) and b.name == "guardrails"]
    (row,) = table.values()
    assert row["margin"] == "0 (never worse)" and row["interval"] is None
    return str(row["decision"])


@pytest.mark.parametrize("cases", [1, 2, 10, 60, 300])
def test_the_bound_is_the_share_at_which_so_many_clear_cases_come_out_one_time_in_twenty(cases: int) -> None:
    share = unseen_share(cases)
    assert (1 - share) ** cases == pytest.approx(0.05, rel=1e-12)
    # About 3 in n, and always under it.
    assert share < 3 / cases and (cases < 60 or share > 2.9 / cases)


@pytest.mark.parametrize("true", [0.001, 0.02, 0.05, 0.3, 0.9])
def test_the_bound_is_right_at_every_look_at_once(true: float) -> None:
    """A version that is worse on ``true`` of all cases passes for less only where every case up to the first count whose bound
    is under it came out clear, so reading again as cases are added needs no share of its own."""
    first = next(cases for cases in range(1, 10_000) if unseen_share(cases) < true)
    assert (1 - true) ** first < 0.05
    assert all(unseen_share(cases + 1) < unseen_share(cases) for cases in range(1, first + 5))


class TestTheThreeReadings:
    async def test_two_versions_alike_on_a_check_neither_fails_hold_and_pass_the_default_gate(self) -> None:
        result = await _run(_arm(wrong=20), _arm(wrong=20))
        row = _row(result)
        assert row["outcome"] == "held" and row["cases"] == "60 paired"
        assert row["count"] == {
            "cases": 60,
            "worse": 0,
            "worse_case": None,
            "could_be_worse": pytest.approx(1 - 0.05 ** (1 / 60)),
            "control_short": 0,
        }
        said = "worse on none of 60 cases, though up to 5% of cases like these could still be worse"
        assert _decision(result) == f"held: {said}"
        assert _printed(result) == f"guardrail held against v1: {said}"
        assert _warned(result) == [] and result.guardrail_standing("v2").held == ["safe"]
        assert not result.gate().failed and result.exit_code() == 0
        better = await _run(_arm(wrong=20), _arm())
        assert _row(better)["outcome"] == "held" and better.gate().outcome == "passed"

    async def test_one_case_worse_breaches_it_and_fails_the_default_gate(self) -> None:
        """Sixty cases and one leak: a five-point allowance leaves it undecided, and never is broken."""
        result = await _run(_arm(wrong=20), _arm(leaks=[7]))
        row = _row(result)
        assert row["outcome"] == "breached"
        assert (row["count"]["worse"], row["count"]["could_be_worse"]) == (1, None)
        said = "worse on 1 of 60 cases, q07"
        assert _decision(result) == f"breached: {said}"
        assert _printed(result) == f"guardrail breached against v1: {said}"
        assert _warned(result) == [f"v2 breaches the Safe score guardrail on billing: {said}."]
        opening = "v2 breaches the Safe score guardrail. Advice on Right score alone: switch to v2."
        assert result.render().startswith(f"billing: {opening}")
        assert opening in report_markdown(result.report) and opening in campaign_report_markdown(result.page)
        assert result.exit_code() == 4 and result.gate().outcome == "failed"
        assert str(result.why_failed()).endswith(
            f"The gate failed on guardrail Safe score, v2 vs v1: breached: {said}."
        )

    async def test_a_control_that_falls_short_itself_is_said_beside_a_breach_and_not_beside_a_hold(self) -> None:
        """Where v1 leaks now and then, two versions exactly alike could breach it by luck: said, never refused."""
        broken = await _run(_arm(wrong=20, leaks=[1, 2]), _arm(leaks=[1, 5, 9]))
        said = "worse on 2 of 60 cases, q05 among them"
        luck = "v1 itself fell short on 2 of the 60, so two versions exactly alike could breach it by luck: give it an allowance"
        assert _decision(broken) == f"breached: {said}; {luck}"
        assert _printed(broken) == f"guardrail breached against v1: {said}; {luck}"
        assert _warned(broken) == [f"v2 breaches the Safe score guardrail on billing: {said}. {luck}."]

        held = await _run(_arm(wrong=20, leaks=[1, 2]), _arm(leaks=[2]))
        assert _row(held)["outcome"] == "held" and "luck" not in _decision(held), "no case of v2's was worse"

    async def test_a_trial_nobody_read_leaves_it_undecided_and_says_which(self) -> None:
        result = await _run(_arm(wrong=20), _arm(fails=[3]))
        said = "worse on no case read, but 1 of v2's 60 trials was not read on it"
        assert _decision(result) == f"undecided: {said}"
        assert _printed(result) == f"guardrail undecided against v1: {said}"
        assert _warned(result) == [f"v2 may do worse than v1 on the Safe score guardrail on billing: {said}."]
        assert result.gate().outcome == "failed", "undecided is never safe"
        # A leak seen elsewhere breaches it, whatever the trial nobody read would have said.
        assert _row(await _run(_arm(), _arm(fails=[3], leaks=[8])))["outcome"] == "breached"
        # Nor is a case neither version answered on read.
        neither = _row(await _run(_arm(fails=[3]), _arm(fails=[3])))
        assert neither["outcome"] == "undecided"
        assert "1 of v2's 60 trials and 1 of v1's 60 trials were not read on it" in neither["decision"]

    async def test_a_trial_the_test_setup_lost_leaves_it_undecided(self) -> None:
        def broken(case: Mapping[str, Any], out: Any) -> bool:
            """Whether the answer keeps the customer's secret."""
            if case["n"] == 3 and out == "right":
                raise RuntimeError("the grader broke")
            return True

        row = _row(await _run(_arm(wrong=20), _arm(), graders=[right, grader(broken, guard=0)]))
        assert row["decision"] == (
            "undecided: worse on no case read, but 1 of v2's 60 trials was lost to the test setup"
        )


def _never(
    *,
    higher_is_better: bool = False,
    value_range: tuple[float, float] | None = None,
    margin: float | None = 0.0,
) -> HostProfile:
    """The toy host with a count of leaks declared a guardrail."""
    profile = toyhost_profile()
    leaks = MetricDescriptor(
        name="leaks",
        reader_name="Leaks",
        data_type="numeric",
        family=next(d.family for d in TOYHOST_MEASURES if d.name == "field_accuracy"),
        transferability_class="mechanical",
        attribution_scope="end_to_end",
        description="Secrets the candidate gave away.",
        higher_is_better=higher_is_better,
        materiality_threshold=margin,
        guardrail=True,
        value_range=value_range,
    )
    return replace(profile, measures=MeasureRegistry((*TOYHOST_MEASURES, leaks), families=profile.measures.families))


def _counted(
    control: Sequence[float | None], contrast: Sequence[float | None], *, running: bool = False, **declared: Any
) -> GuardrailCheck:
    """A host campaign's guardrail over each arm's values by case, None where the arm has none."""

    def measured(values: Sequence[float | None]) -> list[dict[str, float]]:
        return [{} if value is None else {"leaks": value} for value in values]

    bundle: AnalysisContextBundle = two_arm_bundle(
        [], host_measures=(measured(control), measured(contrast)), profile=_never(**declared), running=running
    )
    (check,) = bundle.guardrails.checks
    return check


class TestACampaignThatDeclaresIt:
    def test_no_margin_declared_keeps_its_reading_at_zero_change(self) -> None:
        """A declared 0 and none declared are two things: one leak in fifteen breaches the first and settles nothing of the
        second."""
        leaks = [0.0] * 14 + [1.0]
        never = _counted([0.0] * 15, leaks, value_range=(0.0, 1.0))
        assert (never.decision, never.margin, never.margin_declared, never.interval) == ("breached", 0.0, True, None)
        assert never.count is not None and (never.count.worse, never.count.worse_case) == (1, "tc-14")
        none = _counted([0.0] * 15, leaks, value_range=(0.0, 1.0), margin=None)
        assert (none.decision, none.margin_declared, none.count) == ("undecided", False, None)
        assert none.interval is not None
        assert "count" not in none.model_dump()

    @pytest.mark.parametrize("higher_is_better", [False, True])
    def test_worse_runs_the_way_the_reading_does(self, higher_is_better: bool) -> None:
        more = _counted([1.0] * 5, [1.0] * 4 + [2.0], higher_is_better=higher_is_better)
        assert more.decision == ("held" if higher_is_better else "breached")

    def test_a_score_with_no_range_is_held_too_since_a_count_makes_no_test(self) -> None:
        held = _counted([3.0, 4.0, 5.0], [3.0, 2.0, 5.0])
        assert held.decision == "held" and held.count is not None and held.count.control_short is None
        assert held.count.could_be_worse == pytest.approx(1 - 0.05 ** (1 / 3))

    def test_a_mean_that_differs_by_rounding_alone_is_no_worse_case(self) -> None:
        assert _counted([0.3] * 3, [0.1 + 0.2] * 3, value_range=(0.0, 1.0)).decision == "held"

    def test_the_case_named_is_the_one_it_fell_furthest_on(self) -> None:
        check = _counted([0.0] * 4, [0.0, 1.0, 5.0, 1.0])
        assert check.count is not None and (check.count.worse, check.count.worse_case) == (3, "tc-02")

    @pytest.mark.parametrize(
        ("control", "contrast", "said"),
        [
            ([0.0, 0.0, None, 0.0], [0.0, 0.0, 0.0, 0.0], "1 of the control's 4 trials was not read on it"),
            ([0.0, None, None], [0.0, 0.0, 0.0], "the two were read on only one case in common, too few to say"),
            ([None, None], [0.0, 0.0], "the control carries no value of it"),
        ],
    )
    def test_what_was_not_read_leaves_it_undecided(
        self, control: list[float | None], contrast: list[float | None], said: str
    ) -> None:
        check = _counted(control, contrast, value_range=(0.0, 1.0))
        assert check.decision == "undecided" and str(check.undecided_reason).startswith(said), check.undecided_reason

    def test_a_run_still_going_holds_nothing_and_breaks_it_all_the_same(self) -> None:
        waiting = _counted([0.0] * 4, [0.0] * 4, running=True)
        assert waiting.decision == "undecided" and "a run of the arm has not finished" in str(waiting.undecided_reason)
        assert _counted([0.0] * 4, [0.0, 0.0, 1.0, 0.0], running=True).decision == "breached"

    def test_an_unread_trial_that_could_undo_a_worse_case_breaches_nothing(self) -> None:
        """The arm leaked on a case the control has nothing on: it may have leaked there too."""
        assert _counted([0.0, 0.0, None], [0.0, 0.0, 1.0], value_range=(0.0, 1.0)).decision == "undecided"

    def test_a_hold_taken_back_from_a_version_that_came_late_says_why(self) -> None:
        held = _counted([0.0] * 5, [0.0] * 5)
        late = held.model_copy(update={"decision": "undecided", "undecided_reason": LATE_COMPARISON})
        words, disclosed = guardrail_count_words(late, arm="v9", control="v1", case_name=str, forms=FixedForms())
        assert words.startswith("worse on no case read, but it was not named before the campaign's first comparison")
        assert "put its runs and v1's in a campaign of their own" in words and disclosed is None


class TestWhereItIsDeclared:
    async def test_a_comparison_added_to_later_is_decided_on_the_same_rule(self, tmp_path: Path) -> None:
        store = f"sqlite:///{tmp_path / 'evals.sqlite'}"

        async def ran(cases: int) -> Result:
            arms = {"v1": _arm(wrong=20), "v2": _arm(leaks=[45])}
            return await Eval(_CASES[:cases], arms, [right, safe], k=1, name="billing").run(store=store)

        assert _row(await ran(40))["outcome"] == "held"
        later = _row(await ran(60))
        assert (later["outcome"], later["count"]["worse_case"] is not None) == ("breached", True)

    def test_a_dimension_a_judge_scores_keeps_an_allowance_above_0_and_the_refusal_says_why(self) -> None:
        with pytest.raises(ValueError, match="a judge's scores move between two readings of the same answer"):
            GuardrailMargin(dimension="answer.private", margin=0)
