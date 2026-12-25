"""A change's keys find the parts that may hold them by their state's run index, the union of the state's parts' footer
run lists, never by the run ranges the parts' names carry (``design-copy-writes-only-what-changed.md`` 2.3 steps 3-4,
order C4; test T5, its apply half).

Why (run 16, 2026-12-07): a run landed in whichever held tier's range covered it. Once parts may overlap in run range
(a new run of the backfill in an arrival part of its own, order C5), a range no longer says which part holds a key: the
covering tier is the wrong part, its rows are read and written for nothing, and the key's held row stays beside the new
one. Routed by run lists, the change reads only the parts whose list names a run it touches.

The parts here overlap in range on purpose: part ``i`` of a state holds runs ``i, i + 10, ..., i + 40``. Run ``17`` is
held by part 7, while the range of part 9 (runs 9-49) is the last to start at or below it. The count is the copy's own
log line (``parts_read``), the apply's front door.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pytest

from packages.core.tests.unit.collections import copy_hooks
from threetears.core.arrow_keys import rows_not_named
from threetears.core.collections import shared_copy
from threetears.core.collections.copy_parts import PartRule, run_list, tier_part, with_run_list
from threetears.core.collections.shared_copy import KEYS, ROWS, ChangePage, SharedCopyBackend, held_parts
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
_PARTS = 10
_RUNS_A_PART = 5
_ROWS_A_RUN = 20
_STATES = ("NC", "VA")


def _run_rows(state: str, run: int, votes: int = 0) -> pa.Table:
    """one (state, run)'s rows (``run`` an index from 0)."""
    return pa.table(
        {
            "state": pa.array([state] * _ROWS_A_RUN, pa.string()),
            "run_id": pa.array([_FIRST_RUN + run] * _ROWS_A_RUN, pa.int64()),
            "candidate_id": pa.array(np.arange(_ROWS_A_RUN), pa.int64()),
            "votes": pa.array(np.full(_ROWS_A_RUN, votes), pa.int64()),
        },
        schema=SCHEMA,
    )


def _part_runs(place: int) -> list[int]:
    """the runs part ``place`` of a state holds: interleaved, so the parts' ranges overlap."""
    return [place + _PARTS * step for step in range(_RUNS_A_PART)]


def _name(state: str, place: int) -> str:
    runs = _part_runs(place)
    return tier_part(state, 0, _FIRST_RUN + runs[0], _FIRST_RUN + runs[-1])


def _sorted(rows: pa.Table) -> pa.Table:
    return rows.sort_by([(column, "ascending") for column in _KEY]).combine_chunks()


def _part(state: str, place: int, *, listed: bool) -> pa.Table:
    rows = _sorted(pa.concat_tables([_run_rows(state, run) for run in _part_runs(place)]))
    return with_run_list(rows, run_list(rows, "run_id", None)) if listed else rows


def _seeded(store: SharedArrowStore, *, unlisted: frozenset[tuple[str, int]] = frozenset()) -> pa.Table:
    """publish each state's ten parts as the copy's first version, each carrying its run list in its footer but those
    ``unlisted``; the rows held. The parts are written into a result slot and linked, as the copy's apply worker
    writes and the copy publishes them (a part given as rows is written under its table's schema alone)."""
    parts = {
        _name(state, place): _part(state, place, listed=(state, place) not in unlisted)
        for state in _STATES
        for place in range(_PARTS)
    }
    names = sorted(parts)
    slot = store.reserve(64 << 20)
    slot.write({f"p{at}": parts[name] for at, name in enumerate(names)})
    segment = store.claim(slot)
    assert segment is not None
    try:
        linked = {name: segment.files[f"p{at}"] for at, name in enumerate(names)}
        store.publish("c-0", {"lsf": Parts(schema=SCHEMA, parts=linked)})
    finally:
        segment.close()
    return _sorted(pa.concat_tables([rows.replace_schema_metadata(None) for rows in parts.values()]))


def _held(store: SharedArrowStore) -> pa.Table:
    current = store.current
    assert current is not None
    with read_version(store.root, current.name) as mapped:
        rows = mapped.tables["lsf"]
        held = pa.table({name: rows[name].combine_chunks() for name in SCHEMA.names}, schema=SCHEMA)
    return _sorted(held)


def _expected(rows: pa.Table, written: pa.Table, deleted: pa.Table) -> pa.Table:
    """``rows`` with ``written`` upserted and ``deleted``'s keys gone (one code a key)."""
    kept = rows.take(rows_not_named(rows, pa.concat_tables([written.select(_KEY), deleted]), _KEY))
    return _sorted(pa.concat_tables([kept, written]))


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


def _backend(store: SharedArrowStore) -> SharedCopyBackend:
    """made after the seed's publish, so its first change is ``c-1``."""
    return SharedCopyBackend(
        store, {"lsf": SCHEMA}, {"lsf": TIERED}, merges=copy_hooks.MergesNone(), preload=(copy_hooks.__name__,)
    )


async def test_a_change_reads_only_the_parts_whose_run_lists_name_its_runs(
    store: SharedArrowStore, lines: _Lines
) -> None:
    """Flips if a key is routed by run range: run 17's keys would go to part 9 (the last range starting at or below
    it), part 7's held rows would stay beside the change's, and a part no run of the change is in would be read."""
    held = _seeded(store)
    backend = _backend(store)
    try:
        # runs 3 and 17 of VA: held by parts 3 and 7 alone; a key of run 13 (part 3) deleted
        written = pa.concat_tables([_run_rows("VA", 3, votes=5), _run_rows("VA", 17, votes=7)])
        deleted = _run_rows("VA", 13).slice(0, 4).select(_KEY)
        applied = await backend.apply([ChangePage(ROWS, "lsf", written), ChangePage(KEYS, "lsf", deleted)])
        line = lines.said("copy applied a change")[-1]
        assert line["parts_read"] == 2, line
        assert dict(applied.parts["lsf"]) == {_name("VA", 3): True, _name("VA", 7): True}
        assert (await asyncio.to_thread(_held, store)).equals(_expected(held, written, deleted))
        current = store.current
        assert current is not None
        assert set(await asyncio.to_thread(held_parts, store.root, current.name, "lsf")) == {
            _name(state, place) for state in _STATES for place in range(_PARTS)
        }
    finally:
        await backend.close()


async def test_a_part_carrying_no_run_list_is_refused_never_routed_by_range(
    store: SharedArrowStore, lines: _Lines
) -> None:
    """T12 (order C6, ``design-copy-writes-only-what-changed.md`` section 3): a per-run part with no run list in its
    footer is a bug, since every part the copy writes or adopts carries one. A change to its state fails loudly, naming
    the part; nothing is published, the held rows stay as they were, and the state is never read to rebuild an index
    nor routed by run range. Flips back if the expand step returns (C4 routed such a state by range: it read and
    rewrote parts 1-3 here)."""
    held = _seeded(store, unlisted=frozenset({("VA", 0)}))
    before = store.current
    assert before is not None
    backend = _backend(store)
    try:
        written = pa.concat_tables([_run_rows("VA", run, votes=9) for run in (1, 2, 3)])
        with pytest.raises(ValueError, match=r"per-run part 'VA-r\d+-\d+-0' carries no run list in its footer"):
            await backend.apply([ChangePage(ROWS, "lsf", written)])
        assert not lines.said("copy applied a change"), "nothing is applied"
        current = store.current
        assert current is not None and current.name == before.name, "nothing is published"
        assert (await asyncio.to_thread(_held, store)).equals(held)
        # a state whose parts all carry their lists is applied as before, beside it
        other = _run_rows("NC", 1, votes=7)
        applied = await backend.apply([ChangePage(ROWS, "lsf", other)])
        assert dict(applied.parts["lsf"]) == {_name("NC", 1): True}
    finally:
        await backend.close()


async def test_a_key_its_state_does_not_hold_and_a_run_it_never_held_land_in_one_arrival_part(
    store: SharedArrowStore, lines: _Lines
) -> None:
    """A row the run index finds in no part (a new key of held run 17) and a run no part holds (run 60) land together
    in the change's one arrival part for VA, marked with its publish (c1.0) (owner's ruling, 2026-12-07). Only part 7
    is probed (its list names run 17; the key is not there); no held part is rewritten. Before C5, part 9 (the range
    covering run 17) was rewritten too (2 parts read). Flips if such a row is dropped, put in the part probed, or
    placed by range."""
    held = _seeded(store)
    backend = _backend(store)
    try:
        new_key = _run_rows("VA", 17, votes=3).slice(0, 1)
        new_key = new_key.set_column(2, "candidate_id", pa.array([99], pa.int64()))
        new_run = _run_rows("VA", 60, votes=4)
        written = pa.concat_tables([new_key, new_run])
        applied = await backend.apply([ChangePage(ROWS, "lsf", written)])
        line = lines.said("copy applied a change")[-1]
        assert line["parts_read"] == 1, line
        arrival = tier_part("VA", 0, _FIRST_RUN + 17, _FIRST_RUN + 60, origin="c", seq=1, ordinal=0)
        assert dict(applied.parts["lsf"]) == {arrival: True}
        assert (await asyncio.to_thread(_held, store)).equals(
            _expected(held, written, written.select(_KEY).slice(0, 0))
        )
    finally:
        await backend.close()
