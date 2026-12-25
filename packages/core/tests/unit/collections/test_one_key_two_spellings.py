"""One instant in a key is one key in a pod's copy, whichever path spelled it.

Suspicion (2026-12-14, ``reports .prawduct/artifacts/diagnosis-drift-sampler-timestamp-spelling.md``): a table keyed
partly by a ``timestamptz`` column (reports' ``result_snapshots_by_id``, ``source_timestamp`` in its key) reaches a
pod's copy in two texts of one instant:

- a row loaded from the warehouse's export files: the export holds a zone-less Arrow timestamp, and the delta file
  spells it as the rail's JSON would a naive ``datetime`` (``delta_files._typed`` -> ``arrow_reply._rail_value``:
  ``2026-11-03T23:59:00``, no zone);
- a row read from L3 through the rail: ``2026-11-03T23:59:00Z``; a key an epoch record names: ``key_text``'s
  ``2026-11-03T23:59:00.000000+00:00``; a delete marker a key table cast by Arrow: ``2026-11-03 23:59:00.000000``.

The copy keeps a timestamp key in one spelling (``shared_copy._settled`` -> ``_respelled`` ->
``arrow_keys.stored_instants``), but ``stored_instants`` spells a zone-less text as a zone-less wall clock and a zoned
one as ``+00:00``: two stored texts for the one instant the writer's fold (``key_text(..., instant=True)``, a zone-less
time read as UTC) takes as one key. If so, an upsert in the other spelling adds a second row and a delete in the other
spelling misses: a deleted (or tombstoned) row still counted live.

Each test asserts the correct behaviour, with every spelling made by the code that makes it in production. Red where
the bug is real.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

from threetears.core.backends.arrow_reply import l3_fetch_arrow  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, read_delta_table, write_delta_file  # noqa: E402
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from threetears.core.collections.epoch_change import key_text  # noqa: E402
from threetears.core.collections.shared_copy import KEYS, ROWS, ChangePage, SharedCopyBackend  # noqa: E402
from threetears.core.shared_arrow import SharedArrowStore, read_version  # noqa: E402

#: shaped as reports' ``result_snapshots_by_id`` in its copy: the instant held as text (``rail_arrow_types``), a scope
#: column, ``is_deleted`` (``flags_deletes``: dbt keeps a row gone from a build as a tombstone)
_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("source_timestamp", pa.string()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
        pa.field("is_deleted", pa.bool_()),
    ]
)
_KEY = ("state", "source_timestamp", "candidate_id")
_RULE = PartRule("snaps", _KEY, scope_column="state")
_TYPES = dict(zip(_SCHEMA.names, _SCHEMA.types, strict=True))
#: AP's upload time, as the warehouse's export holds it: a zone-less Arrow timestamp naming UTC
_NAIVE = datetime(2026, 11, 3, 23, 59, 0)
_AT = _NAIVE.replace(tzinfo=UTC)


def _saved(root: Path, delta: TableDelta, write: str) -> Any:
    """a delta saved as a commit saves it and read back as a copy reads it (``read_delta_table``): its rows, the
    instant as the file holds it."""
    name = write_delta_file(root, delta, write)
    rows: Any = read_delta_table(root / name, table="snaps").rows
    return rows


def _export_rows(root: Path, votes: int, deleted: bool = False) -> Any:
    """one row as a load from export files hands it to its delta file (``LoadDelta``'s Arrow rows; reports
    ``refresh/whole.py`` keeps the export's timestamps as read), saved and read back: its instant from a zone-less
    Arrow timestamp."""
    delta = TableDelta(name="snaps", types=_TYPES, key=_KEY)
    rows = pa.table(
        {
            "state": ["VA"],
            "source_timestamp": pa.array([_NAIVE], pa.timestamp("us")),
            "candidate_id": pa.array([1], pa.int64()),
            "votes": pa.array([votes], pa.int64()),
            "is_deleted": [deleted],
        }
    )
    delta.arrow(rows, list(_SCHEMA.names))
    return _saved(root, delta, f"export-{votes}").select(_SCHEMA.names)


class _DirectPool:
    """an L3 answering its rows as Python objects, as a direct pool does: ``l3_fetch_arrow`` spells them as the rail's
    reply carries them."""

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        """the one instant, as asyncpg answers a ``timestamptz``: an aware ``datetime``."""
        return [{"source_timestamp": _AT}]


async def _rail_rows(votes: int, deleted: bool = False) -> Any:
    """one row as L3 answers it through the rail (its JSON's text of a ``timestamptz``: UTC as ``Z``)."""
    spelled = await l3_fetch_arrow(
        _DirectPool(), "SELECT source_timestamp FROM snaps", types={"source_timestamp": pa.string()}
    )
    return pa.table(
        {
            "state": ["VA"],
            "source_timestamp": spelled.column("source_timestamp"),
            "candidate_id": pa.array([1], pa.int64()),
            "votes": pa.array([votes], pa.int64()),
            "is_deleted": [deleted],
        },
        schema=_SCHEMA,
    )


def _held(store: SharedArrowStore) -> Any:
    current = store.current
    assert current is not None
    with read_version(store.root, current.name) as mapped:
        rows = mapped.tables.get("snaps", _SCHEMA.empty_table())
        return pa.table({name: rows[name].combine_chunks() for name in _SCHEMA.names}, schema=_SCHEMA)


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=1 << 28)


@pytest.fixture
async def backend(store: SharedArrowStore) -> AsyncIterator[SharedCopyBackend]:
    made = SharedCopyBackend(
        store, {"snaps": _SCHEMA}, {"snaps": _RULE}, pack_below=0, instants={"snaps": {"source_timestamp"}}
    )
    try:
        yield made
    finally:
        await made.close()


async def test_the_production_spellings_are_the_ones_suspected(tmp_path: Path) -> None:
    """The texts each path makes, pinned so the tests below are of the real spellings (not a finding by itself)."""
    assert _export_rows(tmp_path, 1)["source_timestamp"].to_pylist() == ["2026-11-03T23:59:00"]
    assert (await _rail_rows(1))["source_timestamp"].to_pylist() == ["2026-11-03T23:59:00Z"]
    assert key_text(_AT, instant=True) == key_text("2026-11-03T23:59:00", instant=True)


@pytest.mark.parametrize("first", ["export", "rail"])
async def test_an_upsert_of_one_instant_in_the_other_spelling_leaves_one_row(
    backend: SharedCopyBackend, store: SharedArrowStore, tmp_path: Path, first: str
) -> None:
    """Flips if the copy holds an export-file row and a rail row of one key as two rows. A tombstone (``is_deleted``)
    is such an upsert: two rows leave the old one counted live."""
    rows = (_export_rows(tmp_path, 10), await _rail_rows(11, deleted=True))
    if first == "rail":
        rows = (await _rail_rows(10), _export_rows(tmp_path, 11, deleted=True))
    await backend.apply([ChangePage(ROWS, "snaps", rows[0])])
    await backend.apply([ChangePage(ROWS, "snaps", rows[1])])
    held = await asyncio.to_thread(_held, store)
    assert held.num_rows == 1, held.to_pylist()
    assert held["votes"].to_pylist() == [11]
    assert held["is_deleted"].to_pylist() == [True]


async def test_a_delete_named_as_its_epoch_record_names_it_removes_an_export_files_row(
    backend: SharedCopyBackend, store: SharedArrowStore, tmp_path: Path
) -> None:
    """Flips if a key delete in ``key_text``'s spelling (an epoch record's, a change note's) misses the row an export
    file loaded."""
    await backend.apply([ChangePage(ROWS, "snaps", _export_rows(tmp_path, 10))])
    keys = pa.table({"state": ["VA"], "source_timestamp": [key_text(_AT, instant=True)], "candidate_id": ["1"]})
    await backend.apply([ChangePage(KEYS, "snaps", keys)])
    held = await asyncio.to_thread(_held, store)
    assert held.num_rows == 0, held.to_pylist()


async def test_a_delete_marker_of_an_arrow_timestamp_key_removes_a_rail_row(
    backend: SharedCopyBackend, store: SharedArrowStore, tmp_path: Path
) -> None:
    """Flips if a delete marker a delta file holds of a key table with a zone-less Arrow timestamp
    (``TableDelta.deletes`` -> ``delta_files._marker_table``: Arrow's own cast to text, ``2026-11-03 23:59:00.000000``)
    misses the row the rail wrote (``...Z``)."""
    await backend.apply([ChangePage(ROWS, "snaps", await _rail_rows(10))])
    keys = pa.table(
        {
            "state": ["VA"],
            "source_timestamp": pa.array([_NAIVE], pa.timestamp("us")),
            "candidate_id": pa.array([1], pa.int64()),
        }
    )
    delta = TableDelta(name="snaps", types=_TYPES, key=_KEY)
    delta.deletes(keys)
    markers = _saved(tmp_path, delta, "deletes").select(list(_KEY))
    assert markers["source_timestamp"].to_pylist() == ["2026-11-03 23:59:00.000000"]
    await backend.apply([ChangePage(KEYS, "snaps", markers)])
    held = await asyncio.to_thread(_held, store)
    assert held.num_rows == 0, held.to_pylist()
