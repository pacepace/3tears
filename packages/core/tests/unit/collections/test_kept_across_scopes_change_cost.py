"""A change of one scope's rows of a table kept across scopes costs that scope's rows, never the table's.

The owner's rule (diffs enforced by change-cost tests): every per-change stage does change-sized work. His ruling of
2026-12-09 15:13Z (reports ``.prawduct/owner-rulings.md``): 3tears learns to rewrite only the changed rows of a
cross-state part, so the work stays change-sized; the per-state limit is not changed; how 3tears does it is talked
through with him before it is built.

**The night.** Reports' ``lsf_model_state_finish`` (``FollowedTable.across_scopes``, one part, its rows a model, long
table and state): 3 model families x 2 long tables x 52 states = 312 rows on the real night. Here a derived table kept
across scopes (:data:`copy_hooks.MIRRORED`) holds the same shape: 52 scopes x 6 rows.

**The change.** One scope's 6 rows move, as one LSF run moves its state's rows of that table. The bound is reports'
own for that table (``tests/pod/test_change_cost_every_stage.py``: ``_FACTOR`` x the state's rows + ``_SLACK``):
4 x 6 + 64 = 88 rows read and 88 written. Counted from the files: rows written are the rows of every part file of the
table the new version names that the one before did not; rows read are the rows of every part file of the one before
that the new version no longer names (a part is read to be rewritten).

**The ruling** (owner, 2026-12-11 19:45Z, option A of three put to him): a table kept across scopes is stored a part
per scope (cut by its scope column, ``PartRule.across``) and its settle still sees every scope's part, so a change
rewrites its scope's part alone. In the first shape (one part, ``copy_checkpoint.py``, ``CopyCheckpoints.follow``) the
change read and wrote all 312 rows: 52x the change. The other options were a change file over the one base part,
every reader merging the two (B), and reports declaring the table per state on today's 3tears, the rare removal
reading every state's part whole (C).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Final

import pytest

pa = pytest.importorskip("pyarrow")

from threetears.core.cache.duckdb import STAGE_PREFIX, StagedChange  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.copy_parts import WHOLE_PART, PartRule  # noqa: E402
from threetears.core.collections.keyed_parts import keyed_prefix_rows  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column  # noqa: E402
from threetears.core.collections.shared_copy import AppliedTables, held_parts  # noqa: E402
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402
from packages.core.tests.unit.collections import copy_hooks  # noqa: E402

_TABLE: Final = "votes"
_KEY: Final = ("state", "geo_id")
_FOLLOWED: Final = FollowedTable(
    name=_TABLE,
    key=_KEY,
    columns=(
        Column(name="state", column_type=STRING_TYPE),
        Column(name="geo_id", column_type=BIGINT_TYPE),
        Column(name="votes", column_type=BIGINT_TYPE),
    ),
    scope=("state", "state:"),
)

#: the real night's scopes: 50 states, DC and the nation's
_STATES: Final = tuple(f"S{n:02d}" for n in range(52))
#: one state's rows of the table on the real night: 3 model families x 2 long tables
_ROWS_A_STATE: Final = 6
#: the state the counted change moves
_CHANGED: Final = _STATES[10]
#: reports' bound on the table for one state's change (``test_change_cost_every_stage``: ``_FACTOR``, ``_SLACK``)
_BOUND: Final = 4 * _ROWS_A_STATE + 64
#: the most rows reports declares the table kept across scopes at (``settle.MODEL_STATE_FINISH_ROWS``)
_ACROSS: Final = 1_000
#: the table kept across scopes in a part per state, as the ruling stores it
_PER_STATE: Final = PartRule(copy_hooks.MIRRORED, _KEY, scope_column="state", across_scopes=_ACROSS)


def _rows(*rows: tuple[str, int, int]) -> Any:
    return pa.table(
        {
            "state": pa.array([r[0] for r in rows], pa.string()),
            "geo_id": pa.array([r[1] for r in rows], pa.int64()),
            "votes": pa.array([r[2] for r in rows], pa.int64()),
        }
    )


def _file_rows(path: Path) -> int:
    """one part file's rows, from its batches' lengths (no row read)."""
    with pa.memory_map(str(path)) as source:
        reader = pa.ipc.open_file(source)
        return sum(reader.get_batch(i).num_rows for i in range(reader.num_record_batches))


def _parts(shared: SharedCopy) -> dict[str, int]:
    """each part file of the kept table the current version names, with its rows."""
    current = shared.store.current
    assert current is not None
    files = held_parts(shared.store.root, current.name, copy_hooks.MIRRORED)
    return {str(path): _file_rows(path) for path in files.values()}


async def _applied(shared: SharedCopy, rows: Any, mark: int) -> None:
    """one change of ``votes`` staged and applied as the follower applies it (staged on a thread)."""
    stage = f"{STAGE_PREFIX}r"
    await asyncio.to_thread(shared.copy.stage_rows, stage, _TABLE, rows, _KEY)
    await shared.copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=stage)], mark=mark)


async def _night() -> SharedCopy:
    """a copy deriving the table kept across scopes in a part per state, the night's 52 states x 6 rows applied."""
    shared = await SharedCopy(
        [_FOLLOWED],
        derived={copy_hooks.MIRRORED: (copy_hooks.MIRRORED_SCHEMA, _PER_STATE)},
        hooks=copy_hooks.MirroredVotes(),
        preload=(copy_hooks.__name__,),
    ).started()
    await _applied(shared, _rows(*[(state, geo, 1) for state in _STATES for geo in range(_ROWS_A_STATE)]), mark=1)
    return shared


async def test_one_states_change_reads_and_writes_its_own_rows_of_a_table_kept_across_scopes() -> None:
    """Flips if a change of one scope's rows of a table kept across scopes in a part per scope reads or writes more
    than that scope's rows of it at the real night's size, or loses or moves any other scope's rows."""
    shared = await SharedCopy(
        [_FOLLOWED],
        derived={
            copy_hooks.MIRRORED: (
                copy_hooks.MIRRORED_SCHEMA,
                _PER_STATE,
            )
        },
        hooks=copy_hooks.MirroredVotes(),
        preload=(copy_hooks.__name__,),
    ).started()
    try:
        night = [(state, geo, 1) for state in _STATES for geo in range(_ROWS_A_STATE)]
        await _applied(shared, _rows(*night), mark=1)
        assert len(shared.rows(copy_hooks.MIRRORED)) == len(_STATES) * _ROWS_A_STATE
        before = await asyncio.to_thread(_parts, shared)
        change = [(_CHANGED, geo, 2) for geo in range(_ROWS_A_STATE)]
        await _applied(shared, _rows(*change), mark=2)
        after = await asyncio.to_thread(_parts, shared)
        # the change is in and nothing else moved: every other state's rows as the night left them
        held = shared.rows(copy_hooks.MIRRORED)
        assert sorted(row for row in held if row[0] == _CHANGED) == sorted(change)
        assert sorted(row for row in held if row[0] != _CHANGED) == sorted(r for r in night if r[0] != _CHANGED)
        written = sum(rows for path, rows in after.items() if path not in before)
        read = sum(rows for path, rows in before.items() if path not in after)
        said = (
            f"one state's change of {len(change)} rows of a table kept across scopes holding "
            f"{len(_STATES) * _ROWS_A_STATE}: wrote {written} rows, read {read} rows to rewrite them (bound {_BOUND})"
        )
        assert written <= _BOUND, said
        assert read <= _BOUND, said
    finally:
        await shared.close()


def _applied_of(parts: dict[str, Any], rule: PartRule) -> AppliedTables:
    """what a change's settle is handed, holding ``parts`` of the mirrored table under ``rule``."""
    return AppliedTables(
        root="",
        version=None,
        rows={},
        deleted={},
        parts={copy_hooks.MIRRORED: parts},
        touched=frozenset({"S01"}),
        rules={copy_hooks.MIRRORED: rule},
        schemas={copy_hooks.MIRRORED: copy_hooks.MIRRORED_SCHEMA},
    )


def test_a_changes_settle_sees_every_states_part_of_a_table_kept_across_scopes_in_either_shape() -> None:
    """Flips if a change's settle sees only the change's states of a table kept across scopes stored a part per state
    (its other states' rows are what it is kept across scopes for: reports reads a model's rows of every state by key),
    or cannot read a version still holding the first shape's one part (a copy written before the roll)."""
    one, two = _rows(("S01", 1, 1)), _rows(("S02", 2, 2))
    per_state = _applied_of({"S01": one, "S02": two}, _PER_STATE)
    assert sorted(per_state.table(copy_hooks.MIRRORED, per_state.touched).to_pylist(), key=str) == sorted(
        [*one.to_pylist(), *two.to_pylist()], key=str
    )
    first_shape = _applied_of({WHOLE_PART: pa.concat_tables([one, two])}, _PER_STATE)
    assert first_shape.table(copy_hooks.MIRRORED, first_shape.touched).num_rows == 2
    # a split table derived by its scope is seen by the change's scopes alone, as before
    scoped = _applied_of({"S01": one, "S02": two}, PartRule(copy_hooks.MIRRORED, _KEY, scope_column="state"))
    assert scoped.table(copy_hooks.MIRRORED, scoped.touched).to_pylist() == one.to_pylist()


async def test_a_keyed_read_of_a_table_kept_across_scopes_maps_the_parts_its_keys_name_alone() -> None:
    """Flips if a keyed read of one state's rows of a table kept across scopes in a part per state maps any other
    state's part, or reads more than that state's rows: at the night's size, one part of 52 mapped and 6 rows taken."""
    shared = await _night()
    try:
        current = shared.store.current
        assert current is not None
        files = await asyncio.to_thread(held_parts, shared.store.root, current.name, copy_hooks.MIRRORED)
        assert len(files) == len(_STATES)
        found = keyed_prefix_rows(
            files, _PER_STATE, pa.table({"state": pa.array([_CHANGED], pa.string())}), copy_hooks.MIRRORED_SCHEMA
        )
        assert found.searched == (_CHANGED,)
        assert (found.counts.parts_mapped, found.counts.taken) == (1, _ROWS_A_STATE)
    finally:
        await shared.close()
