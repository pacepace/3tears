"""Delta files carry the row epochs of their deletes and clears (the writer's half of "readers keep the row with the
newer row epoch", reports design-delta-save-overlaps-the-copy.md, 2026-12-05; owner rulings of 2026-12-05).

The contract this pins:

- a delete marker of a table whose writer draws each write's epoch carries the epoch of the gone version L3 appended
  for it (the epoch ``mark_gone`` was sent), for every delete route that writes a marker;
- every prefix a file clears carries its clear's row epoch (``threetears.delta.prefix_epochs``): a run delete's and a
  load's replace its run markers', a reset its reset marker's, a copy-only drop its commit's highest row epoch (a
  load's row constant); and the file says every marker and clear is stamped (``threetears.delta.stamped``);
- the format stays 4 and a file of either kind reads exactly as before through today's reader: an unstamped file
  answers no stamps, and a stamped file applies as its unstamped twin does;
- a file the writer recreated or confirmed from L3, or one with any delete or clear unstamped, never claims stamps;
- the bytes: none a row, about 20 a prefix.
"""

from __future__ import annotations

import json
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
    file_stamped,
    read_delta_file_keys,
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

from packages.core.tests.unit.collections.test_save_arrow import _collection, _Hub  # noqa: E402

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


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


async def _written(root: Path, step: Any, *, hub: _Hub | None = None) -> tuple[Any, list[int]]:
    """run ``step(collection, conn)`` on a transaction that took write 17's turn; the table's delta file and every
    epoch its store's ``mark_gone`` was sent."""
    hub = hub or _Hub(write_arrow=True)
    collection = _collection(_STAMPED)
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
    hub = _Hub(write_arrow=True)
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

    table, sent = await _written(root, step, hub=_Hub(write_arrow=False))
    [epoch] = sent
    assert _marker_epochs(table) == [epoch]


# -- every clear carries its stamp -----------------------------------------------------------------------------------


def _bodies(hub: _Hub, request: str) -> list[dict[str, Any]]:
    """every JSON body the transaction sent as ``request`` (``tx.delete_prefixes``: a run delete's or a reset's)."""
    return [json.loads(data) for subject, data in hub.raw if subject.endswith(request)]


def _stamps(table: Any) -> list[int] | None:
    stamps = file_prefix_epochs(table.schema)
    return None if stamps is None else stamps.to_pylist()


async def test_a_run_delete_s_prefixes_carry_their_run_markers_epoch(root: Path) -> None:
    """Flips if a run delete's cleared prefixes carry no stamp, or another than the epoch its run markers were written
    at in L3 (``ddl/run_markers.py``: a marker hides every row of its prefix below it), or if the file does not say it
    is stamped."""
    hub = _Hub(write_arrow=True)

    async def step(collection: Any, conn: Any) -> None:
        await collection.delete_prefixes([{"office_key": "sn_NC1"}, {"office_key": "sn_NC2"}], conn=conn)
        await collection.save_rows([{"office_key": "sn_NC1", "geo_id": "00001", "votes": 1}], conn=conn)

    table, _ = await _written(root, step, hub=hub)
    [body] = _bodies(hub, "tx.delete_prefixes")
    assert file_prefixes(table.schema).num_rows == 2
    assert _stamps(table) == [body["epoch"], body["epoch"]]
    assert file_stamped(table.schema.metadata)
    # the rows appended after the markers are stamped newer, as L3 takes them
    assert table.column(EPOCH_COLUMN).to_pylist()[0] > body["epoch"]


async def test_a_reset_s_clear_carries_its_reset_marker_s_epoch(root: Path) -> None:
    """Flips if a reset's clear (the empty prefix) carries no stamp, or another than its reset marker's in L3."""
    hub = _Hub(write_arrow=True)

    async def step(collection: Any, conn: Any) -> None:
        assert await collection.reset_table(conn=conn) == 1
        await collection.save_rows([{"office_key": "sn_NC1", "geo_id": "00001", "votes": 1}], conn=conn)

    table, _ = await _written(root, step, hub=hub)
    [body] = _bodies(hub, "tx.delete_prefixes")
    assert body["prefixes"] == [{}]
    assert _stamps(table) == [body["epoch"]]
    assert file_stamped(table.schema.metadata)


async def test_a_load_s_replaced_prefixes_carry_their_run_markers_epoch(root: Path) -> None:
    """Flips if the prefixes a load replaces (cleared in a transaction of their own before the load) carry no stamp, or
    another than the run markers' epoch L3 holds for them."""
    hub = _Hub(write_arrow=True)
    collection = _collection(_STAMPED)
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
    assert file_stamped(table.schema.metadata)


async def test_a_copy_only_drop_is_stamped_with_its_commit_s_highest_row_epoch(root: Path) -> None:
    """Flips if a copy-only drop (no L3 statement) carries no stamp, or another than its commit's highest row epoch
    (``s_max``): the one its commit's record names and its scopes' ``last_epoch`` is raised to, so the next writer's
    clock is past it (owner's ruling of 2026-12-05, correcting the earlier one of that day that drew a stamp above it:
    a reader removes rows at or below the stamp, which covers exactly the commit's own rows)."""
    hub = _Hub(write_arrow=True)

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
    assert file_stamped(table.schema.metadata)


async def test_a_load_s_copy_only_drop_is_stamped_with_the_load_s_row_epoch(root: Path) -> None:
    """Flips if a load's last request's file (its rows, then its copy-only drops) stamps the drops with another than the
    epoch every row of the load carries (its row constant, drawn once before any request is sent: the load's highest
    row epoch; owner's ruling of 2026-12-05, correcting the earlier one of that day that drew a stamp above it)."""
    hub = _Hub(write_arrow=True)
    collection = _collection(_STAMPED)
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
    assert file_stamped(table.schema.metadata)


async def test_a_copy_only_drop_saved_with_no_row_epoch_named_leaves_the_file_unstamped(root: Path) -> None:
    """Flips if a file whose copy-only drop has no commit row epoch to take (``s_max`` not named) claims stamps, or
    draws one of its own: no drawn stamp is one every later writer is known to stay above, so the file claims none and a
    reader orders its clears by the file, as for every file before stamps (owner's ruling of 2026-12-05)."""
    delta = TableDelta(name="results", types=_TYPES, key=_KEY, stamps=True)
    delta.rows([{"office_key": "sn_NC1", "geo_id": "00001", "votes": 1, EPOCH_COLUMN: _AT + 1}], list(_TYPES))
    delta.copy_clears([{"office_key": "sn_NC1"}])
    files = await save_delta_files({"results": delta}, version=None)
    table = read_volume_file(root / files["results"])
    assert not file_stamped(table.schema.metadata)
    assert file_prefix_epochs(table.schema) is None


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
    """Flips if a file claims stamps it cannot vouch for: one of a writer that does not stamp (a recreated or
    confirmed file's delta, built without ``stamps``), one with any clear or delete whose epoch was not named, or one
    the writer confirmed or recreated from L3, whatever its delta holds."""
    cases = {
        "unstamping": _delta(stamps=False, epochs=True),
        "unnamed": _delta(stamps=True, epochs=False),
    }
    mixed = _delta(stamps=True, epochs=True)
    mixed.deletes([("sn_NC1", "00099")])
    cases["one_delete_unnamed"] = mixed
    for write, delta in cases.items():
        table = read_volume_file(tmp_path / write_delta_file(tmp_path, delta, write))
        assert not file_stamped(table.schema.metadata), write
        assert file_prefix_epochs(table.schema) is None, write
    stamped = _delta(stamps=True, epochs=True)
    for write, how in (("confirmed", {"confirmed": True}), ("recreated", {"recreated_at": datetime.now(UTC)})):
        table = read_volume_file(tmp_path / write_delta_file(tmp_path, stamped, write, **how))
        assert not file_stamped(table.schema.metadata), write
    table = read_volume_file(tmp_path / write_delta_file(tmp_path, stamped, "original"))
    assert file_stamped(table.schema.metadata)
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
    assert not file_stamped(table.schema.metadata)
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
