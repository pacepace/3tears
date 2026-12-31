"""An analysis or report snapshot too large for one stored row is stored as a head and parts, none past the bound.

Contracts held here, on the in-memory store and the SQLite store alike:

- **round trip**: a large analysis and a large snapshot read back byte-equal (as canonical JSON) through every public
  read, by id and in each listing, and an unchanged rewrite writes no part;
- **the bound**: no stored row of either, head or part, is longer than ``STORED_PART_BYTES`` characters of canonical
  JSON, and the head carries what listings read;
- **a document stored whole still reads**: one written as a single row before parts existed reads as it always did,
  and ``split_stored_documents`` stores it in parts once, safely, and reads the same afterwards;
- **every delete removes the parts**: ``delete_analysis``, ``delete_report_snapshot``, ``drop_all_analyses``,
  ``drop_derived``, ``reset_core`` and the operator wipe leave no part behind, and a rewrite to other content leaves
  none of the old content's;
- **a missing part is refused, never read short**: the read raises ``UnreadableRecordError`` naming the document;
- **the export carries the parts**: a campaign's closure holds each part, and an export loaded into a fresh store reads
  the analysis whole, with or without the action's ceiling.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator
from functools import cache, wraps
from pathlib import Path
from typing import Any, cast

import pytest

from packages.evals.tests.factories import make_analysis
from packages.evals.tests.fixtures.writer_cases.export_held_out_cases import held_out_path
from packages.evals.tests.ops_support import TOYHOST_SCOPE, ops_fixture
from threetears.evals.harness.writer_cases import WriterCaseFile
from threetears.evals.kernel import ConflictError, DocumentLeftWhole, UnreadableRecordError
from threetears.evals.kernel.campaign import EvalAnalysis
from threetears.evals.kernel.report_snapshot import EvalReportSnapshot
from threetears.evals.kernel.storage import EvalStorage
from threetears.evals.kernel.stored_parts import MANIFEST_FIELD, STORED_PART_BYTES, split_document
from threetears.evals.ops import campaign_export
from threetears.evals.schema.hashing import canonical_json
from threetears.evals.schema.store_port import DocumentStore
from threetears.evals.storage import InMemoryDocumentStore, SqliteDocumentStore

#: The largest held-out writer case: a real campaign's snapshot of about 13 MB, nearly all of it its bundle's trials.
LARGE_CASE = "discodon-kairo-persona-r1-01a16bd4"

PART_TYPES = ("eval_analysis_part", "eval_report_snapshot_part")


@cache
def _large_snapshot_document() -> dict[str, Any]:
    return WriterCaseFile.read(held_out_path(LARGE_CASE)).snapshot.to_dict()


def large_snapshot(scope_id: str = "uni-1") -> EvalReportSnapshot:
    """The large case's snapshot, in ``scope_id``."""
    return EvalReportSnapshot.from_dict({**_large_snapshot_document(), "scope_id": scope_id})


def large_analysis(scope_id: str = "uni-1", campaign_id: str = "campaign-1", **overrides: Any) -> EvalAnalysis:
    """An analysis carrying the large case's whole bundle as its campaign bundle: as large as a real one."""
    bundle = _large_snapshot_document()["bundle"]
    return make_analysis(scope_id=scope_id, campaign_id=campaign_id, campaign_bundle=bundle, **overrides)


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[DocumentStore]:
    if request.param == "memory":
        yield InMemoryDocumentStore()
        return
    with SqliteDocumentStore(tmp_path / "evals.sqlite") as sqlite_store:
        yield sqlite_store


def rows(store: DocumentStore, scope_id: str, doc_type: str) -> list[dict[str, Any]]:
    return store.by_doc_type(doc_type, scope_id)


def same(left: EvalAnalysis | EvalReportSnapshot | None, right: EvalAnalysis | EvalReportSnapshot) -> bool:
    assert left is not None
    return canonical_json(left.to_dict()) == canonical_json(right.to_dict())


# --- round trip and bound ----------------------------------------------------------------------------------------------


def test_a_large_analysis_round_trips_through_every_read_and_no_row_passes_the_bound(store: DocumentStore) -> None:
    storage = EvalStorage(store)
    analysis = large_analysis()
    assert len(canonical_json(analysis.to_dict())) > 40 * STORED_PART_BYTES, "the control: a real report's size"
    storage.save_analysis(analysis)

    (head,) = rows(store, "uni-1", "eval_analysis")
    parts = rows(store, "uni-1", "eval_analysis_part")
    assert head[MANIFEST_FIELD]["count"] == len(parts) > 40
    assert "campaign_bundle" not in head and "aspects" not in head
    assert {head["campaign_id"], head["created_at"], head["archived"]} == {"campaign-1", analysis.created_at, False}
    for row in [head, *parts]:
        assert len(canonical_json(row)) <= STORED_PART_BYTES, row["id"]

    assert same(storage.load_analysis(analysis.id, "uni-1"), analysis)
    (listed,) = storage.list_analyses_by_campaign("campaign-1", "uni-1")
    assert same(listed, analysis)
    assert same(storage.load_reported_analysis("campaign-1", "uni-1"), analysis)
    assert storage.analysis_archived(analysis.id, "uni-1") is False
    assert storage.analyses_archived([analysis.id], "uni-1") == {analysis.id: False}


@pytest.mark.parametrize("run", ['"', "\\"], ids=["quotes", "backslashes"])
def test_a_long_run_of_quotes_or_backslashes_is_split_within_the_bound(run: str) -> None:
    """Flips if a slice window of nothing but characters JSON doubles is cut to the empty text, which never moves on:
    the save looped until the process ran out of memory."""
    document = {"id": "a-1", "scope_id": "uni-1", "body": run * (2 * STORED_PART_BYTES)}

    head, parts = split_document(
        document, part_doc_type="eval_analysis_part", head_fields=frozenset({"id", "scope_id"})
    )

    assert head[MANIFEST_FIELD]["count"] == len(parts) > 4
    assert all(part["text"] and len(canonical_json(part)) <= STORED_PART_BYTES for part in parts)
    assert json.loads("".join(part["text"] for part in parts)) == {"body": document["body"]}


def test_a_large_snapshot_round_trips_and_no_row_passes_the_bound(store: DocumentStore) -> None:
    storage = EvalStorage(store)
    snapshot = large_snapshot()
    storage.save_report_snapshot(snapshot)

    (head,) = rows(store, "uni-1", "eval_report_snapshot")
    parts = rows(store, "uni-1", "eval_report_snapshot_part")
    assert head[MANIFEST_FIELD]["count"] == len(parts) > 40
    assert "bundle" not in head and "report_input" not in head
    assert head["report_input_digest"] == snapshot.report_input_digest
    for row in [head, *parts]:
        assert len(canonical_json(row)) <= STORED_PART_BYTES, row["id"]

    assert same(storage.load_report_snapshot(snapshot.id, "uni-1"), snapshot)
    assert storage.report_snapshot_stored(snapshot.id, "uni-1")


def test_a_document_that_fits_one_row_is_stored_whole(store: DocumentStore) -> None:
    storage = EvalStorage(store)
    analysis = make_analysis()
    storage.save_analysis(analysis)

    (row,) = rows(store, "uni-1", "eval_analysis")
    assert MANIFEST_FIELD not in row and row == analysis.to_dict()
    assert rows(store, "uni-1", "eval_analysis_part") == []
    assert same(storage.load_analysis(analysis.id, "uni-1"), analysis)


def test_a_rewrite_writes_no_unchanged_part_and_drops_the_old_content_s(store: DocumentStore) -> None:
    storage = EvalStorage(store)
    analysis = large_analysis()
    storage.save_analysis(analysis)
    first = {row["id"]: row for row in rows(store, "uni-1", "eval_analysis_part")}

    archived = analysis.model_copy(update={"archived": True, "archived_reason": "superseded"})
    storage.save_analysis(archived)
    assert {row["id"]: row for row in rows(store, "uni-1", "eval_analysis_part")} == first, "the parts are unchanged"
    assert same(storage.load_analysis(analysis.id, "uni-1"), archived)

    smaller = archived.model_copy(update={"campaign_bundle": {"schema_version": 1, "aspects": []}})
    storage.save_analysis(smaller)
    assert rows(store, "uni-1", "eval_analysis_part") == [], "a document that now fits leaves no part behind"
    assert same(storage.load_analysis(analysis.id, "uni-1"), smaller)


def test_a_freeze_that_finds_the_snapshot_stored_leaves_none_of_its_own_parts(store: DocumentStore) -> None:
    storage = EvalStorage(store)
    snapshot = large_snapshot()
    storage.save_report_snapshot(snapshot)
    stored = {row["id"] for row in rows(store, "uni-1", "eval_report_snapshot_part")}

    other = snapshot.model_copy(update={"bundle_assembled_at": "2026-11-29T00:00:00+00:00"})
    rebundled = other.model_copy(update={"bundle": {**(other.bundle or {}), "assembled_again": True}})
    with pytest.raises(ConflictError):
        storage.save_report_snapshot(rebundled)
    assert {row["id"] for row in rows(store, "uni-1", "eval_report_snapshot_part")} == stored
    assert same(storage.load_report_snapshot(snapshot.id, "uni-1"), snapshot)


# --- documents stored whole ------------------------------------------------------------------------------------------


def test_a_large_document_stored_whole_still_reads_and_is_split_once(store: DocumentStore) -> None:
    storage = EvalStorage(store)
    analysis, snapshot = large_analysis(), large_snapshot()
    small = make_analysis(campaign_id="campaign-2")
    # As every build before parts stored them: one row each, whole.
    for document in (analysis.to_dict(), snapshot.to_dict(), small.to_dict()):
        store.upsert(document)

    assert same(storage.load_analysis(analysis.id, "uni-1"), analysis)
    (listed,) = storage.list_analyses_by_campaign("campaign-1", "uni-1")
    assert same(listed, analysis)
    assert same(storage.load_reported_analysis("campaign-1", "uni-1"), analysis)
    assert same(storage.load_report_snapshot(snapshot.id, "uni-1"), snapshot)

    assert storage.split_stored_documents(["uni-1", "uni-2"]).counts == {"eval_analysis": 1, "eval_report_snapshot": 1}
    for doc_type in ("eval_analysis", "eval_report_snapshot", *PART_TYPES):
        for row in rows(store, "uni-1", doc_type):
            assert len(canonical_json(row)) <= STORED_PART_BYTES, row["id"]
    assert same(storage.load_analysis(analysis.id, "uni-1"), analysis)
    assert same(storage.load_analysis(small.id, "uni-1"), small)
    assert same(storage.load_report_snapshot(snapshot.id, "uni-1"), snapshot)
    assert storage.split_stored_documents(["uni-1"]).counts == {"eval_analysis": 0, "eval_report_snapshot": 0}


class _Racing:
    """The store, with another writer rewriting the document between a split's read and its write, the first ``times``
    reads."""

    def __init__(self, inner: DocumentStore, times: int) -> None:
        self.inner = inner
        self.left = times

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def get_with_etag(self, doc_id: str, scope_id: str) -> tuple[dict[str, Any] | None, str | None]:
        read = self.inner.get_with_etag(doc_id, scope_id)
        if self.left:
            self.left -= 1
            self.inner.merge_fields(doc_id, scope_id, {"archived": True, "archived_reason": f"race {self.left}"})
        return read


def test_a_split_that_loses_every_race_leaves_the_winner_whole_and_no_part_and_says_so(
    store: DocumentStore, caplog: pytest.LogCaptureFixture
) -> None:
    analysis = large_analysis()
    store.upsert(analysis.to_dict())
    storage = EvalStorage(store)
    racing = EvalStorage(cast(DocumentStore, _Racing(store, times=1000)))
    with caplog.at_level(logging.WARNING):
        split = racing.split_stored_documents(["uni-1"])
    assert split.counts == {"eval_analysis": 0, "eval_report_snapshot": 0}
    assert split.left_whole == [DocumentLeftWhole(scope_id="uni-1", doc_type="eval_analysis", doc_id=analysis.id)]
    assert rows(store, "uni-1", "eval_analysis_part") == []
    loaded = storage.load_analysis(analysis.id, "uni-1")
    assert loaded is not None and loaded.archived
    (said,) = [record.getMessage() for record in caplog.records if "still stored whole" in record.getMessage()]
    assert analysis.id in said and "uni-1" in said


def test_a_split_that_loses_one_race_splits_what_the_winner_wrote(
    store: DocumentStore, caplog: pytest.LogCaptureFixture
) -> None:
    """Archiving an analysis rewrites one field and leaves it whole, so a split that gave up there left it whole too,
    counted as one with nothing to split."""
    analysis = large_analysis()
    store.upsert(analysis.to_dict())
    racing = EvalStorage(cast(DocumentStore, _Racing(store, times=1)))
    with caplog.at_level(logging.WARNING):
        split = racing.split_stored_documents(["uni-1"])
    assert split.counts == {"eval_analysis": 1, "eval_report_snapshot": 0} and split.left_whole == []
    (head,) = rows(store, "uni-1", "eval_analysis")
    assert MANIFEST_FIELD in head and len(canonical_json(head)) <= STORED_PART_BYTES
    assert {part["head_id"] for part in rows(store, "uni-1", "eval_analysis_part")} == {analysis.id}
    loaded = EvalStorage(store).load_analysis(analysis.id, "uni-1")
    assert (
        loaded is not None
        and loaded.archived
        and same(loaded.model_copy(update={"archived": False, "archived_reason": analysis.archived_reason}), analysis)
    )
    assert not [record for record in caplog.records if "still stored whole" in record.getMessage()]


def test_a_split_that_loses_a_race_leaves_the_parts_another_writer_has_not_named_yet(store: DocumentStore) -> None:
    """A writer stores its parts first and the head that names them last: a split whose own write is refused between
    the two deletes what it wrote and nothing of the other's, or that document would never read again."""
    analysis = large_analysis()
    store.upsert(analysis.to_dict())
    other = analysis.model_copy(update={"created_by": "test:another-writer"})
    aside = InMemoryDocumentStore()
    EvalStorage(aside).save_analysis(other)
    (head,) = rows(aside, "uni-1", "eval_analysis")
    others = rows(aside, "uni-1", "eval_analysis_part")
    assert MANIFEST_FIELD in head and others

    class PartsFirst(_Racing):
        """Another writer's parts stored in the first race, its head still to come."""

        def get_with_etag(self, doc_id: str, scope_id: str) -> tuple[dict[str, Any] | None, str | None]:
            if self.left:
                for part in others:
                    self.inner.upsert(part)
            return super().get_with_etag(doc_id, scope_id)

    racing = EvalStorage(cast(DocumentStore, PartsFirst(store, times=1000)))
    assert racing.split_stored_documents(["uni-1"]).counts["eval_analysis"] == 0
    assert {part["id"] for part in rows(store, "uni-1", "eval_analysis_part")} == {part["id"] for part in others}
    store.upsert(head)
    assert same(EvalStorage(store).load_analysis(analysis.id, "uni-1"), other)


class _Between:
    """The store, with ``then`` run once, right after its first call of ``method``."""

    def __init__(self, inner: DocumentStore, method: str, then: Callable[[], object]) -> None:
        self._inner = inner
        self._method = method
        self._then: Callable[[], object] | None = then

    def __getattr__(self, name: str) -> Any:
        held = getattr(self._inner, name)
        if name != self._method:
            return held

        @wraps(held)
        def called(*args: Any, **kwargs: Any) -> Any:
            answer = held(*args, **kwargs)
            if self._then is not None:
                then, self._then = self._then, None
                then()
            return answer

        return called


def _storage_between(store: DocumentStore, method: str, then: Callable[[], object]) -> EvalStorage:
    return EvalStorage(cast(DocumentStore, _Between(store, method, then)))


@pytest.mark.parametrize("moment", ["get_with_etag", "upsert"])
def test_a_split_that_loses_to_another_split_keeps_the_parts_the_winner_names(
    store: DocumentStore, moment: str
) -> None:
    """Two splits of one document write parts of the same ids: the one that loses, whether the other finished before
    its parts were written or after, takes back none the stored head names."""
    analysis = large_analysis()
    store.upsert(analysis.to_dict())
    other = EvalStorage(store)
    racing = _storage_between(store, moment, lambda: other.split_stored_documents(["uni-1"]))
    racing.split_stored_documents(["uni-1"])
    assert same(EvalStorage(store).load_analysis(analysis.id, "uni-1"), analysis)


def test_a_head_that_lands_while_its_parts_are_taken_back_has_them_again(store: DocumentStore) -> None:
    """The loser reads a head that names no part and deletes what it wrote; the winner's head, stored between the two,
    names those parts."""
    analysis = large_analysis()
    store.upsert(analysis.to_dict())
    aside = InMemoryDocumentStore()
    EvalStorage(aside).save_analysis(analysis)
    (head,) = rows(aside, "uni-1", "eval_analysis")
    racing = EvalStorage(
        cast(
            DocumentStore, _Between(cast(DocumentStore, _Racing(store, times=1)), "delete", lambda: store.upsert(head))
        )
    )
    racing.split_stored_documents(["uni-1"])
    assert same(EvalStorage(store).load_analysis(analysis.id, "uni-1"), analysis)


@pytest.mark.parametrize("write", ["split", "save"])
def test_a_write_whose_parts_are_taken_back_before_its_head_lands_writes_them_again(
    store: DocumentStore, write: str
) -> None:
    """The other side of the same race: every part goes between this write's own and its head."""
    analysis = large_analysis()
    store.upsert(analysis.to_dict())

    def taken_back() -> None:
        for part in rows(store, "uni-1", "eval_analysis_part"):
            store.delete(part["id"], "uni-1")

    class BeforeTheHead:
        def __getattr__(self, name: str) -> Any:
            held = getattr(store, name)
            if name != "upsert":
                return held

            @wraps(held)
            def upsert(document: dict[str, Any], **kwargs: Any) -> Any:
                if MANIFEST_FIELD in document:
                    taken_back()
                return held(document, **kwargs)

            return upsert

    storage = EvalStorage(cast(DocumentStore, BeforeTheHead()))
    if write == "split":
        assert storage.split_stored_documents(["uni-1"]).counts["eval_analysis"] == 1
    else:
        storage.save_analysis(analysis)
    assert same(EvalStorage(store).load_analysis(analysis.id, "uni-1"), analysis)


@pytest.mark.parametrize("write", ["split", "save"])
def test_a_document_deleted_as_its_head_lands_is_not_stored_again(store: DocumentStore, write: str) -> None:
    """A write looks for its parts once more after its head is stored: with the document deleted meanwhile no head names
    them, and its text stays gone."""
    analysis = large_analysis()
    store.upsert(analysis.to_dict())

    class AfterTheHead:
        def __getattr__(self, name: str) -> Any:
            held = getattr(store, name)
            if name != "upsert":
                return held

            @wraps(held)
            def upsert(document: dict[str, Any], **kwargs: Any) -> Any:
                answer = held(document, **kwargs)
                if MANIFEST_FIELD in document:
                    assert EvalStorage(store).delete_analysis(analysis.id, "uni-1")
                return answer

            return upsert

    storage = EvalStorage(cast(DocumentStore, AfterTheHead()))
    if write == "split":
        storage.split_stored_documents(["uni-1"])
    else:
        storage.save_analysis(analysis)
    assert rows(store, "uni-1", "eval_analysis") == [] and rows(store, "uni-1", "eval_analysis_part") == []


# --- deletes ---------------------------------------------------------------------------------------------------------


def _stored_both(store: DocumentStore, scope_id: str = "uni-1") -> tuple[EvalStorage, EvalAnalysis, EvalReportSnapshot]:
    storage = EvalStorage(store)
    analysis, snapshot = large_analysis(scope_id), large_snapshot(scope_id)
    storage.save_analysis(analysis)
    storage.save_report_snapshot(snapshot)
    assert all(rows(store, scope_id, part_type) for part_type in PART_TYPES), "the control: both are in parts"
    return storage, analysis, snapshot


def _no_parts(store: DocumentStore, scope_id: str = "uni-1") -> bool:
    return all(not rows(store, scope_id, part_type) for part_type in PART_TYPES)


def test_deleting_an_analysis_and_a_snapshot_removes_their_parts(store: DocumentStore) -> None:
    storage, analysis, snapshot = _stored_both(store)
    assert storage.delete_analysis(analysis.id, "uni-1")
    assert rows(store, "uni-1", "eval_analysis_part") == [] and rows(store, "uni-1", "eval_report_snapshot_part")
    assert storage.delete_report_snapshot(snapshot.id, "uni-1")
    assert _no_parts(store)
    assert storage.load_analysis(analysis.id, "uni-1") is None
    assert storage.load_report_snapshot(snapshot.id, "uni-1") is None


def test_deleting_a_head_already_gone_still_removes_its_parts(store: DocumentStore) -> None:
    storage, analysis, snapshot = _stored_both(store)
    store.delete(analysis.id, "uni-1")
    store.delete(snapshot.id, "uni-1")
    assert not storage.delete_analysis(analysis.id, "uni-1")
    assert not storage.delete_report_snapshot(snapshot.id, "uni-1")
    assert _no_parts(store)


def test_drop_all_analyses_removes_the_analyses_parts_and_keeps_the_snapshot_s(store: DocumentStore) -> None:
    storage, _, snapshot = _stored_both(store)
    assert storage.drop_all_analyses(["uni-1"]) == 1
    assert rows(store, "uni-1", "eval_analysis_part") == []
    assert same(storage.load_report_snapshot(snapshot.id, "uni-1"), snapshot)


WIPES: dict[str, Callable[[EvalStorage], object]] = {
    "drop_derived": lambda storage: storage.drop_derived(["uni-1"]),
    "reset_core": lambda storage: storage.reset_core(["uni-1"]),
    "nuke_keeping_durable": lambda storage: storage.nuke_all_eval_data(["uni-1"], include_durable=False),
    "nuke_everything": lambda storage: storage.nuke_all_eval_data(["uni-1"], include_durable=True),
}


@pytest.mark.parametrize("wipe", sorted(WIPES))
def test_every_sweep_removes_the_parts(store: DocumentStore, wipe: str) -> None:
    storage, _, _ = _stored_both(store)
    WIPES[wipe](storage)
    assert _no_parts(store)
    assert rows(store, "uni-1", "eval_analysis") == [] and rows(store, "uni-1", "eval_report_snapshot") == []


# --- a part missing --------------------------------------------------------------------------------------------------


def test_a_document_missing_a_part_is_refused_by_name(store: DocumentStore) -> None:
    storage, analysis, snapshot = _stored_both(store)
    for part_type, head_id in (("eval_analysis_part", analysis.id), ("eval_report_snapshot_part", snapshot.id)):
        lost = rows(store, "uni-1", part_type)[0]
        store.delete(lost["id"], "uni-1")
        with pytest.raises(UnreadableRecordError, match=head_id) as refused:
            if part_type == "eval_analysis_part":
                storage.load_analysis(head_id, "uni-1")
            else:
                storage.load_report_snapshot(head_id, "uni-1")
        assert "not stored" in refused.value.message and refused.value.remedy


# --- the export ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("max_bytes", [None, 400_000_000])
def test_a_campaign_export_carries_the_parts_and_reads_back_whole(max_bytes: int | None) -> None:
    fixture = ops_fixture(generation=False, store=InMemoryDocumentStore())
    storage = fixture.host.eval_host.storage
    analysis = large_analysis(TOYHOST_SCOPE, fixture.campaign.id)
    storage.save_analysis(analysis)

    exported = campaign_export(
        fixture.host.eval_host, TOYHOST_SCOPE, fixture.campaign.id, built_by=None, max_bytes=max_bytes
    )
    parts = [document for document in exported.documents if document["doc_type"] == "eval_analysis_part"]
    assert len(parts) > 40 and exported.manifest.doc_type_counts["eval_analysis_part"] == len(parts)

    loaded = InMemoryDocumentStore()
    for document in exported.documents:
        loaded.upsert(dict(document))
    assert same(EvalStorage(loaded).load_analysis(analysis.id, TOYHOST_SCOPE), analysis)


def test_a_part_s_text_is_kept_as_cut_whitespace_included(store: DocumentStore) -> None:
    """Every slice of content made of spaces starts and ends with one: a part's text is never trimmed."""
    storage = EvalStorage(store)
    analysis = make_analysis(campaign_bundle={"schema_version": 1, "pad": " " * (3 * STORED_PART_BYTES)})
    storage.save_analysis(analysis)
    assert len(rows(store, "uni-1", "eval_analysis_part")) >= 3
    assert same(storage.load_analysis(analysis.id, "uni-1"), analysis)
