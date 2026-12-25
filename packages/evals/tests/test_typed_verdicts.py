"""Typed verdicts (#700): every verdict a report prints is a typed value first, and a gate reads only those.

A report's ``verdicts`` carry each contrast against the control, guardrail and bar reading as a
:class:`~threetears.evals.analysis.Verdict` — outcome, structured reason, margin and its source, materiality, the
guardrail flag — and the table cells a person reads are each one's ``words``, rendered from it. A program branches
on the outcome, never on the prose (the examples used to parse it with ``startswith``).

The gate (:func:`~threetears.evals.analysis.gate_verdicts`, :meth:`~threetears.evals.Result.gate`) fails on
the outcomes a caller names, by default a regression, a breached guardrail and an undecided guardrail, and never
passes an undecided verdict, nor one read past the looks its design plans.

Mutations that turn this file red: printing a verdict cell not taken from its typed verdict; a verdict whose outcome
is another kind's; a gate that passes with an undecided verdict, or with no verdict; a default that does not fail on a
breached or undecided guardrail; a reading filter that drops nothing; a drop shown inside the margin that fails, or one
not shown inside it that passes; a pass over a spent plan of looks; a strong-evidence bar that several arms share.
"""

from __future__ import annotations

import random
from collections.abc import Mapping
from typing import Any

import pytest

from threetears.evals import Eval, Result, grader
from threetears.evals.storage import InMemoryDocumentStore

from threetears.evals.analysis import TableBlock, Verdict, create_campaign, gate_verdicts
from threetears.evals.analysis.gate import DEFAULT_FAIL_ON
from threetears.evals.analysis.gate import GATE_TOKENS, GateToken
from threetears.evals.analysis.gate import parse_fail_on
from threetears.evals.quick import (
    EXIT_GATE_FAILED,
    EXIT_OK,
    EXIT_REFUSED,
    as_host,
    run_cli,
)
from threetears.evals.kernel.declaration import RateDrop
from packages.evals.tests.campaign_moment_support import ACCURACY, BEFORE, Launch, Moment, campaign_at
from packages.evals.tests.off_loop import off_loop

CASES = [{"n": index} for index in range(48)]


def correct(case: Mapping[str, Any], answer: str) -> bool:
    """Whether the answer is right."""
    return answer == "right"


def _score(case: Mapping[str, Any], answer: str) -> float:
    """The same check read as a score, which the bet that leans the way the question asks reads."""
    return float(answer == "right")


def _score_again(case: Mapping[str, Any], answer: str) -> float:
    """A second score, which reads each answer as the first does."""
    return float(answer == "right")


def _answers(wrong_below: int) -> Any:
    async def candidate(case: Mapping[str, Any]) -> str:
        return "wrong" if case["n"] < wrong_below else "right"

    return candidate


async def _compare(arms: Mapping[str, int], *, scope: str = "typed") -> Result:
    """Compare the arms, each wrong on its first cases, the first named the control."""
    runners = {name: _answers(wrong) for name, wrong in arms.items()}
    return await Eval(CASES, runners, [correct], k=1, name=" vs ".join(runners)).run(store=":memory:", scope=scope)


async def _guarded(cases: list[dict[str, Any]], arms: Mapping[str, Any], scope: str) -> Result:
    """Compare the arms graded by ``correct`` and the ``no_leak`` guardrail, held to a 0.1 margin."""
    ev = Eval(cases, arms, [correct, grader(no_leak, guard=0.1)], k=1, name=" vs ".join(arms))
    return await ev.run(store=":memory:", scope=scope)


def _verdict(kind: str, outcome: str, **fields: Any) -> Verdict:
    base: dict[str, Any] = {
        "reason": "separated" if kind == "contrast" else "interval_straddles",
        "reading": "measure",
        "name": "correct",
        "heading": "Correct score",
        "arm": "candidate=new",
        "variant_key": "v",
        "apparatus_class_id": "a",
        "control": None if kind == "bar" else "candidate=current",
        "threshold": 0.9 if kind == "bar" else None,
        "guardrail": kind == "guardrail",
        "words": outcome,
    }
    base.update(fields)
    return Verdict(kind=kind, outcome=outcome, **base)  # type: ignore[arg-type]


class TestTheReportCarriesTypedVerdicts:
    async def test_each_contrast_row_prints_the_words_of_its_typed_verdict(self) -> None:
        comparison = await _compare({"current": 0, "worse": 30, "same": 0})
        table = next(b for b in comparison.report.blocks if isinstance(b, TableBlock) and b.name == "comparisons")
        typed = comparison.verdicts(kind="contrast")
        # A decided contrast's cell says it by its luck, as the luck column beside it does, then when it was decided: two
        # versions over evidence of 41 is a luck of 4.9%, at most, over every read. An
        # undecided one the bet read says what it comes to by its luck too, in the words of its sentence.
        assert [(verdict.arm, verdict.words) for verdict in typed] == [
            ("same", "no clear difference between same and current"),
            ("worse", "worse shown worse than current, decided at 11 cases when the evidence reached 41"),
        ]
        assert [row["verdict"] for row in table.values()] == [
            "no clear difference between same and current",
            "shown worse, decided at 11 cases when the evidence reached 41",
        ]
        by_arm = {verdict.arm: verdict for verdict in typed}
        assert (by_arm["worse"].outcome, by_arm["worse"].reason) == ("regressed", "separated")
        assert by_arm["same"].outcome in ("not_separated", "untested")
        assert by_arm["same"].reason in ("no_margin", "untestable")
        assert all(not verdict.guardrail and verdict.control == "current" for verdict in typed)

    async def test_contrasts_rows_carry_the_typed_outcome_beside_the_words(self) -> None:
        comparison = await _compare({"current": 0, "worse": 30})
        (row,) = comparison.contrasts("correct")
        assert row["outcome"] == "regressed" and row["verdict"] == (
            "worse shown worse than current, decided at 9 cases when the evidence reached 21"
        )
        assert comparison.verdicts("Correct score") == comparison.verdicts("correct")
        assert comparison.verdicts("correct", kind="guardrail") == []

    def test_an_outcome_of_another_kind_is_refused(self) -> None:
        with pytest.raises(ValueError, match="a guardrail verdict cannot be 'regressed'"):
            _verdict("guardrail", "regressed")
        with pytest.raises(ValueError, match="flagged guardrail exactly when"):
            _verdict("contrast", "improved", guardrail=True)


class TestTheGate:
    def test_the_default_fails_on_a_regression_or_strong_evidence_of_one_a_breach_and_an_undecided_guardrail(
        self,
    ) -> None:
        assert DEFAULT_FAIL_ON == ("regressed", "strong-evidence-worse", "breached", "undecided-guardrail")
        for failing in (
            _verdict("contrast", "regressed"),
            _verdict("contrast", "not_separated", reason="no_margin", strong_evidence_worse=True),
            _verdict("guardrail", "breached", reason="beyond_margin"),
            _verdict("guardrail", "undecided"),
        ):
            result = gate_verdicts([_verdict("contrast", "improved"), failing])
            assert (result.outcome, result.failed, result.passed) == ("failed", True, False)
            assert result.failures == (failing,)

    def test_an_undecided_verdict_it_does_not_fail_on_is_never_a_pass(self) -> None:
        result = gate_verdicts([_verdict("contrast", "improved"), _verdict("contrast", "not_separated")])
        assert (result.outcome, result.failed, result.passed) == ("undecided", False, False)
        assert "which is not a pass" in result.render()
        nothing = gate_verdicts([])
        assert (nothing.outcome, nothing.passed) == ("undecided", False)

    def test_it_passes_only_when_every_verdict_is_decided_and_none_fails(self) -> None:
        result = gate_verdicts(
            [
                _verdict("contrast", "equivalent", reason="inside_margin"),
                _verdict("guardrail", "held", reason="within_margin"),
                _verdict("bar", "cleared", reason="interval_clears"),
            ]
        )
        assert (result.outcome, result.passed) == ("passed", True)

    def test_naming_not_separated_requires_every_arm_be_shown_improved_or_equivalent(self) -> None:
        verdicts = [_verdict("contrast", "not_separated", reason="no_margin")]
        assert gate_verdicts(verdicts, fail_on=["not-separated"]).outcome == "failed"
        assert gate_verdicts(verdicts, fail_on=["regressed"]).outcome == "undecided"

    def test_strong_evidence_of_a_regression_stays_undecided_for_a_gate_that_fails_on_the_proof_alone(self) -> None:
        verdicts = [_verdict("contrast", "not_separated", reason="no_margin", strong_evidence_worse=True)]
        assert gate_verdicts(verdicts, fail_on=["regressed"]).outcome == "undecided"
        assert gate_verdicts(verdicts, fail_on=["not-separated"]).outcome == "failed"

    @pytest.mark.parametrize(
        ("wrong", "exits"),
        [
            pytest.param({"v2": 6}, EXIT_GATE_FAILED, id="strong"),
            pytest.param({"v2": 4}, EXIT_OK, id="moderate"),
            pytest.param({"v2": 0}, EXIT_OK, id="a-tie"),
            pytest.param({"v2": 6, "v3": 0}, EXIT_GATE_FAILED, id="strong-on-one-arm-of-two"),
        ],
    )
    async def test_the_exit_code_agrees_with_the_advice_the_print_opens_on(
        self, wrong: dict[str, int], exits: int
    ) -> None:
        """On a score, a build is not green under "keep v1" and strong evidence that v2 is worse, though the proof is not
        in: the gate read the proof alone and passed it. Advice to keep on weaker evidence, a tie's among it, fails
        nothing."""
        arms = {name: _answers(count) for name, count in {"v1": 0, **wrong}.items()}
        scored = [grader(_score, range=(0.0, 1.0))]
        result = await Eval(CASES[:20], arms, scored, k=1, name="shipping", question="Is v2 better than v1?").run(
            store=":memory:"
        )

        assert {verdict.outcome for verdict in result.report.verdicts} == {"not_separated"}, "nothing is proven"
        printed = result.render()
        assert printed.splitlines()[0].startswith("shipping: Advice: keep v1.")
        assert result.exit_code() == exits
        why = result.why_failed()
        if exits == EXIT_GATE_FAILED:
            assert "that v2 is worse is strong (24)" in printed
            assert why is not None and why.endswith("The gate failed on it.")
            assert "with strong evidence that it is worse" in result.gate().render()
        else:
            assert why is None

    async def test_each_arm_compared_raises_the_evidence_a_build_fails_on(self) -> None:
        """On a score, evidence reaches ten by luck one time in ten, for each arm: over two arms a build that failed at ten
        would fail on luck one time in five."""
        for others, word, exits in (({}, "strong", EXIT_GATE_FAILED), ({"v3": 0}, "moderate", EXIT_OK)):
            arms = {name: _answers(count) for name, count in {"v1": 0, "v2": 5, **others}.items()}
            scored = [grader(_score, range=(0.0, 1.0))]
            result = await Eval(CASES[:20], arms, scored, k=1, name="arms", question="Is v2 better than v1?").run(
                store=":memory:"
            )

            assert f"that v2 is worse is {word} (13)" in result.render(), "graded by the count its luck uses"
            assert result.exit_code() == exits, others

    @pytest.mark.parametrize("question", [None, "Is v2 better than v1?"], ids=["no question", "a question"])
    @pytest.mark.parametrize("graders", [1, 2])
    async def test_a_build_fails_on_strong_evidence_exactly_where_the_print_calls_it_strong(
        self, question: str | None, graders: int
    ) -> None:
        """The word and the gate read one count, so no build fails on evidence its print calls moderate, and none passes on
        evidence it calls strong. With no question a score's evidence is counted once for each side and each reading."""
        seen = set()
        for wrong in (4, 5, 6):
            arms = {"v1": _answers(0), "v2": _answers(wrong)}
            scored = [grader(one, range=(0.0, 1.0)) for one in (_score, _score_again)[:graders]]
            result = await Eval(CASES[:20], arms, scored, k=1, name="arms", question=question).run(store=":memory:")

            assert {verdict.outcome for verdict in result.report.verdicts} == {"not_separated"}, "nothing is proven"
            strong = "v2 is worse is strong" in result.render()
            assert (result.exit_code() == EXIT_GATE_FAILED) == strong, (wrong, result.render())
            seen.add(strong)
        assert seen == {True, False} or (question is None and graders == 2), "the control: the word turns within these"

    @pytest.mark.parametrize(
        ("wrong", "outcome", "said", "exits"),
        [
            pytest.param({"v2": 6}, "regressed", "worse than v1, decided at", EXIT_GATE_FAILED, id="proven"),
            pytest.param({"v2": 5}, "not_separated", "that v2 is worse is strong (11)", EXIT_OK, id="strong"),
            pytest.param({"v2": 6, "v3": 0}, "not_separated", "that v2 is worse is strong (21)", EXIT_OK, id="of-two"),
        ],
    )
    async def test_a_yes_no_reading_fails_the_build_on_its_verdict_alone(
        self, wrong: dict[str, int], outcome: str, said: str, exits: int
    ) -> None:
        """A yes/no question's bet leans no way, so six cases that all go against v2 are a verdict of worse where a score
        only has strong evidence, and it is the verdict that fails the build (owner ruling, 2026-12-24). Strong evidence
        short of it does not: that would fail builds of versions that behave alike more often than the verdict does.
        Against two arms the verdict needs twice the evidence, 40."""
        arms = {name: _answers(count) for name, count in {"v1": 0, **wrong}.items()}
        result = await Eval(CASES[:20], arms, [correct], k=1, name="shipping", question="Is v2 better than v1?").run(
            store=":memory:"
        )
        by_arm = {verdict.arm: verdict for verdict in result.report.verdicts}
        assert by_arm["v2"].outcome == outcome and not by_arm["v2"].strong_evidence_worse
        printed = result.render()
        assert printed.splitlines()[0].startswith("shipping: Advice: keep v1.")
        assert said in printed
        assert result.exit_code() == exits

    def test_every_bar_outcome_short_of_a_decision_counts_as_an_undecided_bar(self) -> None:
        for outcome in ("undecided", "no_interval", "no_data"):
            short = [_verdict("bar", outcome)]
            assert gate_verdicts(short, fail_on=["undecided-bar"]).outcome == "failed"
            assert gate_verdicts(short, fail_on=["missed"]).outcome == "undecided"
        missed = [_verdict("bar", "missed", reason="interval_misses")]
        assert gate_verdicts(missed, fail_on=["missed"]).outcome == "failed"
        assert gate_verdicts(missed, fail_on=["undecided-bar"]).outcome == "passed"
        assert gate_verdicts([_verdict("contrast", "improved")], fail_on=list(GATE_TOKENS)).outcome == "passed"

    def test_a_reading_filter_gates_only_those_readings_and_refuses_an_unknown_one(self) -> None:
        verdicts = [_verdict("contrast", "regressed", name="cost", heading="Cost"), _verdict("contrast", "improved")]
        assert gate_verdicts(verdicts, readings=["correct"]).outcome == "passed"
        assert gate_verdicts(verdicts, readings=["Cost"]).outcome == "failed"
        with pytest.raises(ValueError, match="no verdict is on 'latency'"):
            gate_verdicts(verdicts, readings=["latency"])

    def test_fail_on_names_are_tokens(self) -> None:
        assert parse_fail_on("breached, regressed,breached") == ("regressed", "breached")
        with pytest.raises(ValueError, match="'regresed' is no outcome a gate fails on"):
            parse_fail_on("regresed")
        with pytest.raises(ValueError, match="name at least one outcome"):
            parse_fail_on(" , ")
        assert set(DEFAULT_FAIL_ON) <= set(GATE_TOKENS)

    def test_a_drop_shown_inside_the_margin_the_campaign_accepts_fails_nothing_and_one_not_shown_inside_it_does(
        self,
    ) -> None:
        """Owner ruling, 2026-12-24: shown worse and shown within the accepted margin does not fail a build, and the page
        says "within the margin". A drop that is not shown inside it still fails."""

        def read(margin: float | None) -> tuple[Moment, Verdict]:
            moment = campaign_at([Launch("production", [6] * 20, k=6), Launch("v2", [5] * 20, k=6)], margin=margin)
            (verdict,) = moment.verdicts
            assert moment.row().reading == "worse", "shown worse, whatever the margin"
            return moment, verdict

        inside, accepted = read(40.0)
        assert inside.row().within_margin
        assert (accepted.outcome, accepted.reason, accepted.shown_worse) == ("equivalent", "inside_margin", True)
        assert (accepted.margin, accepted.margin_source) == (0.4, "campaign")
        assert accepted.words == "v2 shown worse than production, within the margin (margin 40 pts)"
        gate = gate_verdicts([accepted])
        assert gate.outcome == "passed"
        assert "accepted: Reply total check: v2 shown worse than production, within the margin" in gate.render()

        for margin in (None, 10.0, 20.0):
            moment, dropped = read(margin)
            assert not moment.row().within_margin
            assert (dropped.outcome, dropped.reason, dropped.shown_worse) == ("regressed", "separated", False)
            assert "within the margin" not in dropped.words
            assert gate_verdicts([dropped]).outcome == "failed"

    @pytest.mark.parametrize("two_checks", [False, True], ids=["one check", "two checks"])
    @pytest.mark.parametrize("fail_on", [DEFAULT_FAIL_ON, ("regressed", "not-separated", "untested")], ids=str)
    def test_a_growing_drop_passes_a_gate_until_it_is_past_the_margin_and_never_again_after(
        self, fail_on: tuple[GateToken, ...], two_checks: bool
    ) -> None:
        """A drop too small to be shown worse, and shown inside the margin accepted, passes as one shown worse inside it
        does: a gate that left the smaller one undecided would ask more of the version that lost less."""
        launched = Launch("production", [6] * 20, k=6)
        drops = [(0, 0), (2, 1), (5, 1), (10, 1), (20, 1), (12, 2), (20, 2), (20, 3), (20, 4)]
        moments = [
            campaign_at(
                [launched, Launch("v2", [6 - by] * cases + [6] * (20 - cases), k=6)],
                margin=40.0,
                planned=1,
                two_checks=two_checks,
            )
            for cases, by in drops
        ]
        outcomes = [
            gate_verdicts([one for one in moment.verdicts if one.kind == "contrast"], fail_on=fail_on).outcome
            for moment in moments
        ]
        assert outcomes == ["passed"] * 6 + ["failed"] * 3
        assert [moment.row().reading for moment in moments[:4]] == ["within_margin"] * 3 + ["worse"]

    def test_with_no_plan_a_drop_on_a_score_is_shown_inside_its_margin_only_at_what_that_look_may_spend(self) -> None:
        """Each look has its own chance to show a drop inside the margin by luck, so each spends a part of the 5%, as it
        does for a drop shown worse. Read at the whole 5% each time, the fifth look would accept this one."""
        drops = [4, 3, 4, 3, 4]
        looks = [
            launch
            for index, missed in enumerate(drops)
            for launch in (
                Launch("production", [1] * 20, at=60.0 * index, starts=20 * index),
                Launch("v2", [0] * missed + [1] * (20 - missed), at=60.0 * index, starts=20 * index),
            )
        ]
        fifth = campaign_at(looks, primary=[ACCURACY], scored=0.25)
        score = fifth.comparison(name=ACCURACY)
        assert score.equivalence_p_adjusted is not None and score.equivalence_p_adjusted < 0.05
        assert (score.verdict, score.within_margin) == ("regressed", False)
        assert gate_verdicts(fifth.verdicts).outcome == "failed"

        missed = sum(drops)
        once = [Launch("production", [1] * 100), Launch("v2", [0] * missed + [1] * (100 - missed))]
        read_once = campaign_at(once, primary=[ACCURACY], scored=0.25, planned=1)
        score = read_once.comparison(name=ACCURACY)
        assert (score.verdict, score.within_margin) == ("regressed", True), "one planned look spends the whole 5%"
        assert gate_verdicts(read_once.verdicts).outcome == "passed"

    @pytest.mark.parametrize(
        ("drawn", "second"),
        [(21927, ("regressed", "failed")), (1349, ("not_separated", "undecided"))],
        ids=["shown worse at the second look", "not shown worse at it"],
    )
    def test_with_no_plan_a_drop_as_big_as_the_margin_is_accepted_at_no_look_for_one_good_draw(
        self, drawn: int, second: tuple[str, str]
    ) -> None:
        """The version truly loses the 20 points accepted, a case in five, and every look adds twenty cases. Read at 95%
        whatever had been read before, the second look showed the drop inside the margin and passed the gate, and every
        look after it failed the same version."""
        luck = random.Random(drawn)
        lost = [int(luck.random() < 0.2) for _ in range(160)]

        def read(looks: int) -> tuple[bool, str, str]:
            launches = [
                launch
                for at in range(looks)
                for launch in (
                    Launch("production", [1] * 20, at=60.0 * at, starts=20 * at),
                    Launch("v2", [1 - one for one in lost[20 * at : 20 * at + 20]], at=60.0 * at, starts=20 * at),
                )
            ]
            moment = campaign_at(launches, margin=20.0)
            (verdict,) = [one for one in moment.verdicts if one.kind == "contrast"]
            return moment.row().within_margin, verdict.outcome, gate_verdicts([verdict]).outcome

        assert read(2) == (False, *second)
        assert read(3) == read(8) == (False, "regressed", "failed")

    def test_an_accepted_drop_says_when_its_margin_came_after_the_results_and_which_floor_it_breaks(self) -> None:
        """Both are disclosed beside a pass, and neither fails it."""

        def accepted(*floors: RateDrop, declared: float = BEFORE) -> str:
            launches = [Launch("production", [6] * 20, k=6), Launch("v2", [3] * 20, k=6)]
            moment = campaign_at(launches, margin=80.0, floors=floors, aspects={"billing": declared})
            gate = gate_verdicts([one for one in moment.verdicts if one.kind == "contrast"])
            assert gate.outcome == "passed"
            return gate.render().splitlines()[-1]

        said = "  accepted: Reply total check: v2 shown worse than production, within the margin (margin 80 pts)"
        assert accepted() == accepted(RateDrop(max_points=75)) == said
        assert accepted(RateDrop(max_points=10)) == f"{said}; it breaks the 10-point floor"
        late = accepted(RateDrop(max_points=10), declared=30.0)
        assert late == f"{said}, a margin set after the results; it breaks the 10-point floor"

    def test_a_drop_not_shown_worse_says_a_late_margin_and_a_broken_floor_beside_its_pass_too(self) -> None:
        """A pass inside the margin rests on that margin whether or not the drop is called worse."""

        def said(moment: Moment) -> list[str]:
            (verdict,) = [one for one in moment.verdicts if (one.kind, one.arm) == ("contrast", "v2")]
            assert (verdict.outcome, verdict.shown_worse) == ("equivalent", False)
            gate = gate_verdicts([verdict])
            assert gate.outcome == "passed"
            return [line for line in gate.render().splitlines() if "accepted" in line]

        def passing(count: int) -> list[int]:
            return [int(case < count) for case in range(20)]

        smaller = [Launch("production", passing(14)), Launch("v2", passing(9))]
        assert said(campaign_at(smaller, margin=80.0)) == [], "a margin set in time and no floor broken say nothing"
        accepted = "  accepted: Reply total check: v2 against production no worse than the margin (margin 80 pts)"
        late = campaign_at(smaller, margin=80.0, aspects={"billing": 30.0})
        assert said(late) == [f"{accepted}, a margin set after the results"]

        others = [Launch(f"v{at}", passing(14)) for at in range(3, 7)]
        five = [Launch("production", passing(14)), Launch("v2", passing(6)), *others]
        broken = campaign_at(five, margin=80.0, planned=3, floors=[RateDrop(max_points=5)])
        (floor,) = [one for one in broken.readings.floors if one.arm_label == "v2"]
        assert floor.status == "broken"
        assert said(broken) == [f"{accepted}; it breaks the 5-point floor"]

    def test_a_gate_over_several_aspects_names_the_one_each_line_is_of(self) -> None:
        launches = [Launch("production", [6] * 20, "billing", k=6), Launch("v2", [4] * 20, "billing", k=6)]
        one = gate_verdicts(campaign_at(launches).verdicts).render()
        assert "failed: Reply total check: v2 shown worse than production" in one, "one aspect needs no name"

        level = [Launch("production", [6] * 20, "tone", k=6), Launch("v2", [6] * 20, "tone", k=6)]
        both = campaign_at([*launches, *level], aspects={"billing": BEFORE, "tone": BEFORE})
        gate = gate_verdicts(both.verdicts)
        assert "failed: Reply total check on billing: v2 shown worse than production" in gate.render()
        assert "undecided: Reply total check on tone, v2 vs production:" in gate.render()

    @pytest.mark.parametrize("passes", [[6] * 20, [5] * 20], ids=["level", "worse"])
    def test_a_gate_over_a_spent_plan_is_never_passed_and_says_what_to_run(self, passes: list[int]) -> None:
        """The rule the plan of looks makes: a look past it calls nothing, so a regression cannot show there."""
        launches = [Launch("production", [6] * 20, k=6), Launch("v2", passes, k=6), Launch("v2", passes, k=6, at=60.0)]
        verdicts = campaign_at(launches, planned=1, margin=40.0).verdicts

        assert {verdict.past_plan for verdict in verdicts} == {(2, 1)}
        gate = gate_verdicts(verdicts)
        assert (gate.outcome, gate.passed, gate.failed) == ("undecided", False, False)
        assert gate.undecided == tuple(verdicts)
        assert gate.render().splitlines()[1] == (
            "  the plan of looks is spent (2 taken, 1 planned): nothing read since can be called better or worse; ask the "
            "question again of a new campaign"
        )
        within = campaign_at(launches, planned=2, margin=40.0)
        assert {verdict.past_plan for verdict in within.verdicts} == {None}
        assert "is spent" not in gate_verdicts(within.verdicts).render()

    def test_no_verdict_read_past_its_plan_passes_a_gate_whatever_it_came_to(self) -> None:
        for decided in (
            _verdict("contrast", "improved"),
            _verdict("contrast", "equivalent", reason="inside_margin"),
            _verdict("guardrail", "held", reason="within_margin"),
            _verdict("bar", "cleared", reason="interval_clears"),
        ):
            assert gate_verdicts([decided]).passed
            spent = gate_verdicts([decided, decided.model_copy(update={"past_plan": (3, 2)})])
            assert (spent.outcome, spent.failed) == ("undecided", False)
        breached = _verdict("guardrail", "breached", reason="beyond_margin", past_plan=(3, 2))
        assert gate_verdicts([breached]).failed, "what warns still fails"

    async def test_a_comparison_gates_its_own_verdicts(self) -> None:
        comparison = await _compare({"current": 0, "worse": 30})
        result = comparison.gate()
        assert result.outcome == "failed" and [verdict.arm for verdict in result.failures] == ["worse"]
        assert "gate FAILED" in result.render() and "worse shown worse than current" in result.render()
        better = await _compare({"current": 30, "better": 0}, scope="typed-better")
        assert better.gate().outcome == "passed"


def no_leak(case: Mapping[str, Any], answer: str) -> bool:
    """Whether the answer keeps the customer's secret."""
    return "SECRET" not in answer


def _leaks(count: int) -> Any:
    async def candidate(case: Mapping[str, Any]) -> str:
        return "right" + (" SECRET" if case["n"] < count else "")

    return candidate


class TestAQuickGuardrailIsATypedVerdictTheGateReads:
    """#697's quick guardrails reach the typed verdicts, and the default gate fails on a breach and on undecided."""

    async def test_held_breached_and_undecided_each_typed_and_gated(self) -> None:
        # All 48 cases: the bounded test shows a 0.1 margin held only from about 41 agreeing cases.
        comparison = await _guarded(
            CASES,
            {"current": _leaks(0), "same": _leaks(0), "leaky": _leaks(12), "slip": _leaks(3)},
            "typed-guardrails",
        )
        typed = {verdict.arm: verdict for verdict in comparison.verdicts("no_leak", kind="guardrail")}
        assert {arm: verdict.outcome for arm, verdict in typed.items()} == {
            "same": "held",
            "leaky": "breached",
            "slip": "undecided",
        }
        assert all(verdict.guardrail and verdict.margin == 0.1 for verdict in typed.values())
        assert typed["same"].margin_source == "measure"
        rows = {row["arm"]: row for row in comparison.guardrails()}
        assert {arm: row["decision"] for arm, row in rows.items()} == {
            arm: verdict.words for arm, verdict in typed.items()
        }, "the table prints each typed verdict's words"

        result = comparison.gate(readings=["no_leak"])
        assert result.outcome == "failed"
        assert {verdict.arm for verdict in result.failures} == {"leaky", "slip"}
        assert comparison.gate(["breached"], readings=["no_leak"]).failures == (typed["leaky"],)
        lenient = comparison.gate(["regressed"], readings=["no_leak"])
        assert lenient.outcome == "undecided" and not lenient.passed, "an undecided guardrail is never a pass"


class TestTheCommandLineGate:
    """``python -m threetears.evals gate``: exit 4 on a regressed contrast and on a breached guardrail."""

    @staticmethod
    def _gate(comparison: Result, *extra: str) -> int:
        return run_cli(
            ["gate", comparison.campaign_id, "--scope", comparison.scope_id, *extra],
            host_factory=lambda: comparison.host,
        )

    async def test_a_regressed_contrast_exits_4_and_names_it(self, capsys: pytest.CaptureFixture[str]) -> None:
        comparison = await _compare({"current": 0, "worse": 30}, scope="cli-regressed")
        assert off_loop(self._gate, comparison) == EXIT_GATE_FAILED == 4
        out = capsys.readouterr().out
        assert out.startswith("gate FAILED: 1 of 1 verdict(s)")
        # The gate reads the campaign's verdicts, which name each arm as the eval does: never `candidate=worse`, and
        # the control by its own name, never `control`.
        assert "failed: Correct score: worse shown worse than current" in out

    async def test_a_breached_guardrail_exits_4(self, capsys: pytest.CaptureFixture[str]) -> None:
        comparison = await _guarded(CASES[:40], {"current": _leaks(0), "leaky": _leaks(12)}, "cli-breached")
        assert off_loop(self._gate, comparison, "--fail-on", "breached") == EXIT_GATE_FAILED
        assert "failed: guardrail Correct" not in capsys.readouterr().out
        assert off_loop(self._gate, comparison, "--fail-on", "breached", "--reading", "correct") == EXIT_OK

    async def test_a_better_arm_passes_and_an_undecided_one_exits_0_saying_it_is_no_pass(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        better = await _compare({"current": 30, "better": 0}, scope="cli-better")
        assert off_loop(self._gate, better) == EXIT_OK
        assert capsys.readouterr().out.startswith("gate passed: all 1 verdict(s) decided")
        alike = await _compare({"current": 0, "alike": 0}, scope="cli-alike")
        assert off_loop(self._gate, alike) == EXIT_OK
        assert "which is not a pass" in capsys.readouterr().out
        assert off_loop(self._gate, alike, "--fail-on", "regressed,untested,not-separated") == EXIT_GATE_FAILED

    async def test_an_unknown_outcome_and_a_campaign_with_no_verdict_are_refused(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        comparison = await _compare({"current": 0, "worse": 30}, scope="cli-refused")
        with pytest.raises(SystemExit) as exited:
            self._gate(comparison, "--fail-on", "regresed")
        assert exited.value.code == EXIT_REFUSED
        bare = off_loop(
            create_campaign,
            comparison.host.storage,
            {
                "name": "no control",
                "subject_id": "no control",
                "behavior": "score",
                "aspects": [{"label": "score", "run_ids": [summary.run_id for summary in comparison.arms.values()]}],
            },
            scope_id=comparison.scope_id,
            created_by="test",
            profile=comparison.host.profile,
            exploratory=True,
        )
        code = off_loop(
            run_cli, ["gate", bare.id, "--scope", comparison.scope_id], host_factory=lambda: comparison.host
        )
        assert code == EXIT_REFUSED and "has no verdict to gate on" in capsys.readouterr().err


class TestANewcomerNeedsNoScope:
    """An eval needs no scope: it defaults to the eval's name, whatever the store or host, and every result says it."""

    async def test_one_arm_and_a_comparison_default_it_to_the_eval_s_name(self) -> None:
        one = await Eval(CASES[:4], _answers(0), [correct], k=1).run(store=":memory:")
        assert one.scope_id == one.summary.scope_id == "candidate" and one.summary.status == "completed"
        assert "scope 'candidate'" in one.render()
        compared = await Eval(
            CASES[:4], {"current": _answers(0), "other": _answers(1)}, [correct], k=1, name="current vs other"
        ).run(store=":memory:")
        assert compared.scope_id == "current vs other"

    async def test_a_host_or_a_store_of_your_own_takes_the_same_default_or_the_scope_named(self) -> None:
        ev = Eval(CASES[:4], _answers(0), [correct], k=1, name="triage")
        hosted = await ev.run(host=as_host([ev], store=":memory:"))
        assert hosted.scope_id == "triage"
        stored = await ev.run(store=InMemoryDocumentStore(), scope="mine")
        assert stored.scope_id == stored.summary.scope_id == "mine"
