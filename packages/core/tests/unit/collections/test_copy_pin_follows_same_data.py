"""A pin that follows same-data versions (``shared_arrow.FollowingPin``, ``SharedArrowStore.follow``): moved onto each
version the copy's merge publishes on the pinned one (``SharedCopyBackend.merge``, a publish with ``same_data``), and
onto nothing else.

The shape is the one measured on cobalt dev (2026-12-14, 10:37:56-10:38:02Z): a change, its let-go, the first tier
merge, the index pin taken on that merge, then a run of merges about one a second. The pin kept the first merge's
version, and with it every part the merges after it rewrote: 1.9 GiB on each of two pods against the store's
8,589,934,592-byte bound, until a change of 50,045,252 bytes was refused. The contracts pinned here:

- a pin across a run of same-data publishes ends on the newest, every older version retired and the files only they
  named gone from the store's directory (no superseded byte held);
- a pin stops just before the first publish that is not a same-data one (a change, a let-go), and its version stays
  readable and unchanged;
- a merge that drops a row (a key held twice, its older row let go) is not a same-data publish: the pin stays;
- a reader that took its version from the pin keeps it while the pin moves;
- the pin's work a publish is a fixed few calls, whatever the version's files.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from types import FrameType
from typing import Any

import numpy as np
import pyarrow as pa  # type: ignore[import-untyped]
import pyarrow.compute as pc  # type: ignore[import-untyped]
import pytest

from packages.core.tests.unit.collections import copy_hooks
from threetears.core.arrow_keys import KEY_ORDER_MARK
from threetears.core.collections.copy_parts import PartRule, tier_of
from threetears.core.collections.shared_copy import ROWS, ChangePage, SharedCopyBackend, held_parts
from threetears.core.shared_arrow import FollowingPin, Parts, SharedArrowStore, read_version, version_files

RUN_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
_RUN_KEY = ("state", "run_id", "candidate_id")
BY_RUN = PartRule("runs", _RUN_KEY, scope_column="state", run_column="run_id")
_STATES = ("S0", "S1", "S2", "S3")
#: runs a state; the merge by count merges a state's first ten, its newest left alone (``ByCount``)
_RUNS = 12
#: the run the let-go takes after the last change (the change's let-go publish, as reports' retention's)
_LET_GO = (("S0", _RUNS),)


def _run_rows(run: int, states: tuple[str, ...] = _STATES, votes: int = 0) -> pa.Table:
    count = 50
    return pa.table(
        {
            "state": pa.array([state for state in states for _ in range(count)], pa.string()),
            "run_id": pa.array([run] * count * len(states), pa.int64()),
            "candidate_id": pa.array(np.tile(np.arange(count), len(states)), pa.int64()),
            "votes": pa.array(np.full(count * len(states), votes or run), pa.int64()),
        },
        schema=RUN_SCHEMA,
    )


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)


@pytest.fixture
async def backend(store: SharedArrowStore) -> AsyncIterator[SharedCopyBackend]:
    held = SharedCopyBackend(
        store,
        {"runs": RUN_SCHEMA},
        {"runs": BY_RUN},
        hooks=copy_hooks.LetsGo("runs", ("state", "run_id"), _LET_GO),
        preload=(copy_hooks.__name__,),
        pack_below=0,
    )
    yield held
    await held.close()


async def _night(store: SharedArrowStore, backend: SharedCopyBackend) -> tuple[str, str]:
    """the measured shape up to the pin: a change a run, the last one's let-go, then the first merge. The change's
    version and the let-go's (the version the merge was published on)."""
    for run in range(1, _RUNS):
        await backend.apply([ChangePage(ROWS, "runs", _run_rows(run))])
    applied = await backend.apply([ChangePage(ROWS, "runs", _run_rows(_RUNS))])
    assert applied.let_go is not None and applied.let_go.rows == {"runs": 50}, "the change publishes its let-go"
    let_go = _current(store)
    assert let_go != applied.version
    merged = await backend.merge()
    assert merged is not None
    return applied.version, let_go


def _current(store: SharedArrowStore) -> str:
    current = store.current
    assert current is not None
    return current.name


def _rows(store: SharedArrowStore, version: str) -> pa.Table:
    with read_version(store.root, version) as mapped:
        rows = mapped.tables["runs"]
        held = pa.table({name: rows[name].combine_chunks() for name in RUN_SCHEMA.names}, schema=RUN_SCHEMA)
    return held.sort_by([(column, "ascending") for column in _RUN_KEY]).combine_chunks()


def _files(store: SharedArrowStore, version: str) -> dict[str, Path]:
    """each file a version names, by its path's identity (shared files are one path)."""
    return {str(held.path): held.path for held in version_files(store.root, version).values()}


async def _follow(store: SharedArrowStore) -> FollowingPin:
    return await store.afollow()


async def test_a_pin_on_a_merge_follows_the_merges_after_it_and_holds_no_superseded_bytes(
    store: SharedArrowStore, backend: SharedCopyBackend
) -> None:
    """Flips if a pin keeps the version it was taken on while the copy publishes merges of the same data on it (the
    dev pods' 1.9 GiB, 2026-12-14): the pin, taken on the first merge after a change and its let-go, ends on the
    newest merge, every version before it retired and every file only they named gone from the directory."""
    await _night(store, backend)
    pinned_on = _current(store)
    rows = await asyncio.to_thread(_rows, store, pinned_on)
    pin = await _follow(store)
    try:
        assert pin.version == pinned_on
        kept = await asyncio.to_thread(_files, store, pinned_on)
        merged = []
        while (done := await backend.merge()) is not None:
            merged.append(done.version)
        assert len(merged) == len(_STATES) - 1, merged
        newest = _current(store)
        assert pin.version == newest == merged[-1]
        assert pin.steps == len(merged)
        await asyncio.to_thread(store.settle)
        status = store.status()
        assert status["versions"] == [newest], "every version before the newest is retired"
        now = await asyncio.to_thread(_files, store, newest)
        superseded = [path for name, path in kept.items() if name not in now]
        assert superseded, "the merges rewrote parts the pinned version named"
        held = sum(path.stat().st_size for path in superseded if path.exists())
        assert held == 0, f"{held} superseded bytes still in the store's directory"
        # the store counts only the newest version's files now (and its own small files beside them)
        assert status["held_bytes"] <= sum(path.stat().st_size for path in now.values()) + (64 << 10)
        assert status["pins_moved"] == len(merged)
        # the promise kept: the pin reads exactly the rows it was taken on
        assert (await asyncio.to_thread(_rows, store, pin.version)).equals(rows)
    finally:
        await pin.arelease()


async def test_a_pin_stops_on_the_last_merge_before_a_change(
    store: SharedArrowStore, backend: SharedCopyBackend
) -> None:
    """Flips if a pin crosses a version that is not a merge of its data: pinned on a merge, it follows the next
    merge, then stays on it through a change and the merges after the change, readable and unchanged."""
    await _night(store, backend)
    pin = await _follow(store)
    try:
        second = await backend.merge()
        assert second is not None and pin.version == second.version
        rows = await asyncio.to_thread(_rows, store, second.version)
        applied = await backend.apply([ChangePage(ROWS, "runs", _run_rows(_RUNS + 1, ("S2",), votes=-7))])
        assert pin.version == second.version
        after = []
        while (done := await backend.merge()) is not None:
            after.append(done.version)
        assert after, "merges follow the change"
        assert pin.version == second.version and pin.steps == 1
        assert _current(store) not in (second.version, applied.version)
        await asyncio.to_thread(store.settle)
        assert second.version in store.status()["versions"]
        assert (await asyncio.to_thread(_rows, store, pin.version)).equals(rows)
    finally:
        await pin.arelease()
    await asyncio.to_thread(store.settle)
    assert store.status()["versions"] == [_current(store)]


async def test_a_change_leaves_the_pin_where_it_is(store: SharedArrowStore, backend: SharedCopyBackend) -> None:
    """Flips if a publish that changes rows moves the pin (the mark taken for sameness: a let-go, a landing and a
    settle keep their base's mark): the pin stays, its version readable with the rows it held."""
    await backend.apply([ChangePage(ROWS, "runs", _run_rows(1))])
    pin = await _follow(store)
    try:
        pinned_on = pin.version
        rows = await asyncio.to_thread(_rows, store, pinned_on)
        await backend.apply([ChangePage(ROWS, "runs", _run_rows(1, votes=99))])
        assert _current(store) != pinned_on
        assert pin.version == pinned_on and pin.steps == 0
        await asyncio.to_thread(store.settle)
        assert pinned_on in store.status()["versions"]
        assert (await asyncio.to_thread(_rows, store, pinned_on)).equals(rows)
    finally:
        await pin.arelease()


def _marked(rows: pa.Table) -> pa.Table:
    """rows in key order, saying so as a copy's writer does."""
    ordered = rows.sort_by([(column, "ascending") for column in _RUN_KEY]).combine_chunks()
    return ordered.replace_schema_metadata({KEY_ORDER_MARK: json.dumps(list(_RUN_KEY)).encode()})


async def test_a_merge_that_drops_a_row_of_a_key_held_twice_leaves_the_pin_where_it_is(
    store: SharedArrowStore, backend: SharedCopyBackend
) -> None:
    """Flips if a merge that lets go of a row is said to hold its base's data: a key held twice (each state's run-2
    tier also holds a newer row of run 1's candidate 5, a fault no writer of today makes), a pin on that version, then
    a merge keeping the newer row and dropping the older. The pin promises exactly its version's rows, so it stays,
    its version readable with both rows as before, ``pins_moved`` unchanged."""
    for run in range(1, _RUNS):
        await backend.apply([ChangePage(ROWS, "runs", _run_rows(run))])
    current = store.current
    assert current is not None
    held = await asyncio.to_thread(held_parts, store.root, current.name, "runs")
    second_tiers = {}
    for part in held:
        tier = tier_of(part)
        if tier is not None and tier[2] == 2:
            second_tiers[tier[0]] = part
    assert sorted(second_tiers) == sorted(_STATES), held
    twice = {
        part: _marked(
            pa.concat_tables(
                [
                    _run_rows(2, (state,)),
                    _run_rows(1, (state,), votes=777).filter(pc.equal(pc.field("candidate_id"), 5)),
                ]
            )
        )
        for state, part in second_tiers.items()
    }
    store.publish("planted", {"runs": Parts(schema=RUN_SCHEMA, parts=dict(twice))}, base=current.name)
    pin = await _follow(store)
    try:
        assert pin.version == "planted"
        rows = await asyncio.to_thread(_rows, store, "planted")
        held_twice = rows.filter(pc.and_(pc.equal(rows["run_id"], 1), pc.equal(rows["candidate_id"], 5))).num_rows
        assert held_twice == 2 * len(_STATES), "each state holds run 1's candidate 5 twice"
        moved = store.status()["pins_moved"]
        merged = await backend.merge()
        assert merged is not None and merged.superseded == 1, "the merge kept the newer row and dropped the older"
        assert _current(store) == merged.version != "planted"
        assert pin.version == "planted" and pin.steps == 0
        assert store.status()["pins_moved"] == moved
        await asyncio.to_thread(store.settle)
        assert "planted" in store.status()["versions"]
        assert (await asyncio.to_thread(_rows, store, "planted")).equals(rows)
    finally:
        await pin.arelease()


async def test_a_read_in_flight_keeps_the_version_it_took_while_the_pin_moves(
    store: SharedArrowStore, backend: SharedCopyBackend
) -> None:
    """Flips if the pin's move takes a version from under a reader: a reader leased the pin's version and mapped it;
    the pin moves on across the merges; the reader still reads its version, and once it lets go the version goes."""
    await _night(store, backend)
    pin = await _follow(store)
    try:
        took = await pin.alease()
        try:
            read_at = took.version.name
            expected = await asyncio.to_thread(_rows, store, read_at)
            while await backend.merge() is not None:
                pass
            assert pin.version != read_at
            await asyncio.to_thread(store.settle)
            assert read_at in store.status()["versions"], "the reader's version is kept while it reads"
            assert (await asyncio.to_thread(_rows, store, read_at)).equals(expected)
        finally:
            await took.arelease()
        await asyncio.to_thread(store.settle)
        assert read_at not in store.status()["versions"]
    finally:
        await pin.arelease()


class _Calls:
    """every call the publishing thread makes to a function named in ``names``, counted by name
    (``test_shared_copy._Calls``' way of counting work)."""

    def __init__(self, names: frozenset[str]) -> None:
        self.names = names
        self.seen: dict[str, int] = dict.fromkeys(names, 0)
        self._lock = threading.Lock()
        #: the publishing thread's calls only: the store's own thread sweeps when it is woken, a timing of its own
        self._thread = threading.get_ident()

    def __call__(self, frame: FrameType, event: str, arg: Any) -> None:
        if event == "call" and frame.f_code.co_name in self.names and threading.get_ident() == self._thread:
            with self._lock:
                self.seen[frame.f_code.co_name] += 1

    def __enter__(self) -> _Calls:
        sys.setprofile(self)
        threading.setprofile_all_threads(self)
        return self

    def __exit__(self, *exc: object) -> None:
        threading.setprofile_all_threads(None)
        sys.setprofile(None)


#: what reads a version's files or a directory: none of it is the pin's to do
_SCANS = frozenset({"version_files", "_parsed_manifest", "directory_files", "_files_of", "_described", "scandir"})
#: the pin's own work a publish
_PIN_WORK = frozenset({"_same_data_of", "_chained", "_move_pins", "step_onto"})


def _merges(store: SharedArrowStore, parts: int, publishes: int, *, pinned: bool) -> tuple[dict[str, int], int]:
    """``publishes`` same-data publishes over a version of ``parts`` parts, each rewriting one part, with a following
    pin or none: the calls counted, and the pin's moves."""
    table = pa.table({"v": pa.array([1], pa.int64())})
    base = f"p{parts}-0"
    store.publish(base, {"t": Parts(table.schema, {f"part{at}": table for at in range(parts)})})
    pin = store.follow() if pinned else None
    try:
        with _Calls(_SCANS | _PIN_WORK) as calls:
            for step in range(1, publishes + 1):
                name = f"p{parts}-{step}"
                store.publish(
                    name, {"t": Parts(table.schema, {f"part{step % parts}": table})}, base=base, same_data=True
                )
                base = name
        return calls.seen, 0 if pin is None else pin.steps
    finally:
        if pin is not None:
            pin.release()


def test_the_pins_work_a_publish_is_a_fixed_few_calls_whatever_the_versions_files(tmp_path: Path) -> None:
    """Flips if following reads a version's files or walks the versions: over 30 same-data publishes the scans are
    the same with a pin as without, and the pin's own calls are a fixed few a publish, the same at 20 parts as at
    400."""
    small = SharedArrowStore(tmp_path / "small", max_bytes=1 << 30)
    large = SharedArrowStore(tmp_path / "large", max_bytes=1 << 30)
    bare = SharedArrowStore(tmp_path / "bare", max_bytes=1 << 30)
    publishes = 30
    at_small, moved_small = _merges(small, 20, publishes, pinned=True)
    at_large, moved_large = _merges(large, 400, publishes, pinned=True)
    without, _ = _merges(bare, 400, publishes, pinned=False)
    assert moved_small == moved_large == publishes
    for name in _PIN_WORK:
        assert at_small[name] == at_large[name], (name, at_small[name], at_large[name])
    assert at_large["_same_data_of"] == publishes
    assert at_large["step_onto"] == publishes
    for name in _SCANS:
        assert at_large[name] == without[name], (name, at_large[name], without[name])


def test_a_pin_asked_for_a_version_just_merged_over_is_taken_on_the_merge(tmp_path: Path) -> None:
    """Flips if a pin asked for a version a publish old (a caller named the current version, and a merge landed
    before its follow) is held where it was asked and never moves: it is taken on the current version when that holds
    the same data, and held as asked when a change came between."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    table = pa.table({"v": pa.array([1], pa.int64())})
    store.publish("a", {"t": Parts(table.schema, {"one": table, "two": table})})
    store.publish("b", {"t": Parts(table.schema, {"one": table})}, base="a", same_data=True)
    pin = store.follow("a")
    try:
        assert pin.version == "b"
    finally:
        pin.release()
    with store.lease("b"):
        # a caller named "b"; a change lands before its follow
        store.publish("c", {"t": Parts(table.schema, {"two": table})}, base="b")
        held = store.follow("b")
    try:
        assert held.version == "b"
        store.publish("d", {"t": Parts(table.schema, {"one": table})}, base="c", same_data=True)
        assert held.version == "b" and held.steps == 0
    finally:
        held.release()
