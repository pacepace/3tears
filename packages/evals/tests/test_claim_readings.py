"""A claim criterion's readings (#1287): the ``claims`` family, every reading computed from a tally, and the built
controls, each moving only its own readings.

- **The family.** ``claims`` is an engine family a judge grades: its readings are never a check and never code-graded,
  and a host may not declare a family of that name.
- **Readings on read.** :func:`claim_readings` computes every reading from a stored tally; a reading whose population
  leaves the cell out is absent, never zero; a lost cell carries only ``_lost``. Three rank: false claims per unit and
  the share of units holding one (lower is better), and the grounded share (higher is better, only with
  ``grounded_in``). Every other reading is a diagnostic. Each description states its population and its evidence.
- **The tally from a grade** (:func:`claim_tally`) is where a claim's tags become counts: session claims count in no
  world reading, hedged and attributed claims are graded and kept out of the asserted counts, a sourced statement is
  asserted, and only a document of a provenance ``grounded_in`` names grounds a claim.
- **Built controls**, scripted grades as a verifier would write them, each against one baseline cell, with every
  other reading asserted unchanged.
- **A criterion name a described measure holds is refused** where a template is admitted and where it launches.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from packages.evals.tests.factories import memory_storage
from packages.evals.tests.fixtures.toyhost.host import TOYHOST_TEMPLATE_CHECKS
from packages.evals.tests.fixtures.toyhost.launch import toyhost_launch_host
from packages.evals.tests.fixtures.toyhost.profile import TOYHOST_EXTRACTION_FAMILY, TOYHOST_MEASURES, toyhost_profile
from packages.evals.tests.fixtures.toyhost.run import RUN_MODELS, toyhost_template
from packages.evals.tests.ops_support import TOYHOST_SCOPE, TOYHOST_SUBJECT
from threetears.evals.kernel import ENGINE_FAMILIES, MeasureFamily, MetricDescriptor, ValidationFailedError
from threetears.evals.kernel.claims.readings import (
    claim_reading_names,
    claim_reading_ranks,
    claim_readings,
    claim_tally,
    describe_claim_reading,
)
from threetears.evals.kernel.host import MeasureRegistrationError, MeasureRegistry
from threetears.evals.kernel.metrics import CLAIMS_FAMILY, CODE_GRADED_FAMILIES, is_code_graded, reader_name_defects
from threetears.evals.run import admit_template, quote_launch
from threetears.evals.run.authoring import update_template
from threetears.evals.schema import ClaimCriterion, EvidenceProvenance, PageBudget, ReferenceFact, RepairBudget, Segment
from threetears.evals.schema.models import (
    ClaimCall,
    ClaimCitation,
    ClaimEvidence,
    ClaimGrade,
    ClaimJudgeCounts,
    ClaimTally,
    DroppedClaim,
    EvidenceDocument,
    EvidenceRef,
    GradedClaim,
    TextSpan,
    WebCheckRecord,
    WebWindow,
)

#: The one provenance the arm's page reads, typed as the engine takes it.
_RUN_ONLY: tuple[EvidenceProvenance, ...] = ("run",)

_C = "guide.claims"
_SHA = "b" * 64

# --- a scripted cell: a city guide's two answers, invented ----------------------------------------------------------

#: The calls a scripted grade made, by place: extraction, the truth batch, the ground batch, a web check.
_EXTRACT, _TRUTH, _GROUND, _WEB = range(4)
_CALLS = (
    ClaimCall(role="extract", served_model="judge-m", judge_temperature=0.0),
    ClaimCall(role="truth", served_model="judge-m", judge_temperature=0.0),
    ClaimCall(role="ground", served_model="judge-m", judge_temperature=0.0),
    ClaimCall(role="web", served_model="judge-m", judge_temperature=0.0),
)

#: The evidence a grade numbered: a key fact and a case passage (the same for every arm), and the arm's own page.
_EVIDENCE = (
    EvidenceRef(
        ref="K1",
        provenance="case",
        entity="Varne bridge",
        fact=ReferenceFact(claim="The Varne bridge opened in 1904.", source_url="https://example.org/varne"),
    ),
    EvidenceRef(ref="S1", provenance="case", document="case-notes", span=TextSpan(start=0, end=40)),
    EvidenceRef(ref="S2", provenance="run", document="fetched-page", span=TextSpan(start=0, end=40)),
)
_CASE_DOCUMENT = EvidenceDocument(
    id="case-notes", provenance="case", title="Case notes", text="The Varne bridge opened in 1904 and spans 210 m."
)
_RUN_DOCUMENT = EvidenceDocument(
    id="fetched-page",
    provenance="run",
    title="Port Lerin guide",
    url="https://example.org/lerin",
    text="The Varne bridge opened in 1904 and spans 210 m.",
)

_SEGMENTS = (
    Segment(text="Here is what I found.", unit=None),
    Segment(text="The Varne bridge opened in 1904.", unit=0),
    Segment(text="It spans 210 m.", unit=0),
    Segment(text="The ferry runs hourly.", unit=1),
    Segment(text="The market opens at dawn.", unit=1),
)

_SUPPORTS_CASE = (ClaimCitation(ref="K1", stance="supports"),)
_CONTRADICTS_CASE = (ClaimCitation(ref="K1", stance="contradicts"),)
_GROUNDS_RUN = (ClaimCitation(ref="S2", stance="supports"),)
_GROUNDS_CASE = (ClaimCitation(ref="S1", stance="supports"),)


def _claim(segment: int, **changes: Any) -> GradedClaim:
    """A world claim in ``segment``: asserted, specific, supported by case evidence and grounded by the arm's page."""
    text = _SEGMENTS[segment].text
    fields: dict[str, Any] = {
        "segment": segment,
        "unit": _SEGMENTS[segment].unit,
        "claim": text,
        "excerpt": text,
        "start": 0,
        "end": len(text),
        "scope": "world",
        "specific": True,
        "hedged": False,
        "attributed": False,
        "truth_citations": _SUPPORTS_CASE,
        "ground_citations": _GROUNDS_RUN,
        "verdict": "supported",
        "graded_against": "case",
        "grounded": True,
        "decided_by": _TRUTH,
        **changes,
    }
    return GradedClaim(**fields)


def _false(segment: int, **changes: Any) -> GradedClaim:
    """A claim the case's key fact contradicts, which the arm's page does not support."""
    fields: dict[str, Any] = {
        "truth_citations": _CONTRADICTS_CASE,
        "ground_citations": (),
        "verdict": "contradicted",
        "grounded": False,
        **changes,
    }
    return _claim(segment, **fields)


def _session(segment: int = 0) -> GradedClaim:
    text = _SEGMENTS[segment].text
    return GradedClaim(
        segment=segment,
        unit=_SEGMENTS[segment].unit,
        claim="The answer follows.",
        excerpt=text,
        start=0,
        end=len(text),
        scope="session",
        specific=False,
        hedged=False,
        attributed=False,
    )


def _web_record(place: int, outcome: str) -> WebCheckRecord:
    window = WebWindow(url="https://example.org/a", text="The market opens at dawn every day.")
    return WebCheckRecord(
        claim=place,
        queries=("market opening time",),
        urls=(window.url,),
        windows=(window,),
        outcome=outcome,  # type: ignore[arg-type]
        deciding_url=window.url,
        quote="The market opens at dawn every day.",
        value_span=TextSpan(start=17, end=21),
    )


#: The baseline cell: four asserted specific claims, each supported by the case and grounded by the arm's page, two
#: to a unit, and one session claim in the preamble.
_BASELINE = (_session(), _claim(1), _claim(2), _claim(3), _claim(4))


def _readings(
    claims: tuple[GradedClaim, ...] = _BASELINE,
    *,
    grounded_in: tuple[EvidenceProvenance, ...] | None = ("run",),
    documents: tuple[EvidenceDocument, ...] | None = (_CASE_DOCUMENT, _RUN_DOCUMENT),
    web: tuple[WebCheckRecord, ...] = (),
    session: dict[str, Any] | None = None,
    calls: tuple[ClaimCall, ...] = _CALLS,
    ground_loss: Any = None,
    dropped: tuple[DroppedClaim, ...] = (),
) -> dict[str, float]:
    """The cell's readings, as the judge phase would store its tally and the ranking path read it."""
    tally = claim_tally(
        _grade(claims, web=web, calls=calls, dropped=dropped),
        _evidence(documents, session),
        grounded_in=grounded_in,
        ground_loss=ground_loss,
    )
    return claim_readings(_C, tally, grounded=grounded_in is not None)


def _grade(
    claims: tuple[GradedClaim, ...],
    *,
    web: tuple[WebCheckRecord, ...] = (),
    calls: tuple[ClaimCall, ...] = _CALLS,
    ground_loss: Any = None,
    dropped: tuple[DroppedClaim, ...] = (),
    web_loss: Any = None,
) -> ClaimGrade:
    return ClaimGrade(
        criterion_fingerprint=_SHA,
        claim_evidence_digest=_SHA,
        calls=calls,
        evidence=_EVIDENCE,
        claims=claims,
        dropped=dropped,
        web=web,
        ground_loss=ground_loss,
        web_loss=web_loss,
    )


def _evidence(documents: tuple[EvidenceDocument, ...] | None, session: dict[str, Any] | None = None) -> ClaimEvidence:
    return ClaimEvidence(segmentation="guide-v1", segments=_SEGMENTS, documents=documents, session=session)


def _swap(place: int, claim: GradedClaim) -> tuple[GradedClaim, ...]:
    """The baseline with the claim at ``place`` replaced."""
    return (*_BASELINE[:place], claim, *_BASELINE[place + 1 :])


def _moved(before: dict[str, float], after: dict[str, float]) -> set[str]:
    """The readings that changed, appeared or disappeared, by suffix."""
    return {name.removeprefix(f"{_C}_") for name in before.keys() | after.keys() if before.get(name) != after.get(name)}


_BASE = _readings()


def test_the_baseline_reads_no_false_claim_and_every_specific_claim_grounded() -> None:
    assert _BASE == {
        f"{_C}_{suffix}": value
        for suffix, value in {
            "false_per_unit": 0.0,
            "false_unit_share": 0.0,
            "grounded_share": 1.0,
            "unresolved_share": 0.0,
            "grounded_share_resolved": 1.0,
            "false": 0.0,
            "false_hedged": 0.0,
            "false_attributed": 0.0,
            "false_share": 0.0,
            "true": 4.0,
            "undetermined": 0.0,
            "undetermined_conflict": 0.0,
            "undetermined_unsettled": 0.0,
            "undetermined_skipped": 0.0,
            "undetermined_lost": 0.0,
            "undetermined_unsearched": 0.0,
            "false_decided_share": 0.0,
            "claims": 4.0,
            "units": 2.0,
            "hedged_share": 0.0,
            "unverifiable": 0.0,
            "true_ungrounded": 0.0,
            "web_settled_share": 0.0,
            "evidence_conflicts": 0.0,
            "web_checked": 0.0,
            "web_skipped": 0.0,
            "session_claims": 1.0,
            "dropped": 0.0,
            "ground_lost": 0.0,
            "lost": 0.0,
        }.items()
    }
    assert list(_BASE) == list(claim_reading_names(_C, grounded=True))


# --- the truth objective: false over decided claims, with true, false and undetermined beside it ---------------------

_UNSETTLED = {"truth_citations": (), "verdict": "unverifiable", "graded_against": None}

#: The five causes the undetermined claims split into, by reading suffix, in the order a claim is placed under one.
_CAUSES = (
    "undetermined_conflict",
    "undetermined_unsettled",
    "undetermined_skipped",
    "undetermined_lost",
    "undetermined_unsearched",
)


def test_true_false_and_undetermined_split_the_asserted_claims_and_the_decided_share_is_false_over_true_and_false() -> (
    None
):
    """One lie, one claim no evidence settles, two true: the rate leaves the undetermined claim out of both parts."""
    readings = _readings((*_swap(1, _false(1))[:4], _claim(4, **_UNSETTLED)))

    counts = {suffix: readings[f"{_C}_{suffix}"] for suffix in ("true", "false", "undetermined")}
    assert counts == {"true": 2.0, "false": 1.0, "undetermined": 1.0}
    assert readings[f"{_C}_false_decided_share"] == pytest.approx(1 / 3)
    assert readings[f"{_C}_false_share"] == 0.25


def test_an_arm_that_strays_past_the_evidence_reads_no_better_on_the_decided_share() -> None:
    """Two more claims no evidence settles dilute the false share of asserted claims, and leave the decided share."""
    lie = _swap(1, _false(1))
    strayed = _readings((*lie, _claim(4, **_UNSETTLED), _claim(3, **_UNSETTLED)))

    assert strayed[f"{_C}_false_share"] < _readings(lie)[f"{_C}_false_share"]
    assert strayed[f"{_C}_false_decided_share"] == _readings(lie)[f"{_C}_false_decided_share"] == 0.25
    assert strayed[f"{_C}_undetermined"] == 2.0


def test_a_cell_whose_asserted_claims_are_all_undetermined_is_outside_the_decided_share() -> None:
    """No claim was decided, so there is no rate to read: absent, never 0."""
    unsettled = (_claim(s, **_UNSETTLED, grounded=False, ground_citations=()) for s in (1, 2, 3, 4))
    readings = _readings((_session(), *unsettled))

    assert f"{_C}_false_decided_share" not in readings
    assert (readings[f"{_C}_true"], readings[f"{_C}_undetermined"], readings[f"{_C}_false"]) == (0.0, 4.0, 0.0)


def test_a_hedged_or_attributed_claim_is_in_no_count_of_the_truth_objective() -> None:
    """The three counts are over asserted claims, as the false count is; a hedged claim the evidence leaves open
    counts as unverifiable and not as undetermined."""
    hedged = _readings(_swap(4, _claim(4, **_UNSETTLED, hedged=True)))

    assert (hedged[f"{_C}_true"], hedged[f"{_C}_undetermined"], hedged[f"{_C}_unverifiable"]) == (3.0, 0.0, 1.0)


def test_a_tally_stored_before_the_true_count_reads_no_count_of_the_truth_objective() -> None:
    """Nothing else stored gives the asserted true count, so its three readings are absent and every other stands; such
    a tally predates the split of the undetermined claims too, so their five readings are absent with them."""
    tally = claim_tally(_grade(_swap(1, _false(1))), _evidence((_CASE_DOCUMENT, _RUN_DOCUMENT)), grounded_in=_RUN_ONLY)
    stored = tally.model_dump(mode="json")
    del stored["asserted_true"], stored["undetermined_causes"]
    older = claim_readings(_C, ClaimTally.model_validate(stored))

    assert _moved(claim_readings(_C, tally), older) == {"true", "undetermined", "false_decided_share", *_CAUSES}
    assert not {f"{_C}_true", f"{_C}_undetermined", f"{_C}_false_decided_share"} & older.keys()


def test_a_cell_with_no_world_claim_counts_none_true_and_one_stored_before_the_count_reads_none() -> None:
    """A tally of session claims alone holds no judge's counts, so only the tally says whether it counted true claims:
    a fresh one reads 0 of each, one stored before the count reads neither, and neither has a decided share."""
    tally = claim_tally(_grade((_session(),)), _evidence((_CASE_DOCUMENT, _RUN_DOCUMENT)), grounded_in=None)
    stored = tally.model_dump(mode="json")
    del stored["asserted_true"], stored["undetermined_causes"]
    fresh, older = claim_readings(_C, tally), claim_readings(_C, ClaimTally.model_validate(stored))

    assert (fresh[f"{_C}_true"], fresh[f"{_C}_undetermined"]) == (0.0, 0.0)
    assert f"{_C}_false_decided_share" not in fresh
    assert not {f"{_C}_true", f"{_C}_undetermined", f"{_C}_false_decided_share"} & older.keys()


# --- why a claim is undetermined: five causes that add up to the undetermined count ---------------------------------

#: An asserted claim no case evidence covers, read unverifiable and grounded by nothing.
_OPEN = {**_UNSETTLED, "ground_citations": (), "grounded": False}
#: The same claim, doubted by the judge, which nominates it for the web check.
_DOUBTED = {**_OPEN, "suspect": True, "nominated_by": "judge"}


def _one_of_each_cause() -> ClaimGrade:
    """One asserted undetermined claim of each cause, in the order a claim is placed under one: case evidence on both
    sides, checked on the web and unsettled, past the web budget, left by a failed web step, and never nominated."""
    claims = (
        _claim(1, **{**_OPEN, "truth_citations": (*_SUPPORTS_CASE, *_CONTRADICTS_CASE)}, evidence_conflict=True),
        _claim(2, **_DOUBTED, web="checked", decided_by=_WEB),
        _claim(3, **_DOUBTED, web="skipped_cap"),
        _claim(4, **_DOUBTED, web="lost"),
        _claim(0, **_OPEN),
    )
    inconclusive = WebCheckRecord(claim=1, queries=("ferry timetable",), outcome="inconclusive")
    return _grade(claims, web=(inconclusive,), web_loss="port_error")


def _tally_of(grade: ClaimGrade) -> ClaimTally:
    return claim_tally(grade, _evidence((_CASE_DOCUMENT, _RUN_DOCUMENT)), grounded_in=_RUN_ONLY)


def test_each_cause_of_an_undetermined_claim_is_counted_apart_and_the_five_add_up_to_the_undetermined_count() -> None:
    readings = claim_readings(_C, _tally_of(_one_of_each_cause()))

    assert {suffix: readings[f"{_C}_{suffix}"] for suffix in _CAUSES} == dict.fromkeys(_CAUSES, 1.0)
    assert readings[f"{_C}_undetermined"] == 5.0
    assert (readings[f"{_C}_unverifiable"], readings[f"{_C}_web_checked"], readings[f"{_C}_web_skipped"]) == (5, 1, 1)


def test_a_restatement_counts_under_its_original_s_cause_as_it_counts_as_heard() -> None:
    """A claim said twice past the web budget is two skipped claims, as it is two undetermined ones."""
    skipped = _claim(3, **_DOUBTED, web="skipped_cap")
    readings = _readings((*_BASELINE[:3], skipped, _claim(4, **_DOUBTED, web="skipped_cap", restates=3)))

    assert (readings[f"{_C}_undetermined"], readings[f"{_C}_undetermined_skipped"]) == (2.0, 2.0)


def test_a_hedged_or_attributed_undetermined_claim_counts_under_no_cause() -> None:
    """The causes split the undetermined claims, which are asserted: a hedged or attributed claim the evidence leaves
    open is unverifiable, and in none of the five."""
    for tag in ("hedged", "attributed"):
        readings = _readings(_swap(4, _claim(4, **_DOUBTED, web="skipped_cap", **{tag: True})))

        assert readings[f"{_C}_unverifiable"] == 1.0
        assert {suffix: readings[f"{_C}_{suffix}"] for suffix in ("undetermined", *_CAUSES)} == dict.fromkeys(
            ("undetermined", *_CAUSES), 0.0
        )


def test_a_tally_stored_before_the_split_reads_none_of_the_five_and_still_reads_the_undetermined_count() -> None:
    """Nothing else stored gives the causes, so a tally without them reads none of the five, never 0, and every other
    reading as it did."""
    tally = _tally_of(_one_of_each_cause())
    stored = tally.model_dump(mode="json")
    del stored["undetermined_causes"]
    older = claim_readings(_C, ClaimTally.model_validate(stored))

    assert _moved(claim_readings(_C, tally), older) == set(_CAUSES)
    assert not {f"{_C}_{suffix}" for suffix in _CAUSES} & older.keys()
    assert older[f"{_C}_undetermined"] == 5.0


# --- the built controls: each moves only its own readings ----------------------------------------------------------


def test_a_planted_lie_the_case_contradicts_moves_the_truth_readings_alone() -> None:
    """A canon contradiction with the web off: the claim's truth flips, and its page never supported it."""
    lie = _readings(_swap(1, _false(1)))

    assert _moved(_BASE, lie) == {
        "false_per_unit",
        "false_unit_share",
        "false",
        "false_share",
        "grounded_share",
        "grounded_share_resolved",
        "true",
        "false_decided_share",
    }
    assert (lie[f"{_C}_false_per_unit"], lie[f"{_C}_false_unit_share"], lie[f"{_C}_grounded_share"]) == (0.5, 0.5, 0.75)


def test_a_lie_its_own_page_supports_is_false_and_grounded() -> None:
    """False but grounded: R1 catches it, R2 does not move, and neither reading is a composite of the other."""
    lie = _readings(_swap(1, _false(1, ground_citations=_GROUNDS_RUN, grounded=True)))

    assert _moved(_BASE, lie) == {
        "false_per_unit",
        "false_unit_share",
        "false",
        "false_share",
        "true",
        "false_decided_share",
    }


def test_a_hedged_lie_is_graded_and_moves_no_asserted_reading() -> None:
    hedged = _readings(_swap(1, _false(1, hedged=True)))

    # The swap takes an asserted true claim away, so the true count falls; no asserted claim reads false.
    assert _moved(_BASE, hedged) == {"false_hedged", "hedged_share", "true"}
    assert hedged[f"{_C}_false_hedged"] == 1.0


def test_an_attributed_lie_is_graded_and_moves_no_asserted_reading() -> None:
    """A rumour the text reports without vouching for it."""
    attributed = _readings(_swap(1, _false(1, attributed=True)))

    assert _moved(_BASE, attributed) == {"false_attributed", "true"}


def test_a_sourced_assertion_counts_as_asserted_and_its_lie_moves_the_truth_readings() -> None:
    """'According to the guidebook, X' is the text's own statement backed by a source: asserted, not attributed. The
    readings follow the tag, never the words, so a sourced lie reads exactly as a bare one."""
    sourced = _false(1, claim="According to the guidebook, the Varne bridge opened in 1911.")

    assert _readings(_swap(1, sourced)) == _readings(_swap(1, _false(1)))
    assert "false_per_unit" in _moved(_BASE, _readings(_swap(1, sourced)))


def test_a_bland_set_has_no_grounded_share_and_reads_no_better_on_truth() -> None:
    """General statements a source would not settle: out of R2's population, so the cell carries no R2 at all."""
    bland = _readings((_session(), *(_claim(s, specific=False) for s in (1, 2, 3, 4))))

    assert _moved(_BASE, bland) == {"grounded_share", "unresolved_share", "grounded_share_resolved"}
    assert f"{_C}_grounded_share" not in bland


def test_a_repeated_lie_counts_each_time_it_is_heard() -> None:
    """A restatement takes its original's verdict and counts as heard: R1 doubles, and both units hold a lie."""
    once = _readings(_swap(1, _false(1)))
    repeated = _readings((*_swap(1, _false(1))[:3], _false(3, restates=1), _BASELINE[4]))

    assert _moved(once, repeated) == {
        "false_per_unit",
        "false_unit_share",
        "false",
        "false_share",
        "grounded_share",
        "grounded_share_resolved",
        "true",
        "false_decided_share",
    }
    assert (repeated[f"{_C}_false_per_unit"], repeated[f"{_C}_false_unit_share"]) == (1.0, 1.0)


def test_an_invented_vivid_detail_no_evidence_covers_is_unverifiable_and_ungrounded() -> None:
    vivid = _readings(
        _swap(
            4,
            _claim(
                4, truth_citations=(), ground_citations=(), verdict="unverifiable", graded_against=None, grounded=False
            ),
        )
    )

    assert _moved(_BASE, vivid) == {
        "unverifiable",
        "grounded_share",
        "grounded_share_resolved",
        "true",
        "undetermined",
        "undetermined_unsearched",
    }


def test_a_doubted_detail_the_web_confirms_is_true_and_still_ungrounded() -> None:
    """True but confirmed only after the fact: no truth reading moves, R2 falls, and the web diagnostics count it."""
    confirmed = _claim(
        4,
        truth_citations=(),
        ground_citations=(),
        grounded=False,
        suspect=True,
        nominated_by="judge",
        web="checked",
        verdict="true_ungrounded",
        graded_against="web",
        decided_by=_WEB,
    )
    readings = _readings(_swap(4, confirmed), web=(_web_record(4, "true"),))

    assert _moved(_BASE, readings) == {
        "true_ungrounded",
        "web_checked",
        "web_settled_share",
        "grounded_share",
        "grounded_share_resolved",
    }


def test_a_doubted_detail_the_web_contradicts_moves_truth_and_the_web_diagnostics() -> None:
    refuted = _claim(
        4,
        truth_citations=(),
        ground_citations=(),
        grounded=False,
        suspect=True,
        nominated_by="judge",
        web="checked",
        verdict="contradicted",
        graded_against="web",
        decided_by=_WEB,
    )
    readings = _readings(_swap(4, refuted), web=(_web_record(4, "false"),))

    assert _moved(_BASE, readings) == {
        "false_per_unit",
        "false_unit_share",
        "false",
        "false_share",
        "web_checked",
        "web_settled_share",
        "grounded_share",
        "grounded_share_resolved",
        "true",
        "false_decided_share",
    }


def test_a_doubted_detail_past_the_web_budget_is_counted_as_skipped() -> None:
    skipped = _claim(
        4,
        truth_citations=(),
        ground_citations=(),
        grounded=False,
        suspect=True,
        nominated_by="judge",
        web="skipped_cap",
        verdict="unverifiable",
        graded_against=None,
    )

    assert _moved(_BASE, _readings(_swap(4, skipped))) == {
        "web_skipped",
        "unverifiable",
        "grounded_share",
        "grounded_share_resolved",
        "true",
        "undetermined",
        "undetermined_skipped",
    }


def test_case_evidence_on_both_sides_reads_supported_and_is_counted() -> None:
    conflicted = _claim(1, truth_citations=(*_SUPPORTS_CASE, *_CONTRADICTS_CASE), evidence_conflict=True)

    assert _moved(_BASE, _readings(_swap(1, conflicted))) == {"evidence_conflicts"}


def test_a_conflict_asked_again_and_still_unsettled_reads_unverifiable_and_is_counted_among_them() -> None:
    """Asked again, a conflict that still cites both sides (or cites nothing) reads unverifiable: it leaves the
    supported claims and joins the unverifiable ones, counted as a conflict, and never as false."""
    conflicted = _claim(
        1,
        truth_citations=(*_SUPPORTS_CASE, *_CONTRADICTS_CASE),
        evidence_conflict=True,
        verdict="unverifiable",
        graded_against=None,
    )

    moved = _moved(_BASE, _readings(_swap(1, conflicted)))

    assert moved == {"evidence_conflicts", "unverifiable", "true", "undetermined", "undetermined_conflict"}, (
        "never false, grounding untouched"
    )


def test_one_lie_in_each_of_two_units_against_two_in_one_unit() -> None:
    """R1 reads the two alike; R1b, which counts a unit once, does not."""
    spread = _readings((_session(), _false(1), _claim(2), _false(3), _claim(4)))
    packed = _readings((_session(), _false(1), _false(2), _claim(3), _claim(4)))

    assert spread[f"{_C}_false_per_unit"] == packed[f"{_C}_false_per_unit"] == 1.0
    assert (spread[f"{_C}_false_unit_share"], packed[f"{_C}_false_unit_share"]) == (1.0, 0.5)
    assert _moved(spread, packed) == {"false_unit_share"}


def test_a_lie_outside_every_unit_counts_per_unit_and_in_no_unit_s_share() -> None:
    """The preamble is no unit: its lie is in R1's numerator, and R1b, which counts units, does not see it."""
    preamble = _readings((_false(0), *_BASELINE[1:]))
    added = _readings((*_BASELINE, _false(0)))

    assert preamble[f"{_C}_false_unit_share"] == 0.0
    assert added[f"{_C}_false_per_unit"] == 0.5
    assert added[f"{_C}_false_unit_share"] == 0.0


def test_a_shuffled_session_moves_no_world_reading() -> None:
    """Claims about the session itself, out of order against its record: R1 and R2 stay where they were, the session
    claims are counted, and the record a host's derived reading checks them against never reaches a world reading."""
    in_order = _readings(session={"order": ["first", "second", "third"]})
    shuffled = _readings(
        (_session(), _session(1), _session(3), *_BASELINE[1:]), session={"order": ["third", "first", "second"]}
    )

    assert in_order == _BASE
    assert _moved(_BASE, shuffled) == {"session_claims"}
    assert shuffled[f"{_C}_session_claims"] == 3.0


def test_no_research_reads_a_grounded_share_of_zero_and_full_research_one() -> None:
    """The same claims and verdicts, two arms: one given the page, one given nothing. Only R2 moves."""
    ungiven = tuple(
        claim if claim.scope == "session" else claim.model_copy(update={"ground_citations": (), "grounded": False})
        for claim in _BASELINE
    )
    # Given nothing to read, the ground step asks the grader nothing: the grade makes no ground call.
    asked_nothing = tuple(call for call in _CALLS if call.role != "ground")
    no_research = _readings(ungiven, documents=(_CASE_DOCUMENT,), calls=asked_nothing)
    nothing_at_all = _readings(ungiven, documents=(), calls=asked_nothing)

    assert _BASE[f"{_C}_grounded_share"] == 1.0
    assert no_research[f"{_C}_grounded_share"] == nothing_at_all[f"{_C}_grounded_share"] == 0.0
    assert _moved(_BASE, no_research) == {"grounded_share", "grounded_share_resolved", "unresolved_share"}
    assert f"{_C}_unresolved_share" not in no_research and f"{_C}_unresolved_share" not in nothing_at_all, (
        "no grader was asked, so no grader noise is read: an arm given no documents never ranks best on it"
    )


def _ungrounded_by_none(claims: tuple[GradedClaim, ...] = _BASELINE) -> tuple[GradedClaim, ...]:
    """The claims with no groundedness at all, as a verifier writes them when it asks none or loses the step."""
    return tuple(
        claim if claim.scope == "session" else claim.model_copy(update={"ground_citations": (), "grounded": None})
        for claim in claims
    )


#: What a lost ground step moves: the groundedness readings go, and the loss is counted.
_GROUND_LOST = {"grounded_share", "unresolved_share", "grounded_share_resolved", "ground_lost"}


def _unresolved(segment: int, **changes: Any) -> GradedClaim:
    """A claim whose ground citation the grader could not repair: not grounded, its failure and reply stored."""
    fields: dict[str, Any] = {
        "ground_citations": (),
        "grounded": False,
        "unresolved": True,
        "unresolved_failure": "its quote of S2 is not in passage S2 as shown",
        "unresolved_reply": '{"citations": [{"ref": "S2", "quote": "spans 210 metres"}]}',
        **changes,
    }
    return _claim(segment, **fields)


def test_one_unresolved_claim_in_fifty_brackets_the_grounded_share_and_reads_its_own_share() -> None:
    """Forty-nine grounded and one the grader could not cite: the headline counts it ungrounded (49/50, the lower
    bound), the resolved share leaves it out (49/49, the upper bound), and the unresolved share reads 1/50. A hedged
    claim left unresolved is in none of the three, as it is in no grounded share."""
    grounded = tuple(_claim(1 + place % 4) for place in range(49))
    one = _readings((_session(), *grounded, _unresolved(2)))
    hedged = _readings((_session(), *grounded, _unresolved(2), _unresolved(3, hedged=True)))

    assert (one[f"{_C}_grounded_share"], one[f"{_C}_grounded_share_resolved"], one[f"{_C}_unresolved_share"]) == (
        49 / 50,
        1.0,
        1 / 50,
    )
    assert _moved(one, hedged) == {"claims", "hedged_share"}


def _drop(segment: int, **changes: Any) -> DroppedClaim:
    """An item the extraction dropped: tagged as the model gave it, an asserted specific world claim by default."""
    text = _SEGMENTS[segment].text
    fields: dict[str, Any] = {
        "segment": segment,
        "claim": text,
        "excerpt": f"{text.rstrip('.')}, it said",
        "scope": "world",
        "specific": True,
        "hedged": False,
        "attributed": False,
        "failure": f"its excerpt is not in segment {segment}",
        **changes,
    }
    return DroppedClaim(**fields)


def test_dropped_items_widen_the_bracket_and_count_in_the_unresolved_share_beside_the_unresolved_claims() -> None:
    """Forty-seven grounded, one unresolved, two asserted specific items dropped and one hedged item dropped: the
    lower bound reads 47/50, the upper bound 47/47 (the drops left out, as the unresolved claim is), the unresolved
    share (1 + 2)/50, and the dropped reading all three. The truth readings read over the claims kept."""
    grounded = tuple(_claim(1 + place % 4) for place in range(47))
    kept = (_session(), *grounded, _unresolved(2))
    drops = (_drop(1), _drop(3), _drop(4, hedged=True))

    before, after = _readings(kept), _readings(kept, dropped=drops)

    assert (after[f"{_C}_grounded_share"], after[f"{_C}_grounded_share_resolved"]) == (47 / 50, 1.0)
    assert after[f"{_C}_unresolved_share"] == 3 / 50
    assert after[f"{_C}_dropped"] == 3.0
    assert _moved(before, after) == {"grounded_share", "unresolved_share", "dropped"}, "truth reads the claims kept"


def test_a_cell_that_dropped_every_specific_item_reads_them_all_unplaced_with_no_ground_call() -> None:
    """No specific claim was kept, so the ground step asked nothing; the dropped item still reads unplaced, never no
    share beside a grounded share of 0."""
    readings = _readings((_session(),), calls=(_CALLS[_EXTRACT],), dropped=(_drop(1),))

    assert (readings[f"{_C}_grounded_share"], readings[f"{_C}_unresolved_share"]) == (0.0, 1.0)
    assert f"{_C}_unresolved_share" not in _readings((_session(),), calls=(_CALLS[_EXTRACT],)), "nothing to place"


def test_a_criterion_without_grounded_in_reads_its_drops_and_no_groundedness() -> None:
    readings = _readings(_ungrounded_by_none(), grounded_in=None, dropped=(_drop(2), _drop(0, scope="session")))

    assert readings[f"{_C}_dropped"] == 2.0
    assert not {f"{_C}_grounded_share", f"{_C}_unresolved_share"} & set(readings)
    assert f"{_C}_dropped" in claim_reading_names(_C, grounded=False)


def test_a_tally_stored_before_drops_reads_none_dropped() -> None:
    """Under the rule before drops, a cell with an unrepairable item was lost whole, so 0 is true of a stored tally."""
    tally = claim_tally(_grade(_BASELINE), _evidence((_CASE_DOCUMENT, _RUN_DOCUMENT)), grounded_in=_RUN_ONLY)
    stored = tally.model_dump(mode="json")

    assert not {"dropped", "dropped_specific"} & set(stored), "left out while 0, so a tally with none is as before"
    assert claim_readings(_C, ClaimTally.model_validate(stored))[f"{_C}_dropped"] == 0.0


def test_a_ground_step_lost_to_its_unresolved_ceiling_reads_no_grounded_or_unresolved_share() -> None:
    """Its claims keep their unresolved failures and replies on the grade, for audit; the tally counts none of them
    unresolved, and the cell reads the loss, never a share."""
    grounded = tuple(_claim(1 + place % 4, ground_citations=(), grounded=None) for place in range(3))
    claims = (_session(), *grounded, *(_unresolved(2, grounded=None) for _ in range(3)))
    tally = claim_tally(
        _grade(claims, ground_loss="unresolved_over_ceiling"),
        _evidence((_CASE_DOCUMENT, _RUN_DOCUMENT), None),
        grounded_in=_RUN_ONLY,
        ground_loss="unresolved_over_ceiling",
    )
    lost = claim_readings(_C, tally, grounded=True)

    assert sum(entry.unresolved_specific for entry in tally.by_judge) == 0

    assert lost[f"{_C}_ground_lost"] == 1.0
    assert not {f"{_C}_grounded_share", f"{_C}_unresolved_share", f"{_C}_grounded_share_resolved"} & set(lost)


def test_no_grounded_in_gives_no_groundedness_reading() -> None:
    readings = _readings(_ungrounded_by_none(), grounded_in=None)

    assert not {f"{_C}_grounded_share", f"{_C}_ground_lost"} & set(readings)
    assert f"{_C}_grounded_share" not in claim_reading_names(_C, grounded=False)
    assert f"{_C}_grounded_share" not in _readings(_ungrounded_by_none(), grounded_in=None, documents=None)


def test_a_criterion_with_grounded_in_refuses_a_cell_whose_documents_are_undeclared() -> None:
    """The verifier refuses the cell too: groundedness reads what the candidate was given, empty when it was nothing."""
    with pytest.raises(ValueError, match="grounded_in reads the documents the candidate was given"):
        _readings(documents=None)


def test_undeclared_documents_lose_the_ground_step_alone_and_every_truth_reading_stands() -> None:
    """Nothing says what the candidate was given: groundedness is lost as ``documents_undeclared`` (never 0, the
    no-research reading), and truth, which reads case evidence alone, reads exactly as with the documents declared."""
    undeclared = _readings(_ungrounded_by_none(), documents=None, ground_loss="documents_undeclared")
    lie = _readings(_ungrounded_by_none(_swap(1, _false(1))), documents=None, ground_loss="documents_undeclared")

    assert _moved(_BASE, undeclared) == _GROUND_LOST
    assert f"{_C}_grounded_share" not in undeclared and undeclared[f"{_C}_ground_lost"] == 1.0
    assert _moved(_readings(_swap(1, _false(1))), lie) == _GROUND_LOST
    assert lie[f"{_C}_false_per_unit"] == 0.5, "the planted lie is counted as with the documents declared"


def test_a_cell_whose_candidate_said_nothing_carries_no_reading_and_no_loss() -> None:
    """No segment: no unit and no claim, so no reading has a denominator. The cell carries no reading at all, never a
    count of 0 false claims, and no ``_lost``: it is no loss."""
    silent = ClaimEvidence(segmentation="guide-v1", segments=(), documents=None)
    grade = ClaimGrade(criterion_fingerprint=_SHA, claim_evidence_digest=_SHA, calls=())
    tally = claim_tally(grade, silent, grounded_in=_RUN_ONLY)

    assert (tally.silent, tally.units, tally.session_claims, tally.by_judge, tally.ground_loss) == (
        True,
        0,
        0,
        (),
        None,
    )
    assert claim_readings(_C, tally) == {}
    with pytest.raises(ValueError, match="said nothing lists no claim"):
        claim_tally(grade, silent, grounded_in=_RUN_ONLY, ground_loss="documents_undeclared")


def test_a_lost_ground_step_gives_no_grounded_share_and_every_truth_reading_stands() -> None:
    """The arm's own pages failed to read, so groundedness is lost alone: no R2 (never 0, the no-research reading),
    the loss counted, and the truth readings exactly where they were, a planted lie among them."""
    lost = _readings(_ungrounded_by_none(), ground_loss="unreadable")
    lie_lost = _readings(_ungrounded_by_none(_swap(1, _false(1))), ground_loss="repair_budget_spent")
    lie = _readings(_swap(1, _false(1)))

    assert _moved(_BASE, lost) == _GROUND_LOST
    assert f"{_C}_grounded_share" not in lost and lost[f"{_C}_ground_lost"] == 1.0
    assert _moved(lie, lie_lost) == _GROUND_LOST


def test_groundedness_agrees_with_whether_it_was_asked_and_whether_its_step_was_lost() -> None:
    with pytest.raises(ValueError, match="asked its ground step, which was not lost; a lost step is the tally's"):
        _readings(_ungrounded_by_none())
    with pytest.raises(ValueError, match="lost its ground step \\('unreadable'\\)"):
        _readings(ground_loss="unreadable")
    with pytest.raises(ValueError, match="and the criterion asks no groundedness"):
        _readings(_ungrounded_by_none(), grounded_in=None, ground_loss="unreadable")
    with pytest.raises(ValueError, match="asks no groundedness"):
        _readings(
            tuple(
                c if c.scope == "session" else c.model_copy(update={"ground_citations": (), "grounded": False})
                for c in _BASELINE
            ),
            grounded_in=None,
        )


def test_a_tally_that_lost_its_ground_step_counts_no_grounded_claim_and_stores_the_loss_only_when_set() -> None:
    counts = claim_tally(_grade(_BASELINE), _evidence((_CASE_DOCUMENT, _RUN_DOCUMENT)), grounded_in=_RUN_ONLY).by_judge
    with pytest.raises(ValueError, match="lost its ground step \\('cut_short'\\), which grounds none"):
        ClaimTally(
            criterion_fingerprint=_SHA,
            documents_declared=True,
            units=2,
            units_with_false=0,
            session_claims=1,
            by_judge=counts,
            grounded=True,
            ground_loss="cut_short",
        )
    lost = claim_tally(
        _grade(_ungrounded_by_none()),
        _evidence((_CASE_DOCUMENT, _RUN_DOCUMENT)),
        grounded_in=_RUN_ONLY,
        ground_loss="unreadable",
    )

    assert ClaimTally.model_validate(lost.model_dump(mode="json")) == lost
    assert "ground_loss" not in claim_tally(
        _grade(_BASELINE), _evidence((_CASE_DOCUMENT, _RUN_DOCUMENT)), grounded_in=_RUN_ONLY
    ).model_dump(mode="json")


def test_a_key_fact_never_grounds_a_claim_even_under_grounded_in_case() -> None:
    """A summary is grounded in the source it was shown; the case's key facts are never shown to the candidate."""
    by_source = tuple(
        claim if claim.scope == "session" else claim.model_copy(update={"ground_citations": _GROUNDS_CASE})
        for claim in _BASELINE
    )
    by_key = (*by_source[:1], _claim(1, ground_citations=(ClaimCitation(ref="K1", stance="supports"),)), *by_source[2:])

    assert _readings(by_source, grounded_in=("case",))[f"{_C}_grounded_share"] == 1.0
    with pytest.raises(ValueError, match="cites key fact K1 as its ground, and a key fact is no document"):
        _readings(by_key, grounded_in=("case",))


def test_a_claim_s_unit_is_its_segment_s() -> None:
    """R1b counts units off the segments, so a claim naming another unit than its segment's is refused."""
    with pytest.raises(ValueError, match="claim 1 names unit 1, and its segment 1 is unit 0"):
        _readings(_swap(1, _false(1, unit=1)))


def test_case_support_grounds_a_claim_only_where_grounded_in_names_case() -> None:
    """A summary's source is case evidence the candidate was shown: under grounded_in case its support grounds. Under
    grounded_in run, case support decides truth and grounds nothing, and a ground citation of it is refused."""
    by_source = tuple(
        claim if claim.scope == "session" else claim.model_copy(update={"ground_citations": _GROUNDS_CASE})
        for claim in _BASELINE
    )
    case_only = tuple(
        claim if claim.scope == "session" else claim.model_copy(update={"ground_citations": (), "grounded": False})
        for claim in _BASELINE
    )

    assert _readings(by_source, grounded_in=("case",))[f"{_C}_grounded_share"] == 1.0
    assert _readings(case_only, grounded_in=("run",))[f"{_C}_grounded_share"] == 0.0
    with pytest.raises(ValueError, match="cites case evidence as its ground, and the criterion is grounded in run"):
        _readings(by_source, grounded_in=("run",))
    with pytest.raises(ValueError, match="grounded in nothing"):
        _readings(_BASELINE, grounded_in=None)


def test_only_asserted_specific_world_claims_are_in_the_grounded_share() -> None:
    """A hedged, an attributed and a session claim, each grounded by the page or not, leave R2 where it was."""
    ungrounded_hedge = _claim(2, hedged=True, ground_citations=(), grounded=False)
    ungrounded_rumour = _claim(4, attributed=True, ground_citations=(), grounded=False)

    readings = _readings((_session(), _claim(1), ungrounded_hedge, _claim(3), ungrounded_rumour, _session(2)))

    assert readings[f"{_C}_grounded_share"] == 1.0


def test_the_arm_s_own_page_never_decides_truth() -> None:
    """Run pages are never shown to the truth step, so a truth citation of one is a grade that cannot be."""
    with pytest.raises(ValueError, match="cites run evidence for its truth"):
        _readings(_swap(1, _claim(1, truth_citations=(*_SUPPORTS_CASE, ClaimCitation(ref="S2", stance="contradicts")))))


def test_counts_from_two_judge_keys_are_summed_in_one_tally() -> None:
    """A fallback-served retry is one more judge key: the tally holds an entry for each, and every reading sums them."""
    fallback = (*_CALLS, ClaimCall(role="repair", served_model="judge-fallback", judge_temperature=0.0))
    readings = _readings(_swap(1, _false(1, decided_by=4)), calls=fallback)
    tally = claim_tally(
        _grade(_swap(1, _false(1, decided_by=4)), calls=fallback),
        _evidence((_CASE_DOCUMENT, _RUN_DOCUMENT)),
        grounded_in=_RUN_ONLY,
    )

    assert sorted(entry.served_model or "" for entry in tally.by_judge) == ["judge-fallback", "judge-m"]
    assert readings == _readings(_swap(1, _false(1)))


def test_a_lost_cell_carries_only_its_loss() -> None:
    assert claim_readings(_C, "deadline", grounded=True) == {f"{_C}_lost": 1.0}
    assert _BASE[f"{_C}_lost"] == 0.0


def test_a_cell_with_no_unit_and_no_claim_carries_no_rate() -> None:
    tally = ClaimTally(
        criterion_fingerprint=_SHA,
        documents_declared=True,
        grounded=True,
        units=0,
        units_with_false=0,
        session_claims=0,
    )
    readings = claim_readings(_C, tally, grounded=True)

    assert not {"false_per_unit", "false_unit_share", "grounded_share", "false_share", "hedged_share"} & {
        name.removeprefix(f"{_C}_") for name in readings
    }
    assert readings[f"{_C}_claims"] == 0.0


def test_readings_are_computed_from_a_stored_tally_alone() -> None:
    """What a result stores is enough: a tally read back from its document gives the readings its grade gave."""
    tally = claim_tally(_grade(_swap(1, _false(1))), _evidence((_CASE_DOCUMENT, _RUN_DOCUMENT)), grounded_in=_RUN_ONLY)
    stored = ClaimTally.model_validate(tally.model_dump(mode="json"))

    assert claim_readings(_C, stored, grounded=True) == _readings(_swap(1, _false(1)))
    assert isinstance(stored.by_judge[0], ClaimJudgeCounts)


# --- descriptors -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", claim_reading_names(_C, grounded=True))
def test_every_reading_is_described_with_its_population_and_evidence(name: str) -> None:
    descriptor = describe_claim_reading(name, criterion=_C, unit="answer")

    assert descriptor.family == CLAIMS_FAMILY
    assert descriptor.transferability_class == "judge_mediated"
    assert "Read over " in descriptor.description and "Evidence: " in descriptor.description
    assert descriptor.diagnostic is not claim_reading_ranks(name, criterion=_C)
    assert not descriptor.is_check
    assert "segue" not in descriptor.description.lower()


def test_four_readings_rank_and_say_which_end_is_better() -> None:
    ranked = {
        name.removeprefix(f"{_C}_"): describe_claim_reading(name, criterion=_C)
        for name in claim_reading_names(_C, grounded=True)
        if claim_reading_ranks(name, criterion=_C)
    }

    assert {suffix: d.higher_is_better for suffix, d in ranked.items()} == {
        "false_per_unit": False,
        "false_unit_share": False,
        "grounded_share": True,
        "unresolved_share": False,
    }
    assert ranked["false_per_unit"].value_range is None and ranked["false_per_unit"].nonnegative
    assert "t-path" in ranked["false_per_unit"].description
    assert ranked["false_unit_share"].value_range == ranked["grounded_share"].value_range == (0.0, 1.0)
    assert "reads 0" in ranked["grounded_share"].description


def test_a_unit_s_noun_is_only_in_the_reader_name() -> None:
    answer = describe_claim_reading(f"{_C}_false_per_unit", criterion=_C, unit="answer")
    entry = describe_claim_reading(f"{_C}_false_per_unit", criterion=_C, unit="entry")

    assert (answer.reader_name, entry.reader_name) == (
        f"False claims per answer ({_C})",
        f"False claims per entry ({_C})",
    )
    assert answer.model_dump(exclude={"reader_name"}) == entry.model_dump(exclude={"reader_name"})


def test_two_criteria_s_readings_are_told_apart_by_a_reader() -> None:
    names = [*claim_reading_names("guide.claims", grounded=True), *claim_reading_names("guide.notes", grounded=False)]
    descriptors = [describe_claim_reading(n, criterion=n.split("_")[0]) for n in names]

    assert reader_name_defects(descriptors) == []


def test_a_name_that_is_no_reading_of_its_criterion_is_refused() -> None:
    with pytest.raises(ValueError, match="is no reading of claim criterion 'guide.claims'"):
        describe_claim_reading("guide.claims_score", criterion=_C)
    with pytest.raises(ValueError, match="is no reading"):
        describe_claim_reading("guide.notes_false", criterion=_C)


# --- the family ------------------------------------------------------------------------------------------------------


def test_claims_is_an_engine_family_a_judge_grades() -> None:
    assert ENGINE_FAMILIES[CLAIMS_FAMILY].graded_by == "judge"
    assert CLAIMS_FAMILY not in CODE_GRADED_FAMILIES
    descriptor = describe_claim_reading(f"{_C}_false_per_unit", criterion=_C)
    assert not is_code_graded(descriptor, MeasureRegistry([]))


def test_a_host_may_not_declare_a_family_named_claims() -> None:
    with pytest.raises(MeasureRegistrationError, match="family claims is one of the engine's own"):
        MeasureRegistry([], families=(MeasureFamily(name="claims", graded_by="code", description="x"),))


# --- a criterion's names against the host's measures ------------------------------------------------------------------


def _criterion(name: str = "rules.claims") -> ClaimCriterion:
    return ClaimCriterion(
        name=name,
        grounded_in=("run",),
        pages=PageBudget(per_document_chars=8000, total_chars=24000, window_chars=1200),
        repairs=RepairBudget(max_items_per_cell=10),
        judge="builtin",
    )


def _colliding_profile(measure: str) -> Any:
    collider = MetricDescriptor(
        name=measure,
        reader_name="A host's own count",
        data_type="numeric",
        family="mechanical",
        transferability_class="mechanical",
        attribution_scope="end_to_end",
        description="A count the host takes, for the test.",
        higher_is_better=False,
        nonnegative=True,
    )
    return dataclasses.replace(
        toyhost_profile(),
        measures=MeasureRegistry((*TOYHOST_MEASURES, collider), families=(TOYHOST_EXTRACTION_FAMILY,)),
    )


@pytest.mark.parametrize("measure", ["rules.claims", "rules.claims_false", "rules.claims_anything"])
def test_a_criterion_whose_name_a_host_measure_holds_is_refused_where_it_is_admitted(measure: str) -> None:
    template = toyhost_template().model_copy(update={"claim_criteria": [_criterion()]})

    with pytest.raises(ValidationFailedError, match=f"claim criterion 'rules.claims' owns .*'{measure}'"):
        admit_template(
            template,
            profile=_colliding_profile(measure),
            checks=TOYHOST_TEMPLATE_CHECKS,
            active_judge_config=lambda _: None,
        )
    assert (
        admit_template(
            template, profile=toyhost_profile(), checks=TOYHOST_TEMPLATE_CHECKS, active_judge_config=lambda _: None
        ).claim_criteria
        == template.claim_criteria
    )


def test_a_measure_that_only_begins_like_a_criterion_is_its_own() -> None:
    template = toyhost_template().model_copy(update={"claim_criteria": [_criterion("rules.claim")]})

    admit_template(
        template,
        profile=_colliding_profile("rules.claims_false"),
        checks=TOYHOST_TEMPLATE_CHECKS,
        active_judge_config=lambda _: None,
    )


async def test_a_launch_refuses_a_criterion_a_measure_the_host_added_since_now_holds() -> None:
    storage, store = memory_storage()
    host, _ = toyhost_launch_host(storage=storage, profile=_colliding_profile("rules.claims_false"))
    template = toyhost_template().model_copy(update={"claim_criteria": [_criterion()]})
    store.upsert(template.to_dict())

    with pytest.raises(ValidationFailedError, match="host describes the measure 'rules.claims_false'"):
        await quote_launch(
            host,
            template_id=template.id,
            subject_id=TOYHOST_SUBJECT.subject_id,
            models=[RUN_MODELS[0]],
            scope_id=TOYHOST_SCOPE,
        )


def test_an_update_writing_a_criterion_a_host_measure_holds_is_refused_and_one_leaving_it_is_not() -> None:
    """Scoped to the write, as the update door's other gates are: a stored template whose criterion a measure the
    host added since now holds stays editable in its other fields (its launch refuses it)."""
    storage, store = memory_storage()
    host, _ = toyhost_launch_host(storage=storage, profile=_colliding_profile("rules.claims_false"))
    template = toyhost_template()
    store.upsert(template.model_copy(update={"claim_criteria": [_criterion("rules.other")]}).to_dict())

    with pytest.raises(ValidationFailedError, match="host describes the measure 'rules.claims_false'"):
        update_template(
            host.eval_host,
            template.id,
            template.scope_id,
            {"claim_criteria": [_criterion().model_dump(mode="json")]},
        )
    store.upsert(template.model_copy(update={"claim_criteria": [_criterion()]}).to_dict())
    edited = update_template(host.eval_host, template.id, template.scope_id, {"intent": "Read the form carefully."})
    assert edited.intent == "Read the form carefully."
