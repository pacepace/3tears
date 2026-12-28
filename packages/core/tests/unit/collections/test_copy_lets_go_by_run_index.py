"""A let-go finds a run's rows by its state's run index, the union of its parts' footer run lists, never by the run
range a part's name carries (``design-copy-writes-only-what-changed.md`` 2.7, order C7; tests T5, its let-go half, and
T11, its 3tears half).

Why (run 16, 2026-12-07): since order C5 a new run, and a key of a held run no part holds, lands in an arrival part
whose range overlaps the state's other parts. A let-go that found a run's part as the one tier whose range covered it
kept the rows of every other part holding the run, past their retention, and mapped a covering part for nothing.

The parts here overlap in range on purpose: part ``i`` of a state holds runs ``i, i + 10, ..., i + 40``, so run 17 is
held by part 7 while part 9's range (runs 9-49) is the last to start at or below it. The counts are the copy's own log
line for a let-go (``parts_read``, ``written_by_table``).
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pytest

from packages.core.tests.unit.collections import copy_hooks
from threetears.core.collections import shared_copy
from threetears.core.collections.copy_parts import (
    TIER_TARGET,
    PartRule,
    run_list,
    run_list_of,
    tier_part,
    with_run_list,
)
from threetears.core.collections.shared_copy import ROWS, ChangePage, SharedCopyBackend, held_parts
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
#: a table whose change sets the let-go off (``copy_hooks.LetsGoWith``'s ``when``), held whole
TRIGGER = pa.schema([pa.field("n", pa.int64())])
TRIGGER_RULE = PartRule("trigger", ("n",))
SETTLED = PartRule("settle_runs", ("state", "run_id"), scope_column="state", run_column="run_id")

#: a real LSF run id's digits (14)
_FIRST_RUN = 17_937_446_339_260
_PARTS = 10
_RUNS_A_PART = 5
_ROWS_A_RUN = 20
#: run 17's keys an arrival part holds beside part 7's (candidates 20-29: keys of a held run no part held, order C5)
_ARRIVAL_KEYS = 10
#: the arrival part's other run, so its range (17-55) overlaps parts 8 and 9 and it is rewritten, not dropped
_ARRIVAL_OTHER_RUN = 55


def _run_rows(state: str, run: int, votes: int = 0, first_candidate: int = 0, count: int = _ROWS_A_RUN) -> pa.Table:
    """one (state, run)'s rows (``run`` an index from 0)."""
    return pa.table(
        {
            "state": pa.array([state] * count, pa.string()),
            "run_id": pa.array([_FIRST_RUN + run] * count, pa.int64()),
            "candidate_id": pa.array(np.arange(first_candidate, first_candidate + count), pa.int64()),
            "votes": pa.array(np.full(count, votes), pa.int64()),
        },
        schema=SCHEMA,
    )


def _trigger_rows() -> pa.Table:
    return pa.table({"n": pa.array([1], pa.int64())}, schema=TRIGGER)


def _part_runs(place: int) -> list[int]:
    """the runs part ``place`` of a state holds: interleaved, so the parts' ranges overlap."""
    return [place + _PARTS * step for step in range(_RUNS_A_PART)]


def _name(state: str, place: int) -> str:
    runs = _part_runs(place)
    return tier_part(state, 0, _FIRST_RUN + runs[0], _FIRST_RUN + runs[-1])


def _arrival_name(state: str) -> str:
    return tier_part(state, 0, _FIRST_RUN + 17, _FIRST_RUN + _ARRIVAL_OTHER_RUN, origin="c", seq=0, ordinal=0)


def _sorted(rows: pa.Table) -> pa.Table:
    return rows.sort_by([(column, "ascending") for column in _KEY]).combine_chunks()


def _listed(rows: pa.Table) -> pa.Table:
    rows = _sorted(rows)
    return with_run_list(rows, run_list(rows, "run_id", None))


def _seeded(store: SharedArrowStore, states: Sequence[str], *, arrival: bool = False) -> pa.Table:
    """publish each state's ten parts (and, with ``arrival``, an arrival part holding more keys of run 17 and run 55
    of its own) as the copy's first version, each carrying its run list in its footer, written into a result slot and
    linked as the copy's apply worker writes and the copy publishes them; the rows held."""
    parts = {
        _name(state, place): _listed(pa.concat_tables([_run_rows(state, run) for run in _part_runs(place)]))
        for state in states
        for place in range(_PARTS)
    }
    if arrival:
        for state in states:
            parts[_arrival_name(state)] = _listed(
                pa.concat_tables(
                    [
                        _run_rows(state, 17, first_candidate=_ROWS_A_RUN, count=_ARRIVAL_KEYS),
                        _run_rows(state, _ARRIVAL_OTHER_RUN, count=_ARRIVAL_KEYS),
                    ]
                )
            )
    names = sorted(parts)
    slot = store.reserve(256 << 20)
    slot.write({f"p{at}": parts[name] for at, name in enumerate(names)})
    segment = store.claim(slot)
    assert segment is not None
    try:
        linked = {name: segment.files[f"p{at}"] for at, name in enumerate(names)}
        store.publish("c-0", {"lsf": Parts(schema=SCHEMA, parts=linked)})
    finally:
        segment.close()
    return _sorted(pa.concat_tables([rows.replace_schema_metadata(None) for rows in parts.values()]))


def _held(store: SharedArrowStore, table: str = "lsf", schema: pa.Schema = SCHEMA) -> pa.Table:
    current = store.current
    assert current is not None
    with read_version(store.root, current.name) as mapped:
        rows = mapped.tables.get(table, schema.empty_table())
        held = pa.table({name: rows[name].combine_chunks() for name in schema.names}, schema=schema)
    return held.sort_by([(column, "ascending") for column in schema.names]).combine_chunks()


def _files(store: SharedArrowStore, table: str = "lsf") -> dict[str, str]:
    current = store.current
    assert current is not None
    return {part: str(path) for part, path in held_parts(store.root, current.name, table).items()}


def _without_run(rows: pa.Table, states: Sequence[str], run: int) -> pa.Table:
    gone = pc.and_(
        pc.is_in(rows["state"], value_set=pa.array(list(states))), pc.equal(rows["run_id"], _FIRST_RUN + run)
    )
    return rows.filter(pc.invert(gone))


class _Lines(logging.Handler):
    """each log line's fields, by its message."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: list[tuple[str, dict[str, Any]]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append((record.getMessage(), dict(getattr(record, "extra_data", None) or {})))

    def said(self, message: str) -> list[dict[str, Any]]:
        return [data for said, data in self.lines if said == message]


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
    return SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)


def _backend(
    store: SharedArrowStore, hooks: Any, tables: Sequence[tuple[str, pa.Schema, PartRule]]
) -> SharedCopyBackend:
    """made after any seed's publish, so its first change is ``c-1``."""
    return SharedCopyBackend(
        store,
        {name: schema for name, schema, _ in tables},
        {name: rule for name, _, rule in tables},
        hooks=hooks,
        merges=copy_hooks.MergesNone(),
        preload=(copy_hooks.__name__,),
    )


def _held_and_expected(store: SharedArrowStore, held: pa.Table, gone: tuple[str, ...]) -> bool:
    """whether the store holds exactly the seeded rows less run 17 of ``gone``: read, sorted and compared in the
    caller's thread, never on the loop it tests (every row of 510 parts, ~4x the work from 51 to 200 states)."""
    return bool(_held(store).equals(_sorted(_without_run(held, gone, 17))))


async def test_a_run_held_in_a_range_named_part_and_an_overlapping_arrival_part_is_let_go_from_both(
    store: SharedArrowStore, lines: _Lines
) -> None:
    """Run 17 of VA sits in part 7 (range 7-47) and in an arrival part (range 17-55, overlapping parts 8 and 9). After
    its let-go no row of run 17 is left anywhere, every other row is as it was, and only the two parts whose run lists
    name run 17 were mapped and rewritten: 80 rows written of part 7 (its 100 less run 17's 20) and 10 of the arrival
    part (its 20 less run 17's 10). Flips if the let-go finds a run's part by range: the arrival part's range is the
    last to start at or below run 17 and covers it, so part 7's 20 rows of run 17 stay past their retention."""
    held = await asyncio.to_thread(_seeded, store, ("VA", "NC"), arrival=True)
    backend = _backend(
        store,
        copy_hooks.LetsGoWith("lsf", ("state", "run_id"), (("VA", _FIRST_RUN + 17),), when="trigger"),
        [("lsf", SCHEMA, TIERED), ("trigger", TRIGGER, TRIGGER_RULE)],
    )
    try:
        before = await asyncio.to_thread(_files, store)
        await backend.apply([ChangePage(ROWS, "trigger", _trigger_rows())])
        after = await asyncio.to_thread(_files, store)
        rewritten = {part for part in after if before.get(part) != after[part]}
        assert rewritten == {_name("VA", 7), _arrival_name("VA")}
        assert set(after) == set(before)
        now = await asyncio.to_thread(_held, store)
        assert not pc.any(pc.and_(pc.equal(now["state"], "VA"), pc.equal(now["run_id"], _FIRST_RUN + 17))).as_py(), (
            "a row of the let-go run is left"
        )
        assert now.equals(await asyncio.to_thread(lambda: _sorted(_without_run(held, ("VA",), 17))))
        for part in rewritten:
            listed = await asyncio.to_thread(_run_list_at, after[part])
            assert listed is not None and _FIRST_RUN + 17 not in listed.column("run").to_pylist()
        let_go = lines.said("a change's let-go written")
        assert len(let_go) == 1, lines.lines
        line = let_go[0]
        assert line["parts_read"] == 2, line
        assert line["rows_lost"] == {"lsf": _ROWS_A_RUN + _ARRIVAL_KEYS}, line
        assert line["written_by_table"]["lsf"]["rows_written"] == (_RUNS_A_PART - 1) * _ROWS_A_RUN + _ARRIVAL_KEYS
        assert line["written_by_table"]["lsf"]["parts"] == 2, line
    finally:
        await backend.close()


async def test_a_let_go_of_three_states_runs_maps_only_the_parts_their_lists_name_of_51_states(
    store: SharedArrowStore, lines: _Lines
) -> None:
    """T5, its let-go half: on a table of 51 states, ten parts each, a let-go of run 17 of three states maps three
    parts (each state's part 7, whose list names run 17), rewrites them, and leaves every other row. Flips if a let-go
    maps parts by range (part 9, whose range is the last to start at or below run 17, is mapped and run 17 kept) or
    maps a state's every part."""
    states = tuple(f"S{n:02d}" for n in range(51))
    # seeded off the loop: 510 parts written and published synchronously
    held = await asyncio.to_thread(_seeded, store, states)
    gone = ("S03", "S20", "S44")
    backend = _backend(
        store,
        copy_hooks.LetsGoWith("lsf", ("state", "run_id"), tuple((s, _FIRST_RUN + 17) for s in gone), when="trigger"),
        [("lsf", SCHEMA, TIERED), ("trigger", TRIGGER, TRIGGER_RULE)],
    )
    try:
        before = await asyncio.to_thread(_files, store)
        await backend.apply([ChangePage(ROWS, "trigger", _trigger_rows())])
        after = await asyncio.to_thread(_files, store)
        assert {part for part in after if before.get(part) != after[part]} == {_name(s, 7) for s in gone}
        assert await asyncio.to_thread(_held_and_expected, store, held, gone)
        (line,) = lines.said("a change's let-go written")
        assert line["parts_read"] == len(gone), line
        assert line["rows_lost"] == {"lsf": len(gone) * _ROWS_A_RUN}, line
    finally:
        await backend.close()


def _run_list_at(path: str) -> pa.Table | None:
    """the run list a part's file footer carries: the async tests read it on a thread, never on the loop."""
    with pa.memory_map(path, "r") as source:
        return run_list_of(pa.ipc.open_file(source).schema.metadata)


def _settled_parts(store: SharedArrowStore) -> dict[str, list[int]]:
    """each held ``settle_runs`` part's runs, from its footer list (as indexes from the first run)."""
    found: dict[str, list[int]] = {}
    for part, path in _files(store, "settle_runs").items():
        with pa.memory_map(path, "r") as source:
            listed = run_list_of(pa.ipc.open_file(source).schema.metadata)
        assert listed is not None, part
        found[part] = [run - _FIRST_RUN for run in listed.column("run").to_pylist()]
    return found


async def test_derived_runs_land_in_arrival_parts_and_a_thinning_step_rewrites_only_the_part_holding_its_run(
    store: SharedArrowStore, lines: _Lines
) -> None:
    """T11, its 3tears half: a derived per-run table (as reports' ``lsf_settle_runs``) gets each change's runs in an
    arrival part of their own, marked with the publish (``c<seq>.<ordinal>``); a thinning step reads the thinned run's
    rows by :meth:`AppliedTables.table`'s ``runs`` and lets them go, mapping and rewriting only the part whose list
    names the run. Runs 2 and 9 land together (range 2-9), then 4 and 5 (4-5), then 6 (6-6), which thins run 9. Flips
    if the let-go finds run 9 by range (the part of range 6-6 is the last to start at or below it and does not cover
    it: run 9 is kept), or if ``table(runs=)`` is missing."""
    backend = _backend(
        store,
        copy_hooks.ThinsSettledRuns("lsf", "settle_runs", thin=(_FIRST_RUN + 9,), at=_FIRST_RUN + 6),
        [("lsf", SCHEMA, TIERED), ("settle_runs", copy_hooks.SETTLED_RUNS, SETTLED)],
    )
    try:
        await backend.apply([ChangePage(ROWS, "lsf", pa.concat_tables([_run_rows("VA", 2), _run_rows("VA", 9)]))])
        await backend.apply([ChangePage(ROWS, "lsf", pa.concat_tables([_run_rows("VA", 4), _run_rows("VA", 5)]))])
        settled = await asyncio.to_thread(_settled_parts, store)
        assert sorted(settled.values()) == [[2, 9], [4, 5]], settled
        assert all(re.search(r"-0-c\d+\.\d+$", part) for part in settled), settled
        assert not lines.said("a change's let-go written")
        await backend.apply([ChangePage(ROWS, "lsf", _run_rows("VA", 6))])
        (line,) = lines.said("a change's let-go written")
        assert line["parts_read"] == 1, line
        assert line["rows_lost"] == {"settle_runs": 1}, line
        assert line["written_by_table"]["settle_runs"]["rows_written"] == 1, line
        settled = await asyncio.to_thread(_settled_parts, store)
        assert sorted(settled.values()) == [[2], [4, 5], [6]], settled
        assert all(re.search(r"-0-c\d+\.\d+$", part) for part in settled), settled
        assert (await asyncio.to_thread(_held, store, "settle_runs", copy_hooks.SETTLED_RUNS))[
            "run_id"
        ].to_pylist() == [_FIRST_RUN + run for run in (2, 4, 5, 6)]
    finally:
        await backend.close()


#: a scope over ``copy_parts._RANGED_SCOPE_MAX`` (60) characters: its marked part names drop their range
_LONG = "L" * 70


def _seeded_range_less(store: SharedArrowStore) -> None:
    """publish 24 one-run arrival parts of the long scope (runs 0, 2, ..., 46), each marked and so range-less, made by
    publishes 0-23; the version is the copy's 30th, so its next change is publish 31."""
    parts = {
        tier_part(_LONG, 0, _FIRST_RUN + run, _FIRST_RUN + run, origin="c", seq=at, ordinal=0): _listed(
            _run_rows(_LONG, run)
        )
        for at, run in enumerate(range(0, 48, 2))
    }
    names = sorted(parts)
    slot = store.reserve(64 << 20)
    slot.write({f"p{at}": parts[name] for at, name in enumerate(names)})
    segment = store.claim(slot)
    assert segment is not None
    try:
        store.publish(
            "c-30", {"lsf": Parts(schema=SCHEMA, parts={n: segment.files[f"p{at}"] for at, n in enumerate(names)})}
        )
    finally:
        segment.close()


async def test_a_long_scope_at_the_tier_limit_holding_only_range_less_parts_keeps_the_limit(
    store: SharedArrowStore,
) -> None:
    """``copy_parts.TIER_LIMIT`` (24) with range-less names: a scope over 60 characters holds 24 arrival parts, whose
    marked names carry no range (``copy_parts.tier_part``). A change brings run 13, which no part holds. The limit
    holds only if the stretch at the limit finds the state's newest part by its name's scope and its run list. Flips if
    parts are found by ``tier_of`` alone, which reads no range-less name: the state then took a 25th part (shown
    2026-12-07 on order C7's head), and a part more with each change after, the bound merge finding none either."""
    await asyncio.to_thread(_seeded_range_less, store)
    held = await asyncio.to_thread(_held, store)
    backend = _backend(store, None, [("lsf", SCHEMA, TIERED)])
    try:
        written = _run_rows(_LONG, 13)
        await backend.apply([ChangePage(ROWS, "lsf", written)])
        files = await asyncio.to_thread(_files, store)
        assert len(files) <= 24, sorted(files)
        now = await asyncio.to_thread(_held, store)
        assert now.equals(await asyncio.to_thread(_sorted, pa.concat_tables([held, written])))
    finally:
        await backend.close()


async def test_the_bound_merge_brings_a_long_scope_of_range_less_parts_back_to_its_target(
    store: SharedArrowStore,
) -> None:
    """``copy_parts.TIER_MERGE_AT`` (20) with range-less names: the copy's bound merge finds a scope over 60
    characters holding 24 arrival parts (names with no range) by its name's scope and run lists, and merges it to
    ``copy_parts.TIER_TARGET`` (8) parts, every row kept, the merged part named by its runs' range. Flips if the
    bound merge finds parts by ``tier_of`` alone: it found none of these and merged nothing (shown 2026-12-07)."""
    await asyncio.to_thread(_seeded_range_less, store)
    held = await asyncio.to_thread(_held, store)
    backend = _backend(store, None, [("lsf", SCHEMA, TIERED)])
    try:
        merged = await backend.merge()
        assert merged is not None and merged.table == "lsf"
        files = await asyncio.to_thread(_files, store)
        assert len(files) == TIER_TARGET, sorted(files)
        assert (await asyncio.to_thread(_held, store)).equals(held)
        assert await backend.merge() is None
    finally:
        await backend.close()
