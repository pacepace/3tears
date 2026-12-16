"""A blind read over a unit dimension: people check its judge on a random sample of cases, one unit of each (#1566).

An item is a case, shown as one unit of one of its repeats, exactly as that unit's judge read it, so no two answers are
of one case and the read's statistics hold as they stand. The close writes each answer as a ``unit_rating`` that pairs
with the judge's score of that unit. Unit dimensions are asked alone, over one arm. The read's actions and their names
are the ones every blind read has. Runs are judged through the real runner; the text is a ferry timetable's answers.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from packages.evals.tests.factories import make_aspect_campaign, memory_storage
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.unit_rubric_support import (
    CASE_EVIDENCE,
    CELL_DIM,
    UNIT_DIM,
    UNIT_JUDGE,
    ferry_cut,
    ferry_template,
    stored_unit_run,
)
from threetears.evals.analysis.agreement import unit_judge_agreement
from threetears.evals.kernel.errors import ValidationFailedError
from threetears.evals.kernel.host import EvalHost
from threetears.evals.kernel.unit_rubric import unit_judge_evidence
from threetears.evals.ops.analysis import CampaignChanges, campaign_update
from threetears.evals.ops.blind_reads import (
    BlindReadLine,
    blind_read_answer,
    blind_read_close,
    blind_read_create,
    blind_read_sheet,
    blind_read_sitting_create,
)
from threetears.evals.schema import ClaimEvidence, EvalRun, UnitRating
from threetears.evals.schema.blind_read import BlindRead, BlindSheet

SCOPE = "u"
PERSON = "ana@example.com"
RELAY = "page"


def _attests(*, scope_id: str, caller: str, person: str, operation: str) -> str | None:
    """Vouches by a closed list of operations, as a host's does."""
    return person if (caller, operation) == (RELAY, "blind_read_answer") else None


def _host() -> EvalHost:
    return replace(toyhost_host(storage=memory_storage()[0]), attests_person=_attests)


def _case(n: int) -> ClaimEvidence:
    """A case of three units: the judge fails the one that says noon, and passes the rest."""
    return ferry_cut(f"Boat {n} at 06:40.", f"Boat {n} at noon.", f"Boat {n} at 22:10.", material=f"Research on {n}.")


async def _judged(*cases: list[ClaimEvidence], host: EvalHost | None = None) -> tuple[EvalHost, EvalRun]:
    host = host or _host()
    return host, await stored_unit_run(host, ferry_template(rubric=True), cases)


def _draw(host: EvalHost, run: EvalRun, *criteria: str, **fields: Any) -> BlindReadLine:
    return off_loop(
        lambda: blind_read_create(
            host, SCOPE, **{"created_by": "ana", "run_ids": [run.id], "criteria": list(criteria) or None, **fields}
        )
    )


def _read(host: EvalHost, read_id: str) -> BlindRead:
    read, _ = off_loop(host.storage.load_blind_read_with_etag, read_id, SCOPE)
    assert read is not None
    return read


def _sheet(host: EvalHost, read_id: str) -> BlindSheet:
    return off_loop(blind_read_sheet, host, read_id, SCOPE)


def _answer(host: EvalHost, read_id: str, item: str, verdict: str) -> None:
    off_loop(
        lambda: blind_read_answer(
            host,
            read_id,
            SCOPE,
            collected_by=RELAY,
            person=PERSON,
            item=item,
            verdicts={f"A/{UNIT_DIM}": verdict},
        )
    )


def _ratings(host: EvalHost) -> list[UnitRating]:
    return off_loop(host.storage.query_unit_ratings, SCOPE)


async def test_an_item_is_a_case_shown_as_one_unit_as_its_judge_read_it() -> None:
    host, run = await _judged(*[[_case(n), _case(n + 100)] for n in range(14)])

    line = _draw(host, run, UNIT_DIM)

    read = _read(host, line.read_id)
    assert len(read.items) == 14 and {item.case_id for item in read.items} == set(run.test_case_ids), "a case, once"
    for item in read.items:
        (output,) = item.outputs
        assert output.unit is not None
        trace = off_loop(host.storage.load_eval_trace, output.result_id, SCOPE)
        assert trace is not None and trace.claim_evidence is not None
        assert output.evidence == unit_judge_evidence(CASE_EVIDENCE, trace.claim_evidence, output.unit)
    assert len({item.outputs[0].unit for item in read.items}) > 1, "the unit is drawn, never always the first"
    sheet = _sheet(host, line.read_id)
    assert all("Research on" in item.case_material and len(item.outputs) == 1 for item in sheet.items)
    assert "unit" not in sheet.model_dump_json().replace(UNIT_DIM, ""), "the sheet names no unit"


async def test_the_same_population_draws_the_same_units_and_a_second_read_draws_others() -> None:
    host, run = await _judged(*[[_case(n)] for n in range(12)])

    first, second = (_read(host, _draw(host, run, UNIT_DIM).read_id) for _ in range(2))

    def units(read: BlindRead) -> dict[str, int | None]:
        return {item.case_id: item.outputs[0].unit for item in read.items}

    assert first.draw.population_digest == second.draw.population_digest
    assert units(first) != units(second)


async def test_closing_writes_each_answer_as_its_units_rating_and_reads_the_judge_by_them() -> None:
    # Every unit of a case gets one verdict, half the cases each, so the answers hold both whichever units are drawn:
    # agreement over one verdict alone is undefined, and would count no result.
    cut = [ferry_cut(*[f"Boat {n}.{at} {'at noon' if n % 2 else 'at 06:40'}." for at in range(3)]) for n in range(6)]
    host, run = await _judged(*[[case] for case in cut])
    read_id = _draw(host, run, UNIT_DIM).read_id
    for item in _sheet(host, read_id).items:
        _answer(host, read_id, item.item, "fail" if "noon" in item.outputs[0].text else "pass")

    closed = off_loop(lambda: blind_read_close(host, read_id, SCOPE, closed_by="ana"))

    shown = {(item.outputs[0].result_id, item.outputs[0].unit) for item in _read(host, read_id).items}
    ratings = _ratings(host)
    assert {(rating.result_id, rating.unit) for rating in ratings} == shown and len(ratings) == 6
    assert all(rating.rated is not None for rating in ratings), [rating.rated_withheld for rating in ratings]
    assert off_loop(host.storage.query_calibration_ratings, SCOPE) == []
    assert (closed.ratings_written, closed.ratings_not_written) == (6, [])
    (check,) = closed.checks
    assert (check.dim, check.pairs, check.results, check.cases, check.agreed) == (UNIT_DIM, 6, 6, 6, 6)
    assert check.random_results == 6
    results = off_loop(host.storage.query_eval_results_by_run, run.id, SCOPE)
    (row,) = unit_judge_agreement(ratings, results).dimensions
    assert (row.n, row.exact_agreement) == (6, 1.0), "each label pairs with its own unit's score"


async def test_a_read_closed_with_its_ratings_unwritten_writes_them_when_closed_again() -> None:
    host, run = await _judged(*[[_case(n)] for n in range(3)])
    read_id = _draw(host, run, UNIT_DIM).read_id
    for item in _sheet(host, read_id).items:
        _answer(host, read_id, item.item, "pass")
    read = _read(host, read_id)
    off_loop(host.storage.save_blind_read, read.model_copy(update={"closed_at": "2026-12-16T00:00:00+00:00"}))

    again = off_loop(lambda: blind_read_close(host, read_id, SCOPE, closed_by="ana"))

    assert again.ratings_written == 3 and len(_ratings(host)) == 3


async def test_criteria_of_whole_outputs_and_of_units_are_two_reads() -> None:
    host, run = await _judged([_case(0)])

    with pytest.raises(
        ValidationFailedError, match="an item shows one text|a blind read's item shows one text"
    ) as mixed:
        _draw(host, run, CELL_DIM, UNIT_DIM)

    assert mixed.value.remedy is not None and "draw two reads" in mixed.value.remedy
    assert CELL_DIM in mixed.value.remedy and UNIT_DIM in mixed.value.remedy


async def test_a_pair_over_units_is_refused_saying_why_and_so_is_a_sitting() -> None:
    host, control = await _judged(*[[_case(n)] for n in range(4)])
    assert control.template_id is not None
    template = off_loop(host.storage.load_template, control.template_id, SCOPE)
    assert template is not None
    candidate = await stored_unit_run(
        host, template, [[_case(n)] for n in range(4)], candidate_model="test/other", over=control
    )
    last = await stored_unit_run(
        host, template, [[_case(n)] for n in range(4)], candidate_model="test/third", over=control
    )
    campaign = make_aspect_campaign(
        scope_id=SCOPE, run_ids=[control.id, candidate.id, last.id], subject_id=control.subject_snapshot.subject_id
    )
    off_loop(host.storage.save_campaign, campaign)
    other, third = (
        off_loop(host.storage.query_eval_results_by_run, run.id, SCOPE)[0].variant_key for run in (candidate, last)
    )
    off_loop(
        lambda: campaign_update(
            host, campaign.id, CampaignChanges(control_from_run_id=control.id), SCOPE, updated_by="ana"
        )
    )
    over: dict[str, Any] = {"created_by": "ana", "campaign_id": campaign.id}
    whole = off_loop(lambda: blind_read_create(host, SCOPE, candidate=other, criteria=[CELL_DIM], **over))
    assert [arm.role for arm in whole.arms] == ["control", "candidate"], "the control: the pair is drawn on an output"

    with pytest.raises(ValidationFailedError, match="checks the judge against people, and compares no arms") as pair:
        off_loop(lambda: blind_read_create(host, SCOPE, candidate=other, criteria=[UNIT_DIM], **over))

    assert pair.value.remedy is not None and "run_ids" in pair.value.remedy
    with pytest.raises(ValidationFailedError, match="compares no arms"):
        off_loop(lambda: blind_read_sitting_create(host, SCOPE, candidates=[other, third], criteria=[UNIT_DIM], **over))


async def test_the_unit_judges_own_model_is_refused_as_reviewer() -> None:
    host, run = await _judged([_case(0)])

    with pytest.raises(ValidationFailedError, match="is the judge's own model"):
        _draw(host, run, UNIT_DIM, reviewer=UNIT_JUDGE)
    assert _draw(host, run, UNIT_DIM, reviewer="another/model").reviewer == "another/model"


async def test_a_read_naming_no_criterion_asks_those_of_whole_outputs_as_before_and_carries_no_unit() -> None:
    host, run = await _judged(*[[_case(n)] for n in range(3)])

    read = _read(host, _draw(host, run).read_id)

    assert [dim.name for dim in read.criteria] == [CELL_DIM]
    stored = read.to_dict()
    assert all("unit" not in output for item in stored["items"] for output in item["outputs"])
    assert {item.outputs[0].evidence.case_material for item in read.items} == {CASE_EVIDENCE.case_material}


async def test_a_run_judged_on_units_alone_is_read_on_them_where_no_criterion_is_named() -> None:
    host = _host()
    run = await stored_unit_run(host, ferry_template(), [[_case(0)]])

    read = _read(host, _draw(host, run).read_id)

    assert [dim.name for dim in read.criteria] == [UNIT_DIM] and read.items[0].outputs[0].unit is not None
