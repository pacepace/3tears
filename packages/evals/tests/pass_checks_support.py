"""Two arms graded on four checks, for the tests of what a declared pass (``AspectDesign.pass_checks``) counts.

``steady`` holds every check on every case. ``brisk`` files no request on one, cites nothing on another, replies coldly on
the rest, and leaves the judge unable to tell on one: so it passes five of six on the request alone, and none with every
check held.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from random import Random
from typing import Any

from packages.evals.tests.factories import (
    fixture_variant_key,
    make_aspect_campaign,
    make_eval_result,
    make_eval_run,
    minimal_aspect_design,
)
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.profile import TOYHOST_MEASURES, toyhost_profile
from threetears.evals.analysis import (
    AnalysisContextBundle,
    assemble_context_bundle,
    build_code_only_report,
    campaign_readings,
)
from threetears.evals.analysis.campaign_bundle import CampaignBundle, build_campaign_bundle
from threetears.evals.analysis.report.campaign.page import build_campaign_report
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.declaration import CampaignArm, DecisionClause
from threetears.evals.kernel.host.measures import MeasureRegistry
from threetears.evals.kernel.host.profile import HostProfile
from threetears.evals.kernel.identity import IDENTITY_VERSION
from threetears.evals.kernel.metrics import MetricDescriptor
from threetears.evals.schema.models import EvalResult, EvalRun, GoalStateOutcome, RubricScore

FILED = 'call_count("ticket.file") >= 1'
RESOLVES = "support.resolves_the_request"
WARM = "support.reads_warmly"
CITED = "source_cited"


CITED_MEASURE = MetricDescriptor(
    name=CITED,
    data_type="boolean",
    family="mechanical",
    transferability_class="mechanical",
    attribution_scope="end_to_end",
    description="Whether the reply cited its source.",
    merit_axis="quality",
    reader_name="Source cited",
    higher_is_better=True,
)

STEADY, BRISK = "steady", "brisk"
CASES = 6
#: The candidate's cases: one whose request was never filed, one that cited nothing, one the judge could not tell the
#: warmth of, and warmth under the bar on every other. Only the first fails the declared pass.
UNFILED, UNCITED, UNTOLD = 0, 1, 2


def trials_of(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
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


def cited_on(**read: int) -> Callable[..., list[EvalResult]]:
    """The same trials, whether the reply cited its source read on each arm's first cases only, as a host measure that
    lands where its condition holds: ``cited_on(brisk=2)`` leaves it off four of ``brisk``'s six."""

    def trials(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
        kept = read.get(run.candidate_model, CASES)
        return [
            trial if case < kept else trial.model_copy(update={"host_measures": {}})
            for case, trial in enumerate(trials_of(run, candidate=candidate))
        ]

    return trials


def read_alike(
    cases: int,
    *,
    short: str,
    share: float,
    seed: int,
    drawn: bool = False,
    unread: str = "check",
    rates: tuple[float, float] = (0.75, 0.75),
) -> Callable[..., list[EvalResult]]:
    """``cases`` cases each arm files on a share of, steady's then brisk's in ``rates``, each on its own, and cites and
    resolves on all of. The arm ``short`` is not read on the rest of its pass on ``share`` of them, whatever else it did:
    ``unread`` is ``check``, whether it cited; ``cannot_tell``, the judge on whether it resolved; or ``cost_cap``, the
    judge never asked. ``drawn`` draws each trial rather than holding each arm to its rate exactly."""
    rng = Random(seed)

    def spread(rate: float, *, exact: bool) -> list[bool]:
        held = [case < cases * rate for case in range(cases)]
        rng.shuffle(held)
        return held if exact else [rng.random() < rate for _ in range(cases)]

    filed = {arm: spread(rate, exact=not drawn) for arm, rate in zip((STEADY, BRISK), rates, strict=True)}
    missing = spread(share, exact=True)

    def short_of(arm: str, case: int) -> bool:
        return arm == short and missing[case]

    if unread == "check":
        return _paired(
            cases,
            filed=lambda arm, case: filed[arm][case],
            cited=lambda arm, case: None if short_of(arm, case) else True,
        )
    return _paired(
        cases,
        filed=lambda arm, case: filed[arm][case],
        cited=lambda _arm, _case: True,
        judged=lambda arm, case: unread if short_of(arm, case) else "resolved",
    )


def cited_where_filed(cases: int, *, brisk: float, steady: float, seed: int) -> Callable[..., list[EvalResult]]:
    """``brisk`` files on that share of the cases and cites whenever it does; ``steady`` files on all and cites on its
    share. Whether a reply cited is recorded only where it filed."""
    rng = Random(seed)
    files, cites = ([case < round(cases * share) for case in range(cases)] for share in (brisk, steady))
    rng.shuffle(files)
    rng.shuffle(cites)
    return _paired(
        cases,
        filed=lambda arm, case: arm == STEADY or files[case],
        cited=lambda arm, case: cites[case] if arm == STEADY else True if files[case] else None,
    )


def told_where_right(
    cases: int, *, short: str, rates: tuple[float, float], seed: int
) -> Callable[..., list[EvalResult]]:
    """``cases`` cases each arm files on and resolves its share of, steady's then brisk's in ``rates``; the judge cannot
    tell on any that ``short`` did not resolve, so its graded trials all passed."""
    rng = Random(seed)

    def spread(rate: float) -> list[bool]:
        held = [case < round(cases * rate) for case in range(cases)]
        rng.shuffle(held)
        return held

    right = {arm: spread(rate) for arm, rate in zip((STEADY, BRISK), rates, strict=True)}
    return _paired(
        cases,
        filed=lambda _arm, _case: True,
        cited=lambda _arm, _case: True,
        judged=lambda arm, case: "resolved" if right[arm][case] else "cannot_tell" if arm == short else "unresolved",
    )


def cited_unlike(cases: int) -> Callable[..., list[EvalResult]]:
    """``cases`` cases both arms file on: ``steady`` read on whether it cited on each and failing half, ``brisk`` read on
    it once."""
    return _paired(
        cases,
        filed=lambda _arm, _case: True,
        cited=lambda arm, case: case % 2 == 0 if arm == STEADY else True if case == 0 else None,
    )


def _judging(judged: str | None) -> dict[str, Any]:
    """What a trial holds of its judge: a dimension held (``resolved``) or missed (``unresolved``), one it could not tell,
    one it was never asked, or no judge."""
    if judged is None:
        return {}
    if judged == "cannot_tell":
        return {"judge_model": "judge-model", "judge_cannot_tell": {RESOLVES: "The transcript does not say."}}
    if judged == "cost_cap":
        return {"judge_model": "judge-model", "judge_error": "the cap was reached", "judging_set_aside": True}
    level = 2 if judged == "unresolved" else 4
    score = RubricScore(dim=RESOLVES, score=level, scale="ordinal", axis="capability", judge_temperature=0.0)
    return {"judge_model": "judge-model", "rubric_scores": [score]}


def _paired(
    cases: int,
    *,
    filed: Callable[[str, int], bool],
    cited: Callable[[str, int], bool | None],
    judged: Callable[[str, int], str | None] = lambda _arm, _case: None,
) -> Callable[..., list[EvalResult]]:
    """A trial of each case on each arm: whether it filed, whether it cited, None where that was not read, and how its
    judge came out (:func:`_judging`)."""

    def trials(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
        arm = BRISK if candidate else STEADY
        return [
            make_eval_result(
                id=f"{run.candidate_model}-{case}",
                eval_run_id=run.id,
                scope_id=run.scope_id,
                model=run.candidate_model,
                test_case_id=f"tc-{case}",
                goal_state_outcomes=[GoalStateOutcome(expression=FILED, passed=filed(arm, case))],
                host_measures={} if (read := cited(arm, case)) is None else {CITED: read},
                **_judging(judged(arm, case)),
            )
            for case in range(cases)
        ]

    return trials


@dataclass(frozen=True)
class Asked:
    """The two arms' campaign of one aspect, with what it was assembled from."""

    campaign: EvalCampaign
    storage: ToyhostStorage
    profile: HostProfile

    def bundle(self) -> AnalysisContextBundle:
        """The aspect's evidence, assembled."""
        return assemble_context_bundle(self.campaign, storage=self.storage, profile=self.profile)


def asked_campaign(
    pass_checks: Sequence[str] = (),
    *,
    asked: bool = False,
    primary: Sequence[str] = (),
    late: bool = False,
    label: str = "b",
    floors: Sequence[DecisionClause] = (),
    trials: Callable[..., list[EvalResult]] = trials_of,
) -> Asked:
    """``steady`` holding every check beside ``brisk``, under a design declaring ``pass_checks``; with ``asked``, under
    the question whether ``brisk`` is better, decided on ``primary``, its pass checks declared after the results where
    ``late``."""
    runs = [
        make_eval_run(
            id=f"run-{label}-{model}",
            status="completed",
            candidate_model=model,
            rubric_scales={RESOLVES: "ordinal", WARM: "ordinal"},
        )
        for model in ("steady", "brisk")
    ]
    results = {run.id: trials(run, candidate=run.candidate_model == "brisk") for run in runs}
    at = min(run.created_at for run in runs)
    question: dict[str, Any] = {
        "question": "is brisk better?",
        "asked_at": at,
        "floors": floors,
        "control": CampaignArm(
            label="steady",
            role="control",
            variant_key=fixture_variant_key("steady"),
            identity_version=IDENTITY_VERSION,
            named_at=at,
        ),
    }
    campaign = make_aspect_campaign(
        label=label,
        run_ids=[run.id for run in runs],
        design=minimal_aspect_design(
            pass_checks=list(pass_checks),
            merit_axes=["quality"] if asked else None,
            primary_readings=list(primary),
        ),
        **(question if asked else {}),
        scope_id=runs[0].scope_id,
        name="pass checks",
        subject_id=runs[0].subject_snapshot.subject_id,
        subject_kind="s",
    )
    if late:
        (aspect,) = campaign.aspects
        campaign = campaign.model_copy(
            update={"aspects": [aspect.model_copy(update={"pass_checks_declared_at": "2999-01-01T00:00:00+00:00"})]}
        )
    profile = toyhost_profile()
    measures = MeasureRegistry((*TOYHOST_MEASURES, CITED_MEASURE), families=profile.measures.families)
    return Asked(campaign, ToyhostStorage(runs, results), replace(profile, measures=measures))


def campaign_of(*aspects: Asked) -> tuple[EvalCampaign, CampaignBundle]:
    """The aspects as one campaign, and its bundle."""
    campaign = aspects[0].campaign.model_copy(
        update={"aspects": [aspect for one in aspects for aspect in one.campaign.aspects]}
    )
    bundles = [replace(one, campaign=one.campaign.model_copy(update={"id": campaign.id})).bundle() for one in aspects]
    steady, brisk = (
        CampaignArm(
            identity_version=IDENTITY_VERSION, label=arm, role="candidate", variant_key=fixture_variant_key(arm)
        )
        for arm in (STEADY, BRISK)
    )
    arms = [steady.model_copy(update={"role": "control"}), brisk]
    readings = campaign_readings(campaign, {bundle.aspect: bundle for bundle in bundles}, arms=arms)
    return campaign, build_campaign_bundle(campaign, bundles, arms=arms, readings=readings)


def code_page(campaign: EvalCampaign, bundle: CampaignBundle) -> str:
    labels = bundle.readings.arm_labels()
    reports = {
        aspect.aspect: build_code_only_report(aspect, assembled_at="2026-12-24T00:00:00+00:00", arm_labels=labels)
        for aspect in bundle.aspects
    }
    return campaign_report_markdown(build_campaign_report(campaign, bundle.readings, reports))
