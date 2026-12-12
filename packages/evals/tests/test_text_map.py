"""An evidence document's text map (core 15.29): the host's map from the text a candidate was shown onto its sources.

- **Each check refuses its own failure, naming the piece and the rule it broke**: a gap, an overlap, pieces out of
  order, pieces short of or past the text, an empty piece, a literal or rule text other than the text at its place, a
  malformed rule label, a span whose lengths its decoder cannot give, a decoder this build does not know, a malformed
  document id or range, and a map past ``TEXT_MAP_PIECES``.
- **A map in the host's own form passes**: excerpt passages joined by an ``excerpt@1`` rule's three texts, and a render
  of JSON string spans and literals across two source documents.
- **Positions are code points**, past an astral character and a combining mark; a map counted in UTF-16 units is
  refused.
- **The map is stored as sent** through JSON and the trace store, and a newer minor's read keeps what it does not know
  on a map and on the document beside it, the tolerance a 15.28 build reads ``source`` under.
- **The map decides nothing**: a document with and without one gives the same document digest, the same numbered
  evidence, the same prompts and graded claims, and the same claim evidence digest, which is the one a grade stored
  before the map existed names.
- **The map yields at the byte caps**: documents and the trace are held to their caps without their maps; where the
  trace would not also hold them, the cell's maps are dropped as a whole before it is stored, the drop recorded on the
  evidence and its tallies and read by no reading.
- **A re-cut that differs in its maps alone changes no document**, and a count under a cut keeps a stored map whose
  decoder only a newer minor knows.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, cast

import pytest
from pydantic import ValidationError

from packages.evals.tests.clock_support import FIXED_AT
from packages.evals.tests.factories import make_eval_result, make_eval_trace, memory_storage
from threetears.evals.kernel import RoleUsageLedger
from threetears.evals.kernel.claims.extraction import ExtractedClaim
from threetears.evals.kernel.claims import grading as grading_module
from threetears.evals.kernel.claims.cuts import counted_evidence, recorded_cut
from threetears.evals.kernel.claims.grading import (
    claim_evidence_digest,
    claim_payload_bytes,
    grade_tally,
    stored_claim_evidence,
    stored_claim_tallies,
)
from threetears.evals.kernel.claims.readings import claim_readings
from threetears.evals.kernel.claims.verification import ClaimVerifier, graded_claims
from threetears.evals.schema import (
    TEXT_DECODERS,
    TEXT_MAP_PIECES,
    ClaimCriterion,
    ClaimCut,
    ClaimEvidence,
    ClaimGrade,
    ClaimTally,
    CutSegment,
    EvalTrace,
    EvidenceDocument,
    PageBudget,
    RepairBudget,
    Segment,
    TextMap,
    TextMapPiece,
)
from threetears.evals.schema import models as models_module
from threetears.evals.schema.completion import CompletionClient
from threetears.evals.schema.hashing import canonical_digest
from threetears.evals.schema.versioning import CORE_SCHEMA_MINOR


def _doc_id(text: str) -> str:
    """A source document's id: ``doc_`` and the SHA-256 of its exact UTF-8."""
    return "doc_" + hashlib.sha256(text.encode("utf-8")).hexdigest()


#: A page a host fetched, whose passages an excerpt cuts.
_PAGE = (
    "Lantern Works printed small runs. Harrow Tales appeared in 1931. It sold well. Reviews were mixed. "
    "The bound volume followed in 1932. Later years were quiet, and the press closed in 1950."
)
_PAGE_ID = _doc_id(_PAGE)

#: The text the base map below covers: three pieces of host text around two spans.
_TEXT = "one two three"


def _span(at: tuple[int, int], source: tuple[int, int], decoder: str = "identity@1", **more: Any) -> dict[str, Any]:
    return {"at": list(at), "from": list(source), "decoder": decoder, **more}


def _literal(at: tuple[int, int], text: str) -> dict[str, Any]:
    return {"at": list(at), "literal": text}


def _rule(at: tuple[int, int], text: str, rule: str = "join@1") -> dict[str, Any]:
    return {"at": list(at), "rule": rule, "text": text}


def _document(text: str, pieces: list[dict[str, Any]], *, source: str = _PAGE_ID, **more: Any) -> EvidenceDocument:
    return EvidenceDocument.model_validate(
        {
            "id": "page",
            "provenance": "run",
            "title": "A page",
            "text": text,
            "source": {"document": source, "pieces": pieces},
            **more,
        }
    )


#: A map of ``_TEXT`` breaking no rule: a span, a rule, a literal, a rule and a span.
_PIECES: list[dict[str, Any]] = [
    _span((0, 3), (10, 13)),
    _rule((3, 4), " "),
    _literal((4, 7), "two"),
    _rule((7, 8), " "),
    _span((8, 13), (20, 25)),
]


def _with(place: int, piece: dict[str, Any]) -> list[dict[str, Any]]:
    """The base map with the piece at ``place`` replaced."""
    return [*_PIECES[:place], piece, *_PIECES[place + 1 :]]


def test_the_base_map_holds_and_is_stored_as_sent() -> None:
    document = _document(_TEXT, _PIECES)

    assert document.source is not None
    assert document.model_dump(mode="json")["source"] == {"document": _PAGE_ID, "pieces": _PIECES}


# --- each check refuses its own failure, naming the piece -------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "pieces", "refusal"),
    [
        pytest.param(
            _TEXT,
            _with(2, _literal((5, 7), "wo")),
            "text map piece 2 starts at 5, past 4, where the piece before it ends: the pieces leave a gap",
            id="gap",
        ),
        pytest.param(
            _TEXT,
            _with(2, _literal((3, 7), " two")),
            "text map piece 2 starts at 3, inside the piece before it, which ends at 4: the pieces overlap",
            id="overlap",
        ),
        pytest.param(
            _TEXT,
            [_PIECES[0], _PIECES[1], _PIECES[3], _PIECES[2], _PIECES[4]],
            "text map piece 2 starts at 7, and the piece before it runs 3 to 4: the pieces are out of order",
            id="out-of-order",
        ),
        pytest.param(
            _TEXT,
            [_PIECES[2], *_PIECES[3:]],
            "text map piece 0 starts at 4: the first piece starts at 0",
            id="not-from-0",
        ),
        pytest.param(
            _TEXT,
            _with(4, _span((8, 12), (20, 24))),
            "text map ends at 12 \\(piece 4\\), and its text is 13 characters long: the pieces cover the text exactly",
            id="short-of-the-text",
        ),
        pytest.param(
            _TEXT,
            _with(4, _span((8, 14), (20, 26))),
            "text map ends at 14 \\(piece 4\\), and its text is 13 characters long",
            id="past-the-text",
        ),
        pytest.param(
            _TEXT,
            [*_PIECES[:2], _literal((4, 4), ""), *_PIECES[2:]],
            "text map piece 2 is empty: it runs 4 to 4, and every piece covers at least one character",
            id="empty",
        ),
        pytest.param(
            _TEXT,
            _with(2, _literal((4, 7), "TWO")),
            "text map piece 2 is a literal reading 'TWO', and the text from 4 to 7 reads 'two': a literal's or a "
            "rule's text is the text at its place, exactly",
            id="literal-differs",
        ),
        pytest.param(
            _TEXT,
            _with(1, _rule((3, 4), "-")),
            "text map piece 1 is a rule 'join@1' reading '-', and the text from 3 to 4 reads ' '",
            id="rule-text-differs",
        ),
        pytest.param(
            _TEXT,
            _with(3, _rule((7, 8), " ", rule="join")),
            "text map piece 3 names its rule 'join', and a rule is labelled `<name>@<version>`",
            id="rule-without-a-version",
        ),
        pytest.param(
            _TEXT,
            _with(3, _rule((7, 8), " ", rule="Join@1")),
            "text map piece 3 names its rule 'Join@1'",
            id="rule-not-lowercase",
        ),
        pytest.param(
            _TEXT,
            _with(3, _rule((7, 8), " ", rule="join@0")),
            "text map piece 3 names its rule 'join@0'",
            id="rule-version-0",
        ),
        pytest.param(
            _TEXT,
            _with(0, _span((0, 3), (10, 14))),
            "text map piece 0 reads 4 characters of its source through identity@1 for 3 characters of text, and "
            "identity@1 reads them one for one",
            id="identity-longer",
        ),
        pytest.param(
            _TEXT,
            _with(4, _span((8, 13), (20, 24))),
            "text map piece 4 reads 4 characters of its source through identity@1 for 5",
            id="identity-shorter",
        ),
        pytest.param(
            _TEXT,
            _with(0, _span((0, 3), (10, 12), "json_string@1")),
            "text map piece 0 reads 2 characters of its source through json_string@1 for 3 characters of text, and a "
            "JSON string's escapes only lengthen it",
            id="json-string-shorter",
        ),
        pytest.param(
            _TEXT,
            _with(0, _span((0, 3), (5, 5))),
            "text map piece 0 reads its source from 5 to 5, and a span reads \\[start, end\\) with 0 <= start < end",
            id="from-empty",
        ),
        pytest.param(
            _TEXT,
            _with(0, _span((0, 3), (-1, 2))),
            "text map piece 0 reads its source from -1 to 2",
            id="from-negative",
        ),
        pytest.param(
            _TEXT,
            _with(0, _span((0, 3), (7, 4))),
            "text map piece 0 reads its source from 7 to 4",
            id="from-backwards",
        ),
        pytest.param(
            _TEXT,
            _with(4, _span((8, 13), (20, 25), document="doc_" + "ab" * 16)),
            "text map piece 4 names its source document 'doc_abab",
            id="piece-document-short",
        ),
        pytest.param(
            _TEXT,
            _with(4, _span((8, 13), (20, 25), document=_PAGE_ID.upper())),
            "text map piece 4 names its source document 'DOC_",
            id="piece-document-uppercase",
        ),
        pytest.param(
            _TEXT,
            _with(2, {"at": [4, 7], "literal": "two", "rule": "join@1", "text": "two"}),
            "text map piece 2 is not exactly one of a span",
            id="literal-and-rule",
        ),
        pytest.param(
            _TEXT,
            _with(0, {"at": [0, 3], "from": [10, 13]}),
            "text map piece 0 is not exactly one of a span",
            id="span-without-a-decoder",
        ),
        pytest.param(
            _TEXT,
            _with(1, {"at": [3, 4], "rule": "join@1"}),
            "text map piece 1 is not exactly one of a span",
            id="rule-without-its-text",
        ),
        pytest.param(_TEXT, [], "a text map holds at least one piece", id="no-piece"),
    ],
)
def test_each_check_refuses_its_own_failure_naming_the_piece(
    text: str, pieces: list[dict[str, Any]], refusal: str
) -> None:
    with pytest.raises(ValidationError, match=refusal):
        _document(text, pieces)


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("doc_" + "a" * 63, id="short"),
        pytest.param("doc_" + "A" * 64, id="uppercase"),
        pytest.param("sha256:" + "a" * 64, id="no-doc-prefix"),
        pytest.param("a" * 64, id="bare-digest"),
    ],
)
def test_a_map_naming_its_default_source_by_anything_but_a_document_id_is_refused(source: str) -> None:
    with pytest.raises(ValidationError, match="a text map names its source document .*`doc_` and the SHA-256"):
        _document(_TEXT, _PIECES, source=source)


@pytest.mark.parametrize("decoder", ["json_literal@1", "identity@2", "utf-8", ""])
def test_a_decoder_this_build_does_not_know_is_refused_naming_the_piece(decoder: str) -> None:
    with pytest.raises(ValidationError) as refused:
        _document(_TEXT, _with(4, _span((8, 13), (20, 25), decoder)))

    message = str(refused.value)
    assert "source.pieces.4.decoder" in message, "the piece is named by its place in the map"
    assert f"{decoder!r} is not a text decoder this build knows (identity@1, json_string@1)" in message
    assert TEXT_DECODERS == ("identity@1", "json_string@1")


def test_a_map_holds_up_to_its_cap_and_one_piece_more_is_refused_naming_the_count() -> None:
    assert TEXT_MAP_PIECES == 16_384
    text = "a" * (TEXT_MAP_PIECES + 1)
    pieces = [_literal((place, place + 1), "a") for place in range(TEXT_MAP_PIECES + 1)]

    held = _document(text[:-1], pieces[:-1])
    assert held.source is not None and len(held.source.pieces) == TEXT_MAP_PIECES
    with pytest.raises(
        ValidationError, match="a text map holds 16385 pieces, and TEXT_MAP_PIECES allows 16384: piece 16384 is past"
    ):
        _document(text, pieces)


# --- the host's own form passes --------------------------------------------------------------------------------------


def _excerpt(page: str, parts: list[tuple[str, str]]) -> tuple[str, list[dict[str, Any]]]:
    """An excerpt of ``page`` as a host builds it: each ``("span", passage)`` cut from the page, each
    ``("rule", text)`` written by ``excerpt@1``. The text and its pieces."""
    text, pieces = "", []
    for kind, part in parts:
        at = (len(text), len(text) + len(part))
        if kind == "span":
            start = page.index(part)
            pieces.append(_span(at, (start, start + len(part))))
        else:
            pieces.append(_rule(at, part, rule="excerpt@1"))
        text += part
    return text, pieces


def test_an_excerpt_s_passages_joined_by_excerpt_at_1_s_three_texts_pass() -> None:
    """Adjacent passages are joined by " ", passages apart by " … ", and a cut end is marked "…"."""
    text, pieces = _excerpt(
        _PAGE,
        [
            ("span", "Harrow Tales appeared in 1931."),
            ("rule", " "),
            ("span", "It sold well."),
            ("rule", " … "),
            ("span", "The bound volume followed in 1932."),
            ("rule", "…"),
        ],
    )

    document = _document(text, pieces)

    assert text == "Harrow Tales appeared in 1931. It sold well. … The bound volume followed in 1932.…"
    assert document.source is not None
    assert [piece.rule for piece in document.source.pieces] == [None, "excerpt@1", None, "excerpt@1", None, "excerpt@1"]
    for piece in document.source.pieces:
        if piece.from_ is not None:
            assert _PAGE[slice(*piece.from_)] == text[slice(*piece.at)], "each span is its passage, read as identity@1"


#: Two raw JSON responses a render reads, the first with escaped quotes inside a string.
_RECORDING = '{"title": "Harrow \\"Tales\\"", "year": "1931", "pages": 212}'
_LABEL = '{"name": "Lantern Works", "country": "GB"}'


def _string_at(body: str, value: str) -> tuple[int, int]:
    """Where ``value``, a JSON string's content as written in ``body`` (escapes and all), sits in ``body``."""
    start = body.index(value)
    return start, start + len(value)


def test_a_render_of_json_string_spans_and_literals_across_two_documents_passes() -> None:
    title, year, label = (
        _string_at(_RECORDING, 'Harrow \\"Tales\\"'),
        _string_at(_RECORDING, "1931"),
        _string_at(_LABEL, "Lantern Works"),
    )
    text = 'Title: Harrow "Tales" (1931), on Lantern Works'
    pieces = [
        _literal((0, 7), "Title: "),
        _span((7, 21), title, "json_string@1"),
        _literal((21, 23), " ("),
        _span((23, 27), year, "json_string@1"),
        _literal((27, 33), "), on "),
        _span((33, 46), label, "json_string@1", document=_doc_id(_LABEL)),
    ]
    for piece in pieces:
        if "from" in piece:
            body = _LABEL if "document" in piece else _RECORDING
            raw = body[slice(*piece["from"])]
            assert json.loads(f'"{raw}"') == text[slice(*piece["at"])], "the render decodes from its bodies"

    document = _document(text, pieces, source=_doc_id(_RECORDING))

    assert document.source is not None
    assert document.source.document == _doc_id(_RECORDING)
    assert [piece.document for piece in document.source.pieces] == [None] * 5 + [_doc_id(_LABEL)]
    assert document.model_dump(mode="json")["source"]["pieces"] == pieces


def test_a_source_document_id_is_the_sha256_of_its_exact_utf8_as_a_fetch_record_names_a_body() -> None:
    """A body with no byte-order mark, kept as decoded: its id is ``doc_`` and the digest of its bytes."""
    body = _RECORDING.encode("utf-8")

    assert _doc_id(body.decode("utf-8")) == "doc_" + hashlib.sha256(body).hexdigest()
    assert _doc_id(_PAGE) != _doc_id(_PAGE.replace(" ", "  ", 1)), "no normalization: one more space is another id"


# --- positions are code points ---------------------------------------------------------------------------------------

#: A page whose text holds an astral character (a guitar, two UTF-16 units, four bytes) and a combining acute accent
#: on an "e" (two code points that render as one character).
_ASTRAL_PAGE = "Notes. Café night 🎸 with Renée. Doors at eight."


def test_positions_count_code_points_past_an_astral_character_and_a_combining_mark() -> None:
    first, second = "Café night 🎸 with Renée.", "Doors at eight."
    text = f"{first} — {second}"
    pieces = [
        _span((0, len(first)), _string_at(_ASTRAL_PAGE, first)),
        _literal((len(first), len(first) + 3), " — "),
        _span((len(first) + 3, len(text)), _string_at(_ASTRAL_PAGE, second)),
    ]

    document = _document(text, pieces, source=_doc_id(_ASTRAL_PAGE))

    assert document.source is not None
    assert document.source.pieces[1].at == (25, 28), "25 code points before it; UTF-16 counts 26, UTF-8 30"
    assert len(first.encode("utf-16-le")) // 2 == 26 and len(first.encode("utf-8")) == 30
    shifted = [pieces[0] | {"at": [0, 26], "from": [7, 33]}, _literal((26, 29), " — "), pieces[2] | {"at": [29, 44]}]
    with pytest.raises(ValidationError, match="text map ends at 44 \\(piece 2\\), and its text is 43 characters long"):
        _document(text, shifted, source=_doc_id(_ASTRAL_PAGE))


# --- stored as sent --------------------------------------------------------------------------------------------------


def _excerpted() -> EvidenceDocument:
    text, pieces = _excerpt(
        _PAGE, [("span", "Harrow Tales appeared in 1931."), ("rule", " … "), ("span", "Later years were quiet")]
    )
    return _document(text + "…", [*pieces, _rule((len(text), len(text) + 1), "…", rule="excerpt@1")])


def _evidence(*documents: EvidenceDocument) -> ClaimEvidence:
    return ClaimEvidence(
        segmentation="answer-v1",
        segments=(Segment(text="Harrow Tales appeared in 1931.", unit=0),),
        documents=documents,
    )


def test_a_map_round_trips_through_json_as_sent() -> None:
    document = _excerpted()
    sent = document.model_dump(mode="json")

    assert EvidenceDocument.model_validate_json(json.dumps(sent)) == document
    assert json.loads(document.model_dump_json()) == sent
    assert EvidenceDocument.model_validate(sent).model_dump(mode="json") == sent
    assert TextMap.model_validate(sent["source"]).model_dump(mode="json") == sent["source"]
    assert "from" in sent["source"]["pieces"][0] and "from_" not in sent["source"]["pieces"][0]


def test_a_span_piece_is_built_by_keyword_and_its_stretch_is_written_with_one_spelling() -> None:
    """A typed caller writes ``from_`` (``from`` is a Python keyword); what is written is ``from`` alone, and a piece
    sent with ``from_`` is read as one sent with ``from``."""
    piece = TextMapPiece(at=(0, 3), from_=(10, 13), decoder="identity@1")

    assert piece.from_ == (10, 13)
    assert piece.model_dump(mode="json") == _PIECES[0] == piece.model_dump(mode="json", by_alias=True)
    assert TextMapPiece.model_validate(_PIECES[0]) == piece
    named = TextMapPiece.model_validate({"at": [0, 3], "from_": [10, 13], "decoder": "identity@1"})
    assert named == piece and named.model_dump(mode="json") == _PIECES[0]
    assert TextMapPiece(at=(3, 4), rule="join@1", text=" ").model_dump(mode="json") == _PIECES[1]


def test_a_map_round_trips_through_the_trace_store_the_claim_evidence_uses() -> None:
    storage, store = memory_storage()
    trace = make_eval_trace(trace=[], result_id="res-1", claim_evidence=_evidence(_excerpted()))
    storage.save_eval_result(make_eval_result(id="res-1", scored_at=FIXED_AT), trace)

    loaded = storage.load_eval_trace("res-1", "uni-1")
    stored = store.get(trace.id, "uni-1")

    assert loaded == trace
    assert stored is not None
    assert stored["claim_evidence"]["documents"][0]["source"] == _excerpted().model_dump(mode="json")["source"]


def test_a_document_with_no_map_is_stored_as_before() -> None:
    document = EvidenceDocument(id="page", provenance="run", title="A page", text=_TEXT)

    assert document.source is None
    assert "source" not in document.model_dump(mode="json"), "left out while unset"


def test_a_newer_minor_s_read_keeps_what_it_does_not_know_on_a_document_and_its_map() -> None:
    """The tolerance a 15.28 build reads a 15.29 map under: every field it does not declare on an evidence document is
    kept there, and so is one a newer build adds on a map or a piece, and a decoder it adds is read; each is written
    back where it was found, and refused at this build's own minor."""
    trace = make_eval_trace(trace=[], result_id="res-1", claim_evidence=_evidence(_excerpted()))
    document = trace.to_dict()
    stored = json.loads(json.dumps(document))
    newer = stored["claim_evidence"]["documents"][0]
    newer["provenance_v2"] = {"kept": True}
    newer["source"]["checked_by"] = "a newer build"
    newer["source"]["pieces"][0]["decoder"] = "json_literal@1"
    newer["source"]["pieces"][2]["verified"] = True
    newer_minor = {**stored, "schema_minor": CORE_SCHEMA_MINOR + 1}

    read = EvalTrace.from_dict(newer_minor)

    assert read.to_dict() == newer_minor
    assert read.claim_evidence is not None and read.claim_evidence.documents is not None
    assert read.claim_evidence.documents[0].source is not None
    assert read.claim_evidence.documents[0].source.pieces[0].decoder == "json_literal@1"
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        EvalTrace.from_dict({**newer_minor, "schema_minor": CORE_SCHEMA_MINOR})


# --- the map decides nothing -----------------------------------------------------------------------------------------

_MODEL = "scripted/verify"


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
    """Answers each call with the next scripted reply, and records every prompt pair sent."""

    replies: list[_Reply]
    model_name: str = _MODEL
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> _Reply:
        """The next scripted reply."""
        self.calls.append({"system": system, "user": user, "response_format": response_format})
        return self.replies[len(self.calls) - 1]

    async def aclose(self) -> None:
        """Nothing to release."""

    async def __aenter__(self) -> _FakeScriptedClient:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()


def _case(document: EvidenceDocument) -> EvidenceDocument:
    """``document`` as case evidence, which the truth step reads."""
    return document.model_copy(update={"provenance": "case"})


async def _verified(document: EvidenceDocument) -> tuple[Any, _FakeScriptedClient, ExtractedClaim]:
    """One claim verified against ``document``, its first sentence cited as support: the verification, the client."""
    text = "Harrow Tales appeared in 1931."
    claim = ExtractedClaim(
        segment=0,
        unit=0,
        claim=text,
        excerpt=text.rstrip("."),
        start=0,
        end=len(text) - 1,
        specific=True,
        hedged=False,
        attributed=False,
        scope="world",
        restates=None,
    )
    reply = {
        "claims": [
            {
                "claim": 0,
                "citations": [{"ids": ["S1.1"], "stance": "supports", "subject": "Harrow Tales", "value": "1931"}],
                "suspect": False,
            }
        ]
    }
    client = _FakeScriptedClient([_Reply(content=json.dumps(reply))])
    verifier = ClaimVerifier(
        client=cast(CompletionClient, client),
        pages=PageBudget(per_document_chars=4000, total_chars=8000, window_chars=2000),
        repairs=RepairBudget(rounds=2, max_items_per_cell=10),
    )
    verification = await verifier.verify(
        (claim,), key=None, documents=(_case(document),), ledger=RoleUsageLedger(role="judge")
    )
    return verification, client, claim


async def test_a_map_moves_no_document_digest_evidence_prompt_or_graded_claim() -> None:
    mapped = _excerpted()
    bare = mapped.model_copy(update={"source": None})

    with_map, mapped_client, claim = await _verified(mapped)
    without, bare_client, _ = await _verified(bare)

    assert with_map.documents == without.documents
    assert [(digest.document, digest.sha256) for digest in with_map.documents] == [
        ("page", hashlib.sha256(mapped.text.encode("utf-8")).hexdigest())
    ], "a document's digest is of its text alone"
    assert with_map.evidence == without.evidence
    assert mapped_client.calls == bare_client.calls, "no prompt shows the map"
    assert graded_claims((claim,), with_map, calls_before=0) == graded_claims((claim,), without, calls_before=0)


def test_a_map_moves_no_claim_evidence_digest_and_no_cap_measure() -> None:
    """The digest a grade names, and the payload every cap decision reads, are the same with or without a map; only a
    count that asks for the maps reads them, to tell whether they fit too."""
    mapped = _excerpted()
    bare = mapped.model_copy(update={"source": None})

    assert claim_evidence_digest(_evidence(mapped)) == claim_evidence_digest(_evidence(bare))
    assert claim_evidence_digest(_evidence(bare)) == canonical_digest(_evidence(bare).model_dump(mode="json")), (
        "the digest a grade stored before the map existed names: every field of the evidence"
    )
    assert claim_payload_bytes(_evidence(mapped), {}) == claim_payload_bytes(_evidence(bare), {})
    source = {"source": mapped.model_dump(mode="json")["source"]}
    added = len(json.dumps(source, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    with_maps = claim_payload_bytes(_evidence(mapped), {}, maps=True)
    assert with_maps - claim_payload_bytes(_evidence(bare), {}, maps=True) == added - 1, (
        "asked for, the map's key and value are counted, less the brace the document already had"
    )


# --- the map yields at the byte caps ---------------------------------------------------------------------------------


def test_documents_are_held_to_their_cap_without_their_maps(monkeypatch: pytest.MonkeyPatch) -> None:
    """A map never costs a document its place: documents that fit their cap without their maps are taken whatever
    their maps weigh, and documents that do not fit are refused, maps or none."""
    mapped = _excerpted()
    bare_bytes = len(json.dumps([mapped.model_dump(mode="json", exclude={"source"})], ensure_ascii=False).encode())
    monkeypatch.setattr(models_module, "CLAIM_DOCUMENT_BYTES", bare_bytes + 8)

    taken = _evidence(mapped)
    assert taken.documents is not None and taken.documents[0].source is not None, "taken with its map, as sent"
    longer = mapped.model_copy(update={"source": None, "text": mapped.text + " And more." * 2})
    with pytest.raises(ValidationError, match="CLAIM_DOCUMENT_BYTES allows"):
        _evidence(longer)


def test_a_drop_is_recorded_only_where_no_map_is_left() -> None:
    mapped = _evidence(_excerpted())
    dropped = mapped.without_maps()

    assert dropped.maps_dropped and dropped.documents is not None and dropped.documents[0].source is None
    assert dropped.model_dump(mode="json")["maps_dropped"] is True
    assert "maps_dropped" not in mapped.model_dump(mode="json"), "left out while False"
    assert (
        dropped.without_maps() is dropped and _evidence(_excerpted().model_copy(update={"source": None})).without_maps()
    )
    with pytest.raises(ValidationError, match="records its text maps dropped, and a document still carries one"):
        ClaimEvidence.model_validate({**mapped.model_dump(mode="json"), "maps_dropped": True})


def _near_the_cap(monkeypatch: pytest.MonkeyPatch, evidence: ClaimEvidence) -> int:
    """Set the trace's cap to hold ``evidence`` without its maps and not with them; the cap set."""
    bare, mapped = claim_payload_bytes(evidence, {}), claim_payload_bytes(evidence, {}, maps=True)
    assert bare < mapped
    cap = (bare + mapped) // 2
    monkeypatch.setattr(models_module, "CLAIM_TRACE_BYTES", cap)
    monkeypatch.setattr(grading_module, "CLAIM_TRACE_BYTES", cap)
    return cap


def test_a_trace_is_held_to_its_cap_without_its_maps_and_never_stores_maps_past_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evidence = _evidence(_excerpted())
    _near_the_cap(monkeypatch, evidence)

    with pytest.raises(ValidationError, match="with its documents' text maps, and CLAIM_TRACE_BYTES allows"):
        make_eval_trace(trace=[], claim_evidence=evidence)
    stored = stored_claim_evidence(evidence, {})
    assert stored == evidence.without_maps()
    trace = make_eval_trace(trace=[], claim_evidence=stored)
    assert trace.claim_evidence is not None and trace.claim_evidence.maps_dropped
    assert claim_evidence_digest(stored) == claim_evidence_digest(evidence), "a grade of it still names it"


def test_maps_that_fit_are_stored_and_the_tallies_say_whether_they_were_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evidence = _evidence(_excerpted())
    tally = _tally_of(evidence)

    assert stored_claim_evidence(evidence, {}) is evidence, "where they fit, the maps are stored as sent"
    assert stored_claim_tallies({"rules.claims": tally}, evidence) == {"rules.claims": tally} and not tally.maps_dropped
    _near_the_cap(monkeypatch, evidence)
    dropped = stored_claim_evidence(evidence, {})
    (marked,) = stored_claim_tallies({"rules.claims": tally}, dropped).values()
    assert marked == tally.model_copy(update={"maps_dropped": True})
    assert _tally_of(dropped) == marked, "a tally made again from the stored evidence reads the drop off it"
    assert claim_readings("rules.claims", marked) == claim_readings("rules.claims", tally), "no reading reads the drop"


def _tally_of(evidence: ClaimEvidence) -> ClaimTally:
    """The tally of a grade listing no claim, made from ``evidence`` as every tally is."""
    criterion = ClaimCriterion(
        name="rules.claims",
        guidance="A date is a specific claim.",
        judge="builtin",
        pages=PageBudget(per_document_chars=4000, total_chars=8000, window_chars=2000),
        repairs=RepairBudget(rounds=2, max_items_per_cell=10),
    )
    grade = ClaimGrade(criterion_fingerprint="0" * 64, claim_evidence_digest=claim_evidence_digest(evidence), calls=())
    return grade_tally(grade, evidence, criterion, derivation=None, cut=None)


# --- a re-cut, and a count under a cut --------------------------------------------------------------------------------


def test_a_recut_whose_documents_differ_only_in_their_maps_changes_no_document() -> None:
    stored = _evidence(_excerpted())
    recut = stored.model_copy(
        update={
            "segmentation": "answer-v2",
            "documents": tuple(document.model_copy(update={"source": None}) for document in stored.documents or ()),
        }
    )

    cut = recorded_cut(stored, recut)

    assert cut.segmentation == "answer-v2", "the cut is recorded; the trace keeps the map it stores"
    assert recorded_cut(stored.without_maps(), stored).segmentation == "answer-v1", "a stored drop is no change either"
    changed = recut.model_copy(
        update={"documents": tuple(d.model_copy(update={"title": "Another"}) for d in recut.documents or ())}
    )
    with pytest.raises(ValueError, match="changed the cell's documents or session record"):
        recorded_cut(stored, changed)


def test_a_count_under_a_cut_keeps_a_stored_map_whose_decoder_only_a_newer_minor_knows() -> None:
    """A trace a newer build wrote, holding a decoder this build does not know, is counted under a recorded cut as any
    stored cell is: the evidence is read once, by the stored read, and never read again outside it."""
    trace = make_eval_trace(trace=[], result_id="res-1", claim_evidence=_evidence(_excerpted()))
    stored = json.loads(json.dumps(trace.to_dict()))
    stored["claim_evidence"]["documents"][0]["source"]["pieces"][0]["decoder"] = "json_literal@1"
    read = EvalTrace.from_dict({**stored, "schema_minor": CORE_SCHEMA_MINOR + 1})
    assert read.claim_evidence is not None

    counted = counted_evidence(
        ClaimCut(segmentation="answer-v2", segments=(CutSegment(unit=0, tags={"entity": "almanac"}),)),
        read.claim_evidence,
    )

    assert counted.segmentation == "answer-v2" and counted.segments[0].tags == {"entity": "almanac"}
    assert counted.documents == read.claim_evidence.documents
    assert counted.documents is not None and counted.documents[0].source is not None
    assert counted.documents[0].source.pieces[0].decoder == "json_literal@1"


# --- one owner of what is provenance, and the cap's reserved bytes -----------------------------------------------------


def test_what_is_provenance_is_said_once_on_the_evidence_and_every_reader_reads_it() -> None:
    mapped = _evidence(_excerpted())
    dropped = mapped.without_maps()

    assert ClaimEvidence.DOCUMENT_PROVENANCE == frozenset({"source"})
    assert mapped.provenance_free() == dropped.provenance_free(), "a map, and the record of its drop, are provenance"
    assert "maps_dropped" not in mapped.provenance_free()
    documents = mapped.model_dump(mode="json")["documents"]
    assert mapped.provenance_free()["documents"][0].keys() == documents[0].keys() - {"source"}
    assert mapped.measured() == {**mapped.provenance_free(), "maps_dropped": True}, "a decision reserves the record"
    assert claim_evidence_digest(mapped) == canonical_digest(mapped.provenance_free())
    decided = {"claim_evidence": mapped.measured(), "claim_grades": {}, "claim_grades_replaced": {}}
    assert claim_payload_bytes(mapped, {}) == len(
        json.dumps(decided, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


def test_evidence_stored_with_its_maps_dropped_at_exactly_the_cap_is_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every decision reserves the record of a drop, so a payload decided at exactly the cap is stored within it with
    its maps dropped; the same evidence over it by the record's bytes is refused when built, as every decision refuses
    it, mapped or not."""
    mapped = _evidence(_excerpted())
    kept = stored_claim_evidence(mapped, {})
    decided = claim_payload_bytes(mapped, {})
    monkeypatch.setattr(models_module, "CLAIM_TRACE_BYTES", decided)
    monkeypatch.setattr(grading_module, "CLAIM_TRACE_BYTES", decided)

    dropped = stored_claim_evidence(mapped, {})
    trace = make_eval_trace(trace=[], claim_evidence=dropped)

    assert kept is mapped and dropped == mapped.without_maps()
    assert trace.stored_claims_bytes() <= decided
    # Below what the dropped evidence is stored at, the same evidence with no map and no drop is refused alike: the
    # record's bytes are reserved for every cell, mapped or not.
    monkeypatch.setattr(models_module, "CLAIM_TRACE_BYTES", trace.stored_claims_bytes() - 1)
    unmapped = mapped.model_copy(update={"documents": dropped.documents})
    assert unmapped.measured() == dropped.measured()
    for evidence in (dropped, unmapped):
        with pytest.raises(ValidationError, match="CLAIM_TRACE_BYTES allows"):
            make_eval_trace(trace=[], claim_evidence=evidence)


def test_a_stored_trace_whose_maps_do_not_fit_is_read_as_stored_and_its_next_write_drops_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A build before the maps keeps them unread and measures its cap without them, so it can store a trace whose maps
    no longer fit beside what it added, stamped at the newest minor it read. This build reads it exactly as stored,
    maps and all, never refused and never changed, so a re-measure of it records no drop; its next write decides the
    drop, with the record's bytes reserved, and stays within the cap. Building such a trace with its maps is refused."""
    mapped = _evidence(_excerpted())
    stored = make_eval_trace(trace=[], result_id="res-1", claim_evidence=mapped).to_dict()
    decided = claim_payload_bytes(mapped, {})
    for module in (models_module, grading_module):
        monkeypatch.setattr(module, "CLAIM_TRACE_BYTES", decided)
    assert claim_payload_bytes(mapped, {}, maps=True) > decided, "its maps no longer fit"

    read = EvalTrace.from_dict(stored)

    assert read.claim_evidence == mapped and read.to_dict() == stored, "read as stored, and never changed"
    assert not _tally_of(mapped).maps_dropped, "a re-measure of it records no drop: none was made"
    written = stored_claim_evidence(mapped, read.claim_grades, read.claim_grades_replaced)
    assert written == mapped.without_maps(), "its next write drops them, and records it"
    rewritten = read.model_copy(update={"claim_evidence": written})
    assert rewritten.stored_claims_bytes() <= decided
    assert EvalTrace.model_validate(rewritten.model_dump()) == rewritten, "a write within the cap, reservation and all"
    with pytest.raises(ValidationError, match="CLAIM_TRACE_BYTES allows"):
        make_eval_trace(trace=[], result_id="res-1", claim_evidence=mapped)


def test_a_stored_trace_within_the_drop_records_bytes_of_the_cap_is_read_as_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored trace whose payload without its maps sits within the record's bytes of the cap is read as stored: the
    read adds nothing, so it never reads back over the cap. A write of it is decided with the reservation, which
    refuses it before anything is stored over the cap."""
    mapped = _evidence(_excerpted())
    stored = make_eval_trace(trace=[], result_id="res-1", claim_evidence=mapped).to_dict()
    bare = len(
        json.dumps({"claim_evidence": mapped.provenance_free()}, ensure_ascii=False, separators=(",", ":")).encode()
    )
    monkeypatch.setattr(models_module, "CLAIM_TRACE_BYTES", bare + 8)

    read = EvalTrace.from_dict(stored)

    assert read.claim_evidence == mapped and read.to_dict() == stored
    with pytest.raises(ValidationError, match="CLAIM_TRACE_BYTES allows"):
        EvalTrace.model_validate(read.model_copy(update={"claim_evidence": mapped.without_maps()}).model_dump())
    monkeypatch.setattr(models_module, "CLAIM_TRACE_BYTES", bare + 10_000)
    assert EvalTrace.from_dict(stored).claim_evidence == mapped, "maps that fit are read as stored too"
