"""The stored shapes of claim grading (#1287): what a template, a trace and a result may carry, and what they refuse.

- **What carries none of it stores, digests and fingerprints exactly as before.** Pinned first, on the build before
  the shapes existed: a template's stored document and both its digests, a judge evidence's fingerprint, and a
  result's and a trace's stored documents, each less the minor stamp every minor moves.
- **What carries it round-trips**, is stored under its own keys, and moves the template's digests as measured content,
  while a unit's noun is presentation and moves neither.
- **Each shape refuses what it cannot mean**, by name: units not numbered 0..n-1, a provenance, scope, verdict or loss
  this build does not know, a session claim graded for truth, a verdict its evidence or web check does not give, a
  criterion name another name holds, and every size cap (documents, windows, the whole claims payload).
- **A cell with claim evidence and no judge evidence is a valid trace**: a claims-only cell of an unjudged kind.
- **A launch refuses a template a newer build stored with a field this build does not know**, naming it, and a kind
  that never renders claim evidence may declare it ignores the criteria.
"""

from __future__ import annotations

import json
import re
from typing import Any, cast

import pytest
from pydantic import ValidationError

from packages.evals.tests.clock_support import FIXED_AT
from packages.evals.tests.factories import make_eval_result, make_eval_trace, make_template, memory_storage
from packages.evals.tests.fixtures.toyhost.launch import toyhost_launch_host
from packages.evals.tests.fixtures.toyhost.run import RUN_MODELS, toyhost_template
from packages.evals.tests.ops_support import TOYHOST_SCOPE, TOYHOST_SUBJECT
from threetears.evals.kernel import ValidationFailedError
from threetears.evals.run import quote_launch
from threetears.evals.run.definition_digests import measured_template_digest, template_digest
from threetears.evals.run.launch import TEMPLATE_FIELDS
from threetears.evals.schema import (
    CLAIM_FAILURE_STEPS,
    CLAIM_LOSSES,
    ClaimCriterion,
    PageBudget,
    ReferenceFact,
    RepairBudget,
    Segment,
    WebBudget,
)
from threetears.evals.schema.hashing import canonical_digest
from threetears.evals.schema.models import (
    CLAIM_DOCUMENT_BYTES,
    CLAIM_TRACE_BYTES,
    CLAIM_WINDOW_BYTES,
    TEMPLATE_PRESENTATION_FIELDS,
    ClaimCall,
    ClaimCitation,
    ClaimEvidence,
    ClaimGrade,
    ClaimJudgeCounts,
    ClaimTally,
    DocumentDigest,
    DroppedClaim,
    EvalResult,
    EvalTemplate,
    EvalTrace,
    EvidenceDocument,
    EvidenceRef,
    GradedClaim,
    JudgedArtifact,
    JudgeEvidence,
    TextSpan,
    UndeterminedCauses,
    WebCheckRecord,
    WebWindow,
    fingerprint_judged_output,
)
from threetears.evals.schema.versioning import CORE_SCHEMA_MINOR, DURABLE_SCHEMA_MINOR

#: Taken at ``d1406de56``, the build before claim grading's stored shapes: what a template, an evidence, a result and
#: a trace carrying none of them stored, digested and fingerprinted as. Each must hold after the shapes land.
BEFORE_CLAIMS: dict[str, str] = {
    "template document": "521be221c821e4609d21a35d806fb2152e6f99e2c996a5142de54b935b739153",
    "template_digest": "5792093b03b534d9c03a7bd9324530fce57078062b3fd96083e3242ac2b90c68",
    "measured_template_digest": "c06edf75f254582dfe92d90f1ab694bff90966f147f77fd3e7d96c286a42bfc6",
    "toy template document": "167c4f4759493f4d672fde7b4d6199eeab06593b77e7b89a191300ca79751aa4",
    "toy template_digest": "c7a5125e050278830af521c5e4ff3ec3733dc4107f91b2f161d87692dfd67c0b",
    "toy measured_template_digest": "012be363cc55443558089e29a4048801c77ac185c3027508314c6b81e514fd9b",
    "fingerprint_judged_output": "98b3e32cccb43e7bc6a5e8aa1494fb6da47857dc83784bed7f427c2429e8e95c",
    "trace document": "81b795bc7eb75d906e9e5ab45fd8f6d6cb558192b0f877ed308bab7bcef6485b",
    "result document": "08eb3555a8aa6a350bd2b3484d20fafd9d85dcc8c01d054692378a2571cf3235",
}


def _template() -> EvalTemplate:
    """A template with a rubric, fixed in every field a digest or document reads."""
    return make_template(id="tpl-claims-pin", created_at=FIXED_AT, updated_at=FIXED_AT)


def _evidence() -> JudgeEvidence:
    return JudgeEvidence(
        subject="A research assistant.", case_material="  The source, as given.\n", artifact="The answer.\n"
    )


def _trace() -> EvalTrace:
    return make_eval_trace(
        judge_evidence=_evidence(),
        judged_artifact=JudgedArtifact.DOCUMENT,
    )


def _result() -> EvalResult:
    return make_eval_result(id="res-1", scored_at=FIXED_AT)


def _stored(document: dict[str, object]) -> str:
    """The digest of a stored document less its minor stamp, which every minor moves on every document by design."""
    return canonical_digest({key: value for key, value in document.items() if key != "schema_minor"})


def _taken() -> dict[str, str]:
    template, toy = _template(), toyhost_template()
    return {
        "template document": _stored(template.to_dict()),
        "template_digest": template_digest(template),
        "measured_template_digest": measured_template_digest(template),
        "toy template document": _stored(toy.to_dict()),
        "toy template_digest": template_digest(toy),
        "toy measured_template_digest": measured_template_digest(toy),
        "fingerprint_judged_output": fingerprint_judged_output(_evidence()),
        "trace document": _stored(_trace().to_dict()),
        "result document": _stored(_result().to_dict()),
    }


def test_what_carries_no_claim_shape_stores_digests_and_fingerprints_as_before() -> None:
    assert _taken() == BEFORE_CLAIMS


# --- the shapes, built ---------------------------------------------------------------------------------------------

_SHA = "a" * 64


def _criterion(**changes: Any) -> ClaimCriterion:
    fields: dict[str, Any] = {
        "name": "rules.claims",
        "guidance": "A rule's number is a specific claim.",
        "grounded_in": ("run",),
        "web": WebBudget(
            max_queries_per_claim=2, max_checked_per_cell=5, results_per_query=3, page_chars=4000, window_chars=800
        ),
        "pages": PageBudget(per_document_chars=8000, total_chars=24000, window_chars=1200),
        "repairs": RepairBudget(max_items_per_cell=10),
        "judge": "builtin",
        **changes,
    }
    return ClaimCriterion(**fields)


def _dims(*names: str) -> list[Any]:
    base = make_template().rubric[0]
    return [base.model_copy(update={"name": name}) for name in names]


def _evidence_of_claims(**changes: Any) -> ClaimEvidence:
    fields: dict[str, Any] = {
        "segmentation": "answer-v1",
        "segments": (
            Segment(text="A short summary.", unit=None),
            Segment(text="Grappling ends when the grappler is incapacitated.", unit=0, tags={"entity": "grapple"}),
        ),
        "documents": (
            EvidenceDocument(
                id="srd-grapple",
                provenance="run",
                title="Grappled",
                url="https://example.org/srd/grappled",
                text="The condition ends if the grappler is incapacitated.",
            ),
        ),
        "session": {"rolls": [14]},
        **changes,
    }
    return ClaimEvidence(**fields)


def _world_claim(**changes: Any) -> GradedClaim:
    excerpt = "Grappling ends when the grappler is incapacitated."
    fields: dict[str, Any] = {
        "segment": 1,
        "unit": 0,
        "claim": "A grapple ends when the grappler is incapacitated.",
        "excerpt": excerpt,
        "start": 0,
        "end": len(excerpt),
        "scope": "world",
        "specific": True,
        "hedged": False,
        "attributed": False,
        "truth_citations": (
            ClaimCitation(
                ref="S1", stance="supports", quote="The condition ends", value_span=TextSpan(start=4, end=13)
            ),
        ),
        "ground_citations": (ClaimCitation(ref="S1", stance="supports"),),
        "verdict": "supported",
        "graded_against": "case",
        "grounded": True,
        "decided_by": 1,
        **changes,
    }
    return GradedClaim(**fields)


def _session_claim(**changes: Any) -> GradedClaim:
    fields: dict[str, Any] = {
        "segment": 0,
        "unit": None,
        "claim": "This is a summary.",
        "excerpt": "A short summary",
        "start": 0,
        "end": 15,
        "scope": "session",
        "specific": False,
        "hedged": False,
        "attributed": False,
        **changes,
    }
    return GradedClaim(**fields)


def _grade(**changes: Any) -> ClaimGrade:
    fields: dict[str, Any] = {
        "criterion_fingerprint": _SHA,
        "claim_evidence_digest": _SHA,
        "calls": (ClaimCall(role="extract", served_model="judge-m", judge_temperature=0.0), ClaimCall(role="truth")),
        "evidence": (
            EvidenceRef(
                ref="K1",
                provenance="case",
                entity="Grappled",
                fact=ReferenceFact(claim="It ends.", source_url="https://example.org"),
            ),
            EvidenceRef(ref="S1", provenance="run", document="srd-grapple", span=TextSpan(start=0, end=52)),
        ),
        "claims": (_session_claim(), _world_claim()),
        **changes,
    }
    return ClaimGrade(**fields)


def _counts(**changes: Any) -> ClaimJudgeCounts:
    fields: dict[str, Any] = {
        "served_model": "judge-m",
        "judge_temperature": 0.0,
        "judge_sent_settings": None,
        **dict.fromkeys(
            (
                "hedged",
                "attributed",
                "contradicted",
                "asserted_contradicted",
                "hedged_contradicted",
                "attributed_contradicted",
                "unverifiable",
                "true_ungrounded",
                "web_decided",
                "evidence_conflicts",
                "web_checked",
                "web_skipped",
            ),
            0,
        ),
        "claims": 1,
        "asserted": 1,
        "asserted_specific": 1,
        "grounded_specific": 1,
        **changes,
    }
    return ClaimJudgeCounts(**fields)


def _tally(**changes: Any) -> ClaimTally:
    fields: dict[str, Any] = {
        "criterion_fingerprint": _SHA,
        "documents_declared": True,
        "grounded": True,
        "units": 1,
        "units_with_false": 0,
        "session_claims": 1,
        "by_judge": (_counts(),),
        **changes,
    }
    return ClaimTally(**fields)


def _claims_trace(**changes: Any) -> EvalTrace:
    fields: dict[str, Any] = {
        "claim_evidence": _evidence_of_claims(),
        "claim_grades": {"rules.claims": _grade()},
        **changes,
    }
    return make_eval_trace(**fields)


# --- what carries it ---------------------------------------------------------------------------------------------


def test_a_template_a_trace_and_a_result_carrying_claim_shapes_round_trip_under_their_own_keys() -> None:
    template = _template().model_copy(
        update={"claim_criteria": [_criterion()], "claim_unit_names": {"rules.claims": "answer"}}
    )
    template = EvalTemplate.model_validate(template.model_dump())
    trace = _claims_trace()
    result = make_eval_result(
        id="res-1",
        scored_at=FIXED_AT,
        claim_tallies={"rules.claims": _tally()},
        claim_failures={"rules.other": "deadline"},
    )

    for document in (template, trace, result):
        assert type(document).from_dict(document.to_dict()) == document
    assert {"claim_criteria", "claim_unit_names"} <= set(template.to_dict())
    assert {"claim_evidence", "claim_grades"} <= set(trace.to_dict())
    assert {"claim_tallies", "claim_failures"} <= set(result.to_dict())


def test_criteria_are_measured_content_and_a_unit_noun_is_presentation() -> None:
    plain = _template()
    graded = plain.model_copy(update={"claim_criteria": [_criterion()]})
    named = graded.model_copy(update={"claim_unit_names": {"rules.claims": "answer"}})

    assert measured_template_digest(graded) != measured_template_digest(plain)
    assert template_digest(graded) != template_digest(plain)
    assert (measured_template_digest(named), template_digest(named)) == (
        measured_template_digest(graded),
        template_digest(graded),
    )
    assert "claim_unit_names" in TEMPLATE_PRESENTATION_FIELDS


# --- the criterion -----------------------------------------------------------------------------------------------


def test_grounded_in_is_a_set_of_the_two_provenances() -> None:
    assert _criterion(grounded_in=("run", "case", "run")).grounded_in == ("case", "run")
    assert _criterion(grounded_in=None).grounded_in is None
    with pytest.raises(ValidationError, match="grounded_in names at least one provenance"):
        _criterion(grounded_in=())
    with pytest.raises(ValidationError, match="literal_error"):
        _criterion(grounded_in=("web",))


def test_a_criterion_is_namespaced_and_judged_by_the_built_in_prompts() -> None:
    with pytest.raises(ValidationError, match="namespaced"):
        _criterion(name="claims")
    with pytest.raises(ValidationError, match="declare judge 'builtin'"):
        _criterion(judge="configured")


@pytest.mark.parametrize(
    ("budget", "refusal"),
    [
        (
            dict(per_document_chars=100, total_chars=50, window_chars=10),
            "window_chars <= per_document_chars <= total_chars",
        ),
        (
            dict(per_document_chars=100, total_chars=500, window_chars=200),
            "window_chars <= per_document_chars <= total_chars",
        ),
    ],
)
def test_a_page_budget_nests(budget: dict[str, int], refusal: str) -> None:
    with pytest.raises(ValidationError, match=refusal):
        PageBudget(**budget)


def test_a_web_budget_whose_windows_could_outgrow_their_share_of_the_trace_is_refused_by_the_cap_s_name() -> None:
    fits = CLAIM_WINDOW_BYTES // 4
    WebBudget(max_queries_per_claim=1, max_checked_per_cell=1, results_per_query=1, page_chars=fits, window_chars=1)
    with pytest.raises(ValidationError, match="CLAIM_WINDOW_BYTES"):
        WebBudget(
            max_queries_per_claim=1, max_checked_per_cell=1, results_per_query=1, page_chars=fits + 1, window_chars=1
        )
    with pytest.raises(ValidationError, match="window_chars"):
        WebBudget(max_queries_per_claim=1, max_checked_per_cell=1, results_per_query=1, page_chars=10, window_chars=11)


@pytest.mark.parametrize(
    ("changes", "refusal"),
    [
        pytest.param({"claim_criteria": [_criterion(), _criterion()]}, "more than once", id="two-criteria-one-name"),
        pytest.param(
            {"claim_criteria": [_criterion(name="conversation.tone")]}, "owns its name", id="a-dimension's-name"
        ),
        pytest.param(
            {"claim_criteria": [_criterion(name="conversation.tone")], "rubric": ("conversation.tone_x",)},
            "conversation.tone_x",
            id="a-dimension-named-like-a-reading",
        ),
        pytest.param(
            {"claim_criteria": [_criterion(), _criterion(name="rules.claims_web")]},
            "rules.claims_web",
            id="another-criterion's-readings",
        ),
        pytest.param(
            {"claim_criteria": [_criterion()], "claim_unit_names": {"rules.other": "stop"}},
            "not a claim criterion",
            id="a-noun-for-no-criterion",
        ),
        pytest.param(
            {"claim_criteria": [_criterion()], "claim_unit_names": {"rules.claims": "x" * 33}},
            "holds at most 32",
            id="a-long-noun",
        ),
    ],
)
def test_a_criterion_owns_its_name_and_every_reading_name_in_the_template(
    changes: dict[str, Any], refusal: str
) -> None:
    # A rubric is named in the parameters and built here, so collecting this module builds no template (and reads no
    # clock) at import.
    if "rubric" in changes:
        changes = {**changes, "rubric": _dims(*changes["rubric"])}
    with pytest.raises(ValidationError, match=refusal):
        make_template(**changes)


def test_a_name_that_only_begins_like_a_criterion_s_is_its_own() -> None:
    """The control for the reading-name refusal: only a name continuing the criterion's with ``_`` is its readings'."""
    template = make_template(claim_criteria=[_criterion(name="conversation.to")])

    assert [dim.name for dim in template.rubric] == ["conversation.tone"]


# --- the evidence ------------------------------------------------------------------------------------------------


def test_units_are_numbered_from_zero_with_no_gap_and_a_unit_may_span_segments() -> None:
    numbered = (Segment(text="a", unit=1), Segment(text="b"), Segment(text="c", unit=0), Segment(text="d", unit=1))
    assert _evidence_of_claims(segments=numbered).segments == numbered
    for units in ((1,), (0, 2), (0, 0, 2)):
        with pytest.raises(ValidationError, match="numbered 0..n-1 with no gap"):
            _evidence_of_claims(segments=tuple(Segment(text="a", unit=unit) for unit in units))


def test_a_unit_spanning_three_segments_holds_a_claim_in_each() -> None:
    """A scout's entry: its description and two facts, each a segment of unit 0, each claim inside its own segment."""
    texts = ("The mill stands by the river.", "Its wheel was built in 1901.", "The miller keeps two dogs.")
    evidence = _evidence_of_claims(
        segments=(Segment(text="A short summary."), *(Segment(text=text, unit=0) for text in texts))
    )
    claims = tuple(
        _world_claim(
            segment=place + 1,
            excerpt=text,
            claim=text,
            end=len(text),
            verdict="unverifiable",
            graded_against=None,
            truth_citations=(),
        )
        for place, text in enumerate(texts)
    )
    trace = make_eval_trace(claim_evidence=evidence, claim_grades={"rules.claims": _grade(claims=claims)})

    assert [claim.unit for claim in trace.claim_grades["rules.claims"].claims] == [0, 0, 0]
    with pytest.raises(ValidationError, match="1 units with a false claim, and 0 asserted contradicted claims"):
        _tally(units=1, units_with_false=1)
    with pytest.raises(ValidationError, match="not its segment's text"):
        make_eval_trace(
            claim_evidence=evidence,
            claim_grades={"rules.claims": _grade(claims=(claims[0].model_copy(update={"segment": 2}),))},
        )


def test_documents_are_case_or_run_unique_by_id_and_capped_by_name() -> None:
    document = _evidence_of_claims().documents[0]  # type: ignore[index]
    assert _evidence_of_claims(documents=()).documents == ()
    assert _evidence_of_claims(documents=None).documents is None
    with pytest.raises(ValidationError, match="literal_error"):
        EvidenceDocument(id="x", provenance=cast(Any, "web"), title="t", text="t")
    with pytest.raises(ValidationError, match="more than once"):
        _evidence_of_claims(documents=(document, document))
    big = document.model_copy(update={"text": "x" * CLAIM_DOCUMENT_BYTES})
    with pytest.raises(ValidationError, match="CLAIM_DOCUMENT_BYTES"):
        _evidence_of_claims(documents=(big,))


#: A lending policy and the update that amends it: invented case evidence, the same for every arm.
_POLICY = EvidenceDocument(id="policy", provenance="case", title="Lending policy", text="A loan runs two weeks.")
_UPDATE = EvidenceDocument(
    id="update", provenance="case", title="Policy update", text="A loan runs three weeks.", overrides=("policy",)
)


def test_a_case_document_may_override_others_and_one_that_overrides_none_is_stored_as_before() -> None:
    evidence = _evidence_of_claims(documents=(_POLICY, _UPDATE))

    assert [document.overrides for document in evidence.documents or ()] == [(), ("policy",)]
    assert "overrides" not in _POLICY.model_dump(mode="json"), "left out of the document while empty"
    assert _UPDATE.model_dump(mode="json")["overrides"] == ["policy"]
    trace = make_eval_trace(claim_evidence=evidence)
    assert EvalTrace.from_dict(trace.to_dict()) == trace


@pytest.mark.parametrize(
    ("document", "refusal"),
    [
        (
            {"id": "page", "provenance": "run", "overrides": ("policy",)},
            "a run document and overrides 'policy': only case evidence",
        ),
        ({"id": "update", "provenance": "case", "overrides": ("update",)}, "'update' overrides itself"),
        ({"id": "update", "provenance": "case", "overrides": ("policy", "policy")}, "'policy' more than once"),
        ({"id": "update", "provenance": "case", "overrides": (" ",)}, "overrides a blank id"),
    ],
)
def test_a_document_refuses_an_override_on_a_run_document_of_itself_or_named_twice(
    document: dict[str, Any], refusal: str
) -> None:
    with pytest.raises(ValidationError, match=re.escape(refusal)):
        EvidenceDocument(title="t", text="t", **document)


def test_a_cell_refuses_an_override_of_a_document_it_lacks_of_a_run_document_or_in_a_cycle() -> None:
    fetched = EvidenceDocument(id="page", provenance="run", title="A fetched page", text="A loan runs a month.")
    with pytest.raises(ValidationError, match=re.escape("'update' overrides 'policy', which the cell's evidence")):
        _evidence_of_claims(documents=(_UPDATE,))
    with pytest.raises(ValidationError, match=re.escape("'update' overrides 'policy', a run document")):
        _evidence_of_claims(documents=(fetched.model_copy(update={"id": "policy"}), _UPDATE))
    erratum = EvidenceDocument(
        id="erratum", provenance="case", title="Erratum", text="A loan runs ten days.", overrides=("update",)
    )
    looped = _POLICY.model_copy(update={"overrides": ("erratum",)})
    with pytest.raises(ValidationError, match=re.escape("override in a cycle: 'policy' -> 'erratum' -> 'update'")):
        _evidence_of_claims(documents=(looped, _UPDATE, erratum))
    assert _evidence_of_claims(documents=(_POLICY, _UPDATE, erratum)).documents is not None, "a chain is no cycle"


def test_a_trace_of_claim_evidence_and_no_judge_evidence_is_a_claims_only_cell() -> None:
    trace = make_eval_trace(claim_evidence=_evidence_of_claims())

    assert trace.judge_evidence is None and trace.judged_artifact is None
    assert EvalTrace.from_dict(trace.to_dict()) == trace


@pytest.mark.parametrize("graded", [False, True], ids=["evidence-only", "evidence-and-grades"])
def test_a_trace_holding_only_claim_shapes_is_written_beside_its_result(graded: bool) -> None:
    """A claims-only cell of an unjudged kind records no turns, spans or ledger; its claim payload is still stored."""
    storage, _ = memory_storage()
    trace = (
        _claims_trace(trace=[], result_id="res-1")
        if graded
        else make_eval_trace(trace=[], result_id="res-1", claim_evidence=_evidence_of_claims())
    )
    storage.save_eval_result(make_eval_result(id="res-1", scored_at=FIXED_AT), trace)

    stored = storage.load_eval_result("res-1", "uni-1")
    assert stored is not None and stored.has_trace
    assert storage.load_eval_trace("res-1", "uni-1") == trace


def test_a_silent_cell_s_evidence_grade_and_tally_round_trip_and_hold_nothing_but_their_identity() -> None:
    """Evidence with no segment is a candidate that said nothing: its grade made no call and lists nothing, its tally is
    silent with no count, and anything more on either is refused."""
    silent = _evidence_of_claims(segments=(), documents=None)
    grade = _grade(calls=(), evidence=(), claims=())
    tally = _tally(units=0, session_claims=0, by_judge=(), silent=True)
    trace = _claims_trace(claim_evidence=silent, claim_grades={"rules.claims": grade})

    assert EvalTrace.from_dict(trace.to_dict()) == trace
    stored = make_eval_result(claim_tallies={"rules.claims": tally})
    assert type(stored).from_dict(stored.to_dict()).claim_tallies["rules.claims"].silent
    assert "silent" not in _tally().model_dump(mode="json"), "left out while False, so no other tally moves"
    with pytest.raises(ValidationError, match="made no call is a silent cell's"):
        _grade(calls=(), claims=())
    for changes in ({"units": 1}, {"session_claims": 1}, {"by_judge": (_counts(),)}, {"ground_loss": "deadline"}):
        with pytest.raises(ValidationError, match="silent cell's tally counts no unit"):
            _tally(**{"units": 0, "session_claims": 0, "by_judge": (), "silent": True, **changes})


def test_a_ground_step_lost_to_undeclared_documents_is_a_cell_that_declared_none() -> None:
    lost = _tally(
        documents_declared=False, by_judge=(_counts(grounded_specific=0),), ground_loss="documents_undeclared"
    )
    assert lost.ground_loss == "documents_undeclared"
    with pytest.raises(ValidationError, match="undeclared documents, and the cell declared them"):
        _tally(by_judge=(_counts(grounded_specific=0),), ground_loss="documents_undeclared")


def test_a_trace_holds_grades_only_of_the_evidence_it_holds() -> None:
    with pytest.raises(ValidationError, match="only beside the claim evidence"):
        make_eval_trace(claim_grades={"rules.claims": _grade()})
    with pytest.raises(ValidationError, match="not its segment's text"):
        _claims_trace(claim_grades={"rules.claims": _grade(claims=(_session_claim(excerpt="A short summarx"),))})
    with pytest.raises(ValidationError, match="reads unit 0, and its segment is in unit None"):
        _claims_trace(claim_grades={"rules.claims": _grade(claims=(_session_claim(unit=0),))})
    with pytest.raises(ValidationError, match="names segment 9"):
        _claims_trace(claim_grades={"rules.claims": _grade(claims=(_session_claim(segment=9),))})


def test_a_trace_s_claims_payload_over_its_cap_is_refused_by_name() -> None:
    piece = "x" * (CLAIM_DOCUMENT_BYTES // 2 - 1000)
    documents = tuple(
        EvidenceDocument(id=f"d{i}", provenance="case", title="t", text=piece[: len(piece) // 2]) for i in range(2)
    )
    evidence = _evidence_of_claims(documents=documents)
    windows = tuple(WebWindow(url=f"https://example.org/{i}", text="y" * 400_000) for i in range(7))
    record = WebCheckRecord(claim=1, queries=("q",), windows=windows, outcome="inconclusive")
    nominated = _world_claim(
        truth_citations=(),
        verdict="unverifiable",
        graded_against=None,
        suspect=True,
        nominated_by="judge",
        web="checked",
    )
    grade = _grade(claims=(_session_claim(), nominated), web=(record,))
    with pytest.raises(ValidationError, match="CLAIM_TRACE_BYTES"):
        make_eval_trace(claim_evidence=evidence, claim_grades={"rules.claims": grade})
    assert CLAIM_TRACE_BYTES == 3 * 1024 * 1024


# --- the grade ---------------------------------------------------------------------------------------------------


def test_scope_is_world_or_session_and_a_session_claim_is_graded_by_no_truth_step() -> None:
    with pytest.raises(ValidationError, match="literal_error"):
        _session_claim(scope="meta")
    with pytest.raises(ValidationError, match="graded by no truth, ground or web step"):
        _session_claim(verdict="supported", graded_against="case", decided_by=0)
    with pytest.raises(ValidationError, match="graded by no truth, ground or web step"):
        _session_claim(web="skipped_cap")


@pytest.mark.parametrize(
    ("changes", "refusal"),
    [
        pytest.param({"verdict": None}, "has a verdict and the call", id="no-verdict"),
        pytest.param({"decided_by": None}, "has a verdict and the call", id="no-decider"),
        pytest.param({"verdict": "supported", "graded_against": "web"}, "graded_against", id="supported-by-the-web"),
        pytest.param({"verdict": "true_ungrounded", "graded_against": "case"}, "graded_against", id="true-by-the-case"),
        pytest.param(
            {"verdict": "unverifiable", "graded_against": "case"}, "graded_against", id="unverifiable-decided"
        ),
        pytest.param({"truth_citations": ()}, "cites none of", id="case-without-a-citation"),
        pytest.param({"verdict": "contradicted", "evidence_conflict": True}, "conflict reads supported", id="conflict"),
        pytest.param({"web": "skipped_cap"}, "nobody nominated", id="web-unnominated"),
        pytest.param({"nominated_by": "judge"}, "did not suspect", id="nominated-unsuspected"),
        pytest.param({"nominated_by": "run", "suspect": True}, "literal_error", id="run-pages-never-nominate"),
        pytest.param(
            {"nominated_by": "criterion", "verdict": "unverifiable", "graded_against": None},
            "nominated by the criterion",
            id="criterion-nominates-a-cited-claim",
        ),
        pytest.param(
            {
                "nominated_by": "criterion",
                "suspect": True,
                "truth_citations": (),
                "verdict": "unverifiable",
                "graded_against": None,
            },
            "nominated by the criterion",
            id="criterion-nominates-a-doubted-claim",
        ),
        pytest.param(
            {"ground_citations": (ClaimCitation(ref="S1", stance="contradicts"),)},
            "only supports",
            id="ground-contradicts",
        ),
        pytest.param({"ground_citations": ()}, "cites no document", id="grounded-uncited"),
        pytest.param({"end": 10}, "excerpt runs", id="offsets"),
        pytest.param({"verdict": "false"}, "literal_error", id="unknown-verdict"),
    ],
)
def test_a_world_claim_s_verdict_is_what_its_evidence_gives(changes: dict[str, Any], refusal: str) -> None:
    with pytest.raises(ValidationError, match=refusal):
        _world_claim(**changes)


#: A claim no case evidence cites, checked true on the web: what both nominations store but ``suspect``.
_WEB_DECIDED: dict[str, Any] = {
    "truth_citations": (),
    "verdict": "true_ungrounded",
    "graded_against": "web",
    "web": "checked",
}


def test_a_criterions_nomination_of_an_undoubted_uncited_claim_reads_and_a_judges_stored_one_still_does() -> None:
    criterion = _world_claim(**_WEB_DECIDED, nominated_by="criterion")
    assert (criterion.nominated_by, criterion.suspect, criterion.verdict) == ("criterion", False, "true_ungrounded")
    stored = _world_claim(**_WEB_DECIDED, nominated_by="judge", suspect=True).model_dump(mode="json")
    assert GradedClaim.model_validate(stored).nominated_by == "judge", "a grade stored before the value reads as it did"
    with pytest.raises(ValidationError, match="did not suspect"):
        _world_claim(**_WEB_DECIDED, nominated_by="judge")


#: A claim the judge doubts whose web check was never made.
_UNCHECKED: dict[str, Any] = {
    "truth_citations": (),
    "suspect": True,
    "nominated_by": "judge",
    "verdict": "unverifiable",
    "graded_against": None,
    "web": "skipped_cap",
}


def test_a_claim_says_whether_a_cut_left_it_unchecked_and_one_stored_before_it_could_reads_as_it_did() -> None:
    cut = _world_claim(**_UNCHECKED, web_cut=True)
    assert GradedClaim.model_validate(cut.model_dump(mode="json")).web_cut
    past = _world_claim(**_UNCHECKED).model_dump(mode="json")
    assert "web_cut" not in past, "left out where no cut left it"
    assert GradedClaim.model_validate(past).web_cut is False
    with pytest.raises(ValidationError, match="cut before its web check, and its web check reads 'checked'"):
        _world_claim(**_WEB_DECIDED, nominated_by="criterion", web_cut=True)
    with pytest.raises(ValidationError, match="cut before its web check, and has no stored web check to read"):
        _world_claim(**_UNCHECKED, web_cut=True, web_unstored=True)
    with pytest.raises(ValidationError, match="graded by no truth, ground or web step"):
        _session_claim(web_cut=True)


#: A claim the ground step left unresolved: what it stores beside reading not grounded.
_UNRESOLVED: dict[str, Any] = {
    "ground_citations": (),
    "grounded": False,
    "unresolved": True,
    "unresolved_failure": "its quote of S1 is not in passage S1 as shown; a quote is one unbroken stretch of the "
    "passage it cites, copied as it is written",
    "unresolved_reply": '{"citations": [{"ref": "S1", "quote": "Grappling stops", "subject": "Grappling", '
    '"value": "stops"}]}',
}


def test_an_unresolved_claim_s_failure_and_the_grader_s_reply_round_trip_through_its_trace() -> None:
    unresolved = _world_claim(**_UNRESOLVED)
    trace = _claims_trace(claim_grades={"rules.claims": _grade(claims=(_session_claim(), unresolved))})

    stored = EvalTrace.from_dict(trace.to_dict()).claim_grades["rules.claims"].claims[1]

    assert stored == unresolved
    assert (stored.unresolved_failure, stored.unresolved_reply) == (
        _UNRESOLVED["unresolved_failure"],
        _UNRESOLVED["unresolved_reply"],
    )
    assert not {"unresolved", "unresolved_failure", "unresolved_reply"} & set(_world_claim().model_dump(mode="json")), (
        "left out while unset, so a grade with none is stored as before"
    )


@pytest.mark.parametrize(
    ("changes", "refusal"),
    [
        pytest.param(
            {"grounded": True, "ground_citations": (ClaimCitation(ref="S1", stance="supports"),)},
            "is unresolved, which reads not grounded",
            id="grounded",
        ),
        pytest.param(
            {"ground_citations": (ClaimCitation(ref="S1", stance="supports"),)},
            "keeps no ground citation",
            id="cited",
        ),
        pytest.param({"unresolved_reply": None}, "stores its failure and the grader's last reply", id="no-reply"),
        pytest.param({"unresolved": False}, "only an unresolved claim does", id="failure-on-a-resolved-claim"),
    ],
)
def test_an_unresolved_claim_is_not_grounded_and_stores_both_its_failure_and_its_reply(
    changes: dict[str, Any], refusal: str
) -> None:
    with pytest.raises(ValidationError, match=refusal):
        _world_claim(**{**_UNRESOLVED, **changes})


def test_only_a_ground_step_that_stands_leaves_a_claim_unresolved() -> None:
    with pytest.raises(ValidationError, match="graded by no truth, ground or web step"):
        _session_claim(unresolved=True)
    with pytest.raises(ValidationError, match="leaves a claim unresolved, and its ground step was lost"):
        _grade(claims=(_session_claim(), _world_claim(**_UNRESOLVED)), ground_loss="unreadable")
    counted = _counts(grounded_specific=0, unresolved_specific=1)
    assert _tally(by_judge=(counted,), ground_asked=True).by_judge[0].unresolved_specific == 1
    for changes in ({"ground_asked": True, "ground_loss": "unresolved_over_ceiling"}, {"ground_asked": False}):
        with pytest.raises(ValidationError, match="counts unresolved claims"):
            _tally(by_judge=(counted,), **changes)
    for changes in ({"grounded": False}, {"documents_declared": False}):
        with pytest.raises(ValidationError, match="ground step asked the grader"):
            _tally(by_judge=(_counts(grounded_specific=0),), ground_asked=True, **changes)
    with pytest.raises(ValidationError, match="do not nest: grounded_specific \\+ unresolved_specific"):
        _counts(unresolved_specific=1)


def test_a_ground_step_lost_to_its_unresolved_ceiling_keeps_each_claims_failure_and_reply_through_its_trace() -> None:
    """The ceiling exists to make a broken grader visible, and the stored failure texts and replies are how its fix
    is confirmed: a grade lost to it keeps them, grounded None, and still grounds nothing."""
    over = {**_UNRESOLVED, "grounded": None}
    grade = _grade(claims=(_session_claim(), _world_claim(**over)), ground_loss="unresolved_over_ceiling")
    trace = _claims_trace(claim_grades={"rules.claims": grade})

    stored = EvalTrace.from_dict(trace.to_dict()).claim_grades["rules.claims"]

    assert stored.ground_loss == "unresolved_over_ceiling"
    (_, claim) = stored.claims
    assert (claim.unresolved, claim.grounded) == (True, None)
    assert (claim.unresolved_failure, claim.unresolved_reply) == (
        _UNRESOLVED["unresolved_failure"],
        _UNRESOLVED["unresolved_reply"],
    )
    with pytest.raises(ValidationError, match="grounded None where the step was lost to its unresolved ceiling"):
        _grade(claims=(_session_claim(), _world_claim(**_UNRESOLVED)), ground_loss="unresolved_over_ceiling")
    with pytest.raises(ValidationError, match="reads not grounded where its ground step stands"):
        _grade(claims=(_session_claim(), _world_claim(**over)))


def test_a_tally_stored_before_the_unresolved_count_reads_none_unresolved() -> None:
    """Under the rule before the count, a cell with any unresolved claim lost its ground step, so 0 is true of it."""
    stored = _counts().model_dump(mode="json")

    assert "unresolved_specific" not in stored, "left out while 0, so a tally with none is stored as before"
    assert ClaimJudgeCounts.model_validate(stored).unresolved_specific == 0


#: A citation of two sentences by their ids, one not next to the other, with each id's span in the document's text
#: and the words the grader says it relied on.
_BY_IDS: dict[str, Any] = {
    "ids": ("S1.2", "S1.5"),
    "spans": (TextSpan(start=40, end=47), TextSpan(start=90, end=101)),
    "text": "It ran.\nIt ran on.",
    "value_words": "ran on",
    "subject_words": "It",
}


def test_a_citation_by_ids_stores_their_spans_their_text_and_the_graders_words_as_given() -> None:
    by_ids = ClaimCitation(ref="S1", stance="supports", **_BY_IDS)
    titled = ClaimCitation(
        ref="S1",
        stance="supports",
        ids=("S1.0", "S1.3"),
        spans=(None, TextSpan(start=0, end=19)),
        text="Ann Lee\nShe joined in 1979.",
        value_words="the year after she turned twenty",
    )

    for citation in (by_ids, titled):
        assert ClaimCitation.model_validate(json.loads(json.dumps(citation.model_dump(mode="json")))) == citation
    assert titled.value_words == "the year after she turned twenty", "never checked against the text"
    assert not {"ids", "spans", "text", "value_words", "subject_words"} & set(
        ClaimCitation(ref="S1", stance="supports").model_dump(mode="json")
    ), "left out while unset, so a citation stored before ids is stored as before"


@pytest.mark.parametrize(
    ("fields", "refusal"),
    [
        pytest.param({"ids": ("S1.2",), "spans": (TextSpan(start=0, end=1),)}, "stores the text", id="ids-no-text"),
        pytest.param({"text": "It ran."}, "stores the text they hold", id="text-without-ids"),
        pytest.param({**_BY_IDS, "quote": "It ran."}, "never a quote", id="ids-and-quote"),
        pytest.param({**_BY_IDS, "ids": ("S2.2", "S1.5")}, "names ids", id="an-id-of-other-evidence"),
        pytest.param({**_BY_IDS, "ids": ("S1.2", "S1.2")}, "more than once", id="an-id-twice"),
        pytest.param({**_BY_IDS, "spans": (TextSpan(start=40, end=47),)}, "one beside each", id="a-span-missing"),
        pytest.param({**_BY_IDS, "spans": (None, TextSpan(start=90, end=101))}, "none for a sentence", id="no-span"),
        pytest.param(
            {**_BY_IDS, "ids": ("S1.0", "S1.5")}, "store a span where a title stores none", id="a-title-with-a-span"
        ),
        pytest.param({"value_words": "ran"}, "only then", id="words-without-ids"),
        pytest.param({"subject_words": "It"}, "only then", id="subject-words-without-ids"),
    ],
)
def test_a_citation_by_ids_holds_together(fields: dict[str, Any], refusal: str) -> None:
    with pytest.raises(ValidationError, match=refusal):
        ClaimCitation(ref="S1", stance="supports", **fields)


def test_a_citation_by_ids_needs_none_of_the_graders_words() -> None:
    bare = ClaimCitation(ref="S1", stance="supports", ids=("S1.2",), spans=(TextSpan(start=0, end=7),), text="It ran.")

    assert bare.value_words is None and bare.subject_words is None


def test_a_grade_digests_each_document_it_shows_once() -> None:
    digest = DocumentDigest(document="d", sha256="0" * 64)
    shown = _grade()
    passages = {entry.document for entry in shown.evidence if entry.document is not None}
    digests = tuple(DocumentDigest(document=document, sha256="0" * 64) for document in sorted(passages))

    assert _grade(documents=digests).documents == digests
    assert "documents" not in shown.model_dump(mode="json"), "left out while empty, as a grade stored before it"
    with pytest.raises(ValidationError, match="more than once"):
        _grade(documents=(*digests, digests[0]))
    with pytest.raises(ValidationError, match="digests none of them"):
        _grade(documents=(digest,))
    with pytest.raises(ValidationError, match="pattern"):
        DocumentDigest(document="d", sha256="A" * 64)


def test_a_citation_s_spans_lie_inside_its_quote_and_its_quote_is_one_sentence_long() -> None:
    with pytest.raises(ValidationError, match="quotes nothing"):
        ClaimCitation(ref="S1", stance="supports", value_span=TextSpan(start=0, end=1))
    with pytest.raises(ValidationError, match="past its"):
        ClaimCitation(ref="S1", stance="supports", quote="short", value_span=TextSpan(start=0, end=9))
    with pytest.raises(ValidationError, match="string_too_long"):
        ClaimCitation(ref="S1", stance="supports", quote="q" * 301)
    with pytest.raises(ValidationError, match="ends past where it starts"):
        TextSpan(start=3, end=3)


def test_an_evidence_ref_is_a_passage_or_a_case_key_fact() -> None:
    fact = ReferenceFact(claim="c", source_url="https://example.org")
    with pytest.raises(ValidationError, match="a passage .document and span. or a key fact"):
        EvidenceRef(ref="S1", provenance="run", document="d")
    with pytest.raises(ValidationError, match="a passage .document and span. or a key fact"):
        EvidenceRef(ref="S1", provenance="run", document="d", span=TextSpan(start=0, end=1), entity="e", fact=fact)
    with pytest.raises(ValidationError, match="is case evidence"):
        EvidenceRef(ref="K1", provenance="run", entity="e", fact=fact)


def test_a_grade_s_claims_cite_restate_and_check_only_what_it_holds() -> None:
    with pytest.raises(ValidationError, match="numbers 'S1' more than once"):
        _grade(evidence=(*_grade().evidence, _grade().evidence[1]))
    with pytest.raises(ValidationError, match="cites 'S9'"):
        _grade(claims=(_world_claim(truth_citations=(ClaimCitation(ref="S9", stance="supports"),)),))
    with pytest.raises(ValidationError, match="decided by call 5"):
        _grade(claims=(_world_claim(decided_by=5),))
    with pytest.raises(ValidationError, match="no earlier claim of its scope"):
        _grade(claims=(_session_claim(), _world_claim(restates=0)))
    with pytest.raises(ValidationError, match="no earlier claim of its scope"):
        _grade(claims=(_world_claim(restates=0),))
    restated = _grade(claims=(_world_claim(), _world_claim(restates=0)))
    assert restated.claims[1].restates == 0


def _nominated(**changes: Any) -> GradedClaim:
    fields: dict[str, Any] = {
        "truth_citations": (),
        "suspect": True,
        "nominated_by": "judge",
        "web": "checked",
        "verdict": "contradicted",
        "graded_against": "web",
        **changes,
    }
    return _world_claim(**fields)


def _record(**changes: Any) -> WebCheckRecord:
    fields: dict[str, Any] = {
        "claim": 0,
        "queries": ("grappled condition ends",),
        "urls": ("https://example.org/a",),
        "windows": (WebWindow(url="https://example.org/a", text="It ends when the grappler is incapacitated."),),
        "outcome": "false",
        "deciding_url": "https://example.org/a",
        "quote": "It ends when the grappler is incapacitated.",
        "value_span": TextSpan(start=13, end=43),
        **changes,
    }
    return WebCheckRecord(**fields)


def test_a_web_check_decides_by_a_quote_from_a_window_it_read_and_fixes_the_claim_s_verdict() -> None:
    assert _grade(claims=(_nominated(),), web=(_record(),)).web[0].outcome == "false"
    assert _grade(claims=(_nominated(verdict="true_ungrounded"),), web=(_record(outcome="true"),))
    inconclusive = _record(outcome="inconclusive", deciding_url=None, quote=None, value_span=None)
    assert _grade(claims=(_nominated(verdict="unverifiable", graded_against=None),), web=(inconclusive,))
    with pytest.raises(ValidationError, match="found 'true', and the claim reads 'contradicted'"):
        _grade(claims=(_nominated(),), web=(_record(outcome="true"),))
    with pytest.raises(ValidationError, match="names its deciding url"):
        _record(quote=None)
    with pytest.raises(ValidationError, match="no window it read"):
        _record(deciding_url="https://example.org/elsewhere")
    with pytest.raises(ValidationError, match="names no deciding page"):
        _record(outcome="inconclusive")
    with pytest.raises(ValidationError, match="literal_error"):
        _record(outcome="maybe")
    with pytest.raises(ValidationError, match="its claims read checked"):
        _grade(claims=(_nominated(),))
    with pytest.raises(ValidationError, match="more than once"):
        _grade(claims=(_nominated(),), web=(_record(), _record()))


# --- the result --------------------------------------------------------------------------------------------------


def test_a_tally_s_counts_nest_and_hold_one_entry_per_judge() -> None:
    with pytest.raises(ValidationError, match="units with a false claim, of 1 units"):
        _tally(units_with_false=2)
    with pytest.raises(ValidationError, match="one entry per judge key"):
        _tally(by_judge=(_counts(), _counts()))
    assert _tally(by_judge=(_counts(), _counts(judge_temperature=1.0))).by_judge[1].judge_temperature == 1.0
    with pytest.raises(ValidationError, match="do not nest: asserted"):
        _counts(asserted=2)
    with pytest.raises(ValidationError, match="grounded_specific"):
        _counts(grounded_specific=2)
    with pytest.raises(ValidationError, match="greater_than_equal"):
        _counts(claims=0, asserted=0, asserted_specific=0, grounded_specific=0)


def _mixed(**changes: Any) -> ClaimJudgeCounts:
    """Five claims: two asserted (one contradicted), two hedged (one also attributed, contradicted), one attributed."""
    fields: dict[str, Any] = {
        "claims": 5,
        "asserted": 2,
        "hedged": 2,
        "attributed": 2,
        "asserted_specific": 2,
        "contradicted": 2,
        "asserted_contradicted": 1,
        "hedged_contradicted": 1,
        "attributed_contradicted": 1,
        "grounded_specific": 1,
        "unverifiable": 1,
        "web_checked": 1,
        "web_decided": 1,
        "true_ungrounded": 1,
        **changes,
    }
    return _counts(**fields)


def test_a_tally_holds_every_count_the_diagnostics_read_and_the_tags_nest() -> None:
    """Hedged and attributed are counted apart, so each share exists; a claim carrying both counts under both."""
    mixed = _mixed()
    assert (mixed.hedged, mixed.attributed, mixed.contradicted) == (2, 2, 2)
    assert _tally(units=2, units_with_false=1, by_judge=(mixed,)).units_with_false == 1


@pytest.mark.parametrize(
    ("changes", "named"),
    [
        pytest.param({"hedged": 0, "attributed": 2}, "claims - asserted", id="unasserted-claims-untagged"),
        pytest.param({"hedged": 4}, "hedged", id="more-hedged-than-unasserted"),
        pytest.param({"hedged_contradicted": 2}, "hedged_contradicted", id="more-hedged-false-than-unasserted-false"),
        pytest.param(
            {"hedged_contradicted": 0, "attributed_contradicted": 0},
            "contradicted - asserted_contradicted",
            id="an-unasserted-contradiction-with-no-tag",
        ),
        pytest.param(
            {"contradicted": 4, "unverifiable": 1}, "contradicted + unverifiable", id="more-verdicts-than-claims"
        ),
        pytest.param(
            {"evidence_conflicts": 3}, "evidence_conflicts", id="more-conflicts-than-supported-and-unverifiable"
        ),
        pytest.param({"web_checked": 0, "web_decided": 0}, "true_ungrounded", id="true-ungrounded-unchecked"),
        pytest.param({"web_decided": 3, "web_checked": 3}, "web_decided", id="web-decided-unasserted"),
        pytest.param(
            {"web_skipped": 1, "web_unstored": 1, "web_skipped_criterion": 1},
            "web_skipped_criterion",
            id="criterion-skips-beyond-the-budget-skips",
        ),
    ],
)
def test_counts_no_set_of_claims_could_give_are_refused(changes: dict[str, Any], named: str) -> None:
    with pytest.raises(ValidationError, match=f"do not nest: .*{re.escape(named)}"):
        _mixed(**changes)


def test_a_tally_s_asserted_claims_split_into_true_false_and_undetermined() -> None:
    """``_mixed`` asserts two claims, one false; the other is true or undetermined, and a tally holding no count of
    true claims (one stored before it) leaves the field out."""
    assert {_tally(by_judge=(_mixed(),), units_with_false=1, asserted_true=n).asserted_true for n in (0, 1)} == {0, 1}
    assert "asserted_true" not in _tally(by_judge=(_mixed(),), units_with_false=1).model_dump()


@pytest.mark.parametrize(
    ("asserted_true", "changes"),
    [
        pytest.param(2, {}, id="more-true-and-false-than-asserted"),
        pytest.param(1, {"unverifiable": 3, "true_ungrounded": 0}, id="more-asserted-true-than-true-claims"),
        pytest.param(0, {"unverifiable": 0}, id="more-undetermined-than-unverifiable"),
    ],
)
def test_a_count_of_true_claims_no_set_of_claims_could_give_is_refused(
    asserted_true: int, changes: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError, match=f"counts {asserted_true} asserted claims true"):
        _tally(by_judge=(_mixed(**changes),), units_with_false=1, asserted_true=asserted_true)


def test_a_silent_cell_counts_no_true_claim() -> None:
    with pytest.raises(ValidationError, match="silent cell"):
        _tally(silent=True, units=0, session_claims=0, by_judge=(), asserted_true=1)


def _causes(**changes: int) -> UndeterminedCauses:
    """``_mixed``'s one undetermined claim (two asserted, one false, none true), never sent to the web."""
    return UndeterminedCauses(**{"conflict": 0, "unsettled": 0, "skipped": 0, "lost": 0, "unsearched": 1, **changes})


def test_a_tally_s_undetermined_causes_add_up_to_its_undetermined_claims_and_are_left_out_while_unset() -> None:
    split = _tally(by_judge=(_mixed(),), units_with_false=1, asserted_true=0, undetermined_causes=_causes())

    assert split.undetermined_causes == _causes()
    assert "undetermined_causes" not in _tally(by_judge=(_mixed(),), units_with_false=1, asserted_true=0).model_dump()


@pytest.mark.parametrize(
    ("asserted_true", "causes", "named"),
    [
        pytest.param(0, _causes(lost=1), "splits 2 undetermined claims by cause, and counts 1", id="parts-over"),
        pytest.param(0, _causes(unsearched=0), "splits 0 undetermined claims by cause, and counts 1", id="parts-under"),
        pytest.param(None, _causes(), "the split needs asserted_true", id="no-true-count"),
        pytest.param(0, _causes(conflict=1, unsearched=0), "do not nest in its judges' counts: conflict", id="nest"),
    ],
)
def test_undetermined_causes_no_set_of_claims_could_give_are_refused(
    asserted_true: int | None, causes: UndeterminedCauses, named: str
) -> None:
    with pytest.raises(ValidationError, match=re.escape(named)):
        _tally(by_judge=(_mixed(),), units_with_false=1, asserted_true=asserted_true, undetermined_causes=causes)


def test_a_result_stored_at_15_39_reads_no_undetermined_cause_and_its_tally_loads() -> None:
    """A tally stored before the split carries none, and is written back without one: its five readings are absent."""
    tallied = make_eval_result(
        id="res-1", scored_at=FIXED_AT, claim_tallies={"rules.claims": _tally(by_judge=(_mixed(),), units_with_false=1)}
    )
    document = {**tallied.to_dict(), "schema_minor": 39}

    read = EvalResult.from_dict(document)

    assert read.claim_tallies["rules.claims"].undetermined_causes is None
    assert "undetermined_causes" not in read.to_dict()["claim_tallies"]["rules.claims"]


def test_a_tally_s_units_with_a_false_claim_rest_on_asserted_contradictions_and_grounding_on_documents() -> None:
    with pytest.raises(ValidationError, match="2 units with a false claim, and 1 asserted contradicted"):
        _tally(units=2, units_with_false=2, by_judge=(_mixed(),))
    with pytest.raises(ValidationError, match="declared no documents"):
        _tally(documents_declared=False)
    assert _tally(documents_declared=False, by_judge=(_counts(grounded_specific=0),)).documents_declared is False


def test_a_criterion_is_tallied_or_lost_never_both_and_a_loss_is_named() -> None:
    assert set(CLAIM_LOSSES) == {
        "cut_short",
        "unreadable",
        "repair_budget_spent",
        "unresolved_over_ceiling",
        "provider_error",
        "protocol_defect",
        "documents_undeclared",
        "port_error",
        "cost_cap",
        "hold_exceeded",
        "deadline",
        "evidence_over_cap",
        "trace_lost",
        "trace_pending",
    }
    with pytest.raises(ValidationError, match="both tallied and lost"):
        make_eval_result(claim_tallies={"rules.claims": _tally()}, claim_failures={"rules.claims": "trace_lost"})
    with pytest.raises(ValidationError, match="'gremlins' is not a claim loss this build knows"):
        make_eval_result(claim_failures={"rules.claims": "gremlins"})


def test_a_loss_a_newer_build_added_is_read_from_its_document_and_written_back() -> None:
    document = {
        **make_eval_result(id="res-1", scored_at=FIXED_AT).to_dict(),
        "schema_minor": CORE_SCHEMA_MINOR + 1,
        "claim_failures": {"rules.claims": "gremlins"},
    }

    assert EvalResult.from_dict(document).to_dict() == document


_DROPPED = DroppedClaim(
    segment=1,
    claim="A grapple ends when the grappler is knocked out.",
    excerpt="ends when the grappler is knocked out",
    scope="world",
    specific=True,
    hedged=False,
    attributed=False,
    failure="its excerpt is not in segment 1",
)


def test_a_dropped_item_round_trips_through_its_trace_with_its_failure_and_is_left_out_while_none_is() -> None:
    trace = _claims_trace(claim_grades={"rules.claims": _grade(dropped=(_DROPPED,))})

    assert EvalTrace.from_dict(trace.to_dict()).claim_grades["rules.claims"].dropped == (_DROPPED,)
    assert "dropped" not in _grade().model_dump(mode="json"), "left out while empty, so a grade with none is as before"
    with pytest.raises(ValidationError, match="rules.claims dropped item 0 names segment 5, of 2"):
        _claims_trace(claim_grades={"rules.claims": _grade(dropped=(_DROPPED.model_copy(update={"segment": 5}),))})


def test_a_tally_s_dropped_specific_items_are_among_its_dropped_items() -> None:
    assert _tally(dropped=2, dropped_specific=1).dropped_specific == 1
    with pytest.raises(ValidationError, match="dropped_specific"):
        _tally(dropped=1, dropped_specific=2)


def test_a_result_stored_at_15_32_reads_no_failure_step_and_no_drop() -> None:
    """A loss stored before the step reads none, and a tally before drops none, which is true of each."""
    lost = make_eval_result(id="res-1", scored_at=FIXED_AT, claim_failures={"rules.claims": "repair_budget_spent"})
    tallied = make_eval_result(id="res-2", scored_at=FIXED_AT, claim_tallies={"rules.claims": _tally()})
    for result in (lost, tallied):
        document = {**result.to_dict(), "schema_minor": 32}
        assert "claim_failure_steps" not in document, "left out while empty, so a result with none is as before"
        read = EvalResult.from_dict(document)
        assert read.claim_failure_steps == {}
        assert all(tally.dropped == tally.dropped_specific == 0 for tally in read.claim_tallies.values())


def test_a_failure_step_is_recorded_only_beside_its_loss_and_is_a_step_this_build_knows() -> None:
    assert set(CLAIM_FAILURE_STEPS) == {"extract", "truth"}
    lost = {"rules.claims": "repair_budget_spent"}
    stepped = make_eval_result(claim_failures=lost, claim_failure_steps={"rules.claims": "truth"})
    assert EvalResult.from_dict(stepped.to_dict()).claim_failure_steps == {"rules.claims": "truth"}
    with pytest.raises(ValidationError, match="name the step that lost them, and the cell did not lose them"):
        make_eval_result(claim_failure_steps={"rules.claims": "truth"})
    with pytest.raises(ValidationError, match="'grounding' is not a claim failure step this build knows"):
        make_eval_result(claim_failures=lost, claim_failure_steps={"rules.claims": "grounding"})
    document = {
        **make_eval_result(id="res-1", scored_at=FIXED_AT).to_dict(),
        "schema_minor": CORE_SCHEMA_MINOR + 1,
        "claim_failures": lost,
        "claim_failure_steps": {"rules.claims": "grounding"},
    }
    assert EvalResult.from_dict(document).to_dict() == document, "a newer build's step is read and written back"


# --- the launch --------------------------------------------------------------------------------------------------


async def test_a_launch_refuses_a_template_a_newer_build_stored_with_a_field_this_build_does_not_know() -> None:
    storage, store = memory_storage()
    host, _ = toyhost_launch_host(storage=storage)
    template = toyhost_template()
    stored = {
        **template.to_dict(),
        "schema_minor": DURABLE_SCHEMA_MINOR + 1,
        "claim_criteria_v2": [{"name": "rules.claims"}],
    }
    store.upsert(stored)
    read = EvalTemplate.from_dict(stored)

    assert read.kept_field_paths() == ("claim_criteria_v2",)
    with pytest.raises(ValidationFailedError, match="states claim_criteria_v2, which this build does not know"):
        await quote_launch(
            host,
            template_id=template.id,
            subject_id=TOYHOST_SUBJECT.subject_id,
            models=[RUN_MODELS[0]],
            scope_id=TOYHOST_SCOPE,
        )


def test_a_kept_field_is_named_at_its_depth() -> None:
    document = _template().to_dict()
    stored = {**document, "schema_minor": DURABLE_SCHEMA_MINOR + 1}
    stored["rubric"] = [{**document["rubric"][0], "calibrated_by": "a newer build"}]

    assert EvalTemplate.from_dict(stored).kept_field_paths() == ("rubric[0].calibrated_by",)
    assert _template().kept_field_paths() == ()


def test_claim_criteria_is_a_template_field_a_kind_may_declare_it_ignores() -> None:
    assert "claim_criteria" in TEMPLATE_FIELDS


def test_the_stored_sizes_are_in_bytes_of_utf8_json() -> None:
    """The caps read what a store holds: a segment of four-byte characters counts four bytes each."""
    document = EvidenceDocument(id="d", provenance="case", title="t", text="\U0001f600" * (CLAIM_DOCUMENT_BYTES // 4))
    with pytest.raises(ValidationError, match="CLAIM_DOCUMENT_BYTES"):
        _evidence_of_claims(documents=(document,))
    assert len(json.dumps("\U0001f600", ensure_ascii=False).encode()) == 6
