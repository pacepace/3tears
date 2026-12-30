"""A listing of analyses reads what it returns, never the evidence frozen in them (#954, #1385).

Discodon's web process restarted on 2026-11-04 when ``analyses_list`` hydrated every analysis of a campaign at once, and
on 2026-12 one call that read them a page at a time still held the interpreter's lock for 7-8 seconds, stalling the
host's event loop: each analysis carries every aspect's frozen bundle, and a campaign keeps every archived one. What a
line says of the evidence is worked out once and kept with the analysis
(:mod:`~threetears.evals.ops.analysis_listed`), so a listing reads the rest of it alone.

Contracts held here, on the memory store and the SQLite store alike, by what is read and never by the clock:

- **no evidence is read**: once an analysis keeps its words, ``analyses_list``, ``analyses_undescribable`` and
  ``campaigns_list`` ship no analysis whole, no part of one stored in parts, and validate none; the bytes they ship do
  not grow with the analysis;
- **one stored before that is read whole once**: the first listing that reaches it reads it, alone, says what it says
  now, and keeps the words before the next is read, so the next listing reads none and one the store stopped part-way
  is gone on with; nobody runs a step;
- **one that does not read stops no other**: it is listed as needing regeneration, with why, and nothing is kept of it;
- **bounded heap**: that first listing never holds every analysis at once;
- **what is kept follows the evidence**: an analysis written again keeps none of the old words, words kept under another
  version are worked out again, and reading an analysis whole never sees them;
- a store that refuses the write still lists, and says so in its log.
"""

from __future__ import annotations

import gc
import json
import logging
import tracemalloc
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from threetears.evals.analysis.report.campaign.answer_blocks import retired_generation
from threetears.evals.kernel import EvalStorage
from threetears.evals.kernel.campaign import EvalAnalysis, RunIndexEntry
from threetears.evals.kernel.errors import NotFoundError, StorageError, ValidationFailedError
from threetears.evals.kernel.stored_parts import LISTED_FIELD, STORED_PART_BYTES
from threetears.evals.ops import analyses_list, analyses_undescribable, campaigns_list
from threetears.evals.ops.analysis import analysis_archive
from threetears.evals.schema.store_port import DocumentStore
from threetears.evals.storage import InMemoryDocumentStore
from threetears.evals.storage.sqlite import SqliteDocumentStore
from packages.evals.tests.campaign_bundle_support import campaign_bundle
from packages.evals.tests.factories import analysed_aspect, empty_bundle, make_analysis, make_campaign
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import TOYHOST_SCOPE, generate, ops_fixture, settled, words_kept

SCOPE = "uni-1"
CAMPAIGN = "campaign-paged"
#: The analyses the campaign holds: far more than a page.
COUNT = 200
#: Each analysis's body at the lower volume, in bytes; the higher volume is twice it.
BODY_BYTES = 16 * 1024
#: Doubling each body may raise the listing's peak heap by at most this share of what it added across the campaign
#: (``COUNT * BODY_BYTES``). Reading a page at a time raises it by a few pages' bodies; holding every analysis raises it
#: by more than the whole of it.
MAX_GROWTH_SHARE = 0.25


class _ReadsCounted:
    """A document store that records, per read, how many whole analyses (those carrying ``aspects``) it shipped, and the
    bytes of every row it shipped."""

    def __init__(self, inner: DocumentStore) -> None:
        self.inner = inner
        self.reads: list[tuple[str, str, int]] = []
        self.shipped = 0

    def clear(self) -> None:
        """Count from here."""
        self.reads.clear()
        self.shipped = 0

    def evidence_reads(self) -> list[tuple[str, str, int]]:
        """The reads that shipped an analysis whole, or any part of one."""
        parts = "eval_analysis_part"
        return [read for read in self.reads if read[1] == parts or (read[1] == "eval_analysis" and read[2])]

    def _count(self, method: str, doc_type: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        self.reads.append((method, doc_type, sum(1 for row in rows if "aspects" in row)))
        self.shipped += len(json.dumps(rows))
        return rows

    def get(self, doc_id: str, scope_id: str) -> dict[str, Any] | None:
        found = self.inner.get(doc_id, scope_id)
        self._count("get", "" if found is None else str(found.get("doc_type")), [] if found is None else [found])
        return found

    def get_with_etag(self, doc_id: str, scope_id: str) -> tuple[dict[str, Any] | None, str | None]:
        return self.inner.get_with_etag(doc_id, scope_id)

    def get_many(
        self,
        doc_type: str,
        doc_ids: Sequence[str],
        scope_id: str,
        *,
        exclude: Sequence[str] = (),
        keep: Sequence[str] = (),
    ) -> list[dict[str, Any]]:
        return self._count(
            "get_many", doc_type, self.inner.get_many(doc_type, doc_ids, scope_id, exclude=exclude, keep=keep)
        )

    def by_doc_type(
        self,
        doc_type: str,
        scope_id: str,
        *,
        order_by: str | None = None,
        descending: bool = True,
        limit: int | None = None,
        after: tuple[Any, str] | None = None,
        exclude: Sequence[str] = (),
        field_in: Mapping[str, Sequence[Any]] | None = None,
        **field_eq: Any,
    ) -> list[dict[str, Any]]:
        rows = self.inner.by_doc_type(
            doc_type,
            scope_id,
            order_by=order_by,
            descending=descending,
            limit=limit,
            after=after,
            exclude=exclude,
            field_in=field_in,
            **field_eq,
        )
        return self._count("by_doc_type", doc_type, rows)

    def iter_by_doc_type(self, doc_type: str, scope_id: str) -> Iterator[str]:
        return self.inner.iter_by_doc_type(doc_type, scope_id)

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        self.inner.upsert(document, if_match=if_match, create_only=create_only)

    def merge_fields(self, doc_id: str, scope_id: str, fields: dict[str, Any]) -> bool:
        return self.inner.merge_fields(doc_id, scope_id, fields)

    def delete(self, doc_id: str, scope_id: str) -> bool:
        return self.inner.delete(doc_id, scope_id)


def _memory(_tmp_path: Path, _name: str) -> DocumentStore:
    return InMemoryDocumentStore()


def _sqlite(tmp_path: Path, name: str) -> DocumentStore:
    return SqliteDocumentStore(tmp_path / f"{name}.sqlite3")


STORES = [pytest.param(_memory, id="memory"), pytest.param(_sqlite, id="sqlite")]


def _stored(store: DocumentStore, *, body_bytes: int, count: int = COUNT) -> tuple[_ReadsCounted, list[str]]:
    """``count`` analyses of one campaign, each padded to ``body_bytes`` inside its aspect, stored in ``store`` as a
    build from before a listing's words were kept stored them; and their ids, newest first."""
    counted = _ReadsCounted(store)
    storage = EvalStorage(counted)
    bundle = empty_bundle(campaign_id=CAMPAIGN, scope_id=SCOPE)
    frame = campaign_bundle(bundle).frame()
    ids: list[str] = []
    for index in range(count):
        padding = f"body-{index}-".ljust(body_bytes, "x")
        aspect = analysed_aspect(bundle, run_index=[RunIndexEntry(run_id=f"run-{index}", key_metrics={"pad": padding})])
        analysis = make_analysis(
            id=f"analysis-{index:03d}",
            campaign_id=CAMPAIGN,
            scope_id=SCOPE,
            aspects=[aspect],
            campaign_bundle=frame,
            created_at=f"2026-11-01T{index // 60:02d}:{index % 60:02d}:00+00:00",
        )
        storage.save_analysis(analysis)
        ids.append(analysis.id)
    return counted, ids[::-1]


def _validated(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The id of every analysis read through its model from here on."""
    read: list[str] = []
    whole = EvalAnalysis.from_dict.__func__  # type: ignore[attr-defined]  # the classmethod's own function

    def counted(cls: type[EvalAnalysis], data: dict[str, Any]) -> EvalAnalysis:
        read.append(str(data.get("id")))
        analysis: EvalAnalysis = whole(cls, data)
        return analysis

    monkeypatch.setattr(EvalAnalysis, "from_dict", classmethod(counted))
    return read


@pytest.mark.parametrize("make_store", STORES)
def test_analyses_stored_before_are_read_whole_once_one_at_a_time_and_never_again(
    make_store: Callable[[Path, str], DocumentStore], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted, newest_first = _stored(make_store(tmp_path, "listing"), body_bytes=1024)
    host = toyhost_host(storage=EvalStorage(counted))
    counted.clear()

    first = analyses_list(host, CAMPAIGN, SCOPE, limit=COUNT)

    assert [line.id for line in first.analyses] == newest_first
    # Each is a memo, so each line leads with the memo writer's retired line, and no line adds why it did not read.
    assert {line.needs_regeneration for line in first.analyses} == {retired_generation("memo")}
    whole = [count for _, _, count in counted.evidence_reads()]
    assert max(whole) == 1 and sum(whole) == COUNT, "each is read whole once, alone"

    counted.clear()
    validated = _validated(monkeypatch)
    again = analyses_list(host, CAMPAIGN, SCOPE, limit=COUNT)

    assert again == first, "what was kept says what the whole evidence said"
    assert (counted.evidence_reads(), validated) == ([], [])


@pytest.mark.parametrize("make_store", STORES)
def test_no_listing_reads_the_evidence_and_none_costs_more_for_a_larger_analysis(
    make_store: Callable[[Path, str], DocumentStore], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The smaller analyses are stored whole and the larger ones in parts: neither size reaches a listing."""
    shipped: dict[int, list[int]] = {}
    for body_bytes in (1024, 2 * STORED_PART_BYTES):
        counted, newest_first = _stored(make_store(tmp_path, f"size-{body_bytes}"), body_bytes=body_bytes, count=3)
        host = toyhost_host(storage=EvalStorage(counted))
        host.storage.save_campaign(make_campaign(id=CAMPAIGN, scope_id=SCOPE))
        analyses_list(host, CAMPAIGN, SCOPE)
        with monkeypatch.context() as patched:
            validated = _validated(patched)
            for listing in (
                lambda: analyses_list(host, CAMPAIGN, SCOPE),
                lambda: analyses_undescribable(host, SCOPE),
                lambda: campaigns_list(host, SCOPE),
            ):
                counted.clear()
                listing()
                assert (counted.evidence_reads(), validated) == ([], [])
                shipped.setdefault(body_bytes, []).append(counted.shipped)
        assert [line.id for line in analyses_list(host, CAMPAIGN, SCOPE).analyses] == newest_first

    small, large = shipped.values()
    # An analysis stored in parts names them in its head: a count and a digest, whatever its size.
    assert all(more - less < 3 * 200 for less, more in zip(small, large, strict=True)), shipped


async def test_a_generated_report_is_listed_from_the_first_reading_no_evidence_no_document_and_no_snapshot() -> None:
    """Generating an analysis keeps what a listing says of it, so not even the first listing works it out."""
    counted = _ReadsCounted(InMemoryDocumentStore())
    fixture = off_loop(ops_fixture, store=counted)
    (job,) = (await generate(fixture.host, fixture.campaign.id)).jobs
    status = await settled(fixture.host, job.job_id)
    assert (status.state, status.status) == ("completed", "stored"), status
    assert status.analysis_id is not None
    await words_kept(counted.inner, status.analysis_id)
    host = fixture.host.eval_host

    for listing in (
        lambda: analyses_list(host, fixture.campaign.id, TOYHOST_SCOPE).analyses[0].draft,
        lambda: campaigns_list(host, TOYHOST_SCOPE).campaigns[0].report_state,
    ):
        counted.clear()
        off_loop(listing)
        assert counted.evidence_reads() == []
        assert counted.shipped < 64 * 1024, counted.reads
        assert "eval_report_snapshot_part" not in {doc_type for _, doc_type, _ in counted.reads}


async def test_a_generated_report_of_another_version_is_listed_without_reading_its_document_or_snapshot() -> None:
    """After a version bump every stored analysis is one, and the snapshot is read whole for a headline's figure keys."""
    counted = _ReadsCounted(InMemoryDocumentStore())
    fixture = off_loop(ops_fixture, store=counted)
    (job,) = (await generate(fixture.host, fixture.campaign.id)).jobs
    status = await settled(fixture.host, job.job_id)
    assert status.analysis_id is not None
    row = await words_kept(counted.inner, status.analysis_id)
    doc = counted.inner.get(row["report_doc_id"], TOYHOST_SCOPE)
    assert doc is not None
    counted.inner.upsert({**doc, "doc": {**doc["doc"], "headline": "The control costs {cost.nothing} less."}})
    counted.inner.upsert({**row, "schema_version": 999})
    counted.clear()

    (line,) = off_loop(analyses_list, fixture.host.eval_host, fixture.campaign.id, TOYHOST_SCOPE).analyses

    assert "schema_version is 999" in (line.needs_regeneration or "")
    assert not {"eval_report_doc", "eval_report_snapshot"} & {doc_type for _, doc_type, _ in counted.reads}


@pytest.mark.parametrize("make_store", STORES)
def test_the_undescribable_listing_reads_stored_before_whole_once_one_at_a_time(
    make_store: Callable[[Path, str], DocumentStore], tmp_path: Path
) -> None:
    counted, _ = _stored(make_store(tmp_path, "undescribable"), body_bytes=1024)
    host = toyhost_host(storage=EvalStorage(counted))
    counted.clear()

    listing = analyses_undescribable(host, SCOPE)

    assert (listing.analyses_read, listing.analyses) == (COUNT, [])
    whole = [count for _, _, count in counted.evidence_reads()]
    assert max(whole) == 1 and sum(whole) == COUNT
    counted.clear()
    assert analyses_undescribable(host, SCOPE) == listing and counted.evidence_reads() == []


def _with_an_unknown_field(store: DocumentStore, analysis_id: str) -> str:
    """The analysis holds a field this build does not know, as one a newer build wrote does."""
    row = store.get(analysis_id, SCOPE)
    assert row is not None
    store.upsert({**row, "of_a_newer_build": 1})
    return "of_a_newer_build"


def _of_another_version(store: DocumentStore, analysis_id: str) -> str:
    row = store.get(analysis_id, SCOPE)
    assert row is not None
    store.upsert({**row, "schema_version": 999})
    return "schema_version"


def _with_a_part_missing(store: DocumentStore, analysis_id: str) -> str:
    part_id = next(part for part in store.iter_by_doc_type("eval_analysis_part", SCOPE) if part.startswith(analysis_id))
    assert store.delete(part_id, SCOPE)
    return "do not join"


@pytest.mark.parametrize("damage", [_with_an_unknown_field, _of_another_version, _with_a_part_missing])
def test_one_analysis_that_does_not_read_says_why_and_stops_no_other(
    damage: Callable[[DocumentStore, str], str],
) -> None:
    counted, ids = _stored(InMemoryDocumentStore(), body_bytes=2 * STORED_PART_BYTES, count=3)
    host = toyhost_host(storage=EvalStorage(counted))
    host.storage.save_campaign(make_campaign(id=CAMPAIGN, scope_id=SCOPE))
    host.storage.save_campaign(make_campaign(id="another-campaign", scope_id=SCOPE))
    newest, *readable = ids
    said = damage(counted.inner, newest)

    for _again in range(2):
        listing = analyses_list(host, CAMPAIGN, SCOPE)
        assert [line.id for line in listing.analyses] == ids
        why, *others = [line.needs_regeneration or "" for line in listing.analyses]
        assert newest in why and said in why and "analysis_generate" in why, why
        assert others == [retired_generation("memo")] * 2

        lines = {line.id: line for line in campaigns_list(host, SCOPE).campaigns}
        assert lines.keys() == {CAMPAIGN, "another-campaign"}
        report = lines[CAMPAIGN].report
        assert lines[CAMPAIGN].report_state == "needs_regeneration" and report is not None
        assert report.analysis_id == newest and said in (report.why_regenerate or "")

        undescribable = analyses_undescribable(host, SCOPE)
        assert (undescribable.analyses_read, undescribable.unreadable) == (len(readable), [newest])

    # A version is on the row, so it is refused without the evidence; the other two are met only in reading it.
    counted.clear()
    analyses_list(host, CAMPAIGN, SCOPE)
    assert (counted.evidence_reads() == []) == (damage is _of_another_version)

    row = counted.inner.get(newest, SCOPE)
    assert row is not None and LISTED_FIELD not in row, "another build may read it, so nothing is kept of it"


@pytest.mark.parametrize("damage", [_with_an_unknown_field, _of_another_version])
def test_words_kept_by_another_build_do_not_hide_that_its_row_does_not_read(
    damage: Callable[[DocumentStore, str], str],
) -> None:
    """Every later build keeps a listing's words on the analyses it stores, so an unreadable one arrives with them."""
    counted, ids = _stored(InMemoryDocumentStore(), body_bytes=64, count=2)
    host = toyhost_host(storage=EvalStorage(counted))
    analyses_list(host, CAMPAIGN, SCOPE)
    said = damage(counted.inner, ids[0])

    first, second = analyses_list(host, CAMPAIGN, SCOPE).analyses

    assert said in (first.needs_regeneration or "") and second.needs_regeneration == retired_generation("memo")
    assert analyses_undescribable(host, SCOPE).unreadable == [ids[0]]


def test_kept_words_this_build_cannot_read_are_worked_out_again() -> None:
    counted, ids = _stored(InMemoryDocumentStore(), body_bytes=64, count=1)
    host = toyhost_host(storage=EvalStorage(counted))
    before = analyses_list(host, CAMPAIGN, SCOPE)
    row = counted.inner.get(ids[0], SCOPE)
    assert row is not None
    counted.inner.upsert({**row, LISTED_FIELD: {**row[LISTED_FIELD], "of_a_newer_build": 1}})

    assert analyses_list(host, CAMPAIGN, SCOPE) == before


class _StopsAnswering(_ReadsCounted):
    """A store that answers ``whole`` reads of a whole analysis, then times out on every later one until reset."""

    whole: int | None = None

    def get(self, doc_id: str, scope_id: str) -> dict[str, Any] | None:
        found = super().get(doc_id, scope_id)
        if self.whole is not None and self.reads[-1][2]:
            if self.whole == 0:
                raise StorageError("canceling statement due to statement timeout")
            self.whole -= 1
        return found


def test_a_listing_the_store_stops_part_way_leaves_the_next_one_less_to_read() -> None:
    stored, ids = _stored(InMemoryDocumentStore(), body_bytes=64, count=5)
    counted = _StopsAnswering(stored.inner)
    host = toyhost_host(storage=EvalStorage(counted))
    counted.whole = 3

    with pytest.raises(StorageError, match="statement timeout"):
        analyses_list(host, CAMPAIGN, SCOPE)

    counted.whole = None
    counted.clear()
    assert [line.id for line in analyses_list(host, CAMPAIGN, SCOPE).analyses] == ids
    assert len(counted.evidence_reads()) == 2


def test_pages_read_every_analysis_once_newest_first() -> None:
    counted, newest_first = _stored(InMemoryDocumentStore(), body_bytes=64, count=7)
    host = toyhost_host(storage=EvalStorage(counted))

    pages = [analyses_list(host, CAMPAIGN, SCOPE, limit=3)]
    while pages[-1].next is not None:
        assert len(pages) < 5, "the walk never ends"
        pages.append(analyses_list(host, CAMPAIGN, SCOPE, limit=3, cursor=pages[-1].next))

    assert [len(page.analyses) for page in pages] == [3, 3, 1]
    assert [line.id for page in pages for line in page.analyses] == newest_first
    with pytest.raises(ValidationFailedError, match="campaign_id"):
        analyses_list(host, "another-campaign", SCOPE, cursor=pages[0].next)


def test_an_analysis_written_again_or_kept_under_another_version_is_read_whole_again() -> None:
    counted, (analysis_id,) = _stored(InMemoryDocumentStore(), body_bytes=64, count=1)
    host = toyhost_host(storage=EvalStorage(counted))
    listed = analyses_list(host, CAMPAIGN, SCOPE)
    (kept,) = counted.inner.get_many("eval_analysis", [analysis_id], SCOPE, keep=[LISTED_FIELD])
    stored = host.storage.load_analysis(analysis_id, SCOPE)
    assert stored is not None and kept[LISTED_FIELD], "a whole read never sees what a listing keeps"

    host.storage.save_analysis(stored)
    counted.clear()
    assert analyses_list(host, CAMPAIGN, SCOPE) == listed and len(counted.evidence_reads()) == 1

    counted.inner.merge_fields(analysis_id, SCOPE, {LISTED_FIELD: {"version": 0, "said": "by an earlier build"}})
    counted.clear()
    assert analyses_list(host, CAMPAIGN, SCOPE) == listed and len(counted.evidence_reads()) == 1
    counted.clear()
    assert analyses_list(host, CAMPAIGN, SCOPE) == listed and counted.evidence_reads() == []
    assert LISTED_FIELD not in host.storage.stored_documents("eval_analysis", SCOPE)[0], "an export carries none of it"


@pytest.mark.parametrize("make_store", STORES)
def test_archiving_an_analysis_deleted_meanwhile_leaves_it_deleted(
    make_store: Callable[[Path, str], DocumentStore], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Archiving wrote the whole analysis back as it had read it, so one deleted in between came back (#1654)."""
    counted, (analysis_id,) = _stored(make_store(tmp_path, "archive"), body_bytes=2 * STORED_PART_BYTES, count=1)
    host = toyhost_host(storage=EvalStorage(counted))
    read = host.storage.load_analysis

    def deleted_after_the_read(wanted: str, scope_id: str) -> EvalAnalysis | None:
        found = read(wanted, scope_id)
        host.storage.delete_analysis(wanted, scope_id)
        return found

    monkeypatch.setattr(host.storage, "load_analysis", deleted_after_the_read)
    with pytest.raises(NotFoundError, match=analysis_id):
        analysis_archive(host, analysis_id, SCOPE, archived=True, reason="shown false")

    monkeypatch.undo()
    assert host.storage.load_analysis(analysis_id, SCOPE) is None
    assert counted.inner.by_doc_type("eval_analysis", SCOPE) == []
    assert counted.inner.by_doc_type("eval_analysis_part", SCOPE) == []


def test_archiving_reads_back_archived_and_costs_the_next_listing_no_evidence() -> None:
    counted, (analysis_id,) = _stored(InMemoryDocumentStore(), body_bytes=64, count=1)
    host = toyhost_host(storage=EvalStorage(counted))
    (listed,) = analyses_list(host, CAMPAIGN, SCOPE).analyses

    archived = analysis_archive(host, analysis_id, SCOPE, archived=True, reason="shown false")
    counted.clear()

    assert analyses_list(host, CAMPAIGN, SCOPE).analyses == [archived]
    assert archived == listed.model_copy(update={"archived": True}) and counted.evidence_reads() == []
    stored = host.storage.load_analysis(analysis_id, SCOPE)
    assert stored is not None and (stored.archived, stored.archived_reason) == (True, "shown false")


def test_a_store_that_refuses_the_write_still_lists_and_the_log_says_so(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    counted, newest_first = _stored(InMemoryDocumentStore(), body_bytes=64, count=2)
    host = toyhost_host(storage=EvalStorage(counted))

    def refused(doc_id: str, scope_id: str, fields: dict[str, Any]) -> bool:
        raise ConnectionError("read-only replica")

    monkeypatch.setattr(counted, "merge_fields", refused)
    with caplog.at_level(logging.WARNING):
        listing = analyses_list(host, CAMPAIGN, SCOPE)

    assert [line.id for line in listing.analyses] == newest_first
    assert sum("was not kept" in record.getMessage() for record in caplog.records) == 2


def _peak_bytes(make_store: Callable[[Path, str], DocumentStore], tmp_path: Path, *, body_bytes: int) -> int:
    """The Python heap's peak while one campaign's ``COUNT`` analyses, each padded to ``body_bytes``, are listed."""
    counted, newest_first = _stored(make_store(tmp_path, f"peak-{body_bytes}"), body_bytes=body_bytes)
    host = toyhost_host(storage=EvalStorage(counted.inner))
    gc.collect()
    tracemalloc.start()
    try:
        baseline, _ = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        listing = analyses_list(host, CAMPAIGN, SCOPE, limit=COUNT)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(listing.analyses) == len(newest_first)
    return peak - baseline


@pytest.mark.parametrize("make_store", STORES)
def test_doubling_each_analysis_s_body_raises_the_listing_s_peak_by_a_few_pages_not_the_campaign(
    make_store: Callable[[Path, str], DocumentStore], tmp_path: Path
) -> None:
    lower = _peak_bytes(make_store, tmp_path, body_bytes=BODY_BYTES)
    higher = _peak_bytes(make_store, tmp_path, body_bytes=2 * BODY_BYTES)

    added = COUNT * BODY_BYTES
    assert higher - lower < MAX_GROWTH_SHARE * added, (lower, higher, added)
