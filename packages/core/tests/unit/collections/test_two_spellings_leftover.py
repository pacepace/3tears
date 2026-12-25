"""A copy an older pod held in two spellings of one instant, loaded whole by a pod that holds one: one row a key, the
newest by the row epoch.

An older pod kept a ``timestamptz`` key's naive text (a warehouse export's row) as its wall clock
(``2026-11-03T23:59:00.000000``) and the rail's text of the same instant in UTC (``...000000+00:00``): two rows, a
live row and the tombstone written over it among them, and its checkpoint holds both. A start loads a checkpoint as a
whole change of rows pages (``copy_checkpoint.CopyCheckpoints.stage``: a ``stage_rows`` a part), so both rows reach
``shared_copy._settled`` and are spelled as one key there. Where each sits in the parts (key order, maybe two parts)
says nothing of which was written last: the row epoch chooses (``shared_copy._newest_first``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from threetears.core.collections.shared_copy import COPY_STAMP_COLUMN, ROWS, ChangePage, SharedCopyBackend  # noqa: E402
from threetears.core.shared_arrow import SharedArrowStore, read_version  # noqa: E402

_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("source_timestamp", pa.string()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
        pa.field("is_deleted", pa.bool_()),
        pa.field(COPY_STAMP_COLUMN, pa.int64()),
    ]
)
_KEY = ("state", "source_timestamp", "candidate_id")
#: the older pod's two stored texts of 2026-11-03 23:59 UTC
_OLD_NAIVE = "2026-11-03T23:59:00.000000"
_OLD_ZONED = "2026-11-03T23:59:00.000000+00:00"
#: a table cut a part a state (a whole change settles a scope at a time), and one held as one part
_RULES = {"split": PartRule("snaps", _KEY, scope_column="state"), "one": PartRule("snaps", _KEY)}


def _row(at: str, votes: int, deleted: bool, epoch: int | None) -> Any:
    return pa.table(
        {
            "state": ["VA"],
            "source_timestamp": [at],
            "candidate_id": pa.array([1], pa.int64()),
            "votes": pa.array([votes], pa.int64()),
            "is_deleted": [deleted],
            COPY_STAMP_COLUMN: pa.array([epoch], pa.int64()),
        },
        schema=_SCHEMA,
    )


def _held(store: SharedArrowStore) -> list[dict[str, Any]]:
    current = store.current
    assert current is not None
    with read_version(store.root, current.name) as mapped:
        rows = mapped.tables.get("snaps", _SCHEMA.empty_table())
        held: list[dict[str, Any]] = pa.table(
            {name: rows[name].combine_chunks() for name in _SCHEMA.names}, schema=_SCHEMA
        ).to_pylist()
        return held


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=1 << 28)


@pytest.fixture(params=sorted(_RULES))
async def backend(request: pytest.FixtureRequest, store: SharedArrowStore) -> AsyncIterator[SharedCopyBackend]:
    made = SharedCopyBackend(
        store,
        {"snaps": _SCHEMA},
        {"snaps": _RULES[request.param]},
        pack_below=0,
        instants={"snaps": {"source_timestamp"}},
    )
    try:
        yield made
    finally:
        await made.close()


@pytest.mark.parametrize("parts", ["one part", "two parts"])
@pytest.mark.parametrize("newest_first", [True, False])
@pytest.mark.parametrize("newest", ["tombstone", "live"])
async def test_a_whole_load_of_one_instant_twice_keeps_the_newest_by_epoch(
    backend: SharedCopyBackend, store: SharedArrowStore, parts: str, newest_first: bool, newest: str
) -> None:
    live = _row(_OLD_NAIVE, 10, False, 9 if newest == "live" else 7)
    tombstone = _row(_OLD_ZONED, 11, True, 9 if newest == "tombstone" else 7)
    winner, loser = (tombstone, live) if newest == "tombstone" else (live, tombstone)
    ordered = [winner, loser] if newest_first else [loser, winner]
    pages = (
        [ChangePage(ROWS, "snaps", pa.concat_tables(ordered))]
        if parts == "one part"
        else [ChangePage(ROWS, "snaps", one) for one in ordered]
    )
    await backend.apply(pages, whole={"snaps"})
    held = await asyncio.to_thread(_held, store)
    assert len(held) == 1, held
    assert held[0]["source_timestamp"] == _OLD_ZONED
    assert (held[0]["votes"], held[0][COPY_STAMP_COLUMN]) == (winner["votes"][0].as_py(), 9)


@pytest.mark.parametrize("unknown_last", [True, False])
async def test_a_row_of_unknown_epoch_is_settled_by_its_order_as_any_is(
    backend: SharedCopyBackend, store: SharedArrowStore, unknown_last: bool
) -> None:
    """a full's row carries no known epoch (``delta_files.part_epochs_unknown``): the copy settles it by order, as it
    settles every row of unknown version; still one row, never both"""
    known, unknown = _row(_OLD_NAIVE, 10, False, 9), _row(_OLD_ZONED, 11, True, None)
    ordered = [known, unknown] if unknown_last else [unknown, known]
    await backend.apply([ChangePage(ROWS, "snaps", pa.concat_tables(ordered))], whole={"snaps"})
    held = await asyncio.to_thread(_held, store)
    assert len(held) == 1, held
    assert held[0]["votes"] == ordered[-1]["votes"][0].as_py()


async def test_a_change_that_is_not_whole_keeps_its_pages_order(
    backend: SharedCopyBackend, store: SharedArrowStore
) -> None:
    """a change's pages are in the order its writes were made: the last wins whatever its epoch, as before"""
    await backend.apply([ChangePage(ROWS, "snaps", _row(_OLD_ZONED, 10, False, 9))])
    await backend.apply(
        [
            ChangePage(ROWS, "snaps", _row(_OLD_NAIVE, 11, False, 9)),
            ChangePage(ROWS, "snaps", _row(_OLD_ZONED, 12, True, 7)),
        ]
    )
    held = await asyncio.to_thread(_held, store)
    assert len(held) == 1, held
    assert (held[0]["votes"], held[0]["is_deleted"]) == (12, True)
