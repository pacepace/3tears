"""An epoch record names its commit's delta file (``docs/design-pod-delta-files.md``, decision 4).

- the record carries the file's name and reads it back; one naming none is stored byte for byte as before, and a
  reader built before the field reads a new record as before;
- a name that is not ``<table>/<write id>.arrow`` is refused, and a record of a full run of rows still fits its bound;
- a commit of a table that opts in names its file in the record this process writes, and on the ``l3.tx.commit`` a
  pod sends the broker; a table not opted in, and a commit that did not land, name none.
"""

from __future__ import annotations

import dataclasses
import inspect

import json
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BaseModel

from threetears.nats import Subject

from threetears.core.backends.broker_generation import DELTA_FILES_FIELD, naming_delta_files, record_reply_generations
from threetears.core.backends.nats_proxy import NatsProxyL3Backend
from threetears.core.backends.protocol import LoadFile, LoadOutcome
from threetears.core.collections import WRITE_GENERATION, CollectionRegistry
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.delta_files import DeltaFileRefusedError, write_delta_file
from threetears.core.testing.delta_files import read_delta_file
from threetears.core.collections.epoch_change import (
    OWED_KEYS,
    ChangedRow,
    EpochChange,
    advance_recording,
    changed_row_runs,
    check_delta_file,
    epoch_body_from,
    epoch_change_body,
    owed_delta_file_name,
    read_epoch_change_body,
)
from threetears.core.collections.generation import advance_for_write
from threetears.core.tenancy import TENANCY_UNDECLARED
from threetears.core.collections.schema_backed import (
    DATETIMETZ_TYPE,
    INT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    collection_for_schema,
)
from threetears.core.config import DefaultCoreConfig
from threetears.core.entities.base import BaseEntity
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.testing.l1_tables import TEST_L1_TABLE

from packages.core.tests.durable_support import ConnOnlyPool

pa = pytest.importorskip("pyarrow")

_FILE = "results/0123456789abcdef0123456789abcdef.arrow"


class _OlderBody(BaseModel):
    """the stored body as a reader built before the delta file reads it."""

    table: str
    whole_table: bool = False
    keys_unknown: bool = False
    rows: list[ChangedRow] = []
    database: str | None = None


def test_a_record_names_its_delta_file_and_reads_it_back() -> None:
    """Flips if the stored record drops the delta file, or a record naming none stops being stored as before."""
    body = epoch_change_body("results", [ChangedRow(ids=["a"])], delta_file=_FILE)
    assert read_epoch_change_body(body, "results", "i:1").delta_file == _FILE
    unnamed = epoch_change_body("results", [ChangedRow(ids=["a"])])
    assert "delta_file" not in json.loads(unnamed)
    assert read_epoch_change_body(unnamed, "results", "i:2").delta_file is None


def test_a_reader_built_before_the_field_reads_a_new_record_as_before() -> None:
    """Flips if a record naming a delta file is one an older reader (a replica not yet upgraded) cannot read."""
    body = epoch_change_body("results", [ChangedRow(ids=["a"])], database="platform", delta_file=_FILE)
    older = _OlderBody.model_validate_json(body)
    assert [row.ids for row in older.rows] == [["a"]] and older.database == "platform"


@pytest.mark.parametrize(
    "name", ["../results/x.arrow", "/etc/x.arrow", "results/x.parquet", "results/a/x.arrow", "results/" + "x" * 300]
)
def test_a_name_that_is_not_a_delta_file_is_refused(name: str) -> None:
    """Flips if a record names a file outside the volume's delta files, or one long enough to break its bound."""
    with pytest.raises(ValueError, match="delta file"):
        epoch_change_body("results", [ChangedRow(ids=["a"])], delta_file=name)
    # a record naming one reads as malformed, as any record breaking its form does: the follower is behind, never misled
    with pytest.raises(GenerationUnavailableError, match="delta file"):
        read_epoch_change_body(
            json.dumps({"table": "results", "rows": [{"ids": ["a"]}], "delta_file": name}).encode(), "results", "i:1"
        )


@pytest.mark.parametrize(
    "name",
    [
        _FILE,
        None,
        "../results/x.arrow",
        "/etc/x.arrow",
        "results/x.parquet",
        "results/a/x.arrow",
        "results/" + "x" * 300,
    ],
)
def test_the_public_check_accepts_and_refuses_the_names_the_record_does(name: str | None) -> None:
    """Flips if the public delta file check (the one a broker calls on a name a pod sent) accepts a name a record
    refuses, or refuses one a record stores."""
    try:
        epoch_change_body("results", [ChangedRow(ids=["a"])], delta_file=name)
    except ValueError as record_refusal:
        with pytest.raises(ValueError, match="delta file") as check_refusal:
            check_delta_file(name)
        assert str(check_refusal.value) == str(record_refusal)
    else:
        check_delta_file(name)


def test_a_full_run_of_rows_still_fits_its_record_with_the_longest_name() -> None:
    """Flips if naming the delta file pushes a record of a run ``changed_row_runs`` filled past the record bound."""
    table = "t" * 63
    rows = [ChangedRow(ids=[f"{i:06d}" + "k" * 200]) for i in range(3_000)]
    runs = changed_row_runs(table, rows)
    assert len(runs) > 1
    name = f"{table}/{'w' * 32}.arrow"
    for run in runs:
        epoch_change_body(table, run, database="platform", delta_file=name)


def test_a_record_names_its_place_among_its_commits_records_and_a_full_run_still_fits() -> None:
    """Flips if a record's place among its commit's records naming its file (``part``), or a later one's first record's
    sequence (``part_from``, added once that record is appended), is not stored and read back; if adding either pushes
    a run ``changed_row_runs`` filled, with the longest file name, past the record bound; or if a reader built before
    the fields cannot read the record."""
    table = "t" * 63
    rows = [ChangedRow(ids=[f"{i:06d}" + "k" * 200]) for i in range(3_000)]
    runs = changed_row_runs(table, rows)
    name = f"{table}/{'w' * 32}.arrow"
    first = epoch_change_body(table, runs[0], database="platform", delta_file=name, part=(0, len(runs)))
    later = epoch_body_from(
        epoch_change_body(table, runs[-1], database="platform", delta_file=name, part=(len(runs) - 1, len(runs))),
        (1 << 63) - 1,
    )
    read = read_epoch_change_body(later, table, "i:9")
    assert (read.part, read.part_from) == ((len(runs) - 1, len(runs)), (1 << 63) - 1)
    assert [row.ids for row in read.rows] == [row.ids for row in runs[-1]]
    assert (
        read_epoch_change_body(first, table, "i:1").part,
        read_epoch_change_body(first, table, "i:1").part_from,
    ) == (
        (0, len(runs)),
        None,
    )
    assert len(later) <= 256 * 1024
    assert _OlderBody.model_validate_json(later).database == "platform"


@pytest.mark.parametrize(
    ("part", "part_from", "file"),
    [((0, 1), None, None), ((1, 1), None, _FILE), ((-1, 2), None, _FILE), ((0, 2), 4, _FILE), (None, 4, _FILE)],
    ids=["no-file", "index-past-count", "negative-index", "first-names-a-first", "no-part"],
)
def test_a_place_that_is_none_among_a_commits_records_is_refused(
    part: tuple[int, int] | None, part_from: int | None, file: str | None
) -> None:
    """Flips if a record may name a place among its commit's records naming a file it does not name, an index outside
    its count, or a first record's sequence on a record that is no later part: a rebuild trusting it would be told the
    commit is whole when it is not."""
    with pytest.raises(ValueError, match="part"):
        EpochChange(
            table="results", token="i:5", rows=[ChangedRow(ids=["a"])], delta_file=file, part=part, part_from=part_from
        )


def test_a_later_parts_first_sequence_is_added_once_and_only_as_a_sequence() -> None:
    """Flips if the first record's sequence can be added twice, or as no sequence."""
    body = epoch_change_body("results", [ChangedRow(ids=["a"])], delta_file=_FILE, part=(1, 2))
    with pytest.raises(ValueError, match="part_from"):
        epoch_body_from(body, 0)
    with pytest.raises(ValueError, match="part_from"):
        epoch_body_from(epoch_body_from(body, 3), 3)


class _Source:
    """a generation source that records each advance's change, the delta file included."""

    def __init__(self) -> None:
        self.files: list[tuple[str, str | None]] = []
        #: each advance's whole-table reason, in order (None for any other)
        self.reasons: list[str | None] = []

    async def current(self, table_name: str) -> str:
        return f"inc:{len(self.files)}"

    async def advance(self, table_name: str) -> str:
        return f"inc:{len(self.files) + 1}"

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        tenant: str | None = None,
        partition: Mapping[str, str] | None = None,
        noted_between: tuple[datetime, datetime] | None = None,
        prefixes: Sequence[Mapping[str, str]] | None = None,
        reason: str | None = None,
        delta_file: str | None = None,
    ) -> str:
        self.files.append((table_name, delta_file))
        self.reasons.append(reason)
        return f"inc:{len(self.files)}"


class _Older(_Source):
    """a source built before the delta file: it takes none."""

    async def advance_with_change(  # type: ignore[override]
        self, table_name: str, rows: Sequence[ChangedRow] | None, *, keys_unknown: bool = False
    ) -> str:
        self.files.append((table_name, None))
        return f"inc:{len(self.files)}"


async def test_a_source_built_before_the_field_is_handed_none() -> None:
    """Flips if an advance hands a delta file to a source that does not take one, failing every write through it."""
    source = _Older()
    await advance_recording(source, "results", [ChangedRow(ids=["a"])], delta_file=_FILE)
    assert source.files == [("results", None)]


def _schema(name: str, *, opted_in: bool) -> TableSchema:
    return TableSchema(
        name=name,
        primary_key=("office_key", "geo_id"),
        columns=[
            Column("office_key", STRING_TYPE),
            Column("geo_id", STRING_TYPE),
            Column("votes", INT_TYPE, nullable=True),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            Column("date_updated", DATETIMETZ_TYPE),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=opted_in,
    )


class _Row(BaseEntity):
    primary_key_field = "geo_id"


def _collection(registry: CollectionRegistry, name: str, *, opted_in: bool) -> Any:
    base = collection_for_schema(_schema(name, opted_in=opted_in), entity_class=_Row)
    switched = type(f"_{name}", (base,), {"write_generation": WRITE_GENERATION})
    collection = switched(registry, DefaultCoreConfig(), None)
    collection.l3_pool = ConnOnlyPool()
    return collection


class _Conn:
    """a caller's connection whose commit lands, or with ``lost`` raises as one whose reply never came back."""

    def __init__(self, *, lost: bool = False) -> None:
        self.lost = lost

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[None]:
        yield
        if self.lost:
            raise ConnectionError("the commit's reply never came back")

    def transaction(self, **options: Any) -> Any:
        return self._transaction()

    async def execute(self, sql: str, *params: Any) -> str:
        return "INSERT 0 1"


_ROWS = [{"office_key": "sn_NC1", "geo_id": "00001", "votes": 1}]


async def test_a_commit_names_exactly_its_files_and_a_table_not_opted_in_names_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the record this process writes for a commit of an opted-in table does not name exactly the file the
    commit saved, or a table that does not opt in is named one."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    source, registry = _Source(), CollectionRegistry()
    registry.set_generation_source(source)
    results = _collection(registry, "results", opted_in=True)
    totals = _collection(registry, "totals", opted_in=False)
    conn = _Conn()
    async with CallerTransaction(conn) as transaction:
        await results.save_rows(_ROWS, conn=conn)
        await totals.save_rows(_ROWS, conn=conn)
    assert sorted(source.files) == [("results", transaction.delta_files["results"]), ("totals", None)]
    assert set(transaction.delta_files) == {"results"}


async def test_a_commit_that_did_not_land_names_no_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if the record of a commit whose outcome is unknown names its file: a copy would apply rows L3 may never
    have taken."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    source, registry = _Source(), CollectionRegistry()
    registry.set_generation_source(source)
    results = _collection(registry, "results", opted_in=True)
    conn = _Conn(lost=True)
    with pytest.raises(ConnectionError):
        async with CallerTransaction(conn):
            await results.save_rows(_ROWS, conn=conn)
    assert [file for _, file in source.files] == [None] * len(source.files)


def _ap_schema() -> TableSchema:
    """AP results as reports keeps them: keyed by the race (``office_key``), whose codes have no single shape a state can
    be read from; the state in a row column outside the key."""
    return TableSchema(
        name="ap_results",
        primary_key=("office_key", "candidate"),
        columns=[
            Column("office_key", STRING_TYPE),
            Column("candidate", STRING_TYPE),
            Column("join_state_code", STRING_TYPE),
            Column("votes", INT_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
        delta_scope="join_state_code",
    )


class _CountingConn(_Conn):
    """a caller's connection that keeps every statement it is sent."""

    def __init__(self) -> None:
        super().__init__()
        self.statements: list[str] = []

    async def execute(self, sql: str, *params: Any) -> str:
        self.statements.append(sql)
        return "DELETE 1"


async def test_a_delete_of_a_table_keyed_without_its_state_carries_the_state_or_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a delete marker of a table whose key does not name its state (AP results, keyed by the race) is saved
    without the state the writer named for the delete (decision 27: the fold files the marker under that state's
    part), or if such a delete naming no state reaches L3 instead of being refused before any statement: a marker of no
    state would be folded under no state's part, and the deleted row would stay in the full."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    source, registry = _Source(), CollectionRegistry()
    registry.set_generation_source(source)
    base = collection_for_schema(_ap_schema(), entity_class=_Row)
    results = type("_ApResults", (base,), {"write_generation": WRITE_GENERATION})(registry, DefaultCoreConfig(), None)
    results.l3_pool = ConnOnlyPool()
    conn = _CountingConn()
    async with CallerTransaction(conn) as transaction:
        await results.delete_rows([("VA-S", "c0"), ("VA-G", "c1")], conn=conn, delta_scope="VA")
    markers = read_delta_file(tmp_path / transaction.delta_files["ap_results"]).changes
    # in key order (0.96.2: a delta file is written in its table's key order)
    assert [(c.deleted, c.row["office_key"], c.row["candidate"], c.row["join_state_code"]) for c in markers] == [
        (True, "VA-G", "c1", "VA"),
        (True, "VA-S", "c0", "VA"),
    ]
    for delete in (results.delete_rows, results.delete_arrow):
        refused = _CountingConn()
        keys: Any = [("GA-S", "c0")]
        if delete == results.delete_arrow:
            keys = pa.table({"office_key": ["GA-S"], "candidate": ["c0"]})
        with pytest.raises(DeltaFileRefusedError, match="join_state_code"):
            async with CallerTransaction(refused):
                await delete(keys, conn=refused)
        assert refused.statements == [], "refused before any statement reached L3"
    # a state named for a table whose key names it, or that declares none, is refused too: it would be dropped
    with pytest.raises(ValueError, match="delta_scope"):
        async with CallerTransaction(_CountingConn()) as other:
            await _collection(registry, "results", opted_in=True).delete_rows(
                [("sn_NC1", "00001")], conn=other.conn, delta_scope="NC"
            )


@pytest.mark.parametrize(
    ("changes", "match"),
    [
        ({"delta_scope": "office_key"}, "names it already"),
        ({"delta_scope": "nowhere"}, "not a column"),
        ({"delta_files": False}, "opts in to delta files"),
    ],
)
def test_a_delta_scope_is_a_row_column_outside_the_key_of_an_opted_in_table(
    changes: dict[str, Any], match: str
) -> None:
    """Flips if a table declares as its delete markers' state a column its key already names (no marker needs it), a
    column it does not have, or declares one without opting in to delta files (no marker is ever written)."""
    with pytest.raises(ValueError, match=match):
        dataclasses.replace(_ap_schema(), **changes)


_TX_ID = str(uuid.UUID("00000000-0000-4000-8000-000000000903"))


class _Broker:
    """answers each request with the next scripted reply, and keeps each request's body."""

    def __init__(self, *replies: dict[str, Any]) -> None:
        self.replies = list(replies)
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def request_raw(self, *, subject: Subject, payload: bytes, timeout: timedelta | None = None) -> bytes:
        del timeout
        self.sent.append((str(subject), json.loads(payload)))
        return json.dumps(self.replies.pop(0)).encode("utf-8")

    def proxy(self) -> NatsProxyL3Backend:
        nats = MagicMock()
        nats.request_raw = AsyncMock(side_effect=self.request_raw)
        return NatsProxyL3Backend(
            nats_client=nats, namespace_prefix="test", agent_id="agent-123", identity_token=lambda: "token"
        )

    def body(self, subject_suffix: str) -> dict[str, Any]:
        (body,) = [body for subject, body in self.sent if subject.endswith(subject_suffix)]
        return body


async def test_a_pods_commit_hands_the_broker_its_files() -> None:
    """Flips if a pod's ``l3.tx.commit`` stops carrying the delta files its commit named, for the broker to write
    into the epoch records, or a rollback or a commit naming none carries the field."""
    broker = _Broker({"success": True, "tx_id": _TX_ID}, {"success": True})
    async with broker.proxy().transaction():
        pass
    assert DELTA_FILES_FIELD not in broker.body("l3.tx.commit")

    broker = _Broker({"success": True, "tx_id": _TX_ID}, {"success": True})
    with naming_delta_files({"results": _FILE}):
        async with broker.proxy().transaction():
            pass
    assert broker.body("l3.tx.commit")[DELTA_FILES_FIELD] == {"results": _FILE}

    broker = _Broker({"success": True, "tx_id": _TX_ID}, {"success": True})
    with pytest.raises(RuntimeError), naming_delta_files({"results": _FILE}):
        async with broker.proxy().transaction():
            raise RuntimeError("the body failed")
    assert DELTA_FILES_FIELD not in broker.body("l3.tx.rollback")


async def test_a_pods_load_from_files_hands_the_broker_its_file() -> None:
    """Flips if a pod's ``l3.load_files`` of an opted-in table stops carrying the delta file saved for the request, for
    the broker to name in the load's epoch record (decision 17), or a load naming none carries the field."""
    files = [LoadFile(url="https://bucket/0000.parquet", rows=1)]
    reply = {"success": True, "row_count": 1, "files": [{"index": 0, "rows_loaded": 1}]}
    broker = _Broker(dict(reply))
    await broker.proxy().load_files(
        "results", files, columns=["votes"], constants={}, rows_per_transaction=10, timeout_ms=1_000
    )
    assert DELTA_FILES_FIELD not in broker.body("l3.load_files")

    broker = _Broker(dict(reply))
    with naming_delta_files({"results": _FILE}):
        await broker.proxy().load_files(
            "results", files, columns=["votes"], constants={}, rows_per_transaction=10, timeout_ms=1_000
        )
    assert broker.body("l3.load_files")[DELTA_FILES_FIELD] == {"results": _FILE}


async def test_a_direct_pool_commit_names_the_generation_each_table_s_advance_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a commit on a direct pool does not hand its writer the token each table's advance wrote
    (``CallerTransaction.committed_generations``), which the writer folds the commit's delta files by; or hands one
    for a commit that did not land."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    source, registry = _Source(), CollectionRegistry()
    registry.set_generation_source(source)
    results = _collection(registry, "results", opted_in=True)
    totals = _collection(registry, "totals", opted_in=False)
    conn = _Conn()
    async with CallerTransaction(conn) as transaction:
        await results.save_rows(_ROWS, conn=conn)
        await totals.save_rows(_ROWS, conn=conn)
        assert transaction.committed_generations == {}, "named before the commit landed"
    advanced = {table: f"inc:{index + 1}" for index, (table, _) in enumerate(source.files)}
    assert transaction.committed_generations == advanced and set(advanced) == {"results", "totals"}

    lost = CallerTransaction(_Conn(lost=True))
    with pytest.raises(ConnectionError):
        async with lost:
            await results.save_rows(_ROWS, conn=lost.conn)
    assert lost.committed_generations == {}


async def test_a_pod_s_commit_names_the_generations_its_broker_reply_named() -> None:
    """Flips if a commit through the L3 broker does not hand its writer the tokens the ``l3.tx.commit`` reply named
    (the task's committed-generations record), or hands an earlier commit's, or one for a commit the broker refused;
    or a direct pool's commit is handed what a broker reply earlier in its task named."""
    broker = _Broker({"success": True, "row_count": 1, "generations": {"results": "inc:3"}})
    await broker.proxy().execute("UPDATE results SET votes = 1")  # an earlier commit in this task

    broker = _Broker({"success": True, "tx_id": _TX_ID}, {"success": True, "generations": {"results": "inc:9"}})
    async with broker.proxy().acquire() as conn, CallerTransaction(conn) as transaction:
        pass
    assert transaction.committed_generations == {"results": "inc:9"}

    broker = _Broker({"success": True, "tx_id": _TX_ID}, {"success": False, "error_message": "refused"})
    refused: CallerTransaction | None = None
    with pytest.raises(Exception, match="refused"):
        async with broker.proxy().acquire() as conn, CallerTransaction(conn) as refused:
            pass
    assert refused is not None and refused.committed_generations == {}

    async with CallerTransaction(_Conn()) as direct:
        pass
    assert direct.committed_generations == {}


# --- a failed load request's file, named unconfirmed (ruling C of 2026-11-23) ------------------------------------------

_PREFIXES = [{"state": "VA"}]


class _ReaderBeforeUnconfirmed(BaseModel):
    """the stored body as a 0.95 reader built before the unconfirmed field reads it: it knows the delta file and a
    load's prefixes, and ignores a field it does not know."""

    table: str
    whole_table: bool = False
    prefixes: list[dict[str, str]] | None = None
    delta_file: str | None = None


def test_an_unconfirmed_file_is_stored_under_its_own_field_and_read_back_marked() -> None:
    """Flips if a failed load request's file is stored as ``delta_file`` (a reader that applies it would hold rows L3
    never took) or read back unmarked."""
    body = epoch_change_body("results", None, prefixes=_PREFIXES, unconfirmed_delta_file=_FILE)
    stored = json.loads(body)
    assert stored["unconfirmed_delta_file"] == _FILE and "delta_file" not in stored
    record = read_epoch_change_body(body, "results", "i:1")
    assert (record.delta_file, record.delta_file_unconfirmed, record.prefixes) == (_FILE, True, _PREFIXES)
    whole = epoch_change_body("results", None, prefixes=_PREFIXES, delta_file=_FILE)
    named = read_epoch_change_body(whole, "results", "i:2")
    assert named.delta_file_unconfirmed is False


def test_a_reader_built_before_the_unconfirmed_field_reads_it_as_a_load_naming_no_file() -> None:
    """Flips if a reader built before the field (a pod not yet upgraded, mid-roll) would apply the unconfirmed file:
    it must read the record as a load of its prefixes naming no file, as before the ruling."""
    body = epoch_change_body("results", None, prefixes=_PREFIXES, unconfirmed_delta_file=_FILE)
    older = _ReaderBeforeUnconfirmed.model_validate_json(body)
    assert (older.whole_table, older.prefixes, older.delta_file) == (True, _PREFIXES, None)


@pytest.mark.parametrize(
    "form",
    [
        {"rows": [ChangedRow(ids=["a"])]},
        {"rows": None, "keys_unknown": True},
        {"rows": None},
        {"rows": None, "prefixes": _PREFIXES, "delta_file": _FILE},
    ],
)
def test_an_unconfirmed_file_is_named_only_on_a_loads_prefix_record_and_never_beside_a_file(
    form: dict[str, Any],
) -> None:
    """Flips if an unconfirmed file is accepted on a keyed or keys-unknown record, on a whole-table record naming no
    prefix, or beside a confirmed file: no reader would know which to apply."""
    rows = form.pop("rows")
    with pytest.raises(ValueError, match="unconfirmed|never both"):
        epoch_change_body("results", rows, unconfirmed_delta_file=_FILE, **form)


class _UnconfirmedSource(_Source):
    """a source that records the unconfirmed field."""

    def __init__(self) -> None:
        super().__init__()
        self.unconfirmed: list[str | None] = []

    async def advance_with_change(  # type: ignore[override]
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        prefixes: Sequence[Mapping[str, str]] | None = None,
        delta_file: str | None = None,
        unconfirmed_delta_file: str | None = None,
    ) -> str:
        self.unconfirmed.append(unconfirmed_delta_file)
        return await super().advance_with_change(table_name, rows, prefixes=prefixes, delta_file=delta_file)


async def test_an_unconfirmed_file_reaches_a_source_that_takes_it_and_never_one_that_does_not() -> None:
    """Flips if an advance naming an unconfirmed file hands it to a source as ``delta_file`` (a source built before the
    field would record it confirmed), or never hands it to one that takes it."""
    newer = _UnconfirmedSource()
    await advance_recording(newer, "results", None, prefixes=_PREFIXES, unconfirmed_delta_file=_FILE)
    assert (newer.unconfirmed, newer.files) == ([_FILE], [("results", None)])
    older = _Source()
    await advance_recording(older, "results", None, prefixes=_PREFIXES, unconfirmed_delta_file=_FILE)
    assert older.files == [("results", None)]


# --- a load's intent record, beside its loading writer's beat (Pace's ruling of 2026-11-23) -----------------------------

_WRITER = "write-ledger.aibots.hub-0195f3"


class _ReaderBeforeIntent(BaseModel):
    """the stored body as a reader built with decision 43 and before the intent reads it: it ignores the writer."""

    table: str
    whole_table: bool = False
    prefixes: list[dict[str, str]] | None = None
    delta_file: str | None = None
    unconfirmed_delta_file: str | None = None


def test_an_intent_names_its_loading_writer_beside_the_unconfirmed_file_and_reads_it_back() -> None:
    """Flips if the loading writer's beat key is not stored, or not read back, beside the unconfirmed file: the writer
    could then not tell a crashed hub from one still loading."""
    body = epoch_change_body(
        "results", None, prefixes=_PREFIXES, unconfirmed_delta_file=_FILE, unconfirmed_writer=_WRITER
    )
    stored = json.loads(body)
    assert (stored["unconfirmed_delta_file"], stored["unconfirmed_writer"]) == (_FILE, _WRITER)
    record = read_epoch_change_body(body, "results", "i:1")
    assert (record.delta_file, record.delta_file_unconfirmed, record.unconfirmed_writer) == (_FILE, True, _WRITER)
    stopped = read_epoch_change_body(
        epoch_change_body("results", None, prefixes=_PREFIXES, unconfirmed_delta_file=_FILE), "results", "i:2"
    )
    assert stopped.unconfirmed_writer is None, "a stopped load's record names no writer, and is confirmed when asked"


def test_older_readers_read_an_intent_as_before_never_as_a_file_to_apply() -> None:
    """Flips if a reader built before the intent, or before decision 43, would apply the intent's file: the first reads
    a stopped load's record (copies wait), the second a load naming no file, as before."""
    body = epoch_change_body(
        "results", None, prefixes=_PREFIXES, unconfirmed_delta_file=_FILE, unconfirmed_writer=_WRITER
    )
    before_intent = _ReaderBeforeIntent.model_validate_json(body)
    assert (before_intent.delta_file, before_intent.unconfirmed_delta_file) == (None, _FILE)
    before_unconfirmed = _ReaderBeforeUnconfirmed.model_validate_json(body)
    assert (before_unconfirmed.whole_table, before_unconfirmed.delta_file) == (True, None)


def test_a_loading_writer_is_named_only_beside_an_unconfirmed_file() -> None:
    """Flips if a writer is accepted on a record naming no unconfirmed file: no reader would know what it waits on."""
    with pytest.raises(ValueError, match="loading writer"):
        epoch_change_body("results", None, prefixes=_PREFIXES, delta_file=_FILE, unconfirmed_writer=_WRITER)
    with pytest.raises(ValueError, match="beat key"):
        epoch_change_body("results", None, prefixes=_PREFIXES, unconfirmed_delta_file=_FILE, unconfirmed_writer="a b")


class _IntentSource(_UnconfirmedSource):
    """a source that records the loading writer too."""

    def __init__(self) -> None:
        super().__init__()
        self.writers: list[str | None] = []

    async def advance_with_change(  # type: ignore[override]
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        prefixes: Sequence[Mapping[str, str]] | None = None,
        delta_file: str | None = None,
        unconfirmed_delta_file: str | None = None,
        unconfirmed_writer: str | None = None,
    ) -> str:
        self.writers.append(unconfirmed_writer)
        return await super().advance_with_change(
            table_name, rows, prefixes=prefixes, delta_file=delta_file, unconfirmed_delta_file=unconfirmed_delta_file
        )


async def test_an_intents_writer_reaches_a_source_that_takes_it_and_an_older_one_records_a_stopped_load() -> None:
    """Flips if the writer never reaches a source that takes it, or a source built before it is handed it (its
    signature refuses it) or loses the unconfirmed file with it."""
    newer = _IntentSource()
    await advance_recording(
        newer, "results", None, prefixes=_PREFIXES, unconfirmed_delta_file=_FILE, unconfirmed_writer=_WRITER
    )
    assert (newer.unconfirmed, newer.writers) == ([_FILE], [_WRITER])
    older = _UnconfirmedSource()
    await advance_recording(
        older, "results", None, prefixes=_PREFIXES, unconfirmed_delta_file=_FILE, unconfirmed_writer=_WRITER
    )
    assert older.unconfirmed == [_FILE]


# --- a table the broker advances by its trigger: a local write tells the copy its commit's epoch ------------------------


class _RepliedConn(_Conn):
    """a caller's connection to the broker: its commit's reply names the token the broker's advance wrote for each table
    (``record_reply_generations``, as ``NatsProxyL3Backend`` hands it every ``l3.tx.commit`` reply)."""

    def __init__(self, tokens: Mapping[str, str]) -> None:
        super().__init__()
        self.tokens = dict(tokens)

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[None]:
        yield
        record_reply_generations({"success": True, "generations": self.tokens}, ends_write=True)


def _trigger_advanced(registry: CollectionRegistry, name: str) -> Any:
    """a collection that advances no generation itself (as a tool pod's own tables declare: the broker advances them by
    their change-note trigger alone, ``GENERATION_BY_EPOCH``), its table opted in to delta files."""
    base = collection_for_schema(_schema(name, opted_in=True), entity_class=_Row)
    collection = base(registry, DefaultCoreConfig(), None)
    collection.l3_pool = ConnOnlyPool()
    return collection


async def test_a_trigger_advanced_tables_write_tells_the_copy_its_keys_at_the_commits_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a write to a table the broker advances by its trigger alone tells the copy (a cache taking key
    batches) its keys at no epoch: the copy then read every key from L3 by key (``why="no_epoch"``) instead of merging
    it from the commit's delta file, 62,800-98,200 keys a pass after a reset rewrote every state (the local burst
    replay, 2026-11-25). The epoch must be the one the broker's reply named for the commit, whose record names the
    file; outside such a commit (a direct pool's, one that did not land) the keys stay at none, as before."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    registry = CollectionRegistry()
    results = _trigger_advanced(registry, "results")
    assert not results.advances_write_generation
    told: list[tuple[int, str | None]] = []
    rows: list[Any] = []
    registry.register_derived_cache(
        "results",
        on_row=rows.append,
        on_table_dropped=lambda: None,
        on_partition=lambda partition: None,
        on_keys=lambda keys, epoch: told.append((keys.num_rows, epoch)),
    )
    conn = _RepliedConn({"results": "inc:41"})
    async with CallerTransaction(conn) as transaction:
        await results.save_rows(_ROWS, conn=conn)
    assert told == [(1, "inc:41")], "the copy was told the write's keys at no epoch, or another commit's"
    assert transaction.committed_generations == {"results": "inc:41"}
    assert rows == [], "the copy was handed a row message a key besides its batch"

    told.clear()
    direct = _Conn()
    async with CallerTransaction(direct):
        await results.save_rows(_ROWS, conn=direct)
    assert told == [(1, None)], "a commit no broker reply named was told an epoch"


# --- a reset names its file (study of unknown keys, 2026-12-02, cause 2) -------------------------------------------


def _reset_file(root: Path, rows: Sequence[Mapping[str, Any]] = ()) -> str:
    """a reset's delta file as its writer saves it: the clear (the one empty prefix), then ``rows``."""
    delta = _collection(CollectionRegistry(), "results", opted_in=True).table_delta()
    delta.clears_table()
    delta.rows(list(rows), ["office_key", "geo_id", "votes"])
    return write_delta_file(root, delta, f"reset{len(rows)}")


async def test_a_reset_settled_with_its_file_names_it_on_its_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the record a reset of an opted-in table writes (``settle_reset``, on a direct pool) names no file while
    its commit saved one, or stops being a reset: a reader following by key then meets keys unknown at every reset."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    source, registry = _Source(), CollectionRegistry()
    registry.set_generation_source(source)
    results = _collection(registry, "results", opted_in=True)
    name = _reset_file(tmp_path, _ROWS)
    with naming_delta_files({"results": name}):
        await results.settle_reset()
    assert source.files == [("results", name)] and source.reasons == ["reset"]


def test_an_older_reader_reads_a_reset_naming_its_file_as_a_reset() -> None:
    """Flips if a reset's record naming its file stops reading, to a reader built before it (0.96: it applies a reset
    whatever file it names), as the whole table with the reset's reason and no key prefix: that reader would then take
    the reset for a load or a keyed commit and keep the old table's rows. Expand only: nothing it reads changed."""

    class _Reader096(BaseModel):
        table: str
        whole_table: bool = False
        prefixes: list[dict[str, str]] | None = None
        partition: dict[str, str] | None = None
        reason: str | None = None
        delta_file: str | None = None

    body = epoch_change_body("results", None, reason="reset", delta_file=_FILE)
    older = _Reader096.model_validate_json(body)
    assert older.whole_table and older.reason == "reset" and older.prefixes is None and older.partition is None


class _Told:
    """a derived cache taking files (a copy), recording what the registry told it."""

    def __init__(self, registry: CollectionRegistry, *, takes_files: bool = True) -> None:
        self.said: list[tuple[str, Any]] = []
        registry.register_derived_cache(
            "results",
            on_row=lambda message: self.said.append(("row", message.ids)),
            on_table_dropped=lambda: self.said.append(("dropped", None)),
            on_partition=lambda partition: self.said.append(("partition", dict(partition))),
            on_table_reset=lambda token: self.said.append(("reset", token)),
            on_file_prefixes=(
                (lambda prefixes, epoch: self.said.append(("cleared", ([dict(p) for p in prefixes], epoch))))
                if takes_files
                else None
            ),
            on_keys=lambda keys, epoch: self.said.append(("keys", (keys.num_rows, epoch))),
        )


async def test_a_reader_applies_a_reset_naming_its_file_from_it_and_one_naming_none_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the registry, given a reset's record naming its file, tells a copy anything but the clear (the empty
    prefix) and then the file's keys at the reset's epoch; or given a reset naming no file (an older writer's), or one
    whose file cannot be had, anything but the reset as before (the copy reloads it, an allowed whole reload)."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    registry = CollectionRegistry()
    copy = _Told(registry)
    name = _reset_file(tmp_path, [*_ROWS, {"office_key": "sn_NC1", "geo_id": "00002", "votes": 2}])
    await registry.apply_epoch_change(
        EpochChange(table="results", token="inc:7", whole_table=True, reason="reset", delta_file=name)
    )
    assert copy.said == [("cleared", ([{}], "inc:7")), ("keys", (2, "inc:7"))]

    copy.said.clear()
    await registry.apply_epoch_change(EpochChange(table="results", token="inc:8", whole_table=True, reason="reset"))
    assert copy.said == [("reset", "inc:8")], "a reset naming no file is read as before"

    copy.said.clear()
    await registry.apply_epoch_change(
        EpochChange(table="results", token="inc:9", whole_table=True, reason="reset", delta_file="results/gone.arrow")
    )
    assert copy.said == [("reset", "inc:9")], "a lost reset file is the reset as before, never a wait"

    copy.said.clear()
    plain = _collection(CollectionRegistry(), "results", opted_in=True).table_delta()
    plain.rows(list(_ROWS), ["office_key", "geo_id", "votes"])
    unclear = write_delta_file(tmp_path, plain, "unclear")
    await registry.apply_epoch_change(
        EpochChange(table="results", token="inc:10", whole_table=True, reason="reset", delta_file=unclear)
    )
    assert copy.said == [("reset", "inc:10")], "a file that does not say the clear is never applied as the reset"


async def test_a_cache_taking_no_file_hears_a_reset_naming_its_file_as_a_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a derived cache that takes no files (one built before delta files) is told only the reset's keys,
    keeping every row of the old table."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    registry = CollectionRegistry()
    older = _Told(registry, takes_files=False)
    name = _reset_file(tmp_path, _ROWS)
    await registry.apply_epoch_change(
        EpochChange(table="results", token="inc:3", whole_table=True, reason="reset", delta_file=name)
    )
    assert older.said[0] == ("reset", "inc:3")


async def test_a_pods_truncate_hands_the_broker_its_clear_only_file() -> None:
    """Flips if a pod's ``l3.truncate`` of an opted-in table stops carrying the clear-only file its reset saved, for a
    broker that knows the field to name in the reset's record, or a truncate naming none carries the field (a broker
    that does not know it ignores it: its record names none, read as before)."""
    broker = _Broker({"success": True})
    await broker.proxy().truncate("results")
    assert DELTA_FILES_FIELD not in broker.body("l3.truncate")

    broker = _Broker({"success": True})
    with naming_delta_files({"results": _FILE}):
        await broker.proxy().truncate("results", reason="reset")
    assert broker.body("l3.truncate")[DELTA_FILES_FIELD] == {"results": _FILE}


# --- a stopped load's record says exactly what landed -------------------------------

#: the hub's L3LoadOutcome of a load that stopped in its first file with nothing committed and no COMMIT in doubt
_NOTHING_LANDED = {
    "rows_committed": 0,
    "whole_files": 0,
    "stopped_file": 0,
    "stopped_file_rows": 0,
    "rows_in_doubt": 0,
    "not_started_from": 1,
}


def test_a_stopped_loads_outcome_is_stored_beside_its_unconfirmed_file_and_read_back() -> None:
    """Flips if the hub's outcome of a stopped load is not stored beside the unconfirmed file, or not read back: the
    writer then confirms a load that committed nothing by reading every key of its request from L3."""
    body = epoch_change_body(
        "results", None, prefixes=_PREFIXES, unconfirmed_delta_file=_FILE, unconfirmed_outcome=_NOTHING_LANDED
    )
    assert json.loads(body)["unconfirmed_outcome"] == _NOTHING_LANDED
    record = read_epoch_change_body(body, "results", "i:1")
    assert record.unconfirmed_outcome == _NOTHING_LANDED
    assert record.load_outcome == LoadOutcome(
        rows_committed=0, whole_files=0, stopped_file=0, stopped_file_rows=0, rows_in_doubt=0, not_started_from=1
    )
    assert record.load_outcome.nothing_landed
    plain = read_epoch_change_body(
        epoch_change_body("results", None, prefixes=_PREFIXES, unconfirmed_delta_file=_FILE), "results", "i:2"
    )
    assert plain.unconfirmed_outcome is None and plain.load_outcome is None, "absent: today's reading"


@pytest.mark.parametrize(
    "outcome",
    ["nothing", 3, {"rows_committed": 0}, {**_NOTHING_LANDED, "rows_in_doubt": "none"}],
    ids=["text", "number", "fields-missing", "doubt-not-a-count"],
)
def test_an_outcome_that_does_not_read_whole_is_read_as_none_never_a_malformed_record(outcome: Any) -> None:
    """Flips if a record whose outcome a reader cannot trust is refused as malformed (every copy then stops on it) or
    read as nothing landed (a row that landed would be missed): it reads as today's record."""
    body = json.loads(epoch_change_body("results", None, prefixes=_PREFIXES, unconfirmed_delta_file=_FILE))
    body["unconfirmed_outcome"] = outcome
    record = read_epoch_change_body(json.dumps(body).encode(), "results", "i:1")
    assert record.delta_file_unconfirmed and record.load_outcome is None


def test_readers_before_the_outcome_read_the_record_as_before() -> None:
    """Flips if the outcome changes what a reader built before it reads: a stopped load's unconfirmed file."""
    body = epoch_change_body(
        "results", None, prefixes=_PREFIXES, unconfirmed_delta_file=_FILE, unconfirmed_outcome=_NOTHING_LANDED
    )
    before = _ReaderBeforeIntent.model_validate_json(body)
    assert (before.delta_file, before.unconfirmed_delta_file, before.prefixes) == (None, _FILE, _PREFIXES)


def test_an_outcome_is_named_only_beside_an_unconfirmed_file() -> None:
    """Flips if an outcome is accepted on a record naming no unconfirmed file: no reader would know what it is of."""
    with pytest.raises(ValueError, match="outcome"):
        epoch_change_body("results", None, prefixes=_PREFIXES, delta_file=_FILE, unconfirmed_outcome=_NOTHING_LANDED)


class _OutcomeSource(_UnconfirmedSource):
    """a source that records the outcome too."""

    def __init__(self) -> None:
        super().__init__()
        self.outcomes: list[Mapping[str, Any] | None] = []

    async def advance_with_change(  # type: ignore[override]
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        prefixes: Sequence[Mapping[str, str]] | None = None,
        delta_file: str | None = None,
        unconfirmed_delta_file: str | None = None,
        unconfirmed_outcome: Mapping[str, Any] | None = None,
    ) -> str:
        self.outcomes.append(unconfirmed_outcome)
        return await super().advance_with_change(
            table_name, rows, prefixes=prefixes, delta_file=delta_file, unconfirmed_delta_file=unconfirmed_delta_file
        )


async def test_the_hubs_advance_takes_the_outcome_and_hands_it_only_to_a_source_that_records_it() -> None:
    """Flips if advance_for_write does not name the parameter (the hub reads its signature and passes the outcome only
    when it is named), or the outcome is handed to a source built before it."""
    assert "unconfirmed_outcome" in inspect.signature(advance_for_write).parameters
    newer = _OutcomeSource()
    await advance_for_write(
        newer,
        "results",
        None,
        schema=None,
        tenancy=TENANCY_UNDECLARED,
        prefixes=_PREFIXES,
        unconfirmed_delta_file=_FILE,
        unconfirmed_outcome=_NOTHING_LANDED,
    )
    assert (newer.unconfirmed, newer.outcomes) == ([_FILE], [_NOTHING_LANDED])
    older = _UnconfirmedSource()
    await advance_for_write(
        older,
        "results",
        None,
        schema=None,
        tenancy=TENANCY_UNDECLARED,
        prefixes=_PREFIXES,
        unconfirmed_delta_file=_FILE,
        unconfirmed_outcome=_NOTHING_LANDED,
    )
    assert older.unconfirmed == [_FILE]


# --- a run deleted names each prefix's delete epoch -----------------------------------------

_RUNS = [{"join_state_code": "CA", "run_id": "run9"}, {"join_state_code": "CA", "run_id": "run10"}]
_DELETED_AT = [7 << 40, 9 << 40]


def test_a_run_deleteds_epochs_are_stored_beside_its_prefixes_and_read_back() -> None:
    """Flips if a run deleted's delete epochs are not stored beside its prefixes, or not read back: a copy of a table
    that opts in to delta files then cannot tell the record from an older writer's load and reloads the table whole."""
    body = epoch_change_body("results", None, prefixes=_RUNS, run_deleted_at=_DELETED_AT)
    assert json.loads(body)["run_deleted_at"] == _DELETED_AT
    record = read_epoch_change_body(body, "results", "i:1")
    assert (record.prefixes, record.run_deleted_at, record.reason, record.delta_file) == (
        _RUNS,
        _DELETED_AT,
        None,
        None,
    )
    plain = read_epoch_change_body(epoch_change_body("results", None, prefixes=_RUNS), "results", "i:2")
    assert plain.run_deleted_at is None, "absent: today's reading"


@pytest.mark.parametrize(
    "stored",
    ["7", [7 << 40], [7 << 40, "9"], [7 << 40, True], [7 << 40, 0], {"a": 1}],
    ids=["text", "one-short", "not-a-count", "a-bool", "zero", "mapping"],
)
def test_run_delete_epochs_that_do_not_read_whole_are_read_as_none_never_a_malformed_record(stored: Any) -> None:
    """Flips if a record whose delete epochs a reader cannot trust is refused as malformed (every copy then stops on
    it) or read with them (a copy would clear rows by an epoch it cannot trust): it reads as today's record."""
    body = json.loads(epoch_change_body("results", None, prefixes=_RUNS))
    body["run_deleted_at"] = stored
    record = read_epoch_change_body(json.dumps(body).encode(), "results", "i:1")
    assert record.prefixes == _RUNS and record.run_deleted_at is None


def test_readers_before_the_run_delete_epochs_read_the_record_as_before() -> None:
    """Flips if the delete epochs change what a reader built before them reads: a whole-table record of the prefixes,
    naming no file (a copy of an opted-in table refuses it and reloads; any other follower drops the prefixes)."""
    body = epoch_change_body("results", None, prefixes=_RUNS, run_deleted_at=_DELETED_AT)
    before = _ReaderBeforeUnconfirmed.model_validate_json(body)
    assert (before.whole_table, before.prefixes, before.delta_file) == (True, _RUNS, None)


@pytest.mark.parametrize(
    "named",
    [
        {"prefixes": _RUNS, "run_deleted_at": _DELETED_AT[:1]},
        {"prefixes": None, "run_deleted_at": _DELETED_AT},
        {"prefixes": _RUNS, "run_deleted_at": _DELETED_AT, "delta_file": _FILE},
        {"prefixes": _RUNS, "run_deleted_at": [0, 1]},
    ],
    ids=["one-short", "no-prefixes", "beside-a-file", "not-an-epoch"],
)
def test_run_delete_epochs_are_named_only_one_a_prefix_of_a_record_naming_no_file(named: dict[str, Any]) -> None:
    """Flips if delete epochs are accepted where no reader could apply them: not one a prefix, with no prefix, beside a
    delta file (a load's own), or not a row epoch."""
    with pytest.raises(ValueError, match="delete epoch"):
        epoch_change_body("results", None, **named)


def test_a_run_deleted_naming_an_owed_file_and_its_dates_is_written_and_reads_back_whole_with_both() -> None:
    """Flips if a dead writer's run deleted, for an owner that confirms owed files, cannot carry both its owed file and
    its delete epochs (owner's ruling 2026-12-08): refused at the write, or read back as malformed (every reader then
    stops on it and the table goes behind on every pod), or read back without either."""
    owed = owed_delta_file_name("results")
    body = epoch_change_body(
        "results", None, prefixes=_RUNS, run_deleted_at=_DELETED_AT, owed_delta_file=owed, owed_kind=OWED_KEYS
    )
    stored = json.loads(body)
    assert (stored["run_deleted_at"], stored["owed_delta_file"], stored["owed_kind"]) == (_DELETED_AT, owed, OWED_KEYS)
    record = read_epoch_change_body(body, "results", "i:1")
    assert (record.prefixes, record.run_deleted_at, record.reason) == (_RUNS, _DELETED_AT, None)
    assert record.delta_file == owed and record.delta_file_owed == OWED_KEYS and record.delta_file_unconfirmed
    assert record.delta_file_keys_only


async def test_a_run_deleted_naming_an_owed_file_and_its_dates_passes_the_advance_s_checks() -> None:
    """Flips if the advance's own check refuses a run deleted naming an owed file beside its delete epochs, before
    anything is advanced: the dead writer's window is then never repaired."""
    source = _DatedSource()
    await advance_recording(
        source,
        "results",
        None,
        prefixes=_RUNS,
        run_deleted_at=_DELETED_AT,
        owed_delta_file=owed_delta_file_name("results"),
        owed_kind=OWED_KEYS,
    )
    assert source.dated == [_DELETED_AT]


async def test_run_delete_epochs_beside_a_keys_only_file_are_refused_at_the_write() -> None:
    """Flips if delete epochs are accepted beside a keys-only file, which no reader applies them beside: the write
    refuses them as the record refuses them, rather than store a record read back without them."""
    with pytest.raises(ValueError, match="delete epoch"):
        epoch_change_body("results", None, prefixes=_RUNS, run_deleted_at=_DELETED_AT, keys_delta_file=_FILE)
    with pytest.raises(ValueError, match="delete epoch"):
        await advance_recording(
            _DatedSource(), "results", None, prefixes=_RUNS, run_deleted_at=_DELETED_AT, keys_delta_file=_FILE
        )


@pytest.mark.parametrize(
    "named",
    [{"delta_file": _FILE}, {"keys_delta_file": _FILE}],
    ids=["a-load-s-own-file", "a-keys-only-file"],
)
def test_run_delete_epochs_stored_beside_a_file_they_are_not_named_beside_read_as_none_never_malformed(
    named: dict[str, Any],
) -> None:
    """Flips if delete epochs stored beside a file they are never named beside (a load's own, or a keys-only file)
    make the record malformed (every copy then stops on it) or are read with it: the record reads as today's, its file
    kept."""
    body = json.loads(epoch_change_body("results", None, prefixes=_RUNS, **named))
    body["run_deleted_at"] = _DELETED_AT
    record = read_epoch_change_body(json.dumps(body).encode(), "results", "i:1")
    assert record.prefixes == _RUNS and record.run_deleted_at is None and record.delta_file == _FILE


class _DatedSource(_Source):
    """a source that records a run deleted's epochs too."""

    def __init__(self) -> None:
        super().__init__()
        self.dated: list[list[int] | None] = []

    async def advance_with_change(  # type: ignore[override]
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        prefixes: Sequence[Mapping[str, str]] | None = None,
        run_deleted_at: Sequence[int] | None = None,
    ) -> str:
        self.dated.append(None if run_deleted_at is None else list(run_deleted_at))
        return await super().advance_with_change(table_name, rows, prefixes=prefixes)


async def test_run_delete_epochs_reach_a_source_that_takes_them_and_never_one_that_does_not() -> None:
    """Flips if an advance naming a run deleted's epochs never hands them to a source that records them, or hands them
    to one built before them (it records the prefixes as before)."""
    newer = _DatedSource()
    await advance_recording(newer, "results", None, prefixes=_RUNS, run_deleted_at=_DELETED_AT)
    assert newer.dated == [_DELETED_AT]
    older = _Source()
    await advance_recording(older, "results", None, prefixes=_RUNS, run_deleted_at=_DELETED_AT)
    assert older.files == [("results", None)]


# --- the record's file told with its keys (order B3 of design-copy-applies-finished-loads-under-a-write) ---------------


async def test_a_record_naming_its_file_tells_a_copy_the_file_with_its_keys_and_a_cache_built_before_as_before() -> (
    None
):
    """Flips if a cache that takes the file with its keys (a copy, ``on_keys_with_file``) is not told the file the
    epoch's record names, or if a cache registered as one built before it (``on_keys`` alone, two arguments) stops
    being told the keys and the epoch as before: a newer writer's record (a file naming its write's version), an older
    writer's (a file of the older name, and a record naming no file), and a local write's keys, which come with no
    record. The record is the same record either way: nothing written changes."""
    registry = CollectionRegistry()
    older: list[tuple[int, str | None]] = []
    newer: list[tuple[int, str | None, str | None]] = []
    newer_plain: list[tuple[int, str | None]] = []
    registry.register_derived_cache(
        "results",
        on_row=lambda message: None,
        on_table_dropped=lambda: None,
        on_partition=lambda partition: None,
        on_keys=lambda keys, epoch: older.append((keys.num_rows, epoch)),
    )
    registry.register_derived_cache(
        "results",
        on_row=lambda message: None,
        on_table_dropped=lambda: None,
        on_partition=lambda partition: None,
        on_keys=lambda keys, epoch: newer_plain.append((keys.num_rows, epoch)),
        on_keys_with_file=lambda keys, epoch, file: newer.append((keys.num_rows, epoch, file)),
    )
    versioned = "results/v41-0123456789abcdef.arrow"
    rows = [ChangedRow(ids=["a", "1"]), ChangedRow(ids=["a", "2"])]
    await registry.apply_epoch_change(EpochChange(table="results", token="i:1", rows=rows, delta_file=versioned))
    await registry.apply_epoch_change(EpochChange(table="results", token="i:2", rows=rows, delta_file=_FILE))
    await registry.apply_epoch_change(EpochChange(table="results", token="i:3", rows=rows))
    with registry.keys_told("results", pa.table({"k0": ["a"], "k1": ["3"]}), "i:4"):
        pass
    assert older == [(2, "i:1"), (2, "i:2"), (2, "i:3"), (1, "i:4")], "a cache built before was told otherwise"
    assert newer == [(2, "i:1", versioned), (2, "i:2", _FILE), (2, "i:3", None), (1, "i:4", None)]
    assert newer_plain == [], "a cache taking the file was told the keys twice"
