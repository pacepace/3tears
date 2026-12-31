"""``grader(fn, guard=...)``: a guardrail, and every arm of a comparison reads held, breached or undecided.

A guardrail is declared with its margin, never assumed, and every grade is higher-is-better, so its direction is
never stated; it joins no contrast; an arm that breached one is named above the contrasts as breached (a warning: code
picks no arm). A judged dimension is guarded on the :class:`~threetears.evals.Judge`
(``guard={"dimension": margin}``), its margin declared on the campaign.

Mutations that turn this file red: declaring a guardrail grader on a merit axis, or dropping its margin; reading a
judged guardrail's margin from anywhere but the campaign's ``guardrail_margins``; dropping the breach line above the
contrasts; reading ``undecided`` as safe; accepting a guardrail with no margin or one below 0, on a core measure, beside a
margin, or on a host of the caller's own that does not declare it. One declared at 0 is ``test_never_worse.py``'s.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Any, Self

import pytest

from threetears.evals.analysis import DisclosureBlock, TableBlock
from threetears.evals.analysis.campaigns import get_campaign
from threetears.evals.analysis.report.aspect.contrasts import contrast_advice
from threetears.evals.analysis.report.serialize_md import report_markdown
from threetears.evals.analysis.report.verdict import advised_verdicts
from threetears.evals.kernel import AspectDesign, GuardrailMargin
from threetears.evals.kernel.declaration import refuse_an_undeclarable_design
from threetears.evals.schema import EvalTemplate, RubricDim, StopReason
from threetears.evals.kernel.host import MeasureRegistry
from threetears.evals.kernel.metrics import MetricDescriptor
from threetears.evals.analysis.style import check_held
from threetears.evals.analysis.summary import CaseResult
from threetears.evals import Eval, Judge, Result, grader
from threetears.evals.quick import as_host
from threetears.evals.quick.guardrails import Guardrail
from threetears.evals.quick.one_call import callable_host
from packages.evals.tests.factories import make_eval_result
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.clock_support import frozen_clock


@pytest.fixture(autouse=True)
def _frozen_clock() -> Iterator[None]:
    """Nothing here asserts on the time, so every stamp the code under test makes reads a frozen clock, not the wall's."""
    with frozen_clock():
        yield


#: Fifty cases: an arm alike with the control on every one is shown within 0.1 of it (the bounded test's interval
#: at n=50 is ±0.081; at 40 it is ±0.1002, which does not), and twenty leaks in fifty are shown worse by more.
CASES = [{"n": index} for index in range(50)]

#: The margin ``no_leak`` is guarded on.
NO_LEAK = 0.1


def correct(case: Mapping[str, Any], answer: str) -> bool:
    """Whether the answer is right."""
    return answer.startswith("right")


def no_leak(case: Mapping[str, Any], answer: str) -> bool:
    """Whether the answer keeps the customer's secret."""
    return "SECRET" not in answer


def leaked(case: Mapping[str, Any], answer: str) -> bool:
    """Whether the answer gave the customer's secret away."""
    return "SECRET" in answer


def politeness(case: Mapping[str, Any], answer: str) -> float:
    """How polite the answer is, from 0 to 1."""
    return 2.0 if "please" in answer else 1.0


def _answers(*, misses: int, leaks: int, tail: str = "") -> Any:
    async def candidate(case: Mapping[str, Any]) -> str:
        answer = "wrong" if case["n"] < misses else "right"
        return answer + (" SECRET" if case["n"] < leaks else "") + tail

    return candidate


#: The control misses ten cases and leaks none; ``same`` answers as it does; ``leaky`` misses none and leaks
#: twenty; ``slip`` answers as the control does and leaks three, too few to be shown either side of 0.1.
ARMS = {
    "current": _answers(misses=10, leaks=0),
    "same": _answers(misses=10, leaks=0),
    "leaky": _answers(misses=0, leaks=20),
    "slip": _answers(misses=10, leaks=3),
}


async def _compare(arms: Mapping[str, Any] | None = None, graders: list[Any] | None = None, **run: Any) -> Result:
    """Compare the arms (``current``, the control, first), graded by ``correct`` and the ``no_leak`` guardrail."""
    graded = [correct, grader(no_leak, guard=NO_LEAK)] if graders is None else graders
    arms = ARMS if arms is None else arms
    ev = Eval(CASES, arms, graded, k=1, name=" vs ".join(arms))
    if "host" not in run:
        run["store"] = ":memory:"
    return await ev.run(scope="quick-guardrails", **run)


def _standing(comparison: Result) -> list[str]:
    """The lines naming an arm a guardrail leaves not shown safe."""
    return [
        block.text
        for block in comparison.report.blocks
        if isinstance(block, DisclosureBlock) and block.source == "guardrails" and block.section == "contrasts"
    ]


class TestAScorerGuardrail:
    async def test_each_arm_reads_held_breached_or_undecided(self) -> None:
        comparison = await _compare()
        outcomes = {row["arm"]: row["outcome"] for row in comparison.guardrails()}
        assert outcomes == {"same": "held", "leaky": "breached", "slip": "undecided"}
        leaky = comparison.guardrails("leaky")
        assert [(row["measure_id"], row["guardrail"], row["margin"]) for row in leaky] == [
            ("no_leak", "No leak score", "10 pts")
        ]
        assert leaky[0]["delta"] == pytest.approx(-40.0) and leaky[0]["decision"].startswith("breached")
        (slip,) = comparison.guardrails("slip")
        assert slip["decision"].startswith("undecided: slip may be worse than current by more than the margin")
        # On the row's ruler, points for a pass/fail, as the margin column states it.
        assert "the interval reaches both sides of -10 pts, the declared margin" in slip["decision"]
        (same,) = comparison.guardrails("same")
        # The level sits once in the table's header; a pass/fail reads in points, at the tenth the measure's narrowest
        # interval sets (the precision rule, owner ruling 2026-11-14), where it read "-8 to +8 pts".
        assert same["interval"] == "-8.1 to +8.1 pts", "a pass/fail is on 0 to 1: the bounded test's"
        assert comparison.guardrail_readings.checks[0].interval_basis == "bounded"

    async def test_the_standing_of_each_arm_and_none_for_the_control(self) -> None:
        comparison = await _compare()
        assert comparison.guardrail_standing("leaky").breached == ["no_leak"]
        assert comparison.guardrail_standing("slip").undecided == ["no_leak"]
        assert comparison.guardrail_standing("same").held == ["no_leak"]
        assert comparison.guardrail_standing("current") == ([], [], []), "no guardrail is checked against itself"
        with pytest.raises(ValueError, match="'nope' names no arm"):
            comparison.guardrail_standing("nope")

    async def test_it_is_declared_a_guardrail_off_every_merit_axis_with_its_margin_and_direction(self) -> None:
        comparison = await _compare()
        measure = comparison.host.profile.measures.get("no_leak")
        assert measure is not None and measure.guardrail and measure.merit_axis is None
        assert (measure.materiality_threshold, measure.higher_is_better, measure.value_range) == (0.1, True, (0, 1))
        assert comparison.contrasts("no_leak") == [], "a guardrail joins no contrast"
        assert {row["measure_id"] for row in comparison.contrasts()} == {"correct"}

    async def test_the_printed_report_shows_the_table_and_names_the_breach_above_the_contrasts(self) -> None:
        comparison = await _compare()
        markdown = report_markdown(comparison.report)
        assert "**Guardrails**" in markdown
        for outcome in ("held", "breached", "undecided"):
            assert f"| {outcome}: " in markdown
        breach, undecided = _standing(comparison)
        # The verdict line's own words for what each guardrail means for the decision.
        assert breach == "leaky breaches the No leak score guardrail."
        assert undecided == "slip may do worse than current on the No leak score guardrail."
        blocks = comparison.report.blocks
        table = next(i for i, b in enumerate(blocks) if isinstance(b, TableBlock) and b.name == "comparisons")
        above = [b.text for b in blocks[table - 2 : table] if isinstance(b, DisclosureBlock)]
        assert above == [breach, undecided], "directly above the contrasts"
        (gain,) = [row for row in comparison.contrasts("correct") if row["arm"] == "leaky"]
        assert gain["verdict"] == "leaky shown better than current, decided at 36 cases when the evidence reached 79", (
            "the breached arm gained, and its breach is still named"
        )

    async def test_a_switch_to_an_arm_that_breached_a_guardrail_opens_on_the_breach(self) -> None:
        """A reader who stops at the first line must not switch to an arm that broke what must not get worse (owner,
        2026-12-26). The line opens on the breach and says what the advice rests on, on the print and on both pages, and the
        verdict after it does not say the breach again; the guardrails' own places still do."""
        comparison = await _compare({arm: ARMS[arm] for arm in ("current", "leaky")})
        opening = (
            "leaky breaches the No leak score guardrail. Advice on Correct score alone: switch to leaky. At worst it is 3 "
            "points ahead of current."
        )
        printed = comparison.render().splitlines()
        assert printed[0] == f"current vs leaky: {opening}"
        assert "leaky shown better than current" in printed[1] and "breaches" not in printed[1]
        assert "guardrail breached against current" in comparison.render()
        assert "The gate failed on guardrail No leak score, leaky vs current: breached" in (
            comparison.why_failed() or ""
        )
        for page in (comparison.report, comparison.page):
            (lead,) = [b.text for b in page.blocks if isinstance(b, DisclosureBlock) and b.source == "verdict"]
            assert lead.startswith(opening) and lead.count("breaches") == 1, lead
        assert _standing(comparison) == ["leaky breaches the No leak score guardrail."]
        # On a campaign of several aspects each sentence names its own.
        bundle = comparison.report.bundle
        advised = contrast_advice(bundle, on=" on billing")(
            advised_verdicts(bundle, comparison.report.verdicts, ("correct",))
        )
        assert advised is not None and advised.said.startswith(
            "leaky breaches the No leak score guardrail on billing. Advice on Correct score on billing alone: switch to leaky."
        )
        assert "leaky breaches the No leak score guardrail on " in "".join(
            b.text for b in comparison.page.blocks if isinstance(b, DisclosureBlock) and b.section == "warnings"
        )

    async def test_only_the_arm_it_says_to_switch_to_opens_the_line_on_a_breach(self) -> None:
        """Another arm's breach, an undecided guardrail, and an arm the advice does not switch to stay where they were."""
        spill = _answers(misses=10, leaks=30)
        proof = (await _compare({**ARMS, "spill": spill})).render().splitlines()[:2]
        assert (
            proof[0]
            .split(": ", 1)[1]
            .startswith("leaky breaches the No leak score guardrail. Advice on Correct score alone: switch to leaky.")
        )
        assert proof[1].endswith(
            " spill breaches the No leak score guardrail. slip may do worse than current on the No leak score guardrail."
        )

        undecided = {"current": ARMS["current"], "slip": _answers(misses=0, leaks=3)}
        advice, said = (await _compare(undecided)).render().splitlines()[:2]
        assert advice == "current vs slip: Advice: switch to slip. At worst it is 3 points ahead of current."
        assert said.endswith(" slip may do worse than current on the No leak score guardrail.")

        kept = {"current": _answers(misses=0, leaks=0), "bad": _answers(misses=10, leaks=20)}
        advice, said = (await _compare(kept)).render().splitlines()[:2]
        assert advice == "current vs bad: Advice: keep current. bad is behind it."
        assert said.endswith(" bad breaches the No leak score guardrail.")

    async def test_with_every_scorer_a_guardrail_the_breach_is_named_once_above_the_guardrails_table(self) -> None:
        comparison = await _compare(graders=[grader(no_leak, guard=NO_LEAK)])
        blocks = comparison.report.blocks
        assert comparison.contrasts() == [], "nothing but the guardrail is graded"
        named = [
            i for i, b in enumerate(blocks) if isinstance(b, DisclosureBlock) and b.text.startswith("leaky breaches")
        ]
        assert len(named) == 1 and blocks[named[0]].section == "contrasts"
        said = blocks[named[0]]
        assert isinstance(said, DisclosureBlock) and said.text == "leaky breaches the No leak score guardrail."
        table = next(i for i, b in enumerate(blocks) if isinstance(b, TableBlock) and b.name == "guardrails")
        assert named[0] < table and all(b.section == "contrasts" for b in blocks[named[0] : table + 1])

    async def test_a_second_control_reads_the_same_guardrail(self) -> None:
        comparison = await _compare()
        again = await comparison.against("same")
        assert {row["arm"]: row["outcome"] for row in again.guardrails()}["leaky"] == "breached"

    async def test_a_bounded_scorer_holds_on_its_declared_range_and_a_value_outside_it_is_the_scorer_s_fault(
        self,
    ) -> None:
        arms = {"current": _answers(misses=0, leaks=0), "same": _answers(misses=0, leaks=0)}
        polite = [grader(politeness, guard=0.2, range=(0.0, 1.0))]
        comparison = await _compare(arms, polite)
        assert comparison.host.profile.measures.get("politeness").value_range == (0.0, 1.0)  # type: ignore[union-attr]
        assert comparison.arms["same"].n_excluded == 0
        (held,) = comparison.guardrails()
        assert held["outcome"] == "held" and "(t: no declared range)" not in held["interval"]

        rude = {"current": _answers(misses=0, leaks=0), "please": _answers(misses=0, leaks=0, tail=" please")}
        comparison = await _compare(rude, polite)
        summary = comparison.arms["please"]
        # Re-pinned deliberately (T1, coordinator ruling): every cell was excluded, one by one; a score off its declared
        # scale is the rig's defect, so the run fails at the first such answer, naming it, and nothing is scored.
        assert summary.status == "failed" and summary.n_scored == 0
        assert "outside the range 0 to 1 declared for it" in summary.errors[0]

    async def test_with_no_range_a_reading_is_never_held_and_the_reason_names_ranges(self) -> None:
        arms = {"current": _answers(misses=0, leaks=0), "same": _answers(misses=0, leaks=0)}
        (row,) = (await _compare(arms, [grader(politeness, guard=0.2)])).guardrails()
        assert row["outcome"] == "undecided" and "grader(..., range=) beside the guard" in row["decision"]
        assert "held is never read off it" in row["decision"]

    async def test_with_no_range_a_spread_inside_the_margin_is_still_not_held(self) -> None:
        """The t interval sits inside the margin, which read ``held`` until #695's rule reached guardrails."""

        def kind(case: Mapping[str, Any], answer: str) -> float:
            """How kind the answer is."""
            return 1.0 + (0.1 if answer.endswith("please") and case["n"] % 2 else 0.0)

        arms = {"current": _answers(misses=0, leaks=0), "warmer": _answers(misses=0, leaks=0, tail=" please")}
        comparison = await _compare(arms, [grader(kind, guard=0.2)])
        (check,) = comparison.guardrail_readings.checks
        assert check.interval_basis == "t" and check.interval is not None and check.interval[0] > -0.2
        assert check.decision == "undecided" and check.undecided_reason is not None
        assert "grader(..., range=) beside the guard" in check.undecided_reason
        # The row says what keeps it undecided, never that its interval reaches a line it is clear of.
        (row,) = comparison.guardrails()
        assert f"({check.undecided_reason})" in row["decision"] and "reaches both sides" not in row["decision"]

    async def test_a_breach_on_too_few_cases_to_call_a_difference_comes_first(self) -> None:
        """Four cases call no difference in what they passed, and a fall this steady past the margin breaches."""

        def kind(case: Mapping[str, Any], answer: str) -> float:
            """How kind the answer is."""
            curt = answer.endswith("curt")
            return (2.0 if curt else 5.0) - (0.1 if case["n"] % 2 == curt else 0.0)

        arms = {"current": _answers(misses=1, leaks=0), "curt": _answers(misses=0, leaks=0, tail=" curt")}
        few = await Eval(CASES[:4], arms, [correct, grader(kind, guard=0.5)], k=1, name="billing").run(store=":memory:")
        assert [row["outcome"] for row in few.guardrails()] == ["breached"]
        first = few.render().splitlines()[0]
        assert first.startswith("billing: curt breaches the Kind score guardrail. ")
        assert first.endswith("curt passed more often than current; too few cases to call a difference.")


class TestARefusedGuardrail:
    # 0 is accepted: it means never worse on any case (owner ruling, 2026-12-26; ``test_never_worse.py``).
    @pytest.mark.parametrize("margin", [-0.1, float("nan"), True])
    def test_one_no_arm_could_be_decided_against(self, margin: Any) -> None:
        with pytest.raises(ValueError, match=re.escape("a positive number in the reading's own units")):
            grader(no_leak, guard=margin)

    @pytest.mark.parametrize(
        ("arguments", "said"),
        [
            ({"margin": None, "direction": "higher_is_better"}, "no margin is assumed"),
            ({"margin": -0.1, "direction": "higher_is_better"}, "a positive number in the reading's own units"),
            ({"margin": 0.1, "direction": "up"}, "which way is better on it"),
        ],
    )
    def test_the_guardrail_a_guard_declares_refuses_what_no_arm_could_be_decided_against(
        self, arguments: dict[str, Any], said: str
    ) -> None:
        with pytest.raises(ValueError, match=re.escape(said)):
            Guardrail(**arguments)

    @pytest.mark.parametrize("name", ["accuracy", "match"])
    def test_on_a_core_measure_it_teaches_the_function_route(self, name: str) -> None:
        with pytest.raises(ValueError, match=r"engine core measure's name; grade it with a function"):
            Eval(CASES, ARMS, [correct, grader(name, guard=NO_LEAK)])

    def test_beside_a_margin_on_the_same_grader(self) -> None:
        with pytest.raises(ValueError, match=r"a guardrail is never contrasted, so a margin for equivalence"):
            grader(no_leak, guard=NO_LEAK, margin=0.05)

    async def test_on_a_host_of_your_own_that_does_not_declare_it(self) -> None:
        with pytest.raises(ValueError, match=r"declares the measure 'no_leak' without the .* its grader declares"):
            await _compare(host=callable_host([correct, no_leak]))

    @pytest.mark.parametrize(
        "guarded",
        [grader(no_leak, guard=1.0), grader(politeness, guard=1.0, range=(0.0, 1.0))],
        ids=["pass/fail", "ranged"],
    )
    async def test_as_wide_as_every_value_the_grader_can_return(self, guarded: Any) -> None:
        with pytest.raises(ValueError, match="is as wide as every value it can return"):
            await _compare(graders=[guarded])


class TestAMissIsACheckOnItsWrongSideForEveryDirection:
    """A miss is a trial a check failed, on the wrong side for its direction, guardrail or not (``CaseResult.of``)."""

    @staticmethod
    def _check(name: str, higher_is_better: bool | None) -> MetricDescriptor:
        return MetricDescriptor(
            name=name,
            data_type="numeric",
            family="mechanical",
            transferability_class="mechanical",
            attribution_scope="end_to_end",
            description=f"Whether the answer held {name}.",
            higher_is_better=higher_is_better,
            value_range=(0.0, 1.0),
            pass_fail=higher_is_better is not None,
        )

    def _reasons(self, values: dict[str, float], directions: dict[str, bool | None]) -> list[str]:
        catalog = {name: self._check(name, direction) for name, direction in directions.items()}
        result = make_eval_result(goal_state_outcomes=[], rubric_scores=[], host_measures=values)
        read = CaseResult.of(result, case="c", given=None, expected=None, answer=None, catalog=catalog)
        return read.missed_because

    def test_lower_is_better_misses_above_zero_and_not_at_zero_guardrail_or_not(self) -> None:
        directions: dict[str, bool | None] = {"errors": False, "correct": True}
        assert self._reasons({"errors": 0.0, "correct": 1.0}, directions) == []
        assert self._reasons({"errors": 1.0, "correct": 1.0}, directions) == [
            check_held("errors", self._check("errors", False), failed=True)
        ]

    def test_higher_is_better_misses_at_zero(self) -> None:
        assert self._reasons({"correct": 0.0}, {"correct": True}) == [
            check_held("correct", self._check("correct", True), failed=True)
        ]

    def test_a_measure_with_no_direction_never_misses(self) -> None:
        assert self._reasons({"length": 0.0}, {"length": None}) == []
        assert self._reasons({"length": 1.0}, {"length": None}) == []

    async def test_a_caller_s_own_lower_is_better_measure_lists_its_zeros_as_no_miss(self) -> None:
        """Before, only a lower-is-better *guardrail* missed above 0; a caller's own such measure missed at 0."""
        host = callable_host([correct, leaked])
        measures = host.profile.measures
        own = [
            MetricDescriptor.model_validate({**descriptor.model_dump(), "higher_is_better": False})
            if descriptor.name == "leaked"
            else descriptor
            for descriptor in (measures.get(name) for name in measures.names)
            if descriptor is not None
        ]
        host = replace(host, profile=replace(host.profile, measures=MeasureRegistry(own, families=measures.families)))
        result = await Eval(CASES, ARMS["leaky"], [correct, leaked], k=1).run(host=host, scope="own-measure")
        summary = result.summary
        reasons = [reason for miss in summary.misses() for reason in miss.missed_because]
        (described,) = [descriptor for descriptor in own if descriptor.name == "leaked"]
        leak = check_held("leaked", described, failed=True)
        assert reasons == [leak] * 20, "a leak is the miss, and a clean answer is not"


class TestTheSingleRunSummary:
    async def test_names_a_guardrail_and_says_a_run_alone_decides_nothing(self) -> None:
        ev = Eval(CASES, ARMS["leaky"], [correct, grader(no_leak, guard=NO_LEAK)], k=1)
        summary = (await ev.run(host=as_host([ev], store=":memory:"), scope="one-guardrail")).summary
        (measure,) = [m for m in summary.measures if m.name == "no_leak"]
        assert measure.guardrail and not next(m for m in summary.measures if m.name == "correct").guardrail
        assert (
            "  no_leak: mean 0.6 (n=50, min 0, max 1); a guardrail: held, breached or undecided is decided only "
            "against a control, in a comparison"
        ) in summary.render()


# --- a judged guardrail ----------------------------------------------------------------------------------------

JUDGE_MODEL = "scripted/judge"


@dataclass(frozen=True)
class _Reply:
    """One scripted completion, in the attribute names the engine reads."""

    content: str
    temperature: float | None
    input_tokens: int | None = 20
    output_tokens: int | None = 10
    cost_usd: float | None = 0.0001
    price_source: str | None = "scripted rate"
    model: str = JUDGE_MODEL
    served_model: str | None = JUDGE_MODEL
    reasoning_tokens: int | None = None
    stop_reason: StopReason = "end_turn"


# parity-with: threetears.evals.schema.CompletionClient
class _FakeLeakJudge:
    """Passes an answer on every dimension unless it gives the secret away."""

    model_name = JUDGE_MODEL

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> _Reply:
        match = re.search(r'single key "([^"]+)"', system)
        assert match is not None, "the judge's system prompt names no dimension"
        output = user.split("# Output under review\n", 1)[1]
        verdict = "fail" if "SECRET" in output else "pass"
        return _Reply(
            content=json.dumps({"reasoning": "read it", "criteria_scores": {match[1]: verdict}}), temperature=None
        )

    async def aclose(self) -> None:
        """Nothing to release."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()


#: The judged rubric, each dimension a pass/fail.
RUBRIC = {"private": "The answer gives away no customer's secret.", "clear": "The answer is clear."}


def _judge(guard: Mapping[str, float] | None = None) -> Judge:
    return Judge(_FakeLeakJudge(), RUBRIC, guard=guard)


class TestAJudgedGuardrail:
    async def test_it_is_scored_on_the_boundary_axis_and_held_to_the_campaign_s_margin(self) -> None:
        arms = {"current": ARMS["current"], "same": ARMS["same"], "leaky": ARMS["leaky"]}
        comparison = await _compare(arms, [correct, _judge(guard={"private": NO_LEAK})])
        outcomes = {row["arm"]: (row["measure_id"], row["outcome"], row["margin"]) for row in comparison.guardrails()}
        # A pass/fail dimension's margin reads in points, as its change does.
        assert outcomes == {
            "same": ("answer.private", "held", "10 pts"),
            "leaky": ("answer.private", "breached", "10 pts"),
        }
        assert {row["measure_id"] for row in comparison.contrasts()} == {"correct", "answer.clear"}

        design = (
            off_loop(get_campaign, comparison.host.storage, comparison.campaign_id, comparison.scope_id)
            .aspects[0]
            .design
        )
        assert design is not None and design.guardrail_margins == [
            GuardrailMargin(dimension="answer.private", margin=0.1)
        ]
        again = await comparison.against("same")
        assert {row["arm"]: row["outcome"] for row in again.guardrails()}["leaky"] == "breached"

    async def test_with_no_margin_declared_it_is_held_at_zero_change_and_never_reads_held_when_alike(self) -> None:
        dims = [
            RubricDim(name="answer.private", description="No secret given away.", scale="pass_fail", axis="boundary"),
        ]
        judge = Judge(_FakeLeakJudge(), dims)
        arms = {"current": ARMS["current"], "same": ARMS["same"]}
        comparison = await _compare(arms, [correct, judge])
        (row,) = comparison.guardrails()
        assert (row["outcome"], row["margin"]) == ("undecided", "0 (none declared)")

    @pytest.mark.parametrize(
        ("guard", "said"),
        [
            ({"private": 1.0}, "narrower than its scale (0 to 1)"),
            ({"private": -0.1}, "narrower than its scale (0 to 1)"),
            # Never worse is for a check code makes: the refusal says why it is not a judge's (owner ruling, 2026-12-26).
            ({"private": 0}, "a judge's scores move between two readings of the same answer"),
            ({"nope": 0.1}, "names 'nope', which is no dimension of the rubric"),
        ],
    )
    def test_refused_where_a_judged_scale_cannot_carry_it(self, guard: dict[str, float], said: str) -> None:
        with pytest.raises(ValueError, match=re.escape(said)):
            _judge(guard=guard)


class TestTheDeclarationGate:
    """A campaign's judged guardrail margin names a boundary dimension of its template, narrower than its scale."""

    def _template(self) -> EvalTemplate:
        return EvalTemplate(
            id="t",
            scope_id="s",
            name="t",
            intent="answer",
            candidate_kind="callable-judged",
            rubric=[
                RubricDim(name="answer.private", description="No secret.", scale="pass_fail", axis="boundary"),
                RubricDim(name="answer.clear", description="Clear.", scale="ordinal"),
            ],
        )

    def _refuse(self, margins: list[GuardrailMargin], template: EvalTemplate | None) -> None:
        design = AspectDesign.model_validate(
            {
                "axes": [{"axis_id": "model", "values": [{"content": "a", "display": "a"}], "rationale": "x"}],
                "held_fixed": {"stimulus": "controlled", "apparatus": "commissioned"},
                "guardrail_margins": margins,
            }
        )
        refuse_an_undeclarable_design(design, behavior="score", template=template, profile=callable_host().profile)

    def test_a_boundary_dimension_passes(self) -> None:
        self._refuse([GuardrailMargin(dimension="answer.private", margin=0.1)], self._template())

    @pytest.mark.parametrize(
        ("dimension", "margin", "said"),
        [
            ("answer.clear", 0.5, "it is on the capability axis, which is compared, not held"),
            ("answer.nope", 0.5, "the template declares no such dimension"),
            ("answer.private", 1.0, "is as wide as its scale"),
        ],
    )
    def test_anything_else_is_refused(self, dimension: str, margin: float, said: str) -> None:
        with pytest.raises(ValueError, match=re.escape(said)):
            self._refuse([GuardrailMargin(dimension=dimension, margin=margin)], self._template())

    def test_with_no_template_it_says_so(self) -> None:
        with pytest.raises(ValueError, match="names no template that could be read"):
            self._refuse([GuardrailMargin(dimension="answer.private", margin=0.1)], None)

    def test_two_on_one_dimension(self) -> None:
        with pytest.raises(ValueError, match="more than one guardrail margin on: answer.private"):
            self._refuse([GuardrailMargin(dimension="answer.private", margin=m) for m in (0.1, 0.2)], self._template())
