"""A change writes its own rows: rows of a run no part of the state holds, and keys of a held run no part holds, go to
one new part of the state, the change's arrival part, whatever the run's number; a held part is rewritten only for keys
it really holds, and every part the copy writes carries its run list (``design-copy-writes-only-what-changed.md`` 2.3,
order C5; tests T1, its 3tears half, and T7).

Why (run 16, 2026-12-07, the diagnosis): a run of a newest-first backfill fell inside a wide held tier's run range,
and the whole tier was written again with it: 136.3M rows written in an hour for 4.86M changed, and the late pass
2,952,105 rows for about 69,860. Routed by run lists, a run the state never held opens no held part.

Every count here is read at the copy's front door: the apply's own log line (``parts_read``, ``written_by_table``),
:class:`Applied`, and the version's files and their footers (``copy_parts.run_list_of``). The checks of a part's
list against its rows read every row: test-only scans.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as ipc
import pytest

from packages.core.tests.unit.collections import copy_hooks
from threetears.core.arrow_keys import key_codes, rows_not_named
from threetears.core.collections import shared_copy
from threetears.core.collections.copy_parts import PartRule, run_list, run_list_of, tier_part, with_run_list
from threetears.core.collections.shared_copy import KEYS, ROWS, ByCount, ChangePage, SharedCopyBackend, held_parts
from threetears.core.shared_arrow import Parts, SharedArrowStore, read_version

SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
_KEY = ("state", "run_id", "candidate_id")
TIERED = PartRule("lsf", _KEY, scope_column="state", run_column="run_id")

#: a real LSF run id's digits (14)
_FIRST_RUN = 17_937_446_339_260


def _rows(state: str, run: int, candidates: Any, votes: int = 0) -> pa.Table:
    """rows of one (state, run) (``run`` an index from 0), one a candidate."""
    ids = np.asarray(candidates, dtype=np.int64)
    return pa.table(
        {
            "state": pa.array([state] * len(ids), pa.string()),
            "run_id": pa.array(np.full(len(ids), _FIRST_RUN + run), pa.int64()),
            "candidate_id": pa.array(ids, pa.int64()),
            "votes": pa.array(np.full(len(ids), votes), pa.int64()),
        },
        schema=SCHEMA,
    )


def _sorted(rows: pa.Table) -> pa.Table:
    return rows.replace_schema_metadata(None).sort_by([(column, "ascending") for column in _KEY]).combine_chunks()


def _listed(rows: pa.Table) -> pa.Table:
    rows = _sorted(rows)
    return with_run_list(rows, run_list(rows, "run_id", None))


def _name(state: str, runs: list[int], level: int = 1) -> str:
    return tier_part(state, level, _FIRST_RUN + min(runs), _FIRST_RUN + max(runs))


def _seed(store: SharedArrowStore, parts: dict[str, pa.Table]) -> pa.Table:
    """publish the parts (each carrying its run list) as the copy's first version, ``c-0``; the rows held."""
    store.publish("c-0", {"lsf": Parts(schema=SCHEMA, parts=parts)})
    return _sorted(pa.concat_tables(list(parts.values())))


def _held(store: SharedArrowStore) -> pa.Table:
    current = store.current
    assert current is not None
    with read_version(store.root, current.name) as mapped:
        rows = mapped.tables["lsf"]
        held = pa.table({name: rows[name].combine_chunks() for name in SCHEMA.names}, schema=SCHEMA)
    return _sorted(held)


def _upserted(rows: pa.Table, written: pa.Table, deleted: pa.Table | None = None) -> pa.Table:
    """``rows`` with ``written`` upserted and ``deleted``'s keys gone."""
    gone = written.select(_KEY) if deleted is None else pa.concat_tables([written.select(_KEY), deleted])
    kept = rows.take(rows_not_named(rows, gone, _KEY))
    return _sorted(pa.concat_tables([kept, written]))


def _footers(store: SharedArrowStore) -> dict[str, tuple[pa.Table | None, pa.Table]]:
    """each part of the current version: its footer's run list (None for none) and its rows (a test-only read)."""
    current = store.current
    assert current is not None
    found: dict[str, tuple[pa.Table | None, pa.Table]] = {}
    for part, path in held_parts(store.root, current.name, "lsf").items():
        with pa.memory_map(str(path), "r") as source:
            reader = ipc.open_file(source)
            found[part] = (run_list_of(reader.schema.metadata), reader.read_all())
    return found


def _assert_every_part_listed_and_each_key_once(store: SharedArrowStore) -> None:
    """every part carries a run list naming exactly its rows' runs and counts; no key is in two parts."""
    keys: list[pa.Table] = []
    for part, (listed, rows) in _footers(store).items():
        assert listed is not None, f"{part} carries no run list"
        made = run_list(rows, "run_id", None)
        assert listed.column("run").equals(made.column("run")), part
        assert listed.column("rows").equals(made.column("rows")), part
        keys.append(rows.select(list(_KEY)))
    joined = pa.concat_tables(keys)
    (codes,) = key_codes([joined], _KEY)
    assert len(pc.unique(pa.array(codes))) == joined.num_rows, "a key is held in two parts"


class _Lines(logging.Handler):
    """each log line's fields, by its message."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: list[tuple[str, dict[str, Any]]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append((record.getMessage(), dict(getattr(record, "extra_data", None) or {})))

    def last(self) -> dict[str, Any]:
        return [data for said, data in self.lines if said == "copy applied a change"][-1]


@pytest.fixture
def lines() -> Iterator[_Lines]:
    handler = _Lines()
    logger = logging.getLogger(shared_copy.__name__)
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=2 << 30)


def _backend(store: SharedArrowStore, merges: Any = None) -> SharedCopyBackend:
    """made after the seed's publish, so its first change is ``c-1``."""
    return SharedCopyBackend(
        store,
        {"lsf": SCHEMA},
        {"lsf": TIERED},
        merges=copy_hooks.MergesNone() if merges is None else merges,
        preload=(copy_hooks.__name__,),
    )


def _written(line: dict[str, Any]) -> dict[str, int]:
    """the change's figures for ``lsf``: bytes, rows written, parts written and rows carried."""
    figures: dict[str, int] = line["written_by_table"]["lsf"]
    return figures


#: the held part of the first test: ten even runs, 5,000 rows each
_HELD_RUNS = list(range(0, 20, 2))
_HELD_ROWS_A_RUN = 5_000


async def test_a_new_run_inside_a_held_parts_range_writes_one_new_part_and_rewrites_nothing(
    store: SharedArrowStore, lines: _Lines
) -> None:
    """VA holds one part of 50,000 rows: runs 0, 2, ..., 18. A change brings run 7 (20 rows), inside that part's
    range, a run no part holds. It writes one new part of 20 rows, reads no held part and drops none.

    Measured on the code before order C5 (2026-12-07, this test with the source change reverse-applied): the change
    rewrote the covering part, 50,020 rows (1,502,202 bytes) written, 1 part read and written, 50,000 rows carried.
    Here: 20 rows, 0 parts read, 0 carried. Flips if the new run lands in the held part whose range covers it."""
    part = _name("VA", _HELD_RUNS)

    def seeded() -> pa.Table:
        rows = pa.concat_tables([_rows("VA", run, range(_HELD_ROWS_A_RUN)) for run in _HELD_RUNS])
        return _seed(store, {part: _listed(rows)})

    # 50,000 rows made, sorted and published on a thread, and the rows expected below: never a turn of the test's loop
    held = await asyncio.to_thread(seeded)
    backend = _backend(store)
    try:
        written = _rows("VA", 7, range(20), votes=4)
        applied = await backend.apply([ChangePage(ROWS, "lsf", written)])
        line = lines.last()
        arrival = tier_part("VA", 0, _FIRST_RUN + 7, _FIRST_RUN + 7, origin="c", seq=1, ordinal=0)
        figures = _written(line)
        assert (line["parts_read"], figures["rows_written"], figures["parts"], figures["rows_carried"]) == (
            0,
            20,
            1,
            0,
        ), (
            line["parts_read"],
            figures,
        )
        assert dict(applied.parts["lsf"]) == {arrival: True}, line
        expected = await asyncio.to_thread(_upserted, held, written)
        assert (await asyncio.to_thread(_held, store)).equals(expected)
        footers = await asyncio.to_thread(_footers, store)
        assert set(footers) == {part, arrival}
        listed, _ = footers[arrival]
        assert listed is not None
        assert listed.column("run").to_pylist() == [_FIRST_RUN + 7]
        assert listed.column("rows").to_pylist() == [20]
        await asyncio.to_thread(_assert_every_part_listed_and_each_key_once, store)
    finally:
        await backend.close()


async def test_a_changed_row_of_a_held_run_rewrites_only_its_part_and_the_part_keeps_its_list(
    store: SharedArrowStore, lines: _Lines
) -> None:
    """VA holds two parts whose ranges overlap (runs 0, 2, 4 and runs 1, 3, 5). A change to two rows of run 3 reads
    and rewrites the part holding run 3 alone, and that part keeps a run list naming its runs. A second change to run
    4 is then routed by the lists again: it reads only the other part. Flips if a rewritten part loses its list (the
    state would fall back to range routing, and run 4's change would read the part covering it by range, runs 1-5)."""
    evens, odds = _name("VA", [0, 2, 4]), _name("VA", [1, 3, 5])
    held = _seed(
        store,
        {
            evens: _listed(pa.concat_tables([_rows("VA", run, range(100)) for run in (0, 2, 4)])),
            odds: _listed(pa.concat_tables([_rows("VA", run, range(100)) for run in (1, 3, 5)])),
        },
    )
    backend = _backend(store)
    try:
        first = _rows("VA", 3, [5, 6], votes=9)
        applied = await backend.apply([ChangePage(ROWS, "lsf", first)])
        assert dict(applied.parts["lsf"]) == {odds: True}
        assert lines.last()["parts_read"] == 1, lines.last()
        assert _written(lines.last())["rows_written"] == 300
        listed, rows = (await asyncio.to_thread(_footers, store))[odds]
        assert listed is not None
        assert listed.column("run").to_pylist() == [_FIRST_RUN + run for run in (1, 3, 5)]
        assert listed.column("rows").to_pylist() == [100, 100, 100]
        assert rows.num_rows == 300
        second = _rows("VA", 4, [7], votes=2)
        applied = await backend.apply([ChangePage(ROWS, "lsf", second)])
        assert dict(applied.parts["lsf"]) == {evens: True}
        assert lines.last()["parts_read"] == 1, lines.last()
        assert (await asyncio.to_thread(_held, store)).equals(_upserted(_upserted(held, first), second))
        await asyncio.to_thread(_assert_every_part_listed_and_each_key_once, store)
    finally:
        await backend.close()


def _fifty_change(
    rng: np.random.Generator, expected: pa.Table, used: set[int]
) -> tuple[list[ChangePage], pa.Table, pa.Table]:
    """one change of the fifty-changes test: in each state a run no part holds, rows of a held run changed and a new
    key of it; and a held key deleted that no rows page names. Draws from ``rng`` in a fixed order and adds each new run
    to ``used``, so the fifty are the same every run.

    :param rng: the test's generator
    :ptype rng: np.random.Generator
    :param expected: the rows the copy holds before the change
    :ptype expected: pa.Table
    :param used: the runs drawn so far
    :ptype used: set[int]
    :return: the change's pages, its rows and its deleted keys
    :rtype: tuple[list[ChangePage], pa.Table, pa.Table]
    """
    written: list[pa.Table] = []
    for state in ("NC", "VA"):
        fresh = int(rng.choice([run for run in range(0, 420) if run not in used]))
        used.add(fresh)
        written.append(_rows(state, fresh, range(int(rng.integers(1, 12))), votes=int(rng.integers(100))))
        state_rows = expected.filter(pc.equal(expected["state"], state))
        held_run = int(rng.choice(pc.unique(state_rows["run_id"]).to_numpy())) - _FIRST_RUN
        written.append(_rows(state, held_run, [0, 1], votes=int(rng.integers(100))))
        written.append(_rows(state, held_run, [1_000 + int(rng.integers(1_000_000))], votes=1))
    rows = pa.concat_tables(written)
    # a held key deleted that no rows page names
    survivors = expected.take(rows_not_named(expected, rows.select(_KEY), _KEY))
    deleted = survivors.slice(int(rng.integers(survivors.num_rows)), 1).select(list(_KEY))
    return [ChangePage(ROWS, "lsf", rows), ChangePage(KEYS, "lsf", deleted)], rows, deleted


async def test_fifty_changes_of_new_and_held_runs_keep_every_part_listed_and_the_copy_equal_to_the_rows_applied(
    store: SharedArrowStore, lines: _Lines
) -> None:
    """T7, the copy's half: 50 changes over two states, each mixing a run no part holds (its number anywhere, often
    inside a held range), rows of held runs changed, new keys of held runs, and deleted keys; the copy's merges by
    count (``ByCount``, the copy's own bound merge beside it) run after every change as the lane runs them. After every
    publish, change or merge: every part carries a run list equal to its rows' runs, no key is in two parts, and the
    copy holds exactly the rows applied. Flips if a part written by a change or a merge loses its list, or if a row
    is placed in a part its key is not in (a key held twice)."""
    rng = np.random.default_rng(20261207)
    parts: dict[str, pa.Table] = {}
    for state in ("NC", "VA"):
        for low in range(0, 400, 40):
            runs = list(range(low, low + 40, 4))
            parts[_name(state, runs)] = _listed(pa.concat_tables([_rows(state, run, range(30)) for run in runs]))
    expected = await asyncio.to_thread(_seed, store, parts)
    backend = _backend(store, ByCount())
    used: set[int] = {run for low in range(0, 400, 40) for run in range(low, low + 40, 4)}
    merged = 0
    arrivals = 0
    try:
        for _ in range(50):
            # the change's rows and its deleted key, built off the loop: the filters and the take over the copy's rows
            # are CPU, and held the loop past its stall limit on a loaded runner (0.280 s, release v0.100.0)
            pages, rows, deleted = await asyncio.to_thread(_fifty_change, rng, expected, used)
            applied = await backend.apply(pages)
            arrivals += sum(1 for part in applied.parts["lsf"] if "-c" in part)
            expected = await asyncio.to_thread(_upserted, expected, rows, deleted)
            await asyncio.to_thread(_assert_every_part_listed_and_each_key_once, store)
            assert (await asyncio.to_thread(_held, store)).equals(expected)
            while await backend.merge() is not None:
                merged += 1
                await asyncio.to_thread(_assert_every_part_listed_and_each_key_once, store)
                assert (await asyncio.to_thread(_held, store)).equals(expected)
        assert arrivals >= 100, arrivals  # every change brought each state a run it never held
        assert merged > 0, "no merge ran: the merges' half of the property was not exercised"
    finally:
        await backend.close()


#: the night-size seed: run 16's states, each state's history in wide merged parts whose ranges a backfill falls in
_STATES = 51
_PARTS_A_STATE = 4
_RUNS_A_PART = 10
_ROWS_A_RUN = 600
_CHANGES = 60
_TOUCHED = 24


def _state(at: int) -> str:
    return f"S{at:02d}"


def _night_parts() -> dict[str, pa.Table]:
    """each state's 4 wide parts, listed: held runs 0, 4, 8, ..., 156, ten a part."""
    parts: dict[str, pa.Table] = {}
    for at in range(_STATES):
        state = _state(at)
        for place in range(_PARTS_A_STATE):
            runs = [4 * (place * _RUNS_A_PART + step) for step in range(_RUNS_A_PART)]
            parts[_name(state, runs)] = _listed(
                pa.concat_tables([_rows(state, run, range(_ROWS_A_RUN)) for run in runs])
            )
    return parts


def _holders(store: SharedArrowStore, state: str, run: int) -> dict[str, int]:
    """each part of ``state`` whose rows hold ``run`` (a test-only scan of every part), and its rows."""
    return {
        name: rows.num_rows
        for name, (_listed_runs, rows) in _footers(store).items()
        if name.startswith(f"{state}-") and pc.any(pc.equal(rows["run_id"], _FIRST_RUN + run)).as_py()
    }


async def test_a_backfill_change_writes_its_own_rows_plus_the_parts_holding_its_keys_at_night_size(
    store: SharedArrowStore, lines: _Lines
) -> None:
    """T1, the 3tears half, and the change-cost bound. 51 states each hold 24,000 rows in 4 wide parts (runs 0, 4, 8,
    ... 156 held, ten a part, every part's range 36 runs wide, all of them listed): 1,224,000 rows. Then 60
    newest-first backfill changes, each bringing 24 states one older run (a run no part holds, inside a held part's
    range: run 16's backfill) of 60 rows, and every tenth change also replacing 3 held rows of one state.

    Per change: rows written = the change's new rows + the rows of the parts truly holding its replaced keys (exact),
    parts read = those parts alone, no held part opened for a never-held run, and the rows written flat across the
    60 changes (they do not grow as the arrival parts pile up). The copy's merges run between changes, as the lane
    runs them, so no state reaches ``copy_parts.TIER_LIMIT``.

    Measured on the code before order C5 (2026-12-07, this test with the source change reverse-applied, its first
    change): 151,440 rows (4,734,786 bytes) written in 25 parts, 149,997 of them carried, for 1,440 new rows and 3
    replaced: each touched state's covering part rewritten whole. Here: 7,440 (1,440 new in 24 arrival parts, and the
    one 6,000-row part holding the 3 replaced keys). Flips if a never-held run lands in a held part, or a change reads a part holding none of its keys."""
    expected = await asyncio.to_thread(_seed, store, await asyncio.to_thread(_night_parts))
    backend = _backend(store)
    per_change: list[int] = []
    try:
        for change in range(_CHANGES):
            # newest-first: each change's run older than the last; never a held run (held runs are multiples of 4)
            older = 4 * _PARTS_A_STATE * _RUNS_A_PART - 6 - 2 * change
            older -= 1 if older % 4 == 0 else 0
            states = [_state((change + step) % _STATES) for step in range(_TOUCHED)]
            written = [_rows(state, older, range(60), votes=change) for state in states]
            replaced_parts: dict[str, int] = {}
            if change % 10 == 0:
                state = states[0]
                held_run = 4 * (change % (_PARTS_A_STATE * _RUNS_A_PART))
                written.append(_rows(state, held_run, [1, 2, 3], votes=7))
                replaced_parts = await asyncio.to_thread(_holders, store, state, held_run)
            rows = pa.concat_tables(written)
            applied = await backend.apply([ChangePage(ROWS, "lsf", rows)])
            line = lines.last()
            new_rows = 60 * _TOUCHED
            figures = _written(line)
            assert figures["rows_written"] == new_rows + sum(replaced_parts.values()), (change, figures)
            assert line["parts_read"] == len(replaced_parts), (change, line)
            rewritten = {name for name in applied.parts["lsf"] if "-c" not in name}
            assert rewritten == set(replaced_parts), (change, rewritten)
            assert figures["rows_carried"] == sum(replaced_parts.values()) - (3 if replaced_parts else 0), figures
            expected = await asyncio.to_thread(_upserted, expected, rows)
            if not replaced_parts:
                per_change.append(figures["rows_written"])
            # the copy's own merges between changes, as the lane runs them: the bound merge keeps each state under
            # copy_parts.TIER_LIMIT, so no change here meets the limit (which writes the newest part)
            while await backend.merge() is not None:
                pass
        assert set(per_change) == {60 * _TOUCHED}, sorted(set(per_change))
        assert (await asyncio.to_thread(_held, store)).equals(expected)
        await asyncio.to_thread(_assert_every_part_listed_and_each_key_once, store)
    finally:
        await backend.close()


async def test_a_state_at_the_tier_limit_takes_a_new_run_into_its_newest_part_and_keeps_the_limit(
    store: SharedArrowStore, lines: _Lines
) -> None:
    """``copy_parts.TIER_LIMIT`` (24 parts a scope, Pace 2026-11-29) holds with arrival parts: VA holds 24 one-run
    parts of 100 rows (runs 0, 2, ..., 46, all listed). A change brings run 13 (20 rows), which no part holds. VA does
    not pass 24 parts: the run lands in VA's newest part (run 46's), rewritten under a name stretched to cover runs
    13-46 (its held name dropped), and that part's list names both runs. Rows written: 120, the newest part's 100 plus
    the change's 20; 1 part read. Flips if a state at the limit takes an arrival part of its own (25 parts), or the
    rewritten part loses its list or names the wrong rows."""
    runs = list(range(0, 48, 2))
    held = await asyncio.to_thread(
        _seed, store, {_name("VA", [run], level=0): _listed(_rows("VA", run, range(100))) for run in runs}
    )
    backend = _backend(store)
    try:
        written = _rows("VA", 13, range(20), votes=5)
        applied = await backend.apply([ChangePage(ROWS, "lsf", written)])
        line = lines.last()
        into = tier_part("VA", 0, _FIRST_RUN + 13, _FIRST_RUN + 46)
        assert dict(applied.parts["lsf"]) == {into: True, _name("VA", [46], level=0): False}, line
        figures = _written(line)
        assert (line["parts_read"], figures["rows_written"], figures["rows_carried"]) == (1, 120, 100), figures
        footers = await asyncio.to_thread(_footers, store)
        assert len(footers) == 24
        listed, _ = footers[into]
        assert listed is not None
        assert listed.column("run").to_pylist() == [_FIRST_RUN + 13, _FIRST_RUN + 46]
        assert listed.column("rows").to_pylist() == [20, 100]
        expected = await asyncio.to_thread(_upserted, held, written)
        assert (await asyncio.to_thread(_held, store)).equals(expected)
        await asyncio.to_thread(_assert_every_part_listed_and_each_key_once, store)
    finally:
        await backend.close()
