"""A whole-table republish never holds two whole copies of the table in shared memory, and every state switches whole
(0.96.2, Pace 2026-12-01: approved, provided no state is ever served partial).

The contract this pins (``shared_copy.SharedCopyBackend._land_by_state``):

- a running copy's whole change of a table it holds, loaded from a full's part files, lands a part file at a time, a
  publish each, the version it supersedes retired before the next part is written: the store holds the copy and one
  state's new part, never the copy and the whole new table;
- every version published meanwhile holds each state wholly old or wholly new, never part of either;
- once landed the table is the full's: a state the full no longer has is gone, every row is the new one.

Why (cobalt prod 2026-12-01, ``design-copy-memory.md`` in the reports repo): a whole-table publish wrote the new
version beside the old, so the copy's shared memory doubled during a publish (2 x 2.5-3 GB at LSF size).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")
pytest.importorskip("duckdb")

import numpy as np  # noqa: E402

from packages.core.tests.unit.collections import copy_hooks  # noqa: E402
from threetears.core.cache.duckdb import StagedChange  # noqa: E402
from threetears.core.collections import volume_fulls  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from threetears.core.collections.copy_stages import SharedCopyStages  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column  # noqa: E402
from threetears.core.collections.shared_copy import SharedCopyBackend  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullTable,
    VolumeFulls,
    publish_full_manifest,
    write_full_part,
)
from threetears.core.shared_arrow import SharedArrowStore, read_version  # noqa: E402

_TABLE = "votes"
_KEY = ("state", "geo_id")
_SCHEMA = pa.schema([("state", pa.string()), ("geo_id", pa.int64()), ("votes", pa.int64())])
_RULE = PartRule(_TABLE, _KEY, scope_column="state")
_FOLLOWED = FollowedTable(
    name=_TABLE,
    key=_KEY,
    columns=(
        Column(name="state", column_type=STRING_TYPE),
        Column(name="geo_id", column_type=BIGINT_TYPE),
        Column(name="votes", column_type=BIGINT_TYPE),
    ),
    scope=("state", "state:"),
    delta_files=True,
)
_STATES = 12
#: rows a state: ~1.4 MB a part, so the table is ~17 MB and one state a twelfth of it
_ROWS = 60_000
#: what the store holds beside the copy and one state's part: each version's manifest and lock files, the change's
#: hand-off (a page naming one file) and its result's lock file
_SLACK = 256 << 10


def _rows(state: int, generation: int, rows: int = _ROWS) -> Any:
    """one state's rows, each key once in key order; ``votes`` says which full wrote them (``geo * 10 + generation``)."""
    geo = np.arange(rows, dtype=np.int64)
    return pa.table(
        {
            "state": pa.array(np.full(rows, f"S{state:02d}")),
            "geo_id": pa.array(geo),
            "votes": pa.array(geo * 10 + generation),
        },
        schema=_SCHEMA,
    )


def _full(root: Path, generation: int, states: int, term: int) -> volume_fulls.FullManifest:
    parts = tuple(
        write_full_part(root, _TABLE, f"state:S{state:02d}", _rows(state, generation), f"inc:{term}", key=_KEY)
        for state in range(states)
    )
    return publish_full_manifest(root, term=term, tables={_TABLE: FullTable(version=f"inc:{term}", parts=parts)})


def _generations(store: SharedArrowStore, version: str) -> dict[str, frozenset[int]]:
    """each state's rows' generations in ``version`` (each must be one), and each state's rows held whole."""
    with read_version(store.root, version) as mapped:
        rows = mapped.tables[_TABLE]
        found: dict[str, frozenset[int]] = {}  # function-local: a state a key, a test's dozen
        for state in pc.unique(rows.column("state")).to_pylist():
            held = rows.filter(pc.equal(rows.column("state"), state))
            assert held.num_rows == _ROWS, f"{version}: {state} holds {held.num_rows} rows, part of its {_ROWS}"
            generation = pc.subtract(held.column("votes"), pc.multiply(held.column("geo_id"), 10))
            found[str(state)] = frozenset(pc.unique(generation).to_pylist())
        return found


async def test_whole_republish_holds_one_state_beside_the_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if a running copy's whole republish of a table writes the new table beside the old (the store holding
    two whole copies: 66e4a998d held the copy and all 17 MB of the new table at the publish), or if any version
    published meanwhile holds a state partly old and partly new."""
    volume = tmp_path / "volume"
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    backend = SharedCopyBackend(
        store, {_TABLE: _SCHEMA}, {_TABLE: _RULE}, merges=copy_hooks.MergesNone(), preload=(copy_hooks.__name__,)
    )
    copy = SharedCopyStages(backend)
    try:
        await copy.start()

        async def apply_each(change: StagedChange) -> None:
            await copy.apply_staged([change])

        # the volume's fulls written on a thread, the test's setup kept off the loop
        first = await asyncio.to_thread(_full, volume, 1, _STATES, 1)
        assert not isinstance(
            await VolumeFulls(volume, [_FOLLOWED]).stage(copy, manifest=first, apply_each=apply_each),
            volume_fulls.FullAbsent,
        )
        await asyncio.to_thread(store.settle)
        current = store.current
        assert current is not None
        copy_bytes = await asyncio.to_thread(store.held_bytes)
        state_bytes = store.largest_file_bytes(current.name, [_TABLE])
        bound = copy_bytes + state_bytes + _SLACK

        # the second full drops the last state: the republish takes it out with the rest
        second = await asyncio.to_thread(_full, volume, 2, _STATES - 1, 2)
        held: list[int] = []  # appended on the publishing thread, read after
        seen: list[dict[str, frozenset[int]]] = []
        publish = store.publish

        def watched(version: str, tables: Any, *, base: str | None = None) -> Any:
            # the most the store holds: the change's result written, every part of the version it applies to held
            held.append(store.held_bytes())
            published = publish(version, tables, base=base)
            held.append(store.held_bytes())
            # a reader reading every state of what is current now
            seen.append(_generations(store, published.name))
            return published

        monkeypatch.setattr(store, "publish", watched)
        assert not isinstance(
            await VolumeFulls(volume, [_FOLLOWED]).stage(
                copy, manifest=second, apply_each=apply_each, whole_kind="recovery"
            ),
            volume_fulls.FullAbsent,
        )
        await asyncio.to_thread(store.settle)
        said = (
            f"copy {copy_bytes:,} bytes, a state {state_bytes:,}: held at most {max(held):,} during the republish "
            f"(bound {bound:,}) over {len(seen)} publishes"
        )
        print(said)
        assert max(held) <= bound, said
        for found in seen:
            assert all(len(generations) == 1 for generations in found.values()), found
        assert any({1, 2} <= frozenset().union(*found.values()) for found in seen), (
            "no version held some states new and some old: the republish was not a state at a time"
        )
        last = store.current
        assert last is not None
        final = await asyncio.to_thread(_generations, store, last.name)
        assert final == {f"S{state:02d}": frozenset({2}) for state in range(_STATES - 1)}, final
        assert await asyncio.to_thread(store.held_bytes) <= copy_bytes + _SLACK
    finally:
        await copy.close()
