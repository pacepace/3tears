"""A per-run state's newest index, renewed from each change, flags every piece holding a group's newest run.

The oracle is today's flagging (``copy_parts.newest_runs`` over all of the state's rows, its time read as
``volume_fulls._cut_pieces`` reads it). The world: one state, keyed by state, run and geo, with ``model`` a
``newest_by`` column outside the key, so a group is (state, geo, model). Run numbers mostly follow time, but some go
back in time, some runs share a time, and some have no time. A change adds runs, rewrites rows (a new time or model
for a held key), drops whole runs (the keep rule letting a run go) and deletes keys (the newest among them).
"""

from __future__ import annotations

import random
from collections.abc import Sequence

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")

import numpy as np  # noqa: E402

from threetears.core.arrow_keys import instant_seconds, repeats_a_key, rows_named, rows_not_named  # noqa: E402
from threetears.core.collections.copy_parts import newest_runs  # noqa: E402
from threetears.core.collections.full_newest import (  # noqa: E402
    INDEX_AT,
    PIECES_SCHEMA,
    newest_flags,
    newest_group,
    newest_index,
    renew_newest,
)

KEY = ("state", "run_id", "geo")
RUNS = ("run_id", "data_time", "model")
GROUP = newest_group(KEY, RUNS)
SCHEMA = pa.schema(
    [
        pa.field("state", pa.string(), nullable=False),
        pa.field("run_id", pa.int64(), nullable=False),
        pa.field("geo", pa.int64(), nullable=False),
        pa.field("model", pa.string()),
        pa.field("data_time", pa.timestamp("us", tz="UTC")),
        pa.field("votes", pa.int64()),
    ]
)
#: runs a piece of the test's cut
RUNS_A_PIECE = 3


def _seconds(rows: pa.Table) -> pa.Array:
    """the rows' run times as ``volume_fulls._cut_pieces`` reads them."""
    return pc.fill_null(instant_seconds(rows.column("data_time")), -np.inf)


def _oracle(rows: pa.Table) -> np.ndarray:
    """today's newest runs of the state's rows, sorted."""
    return np.sort(np.asarray(newest_runs(rows, KEY, "run_id", _seconds(rows), RUNS[2:]).to_numpy()))


def _sorted(index: pa.Table) -> pa.Table:
    """an index in one order, to compare two."""
    return index.sort_by([(column, "ascending") for column in (*GROUP, "run_id")])


def _pieces(rows: pa.Table) -> pa.Table:
    """the state's pieces: its runs in order, a piece every few, each with its newest time."""
    runs = np.unique(np.asarray(rows.column("run_id").to_numpy()))
    seconds = np.asarray(_seconds(rows).to_numpy(zero_copy_only=False))
    held = np.asarray(rows.column("run_id").to_numpy())
    firsts, lasts, ats = [], [], []
    for start in range(0, len(runs), RUNS_A_PIECE):
        first, last = int(runs[start]), int(runs[min(start + RUNS_A_PIECE, len(runs)) - 1])
        firsts.append(first)
        lasts.append(last)
        ats.append(float(seconds[(held >= first) & (held <= last)].max()))
    return pa.table(
        [pa.array(firsts, pa.int64()), pa.array(lasts, pa.int64()), pa.array(ats, pa.float64())], schema=PIECES_SCHEMA
    )


class _Reader:
    """reads a piece's rows of the groups asked from the state after the change; counts the calls and keys asked."""

    def __init__(self, rows: pa.Table, pieces: pa.Table) -> None:
        self.rows = rows
        self.pieces = pieces
        self.calls = 0
        self.asked: list[pa.Table] = []

    def __call__(self, piece: int, groups: pa.Table) -> pa.Table:
        self.calls += 1
        self.asked.append(groups)
        first, last = self.pieces["first"][piece].as_py(), self.pieces["last"][piece].as_py()
        runs = self.rows.column("run_id")
        held = self.rows.filter(pc.and_(pc.greater_equal(runs, first), pc.less_equal(runs, last)))
        return held.take(pa.array(rows_named(held, groups, GROUP), pa.int64()))


def _rows(runs: Sequence[tuple[int, float | None, str]], geos: Sequence[int]) -> pa.Table:
    """each run's rows over the geos: (run, time in seconds or None, model)."""
    columns: dict[str, list[object]] = {name: [] for name in SCHEMA.names}
    for run, at, model in runs:
        for geo in geos:
            columns["state"].append("GA")
            columns["run_id"].append(run)
            columns["geo"].append(geo)
            columns["model"].append(model)
            columns["data_time"].append(None if at is None else int(at * 1_000_000))
            columns["votes"].append(run * 1000 + geo)
    arrays = [pa.array(columns[name], SCHEMA.field(name).type) for name in SCHEMA.names]
    return pa.table(arrays, schema=SCHEMA)


def _change(rng: random.Random, held: pa.Table, next_run: int, clock: float) -> tuple[pa.Table, pa.Table, int, float]:
    """one random change to the held rows: (added, removed, next run, clock)."""
    empty = held.slice(0, 0)
    kind = rng.choice(["add", "add", "rewrite", "drop", "delete", "delete_newest"])
    if kind == "add" or not held.num_rows:
        count = rng.randint(1, 3)
        made = []
        for _ in range(count):
            clock += rng.choice([60.0, 60.0, 120.0, 0.0])  # 0: two runs at one time
            at: float | None = clock
            if rng.random() < 0.1:
                at = None
            elif rng.random() < 0.15:
                at = clock - rng.uniform(100, 5000)  # upstream's older time under a new number
            run = next_run
            next_run += rng.choice([1, 2, 5])
            if rng.random() < 0.1 and held.num_rows:
                # a run number below some held ones, in a gap
                held_runs = set(np.asarray(held.column("run_id").to_numpy()).tolist())
                low = rng.randint(1, next_run - 1)  # under every number still to be made
                if low not in held_runs and low not in {made_run for made_run, _, _ in made}:
                    run = low
            made.append((run, at, rng.choice(["a", "b"])))
        geos = sorted(rng.sample(range(8), rng.randint(1, 8)))
        added = _rows(made, geos)
        # a run already held is never made twice here: keep the new keys only
        added = added.take(rows_not_named(added, held, KEY))
        return added, empty, next_run, clock
    if kind == "rewrite":
        picked = held.take(pa.array(sorted(rng.sample(range(held.num_rows), min(held.num_rows, rng.randint(1, 4))))))
        clock += 30.0
        new_at = pa.array([int(clock * 1_000_000)] * picked.num_rows, SCHEMA.field("data_time").type)
        new_model = pa.array([rng.choice(["a", "b"]) for _ in range(picked.num_rows)], pa.string())
        added = picked.set_column(SCHEMA.get_field_index("data_time"), "data_time", new_at)
        added = added.set_column(SCHEMA.get_field_index("model"), "model", new_model)
        return added, picked, next_run, clock
    if kind == "drop":
        runs = np.unique(np.asarray(held.column("run_id").to_numpy()))
        run = int(rng.choice(runs.tolist()))
        return empty, held.filter(pc.equal(held.column("run_id"), run)), next_run, clock
    if kind == "delete_newest":
        newest = _oracle(held)
        run = int(rng.choice(newest.tolist()))
        removed = held.filter(pc.equal(held.column("run_id"), run))
        removed = removed.take(pa.array(sorted(rng.sample(range(removed.num_rows), rng.randint(1, removed.num_rows)))))
        return empty, removed, next_run, clock
    picked = sorted(rng.sample(range(held.num_rows), min(held.num_rows, rng.randint(1, 5))))
    return empty, held.take(pa.array(picked)), next_run, clock


def _apply(held: pa.Table, added: pa.Table, removed: pa.Table) -> pa.Table:
    """the held rows after a change."""
    kept = held.take(rows_not_named(held, removed, KEY))
    after = pa.concat_tables([kept, added])
    assert not repeats_a_key(after, KEY)
    return after


def _lost_newest(index: pa.Table, removed: pa.Table) -> pa.Table:
    """the groups every one of whose newest rows (as the index held them) the change removed."""
    columns = [*GROUP, "run_id"]
    hit = index.take(pa.array(rows_named(index, removed.select(columns), columns), pa.int64()))
    left = index.take(rows_not_named(index, removed.select(columns), columns))
    return hit.take(rows_not_named(hit, left, GROUP)).select(list(GROUP))


@pytest.mark.parametrize("seed", range(40))
def test_renewed_index_flags_every_groups_newest_run_and_equals_a_build(seed: int) -> None:
    """After every random change, the renewed index equals one built from all the rows, every group's true newest run
    (``newest_runs`` over all rows) lies in a flagged piece, the reader was asked only for groups whose newest rows the
    change removed, and a change that removed no newest row read nothing."""
    rng = random.Random(seed)
    held = _rows([(10, 1000.0, "a"), (11, 1060.0, "b"), (12, 1120.0, "a")], range(6))
    index = newest_index(held, KEY, RUNS)
    pieces = _pieces(held)
    flags = newest_flags(index, "run_id", pieces)
    next_run, clock = 13, 1120.0
    looks = 0
    for _ in range(60):
        added, removed, next_run, clock = _change(rng, held, next_run, clock)
        after = _apply(held, added, removed)
        after_pieces = _pieces(after) if after.num_rows else PIECES_SCHEMA.empty_table()
        reader = _Reader(after, after_pieces)
        lost = _lost_newest(index, removed)

        renewal = renew_newest(index, added, removed, after_pieces, reader, KEY, RUNS)

        assert _sorted(renewal.index).equals(_sorted(newest_index(after, KEY, RUNS)))
        # asked only for groups whose newest the change removed, and only when one was
        assert reader.calls == renewal.reads
        if not lost.num_rows:
            assert reader.calls == 0
        for asked in reader.asked:
            assert asked.num_rows
            assert len(rows_named(asked, lost, GROUP)) == asked.num_rows
        looks += reader.calls
        # flags: a piece whose range is unchanged keeps its flag (it only gains); every other one is judged fresh
        before = {
            (f, last): flag
            for f, last, flag in zip(
                pieces["first"].to_pylist(), pieces["last"].to_pylist(), flags.to_pylist(), strict=True
            )
        }
        kept_flags = pa.array(
            [
                before.get((f, last))
                for f, last in zip(after_pieces["first"].to_pylist(), after_pieces["last"].to_pylist(), strict=True)
            ],
            pa.bool_(),
        )
        flags = newest_flags(renewal.index, "run_id", after_pieces, kept_flags)
        truth = _oracle(after) if after.num_rows else np.empty(0, np.int64)
        firsts = np.asarray(after_pieces["first"].to_numpy())
        lasts = np.asarray(after_pieces["last"].to_numpy())
        flagged = np.asarray(flags.to_numpy(zero_copy_only=False), dtype=bool)
        for run in truth:
            holder = (firsts <= run) & (run <= lasts)
            assert flagged[holder].any(), f"seed {seed}: newest run {run} lies in no flagged piece"
        # judged fresh, the flags are exactly today's
        fresh = np.asarray(newest_flags(renewal.index, "run_id", after_pieces).to_numpy(zero_copy_only=False))
        exact = np.searchsorted(truth, lasts, side="right") - np.searchsorted(truth, firsts, side="left") > 0
        assert (fresh == exact).all()
        held, index, pieces = after, renewal.index, after_pieces
    assert looks, f"seed {seed}: no change needed a look"


def test_adds_alone_read_nothing() -> None:
    """A change of new runs only takes each group's max: no reader call."""
    held = _rows([(10, 1000.0, "a"), (11, 1060.0, "a")], range(4))
    index = newest_index(held, KEY, RUNS)
    added = _rows([(12, 1120.0, "a"), (13, 1000.0, "b")], range(2, 6))

    def refuse(piece: int, groups: pa.Table) -> pa.Table:
        raise AssertionError("an add reads nothing")

    after = _apply(held, added, held.slice(0, 0))
    renewal = renew_newest(index, added, held.slice(0, 0), _pieces(after), refuse, KEY, RUNS)
    assert renewal.reads == 0
    assert _sorted(renewal.index).equals(_sorted(newest_index(after, KEY, RUNS)))


def test_a_deleted_newest_reads_only_its_group_and_only_the_pieces_that_can_hold_it() -> None:
    """Deleting one geo's newest row asks the reader for that one group, from the newest piece down, and stops at the
    first piece that holds a newer time than any piece left. A group the change emptied reads nothing."""
    held = _rows([(run, 1000.0 + 60 * run, "a") for run in range(1, 13)], range(5))  # pieces of 3 runs: 4 pieces
    index = newest_index(held, KEY, RUNS)
    removed = held.filter(pc.and_(pc.equal(held.column("run_id"), 12), pc.equal(held.column("geo"), 3)))
    after = _apply(held, held.slice(0, 0), removed)
    pieces = _pieces(after)
    reader = _Reader(after, pieces)

    renewal = renew_newest(index, held.slice(0, 0), removed, pieces, reader, KEY, RUNS)

    assert _sorted(renewal.index).equals(_sorted(newest_index(after, KEY, RUNS)))
    assert reader.calls == 1  # the newest piece (runs 10-12) holds run 11: no older piece can be newer
    assert [asked.column("geo").to_pylist() for asked in reader.asked] == [[3]]
    assert renewal.looked.column("geo").to_pylist() == [3]

    # a group whose every run is removed leaves the index, read nothing
    only = _rows([(5, 900.0, "b")], [7])
    held2 = pa.concat_tables([held, only])
    index2 = newest_index(held2, KEY, RUNS)
    after2 = _apply(held2, held2.slice(0, 0), only)
    reader2 = _Reader(after2, _pieces(after2))
    renewal2 = renew_newest(index2, held2.slice(0, 0), only, _pieces(after2), reader2, KEY, RUNS)
    assert reader2.calls == 0
    assert not len(rows_named(renewal2.index, only, GROUP))


def test_a_newest_deleted_under_an_older_time_reads_down_to_where_it_can_be() -> None:
    """A run number below a newer time (upstream's older time under a new number, and the reverse) is found: the
    look goes by each piece's newest time, not by run number."""
    # run 2 holds the second newest time, in the oldest piece; runs 4-9 are older in time
    runs = [(1, 100.0, "a"), (2, 5000.0, "a"), (3, 200.0, "a")]
    runs += [(run, 300.0 + run, "a") for run in range(4, 10)]
    runs += [(10, 9000.0, "a")]
    held = _rows(runs, range(2))
    index = newest_index(held, KEY, RUNS)
    removed = held.filter(pc.equal(held.column("run_id"), 10))
    after = _apply(held, held.slice(0, 0), removed)
    pieces = _pieces(after)
    reader = _Reader(after, pieces)

    renewal = renew_newest(index, held.slice(0, 0), removed, pieces, reader, KEY, RUNS)

    assert _sorted(renewal.index).equals(_sorted(newest_index(after, KEY, RUNS)))
    assert renewal.index.column("run_id").to_pylist() == [2, 2]
    assert reader.calls == 1  # the piece of runs 1-3 holds the newest time of all: it is read first, and alone
    assert renewal.index.column(INDEX_AT).to_pylist() == [5000.0, 5000.0]
