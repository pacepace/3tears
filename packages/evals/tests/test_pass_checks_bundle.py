"""A report's evidence reads an aspect's pass as its design declares it, everywhere it counts one.

``AspectDesign.pass_checks`` says what a pass is made of (``test_pass_checks.py`` holds the rule itself). Contracts held
here, over an assembled bundle:

- the scoreboard, pass^k, the exclusions, each trial's row and each case's outcome all follow the declared pass, so no
  two of them can disagree on a trial;
- the count with every check held stays beside the pass count, and a check left out is named on the trial it failed;
- past the bound on stored trials, each case's outcomes still add up to the arm's pass count;
- a check left out can fail no trial, so no surface reads it as one;
- a bundle whose design declares none holds none of the new fields.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import replace

import pytest

from packages.evals.tests.factories import (
    fixture_variant_key,
    make_aspect_campaign,
    make_eval_result,
    make_eval_run,
    minimal_aspect_design,
)
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.profile import TOYHOST_MEASURES, toyhost_profile
from threetears.evals.analysis import AnalysisContextBundle, assemble_context_bundle
from threetears.evals.analysis.bundle import trials as trials_module
from threetears.evals.analysis.bundle.schema import ArmScoreboard
from threetears.evals.analysis.bundle.trials import case_outcomes, declared_kind, holds_a_check
from threetears.evals.kernel.host.measures import MeasureRegistry
from threetears.evals.kernel.metrics import MetricDescriptor
from threetears.evals.kernel.scoring import pass_hat_k_at
from threetears.evals.schema.models import EvalResult, EvalRun, GoalStateOutcome, RubricScore

FILED = 'call_count("ticket.file") >= 1'
RESOLVES = "support.resolves_the_request"
WARM = "support.reads_warmly"
CITED = "source_cited"
RULE = (FILED, RESOLVES)

CITED_MEASURE = MetricDescriptor(
    name=CITED,
    data_type="boolean",
    family="mechanical",
    transferability_class="mechanical",
    attribution_scope="end_to_end",
    description="Whether the reply cited its source.",
    reader_name="Source cited",
    higher_is_better=True,
)

CASES = 6
#: The candidate's cases: one whose request was never filed, one that cited nothing, one the judge could not tell the
#: warmth of, and warmth under the bar on every other. Only the first fails the declared pass.
UNFILED, UNCITED, UNTOLD = 0, 1, 2


def _results(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
    """One trial a case; the control holds every check."""

    def trial(case: int) -> EvalResult:
        untold = candidate and case == UNTOLD
        warmth = 4 if not candidate or case == UNCITED else 1
        return make_eval_result(
            id=f"{run.candidate_model}-{case}",
            eval_run_id=run.id,
            scope_id=run.scope_id,
            model=run.candidate_model,
            test_case_id=f"tc-{case}",
            goal_state_outcomes=[GoalStateOutcome(expression=FILED, passed=not (candidate and case == UNFILED))],
            host_measures={CITED: not (candidate and case == UNCITED)},
            rubric_scores=[
                RubricScore(dim=dim, score=score, scale="ordinal", axis="capability", judge_temperature=0.0)
                for dim, score in ((RESOLVES, 4), (WARM, warmth))
                if not (untold and dim == WARM)
            ],
            judge_cannot_tell={WARM: "The transcript does not say."} if untold else {},
            judge_model="judge-model",
        )

    return [trial(case) for case in range(CASES)]


def _bundle(pass_checks: Sequence[str] = ()) -> AnalysisContextBundle:
    """``steady`` holding every check beside ``brisk``, under a design declaring ``pass_checks``."""
    runs = [
        make_eval_run(
            id=f"run-{model}",
            status="completed",
            candidate_model=model,
            rubric_scales={RESOLVES: "ordinal", WARM: "ordinal"},
        )
        for model in ("steady", "brisk")
    ]
    results = {run.id: _results(run, candidate=run.candidate_model == "brisk") for run in runs}
    campaign = make_aspect_campaign(
        label="b",
        run_ids=[run.id for run in runs],
        design=minimal_aspect_design(pass_checks=list(pass_checks)),
        scope_id=runs[0].scope_id,
        name="pass checks",
        subject_id=runs[0].subject_snapshot.subject_id,
        subject_kind="s",
    )
    profile = toyhost_profile()
    measures = MeasureRegistry((*TOYHOST_MEASURES, CITED_MEASURE), families=profile.measures.families)
    return assemble_context_bundle(
        campaign, storage=ToyhostStorage(runs, results), profile=replace(profile, measures=measures)
    )


def _board(bundle: AnalysisContextBundle, model: str = "brisk") -> ArmScoreboard:
    return next(board for board in bundle.scoreboard if board.variant_key == fixture_variant_key(model))


def _pass_hat_1(bundle: AnalysisContextBundle, model: str = "brisk") -> float | None:
    (point,) = [
        point
        for subject in bundle.frontier.subjects
        for point in subject.points
        if point.variant_key == fixture_variant_key(model)
    ]
    rate: float | None = pass_hat_k_at(point.pass_hat_k_curve, 1)["pass_hat_k"]
    return rate


def test_every_count_of_a_pass_follows_the_declared_one() -> None:
    bundle = _bundle(RULE)
    board = _board(bundle)

    assert (board.passed, board.usable, board.lost, board.failed) == (CASES - 1, CASES, {}, {"check": 1})
    assert _pass_hat_1(bundle) == board.passed / board.usable
    (excluded,) = [arm for arm in bundle.exclusions if arm.variant_key == board.variant_key]
    assert (excluded.n_usable, excluded.by_cause) == (CASES, {}), "a judging the pass never reads loses no trial"


def test_with_none_declared_every_check_counts() -> None:
    bundle = _bundle()
    board = _board(bundle)

    assert (board.passed, board.usable) == (0, CASES - 1)
    assert board.lost == {"judge_cannot_tell": 1} and board.failed == {"check": 2, "judged": CASES - 3}
    assert _pass_hat_1(bundle) == 0
    document = bundle.to_dict()
    assert not any("held_every_check" in arm for arm in document["scoreboard"])
    assert not any("outside_checks" in trial for trial in document["trials"])


def test_the_count_with_every_check_held_stays_beside_the_declared_one() -> None:
    declared, undeclared = _bundle(RULE), _board(_bundle())
    held = _board(declared).held_every_check
    assert held is not None
    assert (held.passed, held.usable) == (undeclared.passed, undeclared.usable)
    steady = _board(declared, "steady")
    assert steady.held_every_check is not None and steady.held_every_check.passed == steady.passed == CASES


def test_a_trial_names_the_check_it_failed_outside_the_pass_and_still_passed() -> None:
    trials = {trial.case_id: trial for trial in _bundle(RULE).trials if trial.arm == fixture_variant_key("brisk")}

    uncited, unfiled = trials[f"tc-{UNCITED}"], trials[f"tc-{UNFILED}"]
    assert (uncited.state, uncited.failed_checks) == ("passed", [])
    assert [check.name for check in uncited.outside_checks] == [CITED]
    assert unfiled.state == "failed" and [check.expression for check in unfiled.failed_checks] == [FILED]
    assert unfiled.outside_checks == []


def test_past_the_bound_each_cases_outcomes_add_up_to_the_pass_count(monkeypatch: pytest.MonkeyPatch) -> None:
    whole = _bundle(RULE)
    monkeypatch.setattr(trials_module, "MAX_TRIALS", 3)
    bounded = _bundle(RULE)

    assert bounded.trials_omitted == 2 * CASES - 3 and bounded.case_outcomes
    arm = [board.variant_key for board in bounded.scoreboard].index(fixture_variant_key("brisk"))
    states = Counter(state for case in case_outcomes(bounded) for state, _ in case.arms[arm])
    assert states == {"passed": _board(bounded).passed, "failed": 1}
    assert [(case.case_id, case.arms) for case in case_outcomes(bounded)] == [
        (case.case_id, case.arms) for case in case_outcomes(whole)
    ]


def test_a_check_left_out_can_fail_no_trial() -> None:
    bundle, undeclared = _bundle((FILED,)), _bundle()
    for name in (CITED, WARM):
        assert (declared_kind(bundle, name), declared_kind(undeclared, name)) == ("number", "check")
    assert holds_a_check(bundle)
