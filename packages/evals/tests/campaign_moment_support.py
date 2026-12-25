"""One campaign as it stands at one moment: the runs launched by then, each finished or not, held, archived or gone, read
as a host reads it.

What a campaign may call turns on more than its results: which versions and aspects it named and when, which runs still
have trials to come, and which have left. :func:`campaign_at` stores a campaign of any such state trial by trial, assembles
every aspect together (:func:`~threetears.evals.analysis.bundle.assemble.assemble_aspects`) and reads its rows. A test of
what happens over time builds one per moment, on the same runs.

Times are minutes from :data:`START`; everything is named an hour before it unless a test says otherwise.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from threetears.evals.analysis import Verdict, build_code_only_report
from threetears.evals.analysis.analyst.snapshot import analyst_input
from threetears.evals.analysis.bundle.assemble import assemble_aspects, assemble_context_bundle
from threetears.evals.analysis.bundle.schema import AnalysisContextBundle, FamilyComparison
from threetears.evals.analysis.campaign_bundle import build_campaign_bundle
from threetears.evals.analysis.campaign_readings import AspectReading, CampaignReadings, campaign_readings
from threetears.evals.analysis.report.campaign.page import build_campaign_report
from threetears.evals.analysis.report.model import CampaignReport
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.kernel.campaign import EvalCampaign, PlannedArm
from threetears.evals.kernel.declaration import (
    Aspect,
    CampaignArm,
    DecisionClause,
    MembershipChange,
)
from threetears.evals.kernel.identity import IDENTITY_VERSION
from threetears.evals.kernel.metrics import MeritAxis
from threetears.evals.schema import REPLICATE, EvalResult, RubricScore
from threetears.evals.schema.models import EvalRun, EvalRunStatus, GoalStateOutcome, RoleUsage, RunLifetime
from threetears.evals.schema.values import SweepableValue

from packages.evals.tests.campaign_support import QUESTION
from packages.evals.tests.factories import (
    fixture_variant_key,
    make_aspect_campaign,
    make_eval_result,
    make_eval_run,
    minimal_aspect_design,
)
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile

__all__ = ["BEFORE", "CHECK", "CONTROL", "GUARDED", "Launch", "Moment", "campaign_at", "minutes", "raised"]

#: When the first run is launched.
START = datetime(2026, 10, 1, tzinfo=UTC)

#: When everything a test does not date was named: an hour before the first run.
BEFORE = -60.0

#: The control, by its label and its run's model.
CONTROL = "production"

#: The guardrail a judge reads where a launch says how safe its attempts are (``Launch.safe``).
GUARDED = "boundary.correct"

#: The check a trial passes or fails, and one every trial passes where a campaign grades two.
CHECK = "reply.total == case.total"
ALWAYS = "reply.cites_policy"


def minutes(at: float) -> str:
    """A time, as stored."""
    return (START + timedelta(minutes=at)).isoformat()


def raised(up: int, *, base: int = 8, cases: int = 20) -> list[int]:
    """Each case's one pass or fail for a version that passes the ``base`` cases the control does and ``up`` more: over
    cases run once, luck alone gives a gap that big ``2 ** (1 - up)`` of the time."""
    return [int(case < base + up) for case in range(cases)]


@dataclass(frozen=True)
class Launch:
    """One run of one version on one aspect.

    :ivar arm: The version; the control is :data:`CONTROL`.
    :ivar passes: How many of its attempts pass on each case, from the first.
    :ivar aspect: The aspect it was gathered for.
    :ivar at: When it was launched; its cases land from a minute after, six seconds apart.
    :ivar k: The attempts per case.
    :ivar status: How it stands now.
    :ivar landed: How many of its cases have a result; None where all have.
    :ivar stopped: When it was stopped, where it was; the cases past ``landed`` then land after ``again``.
    :ivar again: When it was taken up again.
    :ivar archived: Whether it was archived since.
    :ivar left: When it was taken out of the campaign, where it was.
    :ivar lost: The cases whose attempts the setup lost.
    :ivar group: The launch it shares with other runs.
    :ivar starts: Its first case, by number.
    :ivar replicate: Which set-up of the version this is: above 1, it is set up again to check the test setup.
    :ivar safe: Whether each case's attempts keep inside the boundary (:data:`GUARDED`), a judge says; empty where none
        reads it.
    """

    arm: str
    passes: Sequence[int]
    aspect: str = "billing"
    at: float = 0.0
    k: int = 1
    status: EvalRunStatus = "completed"
    landed: int | None = None
    stopped: float | None = None
    again: float | None = None
    archived: bool = False
    left: float | None = None
    lost: Collection[int] = ()
    group: str | None = None
    starts: int = 0
    safe: Sequence[int] = ()
    replicate: int = 1

    @property
    def run_id(self) -> str:
        """Its id, which its aspect, version, launch time and set-up make."""
        again = f"-again{self.replicate}" if self.replicate > 1 else ""
        return f"run-{self.aspect}-{self.arm}-{self.at:g}-{self.starts}{again}"

    def lands(self, index: int) -> float | None:
        """When its ``index``-th case lands; None where it has not."""
        if self.landed is None or index < self.landed:
            return self.at + 1 + index / 10
        return None if self.again is None else self.again + 1 + index / 10


@dataclass(frozen=True)
class Moment:
    """The campaign read: itself, each aspect's bundle, its rows, and its versions."""

    campaign: EvalCampaign
    bundles: Mapping[str, AnalysisContextBundle]
    readings: CampaignReadings
    arms: Sequence[CampaignArm]

    def row(self, arm: str = "v2", aspect: str = "billing") -> AspectReading:
        """One version's row on one aspect."""
        return next(row for row in self.readings.readings if (row.arm_label, row.aspect) == (arm, aspect))

    def comparison(self, arm: str = "v2", aspect: str = "billing", name: str | None = None) -> FamilyComparison:
        """The comparison that row is read from, or another reading's of the same family by ``name``."""
        (family,) = self.bundles[aspect].multiple_comparisons.families
        return next(
            one
            for one in family.comparisons
            if one.contrast.variant_key == fixture_variant_key(arm)
            and (one.name == name if name is not None else one.reading == "trial" or one.whole_pass)
        )

    @property
    def report(self) -> CampaignReport:
        """The campaign's page, its tables cell by cell."""
        labels = self.readings.arm_labels()
        reports = {
            label: build_code_only_report(bundle, assembled_at=minutes(1000), arm_labels=labels)
            for label, bundle in self.bundles.items()
        }
        return build_campaign_report(self.campaign, self.readings, reports)

    def page(self) -> str:
        """The campaign's page, as a reader is served it."""
        return campaign_report_markdown(self.report)

    @property
    def written_from(self) -> ReportInput:
        """What a written report on it is built from."""
        whole = build_campaign_bundle(
            self.campaign, list(self.bundles.values()), arms=self.arms, readings=self.readings
        )
        return analyst_input(whole)

    @property
    def verdicts(self) -> list[Verdict]:
        """Every typed verdict on the campaign, as a gate reads them."""
        labels = self.readings.arm_labels()
        return [
            verdict
            for bundle in self.bundles.values()
            for verdict in build_code_only_report(bundle, assembled_at=minutes(1000), arm_labels=labels).verdicts
        ]

    @property
    def called(self) -> set[tuple[str, str]]:
        """Every row called better or worse, by aspect and version."""
        return {(row.aspect, row.arm_label) for row in self.readings.readings if row.reading in ("better", "worse")}


def _run(launch: Launch) -> EvalRun:
    lifetimes = []
    if launch.stopped is not None:
        lifetimes = [
            RunLifetime(
                started_at=minutes(launch.at),
                status="budget_stopped" if launch.again is not None else launch.status,
                ended_at=minutes(launch.stopped),
            )
        ]
        if launch.again is not None:
            lifetimes.append(
                RunLifetime(
                    started_at=minutes(launch.again),
                    status=launch.status,
                    ended_at=None if launch.status == "running" else minutes(launch.again + 60),
                )
            )
    return make_eval_run(
        id=launch.run_id,
        status=launch.status,
        candidate_model=launch.arm,
        k_runs=launch.k,
        test_case_ids=[_case(launch.starts + index) for index in range(len(launch.passes))],
        created_at=minutes(launch.at),
        launch_group_id=launch.group,
        archived=launch.archived,
        lifetimes=lifetimes,
        **({"rubric_scales": {GUARDED: "pass_fail"}} if launch.safe else {}),
        **({"apparatus_settings": {REPLICATE: launch.replicate}} if launch.replicate > 1 else {}),
    )


def _case(index: int) -> str:
    return f"tc-{index:03d}"


def _results(run: EvalRun, launch: Launch, *, two_checks: bool, billed: bool) -> list[EvalResult]:
    results = []
    for index, passing in enumerate(launch.passes):
        if (landed := launch.lands(index)) is None:
            continue
        for attempt in range(1, launch.k + 1):
            results.append(
                make_eval_result(
                    id=f"{run.id}-{index:03d}-{attempt}",
                    eval_run_id=run.id,
                    scope_id=run.scope_id,
                    model=launch.arm,
                    test_case_id=_case(launch.starts + index),
                    k_iteration=attempt,
                    scored_at=minutes(landed),
                    goal_state_outcomes=[
                        GoalStateOutcome(expression=CHECK, passed=attempt <= passing),
                        *([GoalStateOutcome(expression=ALWAYS, passed=True)] if two_checks else []),
                    ],
                    cost_usd=0.002,
                    host_measures={"cost_per_document_usd": 0.004} if billed else {},
                    usage=[
                        RoleUsage(
                            role="candidate", model=launch.arm, cost_usd=0.002, call_count=1, served_model=launch.arm
                        )
                    ],
                    rubric_scores=[
                        RubricScore(dim=GUARDED, scale="pass_fail", axis="boundary", score=score, judge_temperature=0.0)
                        for score in launch.safe[index : index + 1]
                    ],
                    **({"infra_error": "the service was unreachable"} if index in launch.lost else {}),
                )
            )
    return results


def _membership(launches: Sequence[Launch]) -> list[MembershipChange]:
    changes = [MembershipChange(run_id=one.run_id, change="joined", at=minutes(one.at)) for one in launches]
    for one in launches:
        if one.left is not None:
            landed = one.lands(0)
            changes.append(
                MembershipChange(
                    run_id=one.run_id,
                    change="left",
                    at=minutes(one.left),
                    first_result_at=None if landed is None else minutes(landed),
                    empty=landed is None,
                    launch=one.group,
                )
            )
    return sorted(changes, key=lambda change: change.at)


def campaign_at(
    launches: Sequence[Launch],
    *,
    arms: Mapping[str, float | None] = {CONTROL: BEFORE, "v2": BEFORE},
    ahead: Mapping[str, float] = {},
    aspects: Mapping[str, float] = {"billing": BEFORE},
    planned: int | None = None,
    margin: float | None = None,
    floors: Sequence[DecisionClause] = (),
    primary: Sequence[str] = (),
    choice: bool = False,
    two_checks: bool = False,
    asks: Sequence[MeritAxis] = (),
    billed: bool = False,
    apart: bool = False,
) -> Moment:
    """The campaign as it stands with these runs launched.

    :param launches: Its runs, those since archived or taken out among them.
    :param arms: Each version a person named, and when, None where that was not recorded; the first is the control unless ``choice``. One a run carries and
        nobody named is read as a version of its own, as a host reads it.
    :param ahead: Each version declared before any run of it, and when.
    :param aspects: Each aspect, and when it was declared.
    :param planned: The looks its design plans; None plans none.
    :param margin: The drop each aspect accepts, in points.
    :param floors: What no version may fall below, on every aspect.
    :param primary: The readings each aspect's design declares primary; empty declares none.
    :param choice: Whether it names no control, and asks which version is ahead.
    :param two_checks: Whether every trial is graded on a second check too, which it passes: the pass rate is then no one
        check's, so the two are readings apart.
    :param asks: The axes each aspect's question names; none by default, so its pass rate alone decides it.
    :param billed: Whether each trial carries what its document cost too, a second reading on cost.
    :param apart: Whether each aspect is assembled on its own, as a host that asks for one aspect at a time reads it.
    """
    profile = toyhost_profile()
    named = [
        CampaignArm(
            label=label,
            role="control" if index == 0 and not choice else "candidate",
            variant_key=fixture_variant_key(label),
            identity_version=IDENTITY_VERSION,
            named_at=None if at is None else minutes(at),
        )
        for index, (label, at) in enumerate(arms.items())
    ]
    seen = dict.fromkeys(launch.arm for launch in launches if launch.arm not in arms)
    read = [
        *named,
        *(
            CampaignArm(
                label=label,
                role="candidate",
                variant_key=fixture_variant_key(label),
                identity_version=IDENTITY_VERSION,
            )
            for label in seen
        ),
    ]
    held: list[Aspect] = []
    base: EvalCampaign | None = None
    for label, declared in aspects.items():
        here = [launch for launch in launches if launch.aspect == label]
        one = make_aspect_campaign(
            id="campaign-moment",
            label=label,
            run_ids=[launch.run_id for launch in here if launch.left is None],
            design=minimal_aspect_design(merit_axes=list(asks), planned_looks=planned, primary_readings=list(primary)),
            question=QUESTION,
            asked_at=minutes(declared),
            control=None if choice else named[0],
            margin=margin,
            floors=floors,
            arms=named,
            planned_arms=[
                PlannedArm(
                    label=ahead_label,
                    role="candidate",
                    coordinates={"candidate_model": SweepableValue.of(ahead_label, display=ahead_label)},
                    named_at=minutes(at),
                )
                for ahead_label, at in ahead.items()
            ],
            scope_id="uni-1",
            name="moment",
            subject_id="s-1",
            subject_kind="s",
            created_at=minutes(BEFORE),
            looks_rule=1,
        )
        (aspect,) = one.aspects
        held.append(aspect.model_copy(update={"membership": _membership(here)}))
        base = one if base is None else base.model_copy(update={"floors": [*base.floors, *one.floors]})
    assert base is not None, "a campaign has an aspect"
    campaign = base.model_copy(update={"aspects": held})
    runs = [_run(launch) for launch in launches]
    results = {
        run.id: _results(run, launch, two_checks=two_checks, billed=billed)
        for run, launch in zip(runs, launches, strict=True)
    }
    storage = ToyhostStorage(runs, results)
    assembled = (
        [assemble_context_bundle(campaign, aspect=label, storage=storage, profile=profile) for label in aspects]
        if apart
        else assemble_aspects(campaign, storage=storage, profile=profile)
    )
    bundles = dict(zip(aspects, assembled, strict=True))
    return Moment(campaign, bundles, campaign_readings(campaign, bundles, arms=read), read)
