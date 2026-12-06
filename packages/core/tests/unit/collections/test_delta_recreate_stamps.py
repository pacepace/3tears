"""a delta file the writer rebuilds from L3 is written with its stamps where every one is known exactly, and stays
unstamped (the readers' fallback, file order) where one is not.

Owner's rulings of 2026-12-05: files rebuilt from L3 are written with their stamps; a rebuilt reset's stamp is read
from its own reset marker row in L3, by key, never carried in the record. The contract this pins:

- a rebuilt file of a keyed commit whose every key L3 still holds live is marked stamped and equals the original in
  its rows, their row epochs, its delete markers (none) and its clears' stamps (none);
- a rebuilt reset's clear carries the reset marker's own stamp, read by the run-marker table's key in ONE statement
  answering one row, never the transaction's lowest stamp (``s_min``) when the transaction wrote another table first;
- through the copy's apply (``HeldDeltaRows``): a rebuilt reset applied late removes no held row newer than the reset
  and overwrites no held row newer than its own; held rows older than the reset go, the commit's own rows land;
- a rebuild that cannot know a stamp exactly stays unstamped: a delete marker (the keyed read answers live rows only,
  so the gone version's epoch is not read), a cleared prefix of a load (its run markers' stamp is not in the record),
  a reset whose marker is no longer in L3.

L3 is a DuckDB holding the versioned table and the run-marker table, behind a reader that names no dialect, so every
shared read takes it for L3 and reads each key's newest live version, as ``test_copy_follower_versions`` does.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")
np = pytest.importorskip("numpy")

from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    HeldDeltaRows,
    TableDelta,
    file_prefix_epochs,
    file_stamped,
    read_delta_key_rows,
    read_delta_table,
    read_volume_file,
    write_delta_file,
)
from threetears.core.collections.delta_recreate import DeltaRecreator  # noqa: E402
from threetears.core.collections.epoch_change import ChangedRow, EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.epoch_reads import epoch_range  # noqa: E402
from threetears.core.collections.noted_keys import NotedKeysPage  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
)
from threetears.core.ddl.row_epoch import EPOCH_COLUMN, row_versions  # noqa: E402
from threetears.core.ddl.run_markers import RUN_MARKERS_TABLE, table_reset_marker_sql  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402

_TABLE = "rebuilt_stamped_results"

#: a versioned table that opts in to delta files, its key naming its scope, as every reports delta-file table is
_SCHEMA = TableSchema(
    name=_TABLE,
    primary_key=("state", "geo_id"),
    columns=[
        Column(name="state", column_type=STRING_TYPE),
        Column(name="geo_id", column_type=BIGINT_TYPE),
        Column(name="votes", column_type=BIGINT_TYPE),
    ],
    row_epoch=row_versions("state"),
    l1_eviction=TEST_L1_TABLE,
    delta_files=True,
)

_KEY = ("state", "geo_id")
#: the columns a delta of the table holds, as its writer's (``rail_arrow_types``): the row epoch and gone flag among them
_TYPES = rail_arrow_types(_SCHEMA.columns)
_DELETED = "_3tears_deleted"

#: a commit's bracket: an epoch's wall part is ``>> 15``; its stamps lie inside one millisecond
_S_MIN = (1 << 50) + 100
#: a millisecond's worth of stamps, to place a version clearly before or after a commit
_MS = 1 << 15


def _dict_rows(result: Any) -> list[dict[str, Any]]:
    names = [d[0] for d in result.description]
    return [dict(zip(names, row, strict=True)) for row in result.fetchall()]


class _L3:
    """L3 as a DuckDB holding the versioned table and its run markers, answering ``fetch`` with ``$n`` placeholders;
    keeps each statement it was sent and the rows it answered."""

    async def answers_from_yugabyte(self) -> bool:
        """a PostgreSQL reader's: its keyed batches bounded beside their keys."""
        return False

    def __init__(self) -> None:
        self.db = duckdb.connect(":memory:")
        self.db.execute(
            f"CREATE TABLE {_TABLE} (state VARCHAR, geo_id BIGINT, votes BIGINT, epoch BIGINT NOT NULL, "
            "gone BOOLEAN NOT NULL DEFAULT false, PRIMARY KEY (state, geo_id, epoch))"
        )
        self.db.execute(
            f"CREATE TABLE {RUN_MARKERS_TABLE} (table_name VARCHAR, scope VARCHAR, prefix VARCHAR, epoch BIGINT, "
            "PRIMARY KEY (table_name, scope, prefix, epoch))"
        )
        self.sent: list[tuple[str, int]] = []

    def version(self, state: str, geo_id: int, votes: int | None, epoch: int, *, gone: bool = False) -> None:
        """one version of a key appended, a gone marker when ``gone``."""
        self.db.execute(
            f"INSERT INTO {_TABLE} (state, geo_id, votes, epoch, gone) VALUES (?, ?, ?, ?, ?)",  # noqa: S608
            [state, geo_id, votes, epoch, gone],
        )

    def reset(self, epoch: int) -> None:
        """the table's reset marker, by the writer's own statement."""
        self.db.execute(table_reset_marker_sql().replace("$1", "?").replace("$2", "?"), [_TABLE, epoch])

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        rows = run_bound(self.db.cursor(), sql, params, _dict_rows)
        self.sent.append((sql, len(rows)))
        return rows

    def marker_reads(self) -> list[tuple[str, int]]:
        """the statements that read the run-marker table alone (a read of the table's rows names both)."""
        return [(sql, rows) for sql, rows in self.sent if RUN_MARKERS_TABLE in sql and _TABLE not in sql]


class _Log:
    """the table's change records, each naming its commit's delta file."""

    def __init__(self) -> None:
        self.count = 0
        self.records: dict[str, EpochChange] = {}

    async def current(self, table: str) -> str:
        return f"{table}-inc:{self.count}"

    def record(self, **fields: Any) -> str:
        self.count += 1
        token = f"{_TABLE}-inc:{self.count}"
        self.records[token] = EpochChange(table=_TABLE, token=token, part=(0, 1), **fields)
        return token

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get(token) if table_name == _TABLE else None

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Bracket:
    """the epoch-range reader: the keys whose version L3 holds stamped in the asked bracket, read off the DuckDB."""

    def __init__(self, l3: _L3) -> None:
        self.l3 = l3

    async def noted_keys(self, table: str, *, noted_between: Any, **_: Any) -> Any:
        floor, ceiling = epoch_range(noted_between)
        found = self.l3.db.execute(
            f"SELECT DISTINCT state, geo_id FROM {_TABLE} WHERE epoch >= ? AND epoch <= ?",  # noqa: S608
            [floor, ceiling],
        ).fetchall()
        return NotedKeysPage(keys=tuple((state, str(geo)) for state, geo in found), whole_table=False, next=None)


class _Recovery:
    def __init__(self) -> None:
        self.handed: list[tuple[str, str, str]] = []

    async def recover_table(self, table: str, *, epoch: str, file: str) -> None:
        self.handed.append((table, epoch, file))


def _recreator(l3: _L3, log: _Log, root: Path) -> DeltaRecreator:
    return DeltaRecreator(
        [FollowedTable.of(_SCHEMA)], l3, log, recovery=_Recovery(), page_size=50, root=root, notes=_Bracket(l3)
    )


def _row(state: str, geo_id: int, votes: int, epoch: int) -> dict[str, Any]:
    return {"state": state, "geo_id": geo_id, "votes": votes, EPOCH_COLUMN: epoch, "gone": False}


def _original(root: Path, rows: Sequence[dict[str, Any]], *, reset: int | None = None, deletes: Any = ()) -> str:
    """the commit's file as its writer saves it: stamped, the reset's clear first when ``reset``, then its rows, then
    its deletes (``(key, epoch)``)."""
    delta = TableDelta(name=_TABLE, types=_TYPES, key=_KEY, stamps=True)
    if reset is not None:
        delta.clears_table(epoch=reset)
    delta.rows(list(rows), list(_TYPES))
    for key, epoch in deletes:
        delta.deletes([key], epoch=epoch)
    name = write_delta_file(root, delta, "commit")
    table = read_volume_file(root / name)
    assert file_stamped(table.schema.metadata), "the original is stamped, as its writer saves it"
    return name


def _contents(path: Path) -> tuple[list[tuple[Any, ...]], list[int] | None]:
    """a file's rows and markers, each ``(state, geo_id, votes, row epoch, deleted)`` in key order, and its clears'
    stamps (None for a file that claims none)."""
    table = read_volume_file(path)
    rows = sorted(
        (row["state"], row["geo_id"], row["votes"], row[EPOCH_COLUMN], row[_DELETED]) for row in table.to_pylist()
    )
    stamps = file_prefix_epochs(table.schema)
    return rows, None if stamps is None else stamps.to_pylist()


def _applied(path: Path, held: Sequence[dict[str, Any]], keys: Sequence[tuple[str, int]]) -> dict[Any, Any]:
    """the rows a copy holding ``held`` holds for ``keys`` after applying the file (``HeldDeltaRows``, one pass), each
    key -> (votes, row epoch)."""
    texts = [(state, str(geo)) for state, geo in keys]
    rows = HeldDeltaRows(_KEY, texts, _TYPES)
    rows.hold(pa.Table.from_pylist(list(held), schema=pa.schema(list(_TYPES.items()))))
    rows.apply(read_delta_table(path, table=_TABLE), np.arange(len(texts), dtype=np.int64))
    table, _ = rows.rows()
    return {(row["state"], row["geo_id"]): (row["votes"], row[EPOCH_COLUMN]) for row in table.to_pylist()}


# -- (a) an ordinary file ----------------------------------------------------------------------------------------------


async def test_a_rebuilt_keyed_file_is_stamped_and_equals_the_original_in_rows_epochs_markers_and_clears(
    tmp_path: Path,
) -> None:
    """Flips if a keyed commit's lost file, every key of which L3 still holds live, is rebuilt unstamped, or other than
    the original in its rows, their row epochs, its delete markers (none) or its clears' stamps (none): a reader would
    fall back to file order where the original let it compare stamps."""
    l3, log = _L3(), _Log()
    l3.version("VA", 1, 1, _S_MIN - 9 * _MS)  # an older version of VA 1, from before the commit
    l3.version("VA", 1, 11, _S_MIN + 1)
    l3.version("VA", 2, 12, _S_MIN + 2)
    l3.version("IL", 3, 3, _S_MIN - 9 * _MS)  # another key, untouched
    name = _original(tmp_path, [_row("VA", 1, 11, _S_MIN + 1), _row("VA", 2, 12, _S_MIN + 2)])
    before = _contents(tmp_path / name)
    token = log.record(rows=[ChangedRow(ids=["VA", "1"]), ChangedRow(ids=["VA", "2"])], delta_file=name)
    token_record = log.records[token]
    assert token_record.s_min is None  # a keyed record: the keys come from the record, no bracket
    (tmp_path / name).unlink()

    assert await _recreator(l3, log, tmp_path).recreate(_TABLE, name, token) == "recreated"

    table = read_volume_file(tmp_path / name)
    assert file_stamped(table.schema.metadata), "every row carries its epoch and nothing else needs one"
    assert _contents(tmp_path / name) == before
    assert before == ([("VA", 1, 11, _S_MIN + 1, False), ("VA", 2, 12, _S_MIN + 2, False)], [])
    assert read_delta_key_rows(tmp_path / name, state_column="state").recreated, "still marked recreated"


# -- a reset's clear carries the reset marker's stamp ------------------------------------------------------------------


def _reset_commit(l3: _L3, log: _Log, root: Path, *, marker: bool = True) -> tuple[str, str, int, int]:
    """a reset of the table in a transaction that wrote another table first: the transaction's lowest stamp ``s_min``
    is that other write's, the reset marker's three above it, the reset's own rows above that. L3 holds a version of
    VA 1 and IL 3 from before the reset, an older reset's marker well below the bracket, and (``marker``) this reset's
    own; the file is then lost. Answers the file, the record's epoch, the reset's stamp and ``s_max``."""
    reset, s_max = _S_MIN + 3, _S_MIN + 5
    l3.reset(_S_MIN - 40 * _MS)
    l3.version("VA", 1, 1, _S_MIN - 9 * _MS)
    l3.version("IL", 3, 3, _S_MIN - 9 * _MS)
    if marker:
        l3.reset(reset)
    l3.version("VA", 1, 11, reset + 1)
    l3.version("VA", 2, 12, s_max)
    name = _original(root, [_row("VA", 1, 11, reset + 1), _row("VA", 2, 12, s_max)], reset=reset)
    token = log.record(whole_table=True, reason="reset", delta_file=name, s_min=_S_MIN, s_max=s_max)
    return name, token, reset, s_max


async def test_a_rebuilt_resets_clear_carries_the_reset_markers_stamp_read_as_one_row_by_key(tmp_path: Path) -> None:
    """Flips if a reset's rebuilt file is unstamped, its clear stamped with anything but the reset marker's own epoch
    (the transaction's ``s_min`` is below it when the transaction wrote another table first, and a clear stamped there
    keeps held rows the reset hid), or other than the original in rows and epochs; or if the stamp costs more than one
    statement on the run-marker table answering one row."""
    l3, log = _L3(), _Log()
    name, token, reset, _s_max = _reset_commit(l3, log, tmp_path)
    before = _contents(tmp_path / name)
    (tmp_path / name).unlink()

    assert await _recreator(l3, log, tmp_path).recreate(_TABLE, name, token) == "recreated"

    after = _contents(tmp_path / name)
    assert after[1] == [reset] and after[1] != [_S_MIN], "the reset marker's stamp, never the transaction's lowest"
    assert after == before
    assert file_stamped(read_volume_file(tmp_path / name).schema.metadata)
    assert [rows for _, rows in l3.marker_reads()] == [1], l3.marker_reads()


async def test_a_rebuilt_reset_applied_late_removes_and_overwrites_no_held_row_newer_than_it(tmp_path: Path) -> None:
    """Flips if a copy applying a reset's rebuilt file after a later commit's file (the late apply) removes a held row
    the later commit wrote (newer than the reset), or overwrites a held row of a key the file carries with the file's
    older version: what the unstamped fallback does, clearing every held row by file order."""
    l3, log = _L3(), _Log()
    name, token, reset, s_max = _reset_commit(l3, log, tmp_path)
    (tmp_path / name).unlink()
    assert await _recreator(l3, log, tmp_path).recreate(_TABLE, name, token) == "recreated"
    later = s_max + 2 * _MS
    held = [_row("VA", 1, 111, later), _row("VA", 7, 77, later)]

    after = _applied(tmp_path / name, held, [("VA", 1), ("VA", 7)])

    assert after == {("VA", 1): (111, later), ("VA", 7): (77, later)}, after


async def test_a_rebuilt_reset_applied_drops_older_rows_lands_its_own_and_keeps_newer_ones(tmp_path: Path) -> None:
    """Flips if applying a reset's rebuilt file keeps a held row older than the reset, lacks a row the reset's own
    commit wrote, or drops a held row newer than the reset's commit."""
    l3, log = _L3(), _Log()
    name, token, reset, s_max = _reset_commit(l3, log, tmp_path)
    (tmp_path / name).unlink()
    assert await _recreator(l3, log, tmp_path).recreate(_TABLE, name, token) == "recreated"
    held = [_row("VA", 1, 1, _S_MIN - 9 * _MS), _row("IL", 3, 3, _S_MIN - 9 * _MS), _row("IL", 9, 9, s_max + _MS)]

    after = _applied(tmp_path / name, held, [("VA", 1), ("VA", 2), ("IL", 3), ("IL", 9)])

    assert after == {("VA", 1): (11, reset + 1), ("VA", 2): (12, s_max), ("IL", 9): (9, s_max + _MS)}, after


# -- (e) what cannot be stamped exactly stays unstamped ----------------------------------------------------------------


async def test_a_rebuilt_file_with_a_delete_marker_stays_unstamped(tmp_path: Path) -> None:
    """Flips if a keyed commit's rebuilt file holding a delete marker claims stamps: the keyed read answers live rows
    alone, so the gone version's epoch is not read and the marker carries none. Path: ``_recreate`` (the plain path)."""
    l3, log = _L3(), _Log()
    l3.version("VA", 1, 11, _S_MIN + 1)
    l3.version("VA", 3, 3, _S_MIN - 9 * _MS)
    l3.version("VA", 3, None, _S_MIN + 2, gone=True)
    name = _original(tmp_path, [_row("VA", 1, 11, _S_MIN + 1)], deletes=[(("VA", 3), _S_MIN + 2)])
    token = log.record(rows=[ChangedRow(ids=["VA", "1"]), ChangedRow(ids=["VA", "3"])], delta_file=name)
    (tmp_path / name).unlink()

    assert await _recreator(l3, log, tmp_path).recreate(_TABLE, name, token) == "recreated"

    table = read_volume_file(tmp_path / name)
    assert not file_stamped(table.schema.metadata)
    assert file_prefix_epochs(table.schema) is None
    assert _contents(tmp_path / name)[0] == [("VA", 1, 11, _S_MIN + 1, False), ("VA", 3, None, None, True)]


async def test_a_rebuilt_reset_whose_marker_is_gone_from_l3_stays_unstamped(tmp_path: Path) -> None:
    """Flips if a reset's rebuilt file claims a stamp its marker row no longer gives (cleanup removed it): never a
    guess such as the record's ``s_min``. The clear stays, ordered by the file."""
    l3, log = _L3(), _Log()
    name, token, _reset, _s_max = _reset_commit(l3, log, tmp_path, marker=False)
    (tmp_path / name).unlink()

    assert await _recreator(l3, log, tmp_path).recreate(_TABLE, name, token) == "recreated"

    table = read_volume_file(tmp_path / name)
    assert not file_stamped(table.schema.metadata)
    assert read_delta_key_rows(tmp_path / name, state_column="state").prefixes.num_rows == 1, "the clear stays"
    assert [rows for _, rows in l3.marker_reads()] == [0]


async def test_a_rebuilt_reset_with_two_markers_in_its_bracket_stays_unstamped(tmp_path: Path) -> None:
    """Flips if a reset's rebuilt file takes a stamp when its bracket holds two reset markers of the table (another
    transaction's reset among them): which is the commit's own cannot be told, so it claims none."""
    l3, log = _L3(), _Log()
    name, token, reset, _s_max = _reset_commit(l3, log, tmp_path)
    l3.reset(reset + 1)
    (tmp_path / name).unlink()

    assert await _recreator(l3, log, tmp_path).recreate(_TABLE, name, token) == "recreated"

    assert not file_stamped(read_volume_file(tmp_path / name).schema.metadata)
    assert len(l3.marker_reads()) == 1


async def test_a_failed_loads_rebuilt_file_clearing_its_prefix_stays_unstamped(tmp_path: Path) -> None:
    """Flips if a failed load's lost file, rebuilt from its prefix (``_confirm_lost``), claims stamps: the load's clear
    was stamped with its run markers' epoch, which the record does not carry."""
    l3, log = _L3(), _Log()
    l3.version("IL", 100, 1, _S_MIN + 1)
    delta = TableDelta(name=_TABLE, types=_TYPES, key=_KEY, stamps=True)
    delta.clears([{"state": "IL"}], epoch=_S_MIN)
    delta.rows([_row("IL", 100, 1, _S_MIN + 1), _row("IL", 101, 2, _S_MIN + 1)], list(_TYPES))
    name = write_delta_file(tmp_path, delta, "failed-load")
    token = log.record(whole_table=True, prefixes=[{"state": "IL"}], delta_file=name, delta_file_unconfirmed=True)
    (tmp_path / name).unlink()

    assert await _recreator(l3, log, tmp_path).recreate(_TABLE, name, token) == "recreated"

    table = read_volume_file(tmp_path / name)
    assert not file_stamped(table.schema.metadata)
    assert _contents(tmp_path / name)[0] == [("IL", 100, 1, _S_MIN + 1, False)]
