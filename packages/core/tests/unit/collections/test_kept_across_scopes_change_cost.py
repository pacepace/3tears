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

**Today** the table is one part (``copy_checkpoint.py``, ``CopyCheckpoints.follow``: "Why the whole part on each stage,
and not a part per key"), so the change reads and writes all 312: 52x the change. Red by design until the owner picks
how, from these options (each told in full in the hand-back that wrote this test):

- A. a table kept across scopes is stored a part per scope (cut by its scope column) and stays readable across
  scopes: its settle view shows every scope's part, a keyed read of a key prefix across its parts ("a cut's parts by
  state"); a change rewrites its scope's part alone. Expand then contract (an older 3tears refuses the new rule).
- B. the change is written as a small ordered file over the one base part (T19c's shape), every reader merging the
  two newest-wins by key, a merge folding them later.
- C. reports alone, today's 3tears: the table declared a part per state like every other derived table, the rare
  removal reading every state's part of it (``AppliedTables.table``) and filtering: change-sized writes, a whole read
  of the table on the rare path.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Final

import pytest

pa = pytest.importorskip("pyarrow")

from threetears.core.cache.duckdb import STAGE_PREFIX, StagedChange  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column  # noqa: E402
from threetears.core.collections.shared_copy import held_parts  # noqa: E402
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

#: the options the owner picks from (the module's docstring)
_OPTIONS: Final = (
    "a table kept across scopes rewrites its one part whole on every change (copy_checkpoint.py CopyCheckpoints.follow:"
    " 'Why the whole part on each stage'); owner ruling 2026-12-09 15:13Z: 3tears rewrites only the changed rows, the"
    " how talked through first. Options: A a part per scope, readable across scopes by a keyed read of a key prefix"
    " over its parts; B a small ordered change file over the one base part, readers merging newest-wins; C reports"
    " declares the table a part per state on today's 3tears, the rare removal reading every state's part whole"
)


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


@pytest.mark.xfail(strict=True, reason=_OPTIONS)
async def test_one_states_change_reads_and_writes_its_own_rows_of_a_table_kept_across_scopes() -> None:
    """Flips (and its strict mark comes off) once a change of one scope's rows of a table kept across scopes reads and
    writes that scope's rows of it, not the table's, at the real night's size."""
    shared = await SharedCopy(
        [_FOLLOWED],
        derived={
            copy_hooks.MIRRORED: (
                copy_hooks.MIRRORED_SCHEMA,
                PartRule(copy_hooks.MIRRORED, _KEY, across_scopes=_ACROSS),
            )
        },
        hooks=copy_hooks.MirroredVotes(),
        preload=(copy_hooks.__name__,),
    ).started()
    try:
        night = [(state, geo, 1) for state in _STATES for geo in range(_ROWS_A_STATE)]
        await _applied(shared, _rows(*night), mark=1)
        assert len(shared.rows(copy_hooks.MIRRORED)) == len(_STATES) * _ROWS_A_STATE
        before = _parts(shared)
        change = [(_CHANGED, geo, 2) for geo in range(_ROWS_A_STATE)]
        await _applied(shared, _rows(*change), mark=2)
        after = _parts(shared)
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
