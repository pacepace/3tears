"""The L1 volume's reserve (:mod:`threetears.core.cache.sqlite`): a write may not grow the file into the last bytes
of its volume, so a delete, and the checkpoint behind it, always have room.

A volume cannot be filled from a unit test, so each test here sets the reserve (``THREETEARS_L1_RESERVE_BYTES``)
above what any volume has free: every write that would grow the file is then inside the reserve, as it is on a
volume nearly full. The same sequence on a volume that is full (a 32 MB tmpfs: fill until refused, delete, write)
is in the 0.102.0 CHANGELOG entry, before the reserve and with it."""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Column, Integer, MetaData, String, Table

from threetears.core.cache.sqlite import SQLiteBackend
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_KEEP

_TABLE = "reserve_rows"
_RESERVE_ENV = "THREETEARS_L1_RESERVE_BYTES"
#: one row's body: several pages, so a deleted row frees whole pages a later row can take
_BODY = "x" * 65536


def _metadata() -> MetaData:
    md = MetaData()
    Table(
        _TABLE,
        md,
        Column("id", Integer, primary_key=True),
        Column("body", String),
        info={L1_EVICTION_INFO: TEST_L1_KEEP},
    )
    return md


def _backend(name: str, directory: Path) -> SQLiteBackend:
    backend = SQLiteBackend(db_name=name, directory=directory)
    backend.initialize(_metadata())
    return backend


#: a reserve no volume's free bytes reach (an exbibyte): every growing write is inside it
_PAST_FREE = str(2**60)


@pytest.fixture()
def name() -> str:
    return f"test_l1_reserve_{uuid.uuid4().hex[:8]}"


@pytest.fixture()
def filled(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SQLiteBackend]:
    """an L1 file of 40 rows written with room to spare, then opened again under a reserve its volume is inside."""
    monkeypatch.delenv(_RESERVE_ENV, raising=False)
    roomy = _backend(name, tmp_path)
    roomy.upsert_many(_TABLE, [{"id": i, "body": _BODY} for i in range(1, 41)])
    monkeypatch.setenv(_RESERVE_ENV, _PAST_FREE)
    held = _backend(name, tmp_path)
    yield held
    held.reset()
    roomy.reset()


def test_a_write_that_grows_the_file_is_refused_inside_the_reserve(filled: SQLiteBackend) -> None:
    """Flips if a write may take the volume's last bytes, after which nothing can be deleted."""
    with pytest.raises(sqlite3.OperationalError, match="database or disk is full"):
        filled.upsert(_TABLE, {"id": 1000, "body": _BODY})
    assert filled.select_by_id(_TABLE, 1000) is None


def test_a_delete_is_never_refused(filled: SQLiteBackend) -> None:
    """Flips if the reserve stops the one thing it is kept for."""
    filled.delete_many_by_id(_TABLE, list(range(1, 11)))
    filled.delete_by_id(_TABLE, 11)
    [counted] = filled.execute_query(f'SELECT count(*) AS n FROM "{_TABLE}"')  # noqa: S608 -- the test's own table
    assert counted["n"] == 29


def test_a_write_that_fits_the_pages_a_delete_freed_is_taken(filled: SQLiteBackend) -> None:
    """Flips if an L1 at its reserve stays refused after rows are deleted: the file does not shrink, so the volume's
    free bytes never rise, and the room is the file's own freed pages."""
    with pytest.raises(sqlite3.OperationalError, match="database or disk is full"):
        filled.upsert(_TABLE, {"id": 1000, "body": _BODY})
    filled.delete_many_by_id(_TABLE, list(range(1, 11)))
    filled.upsert(_TABLE, {"id": 1000, "body": _BODY})
    row = filled.select_by_id(_TABLE, 1000)
    assert row is not None and row["body"] == _BODY


def test_freed_pages_are_room_only_for_what_fits_them(filled: SQLiteBackend) -> None:
    """Flips if any freed page lets a write of any size through."""
    filled.delete_by_id(_TABLE, 1)
    with pytest.raises(sqlite3.OperationalError, match="database or disk is full"):
        filled.upsert_many(_TABLE, [{"id": 1000 + i, "body": _BODY} for i in range(20)])
    [counted] = filled.execute_query(f'SELECT count(*) AS n FROM "{_TABLE}"')  # noqa: S608 -- the test's own table
    assert counted["n"] == 39


def test_a_volume_with_room_takes_every_write(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if the default reserve refuses a write on a volume that has room."""
    monkeypatch.delenv(_RESERVE_ENV, raising=False)
    backend = _backend(name, tmp_path)
    try:
        assert backend.upsert_many(_TABLE, [{"id": i, "body": _BODY} for i in range(1, 21)]) == 20
    finally:
        backend.reset()


@pytest.mark.parametrize("named", ["-1", "many"])
def test_a_reserve_that_is_not_a_count_of_bytes_is_refused(
    named: str, name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a mistyped reserve is read as none."""
    monkeypatch.setenv(_RESERVE_ENV, named)
    with pytest.raises(ValueError, match=_RESERVE_ENV):
        _backend(name, tmp_path)


def test_a_reserve_of_zero_holds_nothing_back(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if the reserve cannot be turned off where the volume is not the L1's alone to guard."""
    monkeypatch.delenv(_RESERVE_ENV, raising=False)
    roomy = _backend(name, tmp_path)
    monkeypatch.setenv(_RESERVE_ENV, "0")
    unheld = _backend(name, tmp_path)
    try:
        unheld.upsert(_TABLE, {"id": 1, "body": _BODY})
        assert unheld.select_by_id(_TABLE, 1) is not None
    finally:
        unheld.reset()
        roomy.reset()
