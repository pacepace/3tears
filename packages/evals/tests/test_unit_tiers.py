"""One judge asked one criterion of whole outputs and of units is two measurements, and neither stands in for the other.

The same pass/fail criterion, in the same words, may be a rubric dimension of one template and a unit dimension of
another, asked by the same judge. What people say of whole outputs does not show how that judge reads one unit, nor the
reverse: so each has its own tier, wherever a tier is decided, read from a stored judge profile, looked up or said
(#1566). The text is a ferry timetable's answers.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from packages.evals.tests.factories import (
    make_aspect_campaign,
    make_calibration_rating,
    make_eval_result,
    make_eval_run,
    make_template,
    make_unit_rating,
    memory_storage,
)
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from threetears.evals.analysis.agreement import judge_key, judge_key_of, tier_for_judges, unit_judge_keys
from threetears.evals.analysis.judge_profiles import judges_tiers
from threetears.evals.analysis.lens_text import tier_sentence
from threetears.evals.kernel import EvalStorage, withhold_failure_detail
from threetears.evals.kernel.errors import ValidationFailedError
from threetears.evals.run import RunnerOptions, execute_run
from threetears.evals.kernel.evidence_tiers import JudgeEvidenceTier
from threetears.evals.kernel.judge_cases import (
    JudgeKindOverlays,
    JUDGE_KIND,
    JUDGE_CASE_KEY,
    AuthoredJudgeCase,
    JudgeCase,
    JudgeTrial,
    judge_case_of,
)
from threetears.evals.ops.judge_profiles import JudgeProfilesRecord, judge_profiles_record
from threetears.evals.ops.judge_cases import JudgeCaseAuthor, judge_cases_list
from threetears.evals.run.definition_seed import SeedJudgeCase
from threetears.evals.run.judge_kind import author_judge_case, freeze_judge_cases, judge_kind
from threetears.evals.analysis import judge_kind_readings
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.analysis.campaign_bundle import CampaignBundle
from threetears.evals.analysis.service import assemble_campaign_bundle
from packages.evals.tests.bound_client_support import BoundClientDouble
from packages.evals.tests.fixtures.toyhost.judge import ToyJudgeCompletion
from packages.evals.tests.off_loop import off_loop
from threetears.evals.schema import EvalResult, EvalRun, UnitDimScores, UnitScore
from threetears.evals.schema.models import RubricDim, RubricScore

_CRITERION = RubricDim(
    name="ferry.answers_the_question", description="the answer says when", scale="pass_fail", judge="builtin"
)
_DIM = _CRITERION.name
_CONFIG = "builtin:abc123abc123"
_BEFORE = "2026-03-01T00:00:00+00:00"
_N = 30
#: The content digest and id of the whole output's case below, as `.27` derives them.
_WHOLE_DIGEST = "05502a04a2bbaa9c6db917d6e094491e7123f396bdc3003a0dcc2e7a3416bcee"
_WHOLE_ID = "44c6b9cb-c76b-530d-b0f5-ce87b612b899"


def _score(kind: str, index: int) -> RubricScore:
    return RubricScore(
        dim=_DIM,
        scale="pass_fail",
        axis="capability",
        score=index % 2,
        served_model="judge-a",
        judge_temperature=0.0,
        output_fingerprint=f"{index:064x}" if kind == "whole" else f"{index + 1000:064x}",
        criterion_fingerprint="c" * 64,
    )


def _world(storage: EvalStorage) -> tuple[list[EvalRun], list[EvalResult]]:
    """Two completed runs the one judge scored: a template asking the criterion of whole outputs, and one of units."""
    runs, results = [], []
    for kind in ("whole", "units"):
        template = make_template(
            id=f"tpl-{kind}",
            name=kind,
            rubric=[_CRITERION] if kind == "whole" else [],
            unit_rubric=[_CRITERION] if kind == "units" else [],
            created_at=_BEFORE,
            updated_at=_BEFORE,
        )
        storage.save_template(template)
        run = make_eval_run(id=f"run-{kind}", template_id=template.id, status="completed")
        storage.save_eval_run(run)
        runs.append(run)
        for index in range(_N):
            score = _score(kind, index)
            judged: dict[str, Any] = (
                {"rubric_scores": [score], "judge_config_ids": {_DIM: _CONFIG}}
                if kind == "whole"
                else {
                    "rubric_scores": [],
                    "unit_scores": {
                        _DIM: UnitDimScores(
                            segmentation="answers", judge_config_id=_CONFIG, units=(UnitScore(unit=0, score=score),)
                        )
                    },
                }
            )
            results.append(
                make_eval_result(id=f"{kind}-{index}", eval_run_id=run.id, test_case_id=f"tc-{index}", **judged)
            )
            storage.save_eval_result(results[-1])
    return runs, results


def _label(storage: EvalStorage, kind: str, *, agree: bool) -> None:
    """A person's label of every result of ``kind``, all agreeing with the judge or all against it."""
    for index in range(_N):
        score = _score(kind, index)
        said: dict[str, Any] = {
            "run_id": f"run-{kind}",
            "result_id": f"{kind}-{index}",
            "rubric_dim": _DIM,
            "scale": "pass_fail",
            "score": score.score if agree else 1 - score.score,
            "output_fingerprint": score.output_fingerprint,
            "criterion_fingerprint": score.criterion_fingerprint,
        }
        if kind == "whole":
            storage.save_calibration_rating(make_calibration_rating(**said))
        else:
            storage.save_unit_rating(make_unit_rating(unit=0, **said))


def _tiers(storage: EvalStorage, runs: list[EvalRun], results: list[EvalResult]) -> dict[str, JudgeEvidenceTier]:
    """The tier each kind of reading looks up for its judge, by kind, through the lookup every reading uses."""
    tiers = judges_tiers(storage, "uni-1", runs, results)
    whole, unit = judge_key(results[0], _DIM), unit_judge_keys(results[-1], _DIM)[0]
    assert whole is not None
    found = {}
    for kind, key in (("whole", whole), ("units", unit)):
        (found[kind],) = [tier for tier in tiers if judge_key_of(tier) == key]
        assert tier_for_judges(tiers, [key]) == found[kind].tier
    return found


@pytest.mark.parametrize(("labelled", "other"), [("whole", "units"), ("units", "whole")])
def test_labels_of_one_kind_calibrate_that_kind_alone(labelled: str, other: str) -> None:
    storage, _ = memory_storage()
    runs, results = _world(storage)
    _label(storage, labelled, agree=True)

    tiers = _tiers(storage, runs, results)

    assert (tiers[labelled].tier, tiers[labelled].calibration.n) == ("calibrated", _N)
    assert (tiers[other].tier, tiers[other].calibration.n) == ("undetermined", 0), "no one has checked it there"


@pytest.mark.parametrize(("good", "bad"), [("whole", "units"), ("units", "whole")])
def test_labels_of_both_kinds_are_both_read_and_neither_is_discarded(good: str, bad: str) -> None:
    storage, _ = memory_storage()
    runs, results = _world(storage)
    _label(storage, good, agree=True)
    _label(storage, bad, agree=False)

    tiers = _tiers(storage, runs, results)

    assert (tiers[good].calibration.agreement, tiers[good].calibration.state) == (1.0, "met")
    assert (tiers[bad].calibration.agreement, tiers[bad].calibration.state) == (-1.0, "not_met")
    assert tiers[bad].tier != "calibrated"


def test_a_tier_says_which_it_is_of() -> None:
    storage, _ = memory_storage()
    runs, results = _world(storage)

    tiers = _tiers(storage, runs, results)

    assert "each unit" in tier_sentence(tiers["units"]) and "each unit" not in tier_sentence(tiers["whole"])
    assert "per_unit" not in tiers["whole"].model_dump(mode="json"), "a whole output's tier is stored as it was"


def test_a_report_never_states_one_kinds_tier_on_a_row_of_the_other() -> None:
    """Two aspects of one campaign read the dimension both ways, and only the units' judge has been checked: the
    dimension's row reads the lead aspect's whole outputs, so it and the caveats state no one's check of the units."""
    storage, _ = memory_storage()
    runs, _ = _world(storage)
    _label(storage, "units", agree=True)
    host = toyhost_host(storage=storage)
    bundles = []
    for run in runs:
        campaign = make_aspect_campaign(
            scope_id="uni-1", run_ids=[run.id], subject_id=run.subject_snapshot.subject_id, label=run.id
        )
        storage.save_campaign(campaign)
        bundles.append(assemble_campaign_bundle(host, campaign.id, "uni-1"))
    whole, units = bundles[0].aspects[0], bundles[1].aspects[0]
    assert [(tier.per_unit, tier.tier) for tier in units.judge_evidence_tiers] == [(True, "calibrated")]
    both = bundles[0].model_copy(update={"aspects": [whole.model_copy(update={"judge_evidence_tiers": []}), units]})

    read = report_input(both)

    assert read.judged[_DIM].calibration is None and read.judged[_DIM].tier == "undetermined"
    assert _DIM not in read.caveats.judge_tiers


def test_a_bundle_stored_before_a_tier_said_it_was_of_units_still_states_its_judge() -> None:
    """In the form `.27` stored: the dimension's measure names its unit dimension, and its tier says nothing. Such a tier
    is of units where its own aspect reads the dimension per unit, and of whole outputs everywhere else."""
    storage, _ = memory_storage()
    runs, _ = _world(storage)
    _label(storage, "units", agree=True)
    host = toyhost_host(storage=storage)
    bundles = []
    for run in runs:
        campaign = make_aspect_campaign(
            scope_id="uni-1", run_ids=[run.id], subject_id=run.subject_snapshot.subject_id, label=run.id
        )
        storage.save_campaign(campaign)
        stored = assemble_campaign_bundle(host, campaign.id, "uni-1").to_dict()
        for aspect in stored["aspects"]:
            aspect.pop("unit_judge_agreement", None)
            for tier in aspect["judge_evidence_tiers"]:
                tier.pop("per_unit", None)
        bundles.append(CampaignBundle.from_dict(stored))
    whole, units = bundles

    read = report_input(units)

    assert (read.judged[_DIM].judge_model, read.judged[_DIM].calibration) == ("judge-a", "met")
    assert (read.judged[_DIM].calibration_ratings, read.caveats.judge_tiers) == (_N, {_DIM: "calibrated"})
    both = report_input(whole.model_copy(update={"aspects": [whole.aspects[0], units.aspects[0]]}))
    assert (both.judged[_DIM].calibration, both.caveats.judge_tiers) == ("insufficient", {_DIM: "undetermined"})


# --- a stored judge profile ----------------------------------------------------------------------------------------


def _record_profile(storage: EvalStorage, kind: str) -> None:
    """Author thirty cases on ``kind``'s template, have the judge answer every one as labelled, and record its profile.

    Authored and recorded through their own operations; the trials between are written as the judge kind writes them,
    which :func:`test_the_judge_kind_records_which_of_the_two_a_trial_was_asked` holds it to."""
    host = toyhost_host(storage=storage)
    subject = storage.load_template(f"tpl-{kind}", "uni-1")
    assert subject is not None
    battery = make_template(id=f"judge-{kind}", name=f"judge-{kind}", candidate_kind=JUDGE_KIND, rubric=[])
    storage.save_template(battery)
    authored = [
        author_judge_case(
            subject,
            _DIM,
            output=f"{kind} answer {index}",
            case_material="the timetable",
            expected=index % 2,
            note="read it",
            author="ana",
        )
        for index in range(_N)
    ]
    frozen = freeze_judge_cases(storage, template=battery, scope_id="uni-1", authored=authored).cases
    run = make_eval_run(id=f"judge-run-{kind}", template_id=battery.id, candidate_kind=JUDGE_KIND, status="completed")
    storage.save_eval_run(run)
    for index, held in enumerate(frozen):
        stored = storage.load_test_case(held.test_case_id, "uni-1")
        assert stored is not None
        case = judge_case_of(stored)
        assert case is not None and case.per_unit == (kind == "units")
        trial = JudgeTrial(
            test_case_id=stored.id,
            dim=case.dim,
            scale=case.scale,
            axis="capability",
            criterion_digest=case.criterion_digest(),
            case_digest=case.content_digest(),
            source_result_id=None,
            labels=case.labels,
            outcome="scored",
            score=case.labels[0].score,
            reasoning="read",
            served_model="judge-a",
            judge_config_id=_CONFIG,
            judge_temperature=0.0,
        )
        storage.save_eval_result(
            make_eval_result(
                id=f"trial-{kind}-{index}",
                eval_run_id=run.id,
                test_case_id=stored.id,
                rubric_scores=[],
                kind_payload=trial.model_dump(mode="json"),
            )
        )
    judge_profiles_record(host, JudgeProfilesRecord(judge_run_ids=[run.id]), "uni-1")


@pytest.mark.parametrize(("profiled", "other"), [("whole", "units"), ("units", "whole")])
def test_a_profile_measured_on_one_kind_is_read_for_that_kind_alone(profiled: str, other: str) -> None:
    storage, _ = memory_storage()
    runs, results = _world(storage)
    _record_profile(storage, profiled)

    tiers = _tiers(storage, runs, results)

    assert tiers[profiled].tier == "calibrated" and tiers[profiled].from_profile is not None
    assert tiers[other].tier == "undetermined" and tiers[other].from_profile is None
    assert tiers[other].consulted_profile is None


def _authored(storage: EvalStorage, kind: str, output: str = "at noon") -> AuthoredJudgeCase:
    subject = storage.load_template(f"tpl-{kind}", "uni-1")
    assert subject is not None
    return author_judge_case(
        subject, _DIM, output=output, case_material="the timetable", expected="fail", note="wrong", author="ana"
    )


@pytest.mark.parametrize("door", ["seed", "action"])
def test_a_unit_case_keeps_its_texts_edges_and_a_whole_outputs_are_trimmed_as_they_always_were(door: str) -> None:
    """Flips if a door trims a unit case's texts (the run's call sends them verbatim, so the case would have another
    label key than the unit it was built from), or if a whole output's are no longer trimmed: its id is over the trimmed
    text, so a corpus seeded again would store its case a second time."""
    storage, _ = memory_storage()
    _world(storage)
    texts = {"output": "at noon\n", "case_material": "the timetable\n\nfound\n", "subject": " the desk\n"}

    def written(kind: str, **edges: str) -> AuthoredJudgeCase:
        subject = storage.load_template(f"tpl-{kind}", "uni-1")
        assert subject is not None
        if door == "seed":
            return SeedJudgeCase(
                judge_template="judge",
                criterion_template=subject.id,
                criterion=_DIM,
                expected="fail",
                note="wrong",
                author="ana",
                **edges,
            ).authored(subject)
        case = JudgeCaseAuthor(
            template_id="judge",
            criterion_template_id=subject.id,
            criterion=_DIM,
            expected="fail",
            note="wrong",
            **edges,
        )
        return author_judge_case(
            subject,
            case.criterion,
            output=case.output,
            case_material=case.case_material,
            expected=case.expected,
            note=case.note,
            author="ana",
            subject=case.subject,
        )

    unit, whole = written("units", **texts), written("whole", **texts)

    assert {name: getattr(unit, name) for name in texts} == texts
    read = JudgeCase.from_authored(unit).evidence
    assert (read.artifact, read.case_material, read.subject) == tuple(texts.values())
    trimmed = written("whole", **{name: text.strip() for name, text in texts.items()})
    assert JudgeCase.from_authored(whole).content_digest() == JudgeCase.from_authored(trimmed).content_digest()
    with pytest.raises(ValidationFailedError):
        written("whole", **{**texts, "output": "\n"})


@pytest.mark.parametrize("order", [("whole", "units"), ("units", "whole")])
def test_one_text_judged_whole_and_as_a_unit_is_two_cases_whichever_is_written_first(order: tuple[str, str]) -> None:
    storage, _ = memory_storage()
    _world(storage)
    battery = make_template(id="judge", name="judge", candidate_kind=JUDGE_KIND, rubric=[])
    storage.save_template(battery)

    ids = {
        kind: freeze_judge_cases(storage, template=battery, scope_id="uni-1", authored=[_authored(storage, kind)])
        .cases[0]
        .test_case_id
        for kind in order
    }

    stored = {case.id: case for case in storage.query_test_cases("uni-1", template_id=battery.id)}
    assert len(stored) == 2 and {kind: stored[ids[kind]].judged_per_unit for kind in ids} == {
        "whole": False,
        "units": True,
    }
    assert stored[ids["whole"]].content_hash == _WHOLE_DIGEST and ids["whole"] == _WHOLE_ID, "as it always was"
    for case in stored.values():
        read = judge_case_of(case)
        assert read is not None and read.content_digest() == case.content_hash
        assert "per_unit" not in str(case.host_payload), "an older build's judge kind refuses a key it does not know"


@pytest.mark.parametrize("broken", ["another case", "the case a trial used"])
def test_a_case_this_build_cannot_read_refuses_no_recording(broken: str) -> None:
    """A trial holds its own criterion, labels and verdict, so recording reads no case: one of the battery's, whether
    the runs used it or not, cannot refuse what the runs measured."""
    storage, _ = memory_storage()
    runs, results = _world(storage)
    _record_profile(storage, "units")
    host = toyhost_host(storage=storage)
    stored = storage.query_test_cases("uni-1", template_id="judge-units")[0]
    unreadable = {"host_payload": {JUDGE_CASE_KEY: {"dim": _DIM}}}
    if broken == "another case":
        unreadable["id"] = "never-run"  # type: ignore[assignment]
    storage.save_test_case(stored.model_copy(update=unreadable))

    again = judge_profiles_record(host, JudgeProfilesRecord(judge_run_ids=["judge-run-units"]), "uni-1")

    assert [entry.profile.cases for entry in again.profiles] == [_N] and not again.unread
    assert _tiers(storage, runs, results)["units"].tier == "calibrated"


class FakeBothWaysJudge(
    BoundClientDouble
):  # parity-exempt: BoundClientDouble supplies the client surface; this scripts one verdict
    """Passes whatever the criterion is asked of."""

    model_name = "judge-a"

    async def generate(
        self, *, system: str, user: str, response_format: dict[str, str] | None = None
    ) -> ToyJudgeCompletion:
        del system, user, response_format
        return ToyJudgeCompletion(
            content=json.dumps({"reasoning": "read", "criteria_scores": {_DIM: "pass"}}),
            input_tokens=10,
            output_tokens=5,
            cost_usd=0.0,
            price_source="test",
            model="judge-a",
            temperature=0.0,
        )


async def test_the_judge_kind_records_which_of_the_two_a_trial_was_asked() -> None:
    """One judge campaign over a case of each kind, through the engine's runner: two readings, each found by its own
    judge key and by no other, and a listing that says which case is of a unit."""
    storage, _ = memory_storage()
    off_loop(_world, storage)
    host = toyhost_host(storage=storage, clients=lambda role, model, *, temperature=None: FakeBothWaysJudge())
    battery = make_template(id="judge", name="judge", candidate_kind=JUDGE_KIND, rubric=[], goal_state_checks=[])
    off_loop(storage.save_template, battery)
    stored = {kind: off_loop(storage.load_template, f"tpl-{kind}", "uni-1") for kind in ("whole", "units")}
    subjects = {kind: template for kind, template in stored.items() if template is not None}
    assert len(subjects) == 2
    authored = [
        author_judge_case(
            subject,
            _DIM,
            output=f"{kind}: at noon",
            case_material="the timetable",
            expected="pass",
            note="right",
            author="ana",
        )
        for kind, subject in subjects.items()
    ]
    frozen = off_loop(lambda: freeze_judge_cases(storage, template=battery, scope_id="uni-1", authored=authored).cases)
    case_ids = [case.test_case_id for case in frozen]
    kind = off_loop(
        judge_kind,
        storage,
        host.completion_clients("a judge campaign"),
        model="judge-a",
        scope_id="uni-1",
        failure_describer=withhold_failure_detail,
        overlays=JudgeKindOverlays(),
    )
    run = make_eval_run(
        id="judge-run",
        template_id=battery.id,
        candidate_kind=JUDGE_KIND,
        candidate_model="judge-a",
        k_runs=1,
        test_case_ids=case_ids,
        overlays=JudgeKindOverlays().model_dump(mode="json"),
    )
    off_loop(storage.save_eval_run, run)
    async with kind:
        await execute_run(
            host,
            run=run,
            template=battery,
            test_cases=off_loop(storage.load_test_cases_by_ids, case_ids, "uni-1"),
            judge_service=None,
            options=RunnerOptions(candidate_kinds={JUDGE_KIND: lambda _cell: kind}),
        )

    readings = judge_kind_readings(off_loop(storage.query_eval_results_by_run, run.id, "uni-1"))

    assert not readings.unread
    assert [(reading.key.per_unit, reading.cases) for reading in readings.readings] == [(False, 1), (True, 1)]
    for reading in readings.readings:
        assert readings.reading(reading.key) is reading, "a lookup by judge alone finds its own kind"
        assert reading.label_agreement is not None and reading.label_agreement.per_unit == reading.key.per_unit
        assert reading.criterion_digest.startswith("unit:") == reading.key.per_unit
    listed = off_loop(judge_cases_list, host, battery.id, "uni-1").cases
    assert {case.test_case_id: case.per_unit for case in listed} == {case_ids[0]: False, case_ids[1]: True}
