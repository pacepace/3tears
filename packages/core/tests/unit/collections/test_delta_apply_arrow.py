"""A delta file is applied as Arrow, a column at a time (``HeldDeltaRows``), never as Python rows (0.95.0 copy audit,
P0 memory): exactly as ``apply_delta_row`` applies each change, and in bounded memory at real size.

The copy turned every file into Python rows (``to_pylist``, about ten times its Arrow: 291 MB for 200,000 rows of 15
text columns) and kept each epoch's through the pass. The contract this pins:

- the result equals ``apply_delta_row`` applied change by change, key by key, for any mix of held and new keys,
  upserts that set every column or some, deletes, several changes of a key in one file, cleared prefixes, and several
  files in order (a property test);
- a key the file neither changes nor clears is answered, never guessed;
- a pass of a 200,000-row, 15-column file builds no Python row: its Python allocations stay a small fraction of the
  rows' Arrow, and the result is the old apply's.
"""

from __future__ import annotations

import tracemalloc
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

pa = pytest.importorskip("pyarrow")
np = pytest.importorskip("numpy")

from threetears.core.collections.delta_files import (  # noqa: E402
    DeltaChange,
    HeldDeltaRows,
    TableDelta,
    read_delta_table,
    under_prefix,
    write_delta_file,
)
from packages.core.tests.copy_workers_support import as_the_pool  # noqa: E402
from threetears.core.arrow_keys import PREFIX_WIDTH  # noqa: E402
from threetears.core.collections.copy_key_work import (  # noqa: E402
    PlainRecord,
    RecordSpec,
    epoch_plan_job,
    from_ipc,
    ipc_bytes,
    merged_answer,
    merged_job,
    record_rows,
)
from threetears.core.ddl.row_epoch import epoch_wall_ms  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.testing.delta_files import apply_delta_key, apply_delta_row, read_delta_file

_KEY = ("state", "geo_id")
_NAMES = ("state", "geo_id", "votes", "note", "kind")
_TYPES = {"state": pa.string(), "geo_id": pa.int64(), "votes": pa.int64(), "note": pa.string(), "kind": pa.string()}
_STATES = ("VA", "IL")
_SETS = (list(_NAMES), ["state", "geo_id", "votes"], ["state", "geo_id", "note", "kind"], ["state", "geo_id"])


def _of_key(changes: Sequence[DeltaChange], prefixes: Sequence[Mapping[str, str]], key: tuple[str, ...]) -> Any:
    """a key's changes in a file as the copy took them before (``_FileChanges.of_key``): a delete first when a prefix
    the file clears holds it; None when the file neither changes nor clears it."""
    mine = [change for change in changes if (str(change.row["state"]), str(change.row["geo_id"])) == key]
    named = dict(zip(_KEY, key, strict=True))
    if prefixes and under_prefix(named, prefixes):
        return [DeltaChange(row=named, deleted=True, written=frozenset()), *mine]
    return mine or None


_change = st.tuples(
    st.sampled_from(_STATES),
    st.integers(0, 7),
    st.booleans(),
    st.sampled_from(range(len(_SETS))),
    st.integers(0, 99),
    st.sampled_from(["a", "b", None]),
)
#: a prefix a file clears: a state (the key's first column), or a state and a geo id (both, the integer typed as the
#: file holds it): a copy matches each width's typed prefixes against its keys
_prefix = st.one_of(
    st.sampled_from(_STATES).map(lambda state: {"state": state}),
    st.tuples(st.sampled_from(_STATES), st.integers(0, 7)).map(lambda pair: {"state": pair[0], "geo_id": pair[1]}),
)
_file = st.tuples(st.lists(_prefix, max_size=2), st.lists(_change, max_size=12))


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    held=st.dictionaries(
        st.tuples(st.sampled_from(_STATES), st.integers(0, 7)), st.tuples(st.integers(0, 9), st.text(max_size=3))
    ),
    files=st.lists(_file, min_size=1, max_size=4),
    reach=st.lists(st.booleans(), min_size=16, max_size=16),
)
def test_the_arrow_apply_is_apply_delta_row_key_by_key(
    tmp_path: Path, held: dict[tuple[str, int], tuple[int, str]], files: list[Any], reach: list[bool]
) -> None:
    """Flips if the Arrow apply differs from apply_delta_row on any key, for any mix of held and new keys, full and
    partial upserts, deletes, a key's several changes in one file, cleared prefixes and files in order; or if a key the
    file neither changes nor clears is not answered as such (the old of_key's None)."""
    keys = [(state, str(geo)) for state in _STATES for geo in range(8)]
    rows = HeldDeltaRows(_KEY, keys, _TYPES)
    held_rows = [
        {"state": s, "geo_id": g, "votes": v, "note": n, "kind": "held", "extra": 1} for (s, g), (v, n) in held.items()
    ]
    rows.hold(pa.Table.from_pylist(held_rows, schema=pa.schema([*_TYPES.items(), ("extra", pa.int64())])))
    old: dict[tuple[str, ...], dict[str, Any] | None] = {
        (s, str(g)): {"state": s, "geo_id": g, "votes": v, "note": n, "kind": "held"} for (s, g), (v, n) in held.items()
    }
    positions = [at for at, inside in enumerate(reach) if inside]
    for index, (cleared, changes) in enumerate(files):
        delta = TableDelta(name="results", types=_TYPES, key=_KEY)
        delta.clears(cleared)
        for state, geo, deleted, written, votes, note in changes:
            if deleted:
                delta.deletes([(state, geo)])
            else:
                row = {"state": state, "geo_id": geo, "votes": votes, "note": note, "kind": f"f{index}"}
                delta.rows([row], _SETS[written])
        name = write_delta_file(tmp_path, delta, f"w{index}")
        python = read_delta_file(tmp_path / name)
        missing = rows.apply(read_delta_table(tmp_path / name), np.array(positions, dtype=np.int64))
        expected_missing = []
        for at in positions:
            key = keys[at]
            of = _of_key(python.changes, python.prefixes, key)
            if of is None:
                expected_missing.append(at)
                continue
            merged = old.get(key)
            for change in of:
                after = apply_delta_row(merged, change)
                merged = None if after is None else {column: after.get(column) for column in _NAMES}
            old[key] = merged
        assert sorted(missing.tolist()) == expected_missing
    table, at = rows.rows()
    got = {keys[position]: row for position, row in zip(at.tolist(), table.to_pylist(), strict=True)}
    assert got == {key: row for key, row in old.items() if row is not None}


#: a table whose rows carry their L3 row epoch (``ddl/row_epoch.EPOCH_COLUMN``), as every reports delta-file table's do
_STAMPED_TYPES = {"state": pa.string(), "geo_id": pa.int64(), "votes": pa.int64(), "epoch": pa.int64()}


def _stamped_file(tmp_path: Path, write: str, rows: Sequence[tuple[str, int, int, int | None]], written: Any) -> Any:
    delta = TableDelta(name="results", types=_STAMPED_TYPES, key=_KEY)
    delta.rows([{"state": s, "geo_id": g, "votes": v, "epoch": e} for s, g, v, e in rows], written)
    return read_delta_table(tmp_path / write_delta_file(tmp_path, delta, write))


def _stamped_held(
    rows: Sequence[tuple[str, int, int, int | None]], types: Mapping[str, Any] = _STAMPED_TYPES
) -> HeldDeltaRows:
    held = HeldDeltaRows(_KEY, [(s, str(g)) for s, g, _, _ in rows], types)
    named = ("state", "geo_id", "votes", "epoch")
    held.hold(
        pa.Table.from_pylist(
            [{name: value for name, value in zip(named, row, strict=True) if name in types} for row in rows],
            schema=pa.schema(list(types.items())),
        )
    )
    return held


def _held_now(rows: HeldDeltaRows) -> list[dict[str, Any]]:
    table, _ = rows.rows()
    held: list[dict[str, Any]] = table.to_pylist()
    return held


def test_a_held_key_rewritten_by_a_partial_write_takes_the_new_rows_epoch(tmp_path: Path) -> None:
    """Flips if a held key keeps its first row epoch when a later file rewrites it with a write that set some columns
    only: ``epoch`` is immutable on versioned tables, so it is never in a write's set, yet every write leaves a new
    version at its own epoch in L3 (reports design-delta-save-overlaps-the-copy.md, 2026-12-05, gap 3)."""
    rows = _stamped_held([("VA", 1, 10, 5)])
    rows.apply(_stamped_file(tmp_path, "w1", [("VA", 1, 11, 9)], ["state", "geo_id", "votes"]), np.array([0]))
    assert _held_now(rows) == [{"state": "VA", "geo_id": 1, "votes": 11, "epoch": 9}]


def test_a_file_row_older_than_the_held_row_is_turned_away_and_one_at_or_above_it_applies(tmp_path: Path) -> None:
    """Flips if a file row whose row epoch is below the held row's replaces it (the owner's ruling of 2026-12-04:
    readers keep the row that is actually newer, as L3 does), or one at or above it does not (equal is the same
    version: idempotent). A row turned away is still the file's word on the key, never a key the file lacks."""
    rows = _stamped_held([("VA", 1, 20, 20), ("VA", 2, 12, 12), ("VA", 3, 15, 15)])
    missing = rows.apply(
        _stamped_file(tmp_path, "w1", [("VA", 1, 99, 12), ("VA", 2, 98, 20), ("VA", 3, 97, 15)], list(_STAMPED_TYPES)),
        np.array([0, 1, 2]),
    )
    assert len(missing) == 0
    assert _held_now(rows) == [
        {"state": "VA", "geo_id": 1, "votes": 20, "epoch": 20},
        {"state": "VA", "geo_id": 2, "votes": 98, "epoch": 20},
        {"state": "VA", "geo_id": 3, "votes": 97, "epoch": 15},
    ]
    assert (rows.compared, rows.applied) == (3, 2)


def test_with_no_row_epoch_on_either_side_the_later_file_wins_as_before(tmp_path: Path) -> None:
    """Flips if a file row is turned away when the held row or the file row has no row epoch to compare (a null, or a
    table or part holding no ``epoch`` column: old parts, a copy that does not hold it): the file row then wins, as
    every applier did before (the fallback, 2026-12-05)."""
    unstamped = {"state": pa.string(), "geo_id": pa.int64(), "votes": pa.int64()}
    no_column = _stamped_held([("VA", 1, 20, None)], unstamped)
    no_column.apply(_stamped_file(tmp_path, "a", [("VA", 1, 99, 12)], list(_STAMPED_TYPES)), np.array([0]))
    assert _held_now(no_column) == [{"state": "VA", "geo_id": 1, "votes": 99}]
    held_null = _stamped_held([("VA", 1, 20, None)])
    held_null.apply(_stamped_file(tmp_path, "b", [("VA", 1, 99, 12)], list(_STAMPED_TYPES)), np.array([0]))
    assert _held_now(held_null) == [{"state": "VA", "geo_id": 1, "votes": 99, "epoch": 12}]
    file_null = _stamped_held([("VA", 1, 20, 20)])
    file_null.apply(_stamped_file(tmp_path, "c", [("VA", 1, 99, None)], list(_STAMPED_TYPES)), np.array([0]))
    # the row applied is of an unknown version: its epoch is the file's null, never the held row's 20 beside its values
    assert _held_now(file_null) == [{"state": "VA", "geo_id": 1, "votes": 99, "epoch": None}]
    delta = TableDelta(name="results", types=unstamped, key=_KEY)
    delta.rows([{"state": "VA", "geo_id": 1, "votes": 99}], list(unstamped))
    file_lacks = _stamped_held([("VA", 1, 20, 20)])
    file_lacks.apply(read_delta_table(tmp_path / write_delta_file(tmp_path, delta, "d")), np.array([0]))
    assert _held_now(file_lacks) == [{"state": "VA", "geo_id": 1, "votes": 99, "epoch": None}]
    # compared only where both sides hold the column: a null there compares as unknown, and the file row applies
    assert [rows.compared for rows in (no_column, held_null, file_null, file_lacks)] == [0, 1, 1, 0]


def test_a_delete_keeps_the_order_of_the_files_whatever_the_held_rows_epoch(tmp_path: Path) -> None:
    """Flips if a delete marker of a file that claims no stamps is held to the row epoch rule: such a marker carries
    no epoch it vouches for (every file written before the stamps, a recreated or confirmed one), so it applies in file
    order, as before (the stamped markers' rule: the tests below, 2026-12-05)."""
    rows = _stamped_held([("VA", 1, 20, 20)])
    delta = TableDelta(name="results", types=_STAMPED_TYPES, key=_KEY)
    delta.deletes([("VA", 1)])
    rows.apply(read_delta_table(tmp_path / write_delta_file(tmp_path, delta, "w1")), np.array([0]))
    assert _held_now(rows) == []


# -- the stamps of deletes and clears (build-order step 6, 2026-12-05) -------------------------------------------------


def _file_of(
    tmp_path: Path,
    write: str,
    *,
    stamps: bool = True,
    clears: Sequence[tuple[Mapping[str, Any], int | None]] = (),
    deletes: Sequence[tuple[tuple[str, int], int | None]] = (),
    rows: Sequence[tuple[str, int, int, int | None]] = (),
    copy_clears: Sequence[Mapping[str, Any]] = (),
    copy_stamp: int | None = None,
) -> Any:
    """a file of a table holding the row epoch, as its writer saved it: its clears (each with its stamp) first, its
    rows, its deletes (each with its epoch), and its copy-only clears stamped with ``copy_stamp``. A writer that does
    not stamp (``stamps=False``: an older writer's, a recreated or confirmed file's) claims none."""
    delta = _tabled(
        stamps=stamps, clears=clears, deletes=deletes, rows=rows, copy_clears=copy_clears, copy_stamp=copy_stamp
    )
    return read_delta_table(tmp_path / write_delta_file(tmp_path, delta, write))


def _tabled(
    *,
    stamps: bool = True,
    clears: Sequence[tuple[Mapping[str, Any], int | None]] = (),
    deletes: Sequence[tuple[tuple[str, int], int | None]] = (),
    rows: Sequence[tuple[str, int, int, int | None]] = (),
    copy_clears: Sequence[Mapping[str, Any]] = (),
    copy_stamp: int | None = None,
) -> Any:
    """:func:`_file_of`'s delta, unwritten."""
    delta = TableDelta(name="results", types=_STAMPED_TYPES, key=_KEY, stamps=stamps)
    for prefix, stamp in clears:
        delta.clears([prefix], epoch=stamp)
    if rows:
        delta.rows(
            [{"state": s, "geo_id": g, "votes": v, "epoch": e} for s, g, v, e in rows], ["state", "geo_id", "votes"]
        )
    for key, epoch in deletes:
        delta.deletes([key], epoch=epoch)
    if copy_clears:
        delta.copy_clears(copy_clears)
        if copy_stamp is not None:
            delta.stamp_copy_clears(copy_stamp)
    return delta


#: row epochs and stamps from a small range, so ties and every order between a row, a delete and a clear occur
_epoch = st.integers(0, 6)
#: a change of a key: its state and geo, whether a delete, whether a partial upsert, its votes, a row's epoch (or
#: none: an older writer's row) and a delete marker's epoch (a stamping writer names every one; the file's ``stamps``
#: says whether it claims them)
_stamped_change = st.tuples(
    st.sampled_from(_STATES),
    st.integers(0, 3),
    st.booleans(),
    st.booleans(),
    st.integers(0, 99),
    st.one_of(_epoch, _epoch, _epoch, st.none()),
    _epoch,
)
_stamped_prefix = st.one_of(
    st.sampled_from(_STATES).map(lambda state: {"state": state}),
    st.tuples(st.sampled_from(_STATES), st.integers(0, 3)).map(lambda pair: {"state": pair[0], "geo_id": pair[1]}),
)
_stamped_file_parts = st.tuples(
    st.booleans(),
    st.lists(st.tuples(_stamped_prefix, _epoch), max_size=2),
    st.lists(_stamped_change, min_size=2, max_size=10),
    st.one_of(st.none(), st.tuples(_stamped_prefix, _epoch)),
)


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    held=st.dictionaries(
        st.tuples(st.sampled_from(_STATES), st.integers(0, 3)),
        st.tuples(st.integers(0, 9), st.one_of(_epoch, _epoch, _epoch, st.none())),
        min_size=4,
    ),
    files=st.lists(_stamped_file_parts, min_size=2, max_size=4),
    reach=st.lists(st.booleans(), min_size=8, max_size=8),
)
def test_the_arrow_apply_keeps_the_newer_row_exactly_as_apply_delta_key(
    tmp_path: Path, held: dict[tuple[str, int], tuple[int, int | None]], files: list[Any], reach: list[bool]
) -> None:
    """Flips if the Arrow apply of rows holding the row epoch differs from the reference ``apply_delta_key`` on any key,
    for files in one pass that are stamped or not, rows and deletes with or without an epoch, full and partial
    upserts, a key's several changes in a file, clears and copy-only clears with stamps, held rows with or without an
    epoch, and keys some files do not reach; or if a key a file neither changes nor clears is not answered as such."""
    keys = [(state, str(geo)) for state in _STATES for geo in range(4)]
    rows = HeldDeltaRows(_KEY, keys, _STAMPED_TYPES)
    rows.hold(
        pa.Table.from_pylist(
            [{"state": s, "geo_id": g, "votes": v, "epoch": e} for (s, g), (v, e) in held.items()],
            schema=pa.schema(list(_STAMPED_TYPES.items())),
        )
    )
    old: dict[tuple[str, ...], dict[str, Any] | None] = {
        (s, str(g)): {"state": s, "geo_id": g, "votes": v, "epoch": e} for (s, g), (v, e) in held.items()
    }
    floors: dict[tuple[str, ...], int | None] = {}
    positions = [at for at, inside in enumerate(reach) if inside]
    for index, (stamps, cleared, changes, copy_clear) in enumerate(files):
        delta = TableDelta(name="results", types=_STAMPED_TYPES, key=_KEY, stamps=stamps)
        for prefix, stamp in cleared:
            delta.clears([prefix], epoch=stamp)
        for state, geo, deleted, partial, votes, epoch, marked in changes:
            if deleted:
                delta.deletes([(state, geo)], epoch=marked)
            else:
                row = {"state": state, "geo_id": geo, "votes": votes, "epoch": epoch}
                delta.rows([row], ["state", "geo_id"] if partial else ["state", "geo_id", "votes"])
        if copy_clear is not None:
            delta.copy_clears([copy_clear[0]])
            delta.stamp_copy_clears(copy_clear[1])
        name = write_delta_file(tmp_path, delta, f"w{index}")
        python = read_delta_file(tmp_path / name)
        missing = rows.apply(read_delta_table(tmp_path / name), np.array(positions, dtype=np.int64))
        stamps_of = python.prefix_epochs or (None,) * len(python.prefixes)
        expected_missing = []
        for at in positions:
            key = keys[at]
            named = dict(zip(_KEY, key, strict=True))
            mine = [change for change in python.changes if (str(change.row["state"]), str(change.row["geo_id"])) == key]
            reaching = [
                (stamp, place in python.copy_only)
                for place, (prefix, stamp) in enumerate(zip(python.prefixes, stamps_of, strict=True))
                if under_prefix(named, [prefix])
            ]
            if not mine and not reaching:
                expected_missing.append(at)
                continue
            old[key], floors[key] = apply_delta_key(
                old.get(key), floors.get(key), mine, reaching, stamped=python.stamped, epochs=True
            )
        assert sorted(missing.tolist()) == expected_missing
    table, at = rows.rows()
    got = {keys[position]: row for position, row in zip(at.tolist(), table.to_pylist(), strict=True)}
    assert got == {key: row for key, row in old.items() if row is not None}


def _everyone(rows: HeldDeltaRows, count: int, *files: Any) -> list[int]:
    """apply each file in turn to all ``count`` keys (a fold's reach, one pass); each file's missing keys."""
    return [len(rows.apply(delta, np.arange(count, dtype=np.int64))) for delta in files]


def _votes(rows: HeldDeltaRows) -> dict[tuple[str, int], tuple[int, int | None]]:
    return {(row["state"], row["geo_id"]): (row["votes"], row["epoch"]) for row in _held_now(rows)}


def test_a_late_older_delete_does_not_remove_a_newer_held_row(tmp_path: Path) -> None:
    """Flips if a stamped delete marker older than the held row removes it: L3 holds the newest version of a key, and
    a gone version at 12 is older than the row written at 20, so the row is live there (2026-12-05, step 6). A delete
    turned away is still the file's word on the key, never a key the file lacks."""
    rows = _stamped_held([("VA", 1, 20, 20)])
    missing = _everyone(rows, 1, _file_of(tmp_path, "w1", deletes=[(("VA", 1), 12)]))
    assert missing == [0]
    assert _votes(rows) == {("VA", 1): (20, 20)}
    assert (rows.compared, rows.turned_away, rows.applied) == (1, 1, 0)


def test_a_newer_delete_removes_an_older_held_row_and_one_at_its_epoch(tmp_path: Path) -> None:
    """Flips if a stamped delete at or above the held row's epoch leaves it: newer deletes remove, as every file did
    before; equal applies by the file's order, as an equal upsert does."""
    rows = _stamped_held([("VA", 1, 12, 12), ("VA", 2, 20, 20)])
    _everyone(rows, 2, _file_of(tmp_path, "w1", deletes=[(("VA", 1), 20), (("VA", 2), 20)]))
    assert _votes(rows) == {}
    assert (rows.compared, rows.turned_away, rows.applied) == (2, 0, 2)


def test_in_one_pass_a_late_upsert_older_than_a_delete_of_its_key_stays_deleted(tmp_path: Path) -> None:
    """Flips if, in one pass, a key deleted at 20 comes back with a late upsert stamped 12 (L3's gone version at 20 is
    newer, so the key is gone there), or an upsert at 25 after it does not apply. Held or not before the pass, alike.
    Only within one pass: the 20-minute record that remembers a delete between passes is build-order step 8."""
    rows = _stamped_held([("VA", 1, 5, 5), ("VA", 2, 5, 5)])
    deleted = _file_of(tmp_path, "w1", deletes=[(("VA", 1), 20), (("VA", 2), 20)])
    late = _file_of(tmp_path, "w2", rows=[("VA", 1, 12, 12), ("VA", 2, 12, 12)])
    _everyone(rows, 2, deleted, late)
    assert _votes(rows) == {}
    assert rows.turned_away == 2
    newer = _file_of(tmp_path, "w3", rows=[("VA", 1, 25, 25)])
    _everyone(rows, 2, newer)
    assert _votes(rows) == {("VA", 1): (25, 25)}


def test_a_key_not_held_deleted_then_upserted_late_in_one_pass_stays_deleted(tmp_path: Path) -> None:
    """Flips if the in-pass memory of a delete holds only for keys the pass held: a key the pass first meets as a
    delete at 20 and then as a late upsert at 12 is gone in L3 all the same."""
    rows = HeldDeltaRows(_KEY, [("VA", "1")], _STAMPED_TYPES)
    _everyone(
        rows,
        1,
        _file_of(tmp_path, "w1", deletes=[(("VA", 1), 20)]),
        _file_of(tmp_path, "w2", rows=[("VA", 1, 12, 12)]),
    )
    assert _votes(rows) == {}
    assert rows.turned_away == 1


def test_a_late_older_clear_leaves_newer_held_rows_under_its_prefix_and_removes_older_ones(tmp_path: Path) -> None:
    """Flips if a stamped prefix clear at 20 removes a held row at or above 20 (L3's run marker hides only rows
    strictly older than itself: a row at exactly its stamp stays), or leaves an older one; or touches a row outside
    its prefix. A held row the clear leaves is no key the file lacks."""
    rows = _stamped_held([("VA", 1, 25, 25), ("VA", 2, 20, 20), ("VA", 3, 12, 12), ("IL", 1, 5, 5)])
    missing = _everyone(rows, 4, _file_of(tmp_path, "w1", clears=[({"state": "VA"}, 20)]))
    assert missing == [1]  # IL 1 alone: neither changed nor cleared
    assert _votes(rows) == {("VA", 1): (25, 25), ("VA", 2): (20, 20), ("IL", 1): (5, 5)}
    assert rows.turned_away == 2


def test_in_one_pass_a_late_row_under_a_newer_clear_is_turned_away_and_one_at_or_above_its_stamp_applies(
    tmp_path: Path,
) -> None:
    """Flips if, in one pass, a row stamped 12 under a prefix cleared at 20 lands (L3 hides it under the run marker),
    or a row at exactly 20 or at 25 is turned away ("clears first, then rows"). A file's own rows under its own clear
    keep the order written."""
    rows = _stamped_held([("VA", 1, 5, 5), ("VA", 2, 5, 5), ("VA", 3, 5, 5), ("VA", 4, 5, 5)])
    cleared = _file_of(tmp_path, "w1", clears=[({"state": "VA"}, 20)], rows=[("VA", 4, 9, 9)])
    late = _file_of(tmp_path, "w2", rows=[("VA", 1, 12, 12), ("VA", 2, 20, 20), ("VA", 3, 25, 25)])
    _everyone(rows, 4, cleared, late)
    assert _votes(rows) == {("VA", 2): (20, 20), ("VA", 3): (25, 25), ("VA", 4): (9, 9)}
    assert rows.turned_away == 1


def test_a_copy_only_clear_removes_held_rows_at_or_below_its_stamp_and_leaves_rows_above_it(tmp_path: Path) -> None:
    """Flips if a copy-only clear stamped 20 (its commit's highest row epoch) leaves a held row at or below 20 or
    removes one above it (owner's ruling 2026-12-05: at or below); or if, later in the pass, a row at or below 20 under
    it lands or one above it is turned away."""
    rows = _stamped_held([("VA", 1, 19, 19), ("VA", 2, 20, 20), ("VA", 3, 21, 21), ("VA", 4, 5, 5), ("VA", 5, 5, 5)])
    dropped = _file_of(tmp_path, "w1", rows=[("IL", 1, 1, 20)], copy_clears=[{"state": "VA"}], copy_stamp=20)
    assert dropped.copy_prefixes is not None
    late = _file_of(tmp_path, "w2", rows=[("VA", 4, 20, 20), ("VA", 5, 21, 21)])
    _everyone(rows, 5, dropped)
    assert _votes(rows) == {("VA", 3): (21, 21)}
    _everyone(rows, 5, late)
    assert _votes(rows) == {("VA", 3): (21, 21), ("VA", 5): (21, 21)}


def test_unstamped_deletes_and_clears_and_epoch_less_held_rows_keep_the_order_of_the_files(tmp_path: Path) -> None:
    """Flips if a delete or a clear of a file that claims no stamps (an older writer's, a recreated or confirmed
    file's), or one met by a held row with no row epoch (a null, or a copy holding no ``epoch`` column), is held to the
    stamp rule rather than applied in the files' order as before; or if an unstamped delete or clear is remembered
    against a later row of the pass (the fallback stays for good, owner's ruling 2026-12-05)."""
    # an unstamped delete and clear remove newer held rows, as before
    rows = _stamped_held([("VA", 1, 20, 20), ("VA", 2, 25, 25), ("VA", 3, 5, 5)])
    _everyone(
        rows,
        3,
        _file_of(tmp_path, "u1", stamps=False, deletes=[(("VA", 1), 12)]),
        _file_of(tmp_path, "u2", stamps=False, clears=[({"state": "VA", "geo_id": 2}, 20)]),
    )
    assert _votes(rows) == {("VA", 3): (5, 5)}
    # and are not remembered: a later older row of the pass applies
    _everyone(rows, 3, _file_of(tmp_path, "u3", rows=[("VA", 1, 3, 3), ("VA", 2, 3, 3)]))
    assert _votes(rows) == {("VA", 1): (3, 3), ("VA", 2): (3, 3), ("VA", 3): (5, 5)}
    assert rows.turned_away == 0
    # a stamped delete and clear meeting held rows with no epoch apply by order
    nulls = _stamped_held([("VA", 1, 20, None), ("VA", 2, 25, None)])
    _everyone(
        nulls,
        2,
        _file_of(tmp_path, "s1", deletes=[(("VA", 1), 12)]),
        _file_of(tmp_path, "s2", clears=[({"state": "VA", "geo_id": 2}, 20)]),
    )
    assert _votes(nulls) == {}
    # a copy holding no epoch column: stamped deletes and clears apply by order, and nothing is remembered
    plain = {"state": pa.string(), "geo_id": pa.int64(), "votes": pa.int64()}
    no_column = _stamped_held([("VA", 1, 20, None), ("VA", 2, 25, None)], plain)
    _everyone(
        no_column,
        2,
        _file_of(tmp_path, "n1", deletes=[(("VA", 1), 12)]),
        _file_of(tmp_path, "n2", clears=[({"state": "VA", "geo_id": 2}, 30)]),
        _file_of(tmp_path, "n3", rows=[("VA", 2, 3, 3)]),
    )
    assert _held_now(no_column) == [{"state": "VA", "geo_id": 2, "votes": 3}]
    assert (no_column.compared, no_column.turned_away) == (0, 0)


# -- the record of recent deletes: what a pass applied (2026-12-05) ---------------------------------------------------

#: stamps in two wall minutes, as a writer draws them: an epoch's wall part above its logical bits
_MINUTE_A = 29_400_000
_MINUTE_B = _MINUTE_A + 3
_PER_MINUTE = 60_000 * ((1 << 62) // epoch_wall_ms(1 << 62))

#: the record of the stamped table (``SharedCopyBackend(records=)``'s columns): bucket, depth, its key, stamp, flag
_RECORD = RecordSpec(
    table="results",
    name="__record__results",
    schema=pa.schema(
        [
            pa.field("_3tears_bucket", pa.int64(), nullable=False),
            pa.field("_3tears_depth", pa.int32(), nullable=False),
            pa.field("state", pa.string(), nullable=False),
            pa.field("geo_id", pa.int64(), nullable=False),
            pa.field("_3tears_stamp", pa.int64(), nullable=False),
            pa.field("_3tears_copy_only", pa.bool_(), nullable=False),
        ]
    ),
    key=_KEY,
)


def _at(minute: int, logical: int) -> int:
    """an epoch in wall minute ``minute``."""
    return minute * _PER_MINUTE + logical


def _recording(rows: Sequence[tuple[str, int, int, int | None]]) -> HeldDeltaRows:
    """:func:`_stamped_held`, keeping the stamped deletes and clears the pass applies for the record."""
    held = HeldDeltaRows(_KEY, [(s, str(g)) for s, g, _, _ in rows], _STAMPED_TYPES, record=True)
    held.hold(
        pa.Table.from_pylist(
            [dict(zip(_STAMPED_TYPES, row, strict=True)) for row in rows],
            schema=pa.schema(list(_STAMPED_TYPES.items())),
        )
    )
    return held


def _record_of(rows: HeldDeltaRows) -> list[tuple[Any, ...]]:
    """the record rows the pass's kept entries make, as the merge's worker makes them, in key order."""
    entries = rows.recorded()
    if not entries.num_rows:
        return []
    page = record_rows(
        _RECORD, entries.select([*_KEY, PREFIX_WIDTH]), entries["_3tears_stamp"], entries["_3tears_copy_only"]
    )
    return sorted(tuple(row.values()) for row in page.to_pylist())


def test_a_stamped_delete_applied_in_a_pass_is_recorded_in_its_minute_with_its_stamp(tmp_path: Path) -> None:
    """Flips if a stamped key delete the pass applied is not handed back for the record, lands in another minute
    bucket, names its key at another depth or spelling, or carries another stamp; or if a delete of a file that claims
    no stamps is recorded (its fallback stays the files' order, and it vouches for no epoch)."""
    rows = _recording([("VA", 1, 5, 5), ("VA", 2, 5, 5), ("IL", 3, 5, 5)])
    stamp = _at(_MINUTE_A, 41)
    _everyone(
        rows,
        3,
        _file_of(tmp_path, "w1", deletes=[(("VA", 1), stamp)]),
        _file_of(tmp_path, "u1", stamps=False, deletes=[(("VA", 2), _at(_MINUTE_A, 42))]),
    )
    assert _votes(rows) == {("IL", 3): (5, 5)}
    assert epoch_wall_ms(stamp) // 60_000 == _MINUTE_A
    assert _record_of(rows) == [(_MINUTE_A, 2, "VA", 1, stamp, False)]


def test_stamped_clears_copy_only_clears_and_a_reset_are_recorded_at_their_depth(tmp_path: Path) -> None:
    """Flips if a stamped prefix clear, a stamped copy-only clear or a stamped reset the pass applied is not recorded
    as one entry at its depth (the prefix's width; 0 for a reset, its key filled past it), with its stamp and the
    copy-only flag right; or if a file read twice in one pass is recorded twice."""
    rows = _recording([("VA", 1, 5, 5), ("IL", 2, 5, 5), ("OH", 3, 5, 5)])
    clear, dropped, reset = _at(_MINUTE_A, 7), _at(_MINUTE_A, 9), _at(_MINUTE_B, 2)
    cleared = _file_of(tmp_path, "w1", clears=[({"state": "VA"}, clear)])
    drop = _file_of(tmp_path, "w2", rows=[("OH", 9, 1, dropped)], copy_clears=[{"state": "IL"}], copy_stamp=dropped)
    delta = TableDelta(name="results", types=_STAMPED_TYPES, key=_KEY, stamps=True)
    delta.clears_table(epoch=reset)
    emptied = read_delta_table(tmp_path / write_delta_file(tmp_path, delta, "w3"))
    _everyone(rows, 3, cleared, drop, cleared, emptied)
    assert _votes(rows) == {}
    assert _record_of(rows) == [
        (_MINUTE_A, 1, "IL", 0, dropped, True),
        (_MINUTE_A, 1, "VA", 0, clear, False),
        (_MINUTE_B, 0, "", 0, reset, False),
    ]


def test_a_delete_the_merge_turned_away_is_not_recorded(tmp_path: Path) -> None:
    """Flips if an older delete of a newer held row, which the merge turned away (L3's row is newer), is recorded: it
    never applied, and a record of it would turn away a row L3 holds."""
    rows = _recording([("VA", 1, 20, _at(_MINUTE_B, 5))])
    _everyone(rows, 1, _file_of(tmp_path, "w1", deletes=[(("VA", 1), _at(_MINUTE_A, 5))]))
    assert _votes(rows) == {("VA", 1): (20, _at(_MINUTE_B, 5))}
    assert rows.turned_away == 1
    assert _record_of(rows) == []


def test_a_pass_not_keeping_a_record_keeps_nothing(tmp_path: Path) -> None:
    """Flips if a pass made without ``record`` keeps any entry: a table the copy keeps no record of does no more work
    than before."""
    rows = _stamped_held([("VA", 1, 5, 5), ("VA", 2, 5, 5)])
    _everyone(
        rows,
        2,
        _file_of(tmp_path, "w1", deletes=[(("VA", 1), _at(_MINUTE_A, 1))]),
        _file_of(tmp_path, "w2", clears=[({"state": "VA"}, _at(_MINUTE_A, 2))]),
    )
    assert rows.recorded().num_rows == 0


def test_the_merge_job_hands_back_the_record_rows_of_what_it_applied(tmp_path: Path) -> None:
    """Flips if the copy's merge job (``copy_key_work.merged_job``, the worker's) does not hand back the record rows of
    the stamped deletes it applied, or hands back any for an unstamped file's delete or a pass given no record: the
    rows a follower stages in the same change as the table's."""
    stamp = _at(_MINUTE_A, 3)
    stamped = write_delta_file(tmp_path, _delta_of(deletes=[(("VA", 1), stamp)]), "w1")
    unstamped = write_delta_file(tmp_path, _delta_of(stamps=False, deletes=[(("VA", 2), _at(_MINUTE_A, 4))]), "w2")
    keys = pa.table({"state": ["VA", "VA"], "geo_id": ["1", "2"]})
    held = pa.Table.from_pylist(
        [{"state": "VA", "geo_id": 1, "votes": 5, "epoch": 5}, {"state": "VA", "geo_id": 2, "votes": 5, "epoch": 5}],
        schema=pa.schema(list(_STAMPED_TYPES.items())),
    )
    pairs = pa.table({"__epoch": ["a:1", "a:2"], "__at": pa.array([0, 1], pa.int64())})
    plan = as_the_pool(epoch_plan_job, ipc_bytes(pairs), 2)

    def merged(record: PlainRecord | None) -> Any:
        return merged_answer(
            as_the_pool(
                merged_job,
                "results",
                _KEY,
                frozenset(),
                ipc_bytes(keys),
                ipc_bytes(held),
                plan,
                (("a:1", stamped), ("a:2", unstamped)),
                (),
                str(tmp_path),
                b"",
                record,
            )
        )

    wait, rows, _, _, _, applied, _, kept, _ = merged(_RECORD.plain())
    assert wait is None and rows.num_rows == 0 and applied == 2
    assert [tuple(row.values()) for row in kept.to_pylist()] == [(_MINUTE_A, 2, "VA", 1, stamp, False)]
    assert from_ipc(ipc_bytes(kept)).schema == _RECORD.schema
    assert merged(None)[7] is None


async def test_the_merge_job_takes_its_record_through_a_worker_process(tmp_path: Path) -> None:
    """Flips if the copy's merge job cannot be handed a table's record of recent deletes through the worker process it
    runs in (``ProcessWorkers``, which refuses any argument that is not plain data), or the record rows it hands back
    from there differ from the record's columns: the follower's every pass over a ``records=`` table goes this way."""
    stamp = _at(_MINUTE_A, 3)
    stamped = write_delta_file(tmp_path, _delta_of(deletes=[(("VA", 1), stamp)]), "w1")
    keys = pa.table({"state": ["VA"], "geo_id": ["1"]})
    held = pa.Table.from_pylist(
        [{"state": "VA", "geo_id": 1, "votes": 5, "epoch": 5}], schema=pa.schema(list(_STAMPED_TYPES.items()))
    )
    pairs = pa.table({"__epoch": ["a:1"], "__at": pa.array([0], pa.int64())})
    workers = ProcessWorkers(workers=1, name="test merge record")
    try:
        answer = await workers.run(
            merged_job,
            "results",
            _KEY,
            frozenset(),
            ipc_bytes(keys),
            ipc_bytes(held),
            as_the_pool(epoch_plan_job, ipc_bytes(pairs), 1),
            (("a:1", stamped),),
            (),
            str(tmp_path),
            b"",
            _RECORD.plain(),
            b"",
        )
    finally:
        await workers.close()
    wait, rows, _, _, _, applied, _, kept, _ = merged_answer(answer)
    assert wait is None and rows.num_rows == 0 and applied == 1
    assert [tuple(row.values()) for row in kept.to_pylist()] == [(_MINUTE_A, 2, "VA", 1, stamp, False)]
    assert kept.schema == _RECORD.schema


def test_a_direct_call_of_the_merge_job_refuses_a_record_spec_as_its_pool_does(tmp_path: Path) -> None:
    """Flips if a test's direct call of a worker job (``copy_workers_support.as_the_pool``) lets through an argument the
    job's pool (``ProcessWorkers``) refuses: the merge job handed the table's ``RecordSpec`` (an object holding a
    ``pyarrow.Schema``), not its plain form, which every follower pass over a ``records=`` table once did."""
    stamped = write_delta_file(tmp_path, _delta_of(deletes=[(("VA", 1), _at(_MINUTE_A, 3))]), "w1")
    keys = pa.table({"state": ["VA"], "geo_id": ["1"]})
    held = pa.schema(list(_STAMPED_TYPES.items())).empty_table()
    pairs = pa.table({"__epoch": ["a:1"], "__at": pa.array([0], pa.int64())})
    with pytest.raises(TypeError, match="the arguments of merged_job holds a RecordSpec"):
        as_the_pool(
            merged_job,
            "results",
            _KEY,
            frozenset(),
            ipc_bytes(keys),
            ipc_bytes(held),
            as_the_pool(epoch_plan_job, ipc_bytes(pairs), 1),
            (("a:1", stamped),),
            (),
            str(tmp_path),
            b"",
            _RECORD,
            b"",
        )


def _delta_of(*, stamps: bool = True, deletes: Sequence[tuple[tuple[str, int], int]] = ()) -> Any:
    """a stamped table's delta of deletes alone (:func:`_file_of`'s, unwritten)."""
    delta = TableDelta(name="results", types=_STAMPED_TYPES, key=_KEY, stamps=stamps)
    for key, epoch in deletes:
        delta.deletes([key], epoch=epoch)
    return delta


# -- the merge reads the record of recent deletes (2026-12-05) ---------------------------------------------------------


def _upserts(tmp_path: Path, write: str, *rows: tuple[str, int, int, int]) -> str:
    """a stamped table's file of whole-row upserts, written; its name."""
    delta = TableDelta(name="results", types=_STAMPED_TYPES, key=_KEY)
    delta.rows([{"state": s, "geo_id": g, "votes": v, "epoch": e} for s, g, v, e in rows], list(_STAMPED_TYPES))
    return write_delta_file(tmp_path, delta, write)


def _merge_pass(
    tmp_path: Path,
    keys: Sequence[tuple[str, int]],
    held: Sequence[tuple[str, int, int, int]],
    files: Sequence[tuple[str, Sequence[int]]],
    recorded: Any = None,
) -> tuple[dict[tuple[str, int], tuple[int, int | None]], list[tuple[Any, ...]], Any]:
    """one pass of the copy's merge job (``copy_key_work.merged_job``, the worker's) over ``keys``: the copy holding
    ``held``, each file (its name, the positions of the keys heard at it) one epoch in order, the record's entries the
    follower read for the pass's keys (``recorded``, record rows; None for none). The rows after it, the record rows it
    hands back, and those rows as a table (None for none)."""
    key_table = pa.table({"state": [s for s, _ in keys], "geo_id": [str(g) for _, g in keys]})
    held_table = pa.Table.from_pylist(
        [{"state": s, "geo_id": g, "votes": v, "epoch": e} for s, g, v, e in held],
        schema=pa.schema(list(_STAMPED_TYPES.items())),
    )
    epochs = [f"a:{at + 1}" for at in range(len(files))]
    heard = [(epoch, at) for epoch, (_, reach) in zip(epochs, files, strict=True) for at in reach]
    pairs = pa.table({"__epoch": [e for e, _ in heard], "__at": pa.array([at for _, at in heard], pa.int64())})
    wait, rows, _, _, _, _, _, kept, _ = merged_answer(
        as_the_pool(
            merged_job,
            "results",
            _KEY,
            frozenset(),
            ipc_bytes(key_table),
            ipc_bytes(held_table),
            as_the_pool(epoch_plan_job, ipc_bytes(pairs), len(keys)),
            tuple((epoch, name) for epoch, (name, _) in zip(epochs, files, strict=True)),
            (),
            str(tmp_path),
            b"",
            _RECORD.plain(),
            b"" if recorded is None else ipc_bytes(recorded),
        )
    )
    assert wait is None
    found = {(row["state"], row["geo_id"]): (row["votes"], row["epoch"]) for row in rows.to_pylist()}
    page = [] if kept is None else sorted(tuple(row.values()) for row in kept.to_pylist())
    return found, page, kept


def test_a_key_deleted_in_an_earlier_pass_turns_away_a_later_passs_older_upsert_and_takes_a_newer_one(
    tmp_path: Path,
) -> None:
    """Flips if a late upsert older than a stamped delete a copy applied in an EARLIER pass brings the key back (the
    record of recent deletes, read by key for the pass's keys, seeds the pass's floors), or if one newer than the delete
    is turned away."""
    deleted = _at(_MINUTE_A, 10)
    gone = write_delta_file(tmp_path, _delta_of(deletes=[(("VA", 1), deleted)]), "w1")
    _, _, recorded = _merge_pass(tmp_path, [("VA", 1)], [("VA", 1, 5, 5)], [(gone, [0])])
    assert recorded is not None and recorded.num_rows == 1
    late = _upserts(tmp_path, "w2", ("VA", 1, 77, _at(_MINUTE_A, 4)))
    assert _merge_pass(tmp_path, [("VA", 1)], [], [(late, [0])], recorded)[0] == {}
    newer = _upserts(tmp_path, "w3", ("VA", 1, 88, _at(_MINUTE_A, 11)))
    assert _merge_pass(tmp_path, [("VA", 1)], [], [(newer, [0])], recorded)[0] == {("VA", 1): (88, _at(_MINUTE_A, 11))}
    # with no record read (a table the copy keeps none of), the late upsert lands, as before
    assert _merge_pass(tmp_path, [("VA", 1)], [], [(late, [0])])[0] == {("VA", 1): (77, _at(_MINUTE_A, 4))}


def test_a_recorded_prefix_clear_turns_away_older_upserts_under_it_and_a_copy_only_clear_also_its_own_stamp(
    tmp_path: Path,
) -> None:
    """Flips if a later pass's upsert under a prefix an earlier pass cleared at stamp C lands below C or is turned away
    at or above it; or if, under a copy-only clear at C, an upsert at exactly C lands (it removes rows at or below its
    stamp) or one above it is turned away."""
    clear, dropped = _at(_MINUTE_A, 20), _at(_MINUTE_A, 30)
    cleared = write_delta_file(
        tmp_path,
        _tabled(clears=[({"state": "VA"}, clear)]),
        "w1",
    )
    drop = write_delta_file(
        tmp_path,
        _tabled(rows=[("OH", 9, 1, dropped)], copy_clears=[{"state": "IL"}], copy_stamp=dropped),
        "w2",
    )
    keys = [("VA", 1), ("IL", 2), ("OH", 9)]
    _, page, recorded = _merge_pass(
        tmp_path, keys, [("VA", 1, 5, 5), ("IL", 2, 5, 5)], [(cleared, [0]), (drop, [1, 2])]
    )
    assert [(row[1], row[2], row[4], row[5]) for row in page] == [(1, "IL", dropped, True), (1, "VA", clear, False)]
    late = _upserts(
        tmp_path,
        "w3",
        ("VA", 1, 61, clear - 1),
        ("VA", 2, 62, clear),
        ("VA", 3, 63, clear + 1),
        ("IL", 2, 64, dropped),
        ("IL", 3, 65, dropped + 1),
    )
    later = [("VA", 1), ("VA", 2), ("VA", 3), ("IL", 2), ("IL", 3)]
    assert _merge_pass(tmp_path, later, [], [(late, [0, 1, 2, 3, 4])], recorded)[0] == {
        ("VA", 2): (62, clear),
        ("VA", 3): (63, clear + 1),
        ("IL", 3): (65, dropped + 1),
    }


def test_a_recorded_reset_turns_away_a_later_passs_older_upsert_of_any_key(tmp_path: Path) -> None:
    """Flips if a reset an earlier pass applied (a depth-0 entry) does not turn away a later pass's upsert below its
    stamp of a key it never named, or turns away one above it."""
    reset = _at(_MINUTE_B, 5)
    delta = TableDelta(name="results", types=_STAMPED_TYPES, key=_KEY, stamps=True)
    delta.clears_table(epoch=reset)
    emptied = write_delta_file(tmp_path, delta, "w1")
    _, page, recorded = _merge_pass(tmp_path, [("VA", 1)], [("VA", 1, 5, 5)], [(emptied, [0])])
    assert [(row[1], row[4]) for row in page] == [(0, reset)]
    late = _upserts(tmp_path, "w2", ("OH", 7, 70, reset - 1), ("MD", 8, 80, reset + 1))
    assert _merge_pass(tmp_path, [("OH", 7), ("MD", 8)], [], [(late, [0, 1])], recorded)[0] == {
        ("MD", 8): (80, reset + 1)
    }


def test_the_newest_recorded_entry_reaching_a_key_is_its_floor(tmp_path: Path) -> None:
    """Flips if, of several record entries reaching a key (its own delete, a clear of its state, a reset), the floor
    is not the newest: an upsert between an older entry and the newest must be turned away."""
    prefixes = pa.table(
        {
            "state": pa.array(["VA", "VA", None]),
            "geo_id": pa.array([1, None, None], pa.int64()),
            PREFIX_WIDTH: [2, 1, 0],
        },
    )
    stamps = pa.array([_at(_MINUTE_A, 5), _at(_MINUTE_A, 40), _at(_MINUTE_A, 20)], pa.int64())
    recorded = record_rows(_RECORD, prefixes, stamps, pa.array([False, False, False]))
    late = _upserts(tmp_path, "w1", ("VA", 1, 1, _at(_MINUTE_A, 30)), ("VA", 2, 2, _at(_MINUTE_A, 41)))
    assert _merge_pass(tmp_path, [("VA", 1), ("VA", 2)], [], [(late, [0, 1])], recorded)[0] == {
        ("VA", 2): (2, _at(_MINUTE_A, 41))
    }


def test_a_later_changes_lower_stamped_entry_never_replaces_the_records_higher_one(tmp_path: Path) -> None:
    """Flips if the merge hands back a record row for a (depth, key) the record already holds at a stamp at or above
    it: in the same minute bucket the apply would replace the higher entry with the lower one, and a late upsert
    between them would come back. An entry above the record's is still handed back."""
    high, low, higher = _at(_MINUTE_A, 50), _at(_MINUTE_A, 10), _at(_MINUTE_A, 55)
    prefixes = pa.table({"state": ["VA", "VA"], "geo_id": pa.array([1, 2], pa.int64()), PREFIX_WIDTH: [2, 2]})
    recorded = record_rows(_RECORD, prefixes, pa.array([high, high], pa.int64()), pa.array([False, False]))
    gone = write_delta_file(tmp_path, _delta_of(deletes=[(("VA", 1), low), (("VA", 2), higher)]), "w1")
    _, page, _ = _merge_pass(tmp_path, [("VA", 1), ("VA", 2)], [], [(gone, [0, 1])], recorded)
    assert page == [(_MINUTE_A, 2, "VA", 2, higher, False)]
    only_low = write_delta_file(tmp_path, _delta_of(deletes=[(("VA", 1), low)]), "w2")
    assert _merge_pass(tmp_path, [("VA", 1)], [], [(only_low, [0])], recorded)[2] is None


#: the real size the audit measured: a 200,000-row file of 15 text columns
_ROWS = 200_000
_WIDE = ("state", "geo_id", *(f"c{index:02d}" for index in range(13)))
_WIDE_TYPES = {column: pa.string() for column in _WIDE}

#: the most Python memory one apply of the real-size file may allocate at its peak, in bytes (tracemalloc, numpy's
#: arrays counted, Arrow's buffers not). Measured 2026-11-23 (macOS arm64, Python 3.14): the old apply (read_delta_file's
#: to_pylist, a list of changes a key, apply_delta_row a change) peaked at 709 MB at 200k rows; the Arrow apply at
#: 23.6 MB, the keys' text lists and numpy positions (8 bytes a key each). Twice that: a dict a row again (about 1 KB a
#: row of 15 columns, 200 MB here) trips it many times over.
_PYTHON_PEAK_BYTES = 48_000_000


def _wide_file(tmp_path: Path) -> tuple[list[tuple[str, str]], Any, str]:
    keys = [("VA", f"{index:07d}") for index in range(_ROWS)]
    held = pa.table({column: [f"{column}-old-{index:07d}" for index in range(_ROWS)] for column in _WIDE[2:]})
    held = held.append_column("geo_id", pa.array([key[1] for key in keys])).append_column(
        "state", pa.array(["VA"] * _ROWS)
    )
    delta = TableDelta(name="wide", types=_WIDE_TYPES, key=("state", "geo_id"))
    changed = pa.table({column: [f"{column}-new-{index:07d}" for index in range(_ROWS)] for column in _WIDE[2:]})
    changed = changed.append_column("geo_id", held.column("geo_id")).append_column("state", held.column("state"))
    half = _ROWS // 2
    delta.rows(changed.slice(0, half).to_pylist(), list(_WIDE))
    delta.rows(changed.slice(half).to_pylist(), ["state", "geo_id", "c00"])
    deleted = [("VA", f"{index:07d}") for index in range(0, _ROWS, 1000)]
    delta.deletes(deleted)
    return keys, held, write_delta_file(tmp_path, delta, "wide")


def test_a_real_size_file_is_applied_with_no_python_row_and_as_apply_delta_row_would(tmp_path: Path) -> None:
    """Flips if applying a 200,000-row, 15-column file builds a Python object a row (the old to_pylist and changes a key:
    709 MB at this size, measured), or its result differs from apply_delta_row's: half the rows set every column, half
    set c00 alone (the rest kept from the held row), every thousandth key deleted after."""
    keys, held, name = _wide_file(tmp_path)
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        rows = HeldDeltaRows(("state", "geo_id"), keys, _WIDE_TYPES)
        rows.hold(held)
        missing = rows.apply(read_delta_table(tmp_path / name), np.arange(_ROWS, dtype=np.int64))
        table, at = rows.rows()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < _PYTHON_PEAK_BYTES, f"the Arrow apply allocated {peak / 1e6:.1f} MB of Python at its peak"
    assert len(missing) == 0
    assert table.num_rows == _ROWS - _ROWS // 1000 == len(at)
    first, last = table.slice(0, 1).to_pylist()[0], table.slice(table.num_rows - 1).to_pylist()[0]
    assert (first["geo_id"], first["c00"], first["c01"]) == ("0000001", "c00-new-0000001", "c01-new-0000001")
    assert (last["geo_id"], last["c00"], last["c01"]) == ("0199999", "c00-new-0199999", "c01-old-0199999")
    assert "0001000" not in set(table.column("geo_id").slice(0, 2000).to_pylist())
