"""The writer's fold merges a state's part and its delta files in Arrow (``fold_delta_tables``), never a Python row a
changed key: exactly the rows the old merge (``delta_fold._applied``: the changed rows as dicts, ``apply_delta_row`` a
change, a cleared prefix taking out every row under it before its file's changes) folded.

The contract this pins (a property test against the old merge, kept here as the reference): for any held part, any
mix of upserts that set every column or some, deletes, a key's several changes in one file, cleared prefixes and
several files in order, the folded rows are the old merge's, one a key; and the rows no file changes or clears are
kept as they were read, first, in their order.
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

import threetears.core.collections.delta_files as delta_files  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    DeltaChange,
    DeltaFileUnreadableError,
    TableDelta,
    fold_delta_tables,
    read_delta_table,
    under_prefix,
    write_delta_file,
)
from threetears.core.collections.volume_fulls import write_full_part  # noqa: E402
from threetears.core.testing.delta_files import apply_delta_row, read_delta_file  # noqa: E402

from packages.core.tests.fold_round_support import folded_part_rows  # noqa: E402

_KEY = ("state", "geo_id")
_NAMES = ("state", "geo_id", "votes", "note", "kind")
_TYPES = {"state": pa.string(), "geo_id": pa.int64(), "votes": pa.int64(), "note": pa.string(), "kind": pa.string()}
_SCHEMA = pa.schema(list(_TYPES.items()))
_STATES = ("VA", "IL")
_SETS = (list(_NAMES), ["state", "geo_id", "votes"], ["state", "geo_id", "note", "kind"], ["state", "geo_id"])


def _old_merge(
    held: Sequence[Mapping[str, Any]], files: Sequence[tuple[Sequence[Mapping[str, str]], Sequence[DeltaChange]]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """the fold's merge before it was Arrow (``delta_fold._applied``), as it was: each file's clear, then its changes,
    a row at a time over the held rows the files name or clear. The rows it kept untouched, in their order, and the
    rows it merged."""

    def key_of(row: Mapping[str, Any]) -> tuple[Any, ...]:
        return tuple(row[name] for name in _KEY)

    def under(key: tuple[Any, ...], prefixes: Sequence[Mapping[str, str]]) -> bool:
        return under_prefix(dict(zip(_KEY, key, strict=True)), prefixes)

    touched = {key_of(change.row) for _, changes in files for change in changes}
    every_cleared = [prefix for prefixes, _ in files for prefix in prefixes]
    hit = [key_of(row) in touched or (bool(every_cleared) and under(key_of(row), every_cleared)) for row in held]
    merged = {key_of(row): dict(row) for row, h in zip(held, hit, strict=True) if h}
    for prefixes, changes in files:
        if prefixes:
            merged = {key: row for key, row in merged.items() if not under(key, prefixes)}
        for change in changes:
            key = key_of(change.row)
            after = apply_delta_row(merged.get(key), change)
            if after is None:
                merged.pop(key, None)
            else:
                merged[key] = {name: after.get(name) for name in _NAMES}
    untouched = [dict(row) for row, h in zip(held, hit, strict=True) if not h]
    return untouched, list(merged.values())


_change = st.tuples(
    st.sampled_from(_STATES),
    st.integers(0, 7),
    st.booleans(),
    st.sampled_from(range(len(_SETS))),
    st.integers(0, 99),
    st.sampled_from(["a", "b", None]),
)
_file = st.tuples(st.lists(st.sampled_from(_STATES), max_size=1), st.lists(_change, max_size=12))


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    held=st.dictionaries(
        st.tuples(st.sampled_from(_STATES), st.integers(0, 7)), st.tuples(st.integers(0, 9), st.text(max_size=3))
    ),
    files=st.lists(_file, max_size=4),
)
def test_the_arrow_fold_is_the_old_merge(
    tmp_path: Path, held: dict[tuple[str, int], tuple[int, str]], files: list[Any]
) -> None:
    """Flips if the Arrow fold differs from the old merge on any row, for any held part and any files in order: full
    and partial upserts, deletes, a key's several changes in one file, cleared prefixes; or if a row no file changes
    or clears is not kept first, in the order it was held."""
    held_rows = [{"state": s, "geo_id": g, "votes": v, "note": n, "kind": "held"} for (s, g), (v, n) in held.items()]
    deltas = []
    python = []
    for index, (cleared, changes) in enumerate(files):
        delta = TableDelta(name="results", types=_TYPES, key=_KEY)
        delta.clears([{"state": state} for state in cleared])
        for state, geo, deleted, written, votes, note in changes:
            if deleted:
                delta.deletes([(state, geo)])
            else:
                row = {"state": state, "geo_id": geo, "votes": votes, "note": note, "kind": f"f{index}"}
                delta.rows([row], _SETS[written])
        name = write_delta_file(tmp_path, delta, f"w{len(list(tmp_path.rglob('*.arrow')))}")
        read = read_delta_file(tmp_path / name)
        python.append((read.prefixes, read.changes))
        deltas.append(read_delta_table(tmp_path / name))

    folded = fold_delta_tables(_KEY, pa.Table.from_pylist(held_rows, schema=_SCHEMA), deltas, _TYPES)
    untouched, merged = _old_merge(held_rows, python)

    got = folded.select(list(_NAMES)).to_pylist()
    assert got[: len(untouched)] == untouched, "the rows no file changes or clears, first, as they were held"

    def by_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
        return (row["state"], row["geo_id"])

    assert sorted(got[len(untouched) :], key=by_key) == sorted(merged, key=by_key), "the merged rows, one a key"


#: a real state's part: LSF's largest state part held 337k rows (the 0.95 fold audit)
_HELD = 337_000
#: the rows each of its two deltas changes: every column set in one, one column in the other, a delete each 1000th
_CHANGED = 60_000
_WIDE = ("state", "geo_id", *(f"c{index:02d}" for index in range(13)))
_WIDE_TYPES = {"state": pa.string(), "geo_id": pa.int64(), **{column: pa.string() for column in _WIDE[2:]}}

#: the most Python memory one fold of the real-size part may allocate at its peak, in bytes (tracemalloc, numpy's
#: arrays counted, Arrow's buffers not). Measured 2026-11-23 (macOS arm64, Python 3.14): the old merge (each changed
#: held row and each change a dict, apply_delta_row a change) peaked at 254 MB here; the Arrow fold at 7.1 MB (numpy
#: positions and flags, 8 bytes a key). A dict a changed row again (about 1 KB a row of 15 columns) trips it many times
#: over.
_PYTHON_PEAK_BYTES = 40_000_000


def _wide(count: int, start: int, tag: str) -> Any:
    geo = pa.array(range(start, start + count), pa.int64())
    texts = {column: pa.array([f"{column}-{tag}"] * count) for column in _WIDE[2:]}
    return pa.table({"state": pa.array(["VA"] * count), "geo_id": geo, **texts}, schema=pa.schema(_WIDE_TYPES.items()))


def test_a_real_size_part_is_folded_with_no_python_row(tmp_path: Path) -> None:
    """Flips if folding a 337,000-row, 15-column part with two 60,000-row deltas builds a Python object a changed row
    (the old merge: 254 MB at this size, measured), or its rows are not the merge's: the first delta sets every column
    of its rows (half held, half new), the second c00 alone of rows the first wrote, every thousandth of them deleted."""
    full = TableDelta(name="wide", types=_WIDE_TYPES, key=_KEY)
    full.arrow(_wide(_CHANGED, _HELD - _CHANGED // 2, "first"), list(_WIDE))
    partial = TableDelta(name="wide", types=_WIDE_TYPES, key=_KEY)
    partial.arrow(_wide(_CHANGED, _HELD - _CHANGED // 2, "second"), ["state", "geo_id", "c00"])
    partial.deletes(
        pa.table(
            {
                "state": ["VA"] * 60,
                "geo_id": pa.array(range(_HELD - _CHANGED // 2 + 500, _HELD + _CHANGED // 2, 1000), pa.int64()),
            }
        )
    )
    deltas = [
        read_delta_table(tmp_path / write_delta_file(tmp_path, delta, f"w{at}"))
        for at, delta in enumerate((full, partial))
    ]
    held = _wide(_HELD, 0, "held")
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        folded = fold_delta_tables(_KEY, held, deltas, _WIDE_TYPES)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < _PYTHON_PEAK_BYTES, f"the Arrow fold allocated {peak / 1e6:.1f} MB of Python at its peak"
    assert folded.num_rows == _HELD + _CHANGED // 2 - 60
    untouched = _HELD - _CHANGED // 2
    assert folded.slice(0, untouched).equals(held.slice(0, untouched)), "the rows no delta names, first, as held"
    merged = folded.slice(untouched).sort_by("geo_id")
    first, last = merged.slice(0, 1).to_pylist()[0], merged.slice(merged.num_rows - 1).to_pylist()[0]
    assert (first["geo_id"], first["c00"], first["c01"]) == (untouched, "c00-second", "c01-first")
    assert (last["geo_id"], last["c00"], last["c01"]) == (_HELD + _CHANGED // 2 - 1, "c00-second", "c01-first")
    assert _HELD - _CHANGED // 2 + 500 not in set(merged.column("geo_id").slice(0, 2000).to_pylist())


#: a table whose rows carry their L3 row epoch (``ddl/row_epoch.EPOCH_COLUMN``), as every reports delta-file table's do
_STAMPED_TYPES = {"state": pa.string(), "geo_id": pa.int64(), "votes": pa.int64(), "epoch": pa.int64()}
_STAMPED_SCHEMA = pa.schema(list(_STAMPED_TYPES.items()))


def _stamped_delta(tmp_path: Path, write: str, rows: Sequence[tuple[str, int, int, int]]) -> Any:
    delta = TableDelta(name="results", types=_STAMPED_TYPES, key=_KEY)
    delta.rows([{"state": s, "geo_id": g, "votes": v, "epoch": e} for s, g, v, e in rows], list(_STAMPED_TYPES))
    return read_delta_table(tmp_path / write_delta_file(tmp_path, delta, write))


def test_two_upserts_of_one_key_folded_out_of_row_epoch_order_fold_to_the_newer_row(tmp_path: Path) -> None:
    """Flips if the fold keeps the row of the later file when its row epoch is below the earlier file's: the fold's
    twin of the copy's test (two commits of one key appended out of row-epoch order). L3 keeps the newest row epoch,
    whatever order the records reached the log (the owner's ruling of 2026-12-04)."""
    held = pa.Table.from_pylist([{"state": "VA", "geo_id": 1, "votes": 10, "epoch": 3}], schema=_STAMPED_SCHEMA)
    # the log's order: w2's record (row epoch 20) first, w1's (row epoch 12) after it
    deltas = [_stamped_delta(tmp_path, "w2", [("VA", 1, 22, 20)]), _stamped_delta(tmp_path, "w1", [("VA", 1, 11, 12)])]
    folded = fold_delta_tables(_KEY, held, deltas, _STAMPED_TYPES)
    assert folded.to_pylist() == [{"state": "VA", "geo_id": 1, "votes": 22, "epoch": 20}]


def _stamped_file(
    tmp_path: Path,
    write: str,
    *,
    reset: int | None = None,
    clears: Sequence[tuple[Mapping[str, Any], int]] = (),
    rows: Sequence[tuple[str, int, int, int]] = (),
    deletes: Sequence[tuple[tuple[str, int], int]] = (),
) -> str:
    """a stamped writer's file (its reset's or clears' stamps, its deletes' epochs), saved; its name."""
    delta = TableDelta(name="results", types=_STAMPED_TYPES, key=_KEY, stamps=True)
    if reset is not None:
        delta.clears_table(epoch=reset)
    for prefix, stamp in clears:
        delta.clears([prefix], epoch=stamp)
    if rows:
        delta.rows([{"state": s, "geo_id": g, "votes": v, "epoch": e} for s, g, v, e in rows], list(_STAMPED_TYPES))
    for key, epoch in deletes:
        delta.deletes([key], epoch=epoch)
    return write_delta_file(tmp_path, delta, write)


def test_a_late_upsert_older_than_a_delete_folded_in_one_fold_stays_deleted(tmp_path: Path) -> None:
    """Flips if the fold brings back a key deleted at 20 with a later file's upsert stamped 12: the fold's twin of the
    copy's in-pass rule (L3's gone version at 20 is the key's newest; 2026-12-05, build-order step 6)."""
    held = pa.Table.from_pylist([{"state": "VA", "geo_id": 1, "votes": 10, "epoch": 5}], schema=_STAMPED_SCHEMA)
    deltas = [
        read_delta_table(tmp_path / _stamped_file(tmp_path, "w2", deletes=[(("VA", 1), 20)])),
        read_delta_table(tmp_path / _stamped_file(tmp_path, "w1", rows=[("VA", 1, 11, 12)])),
    ]
    assert fold_delta_tables(_KEY, held, deltas, _STAMPED_TYPES).to_pylist() == []


def _folded_part(tmp_path: Path, part: Any, files: Sequence[str]) -> list[tuple[int, int, int]]:
    """one fold round of the table's deltas ``files`` (in log order) over ``part``, through the writer's own entry
    (``fold_round``); the part's rows, (geo, votes, epoch)."""
    rows = folded_part_rows(tmp_path, "results", _KEY, tuple(_STAMPED_TYPES), part, files)
    return sorted((row["geo_id"], row["votes"], row["epoch"]) for row in rows)


def _unreadable_part(tmp_path: Path) -> Any:
    """a part whose file is there (a round sizes it) but damaged: its first byte flipped, so its checksum fails the
    moment anything reads it."""
    part = write_full_part(
        tmp_path,
        "results",
        None,
        pa.Table.from_pylist([{"state": "VA", "geo_id": 9, "votes": 9, "epoch": 3}], schema=_STAMPED_SCHEMA),
        "inc:1",
        key=_KEY,
    )
    path = tmp_path / part.whole_file
    damaged = bytearray(path.read_bytes())
    damaged[0] ^= 0xFF
    path.write_bytes(bytes(damaged))
    return part


def test_a_reset_older_by_stamp_than_a_delta_before_it_in_the_log_keeps_that_delta_s_newer_rows(tmp_path: Path) -> None:
    """Flips if the fold's reset shortcut (``cleared_at``: every delta before the last reset dropped, the part never
    read) drops a row L3 keeps: here the reset is stamped 20 and a delta before it in the log holds a row at 25, so the
    reset's record was appended late. L3's reset marker hides only rows older than 20. The shortcut is sound only when
    the reset's stamp is above every row, delete and clear of each delta before it; otherwise every delta and the part
    are folded and the reset's clear filters them by epoch: the part's row at 26 and the delta's at 25 stay, the rows
    below 20 go (2026-12-05)."""
    part = write_full_part(
        tmp_path,
        "results",
        None,
        pa.Table.from_pylist(
            [
                {"state": "VA", "geo_id": 1, "votes": 1, "epoch": 26},
                {"state": "VA", "geo_id": 9, "votes": 9, "epoch": 3},
            ],
            schema=_STAMPED_SCHEMA,
        ),
        "inc:1",
        key=_KEY,
    )
    before = _stamped_file(tmp_path, "d1", rows=[("VA", 2, 2, 25), ("VA", 4, 4, 8)])
    reset = _stamped_file(tmp_path, "r1", reset=20, rows=[("VA", 3, 3, 21)])
    assert _folded_part(tmp_path, part, [before, reset]) == [(1, 1, 26), (2, 2, 25), (3, 3, 21)]


def test_a_reset_newer_by_stamp_than_every_delta_before_it_is_folded_from_its_own_file_alone(tmp_path: Path) -> None:
    """Flips if a reset whose stamp is above every row, delete and clear of each delta before it in the log stops being
    folded from its own rows alone (the part read, the deltas before it applied): the shortcut stays for it (study of
    unknown keys, 2026-12-02, cause 2).

    What it proves: when the reset is newer by stamp than every delta before it, the part is never read. The part's
    file is there but damaged, so any read of it raises ``DeltaFileUnreadableError``; the round folds the reset's rows
    alone and raises nothing. With a delete before it stamped above the reset, the shortcut is unsound, the part is
    read, and the same damaged file raises."""
    unreadable = _unreadable_part(tmp_path)
    before = _stamped_file(tmp_path, "d1", rows=[("VA", 2, 2, 25)], deletes=[(("VA", 7), 29)])
    reset = _stamped_file(tmp_path, "r1", reset=30, rows=[("VA", 3, 3, 31)])
    assert _folded_part(tmp_path, unreadable, [before, reset]) == [(3, 3, 31)]
    # a delete before it stamped above the reset: no longer sound, so the part is read (here: it is damaged)
    unreadable = _unreadable_part(tmp_path)
    newer_delete = _stamped_file(tmp_path, "d2", rows=[("VA", 2, 2, 25)], deletes=[(("VA", 7), 35)])
    with pytest.raises(DeltaFileUnreadableError):
        _folded_part(tmp_path, unreadable, [newer_delete, reset])


#: a night-size part: a million rows of one state
_NIGHT = 1_000_000


def test_folding_five_changed_rows_into_a_million_row_part_compares_only_those_five(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the row epoch rule compares more rows than the files change: a fold of 5 rows over 3 files into a
    million-row part compares 5 rows, each with its held row already merged by key (2026-12-05: no read, no scan)."""
    made: list[delta_files.HeldDeltaRows] = []

    class _Counted(delta_files.HeldDeltaRows):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(delta_files, "HeldDeltaRows", _Counted)
    geo = np.arange(_NIGHT, dtype=np.int64)
    held = pa.table(
        {"state": pa.array(["VA"] * _NIGHT), "geo_id": geo, "votes": geo, "epoch": np.full(_NIGHT, 100, np.int64)},
        schema=_STAMPED_SCHEMA,
    )
    deltas = [
        _stamped_delta(tmp_path, "w1", [("VA", 10, -1, 200), ("VA", 20, -2, 50)]),
        _stamped_delta(tmp_path, "w2", [("VA", 30, -3, 300)]),
        _stamped_delta(tmp_path, "w3", [("VA", 999_999, -4, 400), ("VA", 40, -5, 100)]),
    ]
    folded = fold_delta_tables(_KEY, held, deltas, _STAMPED_TYPES)
    (rows,) = made
    assert rows.compared == 5 == sum(delta.rows.num_rows for delta in deltas)
    changed = folded.slice(_NIGHT - 5).sort_by("geo_id").to_pylist()
    assert [(row["geo_id"], row["votes"], row["epoch"]) for row in changed] == [
        (10, -1, 200),
        (20, 20, 100),
        (30, -3, 300),
        (40, -5, 100),
        (999_999, -4, 400),
    ]


#: a table keyed three deep, so a clear can name a small prefix of a night-size part (a county of a state)
_COUNTY_TYPES = {
    "state": pa.string(),
    "county": pa.int64(),
    "geo_id": pa.int64(),
    "votes": pa.int64(),
    "epoch": pa.int64(),
}
_COUNTY_KEY = ("state", "county", "geo_id")


def test_five_changes_with_a_delete_and_a_small_clear_into_a_million_row_part_compare_only_what_they_touch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the stamps of deletes and clears compare more rows than the changes touch: into a million-row part, 3
    rows, a stamped delete and a stamped clear of a county holding 3 rows, over 3 files, compare the 2 file rows of held
    keys, the delete, and the 3 held rows under the clear (the clear's key is the prefix: it touches the rows under it,
    as it did before the stamps); the merge holds those 7 keys, as before (2026-12-05: no read, no scan)."""
    made: list[tuple[delta_files.HeldDeltaRows, int]] = []

    class _Counted(delta_files.HeldDeltaRows):
        def __init__(self, key: Any, keys: Any, *args: Any, **kwargs: Any) -> None:
            super().__init__(key, keys, *args, **kwargs)
            made.append((self, len(keys)))

    monkeypatch.setattr(delta_files, "HeldDeltaRows", _Counted)
    geo = np.arange(_NIGHT, dtype=np.int64)
    county = np.where(geo < 3, -1, geo // 1000)
    held = pa.table(
        {
            "state": pa.array(["VA"] * _NIGHT),
            "county": county,
            "geo_id": geo,
            "votes": geo,
            "epoch": np.full(_NIGHT, 100, np.int64),
        },
        schema=pa.schema(list(_COUNTY_TYPES.items())),
    )

    def saved(write: str, delta: TableDelta) -> Any:
        return read_delta_table(tmp_path / write_delta_file(tmp_path, delta, write))

    def row(county: int, geo: int, votes: int, epoch: int) -> dict[str, Any]:
        return {"state": "VA", "county": county, "geo_id": geo, "votes": votes, "epoch": epoch}

    first = TableDelta(name="results", types=_COUNTY_TYPES, key=_COUNTY_KEY, stamps=True)
    first.rows([row(10, 10_500, -1, 200), row(5000, 5_000_000, -2, 200)], list(_COUNTY_TYPES))
    second = TableDelta(name="results", types=_COUNTY_TYPES, key=_COUNTY_KEY, stamps=True)
    second.deletes([("VA", 20, 20_000)], epoch=300)
    third = TableDelta(name="results", types=_COUNTY_TYPES, key=_COUNTY_KEY, stamps=True)
    third.clears([{"state": "VA", "county": -1}], epoch=150)
    # a late row older than the held one: turned away
    third.rows([row(30, 30_000, -3, 50)], list(_COUNTY_TYPES))
    deltas = [saved("w1", first), saved("w2", second), saved("w3", third)]
    assert all(delta.stamped for delta in deltas)

    folded = fold_delta_tables(_COUNTY_KEY, held, deltas, _COUNTY_TYPES)

    ((rows, keys),) = made
    assert keys == 7, "the merge holds the files' 4 keys and the clear's 3, as before the stamps"
    assert (rows.compared, rows.turned_away) == (6, 1)
    assert folded.num_rows == _NIGHT - 3 - 1 + 1
    changed = {
        (r["geo_id"], r["votes"], r["epoch"]) for r in folded.slice(_NIGHT - 7).to_pylist() if r["geo_id"] >= 10_000
    }
    assert {(10_500, -1, 200), (5_000_000, -2, 200), (30_000, 30_000, 100)} <= changed
    assert 20_000 not in set(folded.slice(_NIGHT - 7).column("geo_id").to_pylist())
