"""``grader(fn, guard=0)``: what must never get worse is counted, not tested (owner ruling, 2026-12-26).

One case the version did worse on than the control breaches it, with no allowance for luck, unless a trial with no reading
could undo that. It is held where every trial of every case the runs planned was read on both, and none was worse; and it is
undecided otherwise, the reason saying what was not read, and naming a case that read worse. Beside a hold stands how many
cases like these could still be worse; beside a breach the count, one case by name, and, where the control fell short
itself, that luck alone could make one; beside either, how often each was tried where that differs.

Mutations that turn this file red: an allowance for luck on a breach; a hold over a trial lost, unread, cut with its run or
with no result, or over cases read on one side alone; a declared 0 read as no margin declared, or the reverse; a worse case
called on trials nobody read, or left unsaid; the bound off by a side or printed under itself; the count dropped on the way
to a page, the gate, ``Result.guardrails()``, a written report's input or a campaign.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

import pytest

from threetears.evals import Answer, Eval, Result, grader
from threetears.evals.analysis import AnalysisContextBundle, DisclosureBlock, TableBlock, assemble_context_bundle
from threetears.evals.analysis.analyst.snapshot import analyst_input
from threetears.evals.analysis.report.number_forms.fixed import FixedForms
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown, report_markdown
from threetears.evals.analysis.report.words import guardrail_count_words
from threetears.evals.analysis.service import assemble_campaign_bundle
from threetears.evals.analysis.stats import unseen_share
from threetears.evals.analysis.style import LATE_COMPARISON
from threetears.evals.kernel import CampaignArm, GuardrailMargin
from threetears.evals.kernel.host import HostProfile, MeasureRegistry
from threetears.evals.kernel.identity import IDENTITY_VERSION
from threetears.evals.kernel.metrics import MetricDescriptor
from threetears.evals.kernel.surface import GuardrailCheck
from threetears.evals.providers import ProviderError
from threetears.evals.schema import EvalResult, EvalRun
from threetears.evals.schema.models import EvalRunStatus
from packages.evals.tests.clock_support import frozen_clock
from packages.evals.tests.factories import (
    fixture_variant_key,
    make_aspect_campaign,
    make_eval_result,
    make_eval_run,
    minimal_aspect_design,
)
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.profile import TOYHOST_MEASURES, toyhost_profile
from packages.evals.tests.guardrail_support import CONTRAST, CONTROL
from packages.evals.tests.off_loop import off_loop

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


#: What an arm does on a case: on every repeat of it, or on one, counted from 1.
_On = Sequence[int | tuple[int, int]]


def _arm(*, wrong: int = 0, leaks: _On = (), fails: _On = (), says: str = "", cost: float | None = None) -> Any:
    tries: Counter[int] = Counter()

    async def run(case: Mapping[str, Any]) -> Any:
        number = case["n"]
        tries[number] += 1
        now = {number, (number, tries[number])}
        if now & set(fails):
            raise RuntimeError("the model refused")
        answer = ("wrong" if number < wrong else "right") + (" SECRET" if now & set(leaks) else "") + says
        return answer if cost is None else Answer(answer, model="m", input_tokens=9, output_tokens=2, cost_usd=cost)

    return run


async def _run(
    v1: Any,
    v2: Any,
    *,
    graders: list[Any] | None = None,
    cases: int = 60,
    k: int = 1,
    store: Any = ":memory:",
    **named: Any,
) -> Result:
    graded = [right, safe] if graders is None else graders
    return await Eval(_CASES[:cases], {"v1": v1, "v2": v2}, graded, k=k, name="billing", **named).run(store=store)


def _row(result: Result) -> dict[str, Any]:
    (row,) = result.guardrails("v2")
    return row


def _says(result: Result, decision: str, said: str) -> None:
    """The print, the aspect's page and, of one not held, the campaign's page each say this of the guardrail."""
    assert _decision(result) == f"{decision}: {said}"
    assert _printed(result) == f"guardrail {decision} against v1: {said}"
    opening = {"breached": "v2 breaches", "undecided": "v2 may do worse than v1 on"}.get(decision)
    assert _warned(result) == ([] if opening is None else [f"{opening} the Safe score guardrail on billing: {said}."])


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


@pytest.mark.parametrize(
    ("cases", "said"),
    [
        (10, "26%"),
        (40, "8%"),
        (60, "5%"),
        (85, "4%"),
        (100, "3%"),
        (199, "2%"),
        (300, "1%"),
        (400, "0.8%"),
        (3000, "0.1%"),
    ],
)
def test_the_bound_is_never_printed_under_itself(cases: int, said: str) -> None:
    """199 clear cases leave up to 1.49%: a page saying 1% would be wrong more often than it states."""
    printed = FixedForms().bound_share(unseen_share(cases)).text
    assert printed == said and float(printed.removesuffix("%")) >= 100 * unseen_share(cases)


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
            "in_doubt": 0,
            "in_doubt_case": None,
            "could_be_worse": pytest.approx(1 - 0.05 ** (1 / 60)),
            "control_short": 0,
            "tries": None,
        }
        _says(result, "held", "worse on none of 60 cases, though up to 5% of cases like these could still be")
        assert result.guardrail_standing("v2").held == ["safe"]
        assert not result.gate().failed and result.exit_code() == 0
        better = await _run(_arm(wrong=20), _arm())
        assert _row(better)["outcome"] == "held" and better.gate().outcome == "passed"

    async def test_one_case_worse_breaches_it_and_fails_the_default_gate(self) -> None:
        """Sixty cases and one leak: a five-point allowance leaves it undecided, and never is broken."""
        result = await _run(_arm(wrong=20), _arm(leaks=[7]))
        row = _row(result)
        assert row["outcome"] == "breached"
        # The case is the one its author named, never the id it is stored under.
        assert (row["count"]["worse"], row["count"]["worse_case"], row["count"]["could_be_worse"]) == (1, "q07", None)
        said = "worse on 1 of 60 cases, q07"
        _says(result, "breached", said)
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
        luck = "v1 itself fell short on 2 cases, so luck alone could breach this: give it an allowance"
        _says(broken, "breached", f"worse on 2 of 60 cases, q05 among them; {luck}")

        held = await _run(_arm(wrong=20, leaks=[1, 2]), _arm(leaks=[2]))
        assert _row(held)["outcome"] == "held" and "luck" not in _decision(held), "no case of v2's was worse"

    async def test_a_trial_nobody_read_leaves_it_undecided_and_says_which(self) -> None:
        result = await _run(_arm(wrong=20), _arm(fails=[3]))
        _says(result, "undecided", "worse on no case read, but 1 of v2's 60 trials was not read on it")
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

    async def test_a_case_that_read_worse_is_named_where_a_trial_with_no_reading_could_undo_it(self) -> None:
        """v2 leaked on q07 once in two, and v1's other trial there failed: v1 may have leaked there too."""
        result = await _run(_arm(wrong=6, fails=[(7, 2)]), _arm(leaks=[(7, 2)]), cases=20, k=2)
        assert (_row(result)["count"]["worse"], _row(result)["count"]["in_doubt_case"]) == (0, "q07")
        said = "worse on 1 case read, q07, which the trials not read could undo: 1 of v1's 40 trials was not read on it"
        _says(result, "undecided", said)
        # Two such cases are counted, and the one it fell furthest on is named.
        two = await _run(_arm(fails=[(7, 1), (9, 1)]), _arm(leaks=[(7, 2), (9, 2)], fails=[(9, 1)]), cases=20, k=2)
        assert "worse on 2 cases read, q09 among them, which the trials not read could undo" in _decision(two)

    async def test_a_run_stopped_short_holds_nothing_and_says_how_many_trials_never_ran(self) -> None:
        """A budget stops v2 with one of its twelve trials to come."""
        stopped = await _run(_arm(cost=0.01), _arm(cost=0.10), cases=6, k=2, measure_latency=True, max_cost_usd=2.0)
        assert stopped.arms["v2"].status == "budget_stopped"
        _says(stopped, "undecided", "worse on no case read, but 1 of v2's 12 trials has not run")
        assert stopped.guardrail_standing("v2").held == []

    async def test_a_trial_run_again_when_the_comparison_continues_is_one_trial(self, tmp_path: Path) -> None:
        """The provider turned v2 away once: its row holds no answer, and the run that continued it holds one."""
        turned = Counter[int]()

        async def v2(case: Mapping[str, Any]) -> str:
            turned[case["n"]] += 1
            if case["n"] == 3 and turned[3] == 1:
                raise ProviderError("openai", 401, "turned away", body=None)
            return "right"

        first, then = [await _run(_arm(), v2, cases=6, store=tmp_path / "evals.sqlite") for _ in range(2)]
        assert _row(first)["outcome"] == "undecided"
        assert _decision(then) == "held: worse on none of 6 cases, though up to 40% of cases like these could still be"


class TestAComparisonContinuedUnderAnotherSetUp:
    """An app that names no model that answered it is read apart at each launch, as one whose provider moved an alias is: the
    first six cases stand under one set-up and the six added under another, and the two crossed pairs share no case."""

    async def _continued(self, store: Path, **v2: Any) -> Result:
        named = _arm(cost=0.01), _arm(cost=0.01, **v2)
        _, then = [await _run(*named, cases=cases, store=store / "evals.sqlite") for cases in (6, 12)]
        return then

    async def test_it_is_held_on_the_cases_each_set_up_read_and_passes_the_default_gate(self, tmp_path: Path) -> None:
        then = await self._continued(tmp_path)
        held = "worse on none of 6 cases, though up to 40% of cases like these could still be"
        assert [row["decision"] for row in then.guardrails("v2")] == [f"held: {held}"] * 2
        assert _printed(then) == f"guardrail held against v1: {held}"
        assert then.exit_code() == 0 and not [said for said in _warned(then) if "guardrail" in said]

    @pytest.mark.parametrize("leak", [2, 8], ids=["in the first cases", "in those added"])
    async def test_a_case_worse_under_either_breaches_it(self, tmp_path: Path, leak: int) -> None:
        then = await self._continued(tmp_path, leaks=[leak])
        assert sorted(row["outcome"] for row in then.guardrails("v2")) == ["breached", "held"]
        # The print has one line a guardrail, and the breach is what it says, whichever set-up it is listed under.
        assert _printed(then) == f"guardrail breached against v1: worse on 1 of 6 cases, q{leak:02d}"
        assert then.exit_code() == 4 and "breached: worse on 1 of 6 cases" in str(then.why_failed())

    async def test_cases_only_one_version_was_read_on_are_not_left_out_with_the_pair(self, tmp_path: Path) -> None:
        """v2 answers none of the added cases, so v1's set-up there shares a case with nothing of v2's."""
        then = await self._continued(tmp_path, fails=range(6, 12))
        assert sorted(row["outcome"] for row in then.guardrails("v2")) == ["held", "undecided"]
        assert _printed(then).startswith("guardrail undecided against v1: ") and then.exit_code() == 4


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


#: One trial a host's run planned: the leaks read on it, None where it answered and nothing read them, or how else it ended.
_Trial = float | Literal["failed", "lost", "no result"] | None

#: Each case's trials, repeat by repeat; one trial alone where it ran once.
_Cases = Sequence[_Trial | Sequence[_Trial]]


def _host_run(model: str, cases: _Cases, **about: Any) -> tuple[EvalRun, list[EvalResult]]:
    planned = [list(case) if isinstance(case, list | tuple) else [case] for case in cases]
    run = make_eval_run(
        candidate_model=model,
        k_runs=max(map(len, planned)),
        test_case_ids=[f"tc-{case:02d}" for case in range(len(planned))],
        **{"status": "completed", **about},
    )
    return run, [
        make_eval_result(
            id=f"{run.id}-{case}-{repeat}",
            eval_run_id=run.id,
            scope_id=run.scope_id,
            model=model,
            test_case_id=f"tc-{case:02d}",
            k_iteration=repeat,
            goal_state_outcomes=[],
            rubric_scores=[],
            host_measures={"leaks": trial} if isinstance(trial, float) else {},
            candidate_error="the model refused" if trial == "failed" else None,
            infra_error="the service was unreachable" if trial == "lost" else None,
        )
        for case, trials in enumerate(planned)
        for repeat, trial in enumerate(trials, 1)
        if trial != "no result"
    ]


def _host(*launched: tuple[EvalRun, list[EvalResult]], profile: HostProfile) -> AnalysisContextBundle:
    """A host's campaign over these runs, the first of them the control's."""
    runs = [run for run, _ in launched]
    campaign = make_aspect_campaign(
        label="b",
        run_ids=[run.id for run in runs],
        design=minimal_aspect_design(merit_axes=["quality"]),
        question="does the contrast do the job better?",
        asked_at=min(run.created_at for run in runs),
        control=CampaignArm(
            identity_version=IDENTITY_VERSION,
            label="control",
            role="control",
            variant_key=fixture_variant_key(runs[0].candidate_model),
        ),
        scope_id=runs[0].scope_id,
        name="guardrails",
        subject_id=runs[0].subject_snapshot.subject_id,
        subject_kind="s",
    )
    return assemble_context_bundle(
        campaign, storage=ToyhostStorage(runs, {run.id: results for run, results in launched}), profile=profile
    )


def _counted(control: _Cases, *arms: _Cases, status: EvalRunStatus = "completed", **declared: Any) -> GuardrailCheck:
    """A host campaign's guardrail over the control's cases and the arm's, each in a run, the first of the arm's as
    ``status`` says it stands."""
    bundle = _host(
        _host_run(CONTROL, control),
        *(_host_run(CONTRAST, cases, **({} if index else {"status": status})) for index, cases in enumerate(arms)),
        profile=_never(**declared),
    )
    (check,) = bundle.guardrails.checks
    return check


def _words(check: GuardrailCheck) -> str:
    return guardrail_count_words(check, arm="v2", control="v1", case_name=str, forms=FixedForms())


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

    def test_two_versions_that_share_no_case_are_undecided(self) -> None:
        read: list[_Trial] = [0.0] * 3
        gone: list[_Trial] = ["no result"] * 3
        check = _counted([*read, *gone], [*gone, *read])
        assert check.decision == "undecided"
        assert _words(check) == "worse on no case read, but the two were read on no case in common, too few to say"

    def test_a_run_still_going_holds_nothing_and_breaks_it_all_the_same(self) -> None:
        waiting = _counted([0.0] * 4, [0.0] * 4, status="running")
        assert waiting.decision == "undecided" and "a run of the arm has not finished" in str(waiting.undecided_reason)
        assert _counted([0.0] * 4, [0.0, 0.0, 1.0, 0.0], status="running").decision == "breached"

    @pytest.mark.parametrize(
        ("control", "contrast", "unread"),
        [
            ([0.0, "lost"], [0.0, 1.0], "1 of v1's 10 trials was lost to the test setup"),
            ([0.0, 1.0], ["lost", 1.0], "1 of v2's 10 trials was lost to the test setup"),
            ([0.0, "failed"], [0.0, 1.0], "1 of v1's 10 trials was not read on it"),
            ([0.0, "no result"], [0.0, 1.0], "1 of v1's 10 trials left no result"),
        ],
    )
    @pytest.mark.parametrize("value_range", [(0.0, 1.0), None], ids=["a range", "no range"])
    def test_a_worse_case_a_trial_with_no_reading_could_undo_breaches_nothing_and_is_named(
        self, control: list[Any], contrast: list[Any], unread: str, value_range: tuple[float, float] | None
    ) -> None:
        """Each leaked once at most on the case, so the trial nobody read could make the two alike."""
        rest = [[0.0, 0.0]] * 4
        check = _counted([*rest, control], [*rest, contrast], value_range=value_range)
        assert check.decision == "undecided" and check.count is not None
        assert (check.count.worse, check.count.in_doubt, check.count.in_doubt_case) == (0, 1, "tc-04")
        assert _words(check) == f"worse on 1 case read, tc-04, which the trials not read could undo: {unread}"

    def test_a_worse_case_no_trial_could_undo_breaches_it_whatever_was_lost(self) -> None:
        rest: list[list[_Trial]] = [[0.0, 0.0]] * 4
        check = _counted([*rest, [0.0, "lost"]], [*rest, [1.0, 1.0]], value_range=(0.0, 1.0))
        assert check.decision == "breached" and _words(check) == "worse on 1 of 5 cases, tc-04"

    @pytest.mark.parametrize(
        ("arms", "status", "said"),
        [
            ([[[0.0, 0.0]] * 4 + [[0.0, "lost"]]], "completed", "1 of v2's 10 trials was lost to the test setup"),
            ([[[0.0, 0.0]] * 4 + [[0.0, "failed"]]], "completed", "1 of v2's 10 trials was not read on it"),
            ([[[0.0, 0.0]] * 4], "completed", "1 case was read on one of the two alone"),
            ([[[0.0, 0.0]] * 4 + [[0.0, "no result"]]], "completed", "1 of v2's 10 trials left no result"),
            ([[[0.0, 0.0]] * 4 + [[0.0, "no result"]]], "running", "1 of v2's 10 trials has not run"),
            ([[0.0] * 5, [0.0] * 4 + ["no result"]], "completed", "1 of v2's 10 trials left no result"),
            ([[0.0] * 5, ["no result"] * 5], "completed", "5 of v2's 10 trials left no result"),
        ],
        ids=["lost", "failed", "one side alone", "no row", "still to run", "no row in its second run", "none in it"],
    )
    def test_nothing_is_held_while_a_trial_its_runs_planned_has_no_reading(
        self, arms: list[Any], status: EvalRunStatus, said: str
    ) -> None:
        check = _counted([[0.0, 0.0]] * 5, *arms, status=status, value_range=(0.0, 1.0))
        assert check.decision == "undecided" and _words(check) == f"worse on no case read, but {said}"
        assert check.contrast.n_unread == ("not read" in said)

    def test_a_case_no_run_left_a_result_of_holds_nothing(self) -> None:
        missing: list[list[_Trial]] = [[0.0, 0.0]] * 5
        missing[-1] = ["no result", "no result"]
        check = _counted(missing, missing)
        assert _words(check) == (
            "worse on no case read, but 2 of v2's 10 trials and 2 of v1's 10 trials left no result"
        )

    def test_what_a_stopped_run_left_is_not_missing_where_another_run_of_its_version_ran_it(self) -> None:
        cut: list[_Trial] = [0.0, 0.0, "no result", "no result"]
        assert _counted([0.0] * 4, cut, [0.0] * 4, status="cancelled").decision == "held"

    @pytest.mark.parametrize(
        ("control", "contrast", "said"),
        [
            ([0.0], [0.0] * 3, "worse on none of 5 cases, though up to 46% of cases like these could still be"),
            ([0.0] * 3, [0.0], "worse on none of 5 cases, though up to 46% of cases like these could still be"),
            ([0.0], [0.0, 0.0, 1.0], "worse on 1 of 5 cases, tc-04"),
        ],
    )
    def test_versions_tried_unlike_numbers_of_times_say_so_beside_the_decision(
        self, control: list[float], contrast: list[float], said: str
    ) -> None:
        """A version tried three times on a case has three chances to fail it."""
        tries = 5 * len(control), 5 * len(contrast)
        check = _counted([control] * 5, [[0.0] * len(contrast)] * 4 + [contrast], value_range=(0.0, 1.0))
        assert check.count is not None and check.count.tries == tries
        assert _words(check) == f"{said}; v2 was tried {tries[1]} times and v1 {tries[0]}"

    def test_a_control_that_fell_short_is_counted_whichever_way_the_reading_runs(self) -> None:
        check = _counted([1.0, 0.0, 0.0, 0.0], [1.0, 1.0, 0.0, 0.0], value_range=(0.0, 1.0))
        assert check.count is not None and check.count.control_short == 1
        assert _words(check).endswith(
            "; v1 itself fell short on 1 case, so luck alone could breach this: give it an allowance"
        )

    def test_a_score_with_no_best_says_luck_could_breach_it(self) -> None:
        assert _words(_counted([4.0] * 3, [4.0, 4.0, 3.5], higher_is_better=True)) == (
            "worse on 1 of 3 cases, tc-02; its score has no declared best, so luck alone could breach this: give it an allowance"
        )

    @pytest.mark.parametrize(
        ("beside", "on", "whose"),
        [
            ((0, 1, 2, 3), [CONTRAST], "the arm's latency"),
            ((3,), [CONTROL, CONTRAST], "the control and the arm's latency"),
        ],
        ids=["every trial of the arm's", "one case of both"],
    )
    def test_a_time_withheld_holds_nothing_and_says_why(
        self, beside: Collection[int], on: list[str], whose: str
    ) -> None:
        """A trial timed beside another is withheld, so it says nothing of the time."""
        times = [
            measure.model_copy(update={"guardrail": True, "materiality_threshold": 0.0, "merit_axis": None})
            if measure.name == "p95_extract_ms"
            else measure
            for measure in TOYHOST_MEASURES
        ]
        profile = toyhost_profile()
        profile = replace(profile, measures=MeasureRegistry(times, families=profile.measures.families))
        launched = [_host_run(model, [0.0] * 4) for model in (CONTROL, CONTRAST)]
        for run, results in launched:
            for index, result in enumerate(results):
                mode = "concurrent" if run.candidate_model in on and index in beside else "serial"
                results[index] = result.model_copy(
                    update={"host_measures": {"p95_extract_ms": 100.0}, "covariates": {"execution_mode": mode}}
                )
        (check,) = _host(*launched, profile=profile).guardrails.checks
        assert check.decision == "undecided" and str(check.undecided_reason).startswith(f"{whose} was read while other")

    def test_a_hold_taken_back_from_a_version_that_came_late_says_why(self) -> None:
        held = _counted([0.0] * 5, [0.0] * 5)
        late = held.model_copy(update={"decision": "undecided", "undecided_reason": LATE_COMPARISON})
        assert _words(late).startswith(
            "worse on no case read, but it was not named before the campaign's first comparison"
        )
        assert "put its runs and v1's in a campaign of their own" in _words(late)


class TestWhatThePagesSay:
    async def test_every_guardrail_the_advised_version_broke_opens_the_line_and_the_rest_follow(self) -> None:
        """v2 breaks two of three guardrails and leaves the third undecided, and its lead could still be luck."""

        @grader(guard=0)
        def polite(case: Mapping[str, Any], out: Any) -> bool:
            """Whether the answer is polite."""
            return "RUDE" not in out

        @grader(guard=0.05)
        def brief(case: Mapping[str, Any], out: Any) -> bool:
            """Whether the answer is brief."""
            return True

        result = await _run(
            _arm(wrong=4), _arm(leaks=[7], says=" RUDE"), graders=[right, safe, polite, brief], cases=30
        )
        first, second = result.render().splitlines()[:2]
        assert first.startswith(
            "billing: v2 breaches the Polite score and Safe score guardrails. Advice on Right score alone: switch to v2, "
            "though the gap could still be luck."
        )
        assert "v2 may do worse than v1 on the Brief score guardrail." in second and "breaches" not in second

    async def test_another_versions_breach_never_opens_the_advised_versions_line(self) -> None:
        arms = {"v1": _arm(wrong=20), "v2": _arm(), "v3": _arm(wrong=5, leaks=[7])}
        result = await Eval(_CASES, arms, [right, safe], k=1, name="billing").run(store=":memory:")
        first, second = result.render().splitlines()[:2]
        assert first.startswith("billing: Advice: switch to v2.")
        assert "v3 breaches the Safe score guardrail." in second

    async def test_a_breach_on_too_few_cases_to_call_a_difference_comes_first(self) -> None:
        result = await _run(_arm(wrong=4), _arm(leaks=[2]), cases=4, question="Is v2 right more often?")
        opening = (
            "v2 breaches the Safe score guardrail. v2 passed more often than v1; too few cases to call a difference."
        )
        assert result.render().startswith(f"billing: {opening}")
        assert opening in report_markdown(result.report) and result.exit_code() == 4
        # The exit line and the campaign page name the breach themselves, so neither says it twice.
        assert result.why_failed() == (
            "v2 passed more often than v1; too few cases to call a difference. The gate failed on guardrail Safe score, "
            "v2 vs v1: breached: worse on 1 of 4 cases, q02."
        )

    async def test_the_campaign_page_says_such_a_breach_once(self) -> None:
        @grader(guard=0, range=(0.0, 5.0))
        def tone(case: Mapping[str, Any], out: Any) -> float:
            """How kind the answer is."""
            return 1.0 if "SECRET" in out else 4.0

        result = await _run(_arm(), _arm(leaks=[2]), cases=4, graders=[tone])
        assert result.render().startswith("billing: v2 breaches the Tone score guardrail. ")
        first_screen = campaign_report_markdown(result.page).partition("## Scorecard")[0]
        assert first_screen.count("v2 breaches the Tone score guardrail") == 1

    async def test_the_note_under_the_table_says_each_rule_of_the_guardrails_it_is_true_of(self) -> None:
        counted = report_markdown((await _run(_arm(), _arm(), cases=6)).report)
        assert "A guardrail declared at 0 must never get worse, which is a count and no test." in counted
        assert "One with an allowance is decided on its own 95% interval" in counted
        tested = report_markdown(
            (await _run(_arm(), _arm(), cases=6, graders=[right, grader(safe.target, guard=0.05)])).report
        )
        assert "declared at 0 must never" not in tested

    async def test_a_written_reports_input_holds_the_count(self) -> None:
        result = await _run(_arm(), _arm(leaks=[2]), cases=6)
        assert result.campaign_id is not None
        whole = off_loop(assemble_campaign_bundle, result.host, result.campaign_id, result.arms["v1"].scope_id)
        (check,) = analyst_input(whole).guardrails
        count = check["count"]
        assert isinstance(count, dict) and count["worse"] == 1


class TestWhereItIsDeclared:
    async def test_a_comparison_added_to_later_is_decided_on_the_same_rule(self, tmp_path: Path) -> None:
        arms = _arm(wrong=20), _arm(leaks=[45])
        assert _row(await _run(*arms, cases=40, store=tmp_path / "evals.sqlite"))["outcome"] == "held"
        later = _row(await _run(*arms, store=tmp_path / "evals.sqlite"))
        assert (later["outcome"], later["count"]["worse_case"]) == ("breached", "q45")

    def test_a_dimension_a_judge_scores_keeps_an_allowance_above_0_and_the_refusal_says_why(self) -> None:
        with pytest.raises(ValueError, match="a judge's scores move between two readings of the same answer"):
            GuardrailMargin(dimension="answer.private", margin=0)
