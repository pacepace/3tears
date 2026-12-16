"""The stored eval models, derived from the model graph rather than listed.

It also holds one valid sample of each (:func:`stored_sample`), which the strictness tests tamper
with and the core's frozen fixture corpus was generated from.

A stored model is any :class:`~threetears.evals.schema.base.EvalBaseModel` subclass defined in the
package that declares a ``doc_type`` — the field a document store discriminates on. Deriving the set
is the point: a list kept by hand fails by omission, and a model added without a row would then be
exempt from every rule the set is used to enforce, with nothing going red.
"""

from __future__ import annotations

import importlib
import json
import pkgutil
from pathlib import Path
from collections.abc import Callable
from typing import Any, cast

import threetears.evals
from packages.evals.tests.clock_support import frozen_clock
from packages.evals.tests.factories import (
    make_analysis,
    make_analysis_attempt,
    make_calibration_rating,
    make_campaign,
    make_eval_result,
    make_eval_run,
    make_eval_trace,
    make_insight,
    make_judge_config,
    make_rubric_dim,
    make_template,
    make_test_case,
    make_unit_rating,
    minimal_aspect_design,
)
from threetears.evals.kernel.declaration import Aspect, CampaignArm, CampaignCall, CostLower, Floor, RateDrop
from threetears.evals.kernel.campaign import EvalGenerationSlot, EvalSweep, SweepArmRecord, generation_slot_id
from threetears.evals.kernel.host.profile import CANDIDATE_MODEL_LEVER
from threetears.evals.kernel.identity import IDENTITY_VERSION, compute_variant_key
from threetears.evals.kernel.judge_profiles import EvalJudgeProfile, JudgeProfileAgreement
from threetears.evals.kernel.campaign import EvalReportPlan, ReportPlanProvenance, report_plan_id
from threetears.evals.kernel.analyst_gap import EvalAnalystGap, GapToolCall
from threetears.evals.kernel.report_doc import EvalReportDoc, EvalReportSession, report_session_id
from threetears.evals.kernel.stored_parts import EvalAnalysisPart, EvalReportSnapshotPart, stored_part_id
from packages.evals.tests.report_doc_support import converted_doc
from packages.evals.tests.fixtures.report_inputs.dataset import report_input_of
from threetears.evals.analysis.analyst.snapshot import report_snapshot
from threetears.evals.run import EvalActionJob, EvalJudgeTemperatureCheck, EvalLaunch, EvalSecondJudgePass
from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.schema.blind_read import (
    BlindAgreement,
    BlindAnswer,
    BlindArm,
    BlindSlot,
    BlindDraw,
    BlindItem,
    BlindOutput,
    BlindPreference,
    BlindRead,
    BlindReadReport,
    BlindReview,
    BlindReviewerCheck,
    BlindVerdict,
    BlindVerdictTable,
)
from threetears.evals.schema.job_lease import JobLease
from threetears.evals.schema.regrade_guard import EvalRegradeGuard, regrade_guard_doc_id
from threetears.evals.schema.schedule import (
    EvalSchedule,
    EvalScheduleFire,
    ScheduleCadence,
    ScheduleDeclaration,
    ScheduleWatch,
    ScheduledLaunch,
    schedule_doc_id,
)
from threetears.evals.schema.claim_read import (
    ClaimAnswer,
    ClaimDraw,
    ClaimItem,
    ClaimRead,
    ClaimReadArm,
    ClaimStratumDraw,
    ClaimVerdict,
    ClaimItemView,
    ShownEvidence,
    item_view_digest,
)
from threetears.evals.schema.models import (
    builtin_judge_config_id,
    CaseSet,
    ClientRequestSettings,
    RoleUsage,
    CassetteKey,
    EvalCassette,
    GoalStateOutcome,
    JudgeConfigTombstone,
    JudgedArtifact,
    JudgeEvidence,
    RatedOutput,
    RubricDim,
    RubricDimTombstone,
    RubricScore,
    SecondJudge,
    label_key_of,
)
from threetears.evals.schema.out_of_run_spend import OutOfRunSpend
from threetears.evals.schema.values import SweepableValue

__all__ = ["doc_type_of", "sampled_model_names", "stored_models", "stored_sample"]


def stored_models() -> list[type[EvalBaseModel]]:
    """Every package model that declares a ``doc_type``, after importing all of ``threetears.evals``.

    :return: The models, sorted by name so a parametrised test has stable ids.
    :rtype: list[type[EvalBaseModel]]
    """
    for module in pkgutil.walk_packages(threetears.evals.__path__, prefix="threetears.evals."):
        importlib.import_module(module.name)
    seen: set[type[EvalBaseModel]] = set()
    stack: list[type[EvalBaseModel]] = [EvalBaseModel]
    while stack:
        for sub in stack.pop().__subclasses__():
            if sub not in seen:
                seen.add(sub)
                stack.append(sub)
    declaring = {
        model for model in seen if model.__module__.startswith("threetears.evals.") and "doc_type" in model.model_fields
    }
    # A private base two stored types share declares the field and names no type, so nothing is ever stored as one. It is
    # left out only where every model built on it is in the set; any other model with no ``doc_type`` default stays, and
    # fails by name in :func:`doc_type_of`.
    bases = {
        model
        for model in declaring
        if model.__name__.startswith("_")
        and model.model_fields["doc_type"].is_required()
        and (built := set(model.__subclasses__()))
        and built <= declaring
    }
    return sorted(declaring - bases, key=lambda model: model.__name__)


def doc_type_of(model: type[EvalBaseModel]) -> str:
    """The ``doc_type`` value a stored model writes.

    :param model: A stored model.
    :ptype model: type[EvalBaseModel]
    :return: Its ``doc_type`` default — the discriminator every document of it carries.
    :rtype: str
    """
    default = model.model_fields["doc_type"].default
    assert isinstance(default, str), f"{model.__name__}.doc_type has no string default"
    return default


def _cassette() -> EvalCassette:
    """One action-seam recording, built the way the cassette proxy builds one."""
    key = CassetteKey(
        corpus_id="run-capture",
        template_id="tpl-1",
        test_case_id="tc-1",
        tool="search",
        action="query",
        params_hash="0" * 16,
        occurrence=0,
    )
    return EvalCassette.build(key, scope_id="uni-1", seam="action", captured_model="m", response={"hits": []})


#: What a sampled call's request carried, as its client reported it: the frozen corpus holds every sent-settings field.
#: The stored records the retired report writers left, kept to read.
_RETIRED_WRITERS = Path(__file__).resolve().parent / "fixtures" / "retired_writers"

_SENT = ClientRequestSettings(max_tokens=10240, reasoning_effort="high", strict_output=True)


def _out_of_run_spend() -> OutOfRunSpend:
    """One ledgered proposer call, as an out-of-run budget writes one."""
    return OutOfRunSpend(
        scope_id="uni-1",
        purpose="proposer",
        model="m",
        outcome="completed",
        stop_reason="end_turn",
        prompt_tokens=120,
        completion_tokens=40,
        cost_usd=0.002,
        price_source="provider",
        sent_settings=_SENT,
        priced_ceiling_usd=0.01,
        cap_usd=1.0,
        subject_id="subj-1",
    )


#: What the sampled rating's rater read: one rendered output, on the tone dimension's definition.
_RATED_EVIDENCE = JudgeEvidence(
    case_material="a customer asks about the queue", artifact="assistant: two tickets are waiting"
)
_RATED_CRITERION = RubricDim(name="conversation.tone", description="Warm and on topic.", scale="ordinal")

#: The label key a sampled judge score and the rating of it carry (#628): the sample result's tone score, read
#: off one rendered output on the tone dimension's definition.
_LABEL_KEY = label_key_of(_RATED_EVIDENCE, _RATED_CRITERION)

#: What the unit rating's sample rated: one unit, its tags heading its text, over the case material and what the host
#: gave the judge beside it.
_RATED_UNIT_EVIDENCE = JudgeEvidence(
    case_material="the summer timetable: first 06:40, last 22:10\n\nResearch: the 22:10 is a night boat.",
    artifact="[question=When is the last ferry?]\nThe last ferry leaves at 22:10.",
)
_RATED_UNIT_CRITERION = RubricDim(
    name="ferry.answers_the_question",
    description="The answer says when the ferry asked about leaves.",
    scale="pass_fail",
)
_UNIT_LABEL_KEY = label_key_of(_RATED_UNIT_EVIDENCE, _RATED_UNIT_CRITERION)

#: A claim as a claim read shows it: the claim, its excerpt in its segment, a case passage and a web window.
_CLAIM_VIEW = ClaimItemView(
    claim="The Lantern Almanac was first printed in 1921.",
    excerpt="first printed in 1921",
    start=24,
    end=45,
    segment="The Lantern Almanac was first printed in 1921.",
    evidence=[
        ShownEvidence(ref="S1", provenance="case", title="Catalogue", text="Lantern Almanac, first printing 1921."),
        ShownEvidence(ref="W1", provenance="web", title="The Lantern Almanac", text="It was first printed in 1921."),
    ],
)


#: The lease fault every job record's sample carries, so the frozen core corpus from v13 holds a record with one.
_LEASE_FAULT = (
    "job lease: its holder, process 0199a000-0000-7000-8000-000000000001, could not renew it for 60s, its whole "
    "lease, and stopped the job — the last renewal failed: StorageError: the store refused the write"
)

#: The lever map the sampled campaign's control was addressed from: the candidate model it declares, at GLM.
_CONTROL_LEVERS = {CANDIDATE_MODEL_LEVER: SweepableValue.of("glm", display="GLM")}

#: A valid instance of every stored model, by name. Keyed by the derived population below, so a
#: stored model added without a row here fails :func:`test_every_stored_model_has_a_sample` rather
#: than slipping past both refusals and the core's frozen fixtures.
_SAMPLES: dict[str, Callable[[], EvalBaseModel]] = {
    "EvalSchedule": lambda: EvalSchedule(
        id=schedule_doc_id("nightly"),
        scope_id="uni-1",
        version=2,
        declaration=ScheduleDeclaration(
            name="nightly",
            launch=ScheduledLaunch(
                template_id="t-1",
                subject_id="s-1",
                models=["m"],
                case_set_name="monitor",
                case_set_version=1,
                max_cost_usd=1.0,
                max_metered_calls=10,
            ),
            cadence=ScheduleCadence(kind="daily", at="06:00", time_zone="Europe/Lisbon"),
            environment="prod",
            watch=ScheduleWatch(measures=["cost_usd"], min_absolute_change=0.01),
        ),
        active_since="2026-07-20T00:00:00+00:00",
        created_by="ops",
        created_at="2026-07-20T00:00:00+00:00",
        updated_at="2026-07-21T00:00:00+00:00",
    ),
    "EvalScheduleFire": lambda: EvalScheduleFire(
        id="schedule:nightly:daily:2026-07-20",
        scope_id="uni-1",
        schedule_id=schedule_doc_id("nightly"),
        schedule_version=1,
        slot="daily:2026-07-20",
        due_at="2026-07-20T05:00:00+00:00",
        decided_at="2026-07-20T05:00:01+00:00",
        day="2026-07-20",
        state="settled",
        outcome="completed",
        launch_id="launch-1",
        run_ids=["run-1"],
        reserved_usd=1.0,
        settled_at="2026-07-20T06:00:00+00:00",
        reported=True,
    ),
    "CalibrationRating": lambda: make_calibration_rating(
        output_fingerprint=_LABEL_KEY.output_fingerprint,
        criterion_fingerprint=_LABEL_KEY.criterion_fingerprint,
        rated=RatedOutput(
            dim="conversation.tone",
            scale="ordinal",
            criterion=_RATED_CRITERION,
            intent="Answer a customer's question about the queue.",
            variation={"mood": "curious"},
            goal_outcomes=[GoalStateOutcome(expression="queue.length >= 1", passed=True)],
            judged_artifact=JudgedArtifact.TRANSCRIPT,
            evidence=_RATED_EVIDENCE,
        ),
    ),
    "UnitRating": lambda: make_unit_rating(
        unit=2,
        rubric_dim=_RATED_UNIT_CRITERION.name,
        output_fingerprint=_UNIT_LABEL_KEY.output_fingerprint,
        criterion_fingerprint=_UNIT_LABEL_KEY.criterion_fingerprint,
        source="label_queue:c-1",
        collected_by="agent:test",
        rated=RatedOutput(
            dim=_RATED_UNIT_CRITERION.name,
            scale="pass_fail",
            criterion=_RATED_UNIT_CRITERION,
            intent="Answer timetable questions.",
            judged_artifact=JudgedArtifact.DOCUMENT,
            evidence=_RATED_UNIT_EVIDENCE,
        ),
    ),
    "EvalSweep": lambda: EvalSweep(
        scope_id="uni-1",
        campaign_id="c-1",
        template_id="t-1",
        subject_id="s-1",
        arms=[SweepArmRecord(label="a", model="m")],
        max_concurrent_arms=1,
        faults=[_LEASE_FAULT],
    ),
    "EvalGenerationSlot": lambda: EvalGenerationSlot(
        id=generation_slot_id("c-1"), scope_id="uni-1", campaign_id="c-1", attempt_id="a-1"
    ),
    "EvalRegradeGuard": lambda: EvalRegradeGuard(
        id=regrade_guard_doc_id("result-1"),
        scope_id="uni-1",
        result_id="result-1",
        holding=JobLease(holder="0190a5c2-0000-7000-8000-000000000001", expires_at="2026-07-20T00:01:00+00:00"),
        taken_at="2026-07-20T00:00:00+00:00",
    ),
    "EvalJudgeProfile": lambda: EvalJudgeProfile(
        scope_id="uni-1",
        rubric_dim="conversation.tone",
        scale="ordinal",
        judge_model="judge/a",
        judge_config_id=None,
        judge_temperature=0.0,
        criterion_digest="c" * 64,
        cases=1,
        trials=2,
        case_set_fingerprint="f" * 64,
        run_ids=["run-1"],
        label_agreement=JudgeProfileAgreement(n=1, results=1, exact_agreement=1.0, agreement=None),
        self_agreement=None,
        parse_replies=2,
        parse_valid=2,
        parse_validity=1.0,
        measured_at="2026-10-10T00:00:00+00:00",
    ),
    "EvalLaunch": lambda: EvalLaunch(
        id="launch-1",
        scope_id="uni-1",
        template_id="t-1",
        subject_id="s-1",
        models=["m"],
        k_runs=1,
        n_variations=0,
        faults=[_LEASE_FAULT],
    ),
    "EvalSecondJudgePass": lambda: EvalSecondJudgePass(
        scope_id="uni-1",
        run_id="run-1",
        asked_by="judge_second",
        judge=SecondJudge(model="judge/b"),
        sample_fraction=0.5,
        sample_seed=0,
        faults=[_LEASE_FAULT],
    ),
    "EvalJudgeTemperatureCheck": lambda: EvalJudgeTemperatureCheck(
        scope_id="uni-1", run_id="run-1", selection="borderline", repeats=2, faults=[_LEASE_FAULT]
    ),
    "EvalActionJob": lambda: EvalActionJob(
        scope_id="uni-1",
        action="rubric_propose",
        outcome="completed",
        result={"draft": "tone"},
        result_model="Draft",
        ended_at="2026-10-11T00:00:00+00:00",
        faults=[_LEASE_FAULT],
    ),
    "CaseSet": lambda: CaseSet(scope_id="uni-1", name="smoke", version=1, template_id="t-1", test_case_ids=["c-1"]),
    "CatalogRubricDim": make_rubric_dim,
    "EvalAnalysis": make_analysis,
    "EvalAnalysisAttempt": lambda: make_analysis_attempt(faults=[_LEASE_FAULT]),
    # Two aspects, one exploratory, under one question: its control addressed from a run, so the frozen corpus holds
    # the key beside its pre-image and the predicate, a margin, a floor of each kind and a recorded call.
    "EvalCampaign": lambda: make_campaign(
        question="Does GLM hold up across both behaviors?",
        arms=[
            CampaignArm(
                label="control",
                role="control",
                variant_key=compute_variant_key(_CONTROL_LEVERS),
                levers=_CONTROL_LEVERS,
                identity_version=IDENTITY_VERSION,
                named_at="2026-10-18T00:00:00+00:00",
            )
        ],
        aspects=[
            Aspect(
                label="conversation",
                template_id="t-1",
                margin=5.0,
                design=minimal_aspect_design(merit_axes=["quality"]),
                run_ids=["run-1"],
                declared_at="2026-10-18T00:00:00+00:00",
                asked_at="2026-10-18T00:00:00+00:00",
                margin_declared_at="2026-10-18T06:00:00+00:00",
            ),
            Aspect(label="tool selection", template_id="t-2", run_ids=["run-2"]),
        ],
        floors=[
            Floor(aspect="conversation", clause=RateDrop(max_points=5.0)),
            Floor(aspect="conversation", clause=CostLower(), declared_at="2026-10-18T06:00:00+00:00"),
        ],
        declared_at="2026-10-18T00:00:00+00:00",
        declared_by="test:fixture",
        call=CampaignCall(
            arm="control",
            variant_key=compute_variant_key(_CONTROL_LEVERS),
            reason="held",
            called_by="test:fixture",
            called_at="2026-10-19T00:00:00+00:00",
        ),
    ),
    "EvalCassette": _cassette,
    "EvalInsight": make_insight,
    # The r5 reference input, frozen bare, as a local analyst server seeds a fixture snapshot.
    "EvalReportSnapshot": lambda: report_snapshot(
        report_input_of("r5"),
        scope_id="uni-1",
        campaign_id=None,
        source="report_input",
        created_by="agent:test",
    ),
    # The third prototype's Kairo document, as the writing loop stores one with a finding it left open.
    "EvalReportDoc": lambda: EvalReportDoc(
        scope_id="uni-1",
        snapshot_id="report-snapshot:0b5b9abb32a03ae7801253cf2df6cfeb",
        campaign_id="campaign-1",
        doc=converted_doc("prototype3/kairo"),
        ending="stored_with_findings",
        findings=[{"claim": "c4", "severity": "should_fix", "finding": "The off-lane share is a lead."}],
        generation={"turns": [{"role": "analyst", "round": 1, "cost_usd": None}], "bounces": 0},
        created_by="agent:test",
    ),
    # A pair read closed early: one person's answer, a declared reviewer's review, the judge's scores against the person
    # and against the reviewer as one served model (counts only), the reviewer against the person, and a preference
    # too few to read, stored as its shares and its stakes' planned pair items with no p, verdict or state (#1236).
    # One claim drawn from the supported stratum of a draw by truth verdict, its view holding a case passage and a web
    # window, and one person's answer to both questions asked.
    "ClaimRead": lambda: ClaimRead(
        id="claimread-0b5b9abb32a0",
        scope_id="uni-1",
        name="almanac claims",
        created_by="agent:test",
        campaign_id="c-1",
        criterion="almanac.claims",
        criterion_fingerprint="7" * 64,
        questions=["true", "is_claim"],
        arms=[ClaimReadArm(key="k-control", run_ids=["run-a"])],
        draw=ClaimDraw(
            seed=7,
            stratify_by="truth",
            per_cell=2,
            population_digest="9" * 64,
            strata=[
                ClaimStratumDraw(stratum="contradicted", population=0, cells=0, planned=0, drawn=0),
                ClaimStratumDraw(stratum="true_ungrounded", population=0, cells=0, planned=0, drawn=0),
                ClaimStratumDraw(stratum="unverifiable", population=0, cells=0, planned=0, drawn=0),
                ClaimStratumDraw(
                    stratum="supported", population=3, cells=2, planned=1, drawn=1, by_arm={"k-control": 3}
                ),
            ],
            excluded={"restatement": 1},
        ),
        items=[
            ClaimItem(
                item="0b5b9abb32a0",
                stratum="supported",
                arm="k-control",
                run_id="run-a",
                result_id="res-a",
                case_id="case-1",
                claim=0,
                verdict="supported",
                grounded=None,
                inclusion=0.25,
                view_digest=item_view_digest(_CLAIM_VIEW),
                view=_CLAIM_VIEW,
            )
        ],
        answers=[
            ClaimAnswer(
                item="0b5b9abb32a0",
                rater="ana@example.com",
                collected_by="agent:test",
                verdicts=[
                    ClaimVerdict(question="true", score=1, reason="The catalogue says 1921."),
                    ClaimVerdict(question="is_claim", score=1),
                ],
            )
        ],
    ),
    "BlindRead": lambda: BlindRead(
        id="blind-0b5b9abb32a0",
        scope_id="uni-1",
        name="tone, blind",
        created_by="agent:test",
        campaign_id="c-1",
        arms=[
            BlindArm(key="k-control", role="control", run_ids=["run-a"]),
            BlindArm(key="k-candidate", role="candidate", run_ids=["run-b"]),
        ],
        criteria=[_RATED_CRITERION],
        ask=["verdicts", "preference"],
        draw=BlindDraw(
            seed=7, population=1, population_digest="9" * 64, planned_items=1, excluded={"identical outputs": 1}
        ),
        items=[
            BlindItem(
                item="0b5b9abb32a0",
                case_id="case-1",
                outputs=[
                    BlindOutput(
                        slot=cast(BlindSlot, slot),
                        arm=arm,
                        run_id=run_id,
                        result_id=result_id,
                        output_fingerprint=_LABEL_KEY.output_fingerprint,
                        criterion_fingerprints={"conversation.tone": _LABEL_KEY.criterion_fingerprint},
                        evidence=_RATED_EVIDENCE,
                    )
                    for slot, arm, run_id, result_id in (
                        ("A", "k-candidate", "run-b", "res-b"),
                        ("B", "k-control", "run-a", "res-a"),
                    )
                ],
            )
        ],
        answers=[
            BlindAnswer(
                item="0b5b9abb32a0",
                rater="ana@example.com",
                collected_by="agent:test",
                verdicts=[BlindVerdict(slot="A", dim="conversation.tone", score=4)],
                prefer="A",
            )
        ],
        reviews=[BlindReview(reviewer="reviewer/model", asked=1, calls=1, cost_usd=0.01)],
        reviewer="reviewer/model",
        review_job_id="0193a1b2-job",
        closed_at="2026-11-15T12:00:00+00:00",
        closed_by="agent:test",
        closed_early=True,
        report=BlindReadReport(
            cases=1,
            agreement=[
                BlindAgreement(
                    dim="conversation.tone",
                    scale="ordinal",
                    judge_model="judge/served-1",
                    anchor="person",
                    anchor_names=["ana@example.com"],
                    pairs=1,
                    results=1,
                    cases=1,
                    blind_pairs=1,
                    random_pairs=1,
                    table=BlindVerdictTable(
                        scores=[1, 2, 3, 4, 5],
                        counts=[[0] * 5, [0] * 5, [0] * 5, [0, 0, 1, 0, 0], [0] * 5],
                    ),
                ),
                BlindAgreement(
                    dim="conversation.tone",
                    scale="ordinal",
                    judge_model="judge/served-1",
                    anchor="model",
                    anchor_names=["reviewer/model"],
                    served_model="reviewer/model-0613",
                    pairs=1,
                    results=1,
                    cases=1,
                    blind_pairs=1,
                    random_pairs=1,
                    table=BlindVerdictTable(
                        scores=[1, 2, 3, 4, 5],
                        counts=[[0] * 5, [0] * 5, [0, 0, 1, 0, 0], [0] * 5, [0] * 5],
                    ),
                ),
            ],
            reviewer_checks=[
                BlindReviewerCheck(
                    dim="conversation.tone",
                    reviewer="reviewer/model",
                    served_model="reviewer/model-0613",
                    outputs=1,
                    table=BlindVerdictTable(
                        scores=[1, 2, 3, 4, 5],
                        counts=[[0] * 5, [0] * 5, [0] * 5, [0, 0, 1, 0, 0], [0] * 5],
                    ),
                )
            ],
            preferences=[
                BlindPreference(
                    anchor="person",
                    anchor_names=["ana@example.com"],
                    random=True,
                    control="k-control",
                    candidate="k-candidate",
                    planned=1,
                    answered=1,
                    items=1,
                    prefer_candidate=1,
                    prefer_control=0,
                    ties=0,
                    test="anytime",
                    shares=[1.0],
                    stake_items=1,
                    slot_a_share=1.0,
                    slot_a=1,
                    slot_choices=1,
                )
            ],
        ),
    ),
    # A suspect gap the analyst noted during a write, with what reproduces it and where it came from.
    "EvalAnalystGap": lambda: EvalAnalystGap(
        id="gap:0b5b9abb32a03ae7",
        scope_id="uni-1",
        kind="suspect",
        need="the cost per reply of one arm reads lower than its trials' costs",
        why="each of its trials costs more than the mean the key reads",
        workaround="named the arms' order and no figure",
        claim_ids=["c2"],
        figure_keys=["{cost_per_1k.qwen3.8-flash}"],
        calls=[GapToolCall(action="measure_read", arguments={"measure_key": "cost", "by": "arm"})],
        snapshot_id="report-snapshot:0b5b9abb32a03ae7801253cf2df6cfeb",
        report_doc_id="01a180c7-821a-73b1-88ea-98d87dc63523",
        role="analyst",
        session="analyst",
        model="report-writer-model",
        transcript_digest="8" * 64,
        created_by="agent:test",
    ),
    # The first part of an analysis too large for one row, as storage writes it before the analysis's head.
    "EvalAnalysisPart": lambda: EvalAnalysisPart(
        id=stored_part_id("01a180c7-821a-73b1-88ea-98d87dc63523", "8" * 64, 0),
        scope_id="uni-1",
        head_id="01a180c7-821a-73b1-88ea-98d87dc63523",
        ordinal=0,
        text='{"aspects":[{"label":"conversation"',
    ),
    # The second part of a snapshot too large for one row.
    "EvalReportSnapshotPart": lambda: EvalReportSnapshotPart(
        id=stored_part_id("report-snapshot:0b5b9abb32a03ae7801253cf2df6cfeb", "8" * 64, 1),
        scope_id="uni-1",
        head_id="report-snapshot:0b5b9abb32a03ae7801253cf2df6cfeb",
        ordinal=1,
        text='"trials":[]}]}',
    ),
    # The analyst's session of a report, as the store gate writes it beside its report document.
    "EvalReportSession": lambda: EvalReportSession(
        id=report_session_id("01a180c7-821a-73b1-88ea-98d87dc63523", "analyst"),
        scope_id="uni-1",
        report_doc_id="01a180c7-821a-73b1-88ea-98d87dc63523",
        name="analyst",
        digest="8" * 64,
        turns=2,
        session={"format": 2, "snapshot": "report-snapshot:0b5b9abb32a03ae7801253cf2df6cfeb", "session": {}},
    ),
    # A plan the retired report planner stored beside its analysis, held verbatim (``fixtures/retired_writers``).
    "EvalReportPlan": lambda: EvalReportPlan(
        id=report_plan_id("analysis-1"),
        scope_id="uni-1",
        analysis_id="analysis-1",
        campaign_id="campaign-1",
        report_input_digest="0" * 64,
        plan=json.loads((_RETIRED_WRITERS / "01a177f6.plan.json").read_text(encoding="utf-8")),
        generation=ReportPlanProvenance(
            prompt_id="eval_report_plan",
            prompt_version="abcdef012345",
            generator_model="planner-a",
            calls=3,
            repair_attempts=1,
            structure_refusal="the report plan is refused (1 fault(s)): `mode` is 'tradeoff'",
            prose_refusal=None,
            token_cost=0.12,
            user_message_digest="1" * 64,
            generated_at="2026-10-25T00:00:00+00:00",
        ),
    ),
    # Judged as the judge service records it: the score's axis, temperature, sent settings and label key, the dim's
    # judge identity, and the judge's usage row with what its calls were sent with, so the frozen corpus holds every
    # field a judge phase writes.
    "EvalResult": lambda: make_eval_result(
        rubric_scores=[
            RubricScore(
                dim="conversation.tone",
                score=4,
                scale="ordinal",
                output_fingerprint=_LABEL_KEY.output_fingerprint,
                criterion_fingerprint=_LABEL_KEY.criterion_fingerprint,
                axis="capability",
                judge_temperature=0.0,
                judge_sent_settings=_SENT,
            )
        ],
        usage=[
            RoleUsage(
                role="judge",
                model="judge-a",
                served_model="judge-a-2026",
                prompt_tokens=900,
                completion_tokens=300,
                reasoning_tokens=200,
                cost_usd=0.01,
                price_source="provider",
                call_count=1,
                sent_settings=[_SENT],
            )
        ],
        cost_usd=0.01,
        judge_config_ids={"conversation.tone": builtin_judge_config_id("Score the conversation's tone.")},
    ),
    # Judged, labelled, with goal-check proofs and a lease fault, so the frozen corpus holds each field a launch
    # couples (the judge and its temperature, the proofs and their rules) and every job record's faults.
    "EvalRun": lambda: make_eval_run(
        labels=["baseline", "production-2026-10"],
        faults=[_LEASE_FAULT],
        judge_model="judge-a",
        goal_check_proofs={"state.shop.cart.length >= 1": "proven"},
    ),
    "EvalTemplate": make_template,
    "EvalTestCase": make_test_case,
    "EvalTrace": make_eval_trace,
    "JudgeConfig": make_judge_config,
    "OutOfRunSpend": _out_of_run_spend,
    "RubricDimTombstone": lambda: RubricDimTombstone(scope_id="uni-1", key="conversation.tone", deleted_dim_id="d-1"),
    "JudgeConfigTombstone": lambda: JudgeConfigTombstone(
        scope_id="uni-1", rubric_dim_id="conversation.tone", name="tone-strict", deleted_config_id="c-1"
    ),
}


def stored_sample(model: type[EvalBaseModel]) -> dict[str, Any]:
    """A stored document of ``model``, as the store hands it back, after checking it loads untampered.

    Its timestamps are read off a frozen clock (:func:`~packages.evals.tests.clock_support.frozen_clock`), not the wall.

    :param model: A stored model (one :func:`stored_models` returns).
    :ptype model: type[EvalBaseModel]
    :return: A valid document of it, as ``to_dict`` writes one.
    :rtype: dict[str, Any]
    """
    with frozen_clock():
        sample = _SAMPLES[model.__name__]()
    assert type(sample) is model, f"the sample for {model.__name__} is a {type(sample).__name__}"
    document = sample.to_dict()
    assert model.from_dict(document) == sample, "the control: an untampered document reads back whole"
    return document


def sampled_model_names() -> list[str]:
    """The names of the stored models :func:`stored_sample` has a sample for, sorted.

    :return: The model names.
    :rtype: list[str]
    """
    return sorted(_SAMPLES)
