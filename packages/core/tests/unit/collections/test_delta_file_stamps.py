"""Delta files carry the row epochs of their deletes and clears (the writer's half of "readers keep the row with the
newer row epoch", reports design-delta-save-overlaps-the-copy.md, 2026-12-05; owner rulings of 2026-12-05).

The contract this pins:

- a delete marker of a table whose writer draws each write's epoch carries the epoch of the gone version L3 appended
  for it (the epoch ``mark_gone`` was sent), for every delete route that writes a marker;
- every prefix a file clears carries its clear's row epoch (``threetears.delta.prefix_epochs``): a run delete's and a
  load's replace its run markers', a reset its reset marker's, a copy-only drop its commit's highest row epoch (a
  load's row constant); a run deleted after a reset in one write keeps its own, newer stamp beside the reset's; and
  the file says every marker and clear is stamped (``threetears.delta.stamped``);
- the format stays 4 and a file of either kind reads exactly as before through today's reader: an unstamped file
  answers no stamps, and a stamped file applies as its unstamped twin does;
- a file with any delete or clear unstamped never claims stamps; a file the writer recreated or confirmed from L3
  claims them exactly when its delta names every one (owner's ruling, 2026-12-05);
- the bytes: none a row, about 20 a prefix.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")

import numpy as np  # noqa: E402

from threetears.core.backends.protocol import LoadFile  # noqa: E402
from threetears.core.backends.sql import SqlL3Backend  # noqa: E402
from threetears.core.collections.caller_transaction import CallerTransaction, save_delta_files  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    HeldDeltaRows,
    LoadDelta,
    TableDelta,
    file_prefix_epochs,
    file_prefixes,
    read_delta_file_keys,
    read_delta_key_rows,
    read_delta_table,
    read_volume_file,
    write_delta_file,
)
from threetears.core.ddl.row_epoch import next_epoch  # noqa: E402
from threetears.core.testing.delta_files import read_delta_file  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    INT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
)
from threetears.core.ddl.row_epoch import EPOCH_COLUMN, ROW_STAMPED, row_versions  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402

from packages.core.tests.arrow_door_support import RecordingHub, collection_of  # noqa: E402

#: a versioned table that opts in to delta files, its key naming its scope: every reports delta-file table is so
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

#: the file's column marking a delete marker
_DELETED = "_3tears_deleted"

#: the stamped table's columns as its delta holds them
_TYPES = {"office_key": pa.string(), "geo_id": pa.string(), "votes": pa.int64(), EPOCH_COLUMN: pa.int64()}
_KEY = ("office_key", "geo_id")
#: a stamp of today's clock (``wall_ms << 15``), 17 digits as every real one is: what a stamp costs in the metadata
_AT = 1_796_457_600_000 << 15
#: a reset's stamp, and a run delete's after it in the same transaction (drawn later on the clock, so higher)
_AT_RESET = _AT + 10
_AT_RUN = _AT + 20


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


async def _written(root: Path, step: Any, *, hub: RecordingHub | None = None) -> tuple[Any, list[int]]:
    """run ``step(collection, conn)`` on a transaction that took write 17's turn; the table's delta file and every
    epoch its store's ``mark_gone`` was sent."""
    hub = hub or RecordingHub(write_arrow=True)
    collection = collection_of(_STAMPED)
    proxy = hub.proxy()
    # the store the collection writes through: the proxy wrapped, as the collection wraps a raw transport itself
    store = SqlL3Backend(proxy)
    store.register_schema(_STAMPED.name, _STAMPED)
    collection.l3_pool = store
    sent: list[int] = []
    marking = store.mark_gone

    async def mark_gone(table: str, keys: Any, *, epoch: int, **rest: Any) -> int:
        sent.append(epoch)
        answered: int = await marking(table, keys, epoch=epoch, **rest)
        return answered

    store.mark_gone = mark_gone  # type: ignore[method-assign]
    async with proxy.acquire() as conn, CallerTransaction(conn) as transaction:
        transaction.note_write_version(17)
        await step(collection, conn)
    return read_volume_file(root / transaction.delta_files[_STAMPED.name]), sent


def _marker_epochs(table: Any) -> list[int | None]:
    markers: list[int | None] = table.filter(table.column(_DELETED)).column(EPOCH_COLUMN).to_pylist()
    return markers


async def test_a_key_delete_s_marker_carries_the_epoch_mark_gone_was_sent(root: Path) -> None:
    """Flips if a delete marker of a versioned table's key delete carries no epoch, or another than its gone version's
    in L3 (the stamp the store's ``mark_gone`` appended it at): a reader comparing row epochs would have no stamp to turn
    a late older row away by (design, gap 1)."""

    async def step(collection: Any, conn: Any) -> None:
        await collection.save_rows([{"office_key": "sn_NC1", "geo_id": "00003", "votes": 3}], conn=conn)
        await collection.delete_rows([("sn_NC1", "00001"), ("sn_NC1", "00002")], conn=conn)

    table, sent = await _written(root, step)
    [epoch] = sent
    assert _marker_epochs(table) == [epoch, epoch]
    # the row written before the delete keeps its own, older stamp
    [row] = table.filter(pc.invert(table.column(_DELETED))).to_pylist()
    assert row[EPOCH_COLUMN] < epoch


async def test_an_arrow_delete_s_marker_carries_the_epoch_of_its_appended_gone_markers(root: Path) -> None:
    """Flips if a versioned table's Arrow delete (gone markers appended through the Arrow door) leaves its file's
    markers without the epoch the appended gone markers carry in L3."""
    hub = RecordingHub(write_arrow=True)
    keys = pa.table({"office_key": ["sn_NC1", "sn_NC1"], "geo_id": ["00001", "00002"]})

    async def step(collection: Any, conn: Any) -> None:
        assert await collection.delete_arrow(keys, conn=conn) == 2

    table, _ = await _written(root, step, hub=hub)
    [(_envelope, appended, _size)] = hub.arrow_requests()
    [epoch] = set(appended.column(EPOCH_COLUMN).to_pylist())
    assert _marker_epochs(table) == [epoch, epoch]


async def test_an_arrow_delete_that_falls_back_to_the_key_delete_stamps_its_markers_alike(root: Path) -> None:
    """Flips if the Arrow delete's fallback (a store without the Arrow door: the key delete) writes unstamped markers."""
    keys = pa.table({"office_key": ["sn_NC1"], "geo_id": ["00001"]})

    async def step(collection: Any, conn: Any) -> None:
        assert await collection.delete_arrow(keys, conn=conn) == 1

    table, sent = await _written(root, step, hub=RecordingHub(write_arrow=False))
    [epoch] = sent
    assert _marker_epochs(table) == [epoch]


# -- every clear carries its stamp -----------------------------------------------------------------------------------


def _bodies(hub: RecordingHub, request: str) -> list[dict[str, Any]]:
    """every JSON body the transaction sent as ``request`` (``tx.delete_prefixes``: a run delete's or a reset's)."""
    return [json.loads(data) for subject, data in hub.raw if subject.endswith(request)]


def _stamps(table: Any) -> list[int] | None:
    stamps = file_prefix_epochs(table.schema)
    return None if stamps is None else stamps.to_pylist()


async def test_a_run_delete_s_prefixes_carry_their_run_markers_epoch(root: Path) -> None:
    """Flips if a run delete's cleared prefixes carry no stamp, or another than the epoch its run markers were written
    at in L3 (``ddl/run_markers.py``: a marker hides every row of its prefix below it), or if the file does not say it
    is stamped."""
    hub = RecordingHub(write_arrow=True)

    async def step(collection: Any, conn: Any) -> None:
        await collection.delete_prefixes([{"office_key": "sn_NC1"}, {"office_key": "sn_NC2"}], conn=conn)
        await collection.save_rows([{"office_key": "sn_NC1", "geo_id": "00001", "votes": 1}], conn=conn)

    table, _ = await _written(root, step, hub=hub)
    [body] = _bodies(hub, "tx.delete_prefixes")
    assert file_prefixes(table.schema).num_rows == 2
    assert _stamps(table) == [body["epoch"], body["epoch"]]
    assert file_prefix_epochs(table.schema) is not None
    # the rows appended after the markers are stamped newer, as L3 takes them
    assert table.column(EPOCH_COLUMN).to_pylist()[0] > body["epoch"]


async def test_a_reset_s_clear_carries_its_reset_marker_s_epoch(root: Path) -> None:
    """Flips if a reset's clear (the empty prefix) carries no stamp, or another than its reset marker's in L3."""
    hub = RecordingHub(write_arrow=True)

    async def step(collection: Any, conn: Any) -> None:
        assert await collection.reset_table(conn=conn) == 1
        await collection.save_rows([{"office_key": "sn_NC1", "geo_id": "00001", "votes": 1}], conn=conn)

    table, _ = await _written(root, step, hub=hub)
    [body] = _bodies(hub, "tx.delete_prefixes")
    assert body["prefixes"] == [{}]
    assert _stamps(table) == [body["epoch"]]
    assert file_prefix_epochs(table.schema) is not None


async def test_a_load_s_replaced_prefixes_carry_their_run_markers_epoch(root: Path) -> None:
    """Flips if the prefixes a load replaces (cleared in a transaction of their own before the load) carry no stamp, or
    another than the run markers' epoch L3 holds for them."""
    hub = RecordingHub(write_arrow=True)
    collection = collection_of(_STAMPED)
    proxy = hub.proxy()
    collection.l3_pool = proxy
    handed: list[dict[str, str]] = []
    await collection.load_files(
        [],
        columns=["office_key", "geo_id", "votes"],
        delta=LoadDelta(rows=[], replaces=[{"office_key": "sn_NC1"}]),
        on_commit=lambda files, _generations: handed.append(dict(files)),
        write_version=17,
    )
    [files] = handed
    table = read_volume_file(root / files[_STAMPED.name])
    [body] = _bodies(hub, "tx.delete_prefixes")
    assert _stamps(table) == [body["epoch"]]
    assert file_prefix_epochs(table.schema) is not None


async def test_a_copy_only_drop_is_stamped_with_its_commit_s_highest_row_epoch(root: Path) -> None:
    """Flips if a copy-only drop (no L3 statement) carries no stamp, or another than its commit's highest row epoch
    (``s_max``): the one its commit's record names and its scopes' ``last_epoch`` is raised to, so the next writer's
    clock is past it (owner's ruling of 2026-12-05, correcting the earlier one of that day that drew a stamp above it:
    a reader removes rows at or below the stamp, which covers exactly the commit's own rows)."""
    hub = RecordingHub(write_arrow=True)

    async def step(collection: Any, conn: Any) -> None:
        await collection.save_rows([{"office_key": "sn_NC1", "geo_id": "00001", "votes": 1}], conn=conn)
        CallerTransaction.join(conn, writer="test").record_copy_only_prefixes(collection, [{"office_key": "sn_NC1"}])
        await collection.save_rows([{"office_key": "sn_NC2", "geo_id": "00002", "votes": 2}], conn=conn)

    table, _ = await _written(root, step, hub=hub)
    [stamp] = _stamps(table) or []
    assert stamp == max(table.column(EPOCH_COLUMN).to_pylist())
    [commit] = _bodies(hub, "tx.commit")
    assert stamp == commit["s_max"]
    # the scopes the next writer's begin reads are raised to it, never below: its clock moves past the stamp
    touched = [statement["params"][0] for statement in hub.statements() if "SET last_epoch" in statement["query"]]
    assert touched and all(stamp <= last for last in touched)
    assert file_prefix_epochs(table.schema) is not None


async def test_a_load_s_copy_only_drop_is_stamped_with_the_load_s_row_epoch(root: Path) -> None:
    """Flips if a load's last request's file (its rows, then its copy-only drops) stamps the drops with another than the
    epoch every row of the load carries (its row constant, drawn once before any request is sent: the load's highest
    row epoch; owner's ruling of 2026-12-05, correcting the earlier one of that day that drew a stamp above it)."""
    hub = RecordingHub(write_arrow=True)
    collection = collection_of(_STAMPED)
    collection.l3_pool = hub.proxy()
    before = next_epoch()
    # one row: the test bus answers every load request one row loaded
    given = pa.table({"office_key": ["sn_NC1"], "geo_id": ["00001"], "votes": [1]})
    handed: list[dict[str, str]] = []
    await collection.load_files(
        [LoadFile(url="https://bucket/va.parquet", rows=1)],
        columns=["office_key", "geo_id", "votes"],
        prefixes=[{"office_key": "sn_NC1"}],
        delta=LoadDelta(rows=[given], copy_only_prefixes=[{"office_key": "sn_NC1"}]),
        on_commit=lambda files, _generations: handed.append(dict(files)),
        write_version=17,
    )
    [files] = handed
    table = read_volume_file(root / files[_STAMPED.name])
    [stamp] = _stamps(table) or []
    [rows_epoch] = set(table.column(EPOCH_COLUMN).to_pylist())
    assert rows_epoch > before
    assert stamp == rows_epoch
    assert file_prefix_epochs(table.schema) is not None


async def test_a_copy_only_drop_saved_with_no_row_epoch_named_leaves_the_file_unstamped(root: Path) -> None:
    """Flips if a file whose copy-only drop has no commit row epoch to take (``s_max`` not named) claims stamps, or
    draws one of its own: no drawn stamp is one every later writer is known to stay above, so the file claims none and a
    reader orders its clears by the file, as for every file before stamps (owner's ruling of 2026-12-05)."""
    delta = TableDelta(name="results", types=_TYPES, key=_KEY, stamps=True)
    delta.rows([{"office_key": "sn_NC1", "geo_id": "00001", "votes": 1, EPOCH_COLUMN: _AT + 1}], list(_TYPES))
    delta.copy_clears([{"office_key": "sn_NC1"}])
    files = await save_delta_files({"results": delta}, version=None)
    table = read_volume_file(root / files["results"])
    assert file_prefix_epochs(table.schema) is None
    assert file_prefix_epochs(table.schema) is None


# -- every clear is within its commit's bracket ----------------------------------------------------------------------


def _commit_s_max(hub: RecordingHub) -> int:
    """the highest row epoch the one transaction's commit named (``tx.commit``'s ``s_max``): the ``s_max`` every epoch
    record of the commit carries."""
    [commit] = _bodies(hub, "tx.commit")
    s_max = commit.get("s_max")
    assert isinstance(s_max, int), commit
    return s_max


async def _run_delete_alone(collection: Any, conn: Any) -> None:
    """a run delete of two prefixes and nothing else (rows of the table go after it, never before): its markers' epoch
    is the only one the transaction draws."""
    await collection.delete_prefixes([{"office_key": "sn_NC1"}, {"office_key": "sn_NC3"}], conn=conn)


async def _run_delete_then_rows(collection: Any, conn: Any) -> None:
    """a run delete, then rows appended after its markers."""
    await collection.delete_prefixes([{"office_key": "sn_NC1"}], conn=conn)
    await collection.save_rows([{"office_key": "sn_NC1", "geo_id": "00001", "votes": 1}], conn=conn)


async def _reset_alone(collection: Any, conn: Any) -> None:
    """a reset and nothing else: its marker's epoch is the only one the transaction draws."""
    assert await collection.reset_table(conn=conn) == 1


async def _copy_only_beside_rows(collection: Any, conn: Any) -> None:
    """rows, a copy-only drop, more rows: the drop sends no statement and draws nothing."""
    await collection.save_rows([{"office_key": "sn_NC1", "geo_id": "00001", "votes": 1}], conn=conn)
    CallerTransaction.join(conn, writer="test").record_copy_only_prefixes(collection, [{"office_key": "sn_NC1"}])
    await collection.save_rows([{"office_key": "sn_NC2", "geo_id": "00002", "votes": 2}], conn=conn)


async def _reset_run_and_rows(collection: Any, conn: Any) -> None:
    """a reset, a run delete and rows in one transaction: two clears, each its own marker's epoch."""
    await collection.reset_table(conn=conn)
    await collection.delete_prefixes([{"office_key": "sn_NC1"}], conn=conn)
    await collection.save_rows([{"office_key": "sn_NC2", "geo_id": "00001", "votes": 1}], conn=conn)


@pytest.mark.parametrize(
    "step",
    [_run_delete_alone, _run_delete_then_rows, _reset_alone, _copy_only_beside_rows, _reset_run_and_rows],
    ids=["run_delete_alone", "run_delete_then_rows", "reset_alone", "copy_only_drop", "reset_run_and_rows"],
)
async def test_every_clear_a_transaction_files_is_at_or_below_the_s_max_its_commit_names(root: Path, step: Any) -> None:
    """Flips if a clear a caller's transaction files (a run delete's, a reset's, a copy-only drop's) carries a stamp
    above the ``s_max`` its commit names, or the commit names none: the fast path's range rule (``copy_key_work
    .as_is_routed_of``) takes a record's ``s_max`` as at or above every stamp of its commit's file, its clears' among
    them, so a clear above it would let a later file whose rows sit between the two go as it is, past a newer clear.

    Why each holds (2026-12-05): a run delete's and a reset's marker epoch is drawn through the transaction
    (``SchemaBackedCollection._epoch_stamp`` -> ``CallerTransaction.row_epoch``), which raises its ``s_max`` to it, and
    the process clock only rises; a copy-only drop draws nothing and takes ``s_max`` itself (``save_delta_files``)."""
    hub = RecordingHub(write_arrow=True)
    table, _ = await _written(root, step, hub=hub)
    stamps = _stamps(table)
    assert stamps, "the file names no stamped clear"
    s_max = _commit_s_max(hub)
    assert max(stamps) <= s_max, (stamps, s_max)
    # the last epoch the transaction drew is its s_max: a clear drawn last is exactly it
    if step in (_run_delete_alone, _reset_alone):
        assert max(stamps) == s_max


async def test_a_load_s_replaced_prefixes_are_at_or_below_their_transaction_s_s_max(root: Path) -> None:
    """Flips if the prefixes a load replaces (cleared in a transaction of their own before the load's requests) carry a
    stamp above the ``s_max`` that transaction's commit names, or it names none: the record of the replace's commit
    names its file, and the range rule reads that ``s_max`` as covering its clears."""
    hub = RecordingHub(write_arrow=True)
    collection = collection_of(_STAMPED)
    collection.l3_pool = hub.proxy()
    handed: list[dict[str, str]] = []
    await collection.load_files(
        [],
        columns=["office_key", "geo_id", "votes"],
        delta=LoadDelta(rows=[], replaces=[{"office_key": "sn_NC1"}, {"office_key": "sn_NC2"}]),
        on_commit=lambda files, _generations: handed.append(dict(files)),
        write_version=17,
    )
    [files] = handed
    stamps = _stamps(read_volume_file(root / files[_STAMPED.name]))
    assert stamps
    assert max(stamps) <= _commit_s_max(hub)


# -- a clear inside another of one delta -----------------------------------------------------------------------------


def _reset_then_run(*, stamps: bool, run_epoch: int = _AT_RUN, row: bool = True) -> TableDelta:
    """a delta of a reset at ``_AT_RESET``, then a run delete of ``run000`` at ``run_epoch``, then (``row``) a row: what
    a transaction resetting a table and then deleting a run of it records."""
    delta = TableDelta(name="results", types=_TYPES, key=_KEY, stamps=stamps)
    delta.clears_table(epoch=_AT_RESET if stamps else None)
    delta.clears([{"office_key": "run000"}], epoch=run_epoch if stamps else None)
    if row:
        delta.rows([{"office_key": "sn_NC1", "geo_id": "00000", "votes": 0, EPOCH_COLUMN: _AT + 200}], list(_TYPES))
    return delta


def test_a_run_delete_after_a_reset_keeps_its_newer_stamp_for_its_prefix(tmp_path: Path) -> None:
    """Flips if a run delete after a reset in one delta loses its own, newer stamp into the reset's (the whole table's
    clear absorbing the prefix): a late row under the run stamped between the two would not be turned away by a reader
    comparing row epochs. The file names the reset's stamp for the whole table and the run's for its prefix."""
    table = read_volume_file(tmp_path / write_delta_file(tmp_path, _reset_then_run(stamps=True), "w"))
    assert file_prefixes(table.schema).column("office_key").to_pylist() == [None, "run000"]
    assert _stamps(table) == [_AT_RESET, _AT_RUN]
    assert file_prefix_epochs(table.schema) is not None


def test_a_prefix_cleared_after_a_reset_at_or_below_its_stamp_or_unstamped_is_absorbed_as_before(
    tmp_path: Path,
) -> None:
    """Flips if a prefix cleared after a reset is kept apart when it says nothing the reset's stamp does not (its stamp
    at or below the reset's), or when the writer does not stamp (a recreated or confirmed file, an unversioned table):
    those files are the one empty prefix, byte for byte as before."""
    for write, delta in (
        ("equal", _reset_then_run(stamps=True, run_epoch=_AT_RESET)),
        ("older", _reset_then_run(stamps=True, run_epoch=_AT_RESET - 1)),
        ("unstamped", _reset_then_run(stamps=False)),
    ):
        table = read_volume_file(tmp_path / write_delta_file(tmp_path, delta, write))
        assert file_prefixes(table.schema).num_rows == 1, write
        if delta.stamps:
            assert _stamps(table) == [_AT_RESET], write


def test_a_reset_file_keeping_a_newer_run_apart_reads_and_applies_through_today_s_reader_as_its_twin(
    tmp_path: Path,
) -> None:
    """Flips if a file of a reset then a newer run delete, the run kept apart with its stamp, reads or applies other than
    its unstamped twin (the run absorbed into the one empty prefix) through the readers built before the stamps: its
    rows and keys, that it clears the whole table, and the held rows a copy's apply leaves. The one difference today's
    reader sees is the run's prefix beside the empty one, which it clears inside the whole table's clear: nothing."""
    paths = {
        "stamped": tmp_path / write_delta_file(tmp_path, _reset_then_run(stamps=True), "stamped"),
        "plain": tmp_path / write_delta_file(tmp_path, _reset_then_run(stamps=False), "plain"),
    }
    read = {name: read_delta_file(path) for name, path in paths.items()}
    assert [c.row for c in read["stamped"].changes] == [c.row for c in read["plain"].changes]
    assert read["plain"].prefixes == ({},)
    assert read["stamped"].prefixes == ({}, {"office_key": "run000"})
    tables = {name: read_delta_table(path) for name, path in paths.items()}
    assert all(read_delta_key_rows(path, state_column=None).clears_table for path in paths.values())
    # a copy is told the reach's prefixes, and one empty prefix among them empties it (copy_follower._clear_heard)
    reach = {name: read_delta_file_keys(path) for name, path in paths.items()}
    assert reach["stamped"].prefixes == ({}, {"office_key": "run000"}) and reach["plain"].prefixes == ({},)
    assert replace(reach["stamped"], prefixes=()) == replace(reach["plain"], prefixes=())
    keys = [("run000", "00001"), ("sn_NC1", "00000"), ("sn_NC2", "00005")]
    held_rows = pa.table(
        {
            "office_key": [key[0] for key in keys],
            "geo_id": [key[1] for key in keys],
            "votes": [7, 7, 7],
            EPOCH_COLUMN: [1, 1, 1],
        }
    )
    after = {}
    for name, table in tables.items():
        held = HeldDeltaRows(_KEY, keys, _TYPES)
        held.hold(held_rows)
        missing = held.apply(table, np.arange(len(keys), dtype=np.int64))
        rows, at = held.rows()
        after[name] = (sorted(missing.tolist()), sorted(zip(at.tolist(), rows.to_pylist(), strict=True)))
    assert after["stamped"] == after["plain"]
    # the whole table cleared, the file's own row alone left
    assert after["plain"][1] == [(1, {"office_key": "sn_NC1", "geo_id": "00000", "votes": 0, EPOCH_COLUMN: _AT + 200})]


async def test_a_run_delete_after_a_reset_in_one_transaction_files_both_stamps(root: Path) -> None:
    """Flips if a transaction that resets a versioned table and then deletes a run of it writes a file naming only the
    reset's stamp: each clear's stamp is its marker's in L3, the reset's and the run's."""
    hub = RecordingHub(write_arrow=True)

    async def step(collection: Any, conn: Any) -> None:
        await collection.reset_table(conn=conn)
        await collection.delete_prefixes([{"office_key": "sn_NC1"}], conn=conn)
        await collection.save_rows([{"office_key": "sn_NC2", "geo_id": "00001", "votes": 1}], conn=conn)

    table, _ = await _written(root, step, hub=hub)
    reset, run = _bodies(hub, "tx.delete_prefixes")
    assert reset["prefixes"] == [{}] and reset["epoch"] < run["epoch"]
    assert file_prefixes(table.schema).column("office_key").to_pylist() == [None, "sn_NC1"]
    assert _stamps(table) == [reset["epoch"], run["epoch"]]
    assert file_prefix_epochs(table.schema) is not None


def test_a_reset_after_a_reset_and_a_run_delete_keeps_the_newest_reset_alone(tmp_path: Path) -> None:
    """Flips if a second reset of one delta, after a run delete kept apart from the first, is refused or leaves the
    run's prefix or an older stamp beside it: the newest reset hides every row below it, the run's among them."""
    # no row yet: a reset clears before any row of its transaction
    delta = _reset_then_run(stamps=True, row=False)
    delta.clears_table(epoch=_AT_RUN + 1)
    table = read_volume_file(tmp_path / write_delta_file(tmp_path, delta, "w"))
    assert file_prefixes(table.schema).num_rows == 1
    assert _stamps(table) == [_AT_RUN + 1]


async def test_a_reset_after_a_run_delete_in_one_transaction_is_refused_before_its_marker_is_sent(root: Path) -> None:
    """Flips if a reset after a run delete of the same table in one transaction is taken, or refused only after its
    reset marker was sent: the delta refuses a whole-table clear after other clears (``TableDelta.clears_table``), so no
    file ever names the run's stamp for the whole table; the reset is refused before its statement."""
    hub = RecordingHub(write_arrow=True)

    async def step(collection: Any, conn: Any) -> None:
        await collection.delete_prefixes([{"office_key": "sn_NC1"}], conn=conn)
        await collection.reset_table(conn=conn)

    with pytest.raises(ValueError, match="cleared whole after other writes"):
        await _written(root, step, hub=hub)
    [run] = _bodies(hub, "tx.delete_prefixes")
    assert run["prefixes"] == [{"office_key": "sn_NC1"}]


def test_nested_prefixes_cleared_in_one_delta_each_keep_their_own_stamp(tmp_path: Path) -> None:
    """Flips if two clears of nested prefixes in one delta (a wider after a narrower, a narrower after a wider) lose
    either stamp: each is its own entry with its own, a reader taking the newest clear over a row's key."""
    narrow, wide = {"office_key": "run000", "geo_id": "00001"}, {"office_key": "run000"}
    for write, first, second in (("wider_after", narrow, wide), ("narrower_after", wide, narrow)):
        delta = TableDelta(name="results", types=_TYPES, key=_KEY, stamps=True)
        delta.clears([first], epoch=_AT + 1)
        delta.clears([second], epoch=_AT + 2)
        table = read_volume_file(tmp_path / write_delta_file(tmp_path, delta, write))
        assert file_prefixes(table.schema).column("geo_id").to_pylist() == [first.get("geo_id"), second.get("geo_id")]
        assert _stamps(table) == [_AT + 1, _AT + 2], write
        assert file_prefix_epochs(table.schema) is not None, write


# -- what claims no stamps -------------------------------------------------------------------------------------------


def _delta(*, stamps: bool, epochs: bool, markers: int = 2, prefixes: int = 1) -> TableDelta:
    """a delta of a run delete, its rows and some key deletes: every delete and clear named its epoch (``epochs``) or
    none; the writer stamps (``stamps``) or not (a recreated or confirmed file's)."""
    delta = TableDelta(name="results", types=_TYPES, key=_KEY, stamps=stamps)
    for at in range(prefixes):
        delta.clears([{"office_key": f"run{at:03d}"}], epoch=_AT + 100 + at if epochs else None)
    delta.rows(
        [{"office_key": "sn_NC1", "geo_id": f"{n:05d}", "votes": n, EPOCH_COLUMN: _AT + 200 + n} for n in range(3)],
        list(_TYPES),
    )
    delta.deletes([("sn_NC1", f"{n:05d}") for n in range(10, 10 + markers)], epoch=_AT + 300 if epochs else None)
    return delta


def test_a_file_whose_writer_does_not_stamp_or_left_one_delete_or_clear_unstamped_claims_no_stamps(
    tmp_path: Path,
) -> None:
    """Flips if a file claims stamps it cannot vouch for: one of a writer that does not stamp (a delta built without
    ``stamps``), or one with any clear or delete whose epoch was not named; or if a file the writer confirmed or
    recreated from L3 whose delta names every stamp claims none (owner's ruling, 2026-12-05)."""
    cases = {
        "unstamping": _delta(stamps=False, epochs=True),
        "unnamed": _delta(stamps=True, epochs=False),
    }
    mixed = _delta(stamps=True, epochs=True)
    mixed.deletes([("sn_NC1", "00099")])
    cases["one_delete_unnamed"] = mixed
    for write, delta in cases.items():
        table = read_volume_file(tmp_path / write_delta_file(tmp_path, delta, write))
        assert file_prefix_epochs(table.schema) is None, write
        assert file_prefix_epochs(table.schema) is None, write
    stamped = _delta(stamps=True, epochs=True)
    for write, how in (("confirmed", {"confirmed": True}), ("recreated", {"recreated_at": datetime.now(UTC)})):
        table = read_volume_file(tmp_path / write_delta_file(tmp_path, stamped, write, **how))
        # owner's ruling 2026-12-05, "files rebuilt from L3 are written with their stamps": a rebuilt file whose delta
        # knows every stamp is stamped as the original is (the rebuild gives a stamp only where it reads one exactly,
        # test_delta_recreate_stamps); it used to claim none whatever its delta held
        assert file_prefix_epochs(table.schema) is not None, write
        assert _stamps(table) == [_AT + 100], write
    table = read_volume_file(tmp_path / write_delta_file(tmp_path, stamped, "original"))
    assert file_prefix_epochs(table.schema) is not None
    assert _stamps(table) == [_AT + 100]


def test_a_stamped_file_reads_and_applies_through_today_s_reader_as_its_unstamped_twin(tmp_path: Path) -> None:
    """Flips if a stamped file reads or applies other than its unstamped twin through the readers built before the
    stamps (format 4, every metadata key read by name): its rows, markers, prefixes and keys, and the held rows a copy's
    apply leaves (``HeldDeltaRows``), or if a file the format version moved."""
    stamped, plain = _delta(stamps=True, epochs=True), _delta(stamps=False, epochs=False)
    paths = {
        "stamped": tmp_path / write_delta_file(tmp_path, stamped, "stamped"),
        "plain": tmp_path / write_delta_file(tmp_path, plain, "plain"),
    }
    read = {name: read_delta_file(path) for name, path in paths.items()}
    # the one difference a reader of rows sees: the markers' epoch, which no applier reads off a marker
    unstamped = [
        {**change.row, EPOCH_COLUMN: None} if change.deleted else change.row for change in read["stamped"].changes
    ]
    assert unstamped == [change.row for change in read["plain"].changes]
    assert [c.deleted for c in read["stamped"].changes] == [c.deleted for c in read["plain"].changes]
    assert read["stamped"].prefixes == read["plain"].prefixes == ({"office_key": "run000"},)
    tables = {name: read_delta_table(path) for name, path in paths.items()}
    assert file_prefixes(tables["stamped"].rows.schema).equals(file_prefixes(tables["plain"].rows.schema))
    assert read_delta_file_keys(paths["stamped"]) == read_delta_file_keys(paths["plain"])
    metadata = {name: dict(table.rows.schema.metadata) for name, table in tables.items()}
    assert metadata["stamped"][b"threetears.delta.format"] == metadata["plain"][b"threetears.delta.format"] == b"4"
    added = set(metadata["stamped"]) - set(metadata["plain"])
    assert added == {b"threetears.delta.prefix_epochs", b"threetears.delta.stamped"}
    # a copy's apply: held keys under the cleared run and among the deleted, held keys left alone, the file's own rows
    keys = [("run000", "00001"), ("sn_NC1", "00010"), ("sn_NC1", "00000"), ("sn_NC2", "00005")]
    held_rows = pa.table(
        {
            "office_key": [key[0] for key in keys],
            "geo_id": [key[1] for key in keys],
            "votes": [7, 7, 7, 7],
            EPOCH_COLUMN: [1, 1, 1, 1],
        }
    )
    after = {}
    for name, table in tables.items():
        held = HeldDeltaRows(_KEY, keys, _TYPES)
        held.hold(held_rows)
        missing = held.apply(table, np.arange(len(keys), dtype=np.int64))
        rows, at = held.rows()
        after[name] = (sorted(missing.tolist()), sorted(zip(at.tolist(), rows.to_pylist(), strict=True)))
    assert after["stamped"] == after["plain"]
    assert after["plain"][1] == [
        (2, {"office_key": "sn_NC1", "geo_id": "00000", "votes": 0, EPOCH_COLUMN: _AT + 200}),
        (3, {"office_key": "sn_NC2", "geo_id": "00005", "votes": 7, EPOCH_COLUMN: 1}),
    ]


def test_an_old_file_answers_no_stamps_and_reads_as_before(tmp_path: Path) -> None:
    """Flips if a file with no stamps (every file written before them) is answered stamps, or reads otherwise."""
    table = read_volume_file(tmp_path / write_delta_file(tmp_path, _delta(stamps=False, epochs=False), "old"))
    assert file_prefix_epochs(table.schema) is None
    assert file_prefix_epochs(table.schema) is None
    assert b"threetears.delta.prefix_epochs" not in table.schema.metadata
    assert file_prefixes(table.schema).num_rows == 1


def _added(tmp_path: Path, markers: int, prefixes: int) -> int:
    """the bytes a file of ``markers`` delete markers and ``prefixes`` clears grows by when stamped, against its twin."""
    sizes = []
    for stamps in (True, False):
        delta = _delta(stamps=stamps, epochs=stamps, markers=markers, prefixes=prefixes)
        write = f"{'s' if stamps else 'p'}{markers}x{prefixes}"
        sizes.append((tmp_path / write_delta_file(tmp_path, delta, write)).stat().st_size)
    return sizes[0] - sizes[1]


def test_the_stamps_cost_no_byte_a_row_under_forty_a_prefix_and_a_few_hundred_a_file(tmp_path: Path) -> None:
    """Flips if the stamps grow a file by any byte a delete marker, by 40 bytes or more a cleared prefix, or by 300 or
    more a file. Measured (2026-12-05, macOS arm64, pyarrow as locked): no byte a marker (the epoch lands in the int64
    buffer every marker already held null; with no null left its validity bitmap goes, 250 bytes fewer for 2,000), 38
    bytes a prefix (a 17-digit stamp and its comma, written twice: an Arrow IPC file holds its schema's metadata in its
    schema message and again in its footer), 226 a file (the two keys' names and the flag, twice; 264 with one prefix). The design
    estimated 20-30 a prefix; the second copy is what it left out."""
    one = _added(tmp_path, 2, 1)
    assert 0 < one < 300
    # rows: 2,000 markers more cost nothing more
    assert _added(tmp_path, 2000, 1) <= one
    per_prefix = (_added(tmp_path, 2, 41) - one) / 40
    assert per_prefix < 40, per_prefix


# -- a table whose epoch the database picks writes no delta file ------------------------------------------------------


def test_a_stamped_in_place_table_opting_in_to_delta_files_is_refused_where_it_is_declared() -> None:
    """Flips if a ``ROW_STAMPED`` table may opt in to delta files: its row's epoch is picked by the database at the
    write (``GREATEST(epoch + 1, <stamp>)``), so a file written before the commit would carry another epoch than L3 ends
    with, and a reader comparing row epochs would keep the wrong row (owner's ruling, 2026-12-05). Refused at the
    declaration, saying why and what to declare instead; the same table without delta files, and a versioned table
    with them, declare as before."""

    def runs(row_epoch: Any, *, delta_files: bool) -> TableSchema:
        return TableSchema(
            name="stamped_runs",
            primary_key=("state", "run_id"),
            columns=[
                Column("state", STRING_TYPE),
                Column("run_id", STRING_TYPE),
                Column("rows", INT_TYPE, nullable=True),
            ],
            row_epoch=row_epoch,
            l1_eviction=TEST_L1_TABLE,
            delta_files=delta_files,
        )

    with pytest.raises(ValueError, match="ROW_STAMPED") as refused:
        runs(ROW_STAMPED, delta_files=True)
    said = str(refused.value)
    assert "database" in said and "row_versions" in said
    runs(ROW_STAMPED, delta_files=False)
    runs(row_versions("state"), delta_files=True)
