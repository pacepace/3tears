"""Delta files carry the row epochs of their deletes and clears (the writer's half of "readers keep the row with the
newer row epoch", reports design-delta-save-overlaps-the-copy.md, 2026-12-05; owner rulings of 2026-12-05).

The contract this pins:

- a delete marker of a table whose writer draws each write's epoch carries the epoch of the gone version L3 appended
  for it (the epoch ``mark_gone`` was sent), for every delete route that writes a marker;
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")

from threetears.core.collections.caller_transaction import CallerTransaction  # noqa: E402
from threetears.core.collections.delta_files import read_volume_file  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    INT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
)
from threetears.core.ddl.row_epoch import EPOCH_COLUMN, row_versions  # noqa: E402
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
    collection.l3_pool = proxy
    sent: list[int] = []
    # the store the collection writes through: the proxy wrapped once, the wrapper kept (_durable_store)
    store = collection._durable_store()
    marking = store.mark_gone

    async def mark_gone(table: str, keys: Any, *, epoch: int, **rest: Any) -> int:
        sent.append(epoch)
        answered: int = await marking(table, keys, epoch=epoch, **rest)
        return answered

    store.mark_gone = mark_gone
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
