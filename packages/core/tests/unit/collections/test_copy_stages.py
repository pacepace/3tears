"""a copy follower runs on the copy's worker backend: its stages are a change's pages, applied in the apply worker.

``collections.copy_stages.SharedCopyStages`` is a ``CopyFollower``'s backend over ``shared_copy.SharedCopyBackend``
(``design-copy-worker-backend.md``: the step the 3T-2 changelog left for later). The contract this pins:

- the staging tables' semantics hold as pages: a change's keys leave, then its rows go in; a key named again takes its
  earlier row out of the rows stage; a key taken out of a change is left as the copy holds it; a whole change replaces
  its table; a change whose stage is gone raises ``LookupError`` and one that fails keeps its stages;
- a follower on it applies keyed changes and deletes, a whole-table read, a checkpoint written and a start from it,
  with every read through ``CopyQueries``, and opens no DuckDB connection in the serving process on any thread
  (``test_copy_follower_reads``' spy), L3's own fake aside;
- a reload prepared from reload stages stages in the reload worker, holds no pages in its stages, and publishes only
  when its swap applies it, with the swap's mark and with a change given to its table meanwhile applied over it
  (decision 52);
- with hooks that derive whole, a start that read L3 whole defers the hooks, and the first pass labelled with a
  stamp settles the copy whole (``SharedCopyBackend.settle_whole``) through the stages; a failed whole settle fails
  the pass and the next one settles; changes after it derive as they apply;
- the whole settle is a step of the apply lane: a tier merge it makes due has its turn with no change after it, and a
  change given while it waits its turn applies after it.
"""

from __future__ import annotations

import asyncio
import gc
import math
import os
import sys
import threading
import time
import weakref
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from types import FrameType
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")

from prometheus_client import REGISTRY  # noqa: E402

from threetears.core.cache.duckdb import STAGE_PREFIX, StagedChange  # noqa: E402
from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.complete_copy import Unsettled  # noqa: E402
from threetears.core.collections.copy_checkpoint import CopyCheckpoints  # noqa: E402
from threetears.core.collections.copy_follower import (  # noqa: E402
    CopyFollower,
    FollowedTable,
    is_reload_stage,
    record_window,
)
from threetears.core.collections.copy_reads import QueriedReads  # noqa: E402
from threetears.core.collections.epoch_change import ChangedRow, EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column  # noqa: E402
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from threetears.core.collections.shared_copy import MARK_TABLE, ROWS, ChangePage, held_parts  # noqa: E402
from threetears.core.arrow_keys import PREFIX_WIDTH, prefix_table_schema  # noqa: E402
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402
from packages.core.tests.copy_workers_support import COPY_WORKERS  # noqa: E402
from packages.core.tests.unit.collections import copy_hooks, copy_query_jobs  # noqa: E402

_TABLE = "votes"
_KEY = ("state", "geo_id")
_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
)


def reload_stage(table: str) -> str:
    """the stage a running copy's reload of ``table`` stages in, as the follower names it: a backend tells it by
    ``is_reload_stage`` alone, which each test asserts of it."""
    return f"{STAGE_PREFIX}{table}__full"


_FOLLOWED = FollowedTable(name=_TABLE, key=_KEY, columns=_COLUMNS, scope=("state", "state:"))

_OPENED: list[Callable[[], None]] = []


@pytest.fixture(autouse=True)
def _close_what_the_test_opened() -> Iterator[None]:
    yield
    while _OPENED:
        _OPENED.pop()()


def _rows(*rows: tuple[str, int, int]) -> Any:
    return pa.table(
        {
            "state": pa.array([r[0] for r in rows], pa.string()),
            "geo_id": pa.array([r[1] for r in rows], pa.int64()),
            "votes": pa.array([r[2] for r in rows], pa.int64()),
        }
    )


def _keys(*keys: tuple[str, int]) -> Any:
    """keys as a change record names them: text."""
    return pa.table({"state": [k[0] for k in keys], "geo_id": [str(k[1]) for k in keys]})


async def _copy() -> SharedCopy:
    return await SharedCopy([_FOLLOWED]).started()


async def _staged(copy: SharedCopy, call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """a staging call as the follower makes it: on a thread."""
    return await asyncio.to_thread(call, *args, **kwargs)


# --- the stages as pages ---------------------------------------------------------------------------------------------


async def test_a_changes_keys_leave_then_its_rows_go_in_and_a_key_named_again_loses_its_staged_row() -> None:
    shared = await _copy()
    copy = shared.copy
    keys, rows = f"{STAGE_PREFIX}k", f"{STAGE_PREFIX}r"
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("VA", 1, 1), ("VA", 2, 2), ("IL", 3, 3)), _KEY)
    assert await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=rows)], mark=1) == 3
    assert copy.staged_stages() == []
    # a row staged for VA 2 before its key is named again (rows_stage) is taken out; VA 1 is named and not staged
    # again (deleted); VA 2 staged again after (updated); IL 3's row is staged with no key named (upserted)
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("VA", 2, 99)), _KEY)
    await _staged(shared, copy.stage_keys, keys, _TABLE, _KEY, _keys(("VA", 1), ("VA", 2)), rows_stage=rows)
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("VA", 2, 22), ("IL", 3, 33)), _KEY)
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, keys=keys, rows=rows)], mark=2)
    assert shared.rows(_TABLE) == [("IL", 3, 33), ("VA", 2, 22)]


async def test_a_key_taken_out_of_a_change_is_left_as_the_copy_holds_it() -> None:
    """the in-process copy's ``unstage_keys``: each stage's rows and keys of them leave it, the rest kept."""
    shared = await _copy()
    copy = shared.copy
    keys, rows = f"{STAGE_PREFIX}k", f"{STAGE_PREFIX}r"
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("VA", 1, 1), ("VA", 2, 2), ("IL", 3, 3)), _KEY)
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=rows)], mark=1)
    await _staged(shared, copy.stage_keys, keys, _TABLE, _KEY, _keys(("VA", 1), ("VA", 2), ("IL", 3)), rows_stage=rows)
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("VA", 2, 22), ("IL", 3, 33)), _KEY)
    absent = f"{STAGE_PREFIX}absent"
    left = await _staged(shared, copy.unstage_keys, [keys, rows, absent], _TABLE, _KEY, _keys(("VA", 1), ("VA", 2)))
    assert left == 2
    assert absent not in copy.staged_stages()
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, keys=keys, rows=rows)], mark=2)
    # VA 1 (deleted) and VA 2 (updated) were taken out: left as held; IL 3 applied
    assert shared.rows(_TABLE) == [("IL", 3, 33), ("VA", 1, 1), ("VA", 2, 2)]


async def test_a_stage_copied_aside_keeps_the_keys_left_out_and_a_later_change_applies_them_once() -> None:
    """Flips if the keys a follower leaves out of a change, kept on a copy of their stage (``copy_stage_keys``: the
    copy leaving the change's other keys, the change leaving the kept ones; moved back by ``move_stage``), are lost,
    applied with the change, or applied again after a later row of a key the change applied; or if copying a stage not
    held leaves anything held."""
    shared = await _copy()
    copy = shared.copy
    keys, rows = f"{STAGE_PREFIX}k", f"{STAGE_PREFIX}r"
    aside_keys, aside_rows = f"{keys}__kept", f"{rows}__kept"
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("VA", 1, 1), ("IL", 3, 3)), _KEY)
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=rows)], mark=1)
    await _staged(shared, copy.stage_keys, keys, _TABLE, _KEY, _keys(("VA", 1), ("IL", 3)), rows_stage=rows)
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("VA", 1, 11), ("IL", 3, 33)), _KEY)
    # the copy aside keeps VA 1 (its scope moved), leaving IL 3 (the change applies it); the change leaves VA 1
    for stage, aside in ((keys, aside_keys), (rows, aside_rows)):
        await _staged(shared, copy.copy_stage_keys, stage, aside, _TABLE, _KEY, _keys(("VA", 1)), _keys(("IL", 3)))
    await _staged(shared, copy.unstage_keys, [keys, rows], _TABLE, _KEY, _keys(("VA", 1)))
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, keys=keys, rows=rows)], mark=2)
    assert shared.rows(_TABLE) == [("IL", 3, 33), ("VA", 1, 1)]
    for stage, aside in ((keys, aside_keys), (rows, aside_rows)):
        await _staged(shared, copy.move_stage, aside, stage)
    # meanwhile IL 3 committed again: staged onto the kept stage, its row after the leave page wins
    await _staged(shared, copy.stage_keys, keys, _TABLE, _KEY, _keys(("IL", 3)), rows_stage=rows)
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("IL", 3, 34)), _KEY)
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, keys=keys, rows=rows)], mark=3)
    assert shared.rows(_TABLE) == [("IL", 3, 34), ("VA", 1, 11)]
    assert copy.staged_stages() == []
    await _staged(
        shared, copy.copy_stage_keys, f"{STAGE_PREFIX}absent", aside_rows, _TABLE, _KEY, _keys(("VA", 1)), _keys()
    )
    assert copy.staged_stages() == []


async def test_a_kept_copy_answers_the_left_out_keys_as_the_stage_did_and_moves_back_by_name() -> None:
    """Flips if the shared copy's keyed copy of a stage (``copy_stage_keys``) answers other keys than the copy and
    leave page it was made of before (the stage's pages, then a leave of the change's other keys: a key left out
    applies its staged row, every other key is left as the copy holds it), or if ``move_stage`` leaves the stage it
    moved behind or does not replace what the target held."""
    shared = await _copy()
    copy = shared.copy
    rows, aside = f"{STAGE_PREFIX}r", f"{STAGE_PREFIX}r__kept"
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("VA", 1, 1), ("VA", 2, 2), ("IL", 3, 3)), _KEY)
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=rows)], mark=1)
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("VA", 1, 11), ("VA", 2, 22), ("IL", 3, 33)), _KEY)
    kept = await _staged(
        shared, copy.copy_stage_keys, rows, aside, _TABLE, _KEY, _keys(("VA", 1), ("VA", 2)), _keys(("IL", 3))
    )
    assert kept == 2
    assert sorted(copy.staged_stages()) == [rows, aside]
    # the stage it was copied from still holds every key: what the copy aside leaves is its own
    await _staged(shared, copy.move_stage, aside, rows)
    assert copy.staged_stages() == [rows]
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=rows)], mark=2)
    # VA 1 and VA 2 kept: their staged rows apply; IL 3 left: as the copy held it
    assert shared.rows(_TABLE) == [("IL", 3, 3), ("VA", 1, 11), ("VA", 2, 22)]
    assert copy.staged_stages() == []


async def test_a_change_staged_as_many_alternating_pages_crosses_as_one_page_a_kind_and_applies_as_staged() -> None:
    """Flips if each staged page crosses to the apply worker as a file of its own (a commit of 25,000 keys in pages of
    50 ran the process out of open files), or if joining them loses the order they were staged in: a key named again
    after its row was staged, and not staged again, is deleted; one staged again after is upserted."""
    shared = await _copy()
    copy = shared.copy
    keys, rows = f"{STAGE_PREFIX}k", f"{STAGE_PREFIX}r"
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(*((("VA", i, i)) for i in range(40))), _KEY)
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=rows)], mark=1)
    handed: list[int] = []
    real = copy.lane.apply

    async def counted(pages: Any, **kwargs: Any) -> Any:
        handed.append(len(pages))
        return await real(pages, **kwargs)

    copy.lane.apply = counted  # type: ignore[method-assign]
    # 20 chunks, each its keys then its rows; then the first 10 keys named again with no row (deleted), and keys 0-4
    # staged again after that (upserted)
    for chunk in range(20):
        at = (chunk * 2, chunk * 2 + 1)
        await _staged(shared, copy.stage_keys, keys, _TABLE, _KEY, _keys(*(("VA", i) for i in at)), rows_stage=rows)
        await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(*(("VA", i, 100 + i) for i in at)), _KEY)
    await _staged(shared, copy.stage_keys, keys, _TABLE, _KEY, _keys(*(("VA", i) for i in range(10))), rows_stage=rows)
    await _staged(shared, copy.stage_keys, keys, _TABLE, _KEY, _keys(*(("VA", i) for i in range(5))), rows_stage=rows)
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(*(("VA", i, 500 + i) for i in range(5))), _KEY)
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, keys=keys, rows=rows)], mark=2)
    assert handed == [2], "one keys page and one rows page, whatever the pages staged"
    assert shared.rows(_TABLE) == [("VA", i, 500 + i) for i in range(5)] + [("VA", i, 100 + i) for i in range(10, 40)]


async def test_a_whole_change_replaces_its_table_and_publishes_its_mark() -> None:
    shared = await _copy()
    copy = shared.copy
    rows = f"{STAGE_PREFIX}r"
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("VA", 1, 1), ("VA", 2, 2)), _KEY)
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=rows)], mark=1)
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("OH", 7, 7)), _KEY)
    whole = StagedChange(table=_TABLE, key=_KEY, rows=rows, whole=True, whole_kind="cold_start")
    await copy.apply_staged([whole], mark=5)
    assert shared.rows(_TABLE) == [("OH", 7, 7)]
    assert shared.rows(MARK_TABLE) == [(5,)]


@pytest.mark.parametrize("kind", ["cold_start", "schema_change", "recovery"])
async def test_the_apply_marks_a_table_whole_only_for_a_whole_change_never_on_a_keyed_pass(kind: str) -> None:
    """the proving test of the whole marks declared in SharedCopyStages.apply_staged: a keyed change (a normal pass)
    marks nothing whole, so every row it does not name is kept; only a change staged whole, under the declared whole
    read that staged it (a cold start or an operator's reset, a schema change, a recovery's reload from the volume's
    full), marks
    its table whole and replaces it. Flips if a keyed pass replaced the table, or a whole change of any kind did not."""
    shared = await _copy()
    copy = shared.copy
    rows = f"{STAGE_PREFIX}r"
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("VA", 1, 1), ("VA", 2, 2)), _KEY)
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=rows)], mark=1)
    # a normal pass: one row named, the other kept
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("IL", 3, 3)), _KEY)
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=rows)], mark=2)
    assert shared.rows(_TABLE) == [("IL", 3, 3), ("VA", 1, 1), ("VA", 2, 2)]
    # a whole change: the table replaced
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("OH", 7, 7)), _KEY)
    whole = StagedChange(table=_TABLE, key=_KEY, rows=rows, whole=True, whole_kind=kind)  # type: ignore[arg-type]
    await copy.apply_staged([whole], mark=3)
    assert shared.rows(_TABLE) == [("OH", 7, 7)]


async def test_a_change_whose_stage_is_gone_raises_lookup_error_and_one_that_fails_keeps_its_stages() -> None:
    shared = await _copy()
    copy = shared.copy
    rows = f"{STAGE_PREFIX}r"
    with pytest.raises(LookupError):
        await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=rows)], mark=1)
    # a page the apply worker cannot cast to the table's columns: the apply fails, nothing is published
    await _staged(
        shared, copy.stage_rows, rows, _TABLE, pa.table({"state": ["VA"], "geo_id": ["x"], "votes": [1]}), _KEY
    )
    with pytest.raises(pa.ArrowInvalid):
        await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=rows)], mark=1)
    assert copy.staged_stages() == [rows]
    assert shared.rows(_TABLE) == []
    copy.drop_stage(rows)
    assert copy.staged_stages() == []


async def test_a_prepared_reload_stages_in_the_reload_worker_and_publishes_only_with_its_swap() -> None:
    """``PreparesStaged``: the reload's pages go to the reload lane held, its stages keep none of them, and the copy
    is as it was until the swap's apply, which publishes it with the swap's mark."""
    shared = await _copy()
    copy = shared.copy
    rows = f"{STAGE_PREFIX}r"
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("VA", 1, 1)), _KEY)
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=rows)], mark=1)
    stage = reload_stage(_TABLE)
    assert is_reload_stage(stage)
    await _staged(shared, copy.stage_rows, stage, _TABLE, pa.table({}), _KEY)
    reloaded = _rows(("VA", 1, 10), ("IL", 2, 20))
    # the reload's page, watched: once handed to the reload worker nothing in this process holds it, its stage neither
    page = weakref.ref(reloaded)
    await _staged(shared, copy.stage_rows, stage, _TABLE, reloaded, _KEY)
    del reloaded
    change = StagedChange(table=_TABLE, key=_KEY, rows=stage, whole=True, whole_kind="cold_start")
    await copy.prepare_staged([change])
    # the reload stages beside the copy; nothing of it is published, and its stage holds no pages
    for _ in range(500):
        if copy.reloads.status().staging == 0 and copy.reloads.status().waiting == 0:
            break
        await asyncio.sleep(0.01)
    assert copy.reloads.status().queued == 0
    assert shared.rows(_TABLE) == [("VA", 1, 1)]
    gc.collect()
    assert page() is None, "the stage still holds the page it let go to the reload lane"
    assert copy.staged_stages() == [stage]
    # a change given while it stages applies at once, and again over the reload as it publishes (decision 52)
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("TX", 3, 3)), _KEY)
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=rows)], mark=2)
    assert shared.rows(_TABLE) == [("TX", 3, 3), ("VA", 1, 1)]
    assert await copy.apply_staged([change], mark=3) == 3
    assert shared.rows(_TABLE) == [("IL", 2, 20), ("TX", 3, 3), ("VA", 1, 10)]
    assert shared.rows(MARK_TABLE) == [(3,)]
    assert copy.reloads.status().reloads == 1
    assert copy.staged_stages() == []


async def test_a_prepared_reload_dropped_before_its_swap_publishes_nothing() -> None:
    shared = await _copy()
    copy = shared.copy
    stage = reload_stage(_TABLE)
    await _staged(shared, copy.stage_rows, stage, _TABLE, _rows(("VA", 1, 10)), _KEY)
    change = StagedChange(table=_TABLE, key=_KEY, rows=stage, whole=True, whole_kind="cold_start")
    await copy.prepare_staged([change])
    await asyncio.to_thread(copy.drop_stage, stage)
    for _ in range(500):
        if copy.reloads.status().cancelled:
            break
        await asyncio.sleep(0.01)
    assert copy.reloads.status().cancelled == 1
    with pytest.raises(LookupError):
        await copy.apply_staged([change], mark=1)
    assert shared.rows(_TABLE) == []


async def _prepared_reload(shared: SharedCopy, rows: Any) -> StagedChange:
    """the copy holding VA 1 and IL 2 at mark 1, and a whole reload of ``rows`` staged under the reload's stage."""
    copy = shared.copy
    held = f"{STAGE_PREFIX}r"
    await _staged(shared, copy.stage_rows, held, _TABLE, _rows(("VA", 1, 1), ("IL", 2, 2)), _KEY)
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=held)], mark=1)
    stage = reload_stage(_TABLE)
    await _staged(shared, copy.stage_rows, stage, _TABLE, rows, _KEY)
    return StagedChange(table=_TABLE, key=_KEY, rows=stage, whole=True, whole_kind="recovery")


async def test_a_prepared_reload_named_among_other_changes_publishes_them_over_it_in_one_version() -> None:
    """Order 4 of the label fix's landing (owner's rulings of 2026-12-14): a pass that lands a reload applies its own
    change in the reload's version. ``apply_staged`` takes the prepared reload's stage as a part of its call, and the
    rest of the call (TX 3, and a later row of IL 2) applies over the reload in the same publish, with the call's mark.
    Flips if the call is refused (the old exact-match rule: a prepared stage among other changes was read again) or
    published as two versions."""
    shared = await _copy()
    copy = shared.copy
    change = await _prepared_reload(shared, _rows(("VA", 1, 10), ("IL", 2, 20)))
    await copy.prepare_staged([change])
    rest = f"{STAGE_PREFIX}rest__rows"
    await _staged(shared, copy.stage_rows, rest, _TABLE, _rows(("TX", 3, 3), ("IL", 2, 22)), _KEY)
    applied = copy.lane.status().applied
    await copy.apply_staged([change, StagedChange(table=_TABLE, key=_KEY, rows=rest)], mark=3)
    assert shared.rows(_TABLE) == [("IL", 2, 22), ("TX", 3, 3), ("VA", 1, 10)]
    assert shared.rows(MARK_TABLE) == [(3,)]
    assert copy.reloads.status().reloads == 1 and copy.lane.status().applied == applied, "published as two versions"
    assert copy.staged_stages() == []


async def test_a_change_published_with_one_reload_is_kept_by_another_reloads_watch() -> None:
    """A change published with a reload is a change like any other to every other reload in flight: a second reload
    of the table, given before it, keeps it and applies it again over its own rows as it publishes. Flips if the
    change published with the first reload is lost when the second publishes."""
    shared = await _copy()
    copy = shared.copy
    first = await _prepared_reload(shared, _rows(("VA", 1, 10)))
    await copy.prepare_staged([first])
    second_stage = f"{STAGE_PREFIX}{_TABLE}__second__full"
    await _staged(shared, copy.stage_rows, second_stage, _TABLE, _rows(("VA", 1, 11), ("IL", 2, 21)), _KEY)
    second = StagedChange(table=_TABLE, key=_KEY, rows=second_stage, whole=True, whole_kind="recovery")
    await copy.prepare_staged([second])
    rest = f"{STAGE_PREFIX}rest__rows"
    await _staged(shared, copy.stage_rows, rest, _TABLE, _rows(("TX", 3, 3)), _KEY)
    await copy.apply_staged([first, StagedChange(table=_TABLE, key=_KEY, rows=rest)], mark=2)
    await copy.apply_staged([second], mark=3)
    assert shared.rows(_TABLE) == [("IL", 2, 21), ("TX", 3, 3), ("VA", 1, 11)]


async def test_a_reloads_own_landing_change_is_never_counted_against_the_watchs_bound() -> None:
    """The watch's bound holds the changes others apply during a reload, kept to apply again over it; the change a
    pass publishes with the reload is its own and is never counted (order 4: a large held backlog never sends the
    reload round again). With a bound of one byte, the reload publishes with a change far past it; a change applied
    by another during the reload still overruns it. Flips if the landing's own pages are counted, or none is."""
    # the bound, small enough that any page passes it
    shared = await SharedCopy([_FOLLOWED], max_replay_bytes=1).started()
    copy = shared.copy
    change = await _prepared_reload(shared, _rows(("VA", 1, 10)))
    await copy.prepare_staged([change])
    rest = f"{STAGE_PREFIX}rest__rows"
    await _staged(shared, copy.stage_rows, rest, _TABLE, _rows(*(("TX", i, i) for i in range(100))), _KEY)
    await copy.apply_staged([change, StagedChange(table=_TABLE, key=_KEY, rows=rest)], mark=2)
    assert len(shared.rows(_TABLE)) == 101 and ("VA", 1, 10) in shared.rows(_TABLE)
    # another reload, and a change applied by another meanwhile: kept, past the bound, so the reload is read again
    again = await _prepared_reload(shared, _rows(("VA", 1, 11)))
    await copy.prepare_staged([again])
    other = f"{STAGE_PREFIX}other__rows"
    await _staged(shared, copy.stage_rows, other, _TABLE, _rows(("OH", 5, 5)), _KEY)
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=other)], mark=3)
    with pytest.raises(LookupError):
        await copy.apply_staged([again], mark=4)


async def test_a_reload_landed_by_state_publishes_each_states_parts_alone_and_keeps_the_rest_staged_until_the_last() -> (
    None
):
    """Order 4 (owner's ruling of 2026-12-14, a reload lands state by state): a whole reload given by state
    (``prepare_landing``) publishes, for a call naming VA's stage, VA's staged parts alone with the call's other change
    in one version: IL stays as the copy holds it, and its staged part stays readable (``staged_full_parts`` of IL
    alone names IL's part and no other); the call naming IL's stage publishes the rest, and the reload's stages and
    files go. Flips if a publish of some states shows another state's staged rows, or lets the rest go before the last."""
    shared = await _copy()
    copy = shared.copy
    change = await _prepared_reload(shared, _rows(("VA", 1, 10), ("VA", 4, 40), ("IL", 2, 20)))
    va, il = (f"{STAGE_PREFIX}{_TABLE}__s{index}__full" for index in range(2))
    assert await copy.prepare_landing(change, "state", {va: "VA", il: "IL"})
    rest = f"{STAGE_PREFIX}rest__rows"
    await _staged(shared, copy.stage_rows, rest, _TABLE, _rows(("TX", 3, 3)), _KEY)
    await copy.apply_staged(
        [StagedChange(table=_TABLE, key=_KEY, rows=va), StagedChange(table=_TABLE, key=_KEY, rows=rest)], mark=2
    )
    assert shared.rows(_TABLE) == [("IL", 2, 2), ("TX", 3, 3), ("VA", 1, 10), ("VA", 4, 40)]
    assert shared.rows(MARK_TABLE) == [(2,)]
    parts, _located, _packed, _columns = await copy.staged_full_parts(il, _TABLE, ["IL"])
    assert [name for name, _ in parts] == ["IL"], parts
    assert copy.reloads.status().reloads == 0, "the reload ended before its last state"
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=il)], mark=3)
    assert shared.rows(_TABLE) == [("IL", 2, 20), ("TX", 3, 3), ("VA", 1, 10), ("VA", 4, 40)]
    assert copy.reloads.status().reloads == 1
    assert copy.staged_stages() == []
    with pytest.raises(LookupError):
        await copy.staged_full_parts(il, _TABLE, ["IL"])


async def test_a_reload_of_some_states_publishes_only_its_states_and_is_never_prepared_whole() -> None:
    """Order 5 of the label fix (owner's rulings of 2026-12-14): a reload of some states (a covered or lost file's)
    stages the full's parts of those states alone, never the table, and lands a state at a time
    (``prepare_landing``'s ``states_only``): VA's stage publishes VA's staged rows alone, and IL, never reloaded,
    stays as the copy holds it. A table that cannot be landed by state (here a column it is not split by) is refused
    and nothing is given to the reload lane: published whole, the reload would replace the table with VA alone. Flips
    if a states-only reload is published whole, or prepared whole."""
    shared = await _copy()
    copy = shared.copy
    whole = await _prepared_reload(shared, _rows(("VA", 1, 10), ("VA", 4, 40)))
    change = StagedChange(table=_TABLE, key=_KEY, rows=whole.rows)
    va = f"{STAGE_PREFIX}{_TABLE}__r1__full"
    with pytest.raises(ValueError, match="never published whole"):
        await copy.prepare_landing(change, "geo", {va: "VA"}, states_only=True)
    assert whole.rows in copy.staged_stages(), "a refused reload's stage was let go"
    assert await copy.prepare_landing(change, "state", {va: "VA"}, states_only=True)
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=va)], mark=2)
    assert shared.rows(_TABLE) == [("IL", 2, 2), ("VA", 1, 10), ("VA", 4, 40)]
    assert copy.reloads.status().reloads == 1
    assert copy.staged_stages() == []


# --- a follower on it, end to end ------------------------------------------------------------------------------------


#: set on a thread while the fake L3 answers: its DuckDB is L3's, not the copy's
_IN_L3 = threading.local()


class _DuckDBCalls:
    """every call into DuckDB this process makes outside the fake L3, on any thread (``test_copy_follower_reads``)."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, int]] = []
        self._lock = threading.Lock()

    def __call__(self, frame: FrameType, event: str, arg: Any) -> None:
        if event != "c_call" or getattr(arg, "__module__", None) != "_duckdb" or getattr(_IN_L3, "on", False):
            return
        with self._lock:
            self.seen.append((getattr(arg, "__name__", repr(arg)), threading.get_ident()))

    def __enter__(self) -> _DuckDBCalls:
        sys.setprofile(self)
        threading.setprofile_all_threads(self)
        return self

    def __exit__(self, *exc: object) -> None:
        threading.setprofile_all_threads(None)
        sys.setprofile(None)


def _dict_rows(result: Any) -> list[dict[str, Any]]:
    names = [d[0] for d in result.description]
    return [dict(zip(names, row, strict=True)) for row in result.fetchall()]


@contextmanager
def _in_l3() -> Iterator[None]:
    """the fake L3's own DuckDB use, on this thread: not the copy's."""
    _IN_L3.on = True
    try:
        yield
    finally:
        _IN_L3.on = False


class _L3:
    """L3 as a DuckDB answering ``fetch``; every use of it marked (:data:`_IN_L3`), so the spy sees the copy's alone."""

    def __init__(self) -> None:
        with _in_l3():
            self.db = duckdb.connect(":memory:")
            self.db.execute(
                f"CREATE TABLE {_TABLE} (state VARCHAR, geo_id BIGINT, votes BIGINT, PRIMARY KEY (state, geo_id))"
            )
        _OPENED.append(self.db.close)
        self.statements = 0

    async def answers_from_yugabyte(self) -> bool:
        return False

    def put(self, rows: Sequence[tuple[str, int, int]]) -> None:
        with _in_l3():
            self.db.register("_put", _rows(*rows))
            try:
                self.db.execute(f"INSERT OR REPLACE INTO {_TABLE} SELECT * FROM _put")  # noqa: S608
            finally:
                self.db.unregister("_put")

    def delete(self, keys: Sequence[tuple[str, int]]) -> None:
        with _in_l3():
            for state, geo in keys:
                self.db.execute(f"DELETE FROM {_TABLE} WHERE state = ? AND geo_id = ?", [state, geo])  # noqa: S608

    def held(self) -> list[tuple[Any, ...]]:
        with _in_l3():
            return sorted(self.db.execute(f"SELECT state, geo_id, votes FROM {_TABLE}").fetchall())  # noqa: S608

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        await asyncio.sleep(0)
        with _in_l3():
            rows = run_bound(self.db.cursor(), sql, params, _dict_rows)
        if not sql.startswith("SELECT version()"):
            self.statements += 1
        return rows


class _Log:
    def __init__(self) -> None:
        self.count = 0
        self.records: dict[str, EpochChange] = {}

    async def current(self, table: str) -> str:
        return f"inc:{self.count}"

    def commit(self, keys: Sequence[tuple[str, int]] | None) -> None:
        self.count += 1
        token = f"inc:{self.count}"
        self.records[token] = EpochChange(
            table=_TABLE,
            token=token,
            whole_table=keys is None,
            rows=[ChangedRow(ids=[s, str(g)]) for s, g in keys or ()],
        )

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get(token)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Seqlock:
    def __init__(self) -> None:
        self.version = 0
        self.writing = False

    async def settled(self) -> Any:
        return Unsettled("a write is in progress") if self.writing else self.version


class _Objects:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def require_room(self, objects: Sequence[tuple[str, int]]) -> int:
        return sum(size for _, size in objects)

    async def put(self, name: str, data: bytes) -> None:
        self.objects[name] = data

    async def get(self, name: str) -> bytes:
        return self.objects[name]

    async def list_names(self, *, prefix: str = "") -> list[str]:
        return [n for n in self.objects if n.startswith(prefix)]

    async def retire(self, names: list[str]) -> None:
        for name in names:
            self.objects.pop(name, None)


class _Pointers:
    def __init__(self) -> None:
        self.entries: dict[str, tuple[bytes, int]] = {}
        self.revision = 0

    async def get_entry(self, *, key: str) -> tuple[bytes, int] | None:
        return self.entries.get(key)

    async def create(self, *, key: str, value: bytes, ttl: Any = None) -> int | None:
        if key in self.entries:
            return None
        self.revision += 1
        self.entries[key] = (value, self.revision)
        return self.revision

    async def update(self, *, key: str, value: bytes, revision: int, ttl: Any = None) -> int | None:
        held = self.entries.get(key)
        if held is None or held[1] != revision:
            return None
        self.revision += 1
        self.entries[key] = (value, self.revision)
        return self.revision

    async def delete(self, *, key: str, revision: int | None = None, marker_ttl: Any = None) -> bool:
        return self.entries.pop(key, None) is not None

    async def list_keys(self, *, prefix: str = "") -> list[str]:
        return [k for k in self.entries if k.startswith(prefix)]


def _checkpoints(
    shared: SharedCopy,
    objects: _Objects,
    pointers: _Pointers,
    owner: str,
    *,
    derived: Sequence[FollowedTable] = (),
) -> CopyCheckpoints:
    """the checkpoints a replica of :data:`_FOLLOWED` (and ``derived``) writes, as ``owner``."""
    return CopyCheckpoints(
        name="votes",
        tables=[_FOLLOWED, *derived],
        backend=shared.copy,
        store=objects,
        pointers=pointers,
        retire=objects.retire,
        owner=owner,
        part_rows=40,
    )


async def _replica(
    l3: _L3,
    log: _Log,
    lock: _Seqlock,
    objects: _Objects,
    pointers: _Pointers,
    owner: str,
    *,
    shared: SharedCopy | None = None,
    derived: Sequence[FollowedTable] = (),
    checkpoints: CopyCheckpoints | None = None,
) -> tuple[SharedCopy, CopyFollower]:
    """a replica following :data:`_FOLLOWED`, with ``checkpoints`` (:func:`_checkpoints`'s when None): a test that
    writes checkpoints itself builds them and hands them in, the follower's own front door."""
    if shared is None:
        shared = await SharedCopy([_FOLLOWED]).started()
    tables = [_FOLLOWED]
    if checkpoints is None:
        checkpoints = _checkpoints(shared, objects, pointers, owner, derived=derived)
    registry = CollectionRegistry()
    registry.follow_generation(_TABLE)
    follower = CopyFollower(
        registry,
        tables,
        shared.copy,
        l3,
        settled=lock.settled,
        generation=log.current,
        changes=log,
        page_size=50,
        checkpoints=checkpoints,
        stamp_table="scope_epochs",
        drift_workers=COPY_WORKERS,
        queries=shared.queries,
    )
    follower.register()
    return shared, follower


async def _votes(follower: CopyFollower, state: str, geo: int) -> list[Any]:
    """a key's votes in the copy's state now, read in a query worker."""
    async with follower.current() as (pinned, _stamp, _marks):
        rows = await pinned.run_job(
            copy_query_jobs.sql, (f"SELECT votes FROM {_TABLE} WHERE state = ? AND geo_id = ?", state, geo)
        )
    return list(rows.column("votes").to_pylist())


async def test_a_follower_on_the_worker_backend_applies_changes_deletes_a_whole_read_and_a_checkpoint() -> None:
    """Flips if a ``CopyFollower`` cannot run on ``SharedCopyBackend``, or runs DuckDB in the serving process to keep
    its copy: keyed changes and deletes, a whole read for an operator's reset, a checkpoint written and a second replica started from
    it, each read back through ``CopyQueries`` (``lookup`` and a pinned state's job, both in query workers)."""
    l3, log, lock, objects, pointers = _L3(), _Log(), _Seqlock(), _Objects(), _Pointers()
    l3.put([("VA", i, i) for i in range(120)] + [("IL", i, 100 + i) for i in range(30)])
    log.commit(None)
    with _DuckDBCalls() as calls:
        shared, writer = await _replica(l3, log, lock, objects, pointers, "a")
        assert not await writer.start()  # no checkpoint yet: the first start reads L3 whole
        assert await writer.catch_up()
        assert shared.rows(_TABLE) == l3.held()
        # an update, an insert and two deletes, by their keys
        l3.put([("VA", 3, 333), ("TX", 500, 7)])
        l3.delete([("VA", 4), ("IL", 0)])
        log.commit([("VA", 3), ("TX", 500), ("VA", 4), ("IL", 0)])
        lock.version += 1
        l3.statements = 0
        assert await writer.catch_up()
        assert shared.rows(_TABLE) == l3.held()
        assert l3.statements == 1  # the change's keys, never the table
        assert writer.stamp == lock.version
        found = await shared.queries.lookup(
            _TABLE, _keys(("VA", 3), ("TX", 500), ("VA", 4)), _KEY, scope="state", run=None, locator=None
        )
        try:
            assert sorted(zip(*(found.table.column(c).to_pylist() for c in ("state", "geo_id", "votes")))) == [
                ("TX", 500, 7),
                ("VA", 3, 333),
            ]
            assert found.worker != os.getpid()
        finally:
            found.close()
        assert await _votes(writer, "VA", 3) == [333]
        assert await _votes(writer, "VA", 4) == []
        # an operator's reset: the table read again whole beside the copy and replaced in one version
        l3.delete([(s, g) for s, g, _ in l3.held() if s == "VA"])
        l3.put([("OH", i, 9) for i in range(5)])
        log.count += 1
        log.records[f"inc:{log.count}"] = EpochChange(
            table=_TABLE, token=f"inc:{log.count}", whole_table=True, reason="reset"
        )
        lock.version += 1
        assert await writer.catch_up()
        assert shared.rows(_TABLE) == l3.held()
        assert await _votes(writer, "VA", 3) == []
        # a checkpoint, and a second replica started from it, taking the next change from the log alone
        await writer.checkpointed()
        assert pointers.entries
        l3.put([("OH", 1, 1111)])
        log.commit([("OH", 1)])
        lock.version += 1
        l3.statements = 0
        second, follower = await _replica(l3, log, lock, objects, pointers, "b")
        assert await follower.start()
        assert await follower.catch_up()
        assert second.rows(_TABLE) == l3.held()
        assert l3.statements == 1
        assert await _votes(follower, "OH", 1) == [1111]
        assert follower.stamp == lock.version
    assert calls.seen == [], f"DuckDB ran in the serving process: {calls.seen[:10]}"
    applied = shared.copy.lane.status()
    assert applied.failed == 0 and applied.applied >= 3


async def test_a_write_in_progress_applies_nothing_on_the_worker_backend() -> None:
    l3, log, lock, objects, pointers = _L3(), _Log(), _Seqlock(), _Objects(), _Pointers()
    l3.put([("VA", i, i) for i in range(10)])
    log.commit(None)
    shared, follower = await _replica(l3, log, lock, objects, pointers, "a")
    await follower.start()
    assert await follower.catch_up()
    before = shared.rows(_TABLE)
    l3.put([("VA", 1, 5)])
    log.commit([("VA", 1)])
    lock.writing = True
    assert not await follower.catch_up()
    assert shared.rows(_TABLE) == before
    lock.writing = False
    lock.version += 1
    assert await follower.catch_up()
    assert shared.rows(_TABLE) == l3.held()


# --- the whole settle after a start that read L3 whole ---------------------------------------------------------------


async def _totaled() -> SharedCopy:
    """a copy whose hooks derive :data:`copy_hooks.VOTE_TOTALS` from the votes, change by change and whole."""
    totals = (copy_hooks.VOTE_TOTALS_SCHEMA, PartRule(copy_hooks.VOTE_TOTALS, ("state",)))
    return await SharedCopy(
        [_FOLLOWED],
        derived={copy_hooks.VOTE_TOTALS: totals},
        hooks=copy_hooks.VoteTotals(),
        preload=(copy_hooks.__name__,),
    ).started()


#: :data:`copy_hooks.VOTE_TOTALS` kept across scopes (one row a state, no scope): its checkpoint part patched by key
_KEPT_TOTALS = FollowedTable(
    name=copy_hooks.VOTE_TOTALS,
    key=("state",),
    columns=(
        Column(name="state", column_type=STRING_TYPE),
        Column(name="votes", column_type=BIGINT_TYPE),
        Column(name="how", column_type=STRING_TYPE),
    ),
    across_scopes=10,
)


async def _kept_totals() -> SharedCopy:
    """a copy whose hooks derive :data:`copy_hooks.VOTE_TOTALS`, kept across scopes at most 10 rows."""
    totals = (copy_hooks.VOTE_TOTALS_SCHEMA, PartRule(copy_hooks.VOTE_TOTALS, ("state",), across_scopes=10))
    return await SharedCopy(
        [_FOLLOWED],
        derived={copy_hooks.VOTE_TOTALS: totals},
        hooks=copy_hooks.VoteTotals(),
        preload=(copy_hooks.__name__,),
    ).started()


def _whole_writes(table: str) -> float:
    return sum(
        REGISTRY.get_sample_value("copy_checkpoint_whole_writes_total", {"table": table, "why": why}) or 0.0
        for why in ("cold_start", "schema_change", "whole_touch")
    )


async def test_a_table_kept_across_scopes_is_patched_by_the_keys_a_change_derived_and_a_start_loads_it() -> None:
    """Flips if a follower on the worker backend does not hand its checkpoint the keys a change derived rows of in a
    table kept across scopes (``Applied.derived_keys``, ``SharedCopyStages.take_derived_keys``), if the checkpoint
    rewrites that table whole or by scope for a one-key change, or if a replica started from the checkpoint holds other
    rows than the writer."""
    l3, log, lock, objects, pointers = _L3(), _Log(), _Seqlock(), _Objects(), _Pointers()
    l3.put([("VA", i, 1) for i in range(10)] + [("IL", i, 2) for i in range(5)] + [("OH", i, 3) for i in range(4)])
    log.commit(None)
    shared = await _kept_totals()
    checkpoints = _checkpoints(shared, objects, pointers, "a", derived=[_KEPT_TOTALS])
    shared, writer = await _replica(
        l3, log, lock, objects, pointers, "a", shared=shared, derived=[_KEPT_TOTALS], checkpoints=checkpoints
    )
    assert not await writer.start()  # no checkpoint: L3 read whole, then the whole settle
    assert await writer.catch_up()
    await writer.checkpointed()
    # the pass's checkpoint was written beside the settle that followed it; the settle's keys were counted, so the
    # next write patches every row it derived by them (by key: no whole read)
    whole = _whole_writes(copy_hooks.VOTE_TOTALS)
    first = await checkpoints.write(writer.current)
    assert first is not None
    assert [part[1:] for part in first.tables[copy_hooks.VOTE_TOTALS].parts] == [(None, 3)]
    assert _whole_writes(copy_hooks.VOTE_TOTALS) == whole
    # one IL vote moves: the change derives IL's total alone, one key of the table kept across scopes
    l3.put([("IL", 0, 50)])
    log.commit([("IL", 0)])
    lock.version += 1
    assert await writer.catch_up()
    assert shared.rows(copy_hooks.VOTE_TOTALS) == [("IL", 58, "change"), ("OH", 12, "whole"), ("VA", 10, "whole")]
    second = await checkpoints.write(writer.current)
    assert second is not None
    assert _whole_writes(copy_hooks.VOTE_TOTALS) == whole  # patched by the one key, never read whole
    (name, scope, rows), *more = second.tables[copy_hooks.VOTE_TOTALS].parts
    assert not more and scope is None and rows == 3 and name != first.tables[copy_hooks.VOTE_TOTALS].parts[0][0]
    # a replica started from it holds the writer's rows, every state's
    again, follower = await _replica(
        l3, log, lock, objects, pointers, "b", shared=await _kept_totals(), derived=[_KEPT_TOTALS]
    )
    assert await follower.start()  # wholly from the checkpoint: nothing derived again
    assert again.rows(copy_hooks.VOTE_TOTALS) == shared.rows(copy_hooks.VOTE_TOTALS)


async def test_a_change_leaving_a_table_kept_across_scopes_over_its_bound_is_refused_and_not_published() -> None:
    """Flips if the apply publishes a table kept across scopes holding more rows than its declared bound: the bound is
    what keeps its one part's rewrite, its checkpoint patch and a start's load of it sized to the declaration."""
    totals = (copy_hooks.VOTE_TOTALS_SCHEMA, PartRule(copy_hooks.VOTE_TOTALS, ("state",), across_scopes=2))
    shared = await SharedCopy(
        [_FOLLOWED],
        derived={copy_hooks.VOTE_TOTALS: totals},
        hooks=copy_hooks.VoteTotals(),
        preload=(copy_hooks.__name__,),
    ).started()
    copy = shared.copy
    rows = f"{STAGE_PREFIX}r"
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("VA", 1, 1), ("IL", 2, 2)), _KEY)
    assert await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=rows)], mark=1) == 4
    assert copy.take_derived_keys()[copy_hooks.VOTE_TOTALS].column("state").to_pylist() == ["IL", "VA"]
    assert copy.take_derived_keys() == {}  # taken once
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("OH", 3, 3)), _KEY)
    with pytest.raises(ValueError, match="vote_totals is kept across scopes at most 2 rows; this change leaves it 3"):
        await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=rows)], mark=2)
    assert shared.rows(copy_hooks.VOTE_TOTALS) == [("IL", 2, "change"), ("VA", 1, "change")]
    assert copy.take_derived_keys() == {}


async def test_a_start_that_read_l3_whole_settles_the_copy_whole_on_its_first_pass_through_the_stages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips with no whole settle in the start sequence: the start that read L3 whole leaves the backend's hooks
    deferred, its first pass labelled with a stamp settles every state whole (one ``settle_whole``, after a failed
    one that failed only the pass), and a change after it derives its state as it applies."""
    l3, log, lock, objects, pointers = _L3(), _Log(), _Seqlock(), _Objects(), _Pointers()
    l3.put([("VA", i, 1) for i in range(10)] + [("IL", i, 2) for i in range(5)])
    log.commit(None)
    shared, follower = await _replica(l3, log, lock, objects, pointers, "a", shared=await _totaled())
    backend = shared.copy.backend
    assert not await follower.start()  # no checkpoint: the start reads L3 whole
    assert backend.whole_settle_due  # its changes apply with nothing derived until the whole settle
    settles: list[str] = []
    settle_whole = backend.settle_whole

    async def failing_once() -> Any:
        settles.append("asked")
        if len(settles) == 1:
            raise RuntimeError("the apply worker died mid-settle")
        return await settle_whole()

    monkeypatch.setattr(backend, "settle_whole", failing_once)
    with pytest.raises(RuntimeError, match="mid-settle"):
        await follower.catch_up()
    assert backend.whole_settle_due
    assert shared.rows(copy_hooks.VOTE_TOTALS) == []  # the whole read applied, nothing derived from it
    assert shared.rows(_TABLE) == l3.held()
    assert await follower.catch_up()
    assert settles == ["asked", "asked"]
    assert not backend.whole_settle_due
    assert shared.rows(copy_hooks.VOTE_TOTALS) == [("IL", 10, "whole"), ("VA", 10, "whole")]
    # settled once: a pass after it settles nothing more, and a change derives its own state as it applies
    l3.put([("IL", 0, 50)])
    log.commit([("IL", 0)])
    lock.version += 1
    assert await follower.catch_up()
    assert settles == ["asked", "asked"]
    assert shared.rows(copy_hooks.VOTE_TOTALS) == [("IL", 58, "change"), ("VA", 10, "whole")]


async def test_a_start_from_a_checkpoint_defers_nothing_and_asks_no_whole_settle() -> None:
    """Flips if a start wholly from a checkpoint deferred the hooks: its changes derive as they apply."""
    l3, log, lock, objects, pointers = _L3(), _Log(), _Seqlock(), _Objects(), _Pointers()
    l3.put([("VA", i, 1) for i in range(4)])
    log.commit(None)
    first, writer = await _replica(l3, log, lock, objects, pointers, "a", shared=await _totaled())
    assert not await writer.start()
    assert await writer.catch_up()
    await writer.checkpointed()
    second, follower = await _replica(l3, log, lock, objects, pointers, "b", shared=await _totaled())
    assert await follower.start()
    assert not second.copy.backend.whole_settle_due
    l3.put([("VA", 0, 9)])
    log.commit([("VA", 0)])
    lock.version += 1
    assert await follower.catch_up()
    assert second.rows(copy_hooks.VOTE_TOTALS) == [("VA", 12, "change")]


async def test_the_whole_settle_job_runs_once_at_a_start_not_wholly_from_a_checkpoint_never_on_a_pass() -> None:
    """the proving test of the whole settle declared in shared_copy._settle_whole_job (derive_whole, kind cold_start:
    Pace 2026-11-26, a pod start from the delta-files volume counts as a cold start): it runs once, at the first
    labelled pass after a start not wholly from a checkpoint (here one with no checkpoint: a start from the volume's
    fulls leaves it due the same way, CopyFollower.start), and never on a pass after it; a start wholly from a
    checkpoint never runs it. Its rows say which derived them: ``whole`` by derive_whole, ``change`` by derive."""
    l3, log, lock, objects, pointers = _L3(), _Log(), _Seqlock(), _Objects(), _Pointers()
    l3.put([("VA", i, 1) for i in range(10)] + [("IL", i, 2) for i in range(5)])
    log.commit(None)
    shared, follower = await _replica(l3, log, lock, objects, pointers, "a", shared=await _totaled())
    assert not await follower.start()
    assert shared.copy.backend.whole_settle_due
    assert await follower.catch_up()
    assert shared.rows(copy_hooks.VOTE_TOTALS) == [("IL", 10, "whole"), ("VA", 10, "whole")]
    for votes in (50, 60):
        l3.put([("IL", 0, votes)])
        log.commit([("IL", 0)])
        lock.version += 1
        assert await follower.catch_up()
        assert not shared.copy.backend.whole_settle_due
    assert shared.rows(copy_hooks.VOTE_TOTALS) == [("IL", 68, "change"), ("VA", 10, "whole")]
    await follower.checkpointed()
    second, again = await _replica(l3, log, lock, objects, pointers, "b", shared=await _totaled())
    assert await again.start()  # wholly from the checkpoint
    assert not second.copy.backend.whole_settle_due
    assert await again.catch_up()
    assert all(how != "whole" for _state, _votes, how in second.rows(copy_hooks.VOTE_TOTALS))


def _record_parts(shared: SharedCopy, record: str) -> dict[str, int]:
    """each part of the record table the current version holds, and its file's inode."""
    current = shared.store.current
    assert current is not None
    return {part: os.stat(path).st_ino for part, path in held_parts(shared.store.root, current.name, record).items()}


async def test_a_record_table_is_out_of_the_checkpoint_and_untouched_by_the_starts_whole_settle() -> None:
    """Flips if the record of recent deletes the backend declares beside a table (``SharedCopyBackend(records=)``)
    is written into a checkpoint, or rewritten, read or dropped by the start's whole settle of the derived tables:
    the product never names it, so neither sees it."""
    l3, log, lock, objects, pointers = _L3(), _Log(), _Seqlock(), _Objects(), _Pointers()
    l3.put([("VA", i, 1) for i in range(10)] + [("IL", i, 2) for i in range(5)])
    log.commit(None)
    totals = (copy_hooks.VOTE_TOTALS_SCHEMA, PartRule(copy_hooks.VOTE_TOTALS, ("state",)))
    shared = await SharedCopy(
        [_FOLLOWED],
        derived={copy_hooks.VOTE_TOTALS: totals},
        hooks=copy_hooks.VoteTotals(),
        preload=(copy_hooks.__name__,),
        records=(_TABLE,),
    ).started()
    checkpoints = _checkpoints(shared, objects, pointers, "a")
    shared, follower = await _replica(l3, log, lock, objects, pointers, "a", shared=shared, checkpoints=checkpoints)
    backend = shared.copy.backend
    assert not await follower.start()  # no checkpoint: L3 read whole, the whole settle due
    assert backend.whole_settle_due
    record = backend.record_table(_TABLE)
    entries = pa.table(
        {
            "state": pa.array(["VA", "IL", None], pa.string()),
            "geo_id": pa.array([3, None, None], pa.int64()),
            PREFIX_WIDTH: pa.array([2, 1, 0], pa.int32()),
        },
        schema=prefix_table_schema([pa.field("state", pa.string()), pa.field("geo_id", pa.int64())]),
    )
    minute = 29_480_000
    stamps = pa.array([((minute * 60_000 + at) << 15) + 1 for at in range(3)], pa.int64())
    await backend.apply([ChangePage(ROWS, record, backend.record_page(_TABLE, entries, stamps, pa.array([False] * 3)))])
    held, parts = shared.rows(record), await asyncio.to_thread(_record_parts, shared, record)
    assert len(held) == 3 and list(parts) == [str(minute)]
    assert await follower.catch_up()  # the whole settle
    assert not backend.whole_settle_due
    assert shared.rows(copy_hooks.VOTE_TOTALS) == [("IL", 10, "whole"), ("VA", 10, "whole")]
    assert shared.rows(record) == held
    # the write before any other await: the settle asked for the follower's own checkpoint write, which takes the
    # lock at the loop's next turn, and this one must hold it. A write publishes no version, so the parts read after
    # it are the settle's
    written = await checkpoints.write(follower.current)
    assert await asyncio.to_thread(_record_parts, shared, record) == parts
    assert written is not None
    assert set(written.tables) == {_TABLE}
    assert not any(record in name for name in objects.objects)


async def test_a_record_page_staged_beside_a_change_publishes_in_its_version_and_a_table_without_one_refuses_it() -> (
    None
):
    """Flips if the record rows a merge built (``stage_record``) are not published in the same version as the change
    to their table, or a table the backend keeps no record of takes them (it is staged nothing more, as today)."""
    shared = await SharedCopy([_FOLLOWED], records=(_TABLE,)).started()
    copy = shared.copy
    keys, rows = f"{STAGE_PREFIX}k", f"{STAGE_PREFIX}r"
    await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("VA", 1, 1), ("VA", 2, 2)), _KEY)
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=rows)], mark=1)
    spec = copy.record_spec(_TABLE)
    assert spec is not None and spec.name == copy.backend.record_table(_TABLE)
    entries = pa.table(
        {"state": pa.array(["VA"], pa.string()), "geo_id": pa.array([1], pa.int64()), PREFIX_WIDTH: [2]},
        schema=prefix_table_schema([pa.field("state", pa.string()), pa.field("geo_id", pa.int64())]),
    )
    stamp = ((29_480_000 * 60_000) << 15) + 1
    page = copy.backend.record_page(_TABLE, entries, pa.array([stamp], pa.int64()), pa.array([False]))
    await _staged(shared, copy.stage_keys, keys, _TABLE, _KEY, _keys(("VA", 1)), rows_stage=rows)
    assert await _staged(shared, copy.stage_record, rows, _TABLE, page) == 1
    await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, keys=keys, rows=rows)], mark=2)
    assert shared.rows(_TABLE) == [("VA", 2, 2)]
    assert shared.rows(spec.name) == [(29_480_000, 2, "VA", 1, stamp, False)]
    plain = await _copy()
    assert plain.copy.record_spec(_TABLE) is None
    with pytest.raises(ValueError, match="no record"):
        await _staged(plain, plain.copy.stage_record, rows, _TABLE, page)


def _minute_stamp(minute: int, at: int) -> int:
    """an epoch in wall minute ``minute``, as a writer draws it: its wall milliseconds above the logical bits."""
    return ((minute * 60_000 + at) << 15) + 1


def _record_entries(shared: SharedCopy, minute: int, entries: Sequence[tuple[str | None, int | None, int]]) -> Any:
    """record rows of ``entries`` (state, geo, depth) in ``minute``, stamped in order."""
    prefixes = pa.table(
        {
            "state": pa.array([state for state, _, _ in entries], pa.string()),
            "geo_id": pa.array([geo for _, geo, _ in entries], pa.int64()),
            PREFIX_WIDTH: pa.array([depth for _, _, depth in entries], pa.int32()),
        },
        schema=prefix_table_schema([pa.field("state", pa.string()), pa.field("geo_id", pa.int64())]),
    )
    stamps = pa.array([_minute_stamp(minute, at) for at in range(len(entries))], pa.int64())
    return shared.copy.backend.record_page(_TABLE, prefixes, stamps, pa.array([False] * len(entries)))


async def test_the_record_read_for_a_passs_keys_probes_each_depth_in_each_bucket_and_reads_no_bucket_whole() -> None:
    """Flips if the record of recent deletes read for a pass's keys (``QueriedReads.record_of_keys``) does not find
    exactly the entries reaching them (a key's own delete, a clear of its state, a reset) in every minute bucket, or
    costs more than 5 keys x (key width + 1) x buckets probes, each a keyed search: a bucket's part mapped, never read
    whole (key values compared within the binary search's bound), and no part of the table itself. A record holding
    no bucket yet probes nothing."""
    shared = await SharedCopy([_FOLLOWED], records=(_TABLE,)).started()
    backend = shared.copy.backend
    reads = QueriedReads(shared.queries)
    spec = shared.copy.record_spec(_TABLE)
    assert spec is not None
    keys = _keys(*(("VA", geo) for geo in range(1, 6)))
    entries, counts = await reads.record_of_keys(spec, keys)
    assert (entries.num_rows, counts.probes, counts.parts_mapped) == (0, 0, 0)
    await backend.apply([ChangePage(ROWS, _TABLE, _rows(*(("VA", geo, 1) for geo in range(1_000))))])
    minutes = [29_480_000 + at for at in range(4)]
    filler = [("TX", geo, 2) for geo in range(1_000)]
    reaching: list[list[tuple[str | None, int | None, int]]] = [
        [("VA", 1, 2)],
        [("VA", None, 1)],
        [(None, None, 0)],
        [("VA", 9, 2), ("IL", None, 1)],
    ]
    for minute, mine in zip(minutes, reaching, strict=True):
        await backend.apply([ChangePage(ROWS, spec.name, _record_entries(shared, minute, [*filler, *mine]))])
    entries, counts = await reads.record_of_keys(spec, keys)
    found = sorted((row["_3tears_depth"], row["state"], row["geo_id"]) for row in entries.to_pylist())
    assert found == [(0, "", 0), (1, "VA", 0), (2, "VA", 1)]
    width, buckets = len(_KEY), len(minutes)
    # 5 full keys, 1 state, 1 reset a bucket: within 5 x (width + 1) a bucket
    assert counts.probes == (5 + 1 + 1) * buckets <= 5 * (width + 1) * buckets
    # the buckets probed, as the pass's line says them (copy_follower._StageSources, record)
    assert counts.buckets == buckets
    # one part a bucket mapped, the table's own never (the read is of the record's rule alone)
    assert counts.parts_mapped == buckets
    # key values compared: the binary search's bound, a probe of the record's key (bucket, depth and the table's key)
    rows_a_bucket = len(filler) + 2
    assert counts.compared <= counts.probes * (width + 2) * (math.ceil(math.log2(rows_a_bucket + 1)) + 1)
    assert counts.taken == 3
    assert (counts.sampled, counts.located, counts.entries) == (0, 0, 0)


async def test_a_table_the_copy_keeps_no_record_of_reads_no_record_and_probes_nothing() -> None:
    """Flips if the record read for a table the copy keeps no record of (``record_spec`` None) asks a query worker
    anything or counts a probe: it behaves exactly as before the record, with no extra read."""
    plain = await _copy()
    reads = QueriedReads(plain.queries)
    assert plain.copy.record_spec(_TABLE) is None
    answered = plain.queries.status().answered
    entries, counts = await reads.record_of_keys(plain.copy.record_spec(_TABLE), _keys(("VA", 1), ("VA", 2)))
    assert entries.num_rows == 0
    assert (counts.probes, counts.parts_mapped, counts.compared) == (0, 0, 0)
    assert plain.queries.status().answered == answered


async def test_a_listener_is_told_once_the_whole_settle_after_a_start_ends_with_no_change_after_it() -> None:
    """Flips if the whole settle a start leaves due ends with no listener told (dev 2026-12-02: a copy started, its
    one catch-up pass told its listeners while the derived tables were still empty, then settled whole and told no
    one; the product's report data, built on a listener's word, never built, and calls stayed shut for 17 min until
    the idle writer's next change). Arranged: a start that reads L3 whole (the settle due), one catch-up pass, then no
    further change. A listener must be told after the settle published, with the derived tables holding every scope."""
    l3, log, lock, objects, pointers = _L3(), _Log(), _Seqlock(), _Objects(), _Pointers()
    l3.put([("VA", i, 1) for i in range(10)] + [("IL", i, 2) for i in range(5)])
    log.commit(None)
    shared, follower = await _replica(l3, log, lock, objects, pointers, "a", shared=await _totaled())
    backend = shared.copy.backend
    told: list[tuple[Any, bool]] = []
    follower.on_change(lambda label: told.append((label, backend.whole_settle_due)))
    assert not await follower.start()
    assert backend.whole_settle_due, "the start read L3 whole: a whole settle is due"
    assert await follower.catch_up()
    assert not backend.whole_settle_due, "the pass settled the copy whole"
    assert shared.rows(copy_hooks.VOTE_TOTALS) == [("IL", 10, "whole"), ("VA", 10, "whole")]
    # no further change: nothing else will ever tell the listeners
    for _ in range(3):
        await asyncio.sleep(0)
    after_settle = [label for label, due in told if not due]
    assert after_settle, (
        "no listener was told once the start's whole settle ended (CopyFollower._settled_whole tells none): every "
        f"listener was told only while the settle was still due, its derived tables empty ({told}); with no later "
        "change, a consumer building on a listener's word (reports' ReportData, the calls gate) waits for the "
        "writer's next change"
    )


def _vote_page(*rows: tuple[str, int, int]) -> ChangePage:
    """a rows page of the followed votes table."""
    states, geos, votes = zip(*rows, strict=True)
    return ChangePage(
        ROWS,
        _TABLE,
        pa.table(
            {
                "state": pa.array(states, pa.string()),
                "geo_id": pa.array(geos, pa.int64()),
                "votes": pa.array(votes, pa.int64()),
            }
        ),
    )


async def test_a_whole_settle_is_a_step_of_the_apply_lane_its_merge_run_and_a_change_behind_it_applied_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if the stages' whole settle went past the apply lane: a settle that makes a tier merge due (it writes a
    per-run table's parts) gets that merge's turn with no change after it, and a change given while a settle waits
    its turn applies after it, the settle's merge between them."""
    runs = PartRule(copy_hooks.RUNS, ("state", "run_id", "candidate_id"), scope_column="state", run_column="run_id")
    shared = await SharedCopy(
        [_FOLLOWED],
        derived={copy_hooks.RUNS: (copy_hooks.RUNS_SCHEMA, runs)},
        hooks=copy_hooks.WholeRuns(),
        preload=(copy_hooks.__name__,),
    ).started()
    stages, backend = shared.copy, shared.copy.backend
    order: list[str] = []
    gate = asyncio.Event()
    gate.set()
    settle_whole, apply, merge = backend.settle_whole, backend.apply, backend.merge_round

    async def gated_settle() -> Any:
        order.append("settle")
        await gate.wait()
        return await settle_whole()

    async def spied_apply(*args: Any, **kwargs: Any) -> Any:
        order.append("apply")
        return await apply(*args, **kwargs)

    async def spied_merge(*args: Any) -> Any:
        order.append("merge")
        return await merge(*args)

    monkeypatch.setattr(backend, "settle_whole", gated_settle)
    monkeypatch.setattr(backend, "apply", spied_apply)
    # the lane's merge turn is a round (SharedCopyBackend.merge_round)
    monkeypatch.setattr(backend, "merge_round", spied_merge)
    await stages.lane.apply([_vote_page(("VA", 1, 1), ("NC", 1, 2))])
    assert stages.defer_settles_until_whole()
    order.clear()
    settled = await stages.settle_whole()
    assert settled is not None and copy_hooks.RUNS in settled.parts
    await stages.lane.drained()
    # the merge the settle made due had its turn, with no change after it
    assert order == ["settle", "merge"]
    assert stages.lane.status().settles == 1
    # a change given while a settle waits its turn applies after it, the settle's merge between them
    order.clear()
    gate.clear()
    settling = asyncio.create_task(stages.settle_whole())
    for _ in range(1_000):  # 10 s at most for the settle to take its turn
        if order:
            break
        await asyncio.sleep(0.01)
    change = await stages.lane.submit([_vote_page(("VA", 1, 9))])
    await asyncio.sleep(0.05)
    assert order == ["settle"]  # the change waits its turn behind the settle
    gate.set()
    again = await settling
    applied = await change
    assert again is not None and order == ["settle", "merge", "apply"]
    assert int(applied.version.removeprefix("c-")) > int(again.version.removeprefix("c-"))
    assert sorted(shared.rows(_TABLE)) == [("NC", 1, 2), ("VA", 1, 9)]
    assert stages.lane.status().settles == 2


#: :data:`copy_hooks.VOTE_TOTALS` as an ordinary derived table, kept per state (its scope the votes' own)
_SCOPED_TOTALS = FollowedTable(
    name=copy_hooks.VOTE_TOTALS,
    key=("state",),
    columns=(
        Column(name="state", column_type=STRING_TYPE),
        Column(name="votes", column_type=BIGINT_TYPE),
        Column(name="how", column_type=STRING_TYPE),
    ),
    scope=("state", "state:"),
)


async def _scoped_totals() -> SharedCopy:
    """a copy whose hooks derive :data:`copy_hooks.VOTE_TOTALS` per state, change by change and whole."""
    totals = (copy_hooks.VOTE_TOTALS_SCHEMA, PartRule(copy_hooks.VOTE_TOTALS, ("state",), scope_column="state"))
    return await SharedCopy(
        [_FOLLOWED],
        derived={copy_hooks.VOTE_TOTALS: totals},
        hooks=copy_hooks.VoteTotals(),
        preload=(copy_hooks.__name__,),
    ).started()


async def test_a_replica_started_from_the_first_checkpoint_after_a_whole_read_holds_every_derived_row() -> None:
    """Flips (fails today) while a start that read L3 whole writes its first checkpoint before its whole settle
    publishes: that checkpoint holds the derived tables empty, later checkpoints rewrite only the scopes a change
    touches, and a replica started wholly from any of them serves no derived row of a scope unchanged since.
    Correct: every derived row the writer holds, in the first checkpoint and in every replica started from it."""
    l3, log, lock, objects, pointers = _L3(), _Log(), _Seqlock(), _Objects(), _Pointers()
    l3.put([("VA", i, 1) for i in range(10)] + [("IL", i, 2) for i in range(5)] + [("OH", i, 3) for i in range(4)])
    log.commit(None)
    shared, writer = await _replica(
        l3, log, lock, objects, pointers, "a", shared=await _scoped_totals(), derived=[_SCOPED_TOTALS]
    )
    assert not await writer.start()  # no checkpoint: L3 read whole; the whole settle is due
    assert await writer.catch_up()  # the pass applies (and asks a checkpoint), then settles whole
    await writer.checkpointed()
    held = shared.rows(copy_hooks.VOTE_TOTALS)
    assert held == [("IL", 10, "whole"), ("OH", 12, "whole"), ("VA", 10, "whole")]
    second, replica = await _replica(
        l3, log, lock, objects, pointers, "b", shared=await _scoped_totals(), derived=[_SCOPED_TOTALS]
    )
    assert await replica.start()  # wholly from the checkpoint: no whole settle, nothing derived again
    assert await replica.catch_up()
    assert second.rows(copy_hooks.VOTE_TOTALS) == held


async def test_the_record_window_never_goes_down_and_a_quiet_tables_record_keeps_its_buckets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if the record window (``copy_follower.record_window``) goes down when an older change applies after a
    newer one (its trim then staged from the older epoch's floor), a staged trim lets a bucket go that is not wholly
    below the floor's minute, or a quiet table's record loses a bucket while a clock runs a year ahead: the window is
    the table's own newest applied epoch, never a clock (owner's ruling, 2026-12-05)."""
    l3, log, lock, objects, pointers = _L3(), _Log(), _Seqlock(), _Objects(), _Pointers()
    l3.put([("VA", i, 1) for i in range(3)])
    log.commit(None)
    shared = await SharedCopy([_FOLLOWED], records=(_TABLE,)).started()
    shared, follower = await _replica(l3, log, lock, objects, pointers, "a", shared=shared)
    assert not await follower.start()
    assert await follower.catch_up()
    copy = shared.copy
    record = copy.backend.record_table(_TABLE)
    base = 29_480_000
    for minute in range(base + 1, base + 23):
        await copy.backend.apply([ChangePage(ROWS, record, _record_entries(shared, minute, [("VA", minute, 2)]))])
    held = await asyncio.to_thread(_record_parts, shared, record)
    newer, older = _minute_stamp(base + 22, 5), _minute_stamp(base + 5, 5)
    rows = f"{STAGE_PREFIX}{_TABLE}__rows"
    window: int | None = None
    for at, newest in enumerate((newer, older)):
        window, minute = record_window(window, None, newest)
        assert (window, minute) == (newer, base + 2)
        await _staged(shared, copy.stage_rows, rows, _TABLE, _rows(("VA", 1, 50 + at)), _KEY)
        await _staged(shared, copy.stage_record_trim, rows, _TABLE, minute)
        await copy.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=rows)])
    # a stage of two passes names the higher of its own and the table's
    assert record_window(older, newer, older) == (newer, base + 2)
    # the newer change let minute 1 go (wholly below its floor, minute 2); the older one's trim was the newer's floor
    trimmed = {part: inode for part, inode in held.items() if part != str(base + 1)}
    assert await asyncio.to_thread(_record_parts, shared, record) == trimmed
    # a quiet table: a clock a year ahead, passes with nothing heard, and the record keeps every bucket it held
    ahead = 365 * 24 * 3600.0
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + ahead)
    for _ in range(3):
        await follower.catch_up()
    assert await asyncio.to_thread(_record_parts, shared, record) == trimmed
    assert follower.newest_applied(_TABLE) is None
