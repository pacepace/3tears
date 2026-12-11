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
  before the map existed names; it counts toward the trace's bytes.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

import pytest
from pydantic import ValidationError

from packages.evals.tests.clock_support import FIXED_AT
from packages.evals.tests.factories import make_eval_result, make_eval_trace, memory_storage
from threetears.evals.kernel import RoleUsageLedger
from threetears.evals.kernel.claims.extraction import ExtractedClaim
from threetears.evals.kernel.claims.grading import claim_evidence_digest, claim_payload_bytes
from threetears.evals.kernel.claims.verification import ClaimVerifier, graded_claims
from threetears.evals.schema import (
    TEXT_DECODERS,
    TEXT_MAP_PIECES,
    ClaimEvidence,
    EvalTrace,
    EvidenceDocument,
    PageBudget,
    RepairBudget,
    Segment,
    TextMap,
    TextMapPiece,
)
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
    return EvidenceDocument(
        id="page",
        provenance="run",
        title="A page",
        text=text,
        source={"document": source, "pieces": pieces},
        **more,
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
    assert TextMapPiece(at=(0, 3), from_=(10, 13), decoder="identity@1").model_dump(mode="json") == _PIECES[0]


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
        client=client,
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


def test_a_map_moves_no_claim_evidence_digest_and_counts_toward_the_trace_s_bytes() -> None:
    mapped = _excerpted()
    bare = mapped.model_copy(update={"source": None})

    assert claim_evidence_digest(_evidence(mapped)) == claim_evidence_digest(_evidence(bare))
    assert claim_evidence_digest(_evidence(bare)) == canonical_digest(_evidence(bare).model_dump(mode="json")), (
        "the digest a grade stored before the map existed names: every field of the evidence"
    )
    source = {"source": mapped.model_dump(mode="json")["source"]}
    added = len(json.dumps(source, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert claim_payload_bytes(_evidence(mapped), {}) - claim_payload_bytes(_evidence(bare), {}) == added - 1, (
        "the map's key and value, less the brace the document already had, count toward CLAIM_TRACE_BYTES"
    )
