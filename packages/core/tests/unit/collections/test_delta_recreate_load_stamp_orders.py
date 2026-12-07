"""a load request's rebuilt rows file, its reach clear stamped with the load's own newest stamp, applied LATE in every
order against the other commits' files, leaves the copy equal to L3; unstamped (the fallback), it does not.

Owner's ruling of 2026-12-05 ("a rebuilt load rows file's clear is stamped with the load's newest stamp"), on the
condition these tests are: a load request's own file is rows only, and its record names its reach prefixes. Rebuilt
from L3 it clears each reach prefix and re-lands every row L3 holds live under it at the rebuild, which can include
rows of later commits at their own epochs. Stamped with the load's stamp C (its record's ``s_min``, the one epoch its
rows carry), the clear removes held rows under the prefix strictly below C (``HeldDeltaRows``), and the file's rows are
compared one by one with the held rows as any file's are.

The harness, exhaustive and small, at the copy's apply level (``HeldDeltaRows``):

- **The history** of one prefix ``IL`` of a versioned table, in L3 as its writers leave it, oldest first:
  ``earlier`` (IL 1, IL 4), ``load`` (IL 1, 2, 3 at C; insert-only, its file lost), ``upsert_load_key`` (IL 2),
  ``deletes`` (IL 3, a load key, and IL 4, a key the load did not touch, one keyed delete commit), ``run_delete`` (a run
  marker of IL), ``second_load`` (replacing IL in one transaction: its run marker, then IL 1 and IL 7 above it),
  ``upsert_new_key`` (IL 6). Every commit but the load has its ordinary file, stamped as its writer stamps it.
- **Rebuild points**: the load's file is rebuilt by the real rebuild path (``DeltaRecreator.recreate``) with L3 holding
  the history up to: right after the load, and after each later commit (six points); through ``_recreate`` (the load's
  confirmed record, ``s_min`` = C, no ``s_max``, as the hub's ``l3.load_files`` writes it) and ``_confirm_lost`` (the
  same load, failed: its file named unconfirmed), which must rebuild the same rows. No rebuild of a load's record reads
  a key by key, so none holds a delete marker (the delete-marker stop): asserted at every point.
- **Variants** of each rebuilt file: the rule ON (its reach clear stamped C, the file stamped) and OFF (as written
  before the ruling: the clear unstamped, so the file claims no stamps; the readers' fallback, file order). Built from
  the rebuilt file's own rows, so the verdict is the rule's whatever the source writes; the source's own choice is
  pinned beside the rule's change.
- **Held starts**: empty (every commit's file to apply, the earlier one included), and the state before the load (the
  earlier commit applied; every later file to apply).
- **Orders**: EVERY permutation (``itertools.permutations``) of {the rebuilt file, each other commit's file}: 7! = 5,040
  orders from empty, 6! = 720 from the state before the load.
- **Modes**: one pass of the copy's merge applying every file in the order (one ``HeldDeltaRows``), and a pass a file
  (the copy's merge job a file, ``copy_key_work.merged_job``, the copy's record of recent deletes carried between
  passes and handed to each as the follower hands it, seeding the pass's floors): the late file in a later pass.
- **The check**: after every order, the copy's rows under the prefix equal L3's live rows at the end of the history, in
  values and row epochs.

Cases: 6 points x 2 variants x 2 modes x (5,040 + 720) orders = 138,240 orders, each applying 7 or 6 files. A copy's
state after a file depends only on its state before and the file, so each distinct (state, file) is applied once and
remembered; every order is still walked file by file.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")
np = pytest.importorskip("numpy")

from packages.core.tests.copy_workers_support import as_the_pool  # noqa: E402
from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.copy_key_work import (  # noqa: E402
    RecordSpec,
    epoch_plan_job,
    ipc_bytes,
    merged_answer,
    merged_job,
)
from threetears.core.collections.delta_files import (  # noqa: E402
    RECORD_COPY_ONLY,
    RECORD_STAMP,
    DeltaTable,
    HeldDeltaRows,
    TableDelta,
    file_prefix_epochs,
    read_delta_table,
    read_volume_file,
    write_delta_file,
)
from threetears.core.collections.delta_recreate import DeltaRecreator  # noqa: E402
from threetears.core.collections.epoch_change import EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
)
from threetears.core.ddl.row_epoch import EPOCH_COLUMN, row_versions  # noqa: E402
from threetears.core.ddl.run_markers import RUN_MARKERS_TABLE, run_marker_insert_sql  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402

_TABLE = "load_stamp_orders"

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
_TYPES = rail_arrow_types(_SCHEMA.columns)
_DELETED = "_3tears_deleted"
_PREFIX = {"state": "IL"}

#: the stamps of the history, a millisecond apart inside one wall minute (the record's bucket); C is the load's
_MS = 1 << 15
_BASE = (1 << 50) + 100


def _t(step: int) -> int:
    return _BASE + step * _MS


_EARLIER, _C, _UPSERT_LOAD_KEY, _DELETES, _RUN_DELETE, _SECOND_CLEAR, _SECOND_ROWS, _UPSERT_NEW_KEY = (
    _t(step) for step in range(1, 9)
)

#: every key the history touches, all under the prefix: the copy's keys in every pass
_KEYS = (("IL", 1), ("IL", 2), ("IL", 3), ("IL", 4), ("IL", 6), ("IL", 7))
_TEXTS = [(state, str(geo)) for state, geo in _KEYS]
_KEY_TABLE = pa.table({"state": [state for state, _ in _TEXTS], "geo_id": [geo for _, geo in _TEXTS]})
_ALL = np.arange(len(_KEYS), dtype=np.int64)

#: L3's live rows under the prefix at the end of the history: key -> (votes, row epoch)
_END = {("IL", 1): (100, _SECOND_ROWS), ("IL", 7): (700, _SECOND_ROWS), ("IL", 6): (60, _UPSERT_NEW_KEY)}

#: the copy's record of recent deletes for the table, as the follower's merge keeps it (``test_delta_apply_arrow``)
_RECORD = RecordSpec(
    table=_TABLE,
    name=f"__record__{_TABLE}",
    schema=pa.schema(
        [
            pa.field("_3tears_bucket", pa.int64(), nullable=False),
            pa.field("_3tears_depth", pa.int32(), nullable=False),
            pa.field("state", pa.string(), nullable=False),
            pa.field("geo_id", pa.int64(), nullable=False),
            pa.field(RECORD_STAMP, pa.int64(), nullable=False),
            pa.field(RECORD_COPY_ONLY, pa.bool_(), nullable=False),
        ]
    ),
    key=_KEY,
)


def _row(geo_id: int, votes: int, epoch: int) -> dict[str, Any]:
    return {"state": "IL", "geo_id": geo_id, "votes": votes, EPOCH_COLUMN: epoch, "gone": False}


# -- L3, the log and the writer, as test_delta_recreate_stamps builds them ---------------------------------------------


def _dict_rows(result: Any) -> list[dict[str, Any]]:
    names = [d[0] for d in result.description]
    return [dict(zip(names, row, strict=True)) for row in result.fetchall()]


class _L3:
    """L3 as a DuckDB holding the versioned table and its run markers, answering ``fetch`` with ``$n`` placeholders:
    every shared read takes it for L3 and reads each key's newest live version."""

    async def answers_from_yugabyte(self) -> bool:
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

    def version(self, geo_id: int, votes: int | None, epoch: int, *, gone: bool = False) -> None:
        self.db.execute(
            f"INSERT INTO {_TABLE} (state, geo_id, votes, epoch, gone) VALUES ('IL', ?, ?, ?, ?)",  # noqa: S608
            [geo_id, votes, epoch, gone],
        )

    def marker(self, epoch: int) -> None:
        """the run marker of the prefix ``(IL,)``, by the writer's own statement."""
        self.db.execute(run_marker_insert_sql(["text"], 0), [_TABLE, epoch, "IL"])

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        return run_bound(self.db.cursor(), sql, params, _dict_rows)


class _Log:
    def __init__(self) -> None:
        self.records: dict[str, EpochChange] = {}

    async def current(self, table: str) -> str:
        return f"{table}-inc:{len(self.records)}"

    def record(self, **fields: Any) -> str:
        token = f"{_TABLE}-inc:{len(self.records) + 1}"
        self.records[token] = EpochChange(table=_TABLE, token=token, part=(0, 1), **fields)
        return token

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get(token) if table_name == _TABLE else None

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Recovery:
    async def recover_table(self, table: str, *, epoch: str, file: str) -> None:
        raise AssertionError(f"a load's lost file is rebuilt by its prefix, never the table: {table} {epoch} {file}")


# -- the history --------------------------------------------------------------------------------------------------------


def _earlier(l3: _L3) -> None:
    l3.version(1, 1, _EARLIER)
    l3.version(4, 4, _EARLIER)


def _load(l3: _L3) -> None:
    for geo_id, votes in ((1, 10), (2, 20), (3, 30)):
        l3.version(geo_id, votes, _C)


def _upsert_load_key(l3: _L3) -> None:
    l3.version(2, 21, _UPSERT_LOAD_KEY)


def _deletes(l3: _L3) -> None:
    l3.version(3, None, _DELETES, gone=True)
    l3.version(4, None, _DELETES, gone=True)


def _run_delete(l3: _L3) -> None:
    l3.marker(_RUN_DELETE)


def _second_load(l3: _L3) -> None:
    l3.marker(_SECOND_CLEAR)
    l3.version(1, 100, _SECOND_ROWS)
    l3.version(7, 700, _SECOND_ROWS)


def _upsert_new_key(l3: _L3) -> None:
    l3.version(6, 60, _UPSERT_NEW_KEY)


#: the history in L3, oldest first: each commit's name and what it leaves in L3
_HISTORY: tuple[tuple[str, Callable[[_L3], None]], ...] = (
    ("earlier", _earlier),
    ("load", _load),
    ("upsert_load_key", _upsert_load_key),
    ("deletes", _deletes),
    ("run_delete", _run_delete),
    ("second_load", _second_load),
    ("upsert_new_key", _upsert_new_key),
)
#: the rebuild points: L3 holding the history up to and including each of these
_POINTS = tuple(name for name, _ in _HISTORY[1:])


def _stamped() -> TableDelta:
    return TableDelta(name=_TABLE, types=_TYPES, key=_KEY, stamps=True)


def _ordinary_files(root: Path) -> dict[str, DeltaTable]:
    """every commit's file but the load's, as its writer saves it (stamped), read as a copy reads it."""
    deltas: dict[str, TableDelta] = {name: _stamped() for name, _ in _HISTORY if name != "load"}
    deltas["earlier"].rows([_row(1, 1, _EARLIER), _row(4, 4, _EARLIER)], list(_TYPES))
    deltas["upsert_load_key"].rows([_row(2, 21, _UPSERT_LOAD_KEY)], list(_TYPES))
    deltas["deletes"].deletes([("IL", 3), ("IL", 4)], epoch=_DELETES)
    deltas["run_delete"].clears([_PREFIX], epoch=_RUN_DELETE)
    deltas["second_load"].clears([_PREFIX], epoch=_SECOND_CLEAR)
    deltas["second_load"].rows([_row(1, 100, _SECOND_ROWS), _row(7, 700, _SECOND_ROWS)], list(_TYPES))
    deltas["upsert_new_key"].rows([_row(6, 60, _UPSERT_NEW_KEY)], list(_TYPES))
    files: dict[str, DeltaTable] = {}
    for name, delta in deltas.items():
        written = write_delta_file(root, delta, name.replace("_", "-"))
        files[name] = read_delta_table(root / written, table=_TABLE)
        assert files[name].stamped, f"{name}'s file is stamped, as its writer saves it"
    return files


async def _rebuilt(root: Path, point: str, *, failed: bool) -> Path:
    """the load's lost file rebuilt by the writer with L3 holding the history up to ``point``: through ``_recreate``
    (its record names the file confirmed), or ``_confirm_lost`` (``failed``: named unconfirmed, the load stopped)."""
    root.mkdir(parents=True)
    l3, log = _L3(), _Log()
    for name, leave in _HISTORY:
        leave(l3)
        if name == point:
            break
    original = _stamped()
    original.rows([_row(1, 10, _C), _row(2, 20, _C), _row(3, 30, _C)], list(_TYPES))
    name = write_delta_file(root, original, "load")
    (root / name).unlink()
    # as the hub's l3.load_files records a load: its reach, its file, its rows' one stamp as s_min, no s_max
    token = log.record(
        whole_table=True,
        prefixes=[dict(_PREFIX)],
        partition=dict(_PREFIX),
        delta_file=name,
        delta_file_unconfirmed=failed,
        s_min=_C,
    )
    recreator = DeltaRecreator([FollowedTable.of(_SCHEMA)], l3, log, recovery=_Recovery(), page_size=50, root=root)
    assert await recreator.recreate(_TABLE, name, token) == "recreated"
    return root / name


def _rebuilt_rows(path: Path) -> list[dict[str, Any]]:
    """the rebuilt file's rows, each every column, in key order; asserts it holds no delete marker."""
    table = read_volume_file(path)
    rows = sorted(table.to_pylist(), key=lambda row: (row["state"], row["geo_id"]))
    assert not any(row[_DELETED] for row in rows), "a load's rebuild reads no key by key: no delete marker"
    return [{name: row[name] for name in _TYPES} for row in rows]


def _variant(root: Path, rows: Sequence[Mapping[str, Any]], *, rule: bool) -> DeltaTable:
    """the rebuilt file as the writer writes it with the rule ON (the reach clear stamped C) or OFF (unstamped)."""
    delta = _stamped()
    delta.clears([dict(_PREFIX)], epoch=_C if rule else None)
    if rows:
        delta.rows(list(rows), list(_TYPES))
    written = write_delta_file(root, delta, "rebuilt-on" if rule else "rebuilt-off")
    table = read_delta_table(root / written, table=_TABLE)
    assert table.stamped == rule
    return table


# -- the copy, in its two modes -----------------------------------------------------------------------------------------


def _held_of(rows: Mapping[tuple[str, int], tuple[int, int]]) -> Any:
    return pa.Table.from_pylist(
        [_row(geo, votes, epoch) for (_, geo), (votes, epoch) in sorted(rows.items())],
        schema=pa.schema(list(_TYPES.items())),
    )


def _rows_of(held: HeldDeltaRows) -> dict[tuple[str, int], tuple[int, int]]:
    table, _ = held.rows()
    return {(row["state"], row["geo_id"]): (row["votes"], row[EPOCH_COLUMN]) for row in table.to_pylist()}


def _fork(held: HeldDeltaRows) -> HeldDeltaRows:
    """an independent copy of one pass's state: its arrays copied, its Arrow columns (replaced whole, never changed in
    place) shared."""
    twin = copy.copy(held)
    for name, value in vars(held).items():
        if isinstance(value, np.ndarray):
            setattr(twin, name, value.copy())
    return twin


def _pass_state(held: HeldDeltaRows) -> tuple[Any, ...]:
    """what decides one pass's next steps: its held rows, and every per-key array it keeps (held flags, floors, drops)."""
    arrays = tuple(
        sorted((name, value.tobytes()) for name, value in vars(held).items() if isinstance(value, np.ndarray))
    )
    return (tuple(sorted(_rows_of(held).items())), arrays)


class _OnePass:
    """every file of an order applied in one pass of the copy's merge: one ``HeldDeltaRows``."""

    def __init__(self, start: Mapping[tuple[str, int], tuple[int, int]]) -> None:
        held = HeldDeltaRows(_KEY, _TEXTS, _TYPES)
        held.hold(_held_of(start))
        self.start = held

    @staticmethod
    def key(state: HeldDeltaRows) -> tuple[Any, ...]:
        return _pass_state(state)

    @staticmethod
    def step(state: HeldDeltaRows, file: DeltaTable) -> HeldDeltaRows:
        after = _fork(state)
        after.apply(file, _ALL)
        return after

    @staticmethod
    def rows(state: HeldDeltaRows) -> dict[tuple[str, int], tuple[int, int]]:
        return _rows_of(state)


class _PassAFile:
    """each file its own pass, as a late file comes in a later pass: the copy's merge job a file
    (``copy_key_work.merged_job``, the worker's), handed the copy's rows of the keys and, as the follower hands them,
    the table's record of recent deletes (plain) and the record's entries for the keys, which seed the pass's floors;
    the record takes the record rows the job hands back (judged, and unjudged: an entry not above another of its key
    raises no floor).

    :param start: the copy's rows at the start
    :param files: by write id, each file's (delta-file root, name under it)
    """

    def __init__(self, start: Mapping[tuple[str, int], tuple[int, int]], files: Mapping[str, tuple[Path, str]]) -> None:
        self.start = (dict(start), _RECORD.schema.empty_table())
        self.files = files
        # by write id, the keys its pass takes and the pass's epoch plan, worked out once
        self.passes: dict[str, tuple[list[tuple[str, int]], Any]] = {}

    def _pass(self, file: DeltaTable) -> tuple[list[tuple[str, int]], Any]:
        """the keys a file's pass takes, as its record names them (every key under a prefix it clears, else each key
        it holds a row or delete marker of), and the pass's one epoch plan: every one of them heard at it."""
        if file.write not in self.passes:
            if file.prefixes is not None and file.prefixes.num_rows:
                keys = list(_KEYS)
            else:
                held = set(
                    zip(file.rows.column("state").to_pylist(), file.rows.column("geo_id").to_pylist(), strict=True)
                )
                keys = [key for key in _KEYS if key in held]
            pairs = pa.table({"__epoch": ["a:1"] * len(keys), "__at": pa.array(range(len(keys)), pa.int64())})
            self.passes[file.write] = (keys, as_the_pool(epoch_plan_job, ipc_bytes(pairs), len(keys)))
        return self.passes[file.write]

    @staticmethod
    def key(state: tuple[Any, Any]) -> tuple[Any, ...]:
        rows, entries = state
        # a set: an entry's key columns past its depth are filled, never sorted on
        return (tuple(sorted(rows.items())), frozenset(tuple(entry.values()) for entry in entries.to_pylist()))

    def step(self, state: tuple[Any, Any], file: DeltaTable) -> tuple[Any, Any]:
        rows, entries = state
        root, name = self.files[file.write]
        keys, plan = self._pass(file)
        texts = pa.table({"state": [state for state, _ in keys], "geo_id": [str(geo) for _, geo in keys]})
        wait, after, *_, kept, unjudged = merged_answer(
            as_the_pool(
                merged_job,
                _TABLE,
                _KEY,
                frozenset(),
                ipc_bytes(texts),
                ipc_bytes(_held_of({key: rows[key] for key in keys if key in rows})),
                plan,
                (("a:1", name),),
                (),
                str(root),
                b"",
                _RECORD.plain(),
                ipc_bytes(entries) if entries.num_rows else b"",
            )
        )
        assert wait is None, wait
        # the pass's keys take the job's rows; every other key keeps the copy's
        held = {key: row for key, row in rows.items() if key not in keys}
        held.update({(row["state"], row["geo_id"]): (row["votes"], row[EPOCH_COLUMN]) for row in after.to_pylist()})
        new = [page for page in (kept, unjudged) if page is not None and page.num_rows]
        return held, pa.concat_tables([entries, *new]) if new else entries

    @staticmethod
    def rows(state: tuple[Any, Any]) -> dict[tuple[str, int], tuple[int, int]]:
        return dict(state[0])


def _orders(
    mode: Any, files: Mapping[str, DeltaTable]
) -> tuple[int, list[tuple[tuple[str, ...], dict[tuple[str, int], tuple[int, int]]]]]:
    """apply EVERY permutation of ``files`` to the copy's start, file by file; answer how many orders ran and each
    that ended other than L3's end (the order, and what the copy held). Each distinct (state, file) is applied once."""
    # every state reached is kept alive here (the start, and each value of ``seen``), so an id names one state
    seen: dict[tuple[Any, str], Any] = {}
    taken: dict[tuple[int, str], Any] = {}
    wrong: list[tuple[tuple[str, ...], dict[tuple[str, int], tuple[int, int]]]] = []
    count = 0
    for order in itertools.permutations(sorted(files)):
        count += 1
        state = mode.start
        for name in order:
            at = (id(state), name)
            if at not in taken:
                # states equal in what decides their next steps share their successors
                remembered = (mode.key(state), name)
                if remembered not in seen:
                    seen[remembered] = mode.step(state, files[name])
                taken[at] = seen[remembered]
            state = taken[at]
        held = mode.rows(state)
        if held != _END:
            wrong.append((order, held))
    return count, wrong


#: the copy's held starts: empty, and the state before the load (the earlier commit applied)
_STARTS: dict[str, dict[tuple[str, int], tuple[int, int]]] = {
    "empty": {},
    "before_the_load": {("IL", 1): (1, _EARLIER), ("IL", 4): (4, _EARLIER)},
}


def _on_volume(root: Path, file: DeltaTable) -> tuple[Path, str]:
    """where a file read from ``root`` lies: the root, and its name under it as an epoch record names it."""
    (path,) = (root / _TABLE).glob(f"{file.write}.*")
    return root, path.relative_to(root).as_posix()


async def _harness(root: Path) -> dict[tuple[str, bool], tuple[int, list[Any]]]:
    """run every point, start, mode and order for both variants; answer (mode, rule) -> (orders run, orders wrong,
    each with its point and start)."""
    ordinary = _ordinary_files(root / "ordinary")
    results: dict[tuple[str, bool], tuple[int, list[Any]]] = {}
    for point in _POINTS:
        lost = await _rebuilt(root / point / "recreate", point, failed=False)
        confirmed = await _rebuilt(root / point / "confirm-lost", point, failed=True)
        rows = _rebuilt_rows(lost)
        assert _rebuilt_rows(confirmed) == rows, f"both rebuild paths re-land the same rows at {point}"
        for rule in (True, False):
            rebuilt = _variant(root / point / "variants", rows, rule=rule)
            for start_name, start in _STARTS.items():
                files = {name: file for name, file in ordinary.items() if start_name == "empty" or name != "earlier"}
                files["rebuilt"] = rebuilt
                on_volume = {
                    file.write: _on_volume(root / point / "variants" if name == "rebuilt" else root / "ordinary", file)
                    for name, file in files.items()
                }
                for mode_name, mode in (("one_pass", _OnePass(start)), ("pass_a_file", _PassAFile(start, on_volume))):
                    # tens of thousands of orders a mode: seconds of CPU, walked off the loop (the stall limit)
                    count, wrong = await asyncio.to_thread(_orders, mode, files)
                    before = results.get((mode_name, rule), (0, []))
                    results[(mode_name, rule)] = (
                        before[0] + count,
                        before[1] + [(point, start_name, order, held) for order, held in wrong],
                    )
    return results


def _smallest(wrong: Sequence[Any]) -> str:
    """the first wrong order (fewest files, then in name order), in full."""
    point, start, order, held = min(wrong, key=lambda case: (len(case[2]), case[2], case[0], case[1]))
    return f"rebuilt after {point}, held start {start}, order {order}: the copy held {held}, L3 holds {_END}"


async def test_the_rebuilt_load_files_rows_re_land_l3s_live_rows_at_each_point(tmp_path: Path) -> None:
    """Flips if the rebuild of a load's lost rows file at a point of the history does not re-land exactly the rows L3
    holds live under the prefix then, at their own epochs (later commits' rows among them), or reads a key by key (a
    delete marker): the harness's files would not be the real rebuild's. The last point's rows are L3's end."""
    expected = {
        "load": {1: (10, _C), 2: (20, _C), 3: (30, _C), 4: (4, _EARLIER)},
        "upsert_load_key": {1: (10, _C), 2: (21, _UPSERT_LOAD_KEY), 3: (30, _C), 4: (4, _EARLIER)},
        "deletes": {1: (10, _C), 2: (21, _UPSERT_LOAD_KEY)},
        "run_delete": {},
        "second_load": {1: (100, _SECOND_ROWS), 7: (700, _SECOND_ROWS)},
        "upsert_new_key": {1: (100, _SECOND_ROWS), 7: (700, _SECOND_ROWS), 6: (60, _UPSERT_NEW_KEY)},
    }
    for point in _POINTS:
        rows = _rebuilt_rows(await _rebuilt(tmp_path / point, point, failed=False))
        assert {row["geo_id"]: (row["votes"], row[EPOCH_COLUMN]) for row in rows} == expected[point], point
    assert {("IL", geo): held for geo, held in expected[_POINTS[-1]].items()} == _END


async def test_a_load_files_rebuilt_clear_stamped_with_the_loads_stamp_leaves_the_copy_equal_to_l3_in_every_order(
    tmp_path: Path,
) -> None:
    """Flips if ANY order of applying the load's rebuilt file (its reach clear stamped with the load's stamp C), built
    at any point of the history, against every other commit's file, from an empty copy or one holding the state before
    the load, in one pass or a pass a file, ends with the copy's rows under the prefix other than L3's live rows at the
    end (values and row epochs). The owner's condition on the ruling: a failing order goes back to the owner, the rule
    never bent to pass it. Also pins the count of orders run, and that the fallback (the file unstamped) gets orders
    wrong, the evidence for the change."""
    results = await _harness(tmp_path)

    on = {mode: results[(mode, True)] for mode in ("one_pass", "pass_a_file")}
    off = {mode: results[(mode, False)] for mode in ("one_pass", "pass_a_file")}
    per_mode = len(_POINTS) * (5040 + 720)
    assert {mode: count for mode, (count, _) in on.items()} == {"one_pass": per_mode, "pass_a_file": per_mode}
    assert {mode: count for mode, (count, _) in off.items()} == {"one_pass": per_mode, "pass_a_file": per_mode}
    wrong_on = [case for _, cases in on.values() for case in cases]
    wrong_off = {mode: len(cases) for mode, (_, cases) in off.items()}
    print(  # noqa: T201 - the harness's tally, read with -s: the evidence the report names
        f"load stamp orders: {2 * per_mode} orders a variant; rule on wrong: {len(wrong_on)}; "
        f"rule off (fallback) wrong: {wrong_off}"
    )
    assert not wrong_on, f"{len(wrong_on)} orders wrong with the rule on; smallest: {_smallest(wrong_on)}"
    assert sum(wrong_off.values()) > 0, "the unstamped fallback gets no order wrong: no evidence for the change"


# -- what the writer itself writes (with the rule's source change) -------------------------------------------------------


@pytest.mark.parametrize("point", _POINTS)
async def test_the_writer_stamps_a_load_files_reach_clear_with_the_loads_stamp_exactly_where_it_can_tell(
    tmp_path: Path, point: str
) -> None:
    """Flips if the writer's rebuild of a load request's lost rows file does not write the harness's rule-ON file
    (reach clear stamped with the record's ``s_min``, the load's one stamp; the file stamped) where it can tell the
    record is a load's, or claims a stamp where it cannot: ``_confirm_lost`` (an unconfirmed file is named only on a
    load's record) stamps at every point; ``_recreate`` (a confirmed load's record has the form of a released writer's
    run delete) stamps only while no run marker of the prefix is at or above the load's stamp, so not once the run
    delete or the second load's replace is in L3."""
    later_marker = _POINTS.index(point) >= _POINTS.index("run_delete")
    for failed in (False, True):
        path = await _rebuilt(tmp_path / ("confirm-lost" if failed else "recreate"), point, failed=failed)
        table = read_delta_table(path, table=_TABLE)
        if failed or not later_marker:
            assert table.stamped, (point, failed)
            stamps = file_prefix_epochs(read_volume_file(path).schema)
            assert stamps is not None and stamps.to_pylist() == [_C], (point, failed)
        else:
            assert not table.stamped, (point, failed)


async def test_a_released_writers_run_delete_record_of_the_same_form_stays_unstamped(tmp_path: Path) -> None:
    """Flips if a record of a released writer's transaction (whole table, a prefix, ``s_min``, no ``s_max``: every
    0.96 release) is rebuilt with its clear stamped at its ``s_min``: its run marker lies above ``s_min`` (the
    transaction wrote another table first), and a clear stamped lower keeps held rows the delete hid."""
    l3, log = _L3(), _Log()
    l3.version(1, 1, _EARLIER)
    l3.marker(_C + 3)
    delta = _stamped()
    delta.clears([dict(_PREFIX)], epoch=_C + 3)
    name = write_delta_file(tmp_path, delta, "run-delete")
    (tmp_path / name).unlink()
    token = log.record(whole_table=True, prefixes=[dict(_PREFIX)], delta_file=name, s_min=_C)
    recreator = DeltaRecreator([FollowedTable.of(_SCHEMA)], l3, log, recovery=_Recovery(), page_size=50, root=tmp_path)

    assert await recreator.recreate(_TABLE, name, token) == "recreated"

    assert not read_delta_table(tmp_path / name, table=_TABLE).stamped
