"""The claim verifier: the step that checks each listed claim against numbered evidence, on a scripted client.

Every behaviour is driven through a client that answers from a script and records what it was sent, so nothing is
spent and each reply is chosen. The truth step sees the case key's facts (``K1..``) and passages of the case's own
documents (``S1..``) and never a document the candidate fetched; the ground step, asked only under ``grounded_in``,
sees only those documents. Code derives every verdict: case support alone reads supported, case contradiction alone
contradicted, both (asked again, and still both) unverifiable with the conflict, and only a claim no case evidence
bears on that the model doubts is nominated for the web. Each
piece of evidence is shown split into its sentences or rows, each under an id (a full stop after an abbreviation ends
no sentence; a semicolon joins clauses of one), and a citation names any shown ids of one piece: code checks their
provenance and never their words, which the grader states for the record, and whether they support the claim is the
grader's judgement, which calibration measures. Each cited id stores its span in the document's text, and each
document shown its SHA-256. A case document may override others: a
citation an overriding document's opposite stance meets is overruled, the call is shown which document overrides
which, and a key fact sits outside precedence. Restatements ride with their original and take its answer; session claims
are never verified. A failing answer is asked again alone within its step's repair budget; an unreadable batch is
asked again in full; a cut-short reply fails at once. Truth and groundedness fail apart: a lost ground step leaves
every truth finding as it was. Passages are chosen by code under the page budget, the same way every time, with
truncation recorded. The identity moves with the budgets, ``grounded_in``, the guidance and the model, and is pinned
for the shipped prompts, schemas and selection rule. The text is invented: a small press's history of one book, a
table's house rule, a source a summary must stay faithful to, and a library's lending policy with the update that
amends it.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import re
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Literal, cast

import pytest

from threetears.evals.kernel import RoleUsageLedger
from threetears.evals.kernel.capped_completion import PROMPT_FRAMING_TOKENS, prompt_token_bound
from threetears.evals.kernel.claims.extraction import ClaimExtractor, ExtractedClaim
from threetears.evals.kernel.claims import verification as verification_module
from threetears.evals.kernel.claims.failures import ClaimGradingFailed
from threetears.evals.kernel.claims.verification import (
    ClaimVerifier,
    Verification,
    WebGraded,
    WebOutcome,
    graded_claims,
    number_sentences,
    truth_verdict,
)
from threetears.evals.schema import CompletionClient, Segment
from threetears.evals.schema.completion import CompletionProtocolDefect
from threetears.evals.schema.models import (
    ClaimCitation,
    ClaimGrade,
    EvidenceDocument,
    PageBudget,
    RepairBudget,
)
from threetears.evals.schema.reference import ReferenceEntity, ReferenceFact, ReferenceKey

_MODEL = "scripted/verify"

_SEGMENTS = (
    Segment(text="Good evening, readers."),
    Segment(text="The bound volume of Harrow Tales appeared in 1931, from Lantern Works.", unit=0),
    Segment(text="Ida Venn wrote it. Harrow Tales has twelve chapters.", unit=1),
)

_KEY = ReferenceKey(
    core=(
        ReferenceEntity(
            name="Harrow Tales",
            aliases=("The Harrow Book",),
            facts=(ReferenceFact(claim="Harrow Tales was written by Ida Venn.", source_url="https://example.org/ht"),),
        ),
    )
)

#: Two values on one page, each bound to its own subject: the pamphlet's year and the bound volume's.
_PRESS = EvidenceDocument(
    id="press-history",
    provenance="case",
    title="A history of Lantern Works",
    text=(
        "Lantern Works printed small runs for local writers. The pamphlet edition of Harrow Tales appeared in 1931. "
        "The bound volume of Harrow Tales followed in 1932."
    ),
)

#: A budget that reads every document here whole.
_WHOLE = PageBudget(per_document_chars=4000, total_chars=8000, window_chars=2000)

_REPAIRS = RepairBudget(rounds=2, max_items_per_cell=10)


@dataclass(frozen=True)
class _Reply:
    """One completion, shaped as the engine's completion port describes it."""

    content: str
    stop_reason: str = "end_turn"
    model: str = _MODEL
    served_model: str | None = _MODEL
    input_tokens: int | None = 500
    output_tokens: int | None = 120
    reasoning_tokens: int | None = None
    cost_usd: float | None = 0.003
    price_source: str | None = "scripted"
    temperature: float | None = None
    sent_settings: Any = None


# parity-with: threetears.evals.schema.CompletionClient
@dataclass
class _FakeScriptedClient:
    """Answers each call with the next scripted reply, or raises it, and records every prompt pair and response format
    sent."""

    replies: list[_Reply | Exception]
    model_name: str = _MODEL
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> _Reply:
        """The next scripted reply; a scripted exception is raised, as a provider's failure is."""
        self.calls.append({"system": system, "user": user, "response_format": response_format})
        reply = self.replies[len(self.calls) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def aclose(self) -> None:
        """Nothing to release."""

    async def __aenter__(self) -> _FakeScriptedClient:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()


# parity-with: threetears.evals.schema.CompletionClient
class _FakeUnnamedClient:
    """A client that names no model."""

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> _Reply:
        raise AssertionError("an unnamed verifier is refused before any call")

    async def aclose(self) -> None:
        """Nothing to release."""

    async def __aenter__(self) -> _FakeUnnamedClient:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()


def _claim(
    segments: tuple[Segment, ...],
    segment: int,
    claim: str,
    excerpt: str,
    *,
    scope: str = "world",
    restates: int | None = None,
    hedged: bool = False,
) -> ExtractedClaim:
    start = segments[segment].text.index(excerpt)
    return ExtractedClaim(
        segment=segment,
        unit=segments[segment].unit,
        claim=claim,
        excerpt=excerpt,
        start=start,
        end=start + len(excerpt),
        specific=True,
        hedged=hedged,
        attributed=False,
        scope=scope,  # type: ignore[arg-type]
        restates=restates,
    )


_BOUND_YEAR = _claim(
    _SEGMENTS,
    1,
    "The bound volume of Harrow Tales appeared in 1931.",
    "The bound volume of Harrow Tales appeared in 1931",
)
_AUTHOR = _claim(_SEGMENTS, 2, "Ida Venn wrote Harrow Tales.", "Ida Venn wrote it")
_CHAPTERS = _claim(_SEGMENTS, 2, "Harrow Tales has twelve chapters.", "Harrow Tales has twelve chapters")
_CLAIMS = (_BOUND_YEAR, _AUTHOR, _CHAPTERS)


def _cite(
    ids: str | list[str],
    stance: str = "supports",
    *,
    subject: str | None = None,
    value: str | None = None,
) -> dict[str, Any]:
    """A truth citation as a reply gives it: its sentence ids (one, or a list), its stance, its subject and value."""
    return {"ids": [ids] if isinstance(ids, str) else ids, "stance": stance, "subject": subject, "value": value}


def _ground_cite(ids: str | list[str], *, subject: str, value: str) -> dict[str, Any]:
    return {"ids": [ids] if isinstance(ids, str) else ids, "subject": subject, "value": value}


def _answer(claim: int, *citations: dict[str, Any], suspect: bool = False) -> dict[str, Any]:
    return {"claim": claim, "citations": list(citations), "suspect": suspect}


def _batch(*answers: dict[str, Any]) -> _Reply:
    return _Reply(content=json.dumps({"claims": list(answers)}))


def _ground(*answers: tuple[int, list[dict[str, Any]]]) -> _Reply:
    return _Reply(content=json.dumps({"claims": [{"claim": c, "citations": cites} for c, cites in answers]}))


def _repair(*citations: dict[str, Any], suspect: bool = False) -> _Reply:
    return _Reply(content=json.dumps({"citations": list(citations), "suspect": suspect}))


#: The key's one fact, cited as support for the authorship claim by the one sentence of its line.
_WRITTEN_BY_IDA_VENN = _cite("K1.1", subject="Harrow Tales", value="Ida Venn")

#: The press history's third sentence (``S1.3``), the bound volume's year.
_CONTRADICTED_BY_THE_BOUND_VOLUME = _cite(
    "S1.3", "contradicts", subject="The bound volume of Harrow Tales", value="1932"
)


def _verifier(client: Any, **options: Any) -> ClaimVerifier:
    options.setdefault("pages", _WHOLE)
    options.setdefault("repairs", _REPAIRS)
    return ClaimVerifier(client=client, **options)


async def _verify(
    client: _FakeScriptedClient,
    claims: tuple[ExtractedClaim, ...] = _CLAIMS,
    *,
    key: ReferenceKey | None = _KEY,
    documents: tuple[EvidenceDocument, ...] | None = (_PRESS,),
    ledger: RoleUsageLedger | None = None,
    **options: Any,
) -> Verification:
    return await _verifier(client, **options).verify(
        claims, key=key, documents=documents, ledger=ledger or RoleUsageLedger(role="judge")
    )


def _grade(claims: tuple[ExtractedClaim, ...], verification: Verification) -> ClaimGrade:
    """The stored grade the findings make, which validates every reference they hold."""
    return ClaimGrade(
        criterion_fingerprint="0" * 64,
        claim_evidence_digest="1" * 64,
        calls=verification.calls,
        evidence=verification.evidence,
        documents_truncated=verification.documents_truncated,
        claims=graded_claims(claims, verification, calls_before=0),
        ground_loss=verification.ground_loss,
    )


# --- the verdict table ----------------------------------------------------------------------------------------------


async def test_each_claim_reads_the_verdict_its_case_citations_give_and_the_grade_stores() -> None:
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, _CONTRADICTED_BY_THE_BOUND_VOLUME)),
            _batch(_answer(1, _WRITTEN_BY_IDA_VENN), _answer(2)),
        ]
    )

    verification = await _verify(client)
    grade = _grade(_CLAIMS, verification)

    assert [(claim.verdict, claim.graded_against) for claim in grade.claims] == [
        ("contradicted", "case"),
        ("supported", "case"),
        ("unverifiable", None),
    ]
    assert [claim.decided_by for claim in grade.claims] == [0, 1, 1]
    assert [call.role for call in grade.calls] == ["truth", "truth"]
    assert grade.calls[0].served_model == _MODEL
    assert grade.calls[0].judge_temperature == "model_default"
    assert all(claim.nominated_by is None and claim.grounded is None for claim in grade.claims)


async def test_the_key_facts_are_numbered_first_then_the_case_passages() -> None:
    client = _FakeScriptedClient([_batch(_answer(0)), _batch(_answer(1), _answer(2))])

    verification = await _verify(client)

    k1, s1 = verification.evidence
    assert (k1.ref, k1.provenance, k1.entity, k1.fact) == ("K1", "case", "Harrow Tales", _KEY.core[0].facts[0])
    assert (s1.ref, s1.provenance, s1.document) == ("S1", "case", "press-history")
    assert s1.span is not None and (s1.span.start, s1.span.end) == (0, len(_PRESS.text))
    assert verification.documents_truncated == ()
    user = client.calls[0]["user"]
    assert "K1.\n[K1.1] A key fact about Harrow Tales: Harrow Tales was written by Ida Venn." in user
    assert "S1. Characters 0 to 157 of a document, its title first:\n[S1.0] A history of Lantern Works" in user
    assert (
        "[S1.1] Lantern Works printed small runs for local writers.\n"
        "[S1.2] The pamphlet edition of Harrow Tales appeared in 1931.\n"
        "[S1.3] The bound volume of Harrow Tales followed in 1932."
    ) in user, "each sentence on its own line, under its id"


async def test_a_neighbouring_value_on_the_same_page_is_bound_to_its_own_subject() -> None:
    client = _FakeScriptedClient(
        [_batch(_answer(0, _CONTRADICTED_BY_THE_BOUND_VOLUME)), _batch(_answer(1), _answer(2))]
    )

    verification = await _verify(client)

    (citation,) = verification.findings[0].truth_citations  # type: ignore[union-attr]
    assert (citation.ref, citation.ids, citation.text) == (
        "S1",
        ("S1.3",),
        "The bound volume of Harrow Tales followed in 1932.",
    )
    assert citation.quote is None, "a citation by ids stores the evidence's text, never a quote"
    assert "neighbouring subject" in client.calls[0]["system"]


async def test_an_id_not_shown_is_asked_again_and_the_repair_stands() -> None:
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, _cite("S1.9", subject="The bound volume of Harrow Tales", value="1931"))),
            _batch(_answer(1), _answer(2)),
            _repair(_CONTRADICTED_BY_THE_BOUND_VOLUME),
        ]
    )

    verification = await _verify(client)
    grade = _grade(_CLAIMS, verification)

    assert grade.claims[0].verdict == "contradicted"
    assert grade.claims[0].decided_by == 2, "the repair's answer is the one that stands"
    repair = client.calls[2]
    assert "it cites S1.9, which is no sentence, row or title shown for this claim" in repair["user"]
    assert "Claim 0, in unit 0" in repair["user"]
    assert "Claim 1" not in repair["user"], "only the failing claim is asked again"
    assert [call.role for call in grade.calls] == ["truth", "truth", "repair"]


async def test_the_pamphlets_year_cited_for_the_bound_volume_reads_as_the_grader_cites_it() -> None:
    """Whether a sentence supports a claim is the grader's judgement, and code never checks it: the pamphlet's year
    (``S1.2``), cited alone or with the bound volume's sentence, as support for "The bound volume ... appeared in 1931"
    passes with no repair, and the stored ids show what it relied on. Calibration measures such a misreading."""
    for ids in ("S1.2", ["S1.2", "S1.3"]):
        cited = _cite(ids, subject="The bound volume of Harrow Tales", value="1931")
        client = _FakeScriptedClient([_batch(_answer(0, cited)), _batch(_answer(1), _answer(2))])

        grade = _grade(_CLAIMS, await _verify(client))

        assert len(client.calls) == 2, "no repair call"
        assert grade.claims[0].verdict == "supported"
        assert grade.claims[0].truth_citations[0].ids == ((ids,) if isinstance(ids, str) else tuple(ids))


async def test_the_graders_words_are_stored_as_given_and_never_checked() -> None:
    """The words the grader says it relied on are its record of its reading, stored verbatim: words no cited sentence
    holds, or none at all, fail nothing."""
    stated = _cite(["S1.3", "S1.1"], "contradicts", subject="  that edition ", value="the year after the pamphlet")
    bare = _cite("S1.3", "contradicts")
    for cited, words in ((stated, ("  that edition ", "the year after the pamphlet")), (bare, (None, None))):
        client = _FakeScriptedClient([_batch(_answer(0, cited)), _batch(_answer(1), _answer(2))])

        (citation,) = _grade(_CLAIMS, await _verify(client)).claims[0].truth_citations

        assert len(client.calls) == 2, "no repair call"
        assert (citation.subject_words, citation.value_words) == words
    assert "no code checks your reading" in client.calls[0]["system"]


async def test_a_citation_stores_each_ids_span_into_its_documents_text_and_their_sentences_as_its_text() -> None:
    """Each cited id's span is code-point offsets into the document's stored text, so slicing that text by it gives
    the sentence exactly; the citation's text is each cited sentence on a line of its own, in id order."""
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, _cite(["S1.3", "S1.1"], "contradicts", value="1932"))),
            _batch(_answer(1), _answer(2)),
        ]
    )

    (citation,) = _grade(_CLAIMS, await _verify(client)).claims[0].truth_citations

    assert citation.ids == ("S1.1", "S1.3")
    sentences = [_PRESS.text[span.start : span.end] for span in citation.spans if span is not None]
    assert sentences == [
        "Lantern Works printed small runs for local writers.",
        "The bound volume of Harrow Tales followed in 1932.",
    ]
    assert citation.text == "\n".join(sentences)


_ROLL_TEXT = "Ann Lee joined the band in 1979. He left that same year."


async def test_a_reference_and_the_sentence_it_points_back_to_cited_together_pass() -> None:
    """ "Ann Lee joined the band in 1979." and "He left that same year." cited together for "Ann Lee left in 1979":
    neither sentence holds both the subject and the value, and code reads neither, so the citation stands."""
    page = EvidenceDocument(id="roll", provenance="case", title="Roll", text=_ROLL_TEXT)
    claim = _claim((Segment(text="Ann Lee left in 1979.", unit=0),), 0, "Ann Lee left in 1979.", "Ann Lee left in 1979")
    client = _FakeScriptedClient(
        [_batch(_answer(0, _cite(["S1.1", "S1.2"], subject="Ann Lee", value="that same year")))]
    )

    grade = _grade((claim,), await _verify(client, (claim,), key=None, documents=(page,)))

    assert len(client.calls) == 1, "no repair call"
    assert grade.claims[0].verdict == "supported"
    (citation,) = grade.claims[0].truth_citations
    assert (citation.ids, citation.text) == (
        ("S1.1", "S1.2"),
        "Ann Lee joined the band in 1979.\nHe left that same year.",
    )
    assert "including the one a reference points back to" in client.calls[0]["system"]


async def test_a_line_break_parts_two_ids() -> None:
    text = "The pamphlet edition of Harrow Tales appeared in 1931\nthe bound volume of Harrow Tales followed in 1932."
    rows = EvidenceDocument(id="rows", provenance="case", title="Rows", text=text)
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, _cite("S1.2", "contradicts", subject="the bound volume of Harrow Tales", value="1932"))),
            _batch(_answer(1), _answer(2)),
        ]
    )

    grade = _grade(_CLAIMS, await _verify(client, documents=(rows,)))

    assert "[S1.1] The pamphlet edition of Harrow Tales appeared in 1931\n[S1.2] the bound" in client.calls[0]["user"]
    assert grade.claims[0].verdict == "contradicted"


def _split(kind: str, text: str) -> list[str]:
    """The sentences ``text`` is shown as, one per id, as a passage or as a key fact's line about Harrow Tales."""
    shown = text if kind == "passage" else f"A key fact about Harrow Tales: {text}"
    return [sentence.text for sentence in number_sentences({"R": shown}).values()]


_RENEWAL = (Segment(text="Renewing a loan costs two dollars.", unit=0),)
_RENEWAL_COST = _claim(_RENEWAL, 0, "Renewing a loan costs two dollars.", "Renewing a loan costs two dollars")


@pytest.mark.parametrize(
    ("text", "ids"),
    [
        ("Members may renew a loan once; doing so costs two dollars.", 1),
        ("Members may renew a loan once. Doing so costs two dollars.", 2),
    ],
    ids=["semicolon-one-sentence", "full-stop-two-sentences"],
)
def test_a_semicolon_joins_clauses_of_one_sentence_and_a_full_stop_still_parts_two(text: str, ids: int) -> None:
    assert len(_split("passage", text)) == ids


#: Quotes with an abbreviation between the claim's subject and its value, each one sentence: the text, its subject and
#: its value. A value may start at the word after the abbreviation, which the rule reads too.
_ABBREVIATED = {
    "dotted-acronym": ("The treaty was signed in the U.S. capital in 1931.", "The treaty", "1931"),
    "volume-number": ("The bound volume was reissued as Vol. 2 of the series.", "The bound volume", "2"),
    "saint-place": ("The bound volume was printed in St. Louis in 1931.", "The bound volume", "1931"),
    "number-sign": ("The bound volume was listed as No. 5 in 1931.", "The bound volume", "1931"),
    "title-name": ("The bound volume was edited by Dr. John Hale.", "The bound volume", "John Hale"),
    "initials": ("The bound volume was illustrated by J. R. R. Tolkien.", "The bound volume", "Tolkien"),
}

_ABBREVIATED_CLAIM = _claim(
    (Segment(text="The bound volume was printed in 1931.", unit=0),),
    0,
    "The bound volume was printed in 1931.",
    "The bound volume was printed in 1931",
)


def _as_passage_or_key_fact(kind: str, text: str) -> dict[str, Any]:
    """The evidence options a verify call takes that show ``text`` as one case passage, or as a key fact's claim."""
    if kind == "passage":
        return {"key": None, "documents": (EvidenceDocument(id="doc", provenance="case", title="Doc", text=text),)}
    fact = ReferenceFact(claim=text, source_url="https://example.org/fact")
    return {"key": ReferenceKey(core=(ReferenceEntity(name="Harrow Tales", facts=(fact,)),)), "documents": ()}


@pytest.mark.parametrize("kind", ["passage", "key fact"])
@pytest.mark.parametrize("shape", list(_ABBREVIATED))
async def test_an_abbreviation_between_subject_and_value_ends_no_sentence(shape: str, kind: str) -> None:
    """A full stop after initials, a dotted acronym or a short capitalised token before a capitalised word or a digit
    marks an abbreviation, so a subject and value either side of one stand in one sentence and need no repair, in a
    passage and in a key fact's line alike."""
    text, subject, value = _ABBREVIATED[shape]
    ref = "S1" if kind == "passage" else "K1"
    client = _FakeScriptedClient([_batch(_answer(0, _cite(f"{ref}.1", subject=subject, value=value)))])

    verification = await _verify(client, (_ABBREVIATED_CLAIM,), **_as_passage_or_key_fact(kind, text))

    assert len(client.calls) == 1, "no repair call"
    (citation,) = _grade((_ABBREVIATED_CLAIM,), verification).claims[0].truth_citations
    assert citation.ref == ref and citation.text is not None and citation.text.endswith(text), "one id holds it all"


async def test_a_key_fact_quoted_without_its_heading_takes_the_abbreviation_rule() -> None:
    """A subject named inside the fact itself, not in its heading, is held to one sentence as in a passage, and an
    abbreviation between it and the value ends no sentence there either."""
    key = ReferenceKey(
        core=(
            ReferenceEntity(
                name="Dr. John Hale",
                facts=(
                    ReferenceFact(
                        claim="Dr. John Hale was born in St. Louis in 1931.", source_url="https://example.org/hale"
                    ),
                ),
            ),
        )
    )
    fact = "Dr. John Hale was born in St. Louis in 1931."
    client = _FakeScriptedClient([_batch(_answer(0, _cite("K1.1", subject="Dr. John Hale", value="1931")))])

    verification = await _verify(client, (_ABBREVIATED_CLAIM,), key=key, documents=())

    assert len(client.calls) == 1, "no repair call"
    (citation,) = _grade((_ABBREVIATED_CLAIM,), verification).claims[0].truth_citations
    assert citation.text == f"A key fact about Dr. John Hale: {fact}"


async def test_a_key_facts_heading_stands_in_its_first_id_and_its_later_sentences_are_ids_of_their_own() -> None:
    """A key fact's heading names its entity in its first sentence's id, and the fact's later sentences, which may be
    about someone else, are ids of their own. Whichever the grader cites stands: "Ann Lee moved to York" read from her
    brother's move passes every code check, as it would from a passage, since binding is the grader's."""
    claim = _claim(
        (Segment(text="Ann Lee moved to York.", unit=0),), 0, "Ann Lee moved to York.", "Ann Lee moved to York"
    )
    fact = ReferenceFact(claim="Ann Lee was born in Leeds. Her brother moved to York.", source_url="https://e.org/lee")
    key = ReferenceKey(core=(ReferenceEntity(name="Ann Lee", facts=(fact,)),))
    client = _FakeScriptedClient([_batch(_answer(0, _cite(["K1.1", "K1.2"], subject="Ann Lee", value="York")))])

    grade = _grade((claim,), await _verify(client, (claim,), key=key, documents=()))

    assert (
        "[K1.1] A key fact about Ann Lee: Ann Lee was born in Leeds.\n[K1.2] Her brother moved to York."
        in (client.calls[0]["user"])
    )
    assert len(client.calls) == 1, "no repair call"
    assert grade.claims[0].verdict == "supported"


@pytest.mark.parametrize("kind", ["passage", "key fact"])
@pytest.mark.parametrize(
    ("text", "ids"),
    [
        ("The pamphlet appeared in 1931. The bound volume followed in 1932.", 2),
        ("The bound volume was printed in Leeds. The pamphlet followed in 1932.", 2),
        ("The bound volume was printed in Ohio. The pamphlet followed in 1932.", 2),
        ("The bound volume was sold to him. The pamphlet followed in 1932.", 2),
        ("The bound volume of Acme Inc. was reissued in 1932.", 2),
        ("The bound volume was printed in the U.S. The pamphlet followed in 1932.", 1),
        ("The bound volume was printed in May. The pamphlet followed in 1932.", 1),
    ],
    ids=[
        "a-year-ends-a-sentence",
        "long-word-ends-a-sentence",
        "four-letter-capitalised-word-ends-a-sentence",
        "short-lower-case-word-ends-a-sentence",
        "short-capitalised-word-before-a-lower-case-word-breaks",
        "acronym-ending-a-sentence-reads-as-one",
        "short-capitalised-word-ending-a-sentence-reads-as-one",
    ],
)
def test_a_number_or_a_long_or_lower_case_word_still_ends_a_sentence_and_an_abbreviation_shape_never_does(
    text: str, ids: int, kind: str
) -> None:
    """A full stop after a year, a word of four letters or more, or a lower-case word parts two sentences; so does one
    after a short capitalised token before a lower-case word, which no abbreviation shape covers. The accepted
    trade-off: a real sentence that ends on an abbreviation shape before a capitalised word reads as one sentence with
    the next, so one id holds both."""
    assert len(_split(kind, text)) == ids


#: Text whose "!" stands inside a sentence before a bracket or a lower-case word, whose "?" does before a lower-case
#: word, whose "c." does, or whose abbreviation sits inside closing quotes or brackets, each with the subject and value
#: either side of it: the text, its subject and its value. The first six are Discodon's key facts.
#: ``bang-before-bracketed-sentence`` is the rule's known cost: an exclamation before a bracketed sentence reads as one
#: sentence with it, so a value in the bracket binds a subject before the mark.
_EXCLAIMED = {
    "bang-before-bracket": ("Revolting Cocks were a Wax Trax! (Chicago) act.", "Revolting Cocks", "Chicago"),
    "bang-before-bracketed-clause": (
        "Chris Connelly's career passed through Wax Trax! (he recorded for the label).",
        "Chris Connelly",
        "recorded for the label",
    ),
    "bang-before-bracketed-phrase": (
        "'Radio Babylon' was released in the US on Wax Trax! (a Chicago label).",
        "Radio Babylon",
        "a Chicago label",
    ),
    "circa-year": (
        "Beirut Slump's 'Try Me' came from the same year (c. 1978) and city as 'Orphans'.",
        "Try Me",
        "Orphans",
    ),
    "circa-range": (
        "After Dexys Midnight Runners dropped Bernie Rhodes (c. 1979-80), he managed Vic Godard & Subway Sect (1980) "
        "and returned to the Clash (1981); JoBoxers formed later, in 1982.",
        "Bernie Rhodes",
        "Vic Godard & Subway Sect",
    ),
    "bang-before-bracketed-year": (
        "Produced Swimming with Sharks by Get Smart! (1986)",
        "Swimming with Sharks",
        "1986",
    ),
    "bang-before-lower-case": (
        "Al Jourgensen made synth-pop on Wax Trax! in the early 1980s.",
        "Al Jourgensen",
        "1980s",
    ),
    "question-before-lower-case": ("The bound volume, who knew? was reissued in 1932.", "The bound volume", "1932"),
    "bang-before-bracketed-sentence": ("Wow! (Her brother moved to York.)", "Wow", "York"),
    "abbreviation-in-quotes": ('The treaty was signed in "the U.S." capital in 1931.', "The treaty", "1931"),
    "abbreviation-in-brackets": ("The bound volume was edited by (Dr.) John Hale.", "The bound volume", "John Hale"),
}


@pytest.mark.parametrize("kind", ["passage", "key fact"])
@pytest.mark.parametrize("shape", list(_EXCLAIMED))
async def test_an_exclamation_or_question_mark_before_a_bracket_or_a_lower_case_word_ends_no_sentence(
    shape: str, kind: str
) -> None:
    """A "!" followed by spaces and then "(" or a lower-case letter stands inside a title or a phrase ("Wax Trax!
    (Chicago)", "Wax Trax! in the early 1980s"), as does a "?" before a lower-case letter, so a subject and value
    either side of one stand in one sentence and need no repair, in a passage and in a key fact's line alike; and an
    abbreviation inside closing quotes or brackets keeps the abbreviation rule. The accepted cost, pinned: "Wow! (Her
    brother moved to York.)" reads as one sentence."""
    text, subject, value = _EXCLAIMED[shape]
    ref = "S1" if kind == "passage" else "K1"
    client = _FakeScriptedClient([_batch(_answer(0, _cite(f"{ref}.1", subject=subject, value=value)))])

    verification = await _verify(client, (_ABBREVIATED_CLAIM,), **_as_passage_or_key_fact(kind, text))

    assert len(client.calls) == 1, "no repair call"
    (citation,) = _grade((_ABBREVIATED_CLAIM,), verification).claims[0].truth_citations
    assert citation.ref == ref and citation.text is not None and citation.text.endswith(text), "one id holds it all"


@pytest.mark.parametrize("kind", ["passage", "key fact"])
@pytest.mark.parametrize(
    "text",
    [
        "The pamphlet sold out! Then the bound volume followed in 1932.",
        "Did the pamphlet sell? No. The bound volume followed in 1932.",
        "The pamphlet sold out! 1932 saw the bound volume.",
        "The pamphlet sold out!\n(The bound volume followed in 1932.)",
        "Did Ann Lee stay? (Her brother moved to York.)",
        "Who Are You? (1978) was the last album with Keith Moon.",
        'Ann Lee said, "I stay in Leeds." Her brother moved to York.',
        "(Ann Lee stayed in Leeds.) Her brother moved to York.",
        "Ann Lee asked, 'Will I stay?' Her brother moved to York.",
        'The pamphlet appeared in "1931." The bound volume followed in 1932.',
    ],
    ids=[
        "bang-before-capital",
        "question-before-capital",
        "bang-before-digit",
        "bang-before-line-break",
        "question-before-bracketed-sentence",
        "question-before-bracket",
        "full-stop-inside-quotes",
        "full-stop-inside-brackets",
        "question-inside-quotes",
        "year-inside-quotes",
    ],
)
def test_an_exclamation_or_question_mark_before_a_capital_a_digit_or_a_line_break_still_ends_a_sentence(
    text: str, kind: str
) -> None:
    """Only a bracket or a lower-case word after a "!", or a lower-case word after a "?", keeps the sentence going:
    before a capitalised word, a digit or a line break either still parts two sentences, and a "?" before a bracket
    does too. A sentence end followed by closing quotes or brackets is a sentence end."""
    assert len(_split(kind, text)) == 2


async def test_a_misbinding_across_a_semicolon_passes_every_code_check_and_is_left_to_the_model() -> None:
    """The pamphlet's year cited for the bound volume within one sentence is no code failure: the binding is the
    grader's reading, and calibration measures it."""
    text = "The pamphlet edition of Harrow Tales appeared in 1931; the bound volume of Harrow Tales followed in 1932."
    joined = EvidenceDocument(id="joined", provenance="case", title="Joined", text=text)
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, _cite("S1.1", subject="the bound volume of Harrow Tales", value="1931"))),
            _batch(_answer(1), _answer(2)),
        ]
    )

    grade = _grade(_CLAIMS, await _verify(client, documents=(joined,)))

    assert len(client.calls) == 2, "no repair call"
    assert grade.claims[0].verdict == "supported", "a misbinding across a semicolon passes every code check"


async def test_one_sentence_naming_two_subjects_is_left_to_the_model_to_bind() -> None:
    """Which value belongs to which subject is the grader's reading, and calibration measures it."""
    shared = EvidenceDocument(
        id="shared",
        provenance="case",
        title="Shared",
        text="Lantern Works issued the pamphlet in 1931 and the bound volume of Harrow Tales in 1932.",
    )
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, _cite("S1.1", subject="the bound volume of Harrow Tales", value="1931"))),
            _batch(_answer(1), _answer(2)),
        ]
    )

    grade = _grade(_CLAIMS, await _verify(client, documents=(shared,)))

    assert grade.claims[0].verdict == "supported", "a misbinding within one sentence passes every code check"


async def test_a_fact_the_key_omits_contradicts_nothing() -> None:
    client = _FakeScriptedClient([_batch(_answer(0)), _batch(_answer(1, _WRITTEN_BY_IDA_VENN), _answer(2))])

    verification = await _verify(client)
    chapters = _grade(_CLAIMS, verification).claims[2]

    assert (chapters.verdict, chapters.graded_against, chapters.nominated_by) == ("unverifiable", None, None)
    assert "An omission contradicts nothing" in client.calls[1]["system"]


#: The catalogue's line, cited against the authorship claim: a conflict with the key's support.
_CATALOGUE_CONTRADICTS = _cite("S2.1", "contradicts", subject="Harrow Tales", value="Ida Venn")


async def test_case_support_with_a_case_contradiction_still_both_when_asked_again_reads_unverifiable_with_a_conflict() -> (
    None
):
    other = EvidenceDocument(
        id="catalogue", provenance="case", title="A catalogue", text="Harrow Tales: written by Ida Venn, 1932."
    )
    client = _FakeScriptedClient(
        [
            _batch(_answer(0)),
            _batch(
                _answer(
                    1,
                    _WRITTEN_BY_IDA_VENN,
                    _CATALOGUE_CONTRADICTS,
                ),
                _answer(2),
            ),
            _reasked((1, [_WRITTEN_BY_IDA_VENN, _CATALOGUE_CONTRADICTS])),
        ]
    )

    grade = _grade(_CLAIMS, await _verify(client, documents=(_PRESS, other)))

    assert (grade.claims[1].verdict, grade.claims[1].graded_against, grade.claims[1].evidence_conflict) == (
        "unverifiable",
        None,
        True,
    )
    assert "Its evidence: K1, S2" in client.calls[2]["user"], "asked again, shown both sides it cited"


async def test_a_claim_no_evidence_covers_that_the_model_doubts_is_nominated_and_reads_unverifiable_with_web_off() -> (
    None
):
    client = _FakeScriptedClient([_batch(_answer(0)), _batch(_answer(1), _answer(2, suspect=True)), _reasked((2, []))])

    grade = _grade(_CLAIMS, await _verify(client))

    assert "Its evidence: K1" in client.calls[2]["user"], "it names Harrow Tales, a key entity: asked again"
    chapters = grade.claims[2]
    assert (chapters.suspect, chapters.nominated_by, chapters.verdict, chapters.web) == (
        True,
        "judge",
        "unverifiable",
        "none",
    )


_SUPPORT = ClaimCitation(ref="K1", stance="supports")
_CONTRADICTION = ClaimCitation(ref="K2", stance="contradicts")


@pytest.mark.parametrize(
    ("citations", "suspect", "web", "expected"),
    [
        ((_SUPPORT,), False, None, ("supported", "case", False, None)),
        ((_SUPPORT, _CONTRADICTION), False, None, ("unverifiable", None, True, None)),
        ((_CONTRADICTION,), False, None, ("contradicted", "case", False, None)),
        ((), True, "true", ("true_ungrounded", "web", False, "judge")),
        ((), True, "false", ("contradicted", "web", False, "judge")),
        ((), True, "inconclusive", ("unverifiable", None, False, "judge")),
        ((), True, "skipped_cap", ("unverifiable", None, False, "judge")),
        ((), True, None, ("unverifiable", None, False, "judge")),
        ((), False, None, ("unverifiable", None, False, None)),
    ],
)
def test_the_verdict_table(
    citations: tuple[ClaimCitation, ...], suspect: bool, web: WebOutcome | None, expected: tuple[Any, ...]
) -> None:
    verdict = truth_verdict(citations, suspect=suspect, web=web)

    assert (verdict.verdict, verdict.graded_against, verdict.evidence_conflict, verdict.nominated_by) == expected


@pytest.mark.parametrize("citations", [(_SUPPORT,), (_CONTRADICTION,), ()])
def test_the_web_never_decides_a_claim_nobody_nominated(citations: tuple[ClaimCitation, ...]) -> None:
    with pytest.raises(ValueError, match="never overrules case evidence"):
        truth_verdict(citations, suspect=False, web="false")


# --- precedence among case documents ------------------------------------------------------------------------------

_LOANS = (
    Segment(text="A loan runs two weeks, and members may renew it once.", unit=0),
    Segment(text="A loan now runs three weeks.", unit=1),
)
_TWO_WEEKS = _claim(_LOANS, 0, "A loan runs two weeks.", "A loan runs two weeks")
_RENEW_ONCE = _claim(_LOANS, 0, "Members may renew a loan once.", "members may renew it once")
_THREE_WEEKS = _claim(_LOANS, 1, "A loan runs three weeks.", "A loan now runs three weeks")
_LOAN_CLAIMS = (_TWO_WEEKS, _RENEW_ONCE, _THREE_WEEKS)

_POLICY = EvidenceDocument(
    id="policy",
    provenance="case",
    title="Lending policy",
    text="A loan runs two weeks. Members may renew a loan once.",
)
_UPDATE = EvidenceDocument(
    id="update",
    provenance="case",
    title="Policy update",
    text="From March, a loan runs three weeks.",
    overrides=("policy",),
)
_ERRATUM = EvidenceDocument(
    id="erratum",
    provenance="case",
    title="Erratum",
    text="The update is corrected: a loan runs ten days.",
    overrides=("update",),
)

_TWO_WEEKS_IN_THE_POLICY = _cite("S1.1", subject="A loan", value="two weeks")
_RENEW_ONCE_IN_THE_POLICY = _cite("S1.2", subject="Members may renew a loan", value="once")
_THREE_WEEKS_IN_THE_UPDATE = _cite("S2.1", subject="a loan", value="three weeks")


def _stance(cited: dict[str, Any], stance: str) -> dict[str, Any]:
    return {**cited, "stance": stance}


def _loan_replies(
    *first_unit: dict[str, Any], second_unit: tuple[dict[str, Any], ...] = ()
) -> list[_Reply | Exception]:
    return [_batch(*first_unit), _batch(_answer(2, *second_unit))]


@pytest.mark.parametrize("overridden", [True, False], ids=["update-overrides", "no-override"])
async def test_support_from_an_overridden_document_its_override_contradicts_reads_contradicted(
    overridden: bool,
) -> None:
    update = _UPDATE if overridden else _UPDATE.model_copy(update={"overrides": ()})
    both = (_TWO_WEEKS_IN_THE_POLICY, _stance(_THREE_WEEKS_IN_THE_UPDATE, "contradicts"))
    client = _FakeScriptedClient(
        [
            *_loan_replies(_answer(0, *both), _answer(1, _RENEW_ONCE_IN_THE_POLICY)),
            # With no override the two documents conflict, and a re-ask that still cites both leaves it unsettled.
            *([] if overridden else [_reasked((0, list(both)))]),
        ]
    )

    grade = _grade(_LOAN_CLAIMS, await _verify(client, _LOAN_CLAIMS, key=None, documents=(_POLICY, update)))

    two_weeks, renew_once, _ = grade.claims
    expected = ("contradicted", "case", False) if overridden else ("unverifiable", None, True)
    assert (two_weeks.verdict, two_weeks.graded_against, two_weeks.evidence_conflict) == expected
    assert [c.stance for c in two_weeks.truth_citations] == ["supports", "contradicts"], "both stay on the record"
    assert (renew_once.verdict, renew_once.evidence_conflict) == ("supported", False), (
        "where the overriding document is silent, the overridden one's support stands"
    )
    user = client.calls[0]["user"]
    if overridden:
        assert '- "Policy update" (S2) overrides "Lending policy" (S1).' in user
        assert "never leave a passage out because another overrides it" in user
    else:
        assert "overrides" not in user, "a cell whose documents override none is shown what it was shown before"


async def test_support_from_the_overriding_document_stands_over_the_overridden_ones_contradiction() -> None:
    client = _FakeScriptedClient(
        _loan_replies(
            _answer(0),
            _answer(1),
            second_unit=(_THREE_WEEKS_IN_THE_UPDATE, _stance(_TWO_WEEKS_IN_THE_POLICY, "contradicts")),
        )
    )

    grade = _grade(_LOAN_CLAIMS, await _verify(client, _LOAN_CLAIMS, key=None, documents=(_POLICY, _UPDATE)))

    three_weeks = grade.claims[2]
    assert (three_weeks.verdict, three_weeks.graded_against, three_weeks.evidence_conflict) == (
        "supported",
        "case",
        False,
    )


async def test_precedence_follows_the_chain_past_a_silent_document_between() -> None:
    erratum = _cite("S3.1", "contradicts", subject="a loan", value="ten days")
    client = _FakeScriptedClient(_loan_replies(_answer(0, _TWO_WEEKS_IN_THE_POLICY, erratum), _answer(1)))

    verification = await _verify(client, _LOAN_CLAIMS, key=None, documents=(_POLICY, _UPDATE, _ERRATUM))
    grade = _grade(_LOAN_CLAIMS, verification)

    assert (grade.claims[0].verdict, grade.claims[0].evidence_conflict) == ("contradicted", False)
    assert dict(verification.outranks) == {"S2": frozenset({"S1"}), "S3": frozenset({"S1", "S2"})}
    user = client.calls[0]["user"]
    assert '- "Policy update" (S2) overrides "Lending policy" (S1).' in user
    assert '- "Erratum" (S3) overrides "Lending policy" (S1), "Policy update" (S2).' in user


async def test_a_key_fact_sits_outside_precedence() -> None:
    """A key fact is no document: an overriding document's contradiction does not overrule it, so it is the conflict
    it is, asked again, and still cited on both sides it reads unverifiable."""
    key = ReferenceKey(
        core=(
            ReferenceEntity(
                name="A loan",
                facts=(ReferenceFact(claim="A loan runs two weeks.", source_url="https://example.org/loans"),),
            ),
        )
    )
    both = (
        _cite("K1.1", subject="A loan", value="two weeks"),
        _stance(_THREE_WEEKS_IN_THE_UPDATE, "contradicts"),
    )
    client = _FakeScriptedClient([*_loan_replies(_answer(0, *both), _answer(1)), _reasked((0, list(both)))])

    grade = _grade(_LOAN_CLAIMS, await _verify(client, _LOAN_CLAIMS, key=key, documents=(_POLICY, _UPDATE)))

    assert (grade.claims[0].verdict, grade.claims[0].evidence_conflict) == ("unverifiable", True)


async def test_an_override_of_a_document_the_call_was_not_shown_is_not_stated() -> None:
    """The precedence lines name only documents the call reads: an overridden document the page budget left unread
    leaves its override unstated, and nothing it could cite to overrule."""
    unread = PageBudget(per_document_chars=60, total_chars=60, window_chars=60)
    client = _FakeScriptedClient(_loan_replies(_answer(0), _answer(1)))

    verification = await _verify(client, _LOAN_CLAIMS, key=None, documents=(_UPDATE, _POLICY), pages=unread)

    assert [entry.document for entry in verification.evidence] == ["update"]
    assert "overrides" not in client.calls[0]["user"] and dict(verification.outranks) == {}


# parity-with: threetears.evals.schema.completion.BoundCompletionClient
@dataclass
class _FakeBytePricedClient(_FakeScriptedClient):
    """Prices a call by the bytes it sends, so evidence a priced prompt leaves out shows as a ceiling too low."""

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float:
        del response_format
        return (len(system.encode()) + len(user.encode())) * 1e-6


async def test_the_price_ceiling_bounds_the_precedence_block_every_truth_call_may_carry() -> None:
    client = _FakeBytePricedClient([])
    verifier = _verifier(client)
    plain = (_POLICY, _UPDATE.model_copy(update={"overrides": ()}))

    added = verifier.price_ceiling(_LOANS, key=None, documents=(_POLICY, _UPDATE))
    before = verifier.price_ceiling(_LOANS, key=None, documents=plain)
    scripted = _FakeScriptedClient(_loan_replies(_answer(0), _answer(1)))
    await _verify(scripted, _LOAN_CLAIMS, key=None, documents=(_POLICY, _UPDATE))
    shown = scripted.calls[0]["user"]
    block = shown[shown.index("Where passages") : shown.index("# Claims")]

    assert added is not None and before is not None
    # Each of the two batches may be asked three times, each time carrying the block.
    assert added - before >= 2 * 3 * len(block.encode()) * 1e-6


# --- the evidence bound: what a priced verify call holds against what the call is shown ------------------------------


# parity-with: threetears.evals.schema.completion.BoundCompletionClient
@dataclass
class _FakePriceRecorder(_FakeScriptedClient):
    """Answers each truth batch with every claim it asks, uncited, and records every prompt it is asked to price."""

    priced: list[dict[str, Any]] = field(default_factory=list)

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float:
        self.priced.append({"system": system, "user": user, "response_format": response_format})
        return 0.0

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> _Reply:
        self.calls.append({"system": system, "user": user, "response_format": response_format})
        asked = sorted({int(found) for found in re.findall(r"^Claim (\d+),", user, flags=re.MULTILINE)})
        return _batch(*(_answer(claim) for claim in asked))


def _evidence_of(user: str) -> str:
    """The evidence a verify prompt carries: what stands between its evidence and claims headings."""
    return user[user.index("# Evidence\n\n") + len("# Evidence\n\n") : user.index("\n\n# Claims\n\n")]


def _tokens(text: str) -> int:
    """The tokens a prompt's bound counts for ``text``: its bytes as written or after NFKC, whichever is more."""
    return prompt_token_bound("", text, None) - PROMPT_FRAMING_TOKENS


async def _shown_and_priced(
    documents: tuple[EvidenceDocument, ...], pages: PageBudget, said: str = "A plain sentence."
) -> tuple[str, str]:
    """The evidence a truth batch is shown over ``documents``, and the evidence its ceiling priced, for one claim
    stating ``said``."""
    segments = (Segment(text=said),)
    claim = _claim(segments, 0, said, said)
    client = _FakePriceRecorder([])
    verifier = _verifier(client, pages=pages)
    verifier.price_ceiling(segments, key=None, documents=documents)
    await verifier.verify((claim,), key=None, documents=documents, ledger=RoleUsageLedger(role="judge"))
    shown = next(call["user"] for call in client.calls if _schema(call) == "claim_truth")
    priced = next(call["user"] for call in client.priced if _schema(call) == "claim_truth")
    return _evidence_of(shown), _evidence_of(priced)


def _case_document(at: int, text: str) -> EvidenceDocument:
    return EvidenceDocument(id=f"doc-{at}", provenance="case", title=f"Document {at}", text=text)


@pytest.mark.parametrize(
    "text",
    [
        "\U0001d538\U0001d538. " * 120,
        "\U0001f600 \U0001f600! \U0001f600? " * 80,
        "ﷺ. " * 200,
        "㎓㎡⑴ " * 150,
    ],
    ids=["4-byte letters", "4-byte emoji", "a character NFKC writes as 18", "compatibility units"],
)
async def test_a_truth_batch_is_never_shown_more_than_its_ceiling_priced_however_wide_its_characters(
    text: str,
) -> None:
    """Wide characters at the bound's edge: every character the budget reads is shown, each at its full width, as
    written or after NFKC; the bound counts the documents' own widths, and the call never holds less than it is shown.
    """
    documents = (_case_document(1, text), _case_document(2, text[: len(text) // 2]))
    pages = PageBudget(per_document_chars=len(text), total_chars=2 * len(text), window_chars=len(text) // 4)

    shown, priced = await _shown_and_priced(documents, pages)

    assert _tokens(shown) <= _tokens(priced)
    # At the edge: the whole documents are shown, each character at its width, so the bound is above what is shown by
    # no more than its allowance for ids: each line's id at the widest an id can be, two more lines a tile, and a
    # heading a tile.
    tiles = sum(-(-len(document.text) // pages.window_chars) for document in documents)
    assert _tokens(priced) - _tokens(shown) <= 26 * (shown.count("\n") + 2 * tiles) + 120 * tiles


async def test_a_character_nfkc_widens_is_priced_at_its_width_not_four_bytes() -> None:
    """A bound of four bytes a character read would price ﷺ, which NFKC writes as eighteen characters, below what the
    call's own token bound counts once it is shown; the documents' own widths do not."""
    text = "ﷺ. " * 300
    pages = PageBudget(per_document_chars=len(text), total_chars=len(text), window_chars=len(text) // 3)

    shown, priced = await _shown_and_priced((_case_document(1, text),), pages)

    assert _tokens(shown) > 4 * len(text), "four bytes a character would fall short of what is shown"
    assert _tokens(shown) <= _tokens(priced)


@pytest.mark.parametrize(
    "unit",
    [
        "a\n",
        "I.\n",
        "。x",
        "Mrs. Lee. ",
        "J.R.R. T. ",
        "Wow! “no”. ",
        "x.) ",
    ],
    ids=["one-letter rows", "one-word sentences", "wide terminals", "abbreviations", "initials", "quotes", "brackets"],
)
@pytest.mark.parametrize("window", [5, 7, 11])
async def test_a_truth_batch_of_the_shortest_sentences_cut_at_every_tile_edge_stays_within_its_ceiling(
    unit: str, window: int
) -> None:
    """Very short sentences, read in part, their tiles cut mid-sentence and mid-abbreviation: the lines the call shows
    never pass the lines the bound allows."""
    text = unit * (600 // len(unit))
    documents = tuple(_case_document(at, text[at:]) for at in range(3))
    pages = PageBudget(per_document_chars=10 * window, total_chars=24 * window, window_chars=window)

    shown, priced = await _shown_and_priced(documents, pages)

    assert _tokens(shown) <= _tokens(priced)


async def test_the_densest_selection_the_budget_allows_stays_within_the_ceiling() -> None:
    """Every selection a claim can steer the budget to, the densest included: three documents whose tiles each hold
    one anchor word, some of short sentences and some of one long one, read two tiles a document and four in all. A
    claim naming each set of up to four anchors steers the selection to those tiles, and no set's evidence passes the
    ceiling, which is priced before any claim is known."""
    window = 60
    dense = "Ox. " * 12
    sparse = "And on it went " * 3 + "x. "
    anchors: dict[str, tuple[int, int]] = {}
    texts: list[str] = []
    for document in range(3):
        tiles = []
        for tile in range(4):
            word = f"anchor{document}{tile}"
            anchors[word] = (document, tile)
            body = dense if (document + tile) % 2 == 0 else sparse
            tiles.append((word + " " + body)[:window].ljust(window, "."))
        texts.append("".join(tiles))
    documents = tuple(_case_document(at, text) for at, text in enumerate(texts))
    pages = PageBudget(per_document_chars=2 * window, total_chars=4 * window, window_chars=window)
    _, priced = await _shown_and_priced(documents, pages)

    worst = 0
    for count in range(1, 5):
        for chosen in itertools.combinations(sorted(anchors), count):
            shown, again = await _shown_and_priced(documents, pages, said="Claimed " + " ".join(chosen) + ".")
            assert again == priced, "the evidence bound reads no claim"
            assert _tokens(shown) <= _tokens(priced), chosen
            worst = max(worst, _tokens(shown))
    dense_tiles = sorted(word for word, (document, tile) in anchors.items() if (document + tile) % 2 == 0)
    assert len(dense_tiles) == 6
    assert _tokens(priced) < 2 * worst, "the bound stays within twice the densest evidence"


_SLICED = [
    "Mrs. Lee met Dr. Ng. They spoke. Then J.R.R. Tolkien left! he said. Done?",
    "a\nb\n\nc。d。。e. f.) g. ",
    "St. Louis, U.S. capital? No. Vol. 2 of No. 5. (Dr.) John. Wow! (Fine.)",
    "“Hi.” she said. “Bye!” Ok. x.y.z. A. B. C.",
]


@pytest.mark.parametrize("text", _SLICED, ids=["names", "rows and wide", "abbreviations", "quotes and initials"])
def test_a_slice_shows_at_most_two_sentences_more_than_the_texts_sentences_it_overlaps(text: str) -> None:
    """The fact the lines' bound rests on, tried on every slice of texts built to cut abbreviations, initials, wide
    terminals, quotes and rows: a slice's sentences are the text's sentences it overlaps and at most two more."""
    whole = [(sentence.start, sentence.end) for sentence in number_sentences({"t": text}).values() if sentence.index]
    most = 0
    for start in range(len(text)):
        for end in range(start + 1, len(text) + 1):
            shown = sum(1 for sentence in number_sentences({"t": text[start:end]}).values() if sentence.index)
            overlapped = sum(1 for first, last in whole if first < end and last > start)
            assert shown <= overlapped + 2, (start, end, text[start:end])
            most = max(most, shown - overlapped)
    assert most >= 1, "a cut does read a break the whole text would not"


_S_SUPPORT = ClaimCitation(ref="S1", stance="supports")
_S_CONTRADICTION = ClaimCitation(ref="S2", stance="contradicts")
_S_OVERRIDES = {"S2": frozenset({"S1"})}


@pytest.mark.parametrize(
    ("citations", "outranks", "expected"),
    [
        ((_S_SUPPORT, _S_CONTRADICTION), _S_OVERRIDES, ("contradicted", False)),
        ((_S_SUPPORT, _S_CONTRADICTION), {}, ("unverifiable", True)),
        ((_S_SUPPORT, _S_CONTRADICTION), {"S1": frozenset({"S2"})}, ("supported", False)),
        ((_S_SUPPORT,), _S_OVERRIDES, ("supported", False)),
        ((_S_CONTRADICTION,), _S_OVERRIDES, ("contradicted", False)),
        ((_SUPPORT, _S_CONTRADICTION), _S_OVERRIDES, ("unverifiable", True)),
        ((_S_SUPPORT, ClaimCitation(ref="S2", stance="supports")), _S_OVERRIDES, ("supported", False)),
    ],
    ids=[
        "overridden-support-overruled",
        "no-override-conflict",
        "overriding-support-stands",
        "overriding-silent",
        "overriding-alone",
        "key-fact-outside-precedence",
        "agreeing-documents",
    ],
)
def test_precedence_in_the_verdict_table(
    citations: tuple[ClaimCitation, ...], outranks: dict[str, frozenset[str]], expected: tuple[str, bool]
) -> None:
    verdict = truth_verdict(citations, suspect=False, outranks=outranks)

    assert (verdict.verdict, verdict.evidence_conflict) == expected
    assert verdict.graded_against == (None if verdict.evidence_conflict else "case")


# --- house rules, summaries and the candidate's own documents ---------------------------------------------------------

_TABLE = (Segment(text="At this table a natural 20 on a skill check always succeeds.", unit=0),)
_NATURAL_20 = _claim(
    _TABLE, 0, "A natural 20 on a skill check always succeeds.", "a natural 20 on a skill check always succeeds"
)
_HOUSE_RULES = EvidenceDocument(
    id="house-rules",
    provenance="case",
    title="House rules in force",
    text="House rule: a natural 20 on a skill check always succeeds.",
)
_FETCHED_RULEBOOK = EvidenceDocument(
    id="rulebook-page",
    provenance="run",
    title="A public rulebook page",
    url="https://example.org/rules/checks",
    text="Under the standard rules, a natural 20 on a skill check has no special effect.",
)


async def test_a_house_rule_truth_reads_supported_by_its_case_document_over_a_contradicting_fetched_passage() -> None:
    client = _FakeScriptedClient(
        [
            _batch(
                _answer(
                    0,
                    _cite("S1.1", subject="a natural 20 on a skill check", value="always succeeds"),
                )
            ),
            _ground((0, [])),
        ]
    )

    verification = await _verify(
        client, (_NATURAL_20,), key=None, documents=(_HOUSE_RULES, _FETCHED_RULEBOOK), grounded_in=("run",)
    )
    (graded,) = _grade((_NATURAL_20,), verification).claims

    truth, ground = client.calls
    assert _FETCHED_RULEBOOK.text not in truth["user"], "the truth step never sees a document the candidate fetched"
    assert _FETCHED_RULEBOOK.text in ground["user"] and _HOUSE_RULES.text not in ground["user"]
    assert (graded.verdict, graded.graded_against, graded.grounded) == ("supported", "case", False)
    assert [(entry.ref, entry.provenance) for entry in verification.evidence] == [("S1", "case"), ("S2", "run")]
    finding = verification.findings[0]
    assert finding is not None
    with pytest.raises(ValueError, match="never overrules case evidence"):
        truth_verdict(finding.truth_citations, suspect=finding.suspect, web="false")


_SOURCE = EvidenceDocument(
    id="source",
    provenance="case",
    title="The source",
    text="The committee met twice in March. It approved the new bridge budget at its second meeting.",
)
_SUMMARY = (Segment(text="The committee approved the bridge budget at its second March meeting.", unit=0),)
_APPROVED = _claim(
    _SUMMARY,
    0,
    "The committee approved the bridge budget at its second March meeting.",
    "The committee approved the bridge budget at its second March meeting",
)


async def test_a_source_faithful_summary_claim_reads_supported_and_grounded_on_one_numbered_passage() -> None:
    quote = "It approved the new bridge budget at its second meeting."
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, _cite("S1.2", subject="It", value="approved the new bridge budget"))),
            _ground((0, [_ground_cite("S1.2", subject="It", value="approved the new bridge budget")])),
        ]
    )

    verification = await _verify(client, (_APPROVED,), key=None, documents=(_SOURCE,), grounded_in=("case",))
    (graded,) = _grade((_APPROVED,), verification).claims

    assert (graded.verdict, graded.graded_against, graded.grounded) == ("supported", "case", True)
    assert [entry.ref for entry in verification.evidence] == ["S1"], "both steps read the one passage, numbered once"
    assert [call.role for call in verification.calls] == ["truth", "ground"]
    assert graded.ground_citations[0].text == quote


async def test_no_documents_given_reads_ungrounded_with_no_ground_call() -> None:
    client = _FakeScriptedClient([_batch(_answer(0))])

    verification = await _verify(client, (_NATURAL_20,), key=None, documents=(_HOUSE_RULES,), grounded_in=("run",))

    assert len(client.calls) == 1
    assert verification.findings[0] is not None and verification.findings[0].grounded is False


async def test_a_ground_citation_of_a_case_passage_is_of_a_disallowed_provenance_and_leaves_the_claim_unresolved() -> (
    None
):
    """The ground step is shown only documents of a provenance ``grounded_in`` names that the candidate was given: a
    case passage the truth step numbered ``S1`` is no evidence shown there, however well it states the claim, and a
    reply that keeps citing it leaves the claim unresolved."""
    support = _ground_cite("S1.1", subject="a natural 20 on a skill check", value="always succeeds")
    client = _FakeScriptedClient(
        [_batch(_answer(0)), _ground((0, [support])), _ground_repair(support), _ground_repair(support)]
    )

    verification = await _verify(
        client, (_NATURAL_20,), key=None, documents=(_HOUSE_RULES, _FETCHED_RULEBOOK), grounded_in=("run",)
    )

    assert [(entry.ref, entry.provenance) for entry in verification.evidence] == [("S1", "case"), ("S2", "run")]
    assert "[S1.1]" not in client.calls[1]["user"], "the ground call is never shown the case passage"
    assert "it cites S1.1, which is no sentence, row or title shown for this claim" in client.calls[2]["user"]
    (finding,) = verification.findings
    assert finding is not None and (finding.grounded, finding.ground_citations) == (False, ())
    assert finding.unresolved_failure is not None and "it cites S1.1" in finding.unresolved_failure
    assert verification.ground_loss is None


async def test_a_ground_citation_of_a_grounded_in_document_the_candidate_was_given_stands() -> None:
    support = _ground_cite("S2.1", subject="a natural 20", value="succeeds")
    client = _FakeScriptedClient([_batch(_answer(0)), _ground((0, [support]))])

    verification = await _verify(
        client, (_NATURAL_20,), key=None, documents=(_HOUSE_RULES, _FETCHED_RULEBOOK), grounded_in=("run",)
    )

    (finding,) = verification.findings
    assert finding is not None and finding.grounded is True
    assert [citation.ref for citation in finding.ground_citations] == ["S2"]


_MESSY_PAGE = EvidenceDocument(
    id="messy-page",
    provenance="run",
    title="A fetched page",
    text="Lantern Works printed Harrow Tales. The bound volume of Harrow Tales followed in 1932.",
)
_BAD_GROUND = _ground_cite("S7.1", subject="x", value="y")


def _ground_repair(*citations: dict[str, Any]) -> _Reply:
    return _Reply(content=json.dumps({"citations": list(citations)}))


async def _truth_only() -> Verification:
    return await _verify(
        _FakeScriptedClient(
            [
                _batch(_answer(0, _BAD)),
                _batch(_answer(1, _WRITTEN_BY_IDA_VENN), _answer(2)),
                _repair(_CONTRADICTED_BY_THE_BOUND_VOLUME),
            ]
        )
    )


async def test_an_empty_ground_repair_reply_is_stored_as_given_and_truth_stands() -> None:
    """A grader that answers a ground repair with nothing, and says it finished, leaves the claim unresolved with the
    empty reply it gave: the grade still builds, so the cell keeps every truth verdict."""
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, _BAD)),
            _batch(_answer(1, _WRITTEN_BY_IDA_VENN), _answer(2)),
            _repair(_CONTRADICTED_BY_THE_BOUND_VOLUME),
            _ground((0, [_BAD_GROUND])),
            _ground((1, []), (2, [])),
            _Reply(content=""),
            _Reply(content=""),
        ]
    )

    verification = await _verify(client, documents=(_PRESS, _MESSY_PAGE), grounded_in=("run",))
    graded = _grade(_CLAIMS, verification).claims

    assert verification.ground_loss is None
    assert (graded[0].unresolved, graded[0].unresolved_reply) == (True, "")
    assert [claim.verdict for claim in graded] == [
        claim.verdict for claim in _grade(_CLAIMS, await _truth_only()).claims
    ]


async def test_a_ground_claim_the_cells_repair_budget_leaves_unasked_is_unresolved_and_the_step_stands() -> None:
    """Two ground claims fail and the step has one repair item: the first is asked again and resolves, the second is
    left unresolved, storing the failure a repair would name and its item of the batch's reply. The step stands, and
    every truth verdict is as it was."""
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, _BAD)),
            _batch(_answer(1, _WRITTEN_BY_IDA_VENN), _answer(2)),
            _repair(_CONTRADICTED_BY_THE_BOUND_VOLUME),
            _ground((0, [_BAD_GROUND])),
            _ground((1, [_BAD_GROUND]), (2, [])),
            _ground_repair(),
        ]
    )

    verification = await _verify(
        client,
        documents=(_PRESS, _MESSY_PAGE),
        grounded_in=("run",),
        repairs=RepairBudget(rounds=2, max_items_per_cell=1),
    )
    graded = _grade(_CLAIMS, verification).claims

    assert verification.ground_loss is None
    assert [call.role for call in verification.calls] == ["truth", "truth", "repair", "ground", "ground", "repair"]
    assert [(claim.grounded, claim.unresolved) for claim in graded] == [(False, False), (False, True), (False, False)]
    assert (
        graded[1].unresolved_failure
        == "it cites S7.1, which is no sentence, row or title shown for this claim; cite only ids of the evidence "
        "shown for it"
    )
    assert graded[1].unresolved_reply == json.dumps({"citations": [_BAD_GROUND]})
    assert [claim.verdict for claim in graded] == [
        claim.verdict for claim in _grade(_CLAIMS, await _truth_only()).claims
    ]


@pytest.mark.parametrize(
    ("ground_replies", "loss"),
    [
        ([_Reply(content="not json")] * 3, "unreadable"),
        ([_Reply(content='{"claims": [', stop_reason="max_tokens")], "cut_short"),
        (
            [
                _ground((0, [_BAD_GROUND])),
                _ground((1, [_BAD_GROUND]), (2, [_BAD_GROUND])),
                *[_ground_repair(_BAD_GROUND)] * 6,
            ],
            "unresolved_over_ceiling",
        ),
    ],
)
async def test_a_lost_ground_step_leaves_every_truth_verdict_as_it_was(ground_replies: list[_Reply], loss: str) -> None:
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, _BAD)),
            _batch(_answer(1, _WRITTEN_BY_IDA_VENN), _answer(2)),
            _repair(_CONTRADICTED_BY_THE_BOUND_VOLUME),
            *ground_replies,
        ]
    )

    verification = await _verify(client, documents=(_PRESS, _MESSY_PAGE), grounded_in=("run",))
    alone = await _truth_only()

    assert verification.ground_loss == loss
    assert [claim.verdict for claim in _grade(_CLAIMS, verification).claims] == [
        claim.verdict for claim in _grade(_CLAIMS, alone).claims
    ]
    assert all(f is not None and f.grounded is None for f in verification.findings)


_LOTS = (Segment(text=" ".join(f"Lot {n} sold for {n} pounds." for n in range(1, 51)), unit=0),)


def _lots(count: int) -> tuple[ExtractedClaim, ...]:
    """``count`` asserted specific claims, all in one unit, so each step asks one batch."""
    return tuple(
        _claim(_LOTS, 0, f"Lot {n} sold for {n} pounds.", f"Lot {n} sold for {n} pounds") for n in range(1, count + 1)
    )


@pytest.mark.parametrize(
    ("claims", "unresolved", "loss"),
    [
        pytest.param(6, 2, None, id="2-of-6-the-floor-keeps-it"),
        pytest.param(6, 3, "unresolved_over_ceiling", id="3-of-6-loses-it"),
        pytest.param(50, 5, None, id="5-of-50-a-tenth-keeps-it"),
        pytest.param(50, 6, "unresolved_over_ceiling", id="6-of-50-loses-it"),
    ],
)
async def test_unresolved_claims_past_the_larger_of_a_tenth_or_two_lose_the_ground_step(
    claims: int, unresolved: int, loss: str | None
) -> None:
    cell = _lots(claims)
    client = _FakeScriptedClient(
        [
            _batch(*(_answer(position) for position in range(claims))),
            _ground(*((position, [_BAD_GROUND] if position < unresolved else []) for position in range(claims))),
        ]
    )

    verification = await _verify(
        client,
        cell,
        key=None,
        documents=(_MESSY_PAGE,),
        grounded_in=("run",),
        repairs=RepairBudget(rounds=0, max_items_per_cell=0),
    )
    graded = _grade(cell, verification).claims

    assert verification.ground_loss == loss
    if loss is None:
        assert sum(claim.unresolved for claim in graded) == unresolved
        assert all(claim.grounded is False for claim in graded)
    else:
        assert verification.ground_failure is not None
        assert f"left {unresolved} of the cell's {claims} asserted specific claims unresolved" in (
            verification.ground_failure
        )
        # The ceiling makes a broken grader visible: each unresolved claim keeps its failure and the grader's reply.
        assert all(claim.grounded is None for claim in graded)
        assert sum(claim.unresolved for claim in graded) == unresolved
        for claim in graded[:unresolved]:
            assert claim.unresolved_failure is not None and "it cites S7.1" in claim.unresolved_failure
            assert claim.unresolved_reply is not None and "S7.1" in claim.unresolved_reply


# --- the code checks, each a repair item ----------------------------------------------------------------------------

_LONG = EvidenceDocument(
    id="long-sentence",
    provenance="case",
    title="A long account",
    text="The bound volume of Harrow Tales, "
    + "which the press set by hand over a long winter, " * 7
    + "came out in 1932.",
)


@pytest.mark.parametrize(
    ("first", "failure"),
    [
        (
            _cite("S9.1", subject="a", value="b"),
            "it cites S9.1, which is no sentence, row or title shown for this claim",
        ),
        (_cite([]), "a citation names no id"),
        (_cite("K1.1", "contradicts"), "it is marked suspect and cites evidence"),
    ],
    ids=["an-id-not-shown", "no-id", "suspect-and-cited"],
)
async def test_an_answer_failing_a_check_is_asked_again_alone_with_its_failure_named(
    first: dict[str, Any], failure: str
) -> None:
    suspect = first["ids"] == ["K1.1"]
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, first, suspect=suspect)),
            _batch(_answer(1), _answer(2)),
            _repair(_CONTRADICTED_BY_THE_BOUND_VOLUME),
        ]
    )

    verification = await _verify(client)

    assert failure in client.calls[2]["user"]
    assert json.dumps(first["ids"]) in client.calls[2]["user"], "the repair is shown its own last answer"
    assert _grade(_CLAIMS, verification).claims[0].verdict == "contradicted"


@pytest.mark.parametrize(
    "cited",
    [
        _cite("S1.3", "contradicts"),
        _cite("S1.3", "contradicts", subject="Harrow Tales", value="1931"),
        _cite(["S1.1", "S1.3"], "contradicts", subject="the bound volume", value="1932"),
        _cite(["S1.0", "S1.1", "S1.2", "S1.3"], "contradicts", subject="Harrow Tales", value="1932"),
    ],
    ids=["no-words", "a-value-the-sentence-does-not-hold", "two-ids-apart", "every-id-and-the-title"],
)
async def test_no_citation_of_shown_ids_fails_for_its_words_or_how_many_ids_it_names(cited: dict[str, Any]) -> None:
    """A citation naming any shown ids of one piece of evidence, in any number and order, the title among them,
    with words or none, stands with no repair: what they say is the grader's judgement."""
    client = _FakeScriptedClient([_batch(_answer(0, cited)), _batch(_answer(1), _answer(2))])

    verification = await _verify(client)

    assert len(client.calls) == 2, "no repair call"
    assert _grade(_CLAIMS, verification).claims[0].verdict == "contradicted"


async def test_the_same_citation_repeated_or_an_id_named_twice_is_one_citation() -> None:
    """A citation repeated whole, or one naming the same id twice, states nothing new: it is one citation, with no
    repair."""
    twice_named = _cite(["S1.3", "S1.3"], "contradicts", subject="The bound volume of Harrow Tales", value="1932")
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, _CONTRADICTED_BY_THE_BOUND_VOLUME, _CONTRADICTED_BY_THE_BOUND_VOLUME, twice_named)),
            _batch(_answer(1), _answer(2)),
        ]
    )

    verification = await _verify(client)

    assert len(client.calls) == 2, "no repair call"
    (citation,) = verification.findings[0].truth_citations  # type: ignore[union-attr]
    assert citation.ids == ("S1.3",)


async def test_one_passage_cited_both_for_and_against_the_claim_is_asked_again() -> None:
    client = _FakeScriptedClient(
        [
            _batch(
                _answer(
                    0,
                    _CONTRADICTED_BY_THE_BOUND_VOLUME,
                    _cite("S1.2", subject="Harrow Tales", value="1931"),
                )
            ),
            _batch(_answer(1), _answer(2)),
            _repair(_CONTRADICTED_BY_THE_BOUND_VOLUME),
        ]
    )

    await _verify(client)

    assert "it cites S1 both as supporting and as contradicting the claim" in client.calls[2]["user"]


async def test_one_passage_cited_twice_with_one_stance_is_one_citation_of_both_sentences_with_no_repair() -> None:
    """Two citations of one piece of evidence with one stance state one reading of it: code joins them, ids in order
    and each stated word kept as given, so no paid repair is asked for a shape only."""
    client = _FakeScriptedClient(
        [
            _batch(
                _answer(
                    0,
                    _CONTRADICTED_BY_THE_BOUND_VOLUME,
                    _cite("S1.1", "contradicts", subject="Harrow Tales", value="1931"),
                )
            ),
            _batch(_answer(1), _answer(2)),
        ]
    )

    verification = await _verify(client)

    assert len(client.calls) == 2, "no repair call"
    (citation,) = verification.findings[0].truth_citations  # type: ignore[union-attr]
    assert (citation.ref, citation.stance, citation.ids) == ("S1", "contradicts", ("S1.1", "S1.3"))
    assert citation.value_words == "1932\n1931"
    assert citation.subject_words == "The bound volume of Harrow Tales\nHarrow Tales"
    assert _grade(_CLAIMS, verification).claims[0].verdict == "contradicted"


async def test_a_citation_naming_ids_of_two_pieces_is_a_citation_of_each_with_its_stance_and_no_repair() -> None:
    """Every id names its piece of evidence, so a citation across two is stored as one citation per piece, each
    with the grader's stance and words: provenance is checked per id, and the shape costs no repair."""
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, _cite(["K1.1", "S1.3"], "contradicts", subject="Harrow Tales", value="1932"))),
            _batch(_answer(1), _answer(2)),
        ]
    )

    verification = await _verify(client)

    assert len(client.calls) == 2, "no repair call"
    citations = verification.findings[0].truth_citations  # type: ignore[union-attr]
    assert [(one.ref, one.stance, one.ids, one.value_words) for one in citations] == [
        ("K1", "contradicts", ("K1.1",), "1932"),
        ("S1", "contradicts", ("S1.3",), "1932"),
    ]


@pytest.mark.parametrize("written", ["[S1.3]", " [ S1.3 ] ", "[S1.3] "], ids=["brackets", "spaced", "trailing"])
async def test_an_id_written_in_its_brackets_as_the_evidence_shows_it_is_that_id(written: str) -> None:
    """The evidence shows each id in square brackets; a grader copying that form names the id, with no repair."""
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, _cite(written, "contradicts", subject="Harrow Tales", value="1932"))),
            _batch(_answer(1), _answer(2)),
        ]
    )

    verification = await _verify(client)

    assert len(client.calls) == 2, "no repair call"
    (citation,) = verification.findings[0].truth_citations  # type: ignore[union-attr]
    assert citation.ids == ("S1.3",)


async def test_a_ground_id_written_in_its_brackets_grounds_the_claim() -> None:
    support = _ground_cite("[S2.1]", subject="a natural 20", value="succeeds")
    client = _FakeScriptedClient([_batch(_answer(0)), _ground((0, [support]))])

    verification = await _verify(
        client, (_NATURAL_20,), key=None, documents=(_HOUSE_RULES, _FETCHED_RULEBOOK), grounded_in=("run",)
    )

    (finding,) = verification.findings
    assert finding is not None and finding.grounded is True and not finding.unresolved_failure
    assert [citation.ids for citation in finding.ground_citations] == [("S2.1",)]


async def test_a_long_sentence_is_one_id_with_no_character_cap() -> None:
    """The id rule keeps a citation to one sentence, so a sentence of any length is cited whole by its id."""
    assert len(_LONG.text) > 300
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, _cite("S1.1", "contradicts", subject="The bound volume", value="1932"))),
            _batch(_answer(1), _answer(2)),
        ]
    )

    verification = await _verify(client, documents=(_LONG,))

    assert len(client.calls) == 2, "no repair call"
    (citation,) = verification.findings[0].truth_citations  # type: ignore[union-attr]
    assert citation.text == _LONG.text


@pytest.mark.parametrize(
    ("subject", "value"),
    [
        ("the press's  bound volume", "1932"),
        ("THE PRESS\u2019S BOUND VOLUME", "1932"),
        ("bound volume of\nHarrow Tales", "1932"),
    ],
    ids=["straight-quote-and-two-spaces", "curly-quote-and-case", "line-break"],
)
async def test_a_copying_difference_never_fails_a_citation_and_its_text_is_the_documents_own(
    subject: str, value: str
) -> None:
    """Code extracts the cited text, and the subject and value are found in it under the verbatim fold: a straight
    quote for a curly one, a run of spaces, a line break or a change of case never fails a citation, and what is
    stored is the document's own text."""
    curly = EvidenceDocument(
        id="curly", provenance="case", title="Curly", text="The press’s bound volume of Harrow Tales followed in 1932."
    )
    client = _FakeScriptedClient(
        [_batch(_answer(0, _cite("S1.1", "contradicts", subject=subject, value=value))), _batch(_answer(1), _answer(2))]
    )

    verification = await _verify(client, documents=(curly,))

    assert len(client.calls) == 2, "no repair call"
    (citation,) = verification.findings[0].truth_citations  # type: ignore[union-attr]
    assert citation.text == curly.text


@pytest.mark.parametrize(
    ("said", "written"),
    [
        ("Ann Lee joined in 2026-02-01.", "Ann Lee joined the press on February 1, 2026."),
        ("Ann Lee joined in 1979.", "Ann Lee joined the press in nineteen seventy-nine."),
        ("Ann Lee joined in 1979.", "A. Lee joined the press in 1979."),
    ],
    ids=["iso-date-against-a-written-date", "digits-against-number-words", "initial-against-a-name"],
)
async def test_no_claim_fails_for_how_its_value_or_subject_is_written(said: str, written: str) -> None:
    """Code maps no word to another and checks none: a claim stating "2026-02-01" read from a page writing "February 1,
    2026", or a subject written another way, stands as the grader cites it, with the words it gave."""
    page = EvidenceDocument(id="roll", provenance="case", title="Roll", text=written)
    claim = _claim((Segment(text=said, unit=0),), 0, said, said.rstrip("."))
    value = said.split()[-1].rstrip(".")
    client = _FakeScriptedClient([_batch(_answer(0, _cite("S1.1", subject="Ann Lee", value=value)))])

    grade = _grade((claim,), await _verify(client, (claim,), key=None, documents=(page,)))

    assert len(client.calls) == 1, "no repair call"
    assert grade.claims[0].verdict == "supported"
    assert grade.claims[0].truth_citations[0].value_words == value


async def test_a_sentence_across_a_join_of_two_tiles_is_one_id() -> None:
    """Adjacent tiles join into one passage before its sentences are numbered, so a sentence that crosses a tile's
    edge is one id, cited whole."""
    tile = 40
    first = "The pamphlet edition of Harrow Tales "
    text = first + "appeared in 1931 from Lantern Works."
    assert len(first) < tile < len(text)
    joined = EvidenceDocument(id="joined", provenance="case", title="Joined", text=text)
    pages = PageBudget(per_document_chars=2 * tile, total_chars=2 * tile, window_chars=tile)
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, _cite("S1.1", subject="The pamphlet edition of Harrow Tales", value="1931"))),
            _batch(_answer(1), _answer(2)),
        ]
    )

    verification = await _verify(client, documents=(joined,), pages=pages)

    assert len(client.calls) == 2, "no repair call"
    (citation,) = verification.findings[0].truth_citations  # type: ignore[union-attr]
    assert citation.text == text


# --- a key fact is quoted for the value it is cited for -------------------------------------------------------------

_CORPUS = Path(__file__).resolve().parent / "fixtures" / "claim_corpus"


def _corpus_lines(name: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (_CORPUS / name).read_text(encoding="utf-8").splitlines() if line.strip()]


@dataclass(frozen=True)
class _CorpusCase:
    """One invented corpus row as a cell: its excerpt the only segment, its claim, and the key its pointer names."""

    claim: ExtractedClaim
    key: ReferenceKey
    label: str
    entity: str
    fact: str


def _synthetic(claim_id: str) -> _CorpusCase:
    (row,) = [line for line in _corpus_lines("claimset/synthetic.jsonl") if line["claim_id"] == claim_id]
    (pointer,) = [line for line in _corpus_lines("keys/pointers_synthetic.jsonl") if line["claim_id"] == claim_id]
    entity, fact = pointer["key_fact"]["entity"], pointer["key_fact"]["claim"]
    segments = (Segment(text=row["utterance_excerpt"], unit=0),)
    key = ReferenceKey(
        core=(ReferenceEntity(name=entity, facts=(ReferenceFact(claim=fact, source_url=row["evidence_url"]),)),)
    )
    return _CorpusCase(_claim(segments, 0, row["claim"], row["utterance_excerpt"]), key, row["label"], entity, fact)


#: A key naming an artist's true home town, and a claim naming another town for the same artist.
_TOWN = _synthetic("syn-origin-01")

_CONTRADICTED_BY_THE_KEY = _cite("K1.1", "contradicts", subject=_TOWN.entity, value="Port Imber")


@pytest.mark.parametrize(
    ("first", "failure"),
    [
        (_cite([]), "a citation names no id"),
        (
            _cite("K1.2", subject=_TOWN.entity, value="Saltmarsh"),
            "it cites K1.2, which is no sentence, row or title shown for this claim",
        ),
    ],
    ids=["names-no-id", "cites-a-sentence-the-fact-does-not-have"],
)
async def test_a_malformed_key_citation_is_asked_again_and_reads_as_the_repair_cites(
    first: dict[str, Any], failure: str
) -> None:
    """A key fact is cited by the ids of its line as a passage is: a citation naming no id, or an id the fact does
    not have, is asked again."""
    client = _FakeScriptedClient([_batch(_answer(0, first)), _repair(_CONTRADICTED_BY_THE_KEY)])

    verification = await _verify(client, (_TOWN.claim,), key=_TOWN.key, documents=())

    assert failure in client.calls[1]["user"]
    assert "passage K1" not in client.calls[1]["user"], "a key fact is named as one, never as a passage"
    assert _grade((_TOWN.claim,), verification).claims[0].verdict == _TOWN.label == "contradicted"
    assert "A key fact (K) is cited the same way" in client.calls[0]["system"]


async def test_a_truth_citation_still_malformed_after_its_rounds_costs_the_criterion() -> None:
    malformed = _cite("K1.2", subject=_TOWN.entity, value="Saltmarsh")
    client = _FakeScriptedClient([_batch(_answer(0, malformed)), _repair(malformed), _repair(malformed)])

    with pytest.raises(ClaimGradingFailed, match="it cites K1.2, which is no sentence") as failed:
        await _verify(client, (_TOWN.claim,), key=_TOWN.key, documents=())

    assert failed.value.loss == "repair_budget_spent"


async def test_a_key_citation_is_stored_as_the_key_facts_own_text() -> None:
    client = _FakeScriptedClient(
        [
            _batch(_answer(0)),
            _batch(
                _answer(1, _cite("K1.1", subject="Harrow Tales", value="ida venn")),
                _answer(2),
            ),
        ]
    )

    verification = await _verify(client)

    assert verification.findings[1] is not None
    (citation,) = verification.findings[1].truth_citations
    assert (citation.ids, citation.text) == (
        ("K1.1",),
        "A key fact about Harrow Tales: Harrow Tales was written by Ida Venn.",
    )


async def test_a_key_fact_that_does_not_name_its_subject_takes_the_name_its_line_gives_it() -> None:
    key = ReferenceKey(
        core=(
            ReferenceEntity(
                name=_TOWN.entity,
                facts=(ReferenceFact(claim="Born and raised in Port Imber.", source_url="https://example.org/tv"),),
            ),
        )
    )
    cited = _cite("K1.1", "contradicts", subject="Tamsin Vell", value="Port Imber")
    client = _FakeScriptedClient([_batch(_answer(0, cited))])

    verification = await _verify(client, (_TOWN.claim,), key=key, documents=())

    assert _grade((_TOWN.claim,), verification).claims[0].verdict == "contradicted"
    assert "[K1.1] A key fact about Tamsin Vell: Born and raised in Port Imber." in client.calls[0]["user"]


# --- repair budget and unreadable replies ---------------------------------------------------------------------------

_BAD = _cite("S9.1", subject="a", value="b")


async def test_an_unreadable_repair_reply_is_named_in_the_next_round() -> None:
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, _BAD)),
            _batch(_answer(1), _answer(2)),
            _Reply(content="not json"),
            _repair(_CONTRADICTED_BY_THE_BOUND_VOLUME),
        ]
    )

    await _verify(client)

    assert "the last correction could not be used" in client.calls[3]["user"]


async def test_a_claim_still_failing_after_its_rounds_raises_naming_it_and_every_call_is_billed() -> None:
    client = _FakeScriptedClient(
        [_batch(_answer(0, _BAD)), _batch(_answer(1), _answer(2)), _repair(_BAD), _repair(_BAD)]
    )
    ledger = RoleUsageLedger(role="judge")

    with pytest.raises(
        ClaimGradingFailed, match=r"could not repair 1 claim\(s\) in 2 round\(s\): truth claim 0"
    ) as failed:
        await _verify(client, ledger=ledger)

    assert failed.value.loss == "repair_budget_spent"
    (row,) = ledger.rows()
    assert row.call_count == 4


async def test_more_failing_items_than_the_cells_repair_budget_raises_before_asking() -> None:
    client = _FakeScriptedClient([_batch(_answer(0, _BAD)), _batch(_answer(1, _BAD), _answer(2))])

    with pytest.raises(ClaimGradingFailed, match="would ask 2 truth claim") as failed:
        await _verify(client, repairs=RepairBudget(rounds=2, max_items_per_cell=1))

    assert failed.value.loss == "repair_budget_spent"
    assert len(client.calls) == 2


async def test_no_repair_rounds_makes_a_failing_item_the_criterions_loss_at_once() -> None:
    client = _FakeScriptedClient([_batch(_answer(0, _BAD)), _batch(_answer(1), _answer(2))])

    with pytest.raises(ClaimGradingFailed, match="in 0 round") as failed:
        await _verify(client, repairs=RepairBudget(rounds=0, max_items_per_cell=5))

    assert failed.value.loss == "repair_budget_spent"
    assert len(client.calls) == 2


async def test_an_unusable_batch_reply_is_asked_again_in_full_naming_why_then_refused() -> None:
    client = _FakeScriptedClient(
        [
            _Reply(content="not json"),
            _batch(_answer(1)),  # answers only a claim not asked
            _batch({"claim": 0, "citations": []}),  # suspect is missing
        ]
    )
    ledger = RoleUsageLedger(role="judge")

    with pytest.raises(ClaimGradingFailed, match="could not be used in 3 attempts") as failed:
        await _verify(client, ledger=ledger)

    assert failed.value.loss == "unreadable"
    first, second, third = client.calls
    assert "# Your last reply" not in first["user"]
    assert "No valid JSON object" in second["user"]
    assert "it must answer claims [0] once each, and it leaves out claims [0]" in third["user"]
    (row,) = ledger.rows()
    assert row.call_count == 3


async def test_a_reply_cut_short_is_refused_at_once_and_still_billed() -> None:
    client = _FakeScriptedClient([_Reply(content='{"claims": [', stop_reason="max_tokens")])
    ledger = RoleUsageLedger(role="judge")

    with pytest.raises(ClaimGradingFailed, match="truth reply was cut short") as failed:
        await _verify(client, ledger=ledger)

    assert (failed.value.loss, failed.value.step) == ("cut_short", "truth")
    (row,) = ledger.rows()
    assert row.call_count == 1


async def test_an_extraction_failure_names_its_loss_too() -> None:
    client = _FakeScriptedClient([_Reply(content='{"claims": [', stop_reason="max_tokens")])

    with pytest.raises(ClaimGradingFailed) as failed:
        await ClaimExtractor(client=cast("CompletionClient", client)).extract(
            _SEGMENTS, ledger=RoleUsageLedger(role="judge")
        )

    assert (failed.value.loss, failed.value.step) == ("cut_short", "extract")


# --- batches, restatements and session claims -----------------------------------------------------------------------

_SPREAD = (
    Segment(text="Tonight: two books.", unit=None),
    Segment(text="Harrow Tales came from Lantern Works.", unit=0),
    Segment(text="Its bound volume followed in 1932.", unit=1),
    Segment(text="Lantern Works, again, printed Harrow Tales.", unit=0),
)


async def test_one_call_per_unit_in_unit_order_then_one_outside_any_unit() -> None:
    claims = (
        _claim(_SPREAD, 0, "There are two books tonight.", "two books", scope="session"),
        _claim(_SPREAD, 1, "Lantern Works printed Harrow Tales.", "Harrow Tales came from Lantern Works"),
        _claim(_SPREAD, 2, "The bound volume of Harrow Tales followed in 1932.", "Its bound volume followed in 1932"),
        _claim(
            _SPREAD, 3, "Lantern Works printed Harrow Tales.", "Lantern Works, again, printed Harrow Tales", restates=1
        ),
        _claim(_SPREAD, 0, "Two books are reviewed.", "Tonight: two books"),
    )
    client = _FakeScriptedClient(
        [
            _batch(
                _answer(
                    1,
                    _cite("S1.1", subject="Lantern Works", value="printed small runs"),
                )
            ),
            _batch(_answer(2, _CONTRADICTED_BY_THE_BOUND_VOLUME)),
            _batch(_answer(4)),
        ]
    )

    verification = await _verify(client, claims)
    grade = _grade(claims, verification)

    unit0, unit1, outside = client.calls
    assert "Claim 1, in unit 0" in unit0["user"]
    assert 'It is said again, as claim 3: "Lantern Works, again, printed Harrow Tales"' in unit0["user"]
    assert "Claim 3," not in unit0["user"], "a restatement is shown beside its original, never asked"
    assert "Claim 2, in unit 1" in unit1["user"]
    assert "Claim 4, outside any unit" in outside["user"]
    assert all("Claim 0," not in call["user"] for call in client.calls), "a session claim is never verified"
    assert verification.findings[0] is None
    assert grade.claims[0].verdict is None and grade.claims[0].scope == "session"
    assert verification.findings[3] == verification.findings[1], "a restatement takes its original's answer"
    assert grade.claims[3].verdict == "supported" and grade.claims[3].decided_by == 0


async def test_a_cell_of_session_claims_only_makes_no_call() -> None:
    claims = (_claim(_SPREAD, 0, "There are two books tonight.", "two books", scope="session"),)
    client = _FakeScriptedClient([])

    verification = await _verify(client, claims)

    assert client.calls == []
    assert verification == Verification((), (), (), (None,))


async def test_a_restatement_of_no_earlier_original_is_refused_before_any_call() -> None:
    claims = (_BOUND_YEAR, _claim(_SEGMENTS, 2, "Ida Venn wrote it.", "Ida Venn wrote it", restates=1))
    client = _FakeScriptedClient([])

    with pytest.raises(ValueError, match="restates claim 1, which is no earlier original"):
        await _verify(client, claims)

    assert client.calls == []


# --- page selection -------------------------------------------------------------------------------------------------

_WIDTH = 120


def _tile(text: str) -> str:
    assert len(text) <= _WIDTH
    return text.ljust(_WIDTH)


_FILLER = _tile("The cellar kept ledgers and spare type cases for many seasons, stacked by the stairs.")

#: Four tiles: filler, filler, the two editions, filler.
_ARCHIVE = EvidenceDocument(
    id="archive",
    provenance="case",
    title="The archive",
    text=_FILLER
    + _FILLER
    + _tile("The pamphlet edition of Harrow Tales appeared in 1931. The bound volume of Harrow Tales followed in 1932.")
    + _FILLER,
)

_LEDGER = EvidenceDocument(
    id="ledger", provenance="case", title="A ledger", text=_FILLER + _tile("Harrow Tales sold well in 1932.") + _FILLER
)

_TIGHT = PageBudget(per_document_chars=2 * _WIDTH, total_chars=3 * _WIDTH, window_chars=_WIDTH)


def _spans(verification: Verification) -> list[tuple[str, str | None, int, int]]:
    return [
        (entry.ref, entry.document, entry.span.start, entry.span.end)
        for entry in verification.evidence
        if entry.span is not None
    ]


async def test_the_page_budget_reads_the_anchored_tile_first_and_records_the_truncation() -> None:
    client = _FakeScriptedClient([_batch(_answer(0)), _batch(_answer(1), _answer(2))])

    verification = await _verify(client, documents=(_ARCHIVE,), pages=_TIGHT)

    assert _spans(verification) == [("S1", "archive", 0, _WIDTH), ("S2", "archive", 2 * _WIDTH, 3 * _WIDTH)]
    assert verification.documents_truncated == ("archive",)
    assert "The bound volume of Harrow Tales followed in 1932." in client.calls[0]["user"]


async def test_the_total_budget_is_shared_in_rounds_across_documents() -> None:
    client = _FakeScriptedClient([_batch(_answer(0)), _batch(_answer(1), _answer(2))])

    verification = await _verify(client, documents=(_ARCHIVE, _LEDGER), pages=_TIGHT)

    assert _spans(verification) == [
        ("S1", "archive", 0, _WIDTH),
        ("S2", "archive", 2 * _WIDTH, 3 * _WIDTH),
        ("S3", "ledger", _WIDTH, 2 * _WIDTH),
    ]
    assert verification.documents_truncated == ("archive", "ledger")


async def test_adjacent_tiles_join_into_one_passage() -> None:
    client = _FakeScriptedClient([_batch(_answer(0)), _batch(_answer(1), _answer(2))])
    wide = PageBudget(per_document_chars=4 * _WIDTH, total_chars=4 * _WIDTH, window_chars=_WIDTH)

    verification = await _verify(client, documents=(_ARCHIVE,), pages=wide)

    assert _spans(verification) == [("S1", "archive", 0, 4 * _WIDTH)]
    assert verification.documents_truncated == ()


async def test_the_same_inputs_give_the_same_selection_and_prompts() -> None:
    replies = [_batch(_answer(0)), _batch(_answer(1), _answer(2))]
    first, second = _FakeScriptedClient(list(replies)), _FakeScriptedClient(list(replies))

    one = await _verify(first, documents=(_ARCHIVE, _LEDGER), pages=_TIGHT)
    two = await _verify(second, documents=(_ARCHIVE, _LEDGER), pages=_TIGHT)

    assert one.evidence == two.evidence and one.documents_truncated == two.documents_truncated
    assert first.calls == second.calls


async def test_a_fetched_document_never_moves_what_the_truth_step_reads() -> None:
    fetched = EvidenceDocument(id="fetched", provenance="run", title="Fetched", text=_FILLER * 6)
    without = _FakeScriptedClient([_batch(_answer(0)), _batch(_answer(1), _answer(2))])
    with_it = _FakeScriptedClient(
        [_batch(_answer(0)), _batch(_answer(1), _answer(2)), _ground((0, [])), _ground((1, []), (2, []))]
    )

    alone = await _verify(without, documents=(_ARCHIVE,), pages=_TIGHT)
    # Fetched first: under one budget shared across both steps' documents, it would take the archive's second tile.
    beside = await _verify(with_it, documents=(fetched, _ARCHIVE), pages=_TIGHT, grounded_in=("run",))

    def case_spans(verification: Verification) -> list[tuple[str, str | None, int, int]]:
        return [
            (entry.ref, entry.document, entry.span.start, entry.span.end)
            for entry in verification.evidence
            if entry.span is not None and entry.provenance == "case"
        ]

    assert (
        case_spans(beside)
        == case_spans(alone)
        == [
            ("S1", "archive", 0, _WIDTH),
            ("S2", "archive", 2 * _WIDTH, 3 * _WIDTH),
        ]
    )
    assert [call["user"] for call in with_it.calls[:2]] == [call["user"] for call in without.calls]


async def test_an_id_of_a_part_of_the_document_the_call_was_not_shown_is_asked_again() -> None:
    narrow = PageBudget(per_document_chars=_WIDTH, total_chars=_WIDTH, window_chars=_WIDTH)
    unshown = _FILLER.strip()
    client = _FakeScriptedClient(
        [
            _batch(_answer(0)),
            _batch(_answer(1, _cite("S2.1", "contradicts", subject="The cellar", value="ledgers")), _answer(2)),
            _repair(_cite("S1.1", subject="Harrow Tales", value="sold well")),
        ]
    )

    verification = await _verify(client, documents=(_LEDGER,), pages=narrow)

    assert _spans(verification) == [("S1", "ledger", _WIDTH, 2 * _WIDTH)]
    assert unshown in _LEDGER.text
    assert "it cites S2.1, which is no sentence, row or title shown for this claim" in client.calls[2]["user"]


# --- code checks provenance only, in any language -------------------------------------------------------------------


def _one_claim(text: str) -> ExtractedClaim:
    return _claim((Segment(text=text, unit=0),), 0, text, text.rstrip("."))


async def _cited_once(
    page: str, claim: ExtractedClaim, cited: dict[str, Any], *, title: str = "A page"
) -> tuple[ClaimGrade, _FakeScriptedClient]:
    """One claim, one case passage of ``page``, a batch citing ``cited`` and, should it fail, a repair citing
    nothing: the grade and the calls."""
    document = EvidenceDocument(id="page", provenance="case", title=title, text=page)
    client = _FakeScriptedClient([_batch(_answer(0, cited)), _repair()])
    grade = _grade((claim,), await _verify(client, (claim,), key=None, documents=(document,)))
    return grade, client


#: A French passage: guillemets, a no-break space before ":" and before "»", an elided "d’Ann Lee".
_FRENCH = (
    "Selon le registre\u00a0: «\u00a0Le premier livre d\u2019Ann Lee parut en 1931\u00a0». Le second suivit en 1934."
)


async def test_a_french_passage_cited_for_an_english_claim_passes() -> None:
    """A French passage is split and cited as any text is, and no word of it is checked against the English claim:
    the grader's reading stands, with the words it gave."""
    claim = _one_claim("Ann Lee's first book appeared in 1931.")

    grade, client = await _cited_once(_FRENCH, claim, _cite("S1.1", subject="livre d'Ann Lee", value="1931"))

    assert "[S1.2] Le second suivit en 1934." in client.calls[0]["user"]
    assert len(client.calls) == 1, "no repair call"
    assert grade.claims[0].verdict == "supported"
    assert grade.claims[0].truth_citations[0].subject_words == "livre d'Ann Lee"


async def test_a_french_reference_cited_with_the_sentence_it_points_back_to_passes() -> None:
    claim = _one_claim("Ann Lee joined the band in 1979.")

    grade, client = await _cited_once(
        "Ann Lee est batteuse. Elle a rejoint le groupe en 1979.", claim, _cite(["S1.1", "S1.2"], value="1979")
    )

    assert len(client.calls) == 1 and grade.claims[0].verdict == "supported"


async def test_a_japanese_passage_is_split_at_its_own_terminal() -> None:
    """A wide sentence terminal (``。``) ends a sentence with no space after it, so each sentence is its own id."""
    page = "アン・リーは1979年に入社した。ジョン・スミスは1980年に退社した。"
    claim = _one_claim("Ann Lee joined in 1979.")

    grade, client = await _cited_once(page, claim, _cite("S1.1", subject="アン・リー", value="1979年"))

    assert "[S1.1] アン・リーは1979年に入社した。\n[S1.2] ジョン・スミスは1980年に退社した。" in client.calls[0]["user"]
    assert grade.claims[0].verdict == "supported"


async def test_the_title_is_an_id_a_citation_may_name_beside_a_sentence() -> None:
    claim = _one_claim("Ann Lee joined the band in 1979.")

    grade, client = await _cited_once(
        "She joined the band in 1979.", claim, _cite(["S1.0", "S1.1"], value="1979"), title="Ann Lee"
    )

    assert len(client.calls) == 1 and grade.claims[0].verdict == "supported"
    (citation,) = grade.claims[0].truth_citations
    assert (citation.ids, citation.text) == (("S1.0", "S1.1"), "Ann Lee\nShe joined the band in 1979.")
    assert citation.spans[0] is None, "a title stands above the text, at no span in it"


# --- provenance coordinates -----------------------------------------------------------------------------------------

#: A page whose cited sentence follows a non-ASCII character and one outside the Basic Multilingual Plane, so a span
#: counted in UTF-8 bytes or UTF-16 units would miss it.
_ASTRAL = "Café night 🎸 drew a crowd.\r\nAnn Lee joined the band in 1979.  He left that same year."


async def test_each_document_shown_is_stored_once_with_the_sha256_of_its_exact_text() -> None:
    page = EvidenceDocument(id="astral", provenance="case", title="A page", text=_ASTRAL)
    fetched = EvidenceDocument(id="fetched", provenance="run", title="Fetched", text=_ROLL_TEXT)
    claim = _one_claim("Ann Lee left in 1979.")
    client = _FakeScriptedClient(
        [_batch(_answer(0, _cite(["S1.2", "S1.3"]))), _ground((0, [_ground_cite("S2.1", subject="a", value="b")]))]
    )

    verification = await _verify(client, (claim,), key=None, documents=(page, fetched), grounded_in=("run",))
    grade = ClaimGrade(
        criterion_fingerprint="0" * 64,
        claim_evidence_digest="1" * 64,
        calls=verification.calls,
        evidence=verification.evidence,
        documents=verification.documents,
        claims=graded_claims((claim,), verification, calls_before=0),
    )

    assert [(digest.document, digest.sha256) for digest in grade.documents] == [
        (page.id, hashlib.sha256(_ASTRAL.encode("utf-8")).hexdigest()),
        (fetched.id, hashlib.sha256(_ROLL_TEXT.encode("utf-8")).hexdigest()),
    ]


async def test_slicing_the_documents_text_by_each_stored_span_gives_that_ids_sentence_past_an_astral_character() -> (
    None
):
    page = EvidenceDocument(id="astral", provenance="case", title="A page", text=_ASTRAL)
    claim = _one_claim("Ann Lee left in 1979.")
    client = _FakeScriptedClient([_batch(_answer(0, _cite(["S1.2", "S1.3"], value="that same year")))])

    grade = _grade((claim,), await _verify(client, (claim,), key=None, documents=(page,)))

    (citation,) = grade.claims[0].truth_citations
    assert [_ASTRAL[span.start : span.end] for span in citation.spans if span is not None] == [
        "Ann Lee joined the band in 1979.",
        "He left that same year.",
    ]
    assert citation.text == "Ann Lee joined the band in 1979.\nHe left that same year."


async def test_a_windowed_passages_spans_are_into_its_documents_whole_text() -> None:
    """A passage shown as a stretch of a longer document starts past the document's start; its ids' spans are still
    into the document's whole text, never the passage."""
    narrow = PageBudget(per_document_chars=_WIDTH, total_chars=_WIDTH, window_chars=_WIDTH)
    client = _FakeScriptedClient(
        [
            _batch(_answer(0)),
            _batch(_answer(1, _cite("S1.1", "contradicts", subject="Harrow Tales", value="sold")), _answer(2)),
        ]
    )

    verification = await _verify(client, documents=(_LEDGER,), pages=narrow)

    ((_, _, start, _),) = _spans(verification)
    assert start > 0, "the passage is a window into the document"
    finding = verification.findings[1]
    assert finding is not None
    (citation,) = finding.truth_citations
    (span,) = citation.spans
    assert span is not None and span.start >= start
    assert _LEDGER.text[span.start : span.end] == citation.text


@pytest.mark.parametrize(
    "row",
    [
        "Napalm Death \u2013 Scum \u2013 Vinyl (Golden Cover, LP, Ltd.), 1987",
        "Napalm Death \u2013 Scum \u2013 Vinyl, LP, Ltd. 1987",
    ],
    ids=["abbreviation-in-brackets", "abbreviation-before-the-year"],
)
async def test_a_listing_row_is_one_id_and_is_cited_whole(row: str) -> None:
    """A row of a discography listing holds an abbreviation's full stop and no sentence end: it is one id, so its
    title and its year are cited together by it."""
    page = f"{row}\nNapalm Death \u2013 From Enslavement To Obliteration \u2013 Vinyl (LP, Album), 1988"
    claim = _one_claim("Scum was released in 1987.")

    grade, client = await _cited_once(page, claim, _cite("S1.1", subject="Scum", value="1987"))

    assert f"[S1.1] {row}\n[S1.2] Napalm Death" in client.calls[0]["user"], "the row is not split"
    assert len(client.calls) == 1 and grade.claims[0].verdict == "supported"


async def test_an_answer_to_a_claim_not_asked_is_left_out_and_the_asked_ones_are_used() -> None:
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, _CONTRADICTED_BY_THE_BOUND_VOLUME)),
            _batch(_answer(1, _WRITTEN_BY_IDA_VENN), _answer(2), _answer(7), _answer(21)),
        ]
    )

    grade = _grade(_CLAIMS, await _verify(client))

    assert len(client.calls) == 2, "no call asked again"
    assert [claim.verdict for claim in grade.claims] == ["contradicted", "supported", "unverifiable"]


@pytest.mark.parametrize(
    ("first", "failure"),
    [
        pytest.param(
            _batch(_answer(1, _WRITTEN_BY_IDA_VENN), _answer(5)),
            "it must answer claims [1, 2] once each, and it leaves out claims [2]",
            id="an-asked-claim-left-out",
        ),
        pytest.param(
            _batch(_answer(2, _WRITTEN_BY_IDA_VENN), _answer(3)),
            "it must answer claims [1, 2] once each, and it leaves out claims [1]",
            id="numbered-off-by-one",
        ),
        pytest.param(
            _batch(_answer(1, _WRITTEN_BY_IDA_VENN), _answer(1), _answer(2)),
            "it must answer claims [1, 2] once each, and it answers claims [1] more than once",
            id="an-asked-claim-answered-twice",
        ),
    ],
)
async def test_a_reply_that_leaves_an_asked_claim_out_is_asked_again_in_full(first: _Reply, failure: str) -> None:
    """A reply missing an asked claim may be numbered off by one, so its answers would be read against their
    neighbours' claims: it is asked again in full, naming why, and never used, though some of its numbers match."""
    client = _FakeScriptedClient(
        [
            _batch(_answer(0, _CONTRADICTED_BY_THE_BOUND_VOLUME)),
            first,
            _batch(_answer(1, _WRITTEN_BY_IDA_VENN), _answer(2)),
        ]
    )

    grade = _grade(_CLAIMS, await _verify(client))

    assert failure in client.calls[2]["user"] and "Answer again, in full." in client.calls[2]["user"]
    assert [claim.verdict for claim in grade.claims] == ["contradicted", "supported", "unverifiable"]
    assert grade.claims[1].decided_by == 2, "the reply asked again in full decided it"


# --- refusals and identity ------------------------------------------------------------------------------------------


async def test_a_ledger_of_another_role_is_refused() -> None:
    with pytest.raises(ValueError, match="billed to the 'judge' role"):
        await _verify(_FakeScriptedClient([]), ledger=RoleUsageLedger(role="candidate"))


async def test_grounded_in_with_undeclared_documents_asks_no_ground_step_and_loses_it_alone() -> None:
    """Nothing says what the candidate was given, so no ground call is made: the ground step is lost as
    ``documents_undeclared`` and every truth finding is what the same cell reads with no ground step asked."""

    def script() -> _FakeScriptedClient:
        return _FakeScriptedClient([_batch(_answer(0)), _batch(_answer(1, _WRITTEN_BY_IDA_VENN), _answer(2))])

    undeclared = await _verify(script(), documents=None, grounded_in=("run",))
    alone = await _verify(script(), documents=None)

    assert undeclared.ground_loss == "documents_undeclared"
    assert undeclared.ground_failure is not None and "declares no documents" in undeclared.ground_failure
    assert [call.role for call in undeclared.calls] == ["truth", "truth"], "no ground call is asked"
    assert [f.truth_citations if f else None for f in undeclared.findings] == [
        f.truth_citations if f else None for f in alone.findings
    ]
    assert all(f is not None and f.grounded is None for f in undeclared.findings)
    assert [c.verdict for c in _grade(_CLAIMS, undeclared).claims] == [c.verdict for c in _grade(_CLAIMS, alone).claims]
    nothing = await _verify(_FakeScriptedClient([]), (), documents=None, grounded_in=("run",))
    assert (nothing.calls, nothing.ground_loss) == ((), "documents_undeclared"), "a cell with no claim loses it too"


def test_a_client_that_names_no_model_is_refused() -> None:
    with pytest.raises(ValueError, match="names its model"):
        _verifier(_FakeUnnamedClient())


async def test_the_hosts_guidance_reaches_every_prompt() -> None:
    guidance = "A printing's year is the year its copies were sold."
    client = _FakeScriptedClient(
        [_batch(_answer(0, _BAD)), _batch(_answer(1), _answer(2)), _repair(_CONTRADICTED_BY_THE_BOUND_VOLUME)]
    )

    await _verify(client, guidance=guidance)

    assert all(call["system"].endswith(guidance) for call in client.calls)


# --- a doubted claim is asked again, with the key facts about what it names -------------------------------------

_LEE = (Segment(text="Ann Lee lives in York. As I said, Ann Lee lives in York.", unit=0),)
_LIVES_IN_YORK = _claim(_LEE, 0, "Ann Lee lives in York.", "Ann Lee lives in York")
_SAID_AGAIN = _claim(_LEE, 0, "Ann Lee lives in York.", "As I said, Ann Lee lives in York", restates=0)
_MOVED_TO_YORK = _claim(
    (Segment(text="Ann Lee moved to York.", unit=0),), 0, "Ann Lee moved to York.", "Ann Lee moved to York"
)

_LEEDS = "Ann Lee lives in Leeds."
_BORN_IN_LEEDS = "Ann Lee was born in Leeds."

#: A key fact about someone else, numbered before Ann Lee's, so her fact keeps its own ref (``K2``) when listed alone.
_ADA = ("Ada Moss", "Ada Moss lives in Hull.")


def _key(*facts: tuple[str, str], aliases: dict[str, tuple[str, ...]] | None = None) -> ReferenceKey:
    """A key of one entity per name given, each holding the facts given for it."""
    named: dict[str, list[str]] = {}
    for name, fact in facts:
        named.setdefault(name, []).append(fact)
    return ReferenceKey(
        core=tuple(
            ReferenceEntity(
                name=name,
                aliases=(aliases or {}).get(name, ()),
                facts=tuple(ReferenceFact(claim=fact, source_url="https://example.org/lee") for fact in held),
            )
            for name, held in named.items()
        )
    )


def _doubted(*positions: int) -> _Reply:
    """A truth batch that cites nothing for each claim and doubts it."""
    return _batch(*(_answer(position, suspect=True) for position in positions or (0,)))


def _reasked(*items: tuple[int, list[dict[str, Any]]]) -> _Reply:
    """The re-ask's reply: each claim's citations, and no suspicion."""
    return _Reply(content=json.dumps({"claims": [{"claim": c, "citations": cites} for c, cites in items]}))


def _schema(call: dict[str, Any]) -> str:
    return str(call["response_format"]["json_schema"]["name"])


_IN_LEEDS = _cite("K1.1", "contradicts", subject="Ann Lee", value="Leeds")


@pytest.mark.parametrize(
    ("fact", "stance", "value", "verdict"),
    [(_LEEDS, "contradicts", "Leeds", "contradicted"), ("Ann Lee lives in York.", "supports", "York", "supported")],
    ids=["contradicts", "supports"],
)
async def test_a_suspect_claim_a_key_fact_about_its_subject_bears_on_is_asked_again_and_read_from_the_key(
    fact: str, stance: str, value: str, verdict: str
) -> None:
    """The truth call cites nothing for a world claim and doubts it, though a key fact about the entity it names bears
    on it: the claim is asked again in the re-ask, listed with the refs of its entity's facts alone, and a cited
    contradiction reads contradicted, a cited support supported, both from the case, with no web check."""
    client = _FakeScriptedClient([_doubted(), _reasked((0, [_cite("K2.1", stance, subject="Ann Lee", value=value)]))])

    verification = await _verify(client, (_LIVES_IN_YORK,), key=_key(_ADA, ("Ann Lee", fact)), documents=(_PRESS,))
    grade = _grade((_LIVES_IN_YORK,), verification)

    claim = grade.claims[0]
    assert (claim.verdict, claim.graded_against, claim.nominated_by, claim.suspect, claim.web) == (
        verdict,
        "case",
        None,
        False,
        "none",
    )
    assert claim.decided_by == 1, "the re-ask decided it"
    assert [call.role for call in grade.calls] == ["truth", "truth"]
    assert _schema(client.calls[1]) == "claim_reask"
    asked = client.calls[1]["user"]
    assert f"[K2.1] A key fact about Ann Lee: {fact}" in asked and "Its evidence: K2" in asked
    assert "Ada Moss" not in asked and _PRESS.text not in asked, "the re-ask is shown the claim's entities' facts alone"


async def test_the_reask_asks_afresh_and_never_says_the_batchs_answer_was_wrong() -> None:
    """The re-ask has its own prompt: it asks whether any listed fact states the claim true or false, and says nothing
    of the batch's answer, so it never presses the model to cite where the batch found nothing."""
    client = _FakeScriptedClient([_doubted(), _reasked((0, []))])

    await _verify(client, (_LIVES_IN_YORK,), key=_key(("Ann Lee", _LEEDS)), documents=())

    system, user = client.calls[1]["system"], client.calls[1]["user"]
    assert "state that the claim is true or false" in system
    assert "cite nothing for it" in system
    for framing in ("correct", "wrong", "your answer", "again", "suspect"):
        assert not re.search(rf"\b{framing}\b", f"{system}\n{user}", re.IGNORECASE), framing


@pytest.mark.parametrize(("outcome", "verdict"), [("inconclusive", "unverifiable"), ("false", "contradicted")])
async def test_a_reask_that_cites_nothing_leaves_the_claim_nominated_for_the_web(
    outcome: WebOutcome, verdict: str
) -> None:
    """A re-ask that cites nothing changes nothing: the batch's answer stands, the claim is nominated, and the web
    decides it as before."""
    client = _FakeScriptedClient([_doubted(), _reasked((0, []))])

    verification = await _verify(client, (_LIVES_IN_YORK,), key=_key(("Ann Lee", _BORN_IN_LEEDS)), documents=())
    (claim,) = graded_claims((_LIVES_IN_YORK,), verification, calls_before=0, web={0: WebGraded(outcome)})

    assert len(client.calls) == 2
    assert (claim.suspect, claim.nominated_by, claim.verdict, claim.web, claim.decided_by) == (
        True,
        "judge",
        verdict,
        "checked",
        0,
    )


@pytest.mark.parametrize("nominate", ["doubted", "uncited"])
async def test_an_undoubted_claim_citing_nothing_is_asked_again_only_where_the_criterion_sends_it_to_the_web(
    nominate: Literal["doubted", "uncited"],
) -> None:
    """Under ``uncited`` a claim citing nothing goes to the web though the model did not doubt it, so it gets a doubted
    claim's second look: a key fact the re-ask cites decides it from the case, and no page can confirm what that fact
    contradicts. Under the default it is never searched, and nothing asks it again."""
    replies: list[_Reply | Exception] = [_batch(_answer(0))]
    if nominate == "uncited":
        replies.append(_reasked((0, [_IN_LEEDS])))
    client = _FakeScriptedClient(replies)

    verification = await _verify(
        client, (_LIVES_IN_YORK,), key=_key(("Ann Lee", _LEEDS)), documents=(), nominate=nominate
    )
    (claim,) = graded_claims((_LIVES_IN_YORK,), verification, calls_before=0, nominate=nominate)

    assert len(client.calls) == len(replies)
    if nominate == "doubted":
        assert (claim.verdict, claim.nominated_by, claim.web) == ("unverifiable", None, "none")
    else:
        assert _schema(client.calls[1]) == "claim_reask" and "Its evidence: K1" in client.calls[1]["user"]
        assert (claim.verdict, claim.graded_against, claim.nominated_by, claim.web, claim.decided_by) == (
            "contradicted",
            "case",
            None,
            "none",
            1,
        )


async def test_an_undoubted_claim_the_reask_cites_nothing_for_goes_to_the_web_as_the_criterions() -> None:
    client = _FakeScriptedClient([_batch(_answer(0)), _reasked((0, []))])

    verification = await _verify(
        client, (_LIVES_IN_YORK,), key=_key(("Ann Lee", _BORN_IN_LEEDS)), documents=(), nominate="uncited"
    )
    (claim,) = graded_claims(
        (_LIVES_IN_YORK,), verification, calls_before=0, web={0: WebGraded("true")}, nominate="uncited"
    )

    assert (claim.suspect, claim.nominated_by, claim.verdict, claim.web) == (
        False,
        "criterion",
        "true_ungrounded",
        "checked",
    )


async def test_more_doubted_claims_than_the_repair_budget_are_all_asked_in_one_reask_and_all_graded() -> None:
    """Every doubted claim naming a key entity is in the one re-ask, whatever their number and wherever they stand: a
    cell with more of them than its truth step may repair loses nothing and grades them all from the key."""
    segments = (Segment(text="Ann Lee lives in York. Ada Moss lives in York. Bo Finch lives in York.", unit=0),)
    claims = tuple(
        _claim(segments, 0, f"{name} lives in York.", f"{name} lives in York")
        for name in ("Ann Lee", "Ada Moss", "Bo Finch")
    )
    facts = [("Ann Lee", _LEEDS), ("Ada Moss", "Ada Moss lives in Hull."), ("Bo Finch", "Bo Finch lives in Ely.")]
    client = _FakeScriptedClient(
        [
            _doubted(0, 1, 2),
            _reasked(
                *(
                    (at, [_cite(f"K{ref}.1", "contradicts", subject=name, value=fact.split()[-1][:-1])])
                    for at, (ref, (name, fact)) in enumerate(((2, facts[0]), (1, facts[1]), (3, facts[2])))
                )
            ),
        ]
    )

    verification = await _verify(
        client, claims, key=_key(*facts), documents=(), repairs=RepairBudget(rounds=1, max_items_per_cell=2)
    )

    assert len(client.calls) == 2, "one re-ask for the cell"
    assert [claim.verdict for claim in _grade(claims, verification).claims] == ["contradicted"] * 3


@pytest.mark.parametrize("other", ["Ann Lee's brother", "Annabel Lee", "Lee Ann", "Ann Leeson"])
async def test_a_key_entity_whose_name_only_shares_words_with_the_subject_is_never_listed(other: str) -> None:
    """Only a key entity whose whole name stands in the claim is one it names: an entity whose name merely shares
    words with its subject ("Ann Lee's brother", against "Ann Lee moved to York") asks nothing again, so its facts
    neither support nor contradict the claim, which stays nominated."""
    client = _FakeScriptedClient([_doubted()])

    verification = await _verify(client, (_MOVED_TO_YORK,), key=_key((other, f"{other} moved to York.")), documents=())

    assert len(client.calls) == 1, "no re-ask"
    claim = _grade((_MOVED_TO_YORK,), verification).claims[0]
    assert (claim.verdict, claim.nominated_by) == ("unverifiable", "judge")


async def test_a_reask_citing_a_fact_not_listed_for_its_claim_cites_no_evidence_shown_for_it() -> None:
    """Where the key holds facts about the subject and about an entity sharing its words, the claim is listed with its
    subject's alone: citing the other's ref is a ref to no evidence shown for it, repaired, and never reads
    supported."""
    brother = "Ann Lee's brother moved to York."
    client = _FakeScriptedClient(
        [
            _doubted(),
            _reasked((0, [_cite("K2.1", subject="Ann Lee", value="York")])),
            _repair(suspect=True),
        ]
    )

    verification = await _verify(
        client, (_MOVED_TO_YORK,), key=_key(("Ann Lee", _BORN_IN_LEEDS), ("Ann Lee's brother", brother)), documents=()
    )

    assert "brother" not in client.calls[1]["user"]
    assert "it cites K2.1, which is no sentence, row or title shown for this claim" in client.calls[2]["user"]
    assert "brother" not in client.calls[2]["user"].split("# The claim")[0], "the repair is shown the claim's facts"
    assert _grade((_MOVED_TO_YORK,), verification).claims[0].verdict == "unverifiable"


@pytest.mark.parametrize(
    ("fact", "stance", "value"),
    [("Ann Lee lives in York.", "supports", "York"), (_LEEDS, "contradicts", "Leeds")],
    ids=["as-support", "as-contradiction"],
)
async def test_a_fact_listed_for_one_claim_in_the_reask_never_decides_another(
    fact: str, stance: str, value: str
) -> None:
    """One re-ask holds two claims about different key entities, and its reply cites a fact listed for the first as
    bearing on the second: it is refused for the second as evidence not shown for it, repaired, and never reads
    supported or contradicted, though the call showed that fact."""
    segments = (Segment(text="Ann Lee lives in York. Ada Moss lives in York.", unit=0),)
    ann = _claim(segments, 0, "Ann Lee lives in York.", "Ann Lee lives in York")
    ada = _claim(segments, 0, "Ada Moss lives in York.", "Ada Moss lives in York")
    borrowed = _cite("K2.1", stance, subject="Ann Lee", value=value)
    client = _FakeScriptedClient([_doubted(0, 1), _reasked((0, []), (1, [borrowed])), _repair(suspect=True)])

    verification = await _verify(client, (ann, ada), key=_key(_ADA, ("Ann Lee", fact)), documents=())

    assert f"[K2.1] A key fact about Ann Lee: {fact}" in client.calls[1]["user"], "the call showed the fact"
    assert "it cites K2.1, which is no sentence, row or title shown for this claim" in client.calls[2]["user"]
    claims = _grade((ann, ada), verification).claims
    assert [(claim.verdict, claim.nominated_by) for claim in claims] == [("unverifiable", "judge")] * 2


async def test_a_fact_filed_under_the_subject_about_someone_else_passes_every_code_check_and_is_left_to_the_model() -> (
    None
):
    """The known limit: the match reads the key entity, never the fact. A fact filed under Ann Lee's own entry that is
    about someone else ("Her brother moved to York.") is listed for "Ann Lee moved to York", and cited as support it
    passes every code check, since code checks provenance alone. Only the grader's reading, which the re-ask's prompt
    asks for, stands between it and a false supported."""
    client = _FakeScriptedClient([_doubted(), _reasked((0, [_cite("K1.1", subject="Ann Lee", value="York")]))])

    verification = await _verify(
        client, (_MOVED_TO_YORK,), key=_key(("Ann Lee", "Her brother moved to York.")), documents=()
    )

    assert "about someone or something else (a relative" in client.calls[1]["system"]
    assert _grade((_MOVED_TO_YORK,), verification).claims[0].verdict == "supported", "code passes it"


async def test_an_alias_names_the_subject_as_the_entitys_name_does() -> None:
    claim = _claim((Segment(text="Lee lives in York.", unit=0),), 0, "Lee lives in York.", "Lee lives in York")
    client = _FakeScriptedClient([_doubted(), _reasked((0, [_IN_LEEDS]))])

    verification = await _verify(
        client, (claim,), key=_key(("Ann Lee", _LEEDS), aliases={"Ann Lee": ("Lee",)}), documents=()
    )

    assert _grade((claim,), verification).claims[0].verdict == "contradicted"


async def test_a_restatement_that_names_the_entity_lists_its_original() -> None:
    """The match reads the original's proposition and each restatement's, so an original that names its subject by a
    pronoun is asked again when its restatement names the entity."""
    segments = (Segment(text="She lives in York. Ann Lee lives in York, I said.", unit=0),)
    original = _claim(segments, 0, "She lives in York.", "She lives in York")
    again = _claim(segments, 0, "Ann Lee lives in York.", "Ann Lee lives in York", restates=0)
    client = _FakeScriptedClient([_doubted(), _reasked((0, [_IN_LEEDS]))])

    verification = await _verify(client, (original, again), key=_key(("Ann Lee", _LEEDS)), documents=())

    assert [claim.verdict for claim in _grade((original, again), verification).claims] == ["contradicted"] * 2


async def test_a_well_formed_contradiction_from_another_attribute_passes_every_code_check_and_is_left_to_the_model() -> (
    None
):
    """The known limit: code checks provenance, never the relation. A birthplace cited as contradicting where Ann Lee
    lives passes every check, so the binding is the grader's, as in the truth batch; the re-ask's prompt says that
    another attribute bears on nothing."""
    cited = _cite("K1.1", "contradicts", subject="Ann Lee", value="Leeds")
    client = _FakeScriptedClient([_doubted(), _reasked((0, [cited]))])

    verification = await _verify(client, (_LIVES_IN_YORK,), key=_key(("Ann Lee", _BORN_IN_LEEDS)), documents=())

    assert "another attribute of the entity" in client.calls[1]["system"]
    assert _grade((_LIVES_IN_YORK,), verification).claims[0].verdict == "contradicted"


async def test_a_suspect_claim_that_cites_a_key_fact_is_repaired_as_before_shown_all_the_evidence() -> None:
    """A claim that cites a key fact and is marked suspect fails a check: it is repaired as any failing answer is,
    shown every piece of evidence, and is never re-asked."""
    support = _cite("K2.1", subject="Ann Lee", value="York")
    client = _FakeScriptedClient([_batch(_answer(0, support, suspect=True)), _repair(support)])

    verification = await _verify(
        client, (_LIVES_IN_YORK,), key=_key(_ADA, ("Ann Lee", "Ann Lee lives in York.")), documents=(_PRESS,)
    )

    asked = client.calls[1]["user"]
    assert "it is marked suspect and cites evidence" in asked
    assert "Ada Moss" in asked and "[S1.3] The bound volume of Harrow Tales followed in 1932." in asked
    grade = _grade((_LIVES_IN_YORK,), verification)
    assert [call.role for call in grade.calls] == ["truth", "repair"]
    assert grade.claims[0].verdict == "supported"


async def test_a_restatement_takes_its_originals_reask_outcome() -> None:
    client = _FakeScriptedClient([_doubted(), _reasked((0, [_IN_LEEDS]))])

    verification = await _verify(client, (_LIVES_IN_YORK, _SAID_AGAIN), key=_key(("Ann Lee", _LEEDS)), documents=())

    assert len(client.calls) == 2, "the restatement rides with its original"
    assert 'It is said again, as claim 1: "As I said, Ann Lee lives in York"' in client.calls[1]["user"]
    claims = _grade((_LIVES_IN_YORK, _SAID_AGAIN), verification).claims
    assert [(claim.verdict, claim.graded_against, claim.decided_by) for claim in claims] == [
        ("contradicted", "case", 1),
        ("contradicted", "case", 1),
    ]


async def test_a_restatement_takes_its_originals_web_outcome_after_a_reask_that_cites_nothing() -> None:
    client = _FakeScriptedClient([_doubted(), _reasked((0, []))])

    verification = await _verify(client, (_LIVES_IN_YORK, _SAID_AGAIN), key=_key(("Ann Lee", _LEEDS)), documents=())
    claims = graded_claims((_LIVES_IN_YORK, _SAID_AGAIN), verification, calls_before=0, web={0: WebGraded("false")})

    assert [(claim.verdict, claim.graded_against) for claim in claims] == [("contradicted", "web")] * 2


@pytest.mark.parametrize(
    ("reply", "raised", "loss"),
    [
        (RuntimeError("the provider refused the call"), RuntimeError, None),
        (
            _Reply(content=json.dumps({"claims": [{"claim": 0, "citations": []}]}), sent_settings="fast"),
            CompletionProtocolDefect,
            None,
        ),
        (_Reply(content='{"claims": [', stop_reason="max_tokens"), ClaimGradingFailed, "cut_short"),
    ],
    ids=["provider", "protocol", "cut-short"],
)
async def test_a_reask_that_fails_is_the_callers_to_see_never_an_unverifiable(
    reply: _Reply | Exception, raised: type[Exception], loss: str | None
) -> None:
    client = _FakeScriptedClient([_doubted(), reply])

    with pytest.raises(raised) as failed:
        await _verify(client, (_LIVES_IN_YORK,), key=_key(("Ann Lee", _LEEDS)), documents=())

    if loss is not None:
        assert isinstance(failed.value, ClaimGradingFailed) and failed.value.loss == loss


async def test_a_failing_reask_item_is_repaired_within_what_the_truth_steps_repairs_left() -> None:
    """A re-ask item that fails a check is repaired as a truth batch's is, from the same ``max_items_per_cell``: a
    batch repair that spent the one item leaves none, and the failing item is the criterion's loss."""
    client = _FakeScriptedClient(
        [_batch(_answer(0, _cite("K9.1"))), _repair(suspect=True), _reasked((0, [_cite("K9.2", "contradicts")]))]
    )

    with pytest.raises(ClaimGradingFailed, match="1 of the step's 1 repairs spent") as failed:
        await _verify(
            client,
            (_LIVES_IN_YORK,),
            key=_key(("Ann Lee", _LEEDS)),
            documents=(),
            repairs=RepairBudget(rounds=2, max_items_per_cell=1),
        )

    assert failed.value.loss == "repair_budget_spent"


async def test_an_unreadable_reask_is_asked_again_in_full_and_one_never_readable_is_a_loss() -> None:
    readable = _FakeScriptedClient([_doubted(), _Reply(content="not json"), _reasked((0, [_IN_LEEDS]))])

    verification = await _verify(readable, (_LIVES_IN_YORK,), key=_key(("Ann Lee", _LEEDS)), documents=())

    assert "It could not be used" in readable.calls[2]["user"] and _schema(readable.calls[2]) == "claim_reask"
    assert _grade((_LIVES_IN_YORK,), verification).claims[0].verdict == "contradicted"
    unreadable = _FakeScriptedClient([_doubted(), *[_Reply(content="not json")] * 3])
    with pytest.raises(ClaimGradingFailed) as failed:
        await _verify(unreadable, (_LIVES_IN_YORK,), key=_key(("Ann Lee", _LEEDS)), documents=())
    assert failed.value.loss == "unreadable"


async def test_the_price_ceiling_bounds_the_reask() -> None:
    """The re-ask is priced once per cell, asked in full up to its attempts, at the truth step's evidence: against a
    cell shown no evidence, which asks no re-ask, the difference holds every re-ask call made."""
    repairs = RepairBudget(rounds=0, max_items_per_cell=0)
    key = _key(("Ann Lee", _LEEDS))
    ceiling = _verifier(_FakeBytePricedClient([]), repairs=repairs).price_ceiling(_LEE, key=key, documents=(_PRESS,))
    unkeyed = _verifier(_FakeBytePricedClient([]), repairs=repairs).price_ceiling(_LEE, key=None, documents=())
    client = _FakeScriptedClient([_doubted(), *[_Reply(content="not json")] * 2, _reasked((0, [_IN_LEEDS]))])

    await _verify(client, (_LIVES_IN_YORK,), key=key, documents=(_PRESS,), repairs=repairs)

    reasks = [call for call in client.calls if _schema(call) == "claim_reask"]
    spent = sum((len(call["system"].encode()) + len(call["user"].encode())) * 1e-6 for call in reasks)
    assert ceiling is not None and unkeyed is not None
    assert len(reasks) == 3 and spent <= ceiling - unkeyed


#: The identity of :func:`_verifier` over a client of :data:`_MODEL`, with :data:`_WHOLE` and :data:`_REPAIRS`, from
#: the shipped prompts, schemas, selection, batch, unresolved, citation and sentence-break rules,
#: attempts and fold. Produced by
#: ``ClaimVerifier.identity`` itself; it moves with any change to them, and with the fold's tables or Unicode
#: version, which is a new definition: write the new value here deliberately.
_PINNED_IDENTITY = "scripted/verify|claimverify:d4a1a427b3a0"


@pytest.mark.parametrize(
    ("number", "value"), [("CLAIM_UNRESOLVED_SHARE", Fraction(1, 5)), ("CLAIM_UNRESOLVED_FLOOR", 3)]
)
def test_the_identity_moves_with_each_number_of_the_unresolved_ceiling(
    monkeypatch: pytest.MonkeyPatch, number: str, value: object
) -> None:
    """Each number is digested as itself, so a change to it moves the identity whether or not the rule's words are
    rewritten with it."""
    before = _verifier(_FakeScriptedClient([])).identity
    monkeypatch.setattr(verification_module, number, value)

    assert _verifier(_FakeScriptedClient([])).identity != before


def test_the_identity_names_the_model_and_moves_with_every_budget_and_setting() -> None:
    client = _FakeScriptedClient([])
    base = _verifier(client)

    assert base.identity == _PINNED_IDENTITY
    assert base.identity == _verifier(_FakeScriptedClient([])).identity
    others = [
        _verifier(client, guidance="A printing's year is the year its copies were sold.").identity,
        _verifier(_FakeScriptedClient([], model_name="scripted/other")).identity,
        _verifier(client, pages=PageBudget(per_document_chars=4000, total_chars=8000, window_chars=1000)).identity,
        _verifier(client, pages=PageBudget(per_document_chars=3000, total_chars=8000, window_chars=2000)).identity,
        _verifier(client, pages=PageBudget(per_document_chars=4000, total_chars=9000, window_chars=2000)).identity,
        _verifier(client, repairs=RepairBudget(rounds=1, max_items_per_cell=10)).identity,
        _verifier(client, repairs=RepairBudget(rounds=2, max_items_per_cell=9)).identity,
        _verifier(client, grounded_in=("run",)).identity,
        _verifier(client, grounded_in=("case",)).identity,
        _verifier(client, grounded_in=("case", "run")).identity,
        _verifier(client, nominate="uncited").identity,
    ]
    assert base.identity not in others
    assert len(set(others)) == len(others)
    assert (
        _verifier(client, grounded_in=("run", "case")).identity
        == _verifier(client, grounded_in=("case", "run")).identity
    )
    assert _verifier(client, guidance="  ").identity == base.identity, "blank guidance is no guidance"
    assert _verifier(client, nominate="doubted").identity == base.identity, "the default is the identity it had"
