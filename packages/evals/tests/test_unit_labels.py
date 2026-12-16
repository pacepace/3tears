"""A person checks a unit dimension's judge, one unit at a time, from the label queue (#1566).

Each unit a judge scored is an item of its own, shown as its judge read it: the cell's case material, the host's unit
material and that unit's segments. The label is a ``unit_rating``, a document type of its own, and it pairs with the
judge's score of that very text and no other: never a neighbouring unit's, never a whole result's. It calibrates the
unit dimension's judge, and nothing that reads whole results is handed it. Every run here is judged through the real
runner over a scripted judge. The text is invented: a ferry timetable's answers.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from typing import Any

import pytest
from pydantic import ValidationError

from packages.evals.tests.factories import make_aspect_campaign, make_unit_rating, memory_storage
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.unit_rubric_support import (
    CASE_EVIDENCE,
    CELL_DIM,
    UNIT_CRITERION,
    UNIT_DIM,
    FakeUnitJudge,
    UnitReply,
    ferry_cut,
    ferry_template,
    stored_unit_run,
)
from threetears.evals.analysis import AnalysisContextBundle
from threetears.evals.analysis.agreement import (
    judge_agreement,
    judge_key_of,
    person_scores_by_result,
    unit_judge_agreement,
    unit_judge_keys,
)
from threetears.evals.analysis.bundle.assemble import assemble_context_bundle
from threetears.evals.analysis.judge_profiles import judged_unit_ratings, judges_tiers
from threetears.evals.analysis.label_queue import label_handle
from threetears.evals.kernel.errors import ConflictError, NotFoundError, ValidationFailedError
from threetears.evals.kernel.host import EvalHost
from threetears.evals.kernel.unit_rubric import unit_judge_evidence, unit_score
from threetears.evals.ops.label_queue import LabelItem, LabelQueue, label_queue_list, label_queue_rate
from threetears.evals.run.judge_kind import freeze_judge_cases
from threetears.evals.run.ratings import rate_unit
from threetears.evals.schema import EvalResult, EvalRun, JudgedArtifact, UnitRating
from threetears.evals.schema.models import label_key_of
from threetears.evals.schema.versioning import DURABLE_DOC_TYPES

SCOPE = "u"
PERSON = "ana@example.com"
RELAY = "page"
MATERIAL = "Research: the 22:10 is a night boat."


class _Passes(FakeUnitJudge):
    """Passes whichever criterion it is asked, by the key the prompt names."""

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> UnitReply:
        (dim,) = re.findall(r'the single key "(.+?)"', system)
        return UnitReply(content=json.dumps({"reasoning": "read", "criteria_scores": {dim: "pass"}}))


def _attests(*, scope_id: str, caller: str, person: str, operation: str) -> str | None:
    """Vouches by a closed list of one operation, as a host's does: any other name is refused."""
    return person.lower() if (caller, operation) == (RELAY, "label_queue_rate") else None


def _host() -> EvalHost:
    storage, _ = memory_storage()
    return replace(toyhost_host(storage=storage), attests_person=_attests)


async def _judged(*cases: Any, rubric: bool = True) -> tuple[EvalHost, EvalRun, list[EvalResult]]:
    """A run over ``cases``, each a list of its repeats' cuts; its results in case order, then repeat."""
    host = _host()
    run = await stored_unit_run(host, ferry_template(rubric=rubric), cases)
    results = off_loop(host.storage.query_eval_results_by_run, run.id, SCOPE)
    order = {case: at for at, case in enumerate(run.test_case_ids)}
    return host, run, sorted(results, key=lambda result: (order[result.test_case_id], result.k_iteration))


def _queue(host: EvalHost, run: EvalRun, *criteria: str) -> LabelQueue:
    return off_loop(lambda: label_queue_list(host, SCOPE, run_ids=[run.id], criteria=list(criteria) or None, limit=200))


def _rate(host: EvalHost, run: EvalRun, item: LabelItem | str, answer: str, **fields: Any) -> Any:
    handle = item if isinstance(item, str) else item.handle
    return off_loop(
        lambda: label_queue_rate(
            host,
            SCOPE,
            collected_by=RELAY,
            run_ids=[run.id],
            handle=handle,
            **{"person": PERSON, "verdicts": {f"A/{UNIT_DIM}": answer}, **fields},
        )
    )


def _ratings(host: EvalHost) -> list[UnitRating]:
    return off_loop(host.storage.query_unit_ratings, SCOPE)


def _showing(queue: LabelQueue, text: str) -> LabelItem:
    (item,) = [item for item in queue.items if text in item.outputs[0].text]
    return item


# --- the queue -----------------------------------------------------------------------------------------------------


async def test_each_unit_of_a_cell_is_an_item_showing_exactly_what_its_judge_read() -> None:
    cut = ferry_cut("The first leaves at 06:40.", "The last leaves at noon.", material=MATERIAL)
    host, run, (result,) = await _judged([cut])

    queue = _queue(host, run, UNIT_DIM)

    assert queue.total == 2 and {item.kind for item in queue.items} == {"single"}
    for unit, text in enumerate(("06:40", "noon")):
        item, read = _showing(queue, text), unit_judge_evidence(CASE_EVIDENCE, cut, unit)
        assert (item.case_material, item.outputs[0].text) == (read.case_material, read.artifact)
        assert item.case_material.endswith(MATERIAL)
        assert [criterion.question for criterion in item.criteria] == [UNIT_CRITERION.description]
        judged = unit_score(result.unit_scores, UNIT_DIM, unit)
        assert judged is not None and judged.label_key == label_key_of(read, UNIT_CRITERION)
    assert len({item.handle.split("/")[0] for item in queue.items}) == 2, "two handles do not show one result"


async def test_labelling_one_unit_leaves_the_other_and_stores_a_unit_rating_alone() -> None:
    host, run, (result,) = await _judged([ferry_cut("It leaves at 06:40.", "It leaves at noon.", material=MATERIAL)])
    noon = _showing(_queue(host, run, UNIT_DIM), "noon")

    recorded = _rate(host, run, noon, "fail", reason="noon is not the last")

    assert (recorded.recorded, recorded.labelled_by, recorded.replaced) == ("rating", "person", False)
    after = _queue(host, run, UNIT_DIM)
    assert [("06:40" in item.outputs[0].text) for item in after.items] == [True] and after.labelled == {"person": 1}
    (rating,) = _ratings(host)
    assert (rating.result_id, rating.rubric_dim, rating.unit, rating.score) == (result.id, UNIT_DIM, 1, 0)
    assert (rating.rater, rating.collected_by, rating.source) == (PERSON, RELAY, "label_queue:runs")
    assert off_loop(host.storage.query_calibration_ratings, SCOPE) == [], "no read of calibration ratings meets it"


async def test_a_unit_rating_carries_what_its_rater_read_so_it_outlives_the_result() -> None:
    cut = ferry_cut("It leaves at 06:40.", material=MATERIAL)
    host, run, _ = await _judged([cut])

    _rate(host, run, _queue(host, run, UNIT_DIM).items[0], "pass")

    (rating,) = _ratings(host)
    assert rating.rated is not None, rating.rated_withheld
    assert rating.rated.evidence == unit_judge_evidence(CASE_EVIDENCE, cut, 0)
    assert (rating.rated.criterion, rating.rated.judged_artifact) == (UNIT_CRITERION, JudgedArtifact.DOCUMENT)


async def test_a_queue_of_every_criterion_holds_the_outputs_and_their_units_and_keeps_each_outputs_handle() -> None:
    host, run, (result,) = await _judged([ferry_cut("It leaves at 06:40.", "It leaves at noon.")])

    queue = _queue(host, run)

    asked = sorted(item.ask.verdicts[0] for item in queue.items)
    assert asked == [UNIT_DIM, UNIT_DIM, CELL_DIM]
    (whole,) = [item for item in queue.items if item.ask.verdicts == [CELL_DIM]]
    assert whole.handle == label_handle(SCOPE, result.id, CELL_DIM)
    assert whole.case_material == CASE_EVIDENCE.case_material, "a whole output's rater never reads the unit material"


async def test_two_byte_identical_units_are_one_item_whose_label_holds_for_both() -> None:
    same = ferry_cut("It leaves at 06:40.")
    host, run, results = await _judged([same, same])

    queue = _queue(host, run, UNIT_DIM)
    assert queue.total == 1 and queue.measured == 1, "two judge readings of one text"
    _rate(host, run, queue.items[0], "pass")

    assert _queue(host, run, UNIT_DIM).total == 0
    (dimension,) = unit_judge_agreement(_ratings(host), results).dimensions
    assert (dimension.n, dimension.results) == (1, 0), "one answer enters one judge once; one score has no kappa"


async def test_the_same_persons_second_label_of_a_unit_replaces_the_first_and_never_stands_beside_it() -> None:
    host, run, _ = await _judged([ferry_cut("It leaves at 06:40.", "It leaves at noon.")])
    noon = _showing(_queue(host, run, UNIT_DIM), "noon")
    _rate(host, run, noon, "fail")

    again = _rate(host, run, noon, "pass")

    assert again.replaced is True
    assert [(rating.unit, rating.score) for rating in _ratings(host)] == [(1, 1)]


async def test_a_confirmed_draft_of_a_unit_is_kept_apart_and_no_agent_replaces_it() -> None:
    host, run, (result,) = await _judged([ferry_cut("It leaves at 06:40.")])
    (item,) = _queue(host, run, UNIT_DIM).items

    recorded = _rate(host, run, item, "pass", draft_by="drafter/model-x")

    assert recorded.labelled_by == "confirmed_draft"
    assert _queue(host, run, UNIT_DIM).labelled == {"confirmed_draft": 1}
    (draft,) = _ratings(host)
    read = unit_judge_agreement([draft], [result])
    assert read.dimensions == [] and [(each.unit, each.reason) for each in read.unpaired] == [(0, "rated_by_an_agent")]
    with pytest.raises(ConflictError, match="on unit 0 of result"):
        off_loop(
            lambda: rate_unit(
                host.storage,
                result_id=result.id,
                scope_id=SCOPE,
                rubric_dim=UNIT_DIM,
                unit=0,
                rater=PERSON,
                rater_kind="agent",
                score=0,
                reason="an agent's own view",
            )
        )
    assert _ratings(host) == [draft]


async def test_a_unit_with_no_stored_evidence_is_counted_out_with_its_reason() -> None:
    host, run, (result,) = await _judged([ferry_cut("It leaves at 06:40.", "It leaves at noon.")])
    trace = off_loop(host.storage.load_eval_trace, result.id, SCOPE)
    assert trace is not None
    off_loop(host.storage.save_eval_result, result, trace.model_copy(update={"claim_evidence": None}))

    queue = _queue(host, run, UNIT_DIM)

    assert queue.items == [] and queue.excluded == {"no stored evidence": 2}


@pytest.mark.parametrize("suffix", [f"{UNIT_DIM}/7", f"{UNIT_DIM}/x", f"{UNIT_DIM}/-1", f"{UNIT_DIM}/"])
async def test_a_handle_of_no_unit_of_the_queue_is_refused_and_nothing_is_written(suffix: str) -> None:
    host, run, _ = await _judged([ferry_cut("It leaves at 06:40.")])

    with pytest.raises((NotFoundError, ValidationFailedError)):
        _rate(host, run, f"{'0' * 24}/{suffix}", "pass")

    assert _ratings(host) == []


@pytest.mark.parametrize("whole", ["support.tone/voice", "support.tone/1", "support.tone/1/2"])
async def test_a_dimension_whose_name_holds_a_slash_is_labelled_as_it_is_named(whole: str) -> None:
    """A name may hold a slash, and end as a unit's handle does. A whole output's item and a unit's are told apart by
    the handles the queue makes, never by reading one."""
    host = _host()
    per_unit = f"{whole}/0"
    template = ferry_template(rubric=True)
    template = template.model_copy(
        update={
            "rubric": [template.rubric[0].model_copy(update={"name": whole, "scale": "pass_fail"})],
            "unit_rubric": [UNIT_CRITERION.model_copy(update={"name": per_unit})],
        }
    )
    run = await stored_unit_run(
        host, template, [[ferry_cut("It leaves at 06:40.", "It leaves at noon.")]], judge=_Passes()
    )
    (result,) = off_loop(host.storage.query_eval_results_by_run, run.id, SCOPE)

    queue = _queue(host, run)
    assert {item.handle for item in queue.items} == {
        label_handle(SCOPE, result.id, whole),
        label_handle(SCOPE, result.id, per_unit, 0),
        label_handle(SCOPE, result.id, per_unit, 1),
    }
    for item in queue.items:
        _rate(host, run, item, "pass", verdicts={f"A/{item.ask.verdicts[0]}": "pass"})

    (rating,) = off_loop(host.storage.query_calibration_ratings, SCOPE)
    assert rating.rubric_dim == whole
    assert sorted((each.rubric_dim, each.unit) for each in _ratings(host)) == [(per_unit, 0), (per_unit, 1)]


def test_a_whole_outputs_handle_is_what_it_always_was() -> None:
    """Pinned: a page open across an upgrade hands back the handle the older build gave it."""
    assert label_handle("u", "result-1", "support.tone") == "82d1ac3dbaa5e28a06a7f7c7/support.tone"


async def test_a_host_that_vouches_by_a_closed_list_of_operations_is_asked_about_the_queues_own() -> None:
    host, run, _ = await _judged([ferry_cut("It leaves at 06:40.")])
    asked: list[str] = []

    def check(*, scope_id: str, caller: str, person: str, operation: str) -> str | None:
        asked.append(operation)
        return _attests(scope_id=scope_id, caller=caller, person=person, operation=operation)

    _rate(replace(host, attests_person=check), run, _queue(host, run, UNIT_DIM).items[0], "pass")

    assert asked == ["label_queue_rate"]


# --- what a label is read against ----------------------------------------------------------------------------------


async def test_a_label_pairs_with_its_own_units_score_and_no_other() -> None:
    """The judge passed unit 0 and failed unit 1; a person fails unit 1. The one pair is of two fails."""
    host, run, (result,) = await _judged([ferry_cut("It leaves at 06:40.", "It leaves at noon.")])
    _rate(host, run, _showing(_queue(host, run, UNIT_DIM), "noon"), "fail")

    agreement = unit_judge_agreement(_ratings(host), [result])

    (dimension,) = agreement.dimensions
    assert (dimension.n, dimension.exact_agreement, agreement.unpaired) == (1, 1.0, [])
    assert [judge_key_of(dimension)] == unit_judge_keys(result, UNIT_DIM)


async def test_a_label_of_text_the_unit_at_its_index_no_longer_holds_is_unpaired_never_read_against_it() -> None:
    host, run, (result,) = await _judged([ferry_cut("It leaves at 06:40.", "It leaves at noon.")])
    _rate(host, run, _showing(_queue(host, run, UNIT_DIM), "noon"), "fail")
    (rating,) = _ratings(host)
    held = result.unit_scores[UNIT_DIM]
    first, second = held.units
    swapped = held.model_copy(
        update={
            "units": (
                first.model_copy(update={"score": second.score}),
                second.model_copy(update={"score": first.score}),
            )
        }
    )

    moved = unit_judge_agreement([rating], [result.model_copy(update={"unit_scores": {UNIT_DIM: swapped}})])
    gone = unit_judge_agreement(
        [rating],
        [result.model_copy(update={"unit_scores": {UNIT_DIM: held.model_copy(update={"units": (first,)})}})],
    )

    assert moved.dimensions[0].exact_agreement == 1.0, "it follows its text to the index that holds it now"
    assert gone.dimensions == [] and [(each.unit, each.reason) for each in gone.unpaired] == [(1, "dimension_unscored")]


async def test_no_reading_of_whole_results_is_fed_a_units_label() -> None:
    host, run, results = await _judged([ferry_cut("It leaves at 06:40.", "It leaves at noon.")])
    for item in _queue(host, run, UNIT_DIM).items:
        _rate(host, run, item, "pass")
    ratings = off_loop(host.storage.query_calibration_ratings, SCOPE)

    assert judge_agreement(ratings, results).dimensions == [] and person_scores_by_result(ratings, results) == {}
    judge_template = ferry_template().model_copy(update={"id": "judge-tpl", "candidate_kind": "judge"})
    with pytest.raises(ValidationFailedError, match="no judge case could be frozen"):
        off_loop(lambda: freeze_judge_cases(host.storage, template=judge_template, scope_id=SCOPE, from_labels=True))


async def test_enough_agreeing_labels_calibrate_the_unit_judge_and_the_floor_counts_results_never_units() -> None:
    """Thirty results of two units each, every label agreeing with the judge, calibrate it. The same sixty labels' worth
    of units on three results do not: units of one result are one result."""
    many, run, results = await _judged(*[[ferry_cut(f"Boat {n} at 06:40.", f"Boat {n} at noon.")] for n in range(30)])
    few, few_run, few_results = await _judged(
        *[[ferry_cut(*(f"Boat {n}.{u} at {'noon' if u % 2 else '06:40'}." for u in range(20)))] for n in range(3)]
    )
    for host, over in ((many, run), (few, few_run)):
        for item in _queue(host, over, UNIT_DIM).items:
            _rate(host, over, item, "fail" if "noon" in item.outputs[0].text else "pass")

    def tier(host: EvalHost, over: EvalRun, read: list[EvalResult]) -> Any:
        tiers = off_loop(lambda: judges_tiers(host.storage, SCOPE, [over], read))
        return next(each for each in tiers if each.rubric_dim == UNIT_DIM)

    calibrated, thin = tier(many, run, results), tier(few, few_run, few_results)
    assert (calibrated.calibration.n, calibrated.calibration.results, calibrated.tier) == (60, 30, "calibrated")
    assert (thin.calibration.n, thin.calibration.results, thin.tier) == (60, 3, "undetermined")


async def test_a_run_with_no_unit_dimension_asks_the_store_for_no_unit_rating() -> None:
    class _Refusing:
        def query_unit_ratings(self, scope_id: str, /) -> list[UnitRating]:
            raise AssertionError("asked for unit ratings no result calls for")

    host, _, results = await _judged([ferry_cut("It leaves at 06:40.")])
    plain = [result.model_copy(update={"unit_scores": {}}) for result in results]

    assert judged_unit_ratings(_Refusing(), SCOPE, plain) == []  # type: ignore[arg-type]
    assert off_loop(lambda: judged_unit_ratings(host.storage, SCOPE, results)) == []


async def test_a_bundle_reads_unit_labels_apart_from_ratings_of_whole_results_and_is_fingerprinted_over_them() -> None:
    host, run, _ = await _judged(*[[ferry_cut(f"Boat {n} at 06:40.", f"Boat {n} at noon.")] for n in range(3)])
    campaign = make_aspect_campaign(scope_id=SCOPE, run_ids=[run.id], subject_id=run.subject_snapshot.subject_id)

    def bundle() -> AnalysisContextBundle:
        return off_loop(lambda: assemble_context_bundle(campaign, storage=host.storage, profile=host.profile))

    before = bundle()
    for item in _queue(host, run, UNIT_DIM).items:
        _rate(host, run, item, "fail" if "noon" in item.outputs[0].text else "pass")
    after = bundle()

    assert before.unit_judge_agreement is None and before.evidence is not None and after.evidence is not None
    assert "unit_judge_agreement" not in before.model_dump(mode="json")
    assert before.evidence.unit_ratings is None and after.evidence.unit_ratings is not None
    assert before.evidence.ratings == after.evidence.ratings, "a unit's label is no rating of a whole result"
    assert after.judge_agreement.ratings_read == 0 and after.unit_judge_agreement is not None
    (row,) = after.unit_judge_agreement.dimensions
    assert (row.rubric_dim, row.n, row.results, row.exact_agreement) == (UNIT_DIM, 6, 3, 1.0)


# --- the document --------------------------------------------------------------------------------------------------


def test_a_unit_rating_needs_its_unit_and_a_label_key_and_its_id_is_over_the_unit() -> None:
    first, second = make_unit_rating(unit=0), make_unit_rating(unit=1)

    assert first.id != second.id and first.id.startswith("unit-rating:")
    assert UnitRating.from_dict(first.to_dict()) == first
    with pytest.raises(ValidationError, match="unit\n  Field required"):
        UnitRating(**{key: value for key, value in first.model_dump().items() if key not in {"unit", "id"}})
    with pytest.raises(ValidationError, match="carries the label key"):
        make_unit_rating(output_fingerprint=None, criterion_fingerprint=None)
    with pytest.raises(
        ValidationError, match=r"id .* is not the one \(result_id, rubric_dim, unit, rater, rater_kind\)"
    ):
        make_unit_rating(id=second.id)


def test_the_operator_wipe_covers_unit_ratings_and_a_core_reset_keeps_them() -> None:
    storage, _ = memory_storage()
    storage.save_unit_rating(make_unit_rating())

    assert "unit_rating" in DURABLE_DOC_TYPES
    storage.reset_core(["uni-1"])
    storage.nuke_all_eval_data(["uni-1"], include_durable=False)
    assert len(storage.query_unit_ratings("uni-1")) == 1
    assert storage.nuke_all_eval_data(["uni-1"], include_durable=True)["unit_rating"] == 1
    assert storage.query_unit_ratings("uni-1") == []
