"""A run marker carries the write that wrote it (``RUN_MARKER_VERSION``; the owner's ruling of 2026-12-13, design A of
``design-dead-write-rows-stay-out``: a dead write's clear of a run counts for no reader, ``CountCut``).

The expand step: the column is nullable, an unstamped marker's statement names the four columns as before (an older
writer, or a table the expand has not reached), and a stamped one binds the version after the prefix's values.
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest

from threetears.core.backends.sql import SqlL3Backend
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.delta_files import LoadDelta
from threetears.core.collections.schema_backed import INT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.ddl.row_epoch import row_versions, wall_clock_ms
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.core.ddl.run_markers import (
    RUN_MARKERS_EXPAND,
    record_table_reset,
    run_marker_insert_sql,
    table_reset_marker_sql,
)
from threetears.core.exceptions import DataLayerUnavailableError
from threetears.interfaces.keyed.keys import OPERATOR_RESET_VERSION
from threetears.nats import Subject

from packages.core.tests.arrow_door_support import RecordingHub, collection_of
from packages.core.tests.unit.ddl.versioned_store_support import held, store_of

#: a versioned table that opts in to delta files, its key naming its scope (as ``test_delta_file_stamps``' table)
_STAMPED = TableSchema(
    name="stamped_results",
    primary_key=("office_key", "geo_id"),
    columns=[
        Column("office_key", STRING_TYPE),
        Column("geo_id", STRING_TYPE),
        Column("votes", INT_TYPE, nullable=True),
    ],
    row_epoch=row_versions("office_key"),
    l1_eviction=TEST_L1_TABLE,
    delta_files=True,
)

#: an LSF table: its key leads with the scope, then the run (as ``test_append_only_writes``' table)
_PROJECTIONS = TableSchema(
    name="ve_projections",
    primary_key=("join_state_code", "run_id", "geo_id"),
    columns=[
        Column("join_state_code", STRING_TYPE),
        Column("run_id", INT_TYPE),
        Column("geo_id", STRING_TYPE),
        Column("value", INT_TYPE),
    ],
    row_epoch=row_versions("join_state_code"),
    l1_eviction=TEST_L1_TABLE,
)


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """the delta files' directory: a load and a reset of a table that opts in to delta files save one."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def now() -> int:
    """a stamp of now, as a transaction's clock draws one, drawn when the test runs (a stale one is refused)."""
    return wall_clock_ms() << 15


def test_a_stamped_marker_binds_the_write_version_after_its_prefix_and_an_unstamped_one_is_as_before() -> None:
    """Flips if an unstamped marker's statement changes (an older table holds no version column), or a stamped one
    binds the version anywhere but after the prefix's values."""
    assert run_marker_insert_sql(["text", "integer"], 0) == (
        "INSERT INTO threetears_run_markers (table_name, scope, prefix, epoch) VALUES "
        "($1, ($3::text)::text, array_to_string(ARRAY[($3::text)::text, ($4::integer)::text], chr(31)), $2)"
    )
    assert run_marker_insert_sql(["text", "integer"], 0, stamped=True) == (
        "INSERT INTO threetears_run_markers (table_name, scope, prefix, epoch, source_version) VALUES "
        "($1, ($3::text)::text, array_to_string(ARRAY[($3::text)::text, ($4::integer)::text], chr(31)), $2, "
        "$5::bigint)"
    )
    assert RUN_MARKERS_EXPAND == (
        "ALTER TABLE threetears_run_markers ADD COLUMN IF NOT EXISTS source_version BIGINT"
    ), "nullable, no default, no index: a catalog change alone on PostgreSQL and YugabyteDB"


async def test_a_direct_store_stamps_each_run_marker_with_the_write_version(now: int) -> None:
    """Flips if a store on a direct connection drops the write's version a delete names, or stamps a marker of a
    delete that names none."""
    conn = held(MagicMock())
    conn.execute = AsyncMock(return_value="INSERT 0 1")
    conn.fetchrow = AsyncMock(return_value={"whole": None, "reach": None, "guard": "g", "noted": None})
    store = store_of(_PROJECTIONS)
    async with CallerTransaction(conn):
        await store.delete_prefixes(
            "ve_projections", [{"join_state_code": "PA", "run_id": 7}], conn=conn, epoch=now + 3, source_version=41
        )
        await store.delete_prefixes(
            "ve_projections", [{"join_state_code": "PA", "run_id": 8}], conn=conn, epoch=now + 4
        )
    inserts = [
        call.args
        for call in conn.execute.await_args_list
        if call.args[0].startswith("INSERT INTO threetears_run_markers")
    ]
    assert [args[1:] for args in inserts] == [
        ("ve_projections", now + 3, ["PA"], [7], 41),
        ("ve_projections", now + 4, ["PA"], [8]),
    ]
    assert "source_version" in inserts[0][0] and "source_version" not in inserts[1][0]


# -- every path that writes a marker stamps the write's version it names ---------------------------------------------


def test_a_stamped_reset_marker_binds_the_write_version_after_its_epoch_and_an_unstamped_one_is_as_before() -> None:
    """Flips if an unstamped reset marker's statement changes (an older table holds no version column), or a stamped
    one binds the version anywhere but after the reset's epoch."""
    assert table_reset_marker_sql() == (
        "INSERT INTO threetears_run_markers (table_name, scope, prefix, epoch) VALUES ($1, chr(30), '', $2)"
    )
    assert table_reset_marker_sql(stamped=True) == (
        "INSERT INTO threetears_run_markers (table_name, scope, prefix, epoch, source_version) VALUES "
        "($1, chr(30), '', $2, $3::bigint)"
    )


async def test_a_direct_store_stamps_a_reset_marker_with_the_write_version(now: int) -> None:
    """Flips if a store on a direct connection drops the write's version a reset (the one empty prefix) names, or
    stamps the reset marker of a reset that names none."""
    conn = held(MagicMock())
    conn.execute = AsyncMock(return_value="INSERT 0 1")
    conn.fetchrow = AsyncMock(return_value={"whole": None, "reach": None, "guard": "g", "noted": None})
    store = store_of(_PROJECTIONS)
    async with CallerTransaction(conn):
        assert await store.delete_prefixes("ve_projections", [{}], conn=conn, epoch=now + 3, source_version=41) == 1
    async with CallerTransaction(conn):
        assert await store.delete_prefixes("ve_projections", [{}], conn=conn, epoch=now + 4) == 1
    inserts = [
        call.args
        for call in conn.execute.await_args_list
        if call.args[0].startswith("INSERT INTO threetears_run_markers")
    ]
    assert inserts == [
        (table_reset_marker_sql(stamped=True), "ve_projections", now + 3, 41),
        (table_reset_marker_sql(), "ve_projections", now + 4),
    ]


def _bodies(hub: RecordingHub) -> list[dict[str, Any]]:
    """every ``tx.delete_prefixes`` request body the hub was sent (a run delete's, a load's replace, a reset's)."""
    return [json.loads(data) for subject, data in hub.raw if subject.endswith("tx.delete_prefixes")]


async def test_a_reset_names_the_write_version_it_is_given_and_none_when_given_none(root: Path) -> None:
    """Flips if ``reset_table(source_version=...)`` does not hand the write's version to the store with the reset's
    epoch (its marker would be NULL: a dead write's reset would hide a state's committed rows from every reader), or
    if a caller naming none (an older consumer) sends one."""
    hub = RecordingHub(write_arrow=True)
    collection = collection_of(_STAMPED)
    proxy = hub.proxy()
    store = SqlL3Backend(proxy)
    store.register_schema(_STAMPED.name, _STAMPED)
    collection.l3_pool = store
    async with proxy.acquire() as conn, CallerTransaction(conn) as transaction:
        transaction.note_write_version(17)
        assert await collection.reset_table(conn=conn, source_version=17) == 1
    async with proxy.acquire() as conn, CallerTransaction(conn) as transaction:
        # an older consumer's reset: its transaction takes a write's turn, and names no version to the reset
        transaction.note_write_version(18)
        assert await collection.reset_table(conn=conn) == 1
    stamped, unstamped = _bodies(hub)
    assert stamped["prefixes"] == [{}] and stamped["source_version"] == 17 and stamped["epoch"] is not None
    assert unstamped["prefixes"] == [{}] and "source_version" not in unstamped


async def test_a_load_s_replaced_prefixes_are_stamped_with_the_load_s_write_version(root: Path) -> None:
    """Flips if the run markers of the prefixes a load replaces (``load_files``' delete before its rows) do not carry
    the load's write version (a dead load's replace would hide a state's committed rows from every reader), or if a
    table that takes no run marker (its prefixes deleted outright) is sent one: a plain delete carries no version."""
    hub = RecordingHub(write_arrow=True)
    for schema in (_STAMPED, _PLAIN):
        collection = collection_of(schema)
        collection.l3_pool = hub.proxy()
        await collection.load_files(
            [],
            columns=["office_key", "geo_id", "votes"],
            delta=LoadDelta(rows=[], replaces=[{"office_key": "sn_NC1"}]),
            write_version=17,
        )
    stamped, plain = _bodies(hub)
    assert stamped["prefixes"] == [{"office_key": "sn_NC1"}] and stamped["source_version"] == 17
    assert plain["prefixes"] == [{"office_key": "sn_NC1"}] and "source_version" not in plain and "epoch" not in plain


class _RefusingHub(RecordingHub):
    """:class:`RecordingHub` whose first ``refusals`` requests at ``door`` are refused as the hub's broker refuses one:
    a failed reply with the door's ``code`` and, from a hub that sends it, the database's ``sqlstate``."""

    def __init__(self, door: str, code: str, sqlstate: str | None, refusals: int) -> None:
        super().__init__(write_arrow=True)
        self.door, self.code, self.sqlstate, self.refusals = door, code, sqlstate, refusals

    async def request_raw(self, *, subject: Subject, payload: bytes, timeout: timedelta | None = None) -> bytes:
        answered = await super().request_raw(subject=subject, payload=payload, timeout=timeout)
        if not subject.path.endswith(self.door) or self.refusals == 0:
            return answered
        self.refusals -= 1
        refused = {
            "success": False,
            "error_code": self.code,
            "error_message": "could not serialize access due to concurrent update",
            **({} if self.sqlstate is None else {"sqlstate": self.sqlstate}),
        }
        return json.dumps(refused).encode("utf-8")

    def sent(self, door: str) -> int:
        """the requests sent to ``door``."""
        return sum(subject.endswith(door) for subject, _ in self.raw)


async def _replacing_load(hub: RecordingHub) -> None:
    """a pod's load that replaces one prefix and loads no file: its delete is the only transaction."""
    collection = collection_of(_STAMPED)
    collection.l3_pool = hub.proxy()
    await collection.load_files(
        [],
        columns=["office_key", "geo_id", "votes"],
        delta=LoadDelta(rows=[], replaces=[{"office_key": "sn_NC1"}]),
        write_version=17,
    )


@pytest.mark.parametrize("sqlstate", ["40001", "40P01"])
@pytest.mark.parametrize(
    ("door", "code"),
    [("tx.delete_prefixes", "QUERY_FAILED"), ("tx.commit", "TX_COMMIT_FAILED")],
    ids=["delete", "commit"],
)
async def test_a_pod_s_replaced_prefixes_delete_the_hub_refuses_with_a_conflict_is_run_again_whole(
    root: Path, monkeypatch: pytest.MonkeyPatch, door: str, code: str, sqlstate: str
) -> None:
    """Flips if the delete of the prefixes a pod's load replaces stops at the refusal YugabyteDB asks its client to
    retry (a scope every writer stamps at once), at its delete or its COMMIT, rather than run its transaction again:
    through the broker the refusal is a failed reply naming the SQLSTATE, and was raised as an outage at the first.
    Each run is a transaction of its own, whole."""
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    hub = _RefusingHub(door, code, sqlstate, refusals=2)
    await _replacing_load(hub)
    assert (hub.sent("tx.begin"), hub.sent("tx.delete_prefixes")) == (3, 3)
    assert hub.sent("tx.commit") == (3 if door == "tx.commit" else 1), "one transaction commits"
    assert all(body["prefixes"] == [{"office_key": "sn_NC1"}] for body in _bodies(hub))
    assert all(body["source_version"] == 17 for body in _bodies(hub))


@pytest.mark.parametrize("sqlstate", ["40001", "40P01"])
async def test_a_load_whose_replaced_prefixes_delete_is_refused_every_time_raises_as_any_refused_load(
    root: Path, monkeypatch: pytest.MonkeyPatch, sqlstate: str
) -> None:
    """Flips if a load raises the database's own conflict or deadlock when the step refused is its delete of the
    prefixes it replaces, and ``DataLayerUnavailableError`` when it is a transaction of rows: a caller handles one type,
    whichever step was refused."""
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    hub = _RefusingHub("tx.delete_prefixes", "QUERY_FAILED", sqlstate, refusals=100)
    with pytest.raises(DataLayerUnavailableError, match=f"deleting the prefixes it replaces.*{sqlstate}") as raised:
        await _replacing_load(hub)
    assert isinstance(raised.value.__cause__, asyncpg.PostgresError) and raised.value.__cause__.sqlstate == sqlstate
    assert (hub.sent("tx.begin"), hub.sent("tx.commit")) == (5, 0)


async def test_a_refusal_the_hub_names_no_sqlstate_for_stops_the_load(root: Path) -> None:
    """Flips if a refused request whose reply says nothing of the database's SQLSTATE is run again: it may be an
    outage or a COMMIT in doubt, and only the SQLSTATE says that nothing landed."""
    hub = _RefusingHub("tx.commit", "TX_COMMIT_FAILED", None, refusals=1)
    with pytest.raises(DataLayerUnavailableError, match="TX_COMMIT_FAILED"):
        await _replacing_load(hub)
    assert hub.sent("tx.begin") == 1


#: a table with no row epoch, opting in to delta files: a load's replaced prefixes are deleted, no run marker written
_PLAIN = TableSchema(
    name="plain_results",
    primary_key=("office_key", "geo_id"),
    columns=[
        Column("office_key", STRING_TYPE),
        Column("geo_id", STRING_TYPE),
        Column("votes", INT_TYPE, nullable=True),
    ],
    l1_eviction=TEST_L1_TABLE,
    delta_files=True,
)


class _ResetConnection:
    """the connection an operator's reset runs on: the catalog read answered as given, every statement kept."""

    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer = answer
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        assert "pg_attribute" in query and "source_version" in query, "the catalog read does not ask for the column"
        return [self.answer]

    async def execute(self, query: str, *params: Any) -> None:
        self.executed.append((query, params))


_TARGET = {"table_schema": "s1", "table_name": "lsf_rows", "declared": True, "run_markers": True}


@pytest.mark.parametrize(
    ("answer", "stamped"),
    [({**_TARGET, "stamps": True}, True), ({**_TARGET, "stamps": False}, False), (_TARGET, False)],
    ids=["expanded", "not-expanded", "older-answer"],
)
async def test_an_operator_s_reset_marker_is_stamped_where_the_column_is(answer: dict[str, Any], stamped: bool) -> None:
    """Flips if an operator's reset (a TRUNCATE, a table the hub created or recreated) writes its marker unstamped
    where the run-marker table holds the write-version column (every withheld state would then be doubted), stamps it
    with anything but OPERATOR_RESET_VERSION, or names the column on a table the expand step has not reached."""
    conn = _ResetConnection(answer)
    assert await record_table_reset(conn, "s1.lsf_rows", 12345)
    quoted = '"s1".threetears_run_markers'
    version: tuple[int, ...] = (OPERATOR_RESET_VERSION,) if stamped else ()
    expected = [(table_reset_marker_sql(table=quoted, stamped=stamped), ("lsf_rows", 12345, *version))]
    assert conn.executed == expected
