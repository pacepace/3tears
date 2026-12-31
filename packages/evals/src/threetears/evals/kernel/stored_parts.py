"""Large documents stored in parts: a head a listing reads, and the rest in parts of bounded size.

An analysis holds every aspect's frozen bundle, and a report snapshot holds its campaign's bundle and report input
whole. Both grow with the campaign: a real one runs to many megabytes, almost all of it the bundle's trials. Stored as
one row, such a document makes every row-at-a-time operation on its table (a copy, a statistics sample, a replica's
catch-up) handle a value the size of the report. So a document of either type larger than :data:`STORED_PART_BYTES`
is stored as several documents, none larger than it:

- **the head**, a document of the type's own ``doc_type`` under the document's own id, holding the fields its
  listings and indexes read (:data:`ANALYSIS_HEAD_FIELDS`, :data:`SNAPSHOT_HEAD_FIELDS`) and a manifest under
  :data:`MANIFEST_FIELD`: how many parts there are, and the sha256 of their joined text;
- **the parts**, each a document of the part type (``eval_analysis_part``, ``eval_report_snapshot_part``) naming its
  head (``head_id``) and its place (``ordinal``), whose ``text`` is a slice of every other field of the document as
  one ASCII JSON object. A part's id is :func:`stored_part_id` of its head, the digest and its place, so the same
  content always names the same parts, and a part written for other content is never mistaken for one of these.

A document that fits the bound is stored whole, as every document of these types was before parts existed, and reads
as it always did: a row with no manifest is a whole document. So no stored document needs rewriting to be read; an
operator shrinks the ones written whole that exceed the bound with ``EvalStorage.split_stored_documents``.

**The bound is on the stored row.** Every part, envelope included, is at most :data:`STORED_PART_BYTES` characters of
canonical JSON, which is ASCII, so it is the row's size in bytes as a JSON text column holds it and an upper bound on
it in any store that keeps the text unescaped. A part's text is cut so that its JSON escaping (a quote or a backslash
is two characters) stays inside the bound. Cutting text rather than fields is what makes it a bound: one aspect's
trials can be megabytes on their own.

Nothing here reads or writes a store: :class:`~threetears.evals.kernel.storage.EvalStorage` writes the parts before the
head and reads them through the store port's own batched read, so a host's store adapter sees more documents, of two
more types, and nothing new.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, Final, Literal, Self

from pydantic import Field, model_validator

from threetears.evals.schema.base import EvalDocumentModel, VerbatimText
from threetears.evals.schema.hashing import bytes_digest, canonical_json
from threetears.evals.schema.models import SchemaVersion
from threetears.evals.schema.versioning import REGENERABLE_SCHEMA_VERSION

#: The most characters of canonical JSON one stored row of a split document holds, envelope included: 256 KiB. Small
#: enough that a row stays an ordinary row for every operation that handles rows one at a time, and a report of 15 MB
#: is about sixty rows, read a page of them at a time; large enough that each row's envelope is a negligible share.
STORED_PART_BYTES: Final[int] = 262_144

#: The head's field naming its parts: ``{"count": <parts>, "digest": <sha256 of their joined text>}``. No model
#: declares it; the storage that joins a head to its parts removes it before the document is read.
MANIFEST_FIELD: Final = "stored_parts"

#: The stored analysis's field keeping what a listing says of it, worked out once from its frozen evidence
#: (:class:`~threetears.evals.ops.analysis_listed.ListedAnalysis`). No model declares it: the storage that reads an
#: analysis whole removes it, and one that writes an analysis whole writes none, so it never outlives the evidence it was
#: worked out from. A stored analysis without it is listed all the same, read whole once.
LISTED_FIELD: Final = "listed"

#: The hex digits of the content digest a part's id carries.
_ID_DIGITS: Final = 16

#: What an analysis's head keeps: what a listing orders, filters and names it by, and the small fields describing it.
#: Every other field (its aspects' frozen bundles, the campaign bundle, the design snapshot, a retired memo and its
#: resolutions, the runs and models it covers) goes to its parts.
ANALYSIS_HEAD_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "doc_type",
        "schema_version",
        "scope_id",
        "campaign_id",
        "subject_id",
        "subject_kind",
        "behavior",
        "generation",
        "report_plan_id",
        "report_doc_id",
        "recommended_variant_key",
        "judged_tier_rule",
        "archived",
        "archived_reason",
        "created_at",
        LISTED_FIELD,
    }
)

#: What a report snapshot's head keeps: its identity, its provenance and its digests. Its report input, the bundle it
#: was built from and its examples' result ids go to its parts.
SNAPSHOT_HEAD_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "doc_type",
        "schema_version",
        "scope_id",
        "campaign_id",
        "source",
        "analysis_id",
        "report_input_digest",
        "bundle_fingerprint",
        "bundle_assembled_at",
        "created_by",
        "created_at",
    }
)


class PartsUnjoined(ValueError):
    """A head's manifest and the parts stored for it do not make one document: a part is missing, extra or altered."""


def stored_part_id(head_id: str, digest: str, ordinal: int) -> str:
    """The id of one part of a split document: the head's id, the content's digest and the part's place.

    :param head_id: The id of the document the part belongs to.
    :ptype head_id: str
    :param digest: The sha256 of the document's joined part text.
    :ptype digest: str
    :param ordinal: The part's place, from 0.
    :ptype ordinal: int
    :return: ``<head id>:part:<16 hex digits of the digest>:<ordinal>``.
    :rtype: str
    """
    return f"{head_id}:part:{digest[:_ID_DIGITS]}:{ordinal}"


class _StoredPart(EvalDocumentModel):
    """The fields every part of a split document carries; each part type adds its ``doc_type``."""

    id: str = Field(min_length=1, description="`stored_part_id(head_id, digest, ordinal)`.")
    schema_version: SchemaVersion = REGENERABLE_SCHEMA_VERSION
    scope_id: str = Field(min_length=1)
    head_id: str = Field(min_length=1, description="The id of the document this is a part of, stored under it.")
    ordinal: int = Field(ge=0, description="The part's place among its document's parts, from 0.")
    text: VerbatimText = Field(
        description="A slice of the document's content as one ASCII JSON object; joined in order."
    )

    @model_validator(mode="after")
    def check_id(self) -> Self:
        """Refuse an id that does not name its head and its place.

        :return: This part, unchanged.
        :raises ValueError: ``id`` is not ``<head_id>:part:<digest>:<ordinal>``.
        """
        prefix, _, ordinal = self.id.rpartition(":")
        if not prefix.startswith(f"{self.head_id}:part:") or ordinal != str(self.ordinal):
            raise ValueError(f"a stored part's id names its head {self.head_id!r} and its place {self.ordinal}")
        return self


class EvalAnalysisPart(_StoredPart):
    """One part of an analysis stored in parts (``eval_analysis_part``): derived and regenerable, like its head."""

    doc_type: Literal["eval_analysis_part"] = "eval_analysis_part"


class EvalReportSnapshotPart(_StoredPart):
    """One part of a report snapshot stored in parts (``eval_report_snapshot_part``): derived and regenerable."""

    doc_type: Literal["eval_report_snapshot_part"] = "eval_report_snapshot_part"


def _encoded_size(document: Mapping[str, Any]) -> int:
    """The characters ``document`` takes as canonical JSON, which is ASCII: its size as a stored row."""
    return len(canonical_json(document))


def _slices(text: str, budget: int) -> list[str]:
    """``text`` cut in order into slices whose JSON string encoding adds at most ``budget`` characters each.

    ``text`` is ASCII JSON, so the only characters its encoding as a JSON string doubles are a quote and a backslash
    (a control character is already escaped inside it). A window over the budget is cut back by what it is over, never
    below half the budget: that many characters fit whatever they are, so a window of nothing but quotes and
    backslashes is still a slice, and every slice moves on.
    """
    slices: list[str] = []
    start = 0
    while start < len(text):
        piece = text[start : start + budget]
        while (over := len(piece) + piece.count('"') + piece.count("\\") - budget) > 0:
            piece = piece[: max(len(piece) - over, budget // 2, 1)]
        slices.append(piece)
        start += len(piece)
    return slices


def split_document(
    document: Mapping[str, Any], *, part_doc_type: str, head_fields: frozenset[str]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """``document`` as it is stored: whole when it fits :data:`STORED_PART_BYTES`, else a head and its parts.

    :param document: The document as its model's ``to_dict`` gives it, carrying its ``id`` and ``scope_id``.
    :ptype document: Mapping[str, Any]
    :param part_doc_type: The ``doc_type`` of its parts.
    :ptype part_doc_type: str
    :param head_fields: The fields its head keeps; every other field goes to the parts.
    :ptype head_fields: frozenset[str]
    :return: ``(head, parts)``: the document itself and no parts when it fits, else its head, carrying the manifest
        (:data:`MANIFEST_FIELD`), and the parts in order.
    :rtype: tuple[dict[str, Any], list[dict[str, Any]]]
    :raises ValueError: The document already carries a manifest, or a part's envelope alone (its ids and scope) leaves
        no room in the bound for text.
    """
    if MANIFEST_FIELD in document:
        raise ValueError(f"document {document.get('id')!r} already carries {MANIFEST_FIELD!r}, a stored head's field")
    whole = dict(document)
    if _encoded_size(whole) <= STORED_PART_BYTES:
        return whole, []
    head = {field: value for field, value in whole.items() if field in head_fields}
    content = {field: value for field, value in whole.items() if field not in head_fields}
    # Insertion order kept, not sorted: the joined document has every field in the order it was written.
    text = json.dumps(content, ensure_ascii=True, separators=(",", ":"))
    digest = bytes_digest(text.encode("ascii"))
    head_id, scope_id = str(whole["id"]), str(whole["scope_id"])
    # Wider than any ordinal the text can need (there are never more parts than characters), so no part's envelope is
    # wider than this one.
    widest_ordinal = 10 ** len(str(len(text)))
    envelope = _encoded_size(
        {
            "id": stored_part_id(head_id, digest, widest_ordinal),
            "doc_type": part_doc_type,
            "schema_version": REGENERABLE_SCHEMA_VERSION,
            "scope_id": scope_id,
            "head_id": head_id,
            "ordinal": widest_ordinal,
            "text": "",
        }
    )
    budget = STORED_PART_BYTES - envelope
    if budget < 2:
        raise ValueError(f"document {head_id!r}'s part envelope leaves no room for text in {STORED_PART_BYTES}")
    parts = [
        {
            "id": stored_part_id(head_id, digest, ordinal),
            "doc_type": part_doc_type,
            "schema_version": REGENERABLE_SCHEMA_VERSION,
            "scope_id": scope_id,
            "head_id": head_id,
            "ordinal": ordinal,
            "text": piece,
        }
        for ordinal, piece in enumerate(_slices(text, budget))
    ]
    head[MANIFEST_FIELD] = {"count": len(parts), "digest": digest}
    return head, parts


def manifest_part_ids(head: Mapping[str, Any]) -> list[str] | None:
    """The ids of the parts a stored head names, in order; ``None`` for a document stored whole.

    :param head: A stored document of a type stored in parts.
    :ptype head: Mapping[str, Any]
    :return: The part ids, or ``None`` when it carries no manifest.
    :rtype: list[str] | None
    :raises PartsUnjoined: The manifest is not a count and a digest.
    """
    manifest = head.get(MANIFEST_FIELD)
    if manifest is None:
        return None
    count = manifest.get("count") if isinstance(manifest, Mapping) else None
    digest = manifest.get("digest") if isinstance(manifest, Mapping) else None
    if not isinstance(count, int) or isinstance(count, bool) or count < 1 or not isinstance(digest, str):
        raise PartsUnjoined(f"document {head.get('id')!r} carries a manifest that names no parts: {manifest!r}")
    return [stored_part_id(str(head["id"]), digest, ordinal) for ordinal in range(count)]


def join_document(head: Mapping[str, Any], parts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The document a head and its parts were split from, with the manifest removed.

    :param head: The stored head, carrying its manifest.
    :ptype head: Mapping[str, Any]
    :param parts: The parts stored for it, in any order.
    :ptype parts: Sequence[Mapping[str, Any]]
    :return: The document, every field as it was split.
    :rtype: dict[str, Any]
    :raises PartsUnjoined: A part the manifest names is missing, a part is not one of them, their joined text does not
        digest to the manifest's digest, or it is not a JSON object of fields the head does not hold.
    """
    wanted = manifest_part_ids(head)
    if wanted is None:
        return dict(head)
    by_id = {str(part.get("id")): part for part in parts}
    if missing := [part_id for part_id in wanted if part_id not in by_id]:
        raise PartsUnjoined(
            f"document {head.get('id')!r} names {len(wanted)} stored parts, and {missing} are not stored"
        )
    if extra := sorted(set(by_id) - set(wanted)):
        raise PartsUnjoined(f"document {head.get('id')!r} was handed parts its manifest does not name: {extra}")
    text = "".join(str(by_id[part_id].get("text", "")) for part_id in wanted)
    if bytes_digest(text.encode("ascii", errors="replace")) != head[MANIFEST_FIELD]["digest"]:
        raise PartsUnjoined(f"document {head.get('id')!r}'s stored parts do not join to the content its head digested")
    content = json.loads(text)
    if not isinstance(content, dict) or set(content) & set(head):
        raise PartsUnjoined(f"document {head.get('id')!r}'s parts hold no content its head lacks")
    joined = {field: value for field, value in head.items() if field != MANIFEST_FIELD}
    joined.update(content)
    return joined


__all__ = [
    "ANALYSIS_HEAD_FIELDS",
    "LISTED_FIELD",
    "MANIFEST_FIELD",
    "SNAPSHOT_HEAD_FIELDS",
    "EvalAnalysisPart",
    "EvalReportSnapshotPart",
    "PartsUnjoined",
    "join_document",
    "manifest_part_ids",
    "split_document",
]
