"""a copy follower's key work, the CPU of a pass that scales with its keys, run in its worker process.

**Why.** CPU in a serving process belongs in a worker process, never on the event loop and never on a thread
(:mod:`~threetears.core.process_workers`): a thread's Arrow kernels release the interpreter lock, but they still take
the pod's cores from page serving. A pass's key work held the loop 12.2 s in one page (``distinct_keys`` under
``_stage_keyed``) and 24.3 s more hearing keys (``key_text_table`` under ``_drained``) in the local burst replay of
2026-11-25, and a waited-for file's 200,000 keys held one turn 11.1 ms on the pool host brooks-14th-mbp. Each piece
runs here instead, in the copy's own worker process (:class:`~threetears.core.collections.copy_follower.CopyFollower`'s
one :class:`~threetears.core.process_workers.ProcessWorkers`, the one its drift checks run in).

**What crosses.** Plain data (:mod:`~threetears.core.process_workers`): the key's columns, its timestamp columns, a
scope's prefix, the held scopes, epochs as text, every table as Arrow IPC stream bytes, and back the tables as IPC bytes
and the flags as numpy ``bool`` bytes. Each ``*_job`` is the worker's entry; its pure core (the same name without
``_job``) runs on the caller's thread for input under :data:`INLINE_KEYS`, where the round trip costs more than the work.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, NamedTuple

from threetears.core.collections.delta_files import (
    NO_FLOOR,
    RECORD_COPY_ONLY,
    RECORD_STAMP,
    DeltaFileUnreadableError,
    DeltaKeys,
    DeltaTable,
    HeldDeltaRows,
    joined_key_texts,
    key_text_table,
    keys_lacking,
    read_delta_file_key_scopes,
    read_delta_file_keys,
    read_delta_file_states,
    read_delta_table,
    read_delta_table_checked,
)
from threetears.core.collections.copy_rail import rail_typed
from threetears.core.collections.generation import split_generation_token
from threetears.core.ddl.row_epoch import EPOCH_COLUMN, epoch_wall_ms
from threetears.core.frozen_state import EMPTY
from threetears.core.shared_arrow import PiecedSlot, TableParts, read_version, run_list_of
from threetears.core.utils.cpu_quota import bound_native_threads

try:
    import numpy as np
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.ipc as pa_ipc

    # Arrow's own key kernels: a module of the Arrow extra, so imported with it
    from threetears.core.arrow_keys import (
        PREFIX_WIDTH,
        canonical_texts,
        distinct_keys,
        last_rows,
        greatest_at_keys,
        key_codes,
        rows_named,
        stored_instants,
    )

    # the copy's keyed read over a mapped version (Arrow's kernels too): the merge worker's read of its held rows
    from threetears.core.collections.keyed_parts import KeyedCounts, mapped_keyed_prefix_rows, mapped_keyed_rows
    from threetears.core.collections.copy_parts import LOCATED_PREFIX, PACKED_PREFIX, WHOLE_PART
except ImportError:  # NOSILENT: the snapshot extra is optional; a copy follower says so when built
    pa = None

__all__ = [
    "RECORD_BUCKET",
    "RECORD_DEPTH",
    "RecordSpec",
    "record_above",
    "record_fill",
    "record_probes",
    "record_since",
    "record_rows",
    "held_files_job",
    "held_file_states_job",
    "scopes_by_epoch",
    "as_is_answer",
    "as_is_job",
    "HEARD_INLINE_TEXT_KEYS",
    "heard_scope_counts",
    "heard_epochs_of",
    "heard_row_scopes_job",
    "heard_split",
    "heard_split_rows",
    "INLINE_KEYS",
    "cleared_reach_job",
    "cleared_reach_of",
    "epoch_plan_answer",
    "epoch_plan_job",
    "epoch_plan_of",
    "from_ipc",
    "heard_job",
    "heard_of",
    "heard_schema",
    "heard_scopes_job",
    "heard_scopes_of",
    "held_by_full",
    "held_scopes_answer",
    "held_scopes_job",
    "held_scopes_of",
    "ipc_bytes",
    "staged_prefix_rows_job",
    "joined",
    "joined_ipc",
    "leaving_keys_job",
    "leaving_keys_of",
    "merged_answer",
    "merged_drops_and_record",
    "merged_flags",
    "merged_job",
    "merged_rows_files",
    "merged_slot_of",
    "merged_slot_plain",
    "MERGED_KEYS",
    "MERGED_PIECE_BYTES",
    "MERGED_SCOPES",
    "newest_by_scope_job",
    "newest_by_scope_of",
    "page_scopes_answer",
    "page_scopes_job",
    "page_scopes_of",
    "partition_mine_job",
    "partition_mine_of",
    "partition_page_job",
    "partition_page_of",
    "past_floor_job",
    "past_floor_of",
    "past_states_job",
    "HEAR_NONE",
    "HEAR_OWN",
    "HEAR_WHOLE",
    "row_scope_counts",
    "stage_cut",
    "staged_of",
    "staged_scopes_job",
    "StagedFullParts",
    "taken_answer",
    "taken_job",
    "taken_of",
    "touched_job",
    "touched_of",
    "whole_page_answer",
    "whole_page_job",
    "whole_page_of",
    "without_keys_answer",
    "without_keys_job",
    "without_keys_of",
]

#: a heard batch's epoch column
_EPOCH: Final = "__epoch"

#: a key's scope column, beside its key columns
_SCOPE: Final = "__scope"
#: how a pair heard with no epoch is spelled when it is matched against the stage's (:func:`_pair_texts`): no epoch
#: is ever spelled so (epochs are ``incarnation:count``)
_NO_EPOCH_TEXT: Final = "\x00no epoch"

#: a pair's key's position among a pass's keys
_AT: Final = "__at"

#: the scope of a table of no scope while scopes are coded (its one state is named None): no scope is this text
_NO_SCOPE: Final = "\x00no scope"

#: below this many keys the work runs on the caller's thread: the worker's round trip (the IPC written, pickled through
#: the pool's pipe and read back) costs more than the work. Measured 2026-11-25 (macOS arm64, Python 3.14, a loaded
#: host): a 200,000-key page's heard batch took 3-8 ms on a thread and 25-144 ms through the worker (12-30 ms of it the
#: serving process's CPU); its page scopes 196-290 ms on a thread (all of it the serving process's CPU) and 342-656 ms
#: through the worker (43-74 ms of it the serving process's CPU);
#: the jobs added since keep the bound, each measured against it the same day: at 2,000 keys the work here took
#: 0.43 ms (a no-scope table's touched keys made distinct), 0.33 ms (a cleared prefix's reach), 0.28 ms (a whole read's
#: page with a scope held), 0.05 ms (a partition's page) of the loop's CPU, while the worker's round trip cost the
#: serving process 0.6-0.8 ms of CPU however small the job; past it the work grows with the keys (15 ms, 2.3 ms, 8.5 ms
#: at 100,000) and the round trip barely does (1.7 ms, 1.7 ms, 0.9 ms)
INLINE_KEYS: Final = 2_000

#: a heard batch of text keys (no timestamp key column) is spelled inline on the loop up to this many keys, in the worker
#: past it. Why: its work is a cast that keeps text as it is and one column of the epoch, about 6 ns a key of the loop's
#: CPU (2026-11-25, macOS arm64, Python 3.14, 4 text key columns: 0.33 ms at 50,000 keys, 0.79 ms at 100,000, 1.24 ms
#: at 200,000), while the worker's round trip cost the serving process 12-30 ms of CPU at 200,000 (the IPC written and
#: the answer read back). Past 100,000 keys (under 1 ms) the turn would grow toward the tests' 10 ms bar on slower pool
#: hosts, so a larger batch still goes to the worker. A timestamp key column is spelled a distinct value at a time in
#: Python (key_text), so such a batch goes to the worker past :data:`INLINE_KEYS`
HEARD_INLINE_TEXT_KEYS: Final = 100_000


def _one_cpu() -> bool:
    """bound this worker's Arrow pools to one CPU (each job: setting a pool to its own size changes nothing): the copy's
    worker is one process doing one job at a time, and pyarrow sizes its pools from the machine's cores (64 compute threads a worker on a 64-core host, each
    counted against the pod's thread limit: "can't start new thread" on the pool host monad-1, 2026-11-25).

    :return: whether pyarrow was there to bound
    :rtype: bool
    """
    return bound_native_threads(1)


def ipc_bytes(table: Any) -> bytes:
    """a table as Arrow IPC stream bytes.

    :param table: the table
    :ptype table: pyarrow.Table
    :return: the bytes
    :rtype: bytes
    """
    sink = pa.BufferOutputStream()
    with pa_ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return bytes(sink.getvalue())


def from_ipc(data: bytes) -> Any:
    """a table from Arrow IPC stream bytes (its buffers the bytes', not copied).

    :param data: the bytes
    :ptype data: bytes
    :return: the table
    :rtype: pyarrow.Table
    """
    return pa_ipc.open_stream(pa.py_buffer(data)).read_all()


def _flags(flags: Any) -> bytes:
    return np.asarray(flags, dtype=bool).tobytes()


def _unflags(data: bytes) -> Any:
    return np.frombuffer(data, dtype=bool) if data else None


def _flags_in(values: Any, among: Any) -> Any:
    """whether each value is among ``among``, as numpy flags (a null is not).

    :param values: the values
    :ptype values: pyarrow.Array | pyarrow.ChunkedArray
    :param among: the values looked for
    :ptype among: pyarrow.Array
    :return: one flag a value
    :rtype: numpy.ndarray
    """
    found = pc.fill_null(pc.is_in(values, value_set=among), False)
    return np.asarray(found.to_numpy(zero_copy_only=False), dtype=bool)


def _texts_of(column: Any) -> Any:
    """a column's values as text, a null as ``None`` (``str(value)``'s spelling of each, as a scope is named).

    :param column: the column
    :ptype column: pyarrow.Array | pyarrow.ChunkedArray
    :return: the texts
    :rtype: pyarrow.Array
    """
    if isinstance(column, pa.ChunkedArray):
        column = column.combine_chunks()
    texts = column if pa.types.is_string(column.type) else column.cast(pa.string())
    return pc.fill_null(texts, "None")


def _scope_texts(prefix: str, column: Any) -> Any:
    """each value of a scope column as the scope a row holding it belongs to: ``prefix`` and the value's text.

    :param prefix: the scope's prefix (``state:``)
    :ptype prefix: str
    :param column: the scope column's values
    :ptype column: pyarrow.Array | pyarrow.ChunkedArray
    :return: the scopes
    :rtype: pyarrow.Array
    """
    return pc.binary_join_element_wise(pa.scalar(prefix), _texts_of(column), "")


def heard_of(key: Sequence[str], instants: Collection[str], keys: Any, epoch: str | None) -> Any:
    """keys heard at one epoch, as one immutable batch: each key column as text (a timestamp key column's in its
    canonical text), and the epoch.

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param instants: its timestamp key columns
    :ptype instants: Collection[str]
    :param keys: one row a key, its key columns' values, in key order (by position)
    :ptype keys: pyarrow.Table
    :param epoch: the epoch they were heard at; None when heard with none
    :ptype epoch: str | None
    :return: the batch
    :rtype: pyarrow.Table
    """
    count = keys.num_rows
    named = pa.table({column: keys.column(at) for at, column in enumerate(key)})
    texts = key_text_table(named, key, instants)
    columns = [texts.column(column).combine_chunks() for column in key]
    epochs = pa.nulls(count, pa.string()) if epoch is None else pa.repeat(pa.scalar(epoch, pa.string()), count)
    return pa.Table.from_arrays([*columns, epochs], schema=heard_schema(key))


def heard_job(
    key: tuple[str, ...], instants: frozenset[str], keys: tuple[bytes, ...], epochs: tuple[str | None, ...]
) -> tuple[bytes, ...]:
    """:func:`heard_of` of each batch of keys at its epoch: the worker's job.

    :param key: the table's key columns
    :ptype key: tuple[str, ...]
    :param instants: its timestamp key columns
    :ptype instants: frozenset[str]
    :param keys: each batch's keys, IPC
    :ptype keys: tuple[bytes, ...]
    :param epochs: each batch's epoch
    :ptype epochs: tuple[str | None, ...]
    :return: each heard batch, IPC
    :rtype: tuple[bytes, ...]
    """
    _one_cpu()
    return tuple(
        ipc_bytes(heard_of(key, instants, from_ipc(batch), epoch)) for batch, epoch in zip(keys, epochs, strict=True)
    )


def _reached_of(key: Sequence[str], instants: Collection[str], held: Sequence[Any], known: Any, epoch: str) -> Any:
    """the keys a cleared prefix reaches, each once, as the batch heard at the clearing epoch: the keys of the copy's
    rows under it, and those heard or staged under it.

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param instants: its timestamp key columns
    :ptype instants: Collection[str]
    :param held: the copy's rows under the prefix (its key columns, as the copy holds them), in batches
    :ptype held: Sequence[pyarrow.Table]
    :param known: the keys heard or staged under it, key columns as text
    :ptype known: pyarrow.Table
    :param epoch: the clearing epoch
    :ptype epoch: str
    :return: the batch
    :rtype: pyarrow.Table
    """
    reached = [key_text_table(rows, key, instants) for rows in held] + [known.select(list(key))]
    keys = distinct_keys(pa.concat_tables(reached), list(key))
    return heard_of(key, instants, keys, epoch)


def held_scopes_of(
    key: Sequence[str], instants: Collection[str], scope: tuple[str, str], page: Any, held: Any, scopes: Any
) -> tuple[Any, Any]:
    """the rows the copy holds of a page's keys as each key and its scope, and which keys of the page are staged now (a
    key whose held row is of a scope a write holds is left out).

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param instants: its timestamp key columns
    :ptype instants: Collection[str]
    :param scope: the scope column and its prefix
    :ptype scope: tuple[str, str]
    :param page: the page's keys, key columns as text
    :ptype page: pyarrow.Table
    :param held: the copy's rows of them: key and scope columns as the copy holds them
    :ptype held: pyarrow.Table
    :param scopes: the scopes a write in progress holds; None for none
    :ptype scopes: pyarrow.Array | None
    :return: the held rows' keys as text and ``__scope``, and per key of the page whether it is staged now (None:
        every one is)
    :rtype: tuple[pyarrow.Table, numpy.ndarray | None]
    """
    mine = key_text_table(held, key, instants).append_column(_SCOPE, _scope_texts(scope[1], held.column(scope[0])))
    if scopes is None or not mine.num_rows:
        return mine, None
    late = mine.filter(pa.array(_flags_in(mine.column(_SCOPE), scopes)))
    if not late.num_rows:
        return mine, None
    return mine, ~_flags_in(joined_key_texts(page, list(key)), joined_key_texts(late, list(key)))


def held_scopes_job(
    key: tuple[str, ...],
    instants: frozenset[str],
    scope: tuple[str, str],
    page: bytes,
    held: bytes,
    scopes: tuple[str, ...] | None,
) -> tuple[bytes, bytes]:
    """:func:`held_scopes_of`: the worker's job.

    :param key: the table's key columns
    :ptype key: tuple[str, ...]
    :param instants: its timestamp key columns
    :ptype instants: frozenset[str]
    :param scope: the scope column and its prefix
    :ptype scope: tuple[str, str]
    :param page: the page's keys, IPC
    :ptype page: bytes
    :param held: the copy's rows of them, IPC
    :ptype held: bytes
    :param scopes: the scopes a write in progress holds; None for none
    :ptype scopes: tuple[str, ...] | None
    :return: the held rows' keys and scopes, IPC; the flags, or empty when every key is staged
    :rtype: tuple[bytes, bytes]
    """
    _one_cpu()
    among = None if scopes is None else pa.array(scopes, pa.string())
    mine, keep = held_scopes_of(key, instants, scope, from_ipc(page), from_ipc(held), among)
    return ipc_bytes(mine), b"" if keep is None else _flags(keep)


def held_scopes_answer(answer: tuple[bytes, bytes]) -> tuple[Any, Any]:
    """:func:`held_scopes_job`'s answer read back.

    :param answer: the answer
    :ptype answer: tuple[bytes, bytes]
    :return: as :func:`held_scopes_of`
    :rtype: tuple[pyarrow.Table, numpy.ndarray | None]
    """
    return from_ipc(answer[0]), _unflags(answer[1])


def page_scopes_of(
    key: Sequence[str],
    instants: Collection[str],
    scope: tuple[str, str],
    chunk: Any,
    found: Any,
    mine: Any,
    scopes: Any,
) -> tuple[Any, Any, Any]:
    """a page's keys' scopes, the row the copy holds and the row read now (a delete's, a move's) each, and which keys
    and rows stay staged: a key whose new row is of a scope a write holds waits.

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param instants: its timestamp key columns
    :ptype instants: Collection[str]
    :param scope: the scope column and its prefix
    :ptype scope: tuple[str, str]
    :param chunk: the page's keys staged now, key columns as text
    :ptype chunk: pyarrow.Table
    :param found: the rows read now: key and scope columns, as read
    :ptype found: pyarrow.Table
    :param mine: the rows the copy holds of the page (:func:`held_scopes_of`)
    :ptype mine: pyarrow.Table
    :param scopes: the scopes a write in progress holds; None for none
    :ptype scopes: pyarrow.Array | None
    :return: the keys with each row's scope (``__scope``), and per key of the chunk and per row read whether it stays
        (None: every one does)
    :rtype: tuple[pyarrow.Table, numpy.ndarray | None, numpy.ndarray | None]
    """
    columns = list(key)
    found_texts = key_text_table(found, columns, instants)
    found_scoped = found_texts.append_column(_SCOPE, _scope_texts(scope[1], found.column(scope[0])))
    both = distinct_keys(pa.concat_tables([mine, found_scoped]), [*columns, _SCOPE])
    chunk_texts = joined_key_texts(chunk, columns)
    both = both.filter(pa.array(_flags_in(joined_key_texts(both, columns), chunk_texts)))
    if scopes is None:
        return both, None, None
    left = both.filter(pa.array(_flags_in(both.column(_SCOPE), scopes)))
    if not left.num_rows:
        return both, None, None
    left_texts = joined_key_texts(left, columns)
    stays = ~_flags_in(chunk_texts, left_texts)
    rows_stay = ~_flags_in(joined_key_texts(found_texts, columns), left_texts)
    return both.filter(pa.array(~_flags_in(joined_key_texts(both, columns), left_texts))), stays, rows_stay


def page_scopes_job(
    key: tuple[str, ...],
    instants: frozenset[str],
    scope: tuple[str, str],
    chunk: bytes,
    found: bytes,
    mine: bytes,
    scopes: tuple[str, ...] | None,
) -> tuple[bytes, bytes, bytes]:
    """:func:`page_scopes_of`: the worker's job.

    :param key: the table's key columns
    :ptype key: tuple[str, ...]
    :param instants: its timestamp key columns
    :ptype instants: frozenset[str]
    :param scope: the scope column and its prefix
    :ptype scope: tuple[str, str]
    :param chunk: the page's keys staged now, IPC
    :ptype chunk: bytes
    :param found: the rows read now (key and scope columns), IPC
    :ptype found: bytes
    :param mine: the rows the copy holds of the page, IPC
    :ptype mine: bytes
    :param scopes: the scopes a write in progress holds; None for none
    :ptype scopes: tuple[str, ...] | None
    :return: the keys with their scopes, IPC; the chunk's and the rows' flags, each empty when every one stays
    :rtype: tuple[bytes, bytes, bytes]
    """
    _one_cpu()
    among = None if scopes is None else pa.array(scopes, pa.string())
    both, stays, rows_stay = page_scopes_of(
        key, instants, scope, from_ipc(chunk), from_ipc(found), from_ipc(mine), among
    )
    return ipc_bytes(both), b"" if stays is None else _flags(stays), b"" if rows_stay is None else _flags(rows_stay)


def page_scopes_answer(answer: tuple[bytes, bytes, bytes]) -> tuple[Any, Any, Any]:
    """:func:`page_scopes_job`'s answer read back.

    :param answer: the answer
    :ptype answer: tuple[bytes, bytes, bytes]
    :return: as :func:`page_scopes_of`
    :rtype: tuple[pyarrow.Table, numpy.ndarray | None, numpy.ndarray | None]
    """
    return from_ipc(answer[0]), _unflags(answer[1]), _unflags(answer[2])


def heard_schema(key: Sequence[str]) -> Any:
    """the schema of a batch of keys heard: each key column as text, named as the key, and the epoch.

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :return: the schema
    :rtype: pyarrow.Schema
    """
    return pa.schema([(column, pa.string()) for column in key] + [(_EPOCH, pa.string())])


def joined(batches: Sequence[Any], schema: Any) -> Any:
    """some batches as one table (their chunks, not copied); the schema's empty table when there are none.

    :param batches: the batches, each of ``schema``'s columns at least
    :ptype batches: Sequence[pyarrow.Table]
    :param schema: what each holds
    :ptype schema: pyarrow.Schema
    :return: the table
    :rtype: pyarrow.Table
    """
    if not batches:
        return schema.empty_table()
    return pa.concat_tables([batch.select(schema.names).cast(schema) for batch in batches])


def joined_ipc(batches: Sequence[Any], schema: Any) -> bytes:
    """some batches as one Arrow IPC stream, for the copy's worker process: their chunks joined (nothing copied) and
    written whole, one record batch a chunk. A copy of their buffers into the stream: the hand-off, so the caller runs
    it on a thread (IO, as :func:`ipc_bytes`).

    :param batches: the batches
    :ptype batches: Sequence[pyarrow.Table]
    :param schema: what each holds
    :ptype schema: pyarrow.Schema
    :return: the bytes
    :rtype: bytes
    """
    return ipc_bytes(joined(batches, schema))


def _later_than(rows: Any, key: Sequence[str], bar: str | None) -> Any:
    """per row of keys heard at their epochs, whether its key was heard at an epoch past ``bar`` (the table's generation
    as read before the pass's stamp): every row of such a key, so a key waits whole. One judgment a distinct epoch (a
    commit), never one a key; an epoch of another incarnation, or none, is never past it (nothing orders them).

    :param rows: the keys at their epochs (key columns as text, ``__epoch``)
    :ptype rows: pyarrow.Table
    :param key: the key's columns
    :ptype key: Sequence[str]
    :param bar: the generation read before the stamp; None for none
    :ptype bar: str | None
    :return: the flags, or None when no row is past it
    :rtype: numpy.ndarray | None
    """
    split = split_generation_token(bar) if bar is not None else None
    if split is None or not rows.num_rows:
        return None
    epochs = rows.column(_EPOCH)
    later = []
    for epoch in pc.unique(pc.drop_null(epochs)).to_pylist():  # one a distinct epoch (a commit), never one a key
        parsed = split_generation_token(epoch)
        if parsed is not None and parsed[0] == split[0] and parsed[1] > split[1]:
            later.append(epoch)
    if not later:
        return None
    newer = rows.filter(pa.array(_flags_in(epochs, pa.array(later, pa.string()))))
    return _flags_in(joined_key_texts(rows, list(key)), joined_key_texts(newer, list(key)))


def taken_of(
    key: Sequence[str],
    scope_at: tuple[str, int] | None,
    delta_files: bool,
    heard: Any,
    staged: Any,
    held: Any,
    bar: str | None,
) -> tuple[Any, Any, Any, int, bool, Any, Any]:
    """a pass's keys of one table from its batches heard (joined): each key at each epoch once, those of a scope a
    write holds left pending (when the key names its scope), and for a table that opts in to delta files, every epoch
    a key was staged from by an earlier pass beside the new ones, so its row is merged again from every change not yet
    applied.

    Which pairs and keys the stage holds already is said beside them, so the pass adds to the stage's bookkeeping only
    what is new: a key at an epoch it was not staged at, a key not staged before. Why (2026-12-18): a top-up added
    every pair and scope of a key staged again beside the ones the stage held, three passes of one moving state holding
    3,000 keys as 9,000 scope rows and 18,000 keys at epochs; working the stage out whole again each pass instead cost
    the stage's size, not the change's.

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param scope_at: the scope's prefix and the key column naming it, when the key names it; None otherwise
    :ptype scope_at: tuple[str, int] | None
    :param delta_files: whether the table opts in to delta files
    :ptype delta_files: bool
    :param heard: the batches heard, joined (key columns as text, ``__epoch``)
    :ptype heard: pyarrow.Table
    :param staged: the keys at their epochs earlier passes staged and no apply has taken yet, joined; None for none
    :ptype staged: pyarrow.Table | None
    :param held: the scopes a write in progress holds; None for none
    :ptype held: pyarrow.Array | None
    :param bar: the table's generation read before the pass's stamp; None for none
    :ptype bar: str | None
    :return: the keys (each once, in key order), the pairs (each key at each epoch, ``__at`` its key's position, in
        that order), the pairs left pending (None for none), how many keys they hold, whether some were heard past
        ``bar``, per pair whether the stage lacks it, and per key whether the stage lacks it (numpy flags)
    :rtype: tuple[pyarrow.Table, pyarrow.Table, pyarrow.Table | None, int, bool, numpy.ndarray, numpy.ndarray]
    """
    key = list(key)
    rows = distinct_keys(heard, [*key, _EPOCH])
    left = None
    left_keys = 0
    if held is not None and scope_at is not None:
        hold = pa.array(_flags_in(_scope_texts(scope_at[0], rows.column(key[scope_at[1]])), held))
        left = rows.filter(hold)
        rows = rows.filter(pc.invert(hold))
        left_keys = distinct_keys(left, key).num_rows
        left = left if left.num_rows else None
    later = _later_than(rows, key, bar)
    held_later = later is not None and bool(later.any())
    if held_later:
        # a key heard at an epoch past the generation read before the pass's stamp: its commit may be newer than the
        # stamp, so every epoch of it waits for the next pass, whose stamp holds it (one read, never read and redone)
        late = rows.filter(pa.array(later))
        rows = rows.filter(pa.array(~later))
        left_keys += distinct_keys(late, key).num_rows
        left = late if left is None else pa.concat_tables([left, late])
    known = staged is not None and staged.num_rows > 0
    if known and rows.num_rows:
        # a key heard again at an epoch an earlier pass staged it at (its row broadcast and its epoch's record, one
        # before the pass and one after) is staged already: read again, it was read twice for one change (the live
        # refresh test, 2 runs in 6, 2026-11-24). Each record's keys are read once; a key heard with no epoch has none
        # to match and is read as before
        again = pc.and_(
            pc.is_valid(rows.column(_EPOCH)),
            pa.array(_flags_in(joined_key_texts(rows, [*key, _EPOCH]), joined_key_texts(staged, [*key, _EPOCH]))),
        )
        rows = rows.filter(pc.invert(pc.fill_null(again, False)))
        if delta_files and rows.num_rows:
            bring = staged.filter(pa.array(_flags_in(joined_key_texts(staged, key), joined_key_texts(rows, key))))
            if bring.num_rows:
                rows = distinct_keys(pa.concat_tables([rows, bring]), [*key, _EPOCH])
    keys = distinct_keys(rows, key).sort_by([(column, "ascending") for column in key])
    positions = pc.index_in(joined_key_texts(rows, key), value_set=joined_key_texts(keys, key)).cast(pa.int64())
    pairs = rows.append_column(_AT, positions).sort_by([(_AT, "ascending")])
    if known and pairs.num_rows:
        fresh_pairs = ~_flags_in(_pair_texts(pairs, key), _pair_texts(staged, key))
        fresh_keys = ~_flags_in(joined_key_texts(keys, key), joined_key_texts(staged, key))
    else:
        fresh_pairs = np.ones(pairs.num_rows, dtype=bool)
        fresh_keys = np.ones(keys.num_rows, dtype=bool)
    return keys, pairs, left, left_keys, held_later, fresh_pairs, fresh_keys


def _pair_texts(rows: Any, key: Sequence[str]) -> Any:
    """each key at its epoch as one text, a key heard with no epoch spelled as such (never null), so a pair the stage
    holds is matched whether or not its epoch is known.

    :param rows: keys at their epochs (key columns as text, ``__epoch``)
    :ptype rows: pyarrow.Table
    :param key: the key columns
    :ptype key: Sequence[str]
    :return: one text a row
    :rtype: pyarrow.Array
    """
    epochs = pc.fill_null(rows.column(_EPOCH), _NO_EPOCH_TEXT)
    return joined_key_texts(rows.select(list(key)).append_column(_EPOCH, epochs), [*key, _EPOCH])


def taken_job(
    key: tuple[str, ...],
    scope_at: tuple[str, int] | None,
    delta_files: bool,
    heard: bytes,
    staged: bytes,
    held: tuple[str, ...] | None,
    bar: str | None,
) -> tuple[bytes, bytes, bytes, int, bool, bytes, bytes]:
    """:func:`taken_of`: the worker's job.

    :param key: the table's key columns
    :ptype key: tuple[str, ...]
    :param scope_at: the scope's prefix and the key column naming it; None when the key names none
    :ptype scope_at: tuple[str, int] | None
    :param delta_files: whether the table opts in to delta files
    :ptype delta_files: bool
    :param heard: the batches heard, joined, IPC
    :ptype heard: bytes
    :param staged: the keys earlier passes staged, joined, IPC; empty for none
    :ptype staged: bytes
    :param held: the scopes a write in progress holds; None for none
    :ptype held: tuple[str, ...] | None
    :param bar: the table's generation read before the pass's stamp; None for none
    :ptype bar: str | None
    :return: the keys and the pairs, IPC; the pairs left pending, IPC (empty for none); their keys' count; whether
        some were heard past ``bar``; the flags of the pairs and of the keys the stage lacks, as bytes
    :rtype: tuple[bytes, bytes, bytes, int, bool, bytes, bytes]
    """
    _one_cpu()
    among = None if held is None else pa.array(held, pa.string())
    keys, pairs, left, left_keys, later, fresh_pairs, fresh_keys = taken_of(
        key, scope_at, delta_files, from_ipc(heard), from_ipc(staged) if staged else None, among, bar
    )
    return (
        ipc_bytes(keys),
        ipc_bytes(pairs),
        b"" if left is None else ipc_bytes(left),
        left_keys,
        later,
        fresh_pairs.tobytes(),
        fresh_keys.tobytes(),
    )


def taken_answer(
    answer: tuple[bytes, bytes, bytes, int, bool, bytes, bytes],
) -> tuple[Any, Any, Any, int, bool, Any, Any]:
    """:func:`taken_job`'s answer read back.

    :param answer: the answer
    :ptype answer: tuple[bytes, bytes, bytes, int, bool, bytes, bytes]
    :return: as :func:`taken_of`
    :rtype: tuple[pyarrow.Table, pyarrow.Table, pyarrow.Table | None, int, bool, numpy.ndarray, numpy.ndarray]
    """
    keys, pairs, left, left_keys, later, fresh_pairs, fresh_keys = answer
    return (
        from_ipc(keys),
        from_ipc(pairs),
        from_ipc(left) if left else None,
        left_keys,
        later,
        np.frombuffer(fresh_pairs, dtype=bool).copy(),
        np.frombuffer(fresh_keys, dtype=bool).copy(),
    )


def under_of(key: Sequence[str], rows: Any, prefixes: Sequence[Sequence[tuple[str, str]]]) -> Any:
    """the keys of ``rows`` (keys at epochs, as text) under one of ``prefixes``, each once (compared as text).

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param rows: the keys heard or staged, joined
    :ptype rows: pyarrow.Table
    :param prefixes: the prefixes, each its columns' values as ``(column, value)`` pairs
    :ptype prefixes: Sequence[Sequence[tuple[str, str]]]
    :return: the keys, key columns as text
    :rtype: pyarrow.Table
    """
    under = np.zeros(rows.num_rows, dtype=bool)
    for prefix in prefixes:
        within = np.ones(rows.num_rows, dtype=bool)
        for column, value in prefix:
            equal = pc.fill_null(pc.equal(rows.column(column), pa.scalar(value, pa.string())), False)
            within &= np.asarray(equal.to_numpy(zero_copy_only=False), dtype=bool)
        under |= within
    return distinct_keys(rows.filter(pa.array(under)), list(key))


def cleared_reach_of(
    key: Sequence[str],
    instants: Collection[str],
    held: Sequence[Any],
    known: Any,
    prefixes: Sequence[Sequence[tuple[str, str]]],
    epoch: str,
) -> Any:
    """the keys cleared prefixes reach, each once, as the batch heard at the clearing epoch: the keys of the copy's rows
    under them, and those heard or staged under them (:func:`under_of`, :func:`_reached_of`).

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param instants: its timestamp key columns
    :ptype instants: Collection[str]
    :param held: the copy's rows under the prefixes (its key columns, as the copy holds them), in batches
    :ptype held: Sequence[pyarrow.Table]
    :param known: the keys heard or staged, joined (key columns as text, ``__epoch``)
    :ptype known: pyarrow.Table
    :param prefixes: the prefixes, each its columns' values as ``(column, value)`` pairs
    :ptype prefixes: Sequence[Sequence[tuple[str, str]]]
    :param epoch: the clearing epoch
    :ptype epoch: str
    :return: the batch
    :rtype: pyarrow.Table
    """
    return _reached_of(key, instants, held, under_of(key, known, prefixes), epoch)


def cleared_reach_job(
    key: tuple[str, ...],
    instants: frozenset[str],
    held: tuple[bytes, ...],
    known: bytes,
    prefixes: tuple[tuple[tuple[str, str], ...], ...],
    epoch: str,
) -> bytes:
    """:func:`cleared_reach_of`: the worker's job.

    :param key: the table's key columns
    :ptype key: tuple[str, ...]
    :param instants: its timestamp key columns
    :ptype instants: frozenset[str]
    :param held: the copy's rows under the prefixes, IPC
    :ptype held: tuple[bytes, ...]
    :param known: the keys heard or staged, joined, IPC
    :ptype known: bytes
    :param prefixes: the prefixes
    :ptype prefixes: tuple[tuple[tuple[str, str], ...], ...]
    :param epoch: the clearing epoch
    :ptype epoch: str
    :return: the batch, IPC
    :rtype: bytes
    """
    _one_cpu()
    return ipc_bytes(
        cleared_reach_of(key, instants, [from_ipc(rows) for rows in held], from_ipc(known), prefixes, epoch)
    )


def touched_of(key: Sequence[str], keys: Any) -> Any:
    """the keys an apply replaced in a table of no scope, each once: what a checkpoint patches its one part by.

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param keys: the keys staged, joined (key columns as text)
    :ptype keys: pyarrow.Table
    :return: the keys
    :rtype: pyarrow.Table
    """
    return distinct_keys(keys, list(key))


def touched_job(key: tuple[str, ...], keys: bytes) -> bytes:
    """:func:`touched_of`: the worker's job.

    :param key: the table's key columns
    :ptype key: tuple[str, ...]
    :param keys: the keys staged, joined, IPC
    :ptype keys: bytes
    :return: the keys, IPC
    :rtype: bytes
    """
    _one_cpu()
    return ipc_bytes(touched_of(key, from_ipc(keys)))


def _scopes_of(prefix: str | None, column: Any, count: int) -> Any:
    """each row's scope: ``prefix`` and its scope column's text; nulls for a table of no scope.

    :param prefix: the scope's prefix; None for a table of no scope
    :ptype prefix: str | None
    :param column: the scope column's values; None for a table of no scope
    :ptype column: pyarrow.ChunkedArray | None
    :param count: the rows
    :ptype count: int
    :return: the scopes
    :rtype: pyarrow.Array
    """
    if prefix is None or column is None:
        return pa.nulls(count, pa.string())
    return _scope_texts(prefix, column)


def _distinct_scopes(scopes: Any) -> tuple[str | None, ...]:
    """the distinct scopes of a column of them, sorted (a null first): one a state, never one a row.

    :param scopes: the scopes
    :ptype scopes: pyarrow.Array
    :return: the scopes
    :rtype: tuple[str | None, ...]
    """
    found = pc.unique(scopes).to_pylist()  # one a distinct scope (a state), never one a row
    return tuple(sorted(found, key=lambda scope: (scope is not None, scope or "")))


def whole_page_of(
    scope: tuple[str, str] | None, page: Any, held: Any
) -> tuple[Any, tuple[str | None, ...], tuple[tuple[str, int], ...]]:
    """a page of a whole read judged by its scope column: which rows stay (a row of a scope a write holds is left out;
    None: every row stays), the distinct scopes of the rows that stay, and how many rows of each held scope were left
    out. The page itself is filtered by the caller: a copy of the rows kept, memory, not a pass of judgment.

    :param scope: the scope column and its prefix; None for a table of no scope
    :ptype scope: tuple[str, str] | None
    :param page: the page (its scope column at least)
    :ptype page: pyarrow.Table
    :param held: the scopes a write in progress holds; None for none
    :ptype held: pyarrow.Array | None
    :return: the flags or None, the scopes, the held scopes' counts
    :rtype: tuple[numpy.ndarray | None, tuple[str | None, ...], tuple[tuple[str, int], ...]]
    """
    if scope is None:
        return None, (None,) if page.num_rows else (), ()
    of = _scope_texts(scope[1], page.column(scope[0]))
    if held is None:
        return None, _distinct_scopes(of) if page.num_rows else (), ()
    hit = _flags_in(of, held)
    if not hit.any():
        return None, _distinct_scopes(of) if page.num_rows else (), ()
    # one count a held scope (a state), never one a row
    counts = tuple(
        (found["values"], found["counts"]) for found in pc.value_counts(of.filter(pa.array(hit))).to_pylist()
    )
    stays = ~hit
    kept = of.filter(pa.array(stays))
    return stays, _distinct_scopes(kept) if len(kept) else (), counts


def whole_page_job(
    scope: tuple[str, str], page: bytes, held: tuple[str, ...] | None
) -> tuple[bytes, tuple[str | None, ...], tuple[tuple[str, int], ...]]:
    """:func:`whole_page_of`: the worker's job.

    :param scope: the scope column and its prefix
    :ptype scope: tuple[str, str]
    :param page: the page's scope column, IPC
    :ptype page: bytes
    :param held: the scopes a write in progress holds; None for none
    :ptype held: tuple[str, ...] | None
    :return: the flags (empty: every row stays), the scopes, the held scopes' counts
    :rtype: tuple[bytes, tuple[str | None, ...], tuple[tuple[str, int], ...]]
    """
    _one_cpu()
    among = None if held is None else pa.array(held, pa.string())
    stays, scopes, counts = whole_page_of(scope, from_ipc(page), among)
    return b"" if stays is None else _flags(stays), scopes, counts


def whole_page_answer(
    answer: tuple[bytes, tuple[str | None, ...], tuple[tuple[str, int], ...]],
) -> tuple[Any, tuple[str | None, ...], tuple[tuple[str, int], ...]]:
    """:func:`whole_page_job`'s answer read back.

    :param answer: the answer
    :ptype answer: tuple[bytes, tuple[str | None, ...], tuple[tuple[str, int], ...]]
    :return: as :func:`whole_page_of`
    :rtype: tuple[numpy.ndarray | None, tuple[str | None, ...], tuple[tuple[str, int], ...]]
    """
    return _unflags(answer[0]), answer[1], answer[2]


def partition_page_of(
    key: Sequence[str], instants: Collection[str], scope: tuple[str, str] | None, page: Any, held: Any
) -> tuple[bool, tuple[str | None, ...], Any]:
    """a page of a partition's L3 rows judged: whether a row is of a scope a write holds (the partition waits), the
    distinct scopes of its rows, and for a table of no scope the keys it replaces, as text.

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param instants: its timestamp key columns
    :ptype instants: Collection[str]
    :param scope: the scope column and its prefix; None for a table of no scope
    :ptype scope: tuple[str, str] | None
    :param page: the page's key and scope columns
    :ptype page: pyarrow.Table
    :param held: the scopes a write in progress holds; None for none
    :ptype held: pyarrow.Array | None
    :return: whether it clashed, the scopes, the keys replaced (None for a scoped table or a clash)
    :rtype: tuple[bool, tuple[str | None, ...], pyarrow.Table | None]
    """
    of = _scopes_of(scope[1] if scope else None, page.column(scope[0]) if scope else None, page.num_rows)
    if held is not None and _flags_in(of, held).any():
        return True, (), None
    replaced = key_text_table(page, key, instants) if scope is None else None
    return False, _distinct_scopes(of) if page.num_rows else (), replaced


def partition_page_job(
    key: tuple[str, ...],
    instants: frozenset[str],
    scope: tuple[str, str] | None,
    page: bytes,
    held: tuple[str, ...] | None,
) -> tuple[bool, tuple[str | None, ...], bytes]:
    """:func:`partition_page_of`: the worker's job.

    :param key: the table's key columns
    :ptype key: tuple[str, ...]
    :param instants: its timestamp key columns
    :ptype instants: frozenset[str]
    :param scope: the scope column and its prefix; None for a table of no scope
    :ptype scope: tuple[str, str] | None
    :param page: the page's key and scope columns, IPC
    :ptype page: bytes
    :param held: the scopes a write in progress holds; None for none
    :ptype held: tuple[str, ...] | None
    :return: whether it clashed, the scopes, the keys replaced, IPC (empty for none)
    :rtype: tuple[bool, tuple[str | None, ...], bytes]
    """
    _one_cpu()
    among = None if held is None else pa.array(held, pa.string())
    clashed, scopes, replaced = partition_page_of(key, instants, scope, from_ipc(page), among)
    return clashed, scopes, b"" if replaced is None else ipc_bytes(replaced)


def partition_mine_of(
    key: Sequence[str],
    instants: Collection[str],
    scope: tuple[str, str] | None,
    last: str,
    mine: Any,
    held: Any,
) -> tuple[tuple[str, ...], Any, tuple[str | None, ...], Any]:
    """the copy's own rows of some partitions (one prefix shape) judged: the values of the prefix's last column a row
    of a scope a write holds sits under (those partitions wait for the write), the rows kept (their key columns, as
    the copy holds them), their distinct scopes, and for a table of no scope their keys as text.

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param instants: its timestamp key columns
    :ptype instants: Collection[str]
    :param scope: the scope column and its prefix; None for a table of no scope
    :ptype scope: tuple[str, str] | None
    :param last: the prefix's last column
    :ptype last: str
    :param mine: the copy's rows under the prefixes: key and scope columns, as the copy holds them
    :ptype mine: pyarrow.Table
    :param held: the scopes a write in progress holds; None for none
    :ptype held: pyarrow.Array | None
    :return: the late values (sorted), the rows kept (key columns), the scopes, the keys replaced (None for a scoped
        table)
    :rtype: tuple[tuple[str, ...], pyarrow.Table, tuple[str | None, ...], pyarrow.Table | None]
    """
    of = _scopes_of(scope[1] if scope else None, mine.column(scope[0]) if scope else None, mine.num_rows)
    late: tuple[str, ...] = ()
    if held is not None and mine.num_rows:
        hit = _flags_in(of, held)
        if hit.any():
            values = key_text_table(mine, [last], instants).column(last)
            # the prefix values a held scope's rows sit under: one a prefix of the batch, never one a row
            late = tuple(sorted(pc.unique(values.filter(pa.array(hit))).to_pylist()))
            stays = pa.array(~_flags_in(values, pa.array(late, pa.string())))
            mine = mine.filter(stays)
            of = of.filter(stays)
    replaced = key_text_table(mine, key, instants) if scope is None and mine.num_rows else None
    return late, mine.select(list(key)), _distinct_scopes(of) if mine.num_rows else (), replaced


def partition_mine_job(
    key: tuple[str, ...],
    instants: frozenset[str],
    scope: tuple[str, str] | None,
    last: str,
    mine: bytes,
    held: tuple[str, ...] | None,
) -> tuple[tuple[str, ...], bytes, tuple[str | None, ...], bytes]:
    """:func:`partition_mine_of`: the worker's job.

    :param key: the table's key columns
    :ptype key: tuple[str, ...]
    :param instants: its timestamp key columns
    :ptype instants: frozenset[str]
    :param scope: the scope column and its prefix; None for a table of no scope
    :ptype scope: tuple[str, str] | None
    :param last: the prefix's last column
    :ptype last: str
    :param mine: the copy's rows under the prefixes, IPC
    :ptype mine: bytes
    :param held: the scopes a write in progress holds; None for none
    :ptype held: tuple[str, ...] | None
    :return: the late values, the rows kept (IPC), the scopes, the keys replaced (IPC, empty for none)
    :rtype: tuple[tuple[str, ...], bytes, tuple[str | None, ...], bytes]
    """
    _one_cpu()
    among = None if held is None else pa.array(held, pa.string())
    late, kept, scopes, replaced = partition_mine_of(key, instants, scope, last, from_ipc(mine), among)
    return late, ipc_bytes(kept), scopes, b"" if replaced is None else ipc_bytes(replaced)


def _positions(data: bytes) -> Any:
    """positions read back from their bytes (int64).

    :param data: the bytes
    :ptype data: bytes
    :return: the positions
    :rtype: numpy.ndarray
    """
    return np.frombuffer(data, dtype=np.int64)


def _bools(data: bytes) -> Any:
    """flags read back from their bytes, an empty run for none (never None, as :func:`_unflags` reads them).

    :param data: the bytes
    :ptype data: bytes
    :return: the flags
    :rtype: numpy.ndarray
    """
    return np.frombuffer(data, dtype=bool)


def _ipc_or_empty(table: Any) -> bytes:
    """a table as IPC bytes; empty bytes for None.

    :param table: the table, or None
    :ptype table: pyarrow.Table | None
    :return: the bytes
    :rtype: bytes
    """
    return b"" if table is None else ipc_bytes(table)


def _table_or_none(data: bytes) -> Any:
    """a table from IPC bytes; None for empty bytes.

    :param data: the bytes
    :ptype data: bytes
    :return: the table, or None
    :rtype: pyarrow.Table | None
    """
    return from_ipc(data) if data else None


def epoch_plan_of(pairs: Any, count: int) -> tuple[tuple[str, ...], Any, Any, Any]:
    """which keys each epoch heard names, oldest epoch first, and which keys no epoch orders (none, or two
    incarnations'): Arrow and numpy over a pass's pairs, never a Python object a key.

    :param pairs: the pass's keys at their epochs: ``__epoch`` and ``__at`` (each key's position among the keys)
    :ptype pairs: pyarrow.Table
    :param count: how many keys the pass took
    :ptype count: int
    :return: the epochs in order; every epoch's keys' positions, one run an epoch, in that order; where each run
        starts (and the last ends); per key, whether no epoch orders it
    :rtype: tuple[tuple[str, ...], numpy.ndarray, numpy.ndarray, numpy.ndarray]
    """
    at = np.asarray(pairs.column(_AT).to_numpy(), dtype=np.int64)
    epochs = pairs.column(_EPOCH).combine_chunks()
    distinct = pc.unique(pc.drop_null(epochs))
    names = distinct.to_pylist()  # one a distinct epoch heard this pass (a commit), never one a key
    parsed = [split_generation_token(name) for name in names]
    incarnations = {incarnation: n for n, incarnation in enumerate(sorted({p[0] for p in parsed if p is not None}))}
    inc_of = np.array([incarnations[p[0]] if p is not None else -1 for p in parsed] + [-1], dtype=np.int64)
    code = np.asarray(pc.fill_null(pc.index_in(epochs, value_set=distinct), -1).to_numpy(), dtype=np.int64)
    row_inc = inc_of[code]  # a null epoch's code is -1: the trailing -1
    no_epoch = np.zeros(count, dtype=bool)
    no_epoch[at[row_inc < 0]] = True
    low = np.full(count, np.iinfo(np.int64).max, dtype=np.int64)
    high = np.full(count, -1, dtype=np.int64)
    np.minimum.at(low, at, row_inc)
    np.maximum.at(high, at, row_inc)
    # heard under two incarnations of the log, whose counts do not order them
    no_epoch |= low != high
    keep = ~no_epoch[at]
    codes, positions = code[keep], at[keep]
    by_code = np.argsort(codes, kind="stable")
    codes, positions = codes[by_code], positions[by_code]
    # function-local: the epochs in order and each one's run of positions, one an epoch (a commit), never one a key
    order: list[str] = []
    runs: list[Any] = []
    for _parsed, n in sorted((p, n) for n, p in enumerate(parsed) if p is not None):
        low_at, high_at = (int(edge) for edge in np.searchsorted(codes, [n, n + 1]))
        if high_at > low_at:
            order.append(names[n])
            runs.append(positions[low_at:high_at])
    bounds = np.zeros(len(runs) + 1, dtype=np.int64)
    bounds[1:] = np.cumsum([len(run) for run in runs], dtype=np.int64)
    joined_runs = np.concatenate(runs).astype(np.int64) if runs else np.zeros(0, dtype=np.int64)
    return tuple(order), joined_runs, bounds, no_epoch


def epoch_plan_job(pairs: bytes, count: int) -> tuple[tuple[str, ...], bytes, bytes, bytes]:
    """:func:`epoch_plan_of`: the worker's job.

    :param pairs: the pass's pairs (``__epoch``, ``__at``), IPC
    :ptype pairs: bytes
    :param count: how many keys the pass took
    :ptype count: int
    :return: the epochs, and the positions, the runs' bounds and the flags as bytes
    :rtype: tuple[tuple[str, ...], bytes, bytes, bytes]
    """
    _one_cpu()
    order, positions, bounds, no_epoch = epoch_plan_of(from_ipc(pairs), count)
    return order, positions.tobytes(), bounds.tobytes(), _flags(no_epoch)


def epoch_plan_answer(answer: tuple[tuple[str, ...], bytes, bytes, bytes]) -> tuple[tuple[str, ...], Any, Any, Any]:
    """:func:`epoch_plan_job`'s answer read back.

    :param answer: the answer
    :ptype answer: tuple[tuple[str, ...], bytes, bytes, bytes]
    :return: as :func:`epoch_plan_of`
    :rtype: tuple[tuple[str, ...], numpy.ndarray, numpy.ndarray, numpy.ndarray]
    """
    order, positions, bounds, no_epoch = answer
    return order, _positions(positions), _positions(bounds), _bools(no_epoch)


def _merged_of(
    table: str,
    key: Sequence[str],
    instants: Collection[str],
    keys: Any,
    held: Any,
    plan: tuple[Sequence[str], Any, Any, Any],
    named: Sequence[tuple[str, str]],
    whys: Sequence[tuple[str, str]],
    root: str | None,
    excluded: Any = None,
    record: RecordSpec | None = None,
    recorded: Any = None,
    beside: Any = None,
) -> tuple[
    tuple[str, str, str, str] | None, Any, Any, Any, tuple[tuple[str, int, tuple[str, ...]], ...], int, Any, Any, Any
]:
    """a pass's rows of one table that opts in to delta files: the rows the copy holds, each epoch's file read off the
    volume in turn (the one before let go first) and applied to the keys heard at it
    (:class:`~threetears.core.collections.delta_files.HeldDeltaRows`), as L3 merged them. A key one of whose epochs
    names no file (an older writer's), or heard with no epoch that orders it, is read from L3 by key instead (a
    fallback, counted by why).

    **The keys a copy-only drop removed** (``HeldDeltaRows.dropped``): a key the last file reaching it left not held by
    a writer's copy-only clear, flagged from the files the merge reads anyway, so the copy stages it as a drop
    (``shared_copy.DROPS``) and its apply counts the held row as let go. A key a later file writes again is not
    flagged; nor is one read from L3 or applied as it is.

    **The record of recent deletes** (``record``, 2026-12-05): for a table the copy keeps one of, the stamped key
    deletes and prefix clears the merge applied (``HeldDeltaRows.recorded``: a delete it turned away, and any of an
    unstamped file, is not among them) are made the record's rows here, in this worker, each key spelled as the copy
    holds the table's (:func:`record_rows`); the copy stages them in the same change as the table's rows.

    **The record read for the pass** (``recorded``, 2026-12-05): the record's entries reaching the pass's keys, read by
    key by the follower before the job (``shared_copy.record_version_entries``), seed each key's floor (the newest
    stamp of an entry reaching it, :func:`_record_floors`), so a later file's upsert below a delete or clear an earlier
    pass applied is turned away as one below this pass's own. And a record row this pass would hand back that is not
    above the entry the record already holds for its depth and key is left out (:func:`_above_recorded`): the apply
    replaces a record row by its key, so a later change's lower stamp would otherwise replace a higher one in its
    minute. A clear the pass applies whose prefix leads none of the keys merged was never probed by that read: its
    record row is handed back apart, unjudged (:func:`_unprobed`), for the follower to judge by one keyed lookup of its
    own record key (2026-12-05).

    :param table: the table
    :ptype table: str
    :param key: its key columns
    :ptype key: Sequence[str]
    :param instants: its timestamp key columns
    :ptype instants: Collection[str]
    :param keys: the pass's keys, key columns as text, in key order
    :ptype keys: pyarrow.Table
    :param held: the rows the copy holds of the keys, typed as the rail answers them: its schema is the rows'
    :ptype held: pyarrow.Table
    :param plan: each epoch's keys (:func:`epoch_plan_of`)
    :ptype plan: tuple[Sequence[str], numpy.ndarray, numpy.ndarray, numpy.ndarray]
    :param named: each epoch whose record names a file, and the file
    :ptype named: Sequence[tuple[str, str]]
    :param whys: each epoch whose file cannot be named, and why
    :ptype whys: Sequence[tuple[str, str]]
    :param root: the delta files' directory; None when no volume is mounted
    :ptype root: str | None
    :param record: the table's record of recent deletes (``shared_copy.SharedCopyBackend.record_spec``); None keeps
        none
    :ptype record: RecordSpec | None
    :param recorded: the record's entries reaching the pass's keys, its rows as the record holds them; None or empty
        for none (and always for a table the copy keeps no record of)
    :ptype recorded: pyarrow.Table | None
    :param beside: the record's rows of the clears of the files the as-is check applied whole and this merge never
        reads (``as_is_job``'s fourth item): joined with this pass's own, each record key once (:func:`_newest_once`),
        then judged with them. None or empty for none
    :ptype beside: pyarrow.Table | None
    :return: what the table waits for instead (the file, its epoch, why, and the error) or None; the rows that exist
        after the change and each one's key's position, ascending; per key, whether it is read from L3 instead; the
        keys so read by why (their count and the files named); how many changes were applied; per key, whether a
        copy-only drop removed it (None on a wait); the record's rows judged against the record (None for none kept,
        or on a wait); the record's rows of clears leading none of the keys merged, not yet judged (None for none, or
        on a wait)
    :rtype: tuple[tuple[str, str, str, str] | None, pyarrow.Table | None, numpy.ndarray | None,
        numpy.ndarray | None, tuple[tuple[str, int, tuple[str, ...]], ...], int, numpy.ndarray | None,
        pyarrow.Table | None, pyarrow.Table | None]
    """
    order, positions, bounds, no_epoch = plan
    count = keys.num_rows
    # function-local and read-only: each epoch's file or why it has none, one an epoch (a commit), never one a key
    files_of = dict(named)
    why_of = dict(whys)
    from_l3 = np.zeros(count, dtype=bool)
    # the keys a whole-rows file holds, applied as it is (as_is_of): never merged, and no row of theirs answered
    skipped = np.zeros(count, dtype=bool) if excluded is None else np.asarray(excluded, dtype=bool)
    # function-local: by why, the keys read from L3 and the files named
    fallbacks: dict[str, tuple[int, frozenset[str]]] = {}

    def fell(why: str, mine: Any) -> None:
        new = mine[~from_l3[mine]]
        if len(new):
            from_l3[new] = True
            had, files = fallbacks.get(why, (0, frozenset()))
            fallbacks[why] = (had + int(len(new)), files)

    fell("no_epoch", np.flatnonzero(no_epoch))
    for at, epoch in enumerate(order):
        if epoch in why_of:
            fell(why_of[epoch], positions[int(bounds[at]) : int(bounds[at + 1])])
    rows = HeldDeltaRows(
        key,
        keys,
        dict(zip(held.schema.names, held.schema.types, strict=True)),
        instants=instants,
        record=record is not None,
    )
    rows.hold(held)
    entries = recorded if record is not None and recorded is not None and recorded.num_rows else None
    if record is not None and entries is not None:
        rows.seed(_record_floors(record, keys, entries))
    # function-local: by file, the keys its changes were applied to (a commit of several records names one file: its
    # changes of a key are applied once, at its first record)
    applied: dict[str, Any] = {}
    file: tuple[str, Any] | None = None
    for at, epoch in enumerate(order):
        if epoch in why_of:
            continue
        name = files_of[epoch]
        done = applied.setdefault(name, np.zeros(count, dtype=bool))
        mine = positions[int(bounds[at]) : int(bounds[at + 1])]
        mine = mine[~from_l3[mine] & ~done[mine] & ~skipped[mine]]
        if not len(mine):
            continue
        if file is None or file[0] != name:
            file = None  # the file before is let go first: one file's Arrow held at a time
            if root is None:
                return (name, epoch, "file_missing", ""), None, None, None, (), 0, None, None, None
            try:
                file = (name, read_delta_table(Path(root) / name, table=table))
            except FileNotFoundError:
                # NOSILENT: answered as the wait it is; the serving process counts it and logs it at WARNING
                return (name, epoch, "file_missing", ""), None, None, None, (), 0, None, None, None
            except DeltaFileUnreadableError as exc:
                # NOSILENT: answered as the wait it is, with the error; the serving process logs it at WARNING
                return (name, epoch, "file_unreadable", str(exc)), None, None, None, (), 0, None, None, None
        # the record named the key at this epoch and its file holds no change of it, nor clears a prefix of it: never
        # guessed, and never read from L3 (decision 29): the writer is asked to recreate it from the record
        if len(rows.apply(file[1], mine)):
            return (name, epoch, "key_not_in_file", ""), None, None, None, (), 0, None, None, None
        done[mine] = True
    file = None
    merged, at_of = rows.rows()
    keep = ~from_l3[at_of] & ~skipped[at_of]
    if not keep.all():
        merged, at_of = merged.filter(pa.array(keep)), at_of[keep]
    fell_back = tuple((why, keys_read, tuple(sorted(files))) for why, (keys_read, files) in sorted(fallbacks.items()))
    # a key read from L3 or applied as it is was never merged here: its flag is the files' word on no key of it
    dropped = rows.dropped() & ~from_l3 & ~skipped
    kept = unjudged = None
    if record is not None:
        applied_entries = rows.recorded()
        page = (
            record_rows(
                record,
                applied_entries.select([*key, PREFIX_WIDTH]),
                applied_entries.column(RECORD_STAMP),
                applied_entries.column(RECORD_COPY_ONLY),
            )
            if applied_entries.num_rows
            else None
        )
        if beside is not None and beside.num_rows:
            # one page of the record naming a key twice keeps its last row, so the as-is check's clears and this
            # pass's own are joined, each record key its newest, before either is judged
            page = (
                beside
                if page is None
                else _newest_once(record.schema, record.key, pa.concat_tables([page, beside.cast(page.schema)]))
            )
        if page is not None:
            kept, unjudged = _unprobed(record, page, keys if excluded is None else keys.filter(pa.array(~skipped)))
            if kept is not None and entries is not None:
                kept = _above_recorded(record, kept, entries)
    return (
        None,
        merged,
        np.asarray(at_of, dtype=np.int64),
        from_l3,
        fell_back,
        rows.applied,
        dropped,
        kept,
        unjudged,
    )


#: the range rule's per-key marks (:func:`_as_is_routed_of`): no earlier epoch names the key; an earlier epoch naming
#: it says no range and none could be worked out, so no file's stamps are above it
_NOT_NAMED: Final = -1
_UNSTAMPED: Final = (1 << 63) - 1


class _AsIsRoutes(NamedTuple):
    """how the range rule routed a pass's whole files (:func:`_as_is_routed_of`), counted a file: plain ints, so the
    worker's answer carries them.

    :ivar out_of_order: whole files sent to the merge because an earlier epoch of the pass naming one of their keys
        stamped a row above their lowest stamp, or said no range and stamped nothing it could be worked out from
    :ivar worked_out: files whose range of row stamps was worked out from their own ``epoch`` column (their record
        said none), each once
    :ivar unstamped: whole files sent to the merge because they say no range and their rows carry no stamp
    :ivar recorded: whole files sent to the merge because the copy's record of recent deletes holds a delete or clear
        of one of their keys stamped above that key's row in the file (record build order step 4, 2026-12-05)
    """

    out_of_order: int = 0
    worked_out: int = 0
    unstamped: int = 0
    recorded: int = 0


def _row_epoch_range(delta: DeltaTable) -> tuple[int, int] | None:
    """the range of row stamps a delta file's rows hold, worked out from the file itself: the lowest and highest of
    its rows' ``epoch`` column. None when any row carries no stamp, or the file has no rows or no such column: its
    rows' order against another commit's is then unknown. Its clears are not in it (:func:`_clears_high`).

    Why (owner's ruling of 2026-12-05, "a file that does not say its range of row stamps"): a record from a writer
    before ``s_max`` (every 0.96.x release) says no range, yet every row of a versioned table's file carries its
    stamp. One vectorised min and max over the column of the file already read, in the copy's worker; no extra read
    and no Python value a row.

    :param delta: the file, read
    :ptype delta: DeltaTable
    :return: (lowest, highest), or None
    :rtype: tuple[int, int] | None
    """
    rows = delta.rows
    if EPOCH_COLUMN not in rows.column_names or not rows.num_rows:
        return None
    column = rows.column(EPOCH_COLUMN)
    if column.null_count:
        return None
    bounds = pc.min_max(column)
    return int(bounds["min"].as_py()), int(bounds["max"].as_py())


def _clears_high(delta: DeltaTable) -> int | None:
    """the highest stamp of a delta file's clears: :data:`_NOT_NAMED` for a file clearing nothing, None when any clear
    carries no stamp (an older writer's, or a rebuilt load's reach prefix).

    Why apart from :func:`_row_epoch_range` (2026-12-05): a file's own clears apply before its rows in its own commit,
    so only its rows' lowest stamp orders it after an earlier commit, and a file whose rows carry stamps keeps the
    quick route whatever its clears say (owner's ruling: the careful route is for a file with no stamps at all). As the
    earlier commit its clears count: one at C hides every later file's row below C, as L3's marker does.

    :param delta: the file, read
    :ptype delta: DeltaTable
    :return: the highest clear stamp, :data:`_NOT_NAMED`, or None
    :rtype: int | None
    """
    if delta.prefixes is None or not delta.prefixes.num_rows:
        return _NOT_NAMED
    if delta.prefix_epochs is None or delta.prefix_epochs.null_count:
        return None
    return int(pc.max(delta.prefix_epochs).as_py())


def as_is_of(
    table: str,
    key: Sequence[str],
    instants: Collection[str],
    columns: Collection[str],
    keys: Any,
    plan: tuple[Sequence[str], Any, Any, Any],
    named: Sequence[tuple[str, str]],
    root: str | None,
) -> tuple[Any, tuple[tuple[str, tuple[int, int, int, int, int, bytes] | None, int], ...]]:
    """:func:`_as_is_routed_of` with the range rule off: today's route for every caller.

    :return: per key, whether a file applied as it is holds it; each such file (its name, as it was verified, its
        rows), in epoch order
    :rtype: tuple[numpy.ndarray, tuple[tuple[str, tuple | None, int], ...]]
    """
    flags, found, _ = _as_is_routed_of(table, key, instants, columns, keys, plan, named, root)
    return flags, found


def _as_is_routed_of(
    table: str,
    key: Sequence[str],
    instants: Collection[str],
    columns: Collection[str],
    keys: Any,
    plan: tuple[Sequence[str], Any, Any, Any],
    named: Sequence[tuple[str, str]],
    root: str | None,
    *,
    ranges: Sequence[tuple[str, int | None, int | None]] = (),
    keep_newer: bool = False,
    record: RecordSpec | None = None,
    recorded: Any = None,
) -> tuple[Any, tuple[tuple[str, tuple[int, int, int, int, int, bytes] | None, int], ...], _AsIsRoutes]:
    """:func:`_as_is_routes` without the record rows of the clears it found (``as_is_job`` hands those on).

    :return: per key, whether a file applied as it is holds it; each such file (its name, as it was verified, its
        rows), in epoch order; how the range rule routed the files
    :rtype: tuple[numpy.ndarray, tuple[tuple[str, tuple | None, int], ...], _AsIsRoutes]
    """
    flags, found, routes, _ = _as_is_routes(
        table,
        key,
        instants,
        columns,
        keys,
        plan,
        named,
        root,
        ranges=ranges,
        keep_newer=keep_newer,
        record=record,
        recorded=recorded,
    )
    return flags, found, routes


def _as_is_routes(
    table: str,
    key: Sequence[str],
    instants: Collection[str],
    columns: Collection[str],
    keys: Any,
    plan: tuple[Sequence[str], Any, Any, Any],
    named: Sequence[tuple[str, str]],
    root: str | None,
    *,
    ranges: Sequence[tuple[str, int | None, int | None]] = (),
    keep_newer: bool = False,
    record: RecordSpec | None = None,
    recorded: Any = None,
) -> tuple[Any, tuple[tuple[str, tuple[int, int, int, int, int, bytes] | None, int], ...], _AsIsRoutes, Any]:
    """the epochs' files a pass applies as they are, and the keys they hold: a file whose rows are whole
    (``DeltaTable.whole_rows``: in key order each key once, no delete marker, every row's write set every column) and
    every one of whose keys this pass takes with its epoch the key's last. Each such key's row after the change is the
    file's row, whatever the copy held: so it is staged by the file's name (``shared_copy.part_files_page``, the apply
    worker reads it), never by a held row read and a merge. Every other key (one a file edits, one a later epoch
    changes again, one a prefix the file clears reaches) goes through the merge (:func:`_merged_of`) as before.

    **Why** (decision of 2026-12-01, built for the catch-up 2026-12-02): "a finished table (a full, or a single-state
    delta file) loads straight into shared memory one state at a time, as is. Only real edit streams use the merge
    path." Measured at election-night size (``test_copy_start_newest_first_budget``, 2026-12-02, after the back fill
    was hashed once a part): the catch-up of 2,295 delta files took 75.7 s over 51 passes, 31.9 s of it the copy's held
    rows read for the merge and 14.1 s the merge itself, though an LSF load's file holds new runs only and a results
    load's file every column of the rows it replaces.

    **The range rule** (``keep_newer``; the design statement "the copy's fast path keeps the newer row", order 2, ruled
    2026-12-05). A file applied as it is skips every earlier epoch's rows of its keys in the pass (the merge leaves
    them out), so a copy holding the row epoch could lose a newer row an earlier commit wrote. With the rule on and
    the row epoch held, a whole file is applied as it is only when, for every one of its keys an earlier epoch of the
    pass names, that epoch's highest stamp is at or below the file's lowest; otherwise it goes to the merge, which
    compares row epochs, counted ``out_of_order``. Each epoch's range is its record's (``ranges``: ``s_min`` and
    ``s_max``); a record that says no range has it worked out from the file's own rows (:func:`_row_epoch_range`, the
    file read here anyway), and a file whose rows carry no stamp goes to the merge, counted ``unstamped``. Equal
    stamps apply, as the held compare does. The held row is not compared here: the apply worker's compare does that
    (``SharedCopyBackend.apply(keep_newer=...)``, order 1). Off, a copy holding the row epoch applies nothing as it is
    (the guard below), as before; a copy holding no epoch keeps the file order whatever the switch.

    **The record of recent deletes** (``record`` and ``recorded``; record build order step 4, 2026-12-05). With the
    rule on, a table the copy keeps a record of is handed the record's entries reaching the pass's keys, read once by
    key before this job (the read the merge is then handed too). A whole file holding a key whose floor from the
    record (:func:`_record_floors`: the newest delete or clear an earlier pass applied to it) is above that key's row
    epoch in the file, or whose row there carries no epoch, goes to the merge, counted ``recorded``: applied as it is,
    a late older upsert of a deleted key would bring the key back, as no held row is left to compare it with. And the
    stamped clears of every file the merge will not read (each key of each of its epochs applied as it is by a file)
    are handed back as the record's rows (the fourth item), so a later late file is judged against them: the merge
    records the clears of the files it reads itself. A whole file carries no delete marker (``whole_rows``), so its
    clears are all it can add to the record: ordinary clears (a prefix, or a reset at depth 0) and copy-only clears
    under which it holds no row; a clear with no stamp is never recorded, as the merge records none.

    :param table: the table
    :ptype table: str
    :param key: its key columns
    :ptype key: Sequence[str]
    :param instants: its timestamp key columns
    :ptype instants: Collection[str]
    :param columns: the copy's columns of it
    :ptype columns: Collection[str]
    :param keys: the pass's keys, key columns as text
    :ptype keys: pyarrow.Table
    :param plan: the epoch plan (:func:`epoch_plan_of`)
    :ptype plan: tuple
    :param named: each epoch naming a file, and the file
    :ptype named: Sequence[tuple[str, str]]
    :param root: the delta files' directory; None for none
    :ptype root: str | None
    :param ranges: each epoch's range of row stamps as its record or list entry says it, ``(epoch, s_min, s_max)``;
        either None (or the epoch absent) when it says none
    :ptype ranges: Sequence[tuple[str, int | None, int | None]]
    :param keep_newer: the range rule is on (set by no production caller until the follower wiring, order 3)
    :ptype keep_newer: bool
    :param record: the table's record of recent deletes; None for a table the copy keeps none of
    :ptype record: RecordSpec | None
    :param recorded: the record's entries reaching the pass's keys (``shared_copy.record_version_entries``); None or
        empty for none
    :ptype recorded: pyarrow.Table | None
    :return: per key, whether a file applied as it is holds it; each such file (its name, as it was verified, its
        rows), in epoch order; how the range rule routed the files; the record's rows of the stamped clears of the
        files the merge will not read, each record key once and not yet judged against the record (None for none)
    :rtype: tuple[numpy.ndarray, tuple[tuple[str, tuple | None, int], ...], _AsIsRoutes, pyarrow.Table | None]
    """
    order, positions, bounds, no_epoch = plan
    count = keys.num_rows
    flags = np.zeros(count, dtype=bool)
    if root is None or not count:
        return flags, (), _AsIsRoutes(), None
    ranged = keep_newer and EPOCH_COLUMN in columns
    if EPOCH_COLUMN in columns and not ranged:
        # Why (2026-12-05): a copy holding the row epoch keeps the newer row by it (the owner's ruling of 2026-12-04,
        # HeldDeltaRows), and a file applied as it is replaces the key's row whatever the copy held: a late record's
        # older row would land over the newer one, unread. Every such file goes through the merge, which compares
        # the file row with the held row it already reads by key. A copy holding no epoch keeps the file order, so
        # applying a whole file as it is stays exact there. The range rule (keep_newer) lifts this for the files it
        # proves in order, once the follower wires it with the apply's compare (fast-path order 3)
        return flags, (), _AsIsRoutes(), None
    # the record's floor of each pass key (NO_FLOOR for none): one int64 a key, from the entries read once by key
    # before this job; only with the rule on, as only then does a file of a copy holding the row epoch go as it is
    kept_record = record if ranged else None
    floors = (
        _record_floors(kept_record, keys, recorded)
        if kept_record is not None and recorded is not None and recorded.num_rows
        else None
    )
    files_of = dict(named)
    # function-local and read-only: how many epochs name each file (a commit of several records names one file: its
    # changes are applied once, by the merge)
    naming = Counter(name for _, name in named)
    # function-local and read-only: each epoch's range as its record says it, both ends or none; one an epoch
    said = {epoch: (int(low), int(high)) for epoch, low, high in ranges if low is not None and high is not None}
    # each key's last epoch in the pass (its index in order); a key no epoch orders never
    last = np.full(count, -1, dtype=np.int64)
    for at in range(len(order)):
        last[positions[int(bounds[at]) : int(bounds[at + 1])]] = at
    last[np.asarray(no_epoch, dtype=bool)] = -1
    # per key, the highest stamp an epoch before the one at hand names it with (_UNSTAMPED when one of them says no
    # range and none could be worked out; _NOT_NAMED for none): one int64 a pass key, raised an epoch at a time
    earlier = np.full(count, _NOT_NAMED, dtype=np.int64) if ranged else None
    out_of_order = worked_out = unstamped = below_record = 0
    index = HeldDeltaRows(key, keys, {}, instants=instants)
    found: list[tuple[str, tuple[int, int, int, int, int, bytes] | None, int]] = []
    # by file, the record's rows of its stamped clears (None for none) for every file read here: kept only with a
    # record, for the files the merge then never reads; a few prefixes a file, never one a key
    clears_of: dict[str, Any] = {}
    for at, epoch in enumerate(order):
        name = files_of.get(epoch)
        bracket = said.get(epoch)
        mine: Any = None
        whole = False
        delta: DeltaTable | None = None
        checked = None
        # the highest stamp this epoch names its keys with, for the later files of the pass: its record's, or its rows'
        # and clears' worked out; None for unknown
        high = None if bracket is None else bracket[1]
        if name is not None and naming[name] == 1:
            try:
                delta, checked = read_delta_table_checked(Path(root) / name, table=table)
            except FileNotFoundError, DeltaFileUnreadableError:
                # NOSILENT: the merge reads it again and answers the wait it is (decision 29), counted and logged there
                delta = None
        if delta is not None:
            if kept_record is not None:
                assert name is not None  # noqa: S101 -- a file is read only for an epoch naming one
                clears_of[name] = _clears_recorded(kept_record, delta)
            if ranged and bracket is None:
                bracket = _row_epoch_range(delta)
                worked_out += bracket is not None
                clears = _clears_high(delta)
                # unknown when a clear or a row carries no stamp, or the file stamps nothing at all
                rows_high = bracket[1] if bracket is not None else None if delta.rows.num_rows else _NOT_NAMED
                high = None if clears is None or rows_high is None else max(clears, rows_high)
                if high == _NOT_NAMED:
                    high = None
            if delta.whole_rows(columns):
                mine = index.positions_of(delta.rows.select(list(key)))
                # a key it holds that this pass does not take at it, or that a later epoch changes again: merged
                whole = not ((mine < 0).any() or not (last[mine] == at).all())
        if whole and earlier is not None:
            if bracket is None:
                # its rows carry no stamp: the careful route
                unstamped += 1
                whole = False
            elif bool((earlier[mine] > bracket[0]).any()):
                out_of_order += 1
                whole = False
            elif floors is not None and delta is not None and _below_record(delta, mine, floors):
                # Why (record build order step 4, 2026-12-05): a key an earlier pass deleted or cleared holds no row
                # for the apply to compare with, so applied as it is a late older upsert brings it back; the merge
                # seeds the same floors and turns it away
                below_record += 1
                whole = False
        if whole:
            assert delta is not None and name is not None  # noqa: S101 -- whole only for a file read above
            flags[mine] = True
            found.append((name, None if checked is None else checked.as_plain(), int(delta.rows.num_rows)))
        if earlier is not None:
            run = positions[int(bounds[at]) : int(bounds[at + 1])]
            earlier[run] = np.maximum(earlier[run], _UNSTAMPED if high is None else high)
    routes = _AsIsRoutes(out_of_order, worked_out, unstamped, below_record)
    if kept_record is None or not flags.any():
        return flags, tuple(found), routes, None
    cleared = _clears_unread_by_merge(table, kept_record, plan, named, root, flags, clears_of)
    if cleared is _UNREAD:
        # a file whose clears only this job could record cannot be read: nothing goes as it is this pass, so the
        # merge reads every file and answers the wait it is (decision 29), counted and logged there
        return np.zeros(count, dtype=bool), (), routes, None
    return flags, tuple(found), routes, cleared


#: :func:`_clears_unread_by_merge`'s answer when a file it must read for its clears is missing or unreadable
_UNREAD: Final = object()


def _below_record(delta: DeltaTable, mine: Any, floors: Any) -> bool:
    """whether a whole file holds a key whose floor from the record of recent deletes is above the key's row epoch in
    the file, or whose row there carries none while it has a floor: the merge's rule for an upsert below a seeded floor
    (``HeldDeltaRows._newer_or_unknown``), a null taken the careful way. One vectorised compare over the file's rows.

    :param delta: the file, whole, holding the ``epoch`` column
    :ptype delta: DeltaTable
    :param mine: each file row's key's position among the pass's keys
    :ptype mine: numpy.ndarray
    :param floors: each pass key's floor (:func:`_record_floors`; ``NO_FLOOR`` for none)
    :ptype floors: numpy.ndarray
    :return: whether any is
    :rtype: bool
    """
    bars = floors[mine]
    met = bars > NO_FLOOR
    if not met.any():
        return False
    epochs = pc.cast(_one_array(delta.rows.column(EPOCH_COLUMN)), pa.int64()).filter(pa.array(met))
    below = pc.fill_null(pc.less(epochs, pa.array(bars[met], pa.int64())), True)
    return bool(pc.any(below).as_py())


def _clears_recorded(spec: RecordSpec, delta: DeltaTable) -> Any:
    """a file's stamped clears as the record's rows (:func:`record_rows`), as the merge keeps them
    (``HeldDeltaRows._keep_clears``): every prefix with its stamp and whether it is a copy-only drop; a clear with no
    stamp is left out, and a file that claims no stamps adds none. None for none.

    :param spec: the record
    :ptype spec: RecordSpec
    :param delta: the file, read
    :ptype delta: DeltaTable
    :return: the record's rows, or None
    :rtype: pyarrow.Table | None
    """
    if not delta.stamped or delta.prefixes is None or not delta.prefixes.num_rows:
        return None
    prefixes = delta.prefixes.combine_chunks()
    stamps = pc.cast(_one_array(delta.prefix_epochs), pa.int64())
    copy_only = np.zeros(prefixes.num_rows, dtype=bool)
    if delta.copy_only:
        copy_only[list(delta.copy_only)] = True
    known = pc.is_valid(stamps)
    if not pc.any(known).as_py():
        return None
    return record_rows(
        spec,
        prefixes.select([*spec.key, PREFIX_WIDTH]).filter(known),
        stamps.filter(known),
        pa.array(copy_only, pa.bool_()).filter(known),
    )


def _clears_unread_by_merge(
    table: str,
    spec: RecordSpec,
    plan: tuple[Sequence[str], Any, Any, Any],
    named: Sequence[tuple[str, str]],
    root: str | None,
    flags: Any,
    clears_of: Mapping[str, Any],
) -> Any:
    """the record's rows of the stamped clears of every file of the pass the merge will not read: one each of whose
    epochs' keys a file applied as it is holds (``flags``), so the merge (:func:`_merged_of`) never applies it to a key
    and never keeps its clears. Each record key once (:func:`_newest_once`); None for none; :data:`_UNREAD` when such a
    file was not read by the as-is check (one named by several epochs, or one it could not read) and cannot be read
    now.

    Why (record build order step 4, 2026-12-05): a clear reaches keys the copy no longer holds, so the pass need not
    name any of them; a late older upsert of such a key in a later pass is turned away only by the clear's entry.

    :param table: the table
    :ptype table: str
    :param spec: the record
    :ptype spec: RecordSpec
    :param plan: the epoch plan (:func:`epoch_plan_of`)
    :ptype plan: tuple
    :param named: each epoch naming a file, and the file
    :ptype named: Sequence[tuple[str, str]]
    :param root: the delta files' directory
    :ptype root: str | None
    :param flags: per key, whether a file applied as it is holds it
    :ptype flags: numpy.ndarray
    :param clears_of: by file read in the check, its clears' record rows (None for none)
    :ptype clears_of: Mapping[str, pyarrow.Table | None]
    :return: the record's rows, None, or :data:`_UNREAD`
    :rtype: pyarrow.Table | None | object
    """
    order, positions, bounds, no_epoch = plan
    files_of = dict(named)
    merged_keys = ~np.asarray(flags, dtype=bool) & ~np.asarray(no_epoch, dtype=bool)
    # the files the merge reads: any epoch naming one holds a key it merges (a key read from L3 is never merged)
    read_by_merge = {
        files_of[epoch]
        for at, epoch in enumerate(order)
        if epoch in files_of and bool(merged_keys[positions[int(bounds[at]) : int(bounds[at + 1])]].any())
    }
    pages = []
    for name in dict.fromkeys(files_of[epoch] for epoch in order if epoch in files_of):
        if name in read_by_merge:
            continue
        if name in clears_of:
            page = clears_of[name]
        else:
            if root is None:
                return _UNREAD
            try:
                page = _clears_recorded(spec, read_delta_table(Path(root) / name, table=table))
            except FileNotFoundError, DeltaFileUnreadableError:
                # NOSILENT: answered as _UNREAD; the merge then reads it and answers the wait, counted and logged there
                return _UNREAD
        if page is not None and page.num_rows:
            pages.append(page)
    if not pages:
        return None
    return _newest_once(spec.schema, spec.key, pa.concat_tables(pages))


def as_is_job(
    table: str,
    key: tuple[str, ...],
    instants: frozenset[str],
    columns: tuple[str, ...],
    keys: bytes,
    plan: tuple[tuple[str, ...], bytes, bytes, bytes],
    named: tuple[tuple[str, str], ...],
    root: str | None,
    ranges: tuple[tuple[str, int | None, int | None], ...] = (),
    keep_newer: bool = False,
    record: _PlainRecord | None = None,
    recorded: bytes = b"",
) -> tuple[
    bytes,
    tuple[tuple[str, tuple[int, int, int, int, int, bytes] | None, int], ...],
    tuple[int, int, int, int],
    bytes,
]:
    """:func:`_as_is_routes`: the worker's job (the files read and checked here, off the volume).

    :param record: the table's record of recent deletes, plain (:meth:`RecordSpec.plain`); None keeps none
    :ptype record: _PlainRecord | None
    :param recorded: the record's entries reaching the pass's keys (``shared_copy.record_version_entries``), IPC,
        read once by key before this job and handed to the merge job too; empty for none
    :ptype recorded: bytes
    :return: the keys' flags, bool bytes; the files applied as they are; the routes (:class:`_AsIsRoutes`) as plain
        ints; the record's rows of the clears of the files the merge will not read, IPC, empty for none
    :rtype: tuple[bytes, tuple[tuple[str, tuple | None, int], ...], tuple[int, int, int, int], bytes]
    """
    _one_cpu()
    flags, found, routes, cleared = _as_is_routes(
        table,
        key,
        instants,
        columns,
        from_ipc(keys),
        epoch_plan_answer(plan),
        named,
        root,
        ranges=ranges,
        keep_newer=keep_newer,
        record=None if record is None else RecordSpec.of_plain(record),
        recorded=from_ipc(recorded) if recorded else None,
    )
    return (
        _flags(flags),
        found,
        (routes.out_of_order, routes.worked_out, routes.unstamped, routes.recorded),
        b"" if cleared is None else ipc_bytes(cleared),
    )


def as_is_answer(
    answer: tuple[
        bytes,
        tuple[tuple[str, tuple[int, int, int, int, int, bytes] | None, int], ...],
        tuple[int, int, int, int],
        bytes,
    ],
) -> tuple[Any, tuple[tuple[str, tuple[int, int, int, int, int, bytes] | None, int], ...], _AsIsRoutes, bytes]:
    """:func:`as_is_job`'s answer read back: the keys' flags as numpy, the files, the routes, and the record's rows of
    the clears the merge will not read, left as the IPC the merge job takes them as (empty for none)."""
    flags, found, routes, cleared = answer
    return _unflags(flags), found, _AsIsRoutes(*routes), cleared


def merged_job(
    table: str,
    key: tuple[str, ...],
    instants: frozenset[str],
    keys: bytes,
    held: bytes,
    plan: tuple[tuple[str, ...], bytes, bytes, bytes],
    named: tuple[tuple[str, str], ...],
    whys: tuple[tuple[str, str], ...],
    root: str | None,
    excluded: bytes = b"",
    record: _PlainRecord | None = None,
    recorded: bytes = b"",
    beside: bytes = b"",
    staging: _Staging | None = None,
    held_at: _HeldAt | None = None,
    staged_full: StagedFullParts | None = None,
    staged_states: tuple[str, tuple[str, ...]] | None = None,
) -> tuple[
    tuple[str, str, str, str] | None,
    bytes,
    bytes,
    bytes,
    tuple[tuple[str, int, tuple[str, ...]], ...],
    int,
    bytes,
    bytes,
    bytes,
    tuple[int, int, int],
]:
    """:func:`_merged_of`: the worker's job. The files are read here, off the volume, as the merge needs them; the keys
    ``excluded`` flags (:func:`as_is_job`'s) are neither merged nor answered.

    With ``staging`` (a backend whose stage can hold the store's tables, ``copy_stages.SharedCopyStages``), the pass's
    stage is cut here too, a page at a time (:func:`_staged_pages_of`), and written into the store's slot
    (:func:`merged_slot_plain`): the answer then holds no row, key or flag (its rows, positions, flags, drops and
    record rows empty), and the serving process claims the slot and stages its tables by reference. The merge's other
    outputs go into the slot with the stage (:func:`_write_staged`): the keys a copy-only drop removed as a column of
    its flags, the record's rows judged and the clears' rows unjudged as tables of their own
    (:func:`merged_drops_and_record`), so they reach the follower by reference too (owner's ruling on the fold of
    v0.96.6, 2026-12-08: the worker's route, carrying every output of the record and drops).

    With ``held_at`` too, the copy's rows of the pass's keys are read here, by key, off the version of the copy's store
    the serving process leased for the pass (:func:`_held_in_version`): ``held`` then carries only their rail schema,
    and ``staging``'s rows of the keys are empty. Why (a whole load, 2026-12-06): those rows crossed the serving
    process twice (read, then copied to IPC for this job); on a warm copy a load is mostly updates, so they are as
    many as the merged rows, and the serving process held 3.1-3.9 GiB private, 2-2.7 GiB of it in blocks of 64 MiB or
    more. What that read cost is answered (:data:`_HeldRead`), for the pass's line.

    Why (cobalt prod 2026-12-06, a whole load, ``diagnosis-serving-cold-start-memory-2026-12-06``): the answer was every
    merged row of the table as one pickled ``bytes``, read zero-copy over those bytes in the serving process, then cut
    a page of 999 keys at a time on its event loop (scopes, a filter copy, the stage). One pass staged 1.44M rows: the
    serving process rose 2.9 to 4.96 GiB for three minutes, with 19 event-loop stalls, and the stage's join at the
    apply held the loop 590 ms.

    :param table: the table
    :ptype table: str
    :param key: its key columns
    :ptype key: tuple[str, ...]
    :param instants: its timestamp key columns
    :ptype instants: frozenset[str]
    :param keys: the pass's keys, IPC
    :ptype keys: bytes
    :param held: the rows the copy holds of them, IPC; with ``held_at``, no row, their rail schema alone
    :ptype held: bytes
    :param plan: the epoch plan as :func:`epoch_plan_job` answered it
    :ptype plan: tuple[tuple[str, ...], bytes, bytes, bytes]
    :param named: each epoch naming a file, and the file
    :ptype named: tuple[tuple[str, str], ...]
    :param whys: each epoch naming none, and why
    :ptype whys: tuple[tuple[str, str], ...]
    :param root: the delta files' directory; None for none
    :ptype root: str | None
    :param excluded: per key, whether a file applied as it is holds it (:func:`as_is_job`'s flags), bool bytes; empty
        for none
    :ptype excluded: bytes
    :param record: the table's record of recent deletes, plain (:meth:`RecordSpec.plain`: a worker process is handed
        plain data alone); None keeps none
    :ptype record: _PlainRecord | None
    :param recorded: the record's entries reaching the pass's keys (``shared_copy.record_version_entries``), IPC;
        empty for none
    :ptype recorded: bytes
    :param beside: the record's rows of the clears of the files applied as they are that this merge never reads
        (``as_is_job``'s fourth item), IPC; empty for none
    :ptype beside: bytes
    :param staging: the slot (:func:`merged_slot_plain`), the keys of a page, the scope column and its prefix for a
        table whose scope is in its rows alone (else None), the copy's rows of the keys for it (key and scope columns,
        IPC; else empty), and the scopes a write in progress holds (None for none); None answers the rows
    :ptype staging: tuple | None
    :param held_at: the copy's store and the version leased for the pass, each key column's SQL type a keyed read
        compares by value, the columns of the copy's rows of the keys ``staging`` needs, and whether the change
        empties the table for a reset (:data:`_HeldAt`, :func:`holds_no_row`); None when ``held`` and ``staging``
        carry those rows
    :ptype held_at: tuple | None
    :param staged_full: with ``held_at``, the table's full staged by a reload and not yet published
        (:data:`StagedFullParts`): the held rows (and the scoped rows) are read by key off its parts instead of the
        leased version's, so the changes the table heard after its full fold onto the full (``CopyFollower.
        _held_from_full``); None reads the leased version
    :ptype staged_full: tuple | None
    :param staged_states: with ``staged_full``, a full landed state by state: the table's scope column (a key column)
        and the values whose parts ``staged_full`` holds, not yet landed. A key of those values is read off the staged
        full, every other key off the leased version (its state landed already); None reads every key off the staged
        full
    :ptype staged_states: tuple[str, tuple[str, ...]] | None
    :return: the wait or None; the rows, IPC; their positions, int64 bytes; the keys read from L3, bool bytes; the
        fallbacks; the changes applied; the keys a copy-only drop removed, bool bytes; the record's rows judged, IPC,
        empty for none; the record's rows of clears leading none of the keys merged, unjudged, IPC, empty for none
        (each empty on a wait; the rows, positions, flags, drops and record rows empty with ``staging``, written to
        the slot instead); what the read of the copy's rows by ``held_at`` cost (:data:`_HeldRead`, zeros without it)
    :rtype: tuple[tuple[str, str, str, str] | None, bytes, bytes, bytes,
        tuple[tuple[str, int, tuple[str, ...]], ...], int, bytes, bytes, bytes, tuple[int, int, int]]
    """
    _one_cpu()
    taken = from_ipc(keys)
    skipped = _unflags(excluded)
    held_rows = from_ipc(held)
    mine: Any = None
    held_read = _NO_HELD_READ
    if held_at is not None:
        scoped = staging is not None and staging[2] is not None
        held_rows, mine, held_read = _held_in_version(
            held_at, table, key, taken, skipped, held_rows.schema, scoped, staged_full, staged_states
        )
    elif staging is not None and staging[2] is not None:
        mine = from_ipc(staging[3])
    wait, rows, at, from_l3, fell_back, applied, dropped, kept, unjudged = _merged_of(
        table,
        key,
        instants,
        taken,
        held_rows,
        epoch_plan_answer(plan),
        named,
        whys,
        root,
        skipped,
        None if record is None else RecordSpec.of_plain(record),
        from_ipc(recorded) if recorded else None,
        from_ipc(beside) if beside else None,
    )
    del held_rows
    if wait is not None:
        return wait, b"", b"", b"", (), 0, b"", b"", b"", held_read
    if staging is not None:
        # the stage is cut here and written to the store: the answer holds no row, key or flag of it
        slot, page_size, scope, _mine, held_scopes = staging
        among = None if held_scopes is None else pa.array(held_scopes, pa.string())
        pages = _staged_pages_of(
            key,
            instants,
            scope,
            page_size,
            taken,
            rows,
            at,
            from_l3,
            mine if scope is not None else None,
            among,
        )
        # the drops and the record's rows go into the slot with the stage, never into the answer (owner's ruling,
        # 2026-12-08)
        _write_staged(merged_slot_of(slot), key, pages, dropped=dropped, kept=kept, unjudged=unjudged)
        return None, b"", b"", b"", fell_back, applied, b"", b"", b"", held_read
    return (
        None,
        ipc_bytes(rows),
        at.tobytes(),
        _flags(from_l3),
        fell_back,
        applied,
        _flags(dropped),
        b"" if kept is None else ipc_bytes(kept),
        b"" if unjudged is None else ipc_bytes(unjudged),
        held_read,
    )


#: what the merge worker's read of the copy's held rows cost (:func:`_held_in_version`), plain ints for the pass's line
#: (``copy_follower``'s ``stage_sources.held_read``): the parts searched; the rows probed (a binary search's rows
#: compared, a locator value compared, and every row of a part probed whole by hash); the parts probed whole, by hash,
#: for not saying they are in key order. Why: the dev replay's stage grew with the rows the copy keeps, and its line
#: could not say the held read was the cause (2026-12-11)
_HeldRead = tuple[int, int, int]

#: a merge whose held rows were handed to it, or that read none
_NO_HELD_READ: Final[_HeldRead] = (0, 0, 0)


#: a pass's merged rows the worker writes to the store (:func:`merged_job` with ``staging``) are cut into files of
#: about this many bytes, each a rows page of the stage: a piece of the slot holds a file whole
#: (``SharedArrowStore.reserve_pieces``), so no file needs the room of a whole table's pass
_MERGED_FILE_BYTES: Final = 64 << 20

#: the bytes each piece of a merged slot is reserved at: two files' worth, so a file a page past the cut fits
MERGED_PIECE_BYTES: Final = 2 * _MERGED_FILE_BYTES

#: the tables of a merged slot beside its rows files: the keys staged, the flags (a row a key of the take) and, for a
#: table whose scope is in its rows, each staged key with its rows' scopes
MERGED_KEYS: Final = "keys"
_MERGED_FLAGS: Final = "flags"
MERGED_SCOPES: Final = "scopes"
#: each rows file's name: this prefix and its place, in order
_MERGED_ROWS_PREFIX: Final = "rows-"

#: the flags' columns, per key of the take: staged; left pending for a held scope; kept for the serving process to
#: read from L3 by key and stage (the worker reads no L3)
_STAGED: Final = "staged"
_LEFT_OUT: Final = "left_out"
_BY_L3: Final = "by_l3"
#: the flags' column, per key of the take, of the keys a writer's copy-only drop removed (``HeldDeltaRows.dropped``)
_DROPPED: Final = "dropped"

#: the tables of a merged slot for a table the copy keeps a record of recent deletes of: the record's rows the merge
#: judged, and the rows of the clears leading none of the keys merged, unjudged (:func:`_merged_of`); each written only
#: when the merge built some
_MERGED_RECORD: Final = "record"
_MERGED_UNJUDGED: Final = "record_unjudged"

#: a merged slot as plain data (:func:`merged_slot_plain`)
_PlainSlot = tuple[str, str, int, int, str, bytes, int]

#: :func:`merged_job`'s ``staging``: the slot, a page's keys, the scope column and prefix of a table whose scope is in
#: its rows (else None), the copy's rows of the keys for it (IPC, else empty), the scopes a write holds (None for none)
_Staging = tuple[_PlainSlot, int, tuple[str, str] | None, bytes, tuple[str, ...] | None]

#: :func:`merged_job`'s ``staged_full``: a table's full staged by a reload and not yet published, as plain data
#: (``copy_stages.SharedCopyStages.staged_full_parts``): each staged part's name and file in the store (held by the
#: reload until it publishes), each of its locator's parts and its file (none for none), its packs index's file (None
#: for none), and the table's columns with the rule its parts were cut by recorded (``shared_copy.ruled_schema``),
#: serialized
StagedFullParts = tuple[tuple[tuple[str, str], ...], tuple[tuple[str, str], ...], str | None, bytes]

#: :func:`merged_job`'s ``held_at``: the copy's store directory, the version the serving process leased for the pass,
#: each key column a keyed read compares by value with its SQL type (``copy_reads.lookup_casts``), the columns of
#: the copy's rows of the keys ``staging`` needs for a table whose scope is in its rows (its key and scope columns),
#: and whether the change being staged empties the table for a reset (:func:`holds_no_row`)
_HeldAt = tuple[str, str, tuple[tuple[str, str], ...], tuple[str, ...], bool]


def holds_no_row(asked: int, emptied: bool) -> bool:
    """whether the copy holds no row of a merge's keys, so none is read: none was asked, or the change being staged
    empties the table for a reset (``CopyFollower._emptied_heard``, its ``_staged_emptied``). Both routes of a merge
    ask it, the serving process's read (``CopyFollower._held_arrow``) and the worker's (:func:`_held_in_version`).

    Why: a table this change empties for a reset holds no row before it, whatever the copy's current version still
    holds; its keys merge onto nothing, as L3 inserted them after the reset's marker. Merged onto the old rows, a reset
    would keep the columns and ``date_created`` of rows it removed.

    :param asked: how many keys the merge reads held rows of
    :ptype asked: int
    :param emptied: whether the change being staged empties the table for a reset
    :ptype emptied: bool
    :return: whether no held row is read
    :rtype: bool
    """
    return not asked or emptied


def _held_in_version(
    held_at: _HeldAt,
    table: str,
    key: Sequence[str],
    keys: Any,
    excluded: Any,
    schema: Any,
    scoped: bool,
    staged_full: StagedFullParts | None = None,
    staged_states: tuple[str, tuple[str, ...]] | None = None,
) -> tuple[Any, Any, _HeldRead]:
    """the copy's rows of a pass's keys, read here by key off the version the serving process leased for the pass, as
    its reads by key answer them: the rows of the keys not ``excluded``, typed as the rail answers them
    (``CopyFollower._held_arrow``), and for a table whose scope is in its rows the key and scope columns of every key's
    rows (``CopyFollower._copy_rows_of_keys``). Both are one version's, mapped once
    (:func:`~threetears.core.shared_arrow.read_version`), and read by the copy's keyed read of that mapping
    (:func:`~threetears.core.collections.keyed_parts.mapped_keyed_rows`): only the parts the keys name (their states',
    through the locator for a table keyed without its scope, a per-run scope's by its parts' run lists), each searched
    by binary search, each key column compared as a lookup in a query worker compares it. Never a scan of the copy,
    and never a row in the serving process.

    **Why by part** (dev replay 8, one pod, 2026-12-11): this read was one hash of every key column of the whole table,
    every part joined (``arrow_keys.rows_found``), so a pass's stage cost the rows the copy keeps: the same update
    shape 39 commits apart staged in 1.30 then 1.76 s at 34k rows and 1.98 then 3.21 s at 69k, identical keys, pages and
    parts, on course for 90-115 s a pass by the night's end. It was written so (2026-12-06) as the query workers' lookup
    kernel of the day; the lookup has read by part since, and this read now reads as it does. A part that does not say
    it is in key order (written before the mark, repaired as the apply next writes it) is probed whole by hash, that
    part alone, and counted (:data:`_HeldRead`'s third figure); the lookup refuses one. The rows come a part at a time,
    parts in name order: the merge places each at its key (``HeldDeltaRows.hold``) and the stage sorts the scoped rows
    by key (:func:`_staged_pages_of`), so neither reads their order.

    The serving process holds the version's lease until this job is over (or no longer awaited); this worker holds the
    version's read lock while it reads, so it is never retired under the read.

    **A staged full** (``staged_full``; owner's ruling of 2026-12-14: a table's changes heard after its full fold onto
    that full before it is shown). While the table's full is staged by a reload and not yet published, the rows are
    read the same way off the reload's staged parts instead (:func:`_staged_full_parts`): the same keyed read, the
    parts the keys name alone, each by binary search. A staged part is freshly cut in key order, so one that does not
    say so is refused (never probed whole); the change it holds is read again.

    **Landed state by state** (``staged_states``; owner's ruling of 2026-12-14, a reload lands state by state): the
    staged full holds only the states not yet landed. Each key is read where its state is: off the staged full for a
    state not landed, off the leased version for one landed already. The keys are split by their state column (an
    Arrow mask, no row in Python), and each side reads the parts its keys name alone.

    :param held_at: the store, the version, the key columns compared by value, the scoped read's columns, and whether
        the change empties the table for a reset (no held row read then; the scoped rows are read all the same)
    :ptype held_at: tuple[str, str, tuple[tuple[str, str], ...], tuple[str, ...], bool]
    :param table: the table
    :ptype table: str
    :param key: its key columns
    :ptype key: Sequence[str]
    :param keys: the pass's keys, key columns as text
    :ptype keys: pyarrow.Table
    :param excluded: per key, applied as it is (its held row not read); None for none
    :ptype excluded: numpy.ndarray | None
    :param schema: the held rows' rail schema
    :ptype schema: pyarrow.Schema
    :param scoped: whether to read the key and scope columns of every key's rows too
    :ptype scoped: bool
    :param staged_full: the table's full staged and not yet published (:data:`StagedFullParts`): read in place of the
        version; None reads the version
    :ptype staged_full: tuple | None
    :param staged_states: with ``staged_full``, its scope column and the values it holds; None: it holds every key
    :ptype staged_states: tuple[str, tuple[str, ...]] | None
    :return: the held rows, rail-typed; the scoped rows, or None; what the reads cost
    :rtype: tuple[pyarrow.Table, pyarrow.Table | None, tuple[int, int, int]]
    :raises LookupError: when the version is gone, or holds no such table in parts
    :raises arrow_keys.PartNotInKeyOrderError: for a staged part that does not say it is in key order
    """
    root, version, compared, columns, emptied = held_at
    casts = dict(compared)
    asked = keys if excluded is None else keys.filter(pa.array(~excluded))
    counts: list[KeyedCounts] = []  # function-local: each read's cost, summed for the answer
    if staged_full is not None and staged_states is not None:
        column, values = staged_states
        among = pa.array(values, pa.string())

        def staged(rows: Any) -> Any:
            return pc.fill_null(pc.is_in(pc.cast(rows.column(column), pa.string()), value_set=among), False)

        on_asked, on_keys = staged(asked), staged(keys)
        with _staged_full_parts(staged_full, table) as parts:
            held_s, mine_s = _held_of(
                parts,
                table,
                key,
                asked.filter(on_asked),
                keys.filter(on_keys),
                schema,
                scoped,
                columns,
                casts,
                False,
                counts,
            )
        with read_version(root, version) as mapped:
            held_v, mine_v = _held_of(
                mapped.parts,
                table,
                key,
                asked.filter(pc.invert(on_asked)),
                keys.filter(pc.invert(on_keys)),
                schema,
                scoped,
                columns,
                casts,
                emptied,
                counts,
                by_hash=True,
            )
        held = pa.concat_tables([held_s, held_v])
        mine = (
            None
            if mine_s is None or mine_v is None
            else pa.concat_tables([mine_s, mine_v], promote_options="permissive")
        )
    elif staged_full is not None:
        with _staged_full_parts(staged_full, table) as parts:
            # the full replaces the table: what the copy held before it, emptied for a reset or not, is never read
            held, mine = _held_of(parts, table, key, asked, keys, schema, scoped, columns, casts, False, counts)
    else:
        with read_version(root, version) as mapped:
            # a table the change empties for a reset holds no row before it (holds_no_row): the leased version's old
            # rows are never merged onto
            held, mine = _held_of(
                mapped.parts, table, key, asked, keys, schema, scoped, columns, casts, emptied, counts, by_hash=True
            )
    probed = sum(each.compared // len(key) + each.located + each.unordered_rows for each in counts)
    return held, mine, (sum(each.parts_mapped for each in counts), probed, sum(each.unordered for each in counts))


def _held_of(
    parts: Mapping[str, Any],
    table: str,
    key: Sequence[str],
    asked: Any,
    keys: Any,
    schema: Any,
    scoped: bool,
    columns: Sequence[str],
    casts: Mapping[str, str],
    emptied: bool,
    counts: list[Any],
    *,
    by_hash: bool = False,
) -> tuple[Any, Any]:
    """:func:`_held_in_version`'s two reads over one mapping of the table's parts (a version's, or a staged full's):
    the held rows of the keys ``asked``, rail-typed, and with ``scoped`` the key and scope columns of every key's rows.
    Each read's cost is added to ``counts``.

    :param parts: the mapping's tables held in parts (``MappedVersion.parts``' shape)
    :ptype parts: Mapping[str, TableParts]
    :param table: the table
    :ptype table: str
    :param key: its key columns
    :ptype key: Sequence[str]
    :param asked: the keys whose held rows are read
    :ptype asked: pyarrow.Table
    :param keys: every key of the pass (the scoped read's)
    :ptype keys: pyarrow.Table
    :param schema: the held rows' rail schema
    :ptype schema: pyarrow.Schema
    :param scoped: whether to read the scoped rows too
    :ptype scoped: bool
    :param columns: the scoped read's columns
    :ptype columns: Sequence[str]
    :param casts: each key column compared by value with its SQL type
    :ptype casts: Mapping[str, str]
    :param emptied: no held row is read (:func:`holds_no_row`)
    :ptype emptied: bool
    :param counts: each read's cost, appended to (the caller's function-local list)
    :ptype counts: list[KeyedCounts]
    :param by_hash: a part that does not say it is in key order is probed whole by hash, counted; False refuses it
    :ptype by_hash: bool
    :return: the held rows; the scoped rows, or None
    :rtype: tuple[pyarrow.Table, pyarrow.Table | None]
    """
    held = schema.empty_table()
    if not holds_no_row(asked.num_rows, emptied):
        found = mapped_keyed_rows(
            parts, table, key, asked, columns=schema.names, casts=casts, by_hash_unordered=by_hash
        )
        counts.append(found.counts)
        held = rail_typed(found.rows, dict(zip(schema.names, schema.types, strict=True)), schema)
    mine = None
    if scoped:
        read = mapped_keyed_rows(parts, table, key, keys, columns=list(columns), casts=casts, by_hash_unordered=by_hash)
        counts.append(read.counts)
        mine = read.rows
    return held, mine


def staged_prefix_rows_job(
    staged: StagedFullParts,
    table: str,
    columns: tuple[str, ...],
    keys: bytes,
    out: tuple[str, ...],
    casts: tuple[tuple[str, str], ...] = (),
) -> bytes:
    """the ``out`` columns of a staged full's rows under some key prefixes (``columns``, a leading part of the key, as
    text): what a clear the table heard after its full reaches of the states not yet landed
    (``CopyFollower._folded_rows_of_keys``). ``staged`` holds only the parts of the prefixes' states
    (``SharedCopyStages.staged_full_parts``' ``values``), mapped; each prefix's group is found in the parts that can
    hold it by binary search at both ends of its run (``keyed_parts.mapped_keyed_prefix_rows``), so the read costs the
    prefixes' groups, never a part's every row. A worker's job: plain data in, IPC out.

    **Each prefix compared as the copy's own read compares it** (``casts``, ``copy_reads.lookup_casts``): a column
    held typed (an integer) compares the asked text cast to its type; a NUMERIC, a UUID or an instant held as text
    compares the asked text in the spelling the copy stores (``arrow_keys._compared``), never the held column
    respelled. So a clear's keys of a state not yet landed and of one landed (read off the copy,
    ``CopyQueries.lookup`` with the same casts) find the same rows for the same text. Why (2026-12-14): the first
    form of this job cast each part's prefix columns to text and joined them with the asked text, which reads every
    row of the part and misses an instant asked in the rail's spelling (``...T08:00:00Z``) against the copy's stored
    one (``...T08:00:00.000000+00:00``).

    :param staged: the staged parts (:data:`StagedFullParts`), of the prefixes' states alone
    :ptype staged: tuple
    :param table: the table
    :ptype table: str
    :param columns: the prefix's key columns, in key order
    :ptype columns: tuple[str, ...]
    :param keys: the prefixes, ``columns`` as text, IPC
    :ptype keys: bytes
    :param out: the columns answered
    :ptype out: tuple[str, ...]
    :param casts: each key column compared by value with its SQL type, ``(column, type)`` pairs
        (``copy_reads.lookup_casts``)
    :ptype casts: tuple[tuple[str, str], ...]
    :return: the rows, IPC
    :rtype: bytes
    """
    _one_cpu()
    asked = from_ipc(keys).select(list(columns))
    with _staged_full_parts(staged, table) as mapped:
        found = mapped_keyed_prefix_rows(mapped, table, asked, columns=list(out), casts=dict(casts))
        # written while the parts are mapped: the rows are slices of their files
        return ipc_bytes(found.rows)


@contextmanager
def _staged_full_parts(staged: StagedFullParts, table: str) -> Iterator[Mapping[str, Any]]:
    """a staged full's parts of ``table`` mapped as a version's mapping holds a table's (``MappedVersion.parts``):
    the table's parts with their run lists and its columns recording its rule, its locator and its packs index, so
    :func:`~threetears.core.collections.keyed_parts.mapped_keyed_rows` reads it as it reads a version. Each file is
    mapped read-only, no row copied; the maps are let go on exit (a row read is a copy of its own,
    ``keyed_parts.rows_taken``). The reload holds the files until it publishes; this worker reads them before.

    :param staged: the staged full (:data:`StagedFullParts`)
    :ptype staged: tuple
    :param table: the table
    :ptype table: str
    :return: the mapping, by table name
    :rtype: Iterator[Mapping[str, TableParts]]
    """
    parts, located, packed, columns = staged
    maps: list[Any] = []  # function-local: every file mapped here, let go on exit

    def mapped(path: str) -> Any:
        source = pa.memory_map(path, "r")
        maps.append(source)
        return pa_ipc.open_file(source).read_all()

    try:
        rows = {name: mapped(path) for name, path in parts}
        runs = {name: found for name, held in rows.items() if (found := run_list_of(held.schema.metadata)) is not None}
        held: dict[str, Any] = {
            table: TableParts(tuple(sorted(rows)), rows, runs, pa_ipc.read_schema(pa.py_buffer(columns)))
        }
        if located:
            # a part a scope value, as a version holds its locator: the keyed read searches the parts its values name
            held[f"{LOCATED_PREFIX}{table}"] = TableParts(
                tuple(sorted(name for name, _ in located)), {name: mapped(path) for name, path in located}, {}
            )
        if packed is not None:
            held[f"{PACKED_PREFIX}{table}"] = TableParts((WHOLE_PART,), {WHOLE_PART: mapped(packed)}, {})
        yield held
    finally:
        for source in maps:
            source.close()


def merged_slot_plain(slot: PiecedSlot) -> _PlainSlot:
    """a merged slot as plain data, what crosses to the copy's worker (``process_workers`` hands nothing else).

    :param slot: the slot (``SharedArrowStore.reserve_pieces``)
    :ptype slot: PiecedSlot
    :return: its fields
    :rtype: tuple[str, str, int, int, str, bytes, int]
    """
    return slot.plain()


def merged_slot_of(plain: _PlainSlot) -> PiecedSlot:
    """:func:`merged_slot_plain`'s slot again, in the worker.

    :param plain: its fields
    :ptype plain: tuple[str, str, int, int, str, bytes, int]
    :return: the slot
    :rtype: PiecedSlot
    """
    return PiecedSlot.of_plain(plain)


@dataclass(frozen=True, slots=True)
class _StagedPages:
    """a pass's stage of one table, cut a page at a time from its merge (:func:`_staged_pages_of`).

    :ivar keys: each page's keys staged, in order (key columns as text)
    :ivar rows: each page's rows staged, in order
    :ivar scopes: for a table whose scope is in its rows, each page's keys with their rows' scopes; empty otherwise
    :ivar staged: per key of the take, whether it was staged
    :ivar left_out: per key of the take, whether it was left pending for a held scope
    :ivar by_l3: per key of the take, whether it is left to the serving process to read from L3 and stage
    """

    keys: tuple[Any, ...]
    rows: tuple[Any, ...]
    scopes: tuple[Any, ...]
    staged: Any
    left_out: Any
    by_l3: Any


def _staged_pages_of(
    key: Sequence[str],
    instants: Collection[str],
    scope: tuple[str, str] | None,
    page_size: int,
    keys: Any,
    merged: Any,
    at: Any,
    from_l3: Any,
    mine: Any,
    held_scopes: Any,
) -> _StagedPages:
    """a pass's stage of one table that opts in to delta files, cut from its merge a page of keys at a time as the
    serving process's page loop cuts it (``CopyFollower._stage_keyed``): for a table whose scope is in its rows, a key
    whose held row (:func:`held_scopes_of`) or new row (:func:`page_scopes_of`) is of a scope a write holds is left
    out; every other key staged, its merged rows with it. A key read from L3 instead is left to the serving process
    (``by_l3``), which reads it by key and stages it as before.

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param instants: its timestamp key columns
    :ptype instants: Collection[str]
    :param scope: the scope column and its prefix, for a table whose scope is in its rows alone; None otherwise
    :ptype scope: tuple[str, str] | None
    :param page_size: the keys of a page
    :ptype page_size: int
    :param keys: the pass's keys, key columns as text
    :ptype keys: pyarrow.Table
    :param merged: the merge's rows, in key position order (:func:`_merged_of`)
    :ptype merged: pyarrow.Table
    :param at: each row's key's position, ascending
    :ptype at: numpy.ndarray
    :param from_l3: per key, whether it is read from L3 instead
    :ptype from_l3: numpy.ndarray
    :param mine: with ``scope``, the copy's rows of the keys (key and scope columns as the copy holds them); None
        otherwise
    :ptype mine: pyarrow.Table | None
    :param held_scopes: the scopes a write in progress holds; None for none
    :ptype held_scopes: pyarrow.Array | None
    :return: the stage
    :rtype: _StagedPages
    """
    count = keys.num_rows
    staged = np.zeros(count, dtype=bool)
    left_out = np.zeros(count, dtype=bool)
    by_l3 = np.zeros(count, dtype=bool)
    # function-local: the pages staged, in order (slices and filters of the take and the merge, never a row object)
    key_pages: list[Any] = []
    row_pages: list[Any] = []
    scope_pages: list[Any] = []
    held_at: Any = None
    if scope is not None:
        # the copy's rows of each page, as the serving process read them a page at a time: its rows of the pass's keys
        # in key position order, a page's rows one run of them
        found_at = HeldDeltaRows(key, keys, {}, instants=instants).positions_of(mine.select(list(key)))
        order = np.argsort(found_at, kind="stable")
        mine, held_at = mine.take(pa.array(order)), found_at[order]
    for start in range(0, count, page_size):
        page = keys.slice(start, page_size)
        positions = np.arange(start, start + page.num_rows, dtype=np.int64)
        keep: Any = None
        mine_page: Any = None
        if scope is not None:
            low, high = (int(edge) for edge in np.searchsorted(held_at, [start, start + page.num_rows]))
            mine_page, keep = held_scopes_of(key, instants, scope, page, mine.slice(low, high - low), held_scopes)
        chunk = page if keep is None else page.filter(pa.array(keep))
        chunk_positions = positions if keep is None else positions[keep]
        if keep is not None:
            left_out[positions[~keep]] = True
        if not chunk.num_rows:
            continue
        low, high = (int(edge) for edge in np.searchsorted(at, [start, start + page.num_rows]))
        rows = merged.slice(low, high - low)
        page_l3 = from_l3[start : start + page.num_rows]
        if keep is not None:
            rows = rows.filter(pa.array(keep[at[low:high] - start]))
            page_l3 = page_l3[keep]
        if page_l3.any():
            by_l3[chunk_positions[page_l3]] = True
            chunk, chunk_positions = chunk.filter(pa.array(~page_l3)), chunk_positions[~page_l3]
        if scope is not None:
            found = rows.select([*key, scope[0]])
            scopes, stays, rows_stay = page_scopes_of(key, instants, scope, chunk, found, mine_page, held_scopes)
            scope_pages.append(scopes)
            if stays is not None:
                left_out[chunk_positions[~stays]] = True
                chunk_positions = chunk_positions[stays]
                chunk, rows = chunk.filter(pa.array(stays)), rows.filter(pa.array(rows_stay))
        if not chunk.num_rows:
            continue
        key_pages.append(chunk)
        row_pages.append(rows)
        staged[chunk_positions] = True
    return _StagedPages(
        keys=tuple(key_pages),
        rows=tuple(row_pages),
        scopes=tuple(scope_pages),
        staged=staged,
        left_out=left_out,
        by_l3=by_l3,
    )


def _write_staged(
    slot: PiecedSlot,
    key: Sequence[str],
    pages: _StagedPages,
    *,
    dropped: Any = None,
    kept: Any = None,
    unjudged: Any = None,
) -> None:
    """a pass's stage written into its slot, a step a file so the slot grows a piece at a time: its rows in files of
    about :data:`_MERGED_FILE_BYTES` (none when no row is staged), then its keys, its flags (with the keys a copy-only
    drop removed) and its scopes (each written, empty or not), and the record's rows judged and unjudged (each written
    only when there are some).

    :param slot: the slot
    :ptype slot: PiecedSlot
    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param pages: the stage
    :ptype pages: _StagedPages
    :param dropped: per key of the take, whether a copy-only drop removed it; None for none
    :ptype dropped: numpy.ndarray | None
    :param kept: the record's rows the merge judged; None for none
    :ptype kept: pyarrow.Table | None
    :param unjudged: the record's rows of clears leading none of the keys merged; None for none
    :ptype unjudged: pyarrow.Table | None
    :return: nothing
    :rtype: None
    """
    key_schema = pa.schema([(column, pa.string()) for column in key])
    scope_schema = pa.schema([*key_schema, (_SCOPE, pa.string())])
    drops = np.zeros(len(pages.staged), dtype=bool) if dropped is None else np.asarray(dropped, dtype=bool)
    flags = pa.table({_STAGED: pages.staged, _LEFT_OUT: pages.left_out, _BY_L3: pages.by_l3, _DROPPED: drops})
    # function-local: the record's tables the merge built, by name
    record = {
        name: table
        for name, table in ((_MERGED_RECORD, kept), (_MERGED_UNJUDGED, unjudged))
        if table is not None and table.num_rows
    }
    with slot.writing() as step:
        # function-local: the pages of the file being cut
        held: list[Any] = []
        size = 0
        files = 0
        for rows in pages.rows:
            if not rows.num_rows:
                continue
            held.append(rows)
            size += rows.nbytes
            if size >= _MERGED_FILE_BYTES:
                step({f"{_MERGED_ROWS_PREFIX}{files:05d}": pa.concat_tables(held)})
                held, size, files = [], 0, files + 1
        if held:
            step({f"{_MERGED_ROWS_PREFIX}{files:05d}": pa.concat_tables(held)})
        step(
            {
                MERGED_KEYS: joined(pages.keys, key_schema),
                _MERGED_FLAGS: flags,
                MERGED_SCOPES: joined(pages.scopes, scope_schema),
                **record,
            }
        )


def merged_rows_files(tables: Mapping[str, Any]) -> list[Any]:
    """a claimed merged slot's rows files, in order (:func:`_write_staged`).

    :param tables: the slot's tables
    :ptype tables: Mapping[str, pyarrow.Table]
    :return: the rows files' tables
    :rtype: list[pyarrow.Table]
    """
    return [tables[name] for name in sorted(tables) if name.startswith(_MERGED_ROWS_PREFIX)]


def merged_flags(tables: Mapping[str, Any]) -> tuple[Any, Any, Any]:
    """a claimed merged slot's flags as numpy, per key of the take: staged, left pending for a held scope, left to the
    serving process to read from L3. A copy (Arrow's booleans are bits): a byte a key.

    :param tables: the slot's tables
    :ptype tables: Mapping[str, pyarrow.Table]
    :return: the flags
    :rtype: tuple[numpy.ndarray, numpy.ndarray, numpy.ndarray]
    """
    flags = tables[_MERGED_FLAGS]
    staged, left_out, by_l3 = (
        np.asarray(flags.column(name).to_numpy(zero_copy_only=False), dtype=bool)
        for name in (_STAGED, _LEFT_OUT, _BY_L3)
    )
    return staged, left_out, by_l3


def merged_drops_and_record(tables: Mapping[str, Any]) -> tuple[Any, Any, Any]:
    """a claimed merged slot's other outputs of the merge (:func:`_write_staged`): per key of the take whether a
    copy-only drop removed it, as numpy (a copy, a byte a key); the record's rows judged and unjudged, each a table
    mapped from the store (staged by reference), or None for none.

    :param tables: the slot's tables
    :ptype tables: Mapping[str, pyarrow.Table]
    :return: the drops, the record's rows judged, the record's rows unjudged
    :rtype: tuple[numpy.ndarray, pyarrow.Table | None, pyarrow.Table | None]
    """
    dropped = np.asarray(tables[_MERGED_FLAGS].column(_DROPPED).to_numpy(zero_copy_only=False), dtype=bool)
    return dropped, tables.get(_MERGED_RECORD), tables.get(_MERGED_UNJUDGED)


def merged_answer(
    answer: tuple[
        tuple[str, str, str, str] | None,
        bytes,
        bytes,
        bytes,
        tuple[tuple[str, int, tuple[str, ...]], ...],
        int,
        bytes,
        bytes,
        bytes,
        _HeldRead,
    ],
) -> tuple[
    tuple[str, str, str, str] | None, Any, Any, Any, tuple[tuple[str, int, tuple[str, ...]], ...], int, Any, Any, Any
]:
    """:func:`merged_job`'s answer read back, for a merge handed its held rows (no ``held_at``): what a held read
    cost is all zeros then, and left out.

    :param answer: the answer
    :ptype answer: tuple
    :return: as :func:`_merged_of`
    :rtype: tuple
    """
    wait, rows, at, from_l3, fell_back, applied, dropped, recorded, unjudged, _held_read = answer
    if wait is not None:
        return wait, None, None, None, (), 0, None, None, None
    return (
        None,
        from_ipc(rows),
        _positions(at),
        _bools(from_l3),
        fell_back,
        applied,
        _bools(dropped),
        from_ipc(recorded) if recorded else None,
        from_ipc(unjudged) if unjudged else None,
    )


def stage_cut(
    key: Sequence[str],
    keys: Any,
    pairs: Any,
    staged: Any,
    left_out: Any,
    fresh_pairs: Any = None,
) -> tuple[Any, Any, Any]:
    """a pass's take cut by which keys were staged and which left out: filters, each a copy of the rows kept (memory,
    no judgment a value), each table whole (its chunks combined). Of the staged pairs, only those the stage lacked are
    kept (:func:`taken_of`'s flags): the stage's bookkeeping grows by the change, never again by what it holds.

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param keys: the take's keys, key columns as text
    :ptype keys: pyarrow.Table
    :param pairs: the take's keys at their epochs (key columns, ``__epoch``, ``__at``)
    :ptype pairs: pyarrow.Table
    :param staged: per key of the take, whether it was staged
    :ptype staged: numpy.ndarray
    :param left_out: per key of the take, whether it was left pending for a held scope a row of it is of
    :ptype left_out: numpy.ndarray
    :param fresh_pairs: per pair, whether the stage lacked it; None for every one
    :ptype fresh_pairs: numpy.ndarray | None
    :return: the staged keys at their epochs the stage lacked, the keys at their epochs left pending (None for none),
        the staged keys
    :rtype: tuple[pyarrow.Table, pyarrow.Table | None, pyarrow.Table]
    """
    heard = [*key, _EPOCH]
    at = np.asarray(pairs.column(_AT).to_numpy(), dtype=np.int64)
    new_pairs = staged[at] if fresh_pairs is None else staged[at] & fresh_pairs
    kept_pairs = pairs.filter(pa.array(new_pairs)).select(heard).combine_chunks()
    late = pairs.filter(pa.array(left_out[at])).select(heard).combine_chunks() if left_out.any() else None
    return kept_pairs, late if late is not None and late.num_rows else None, keys.filter(pa.array(staged))


def _staged_scopes_of(prefix: str | None, column: Any) -> tuple[Any, tuple[str | None, ...]]:
    """the scopes of a stage's keys: for a table whose key names its scope, each key's from its scope column
    (``prefix`` and the value's text) and their distinct ones; for one whose scope is in its rows, the distinct ones of
    the scopes already read with its rows.

    :param prefix: the scope's prefix, when ``column`` is the keys' scope key column; None when it is the scopes
    :ptype prefix: str | None
    :param column: the keys' scope key column, or their scopes
    :ptype column: pyarrow.Array | pyarrow.ChunkedArray
    :return: each key's scope (None when ``column`` is the scopes already), and the distinct scopes
    :rtype: tuple[pyarrow.Array | None, tuple[str | None, ...]]
    """
    scopes = column if prefix is None else _scope_texts(prefix, column)
    return (None if prefix is None else scopes), (_distinct_scopes(scopes) if len(scopes) else ())


def staged_scopes_job(prefix: str | None, column: bytes) -> tuple[bytes, tuple[str | None, ...]]:
    """:func:`_staged_scopes_of`: the worker's job.

    :param prefix: the scope's prefix, or None
    :ptype prefix: str | None
    :param column: the column (a table of that one column), IPC
    :ptype column: bytes
    :return: each key's scope (a table of one column ``__scope``), IPC, empty when ``prefix`` is None; the distinct
        scopes
    :rtype: tuple[bytes, tuple[str | None, ...]]
    """
    _one_cpu()
    scopes, distinct = _staged_scopes_of(prefix, from_ipc(column).column(0))
    return (b"" if scopes is None else ipc_bytes(pa.table({_SCOPE: scopes}))), distinct


def staged_of(
    key: Sequence[str],
    scope_at: tuple[str, int] | None,
    row_scoped: bool,
    keys: Any,
    pairs: Any,
    staged: Any,
    left_out: Any,
    row_scopes: Any,
    fresh_pairs: Any = None,
    fresh_keys: Any = None,
) -> tuple[Any, Any, tuple[str | None, ...], Any, int]:
    """one table's keyed stage of a pass, cut from its take by which keys were staged and which left out
    (:func:`stage_cut`), with each staged key's scope (:func:`_staged_scopes_of`).

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param scope_at: the scope's prefix and the key column naming it, when the key names it; None otherwise
    :ptype scope_at: tuple[str, int] | None
    :param row_scoped: whether the table's scope is in its rows only (``row_scopes`` holds each staged key's)
    :ptype row_scoped: bool
    :param keys: the take's keys, key columns as text
    :ptype keys: pyarrow.Table
    :param pairs: the take's keys at their epochs (key columns, ``__epoch``, ``__at``)
    :ptype pairs: pyarrow.Table
    :param staged: per key of the take, whether it was staged
    :ptype staged: numpy.ndarray
    :param left_out: per key of the take, whether it was left pending for a held scope a row of it is of
    :ptype left_out: numpy.ndarray
    :param row_scopes: for a table whose scope is in its rows, the staged keys with their rows' scopes (key columns,
        ``__scope``), joined, those the stage holds already left out; None otherwise
    :ptype row_scopes: pyarrow.Table | None
    :param fresh_pairs: per pair, whether the stage lacked it; None for every one
    :ptype fresh_pairs: numpy.ndarray | None
    :param fresh_keys: per key, whether the stage lacked it; None for every one
    :ptype fresh_keys: numpy.ndarray | None
    :return: the staged keys at their epochs the stage lacked, the staged keys with their scopes the stage lacked, the
        distinct scopes of every key staged, the keys at their epochs left pending (None for none), and how many keys
        they are
    :rtype: tuple[pyarrow.Table, pyarrow.Table, tuple[str | None, ...], pyarrow.Table | None, int]
    """
    key = list(key)
    kept_pairs, late, kept = stage_cut(key, keys, pairs, staged, left_out, fresh_pairs)
    if scope_at is not None:
        column, scope_set = _staged_scopes_of(scope_at[0], kept.column(key[scope_at[1]]))
        scopes = kept.append_column(_SCOPE, column)
    elif row_scoped:
        scopes = row_scopes
        _, scope_set = _staged_scopes_of(None, scopes.column(_SCOPE))
    else:
        scopes = kept.append_column(_SCOPE, pa.nulls(kept.num_rows, pa.string()))
        scope_set = (None,) if kept.num_rows else ()
    if fresh_keys is not None and not row_scoped:
        # a key the stage holds already holds its scope there (its key, or none, names it): its row is staged again,
        # never its scope
        scopes = scopes.filter(pa.array(fresh_keys[staged]))
    return kept_pairs, scopes.select([*key, _SCOPE]).combine_chunks(), scope_set, late, int(left_out.sum())


def leaving_keys_of(key: Sequence[str], scopes: Any, pairs: Any, hit: Any) -> tuple[Any, bool]:
    """the keys of a keyed stage with a row of a scope in ``hit`` (the stamp moved under it), and whether that is every
    key staged.

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param scopes: the stage's keys with their scopes, joined
    :ptype scopes: pyarrow.Table
    :param pairs: the stage's keys (key columns): every key staged; None to take ``scopes``' leaving keys as every one
    :ptype pairs: pyarrow.Table | None
    :param hit: the scopes left out
    :ptype hit: pyarrow.Array
    :return: the keys leaving (key columns as text) and whether they are every key staged
    :rtype: tuple[pyarrow.Table, bool]
    """
    key = list(key)
    leaving = distinct_keys(scopes.filter(pa.array(_flags_in(scopes.column(_SCOPE), hit))), key)
    staged = distinct_keys(pairs, key) if pairs is not None else leaving
    return leaving, leaving.num_rows >= staged.num_rows


def leaving_keys_job(key: tuple[str, ...], scopes: bytes, pairs: bytes, hit: tuple[str, ...]) -> tuple[bytes, bool]:
    """:func:`leaving_keys_of`: the worker's job.

    :param key: the table's key columns
    :ptype key: tuple[str, ...]
    :param scopes: the stage's keys with their scopes, IPC
    :ptype scopes: bytes
    :param pairs: the stage's keys, IPC; empty for none
    :ptype pairs: bytes
    :param hit: the scopes left out
    :ptype hit: tuple[str, ...]
    :return: the keys leaving, IPC, and whether they are every key staged
    :rtype: tuple[bytes, bool]
    """
    _one_cpu()
    leaving, every = leaving_keys_of(key, from_ipc(scopes), _table_or_none(pairs), pa.array(hit, pa.string()))
    return ipc_bytes(leaving), every


def without_keys_of(
    key: Sequence[str], heard: Any, scopes: Any, keys: Any
) -> tuple[Any, Any, Any, tuple[str | None, ...], Any, tuple[str | None, ...]]:
    """a keyed stage's bookkeeping less ``keys``, and the bookkeeping of ``keys`` themselves.

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param heard: the stage's keys at their epochs, joined (key columns as text, ``__epoch``)
    :ptype heard: pyarrow.Table
    :param scopes: the stage's keys with their scopes, joined; None for none
    :ptype scopes: pyarrow.Table | None
    :param keys: the keys taken out (key columns as text)
    :ptype keys: pyarrow.Table
    :return: the keys taken out at the epochs they were staged from, the keys kept at theirs, the keys kept with
        their scopes (None when ``scopes`` is), the distinct scopes kept, the keys taken out with their scopes (None
        when ``scopes`` is) and the distinct scopes of those
    :rtype: tuple[pyarrow.Table, pyarrow.Table, pyarrow.Table | None, tuple[str | None, ...], pyarrow.Table | None,
        tuple[str | None, ...]]
    """
    key = list(key)
    texts = joined_key_texts(keys, key)
    out = pa.array(_flags_in(joined_key_texts(heard, key), texts))
    if scopes is None:
        return heard.filter(out), heard.filter(pc.invert(out)), None, (), None, ()
    leaving = pa.array(_flags_in(joined_key_texts(scopes, key), texts))
    kept = scopes.filter(pc.invert(leaving))
    gone = scopes.filter(leaving)
    return (
        heard.filter(out),
        heard.filter(pc.invert(out)),
        kept,
        _distinct_scopes(kept.column(_SCOPE)),
        gone,
        _distinct_scopes(gone.column(_SCOPE)),
    )


def without_keys_job(
    key: tuple[str, ...], heard: bytes, scopes: bytes, keys: bytes
) -> tuple[bytes, bytes, bytes, tuple[str | None, ...], bytes, tuple[str | None, ...]]:
    """:func:`without_keys_of`: the worker's job.

    :param key: the table's key columns
    :ptype key: tuple[str, ...]
    :param heard: the stage's keys at their epochs, IPC
    :ptype heard: bytes
    :param scopes: the stage's keys with their scopes, IPC; empty for none
    :ptype scopes: bytes
    :param keys: the keys taken out, IPC
    :ptype keys: bytes
    :return: the keys going back, the pairs kept and the scopes kept (empty for none), IPC; the distinct scopes kept;
        the keys going back with their scopes (empty for none), IPC; their distinct scopes
    :rtype: tuple[bytes, bytes, bytes, tuple[str | None, ...], bytes, tuple[str | None, ...]]
    """
    _one_cpu()
    back, kept, kept_scopes, scope_set, back_scopes, back_set = without_keys_of(
        key, from_ipc(heard), _table_or_none(scopes), from_ipc(keys)
    )
    return ipc_bytes(back), ipc_bytes(kept), _ipc_or_empty(kept_scopes), scope_set, _ipc_or_empty(back_scopes), back_set


def without_keys_answer(
    answer: tuple[bytes, bytes, bytes, tuple[str | None, ...], bytes, tuple[str | None, ...]],
) -> tuple[Any, Any, Any, tuple[str | None, ...], Any, tuple[str | None, ...]]:
    """:func:`without_keys_job`'s answer read back.

    :param answer: the answer
    :ptype answer: tuple[bytes, bytes, bytes, tuple[str | None, ...], bytes, tuple[str | None, ...]]
    :return: as :func:`without_keys_of`
    :rtype: tuple[pyarrow.Table, pyarrow.Table, pyarrow.Table | None, tuple[str | None, ...], pyarrow.Table | None,
        tuple[str | None, ...]]
    """
    back, kept, scopes, scope_set, back_scopes, back_set = answer
    return from_ipc(back), from_ipc(kept), _table_or_none(scopes), scope_set, _table_or_none(back_scopes), back_set


def newest_by_scope_of(key: Sequence[str], pairs: Any, scopes: Any, unknown: str) -> tuple[tuple[str | None, str], ...]:
    """each scope's newest epoch among the staged keys of it (decision 32's held version): ``unknown`` when one of them
    was heard with no epoch that orders it (none, or one of another incarnation than the rest). Keys matched by their
    codes (:func:`~threetears.core.arrow_keys.key_codes`, never an Acero join).

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param pairs: the staged keys at their epochs, joined (key columns as text, ``__epoch``)
    :ptype pairs: pyarrow.Table
    :param scopes: the staged keys with their scopes, joined (key columns as text, ``__scope``)
    :ptype scopes: pyarrow.Table
    :param unknown: what a scope's version is when no epoch orders it
    :ptype unknown: str
    :return: each scope and its version, one a scope (a state), never one a key
    :rtype: tuple[tuple[str | None, str], ...]
    """
    key = list(key)
    heard = distinct_keys(pairs, [*key, _EPOCH])
    of = distinct_keys(scopes, [*key, _SCOPE])
    if not heard.num_rows or not of.num_rows:
        return ()
    heard_codes, of_codes = key_codes([heard.select(key), of.select(key)], key)
    # each (scope, epoch) of a key: the key's epochs, once for each of its scopes
    order = np.argsort(heard_codes, kind="stable")
    sorted_codes = heard_codes[order]
    low = np.searchsorted(sorted_codes, of_codes, side="left")
    counts = np.searchsorted(sorted_codes, of_codes, side="right") - low
    total = int(counts.sum())
    if not total:
        return ()
    scope_rows = np.repeat(np.arange(of.num_rows), counts)
    # each scope row's run of its key's epochs: its start, then one on, a row at a time
    starts = np.repeat(low, counts)
    within = np.arange(total) - np.repeat(np.cumsum(counts) - counts, counts)
    heard_rows = order[starts + within]
    # a table of no scope names its one state None: a sentinel no scope is, while the scopes are coded
    named = pc.fill_null(of.column(_SCOPE).combine_chunks(), _NO_SCOPE)
    coded = pc.dictionary_encode(named)
    scope_of = np.asarray(coded.indices.to_numpy(zero_copy_only=False), dtype=np.int64)[scope_rows]
    epochs = heard.column(_EPOCH).combine_chunks()
    distinct = pc.unique(pc.drop_null(epochs))
    parsed = [split_generation_token(name) for name in distinct.to_pylist()]  # one a distinct epoch, never a key
    incarnations = {inc: n for n, inc in enumerate(sorted({p[0] for p in parsed if p is not None}))}
    inc_of = np.array([incarnations[p[0]] if p is not None else -1 for p in parsed] + [-1], dtype=np.int64)
    count_of = np.array([p[1] if p is not None else -1 for p in parsed] + [-1], dtype=np.int64)
    code = np.asarray(pc.fill_null(pc.index_in(epochs, value_set=distinct), -1).to_numpy(), dtype=np.int64)
    row_inc, row_count = inc_of[code[heard_rows]], count_of[code[heard_rows]]
    states = len(coded.dictionary)
    low_inc = np.full(states, np.iinfo(np.int64).max, dtype=np.int64)
    high_inc = np.full(states, -1, dtype=np.int64)
    newest = np.full(states, -1, dtype=np.int64)
    np.minimum.at(low_inc, scope_of, row_inc)
    np.maximum.at(high_inc, scope_of, row_inc)
    np.maximum.at(newest, scope_of, row_count)
    names = sorted(incarnations, key=incarnations.__getitem__)
    versions: list[tuple[str | None, str]] = []
    for at, scope in enumerate(coded.dictionary.to_pylist()):  # one a scope (a state), never one a key
        ordered = low_inc[at] >= 0 and low_inc[at] == high_inc[at]
        versions.append(
            (
                None if scope == _NO_SCOPE else scope,
                f"{names[int(high_inc[at])]}:{int(newest[at])}" if ordered else unknown,
            )
        )
    return tuple(versions)


def newest_by_scope_job(
    key: tuple[str, ...], pairs: bytes, scopes: bytes, unknown: str
) -> tuple[tuple[str | None, str], ...]:
    """:func:`newest_by_scope_of`: the worker's job.

    :param key: the table's key columns
    :ptype key: tuple[str, ...]
    :param pairs: the staged keys at their epochs, IPC
    :ptype pairs: bytes
    :param scopes: the staged keys with their scopes, IPC
    :ptype scopes: bytes
    :param unknown: what a scope's version is when no epoch orders it
    :ptype unknown: str
    :return: each scope and its version
    :rtype: tuple[tuple[str | None, str], ...]
    """
    _one_cpu()
    return newest_by_scope_of(key, from_ipc(pairs), from_ipc(scopes), unknown)


def held_by_full(epoch: str | None, floor: tuple[str, int] | None, incarnation: str | None) -> bool:
    """whether a full reloaded at ``floor`` already holds the change of ``epoch``.

    :param epoch: the epoch a change was heard at; None when it was heard with none (never judged held)
    :ptype epoch: str | None
    :param floor: the full's version of the table, split; None when it is not a generation token
    :ptype floor: tuple[str, int] | None
    :param incarnation: after a lost log, the incarnation the copy reads now: an epoch of the lost one is held too;
        None otherwise
    :ptype incarnation: str | None
    :return: whether it is held
    :rtype: bool
    """
    of = split_generation_token(epoch) if epoch is not None else None
    if of is None or floor is None:
        return False
    if of[0] != floor[0]:
        return incarnation is not None and of[0] != incarnation
    return of[1] <= floor[1]


def past_floor_of(key: Sequence[str], heard: Any, floor: str, incarnation: str | None) -> Any:
    """the keys heard of a table while it waited, at the epochs the full it reloaded from does not hold, each key at
    each epoch once; a key heard with no epoch is kept.

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param heard: the keys heard at their epochs, joined
    :ptype heard: pyarrow.Table
    :param floor: the full's version of the table (its oldest)
    :ptype floor: str
    :param incarnation: after a lost log, the incarnation the copy reads now; None otherwise
    :ptype incarnation: str | None
    :return: the keys at the epochs it does not hold
    :rtype: pyarrow.Table
    """
    rows = distinct_keys(heard, [*key, _EPOCH])
    epochs = pc.unique(pc.drop_null(rows.column(_EPOCH)))
    split = split_generation_token(floor)
    # one judgment a distinct epoch (a commit), never one a key
    held = [epoch for epoch in epochs.to_pylist() if held_by_full(epoch, split, incarnation)]
    if not held:
        return rows
    return rows.filter(pc.invert(pa.array(_flags_in(rows.column(_EPOCH), pa.array(held, pa.string())))))


def past_floor_job(key: tuple[str, ...], heard: bytes, floor: str, incarnation: str | None) -> bytes:
    """:func:`past_floor_of`: the worker's job.

    :param key: the table's key columns
    :ptype key: tuple[str, ...]
    :param heard: the keys heard at their epochs, IPC
    :ptype heard: bytes
    :param floor: the full's version of the table
    :ptype floor: str
    :param incarnation: after a lost log, the incarnation the copy reads now; None otherwise
    :ptype incarnation: str | None
    :return: the keys kept, IPC
    :rtype: bytes
    """
    _one_cpu()
    return ipc_bytes(past_floor_of(key, from_ipc(heard), floor, incarnation))


def _past_states_of(
    key: Sequence[str],
    scope: tuple[str, str],
    heard: Any,
    versions: Sequence[tuple[str | None, str]],
    incarnation: str | None,
) -> Any:
    """the keys heard of a table while it waited, each key at each epoch once, less those of a reloaded state at an
    epoch its part holds; a key of every other state is kept, as is one heard with no epoch.

    :param key: the table's key columns (naming its state column)
    :ptype key: Sequence[str]
    :param scope: the state column and its scopes' prefix
    :ptype scope: tuple[str, str]
    :param heard: the keys heard at their epochs, joined
    :ptype heard: pyarrow.Table
    :param versions: each reloaded state's scope and its part's version
    :ptype versions: Sequence[tuple[str | None, str]]
    :param incarnation: after a lost log, the incarnation the copy reads now; None otherwise
    :ptype incarnation: str | None
    :return: the keys kept
    :rtype: pyarrow.Table
    """
    column, prefix = scope
    rows = distinct_keys(heard, [*key, _EPOCH])
    if not rows.num_rows:
        return rows
    drop = np.zeros(rows.num_rows, dtype=bool)
    for state, version in versions:  # one a reloaded state, never one a key
        if state is None:
            continue
        of_state = np.asarray(
            pc.fill_null(pc.equal(rows.column(column), state[len(prefix) :]), False).to_numpy(zero_copy_only=False),
            dtype=bool,
        )
        if not of_state.any():
            continue
        split = split_generation_token(version)
        epochs = pc.unique(pc.drop_null(rows.filter(pa.array(of_state)).column(_EPOCH)))
        # one judgment a distinct epoch of the state (a commit), never one a key
        held = [epoch for epoch in epochs.to_pylist() if held_by_full(epoch, split, incarnation)]
        if held:
            drop |= of_state & _flags_in(rows.column(_EPOCH), pa.array(held, pa.string()))
    return rows.filter(pa.array(~drop)) if drop.any() else rows


def past_states_job(
    key: tuple[str, ...],
    scope: tuple[str, str],
    heard: bytes,
    versions: tuple[tuple[str | None, str], ...],
    incarnation: str | None,
) -> bytes:
    """:func:`_past_states_of`: the worker's job.

    :param key: the table's key columns
    :ptype key: tuple[str, ...]
    :param scope: the state column and its scopes' prefix
    :ptype scope: tuple[str, str]
    :param heard: the keys heard at their epochs, IPC
    :ptype heard: bytes
    :param versions: each reloaded state's scope and version
    :ptype versions: tuple[tuple[str | None, str], ...]
    :param incarnation: after a lost log, the incarnation the copy reads now; None otherwise
    :ptype incarnation: str | None
    :return: the keys kept, IPC
    :rtype: bytes
    """
    _one_cpu()
    return ipc_bytes(_past_states_of(key, scope, from_ipc(heard), versions, incarnation))


def _left_in_file(
    table: str,
    key: Sequence[str],
    instants: Collection[str],
    root: str,
    file: str,
    epoch: str,
    batch: Any,
    leave: Collection[str],
    scope: tuple[str, str | None, str] | None,
    only: Collection[str] | None = None,
    file_scopes: Callable[[], Any] | None = None,
) -> tuple[Any, tuple[str, ...], int]:
    """one file's keys read for a pass, less those of a state the pass leaves in the file (a write in progress holds
    it, a load's wait holds it, or an older change of it is not read yet): those stay held by the file's name, never as
    keys (decision 58, its 2026-12-07 amendment). A key whose state is not known (its row left the state out) is
    taken, as before: its row's state is judged as it is read. With ``only``, every state but those is left instead
    (a finished load's file taken under a write for the states it finished, :func:`_held_files_of`).

    :param table: the table
    :ptype table: str
    :param key: its key columns
    :ptype key: Sequence[str]
    :param instants: its timestamp key columns
    :ptype instants: Collection[str]
    :param root: the delta files' directory
    :ptype root: str
    :param file: the file, under ``root``
    :ptype file: str
    :param epoch: its epoch
    :ptype epoch: str
    :param batch: its keys heard at ``epoch``
    :ptype batch: pyarrow.Table
    :param leave: the states left in the file, as scopes
    :ptype leave: Collection[str]
    :param scope: the state column, the key column naming it (None: only the row names it) and the scopes' prefix
    :ptype scope: tuple[str, str | None, str] | None
    :param only: the states taken, every other left; None to leave ``leave``
    :ptype only: Collection[str] | None
    :param file_scopes: for a key that does not name its state, the file's keys with each one's state as read once
        for every record of its commit (:func:`_file_key_scopes`, None when unreadable); None to read them here
    :ptype file_scopes: Callable[[], pyarrow.Table | None] | None
    :return: the keys taken, the states left (one a state, never one a key) and how many keys were left
    :rtype: tuple[pyarrow.Table, tuple[str, ...], int]
    """
    if (not leave and only is None) or scope is None or not batch.num_rows:
        return batch, (), 0
    column, at, prefix = scope
    if at is not None:
        scopes = _scope_texts(prefix, batch.column(at))
    elif file_scopes is not None:
        scopes = _scopes_of_rows(key, instants, column, prefix, file_scopes(), batch)
    else:
        scopes = heard_row_scopes_of(table, key, instants, (column, prefix), batch, ((epoch, file),), root)
    if only is not None:
        # a key of no known state is taken, as above: its row's state is judged as the pass reads it
        left = pc.fill_null(pc.invert(pc.is_in(scopes, value_set=pa.array(sorted(only), pa.string()))), False)
    else:
        left = pc.fill_null(pc.is_in(scopes, value_set=pa.array(sorted(leave), pa.string())), False)
    count = pc.sum(left).as_py() or 0
    if not count:
        return batch, (), 0
    named = tuple(sorted(str(one) for one in pc.unique(scopes.filter(left)).to_pylist()))  # one a state, never a key
    return batch.filter(pc.invert(left)), named, int(count)


def _held_files_of(
    table: str,
    key: Sequence[str],
    instants: Collection[str],
    root: str,
    files: Sequence[tuple[str, str, Collection[str], Collection[str] | None]],
    scope: tuple[str, str] | None,
    versions: Sequence[tuple[str | None, str]] | None,
    incarnation: str | None,
    states: tuple[str, str | None, str] | None = None,
    listed: Sequence[bytes | None] = (),
    shared: Sequence[int] = (),
) -> tuple[Any, int, str | None, tuple[tuple[tuple[str, ...], int], ...]]:
    """the keys of some delta files a copy holds by name (decision 58 of ``docs/design-pod-delta-files.md``, every
    change heard of a table on delta files since its 2026-12-07 amendment), as the batch heard: each file's keys read
    off the volume (validated, its key columns only), at its epoch, in the order given (epoch order), stopping at the
    first file that cannot be had, so no later change is heard ahead of it. Each file's keys of a state it is given to
    leave are left in it (:func:`_left_in_file`): the copy keeps holding them by the file's name. With ``versions``, the
    keys of a reloaded state at an epoch its part holds are dropped (:func:`_past_states_of`), as held keys were.

    A file given states to take alone (its fourth item, not None) is a finished load's, taken under a write in progress
    for the states that load finished (``CopyFollower._take_held_files``): only those states' keys are taken, and only
    from a file its write saved (:attr:`~threetears.core.collections.delta_files.DeltaKeys.origin` ``"write"``). A
    file rewritten from L3 (``"l3"``: its rows are L3's now, which may hold the running write's half-written rows) or
    of an older writer (None: not known) leaves every state, and every later file of this read leaves those states too,
    so no change of a state is taken ahead of an older one of it. Why (design "the copy applies finished loads under a
    write", 2.2): only a file the write itself saved is fixed at its commit.

    A file of a table of no scope given no states to take alone (its fourth item empty, order B5 of the same design: a
    finished change taken to the table's committed bound) is taken whole when its write saved it; otherwise it, and
    every later file of this read, is left whole in its file: its keys are not taken (each file's left count is all of
    its keys, naming no state), so the table keeps it held by name until no write is in progress.

    :param table: the table whose files they must be
    :ptype table: str
    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param instants: its timestamp key columns
    :ptype instants: Collection[str]
    :param root: the delta files' directory
    :ptype root: str
    :param files: each file, under ``root``, its epoch, the states to leave in it, and the states to take alone (None:
        every state not left), oldest first
    :ptype files: Sequence[tuple[str, str, Collection[str], Collection[str] | None]]
    :param scope: the state column and its scopes' prefix, when the keys are judged by state; else None
    :ptype scope: tuple[str, str] | None
    :param versions: each reloaded state's version, when judged by state; else None
    :ptype versions: Sequence[tuple[str | None, str]] | None
    :param incarnation: after a lost log, the incarnation the copy reads now; None otherwise
    :ptype incarnation: str | None
    :param states: the state column, the key column naming it (None: only the row names it) and the scopes' prefix,
        when a file has states to leave; else None
    :ptype states: tuple[str, str | None, str] | None
    :param listed: by position with ``files``, the keys its epoch's record names (IPC, :func:`~threetears.core
        .collections.delta_files.text_key_batch`'s shape), or None for a record that lists none; a file past its end
        is judged by nothing
    :ptype listed: Sequence[bytes | None]
    :param shared: by position with ``files``, how its record hears its file (:data:`HEAR_WHOLE`, :data:`HEAR_OWN`,
        :data:`HEAR_NONE`): one of several records of a split commit of rows hears only its own listed keys, at its
        epoch (:func:`_own_keys`); a split change's prefix run before its last hears nothing, the last the whole file
        once (the write's epoch); any other record, and one past its end, the whole file
    :ptype shared: Sequence[int]
    :return: the keys heard, how many files were read (a prefix of ``files``), why the next could not be
        (``file_missing``, ``file_unreadable``, ``key_not_in_file``) or None when every one was, and each file read's
        states left in it and their keys (one entry a file)
    :rtype: tuple[pyarrow.Table, int, str | None, tuple[tuple[tuple[str, ...], int], ...]]
    """
    batches: list[Any] = []  # function-local: one batch a file
    left: list[tuple[tuple[str, ...], int]] = []  # function-local: one a file
    spoiled: set[str] = set()  # function-local: the states a rewritten file stopped, one a state
    stopped = False  # a table of no scope taken alone: a file not its write's stops every later one
    why: str | None = None
    # function-local: the last file read, kept for the next record of its commit (a commit past one record names its
    # file in each, the writer's changed_row_runs, and its records are adjacent): read once a commit, one file's keys
    # held at a time, never every file's of the read
    last: tuple[str, DeltaKeys, _FileScopes] | None = None
    for at, (file, epoch, leave, only) in enumerate(files):
        hear = shared[at] if at < len(shared) else HEAR_WHOLE
        if hear == HEAR_NONE:
            # a prefix run before its change's last: the last hears the file, once, at the write's epoch
            batches.append(heard_schema(key).empty_table())
            left.append(((), 0))
            continue
        if last is not None and last[0] == file:
            reach, file_scopes = last[1], last[2]
        else:
            last = None
            try:
                reach = read_delta_file_keys(Path(root) / file, table=table)
            except FileNotFoundError:
                why = "file_missing"  # NOSILENT: returned; the copy waits for the writer to recreate it (decision 29)
                break
            except DeltaFileUnreadableError:
                why = (
                    "file_unreadable"  # NOSILENT: returned; the copy waits for the writer to recreate it (decision 29)
                )
                break
            file_scopes = _FileScopes(table, key, root, file, states[0] if states is not None else None)
            last = (file, reach, file_scopes)
        record = listed[at] if at < len(listed) else None
        if record is not None and _short_of_record(key, instants, reach, from_ipc(record)):
            # the keys come from the file now, not from the record: a file that lost a key its record names would
            # otherwise be applied without it and the copy would differ from L3 for good. It waits and asks the writer,
            # which recreates the file from the record (decision 29); nothing is read from L3 here
            why = "key_not_in_file"  # NOSILENT: returned; the copy waits for the writer to recreate it (decision 29)
            break
        keys = heard_of(key, instants, reach.keys, epoch)
        if record is not None and hear == HEAR_OWN:
            keys = _own_keys(key, instants, keys, from_ipc(record))
        taken: Collection[str] | None = None
        if only is not None and not only:
            stopped = stopped or reach.origin != "write"
            if stopped:
                batches.append(keys.slice(0, 0))
                left.append(((), keys.num_rows))
                continue
        elif only is not None:
            if reach.origin != "write":
                spoiled.update(only)
            taken = frozenset(only) - spoiled
        batch, named, count = _left_in_file(
            table, key, instants, root, file, epoch, keys, leave, states, taken, file_scopes
        )
        batches.append(batch)
        left.append((named, count))
    heard = joined(batches, heard_schema(key))
    if scope is not None and versions is not None and heard.num_rows:
        heard = _past_states_of(key, scope, heard, versions, incarnation)
    return heard, len(batches), why, tuple(left)


#: how a record hears its delta file (:func:`_held_files_of`'s ``shared``): every key of it
HEAR_WHOLE: Final = 0
#: only the keys the record lists (one of several records of a split commit of rows, :func:`_own_keys`)
HEAR_OWN: Final = 1
#: nothing: a prefix run of a split whole-table change before its last, which hears the file once
HEAR_NONE: Final = 2


class _FileScopes:
    """a delta file's keys with each one's state (its last row of the key there), read off the volume once for every
    record of its commit that asks (:func:`_left_in_file`), never once a record; None once read when the file cannot be
    read (its keys' states are then not known, and they are taken, as :func:`heard_row_scopes_of` does). Function-local
    to one read of :func:`_held_files_of`.
    """

    __slots__ = ("_column", "_file", "_key", "_read", "_root", "_rows", "_table")

    def __init__(self, table: str, key: Sequence[str], root: str, file: str, column: str | None) -> None:
        self._table, self._key, self._root, self._file, self._column = table, key, root, file, column
        self._read = False
        self._rows: Any = None

    def __call__(self) -> Any:
        """the file's keys with their states, read on the first call.

        :return: the rows (key columns and the state column), each key once; None when the file cannot be read
        :rtype: pyarrow.Table | None
        """
        if not self._read:
            self._read = True
            if self._column is not None:
                try:
                    rows = read_delta_file_key_scopes(
                        Path(self._root) / self._file, table=self._table, column=self._column
                    )
                except FileNotFoundError, DeltaFileUnreadableError:
                    # NOSILENT: its keys' states are not known, so they are taken; the pass's own read of the file
                    # waits for it, counted and logged at WARNING (copy_follower._merge_from_files)
                    rows = None
                self._rows = None if rows is None else rows.take(pa.array(last_rows(rows, self._key)))
        return self._rows


def _scopes_of_rows(
    key: Sequence[str], instants: Collection[str], column: str, prefix: str, rows: Any, heard: Any
) -> Any:
    """each key heard's scope from its file's keys with their states (:class:`_FileScopes`): ``prefix`` and the
    state, null where not known (the file unreadable, a key it lacks, a row that left the state out). Arrow and numpy,
    never a Python object a key: the same lookup as :func:`heard_row_scopes_of`'s, of a file read once.

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param instants: its timestamp key columns
    :ptype instants: Collection[str]
    :param column: the state column
    :ptype column: str
    :param prefix: the scope's prefix
    :ptype prefix: str
    :param rows: the file's keys with their states, each key once; None when not known
    :ptype rows: pyarrow.Table | None
    :param heard: the keys heard, key columns as text
    :ptype heard: pyarrow.Table
    :return: each key heard's scope, in order
    :rtype: pyarrow.Array
    """
    if rows is None or not heard.num_rows:
        return pa.nulls(heard.num_rows, pa.string())
    file_codes, heard_codes = key_codes([key_text_table(rows, key, instants), heard], key)
    places = pc.index_in(pa.array(heard_codes), value_set=pa.array(file_codes))
    values = rows.column(column).combine_chunks().take(places)
    return pc.if_else(pc.is_valid(values), _scope_texts(prefix, values), pa.scalar(None, pa.string()))


def _own_keys(key: Sequence[str], instants: Collection[str], heard: Any, record: Any) -> Any:
    """of a file's keys heard at one record's epoch, those the record itself lists: what a record of a commit of several
    records, each naming the commit's one file, changed at its epoch. Matched in Arrow by each key's text, never a key
    made Python.

    Why (2026-12-18): every record of such a commit heard every key of the file at its own epoch, so a commit of
    100,000 keys in ~25 records of the writer's bound was staged ~25 times over (250,000 rows a pass of 100,000 keys,
    then 750,000 and 1,500,000), its stage carried past ``KEPT_STAGE_ROWS`` and the table waited for a full it never
    needed. Each key is heard once, at the epoch of the record that names it (``copy_follower``'s "a key is applied
    from it once").

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param instants: its timestamp key columns
    :ptype instants: Collection[str]
    :param heard: the file's keys heard at the record's epoch (:func:`heard_of`)
    :ptype heard: pyarrow.Table
    :param record: the record's keys, by position (``k0``, ``k1``, ...), as text
    :ptype record: pyarrow.Table
    :return: those of ``heard`` the record lists
    :rtype: pyarrow.Table
    """
    named = heard_of(key, instants, record, None)
    mine = pc.fill_null(pc.is_in(joined_key_texts(heard, key), value_set=joined_key_texts(named, key)), False)
    return heard.filter(mine)


def _short_of_record(key: Sequence[str], instants: Collection[str], reach: Any, record: Any) -> bool:
    """whether a delta file lacks a key its epoch's record names (no change of it, no prefix clearing it), judged by
    the rule the writer answers a request by (:func:`~threetears.core.collections.delta_files.keys_lacking`).

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param instants: its timestamp key columns
    :ptype instants: Collection[str]
    :param reach: what the file reaches
    :ptype reach: DeltaKeys
    :param record: the record's keys, by position (``k0``, ``k1``, ...), as text
    :ptype record: pyarrow.Table
    :return: whether it lacks one
    :rtype: bool
    """
    named = heard_of(key, instants, record, None)
    held = heard_of(key, instants, reach.keys, None)
    return keys_lacking(named, held, reach.prefixes, key, instants) > 0


def held_files_job(
    table: str,
    key: tuple[str, ...],
    instants: frozenset[str],
    root: str,
    files: tuple[tuple[str, str, tuple[str, ...], tuple[str, ...] | None], ...],
    scope: tuple[str, str] | None,
    versions: tuple[tuple[str | None, str], ...] | None,
    incarnation: str | None,
    states: tuple[str, str | None, str] | None = None,
    listed: tuple[bytes | None, ...] = (),
    shared: tuple[int, ...] = (),
) -> tuple[bytes, int, str | None, tuple[tuple[tuple[str, ...], int], ...]]:
    """:func:`_held_files_of`: the worker's job, the keys handed back as IPC.

    :param table: the table
    :ptype table: str
    :param key: the table's key columns
    :ptype key: tuple[str, ...]
    :param instants: its timestamp key columns
    :ptype instants: frozenset[str]
    :param root: the delta files' directory
    :ptype root: str
    :param files: each file, its epoch, the states to leave in it, and the states to take alone (None: every state not
        left; :func:`_held_files_of`), oldest first
    :ptype files: tuple[tuple[str, str, tuple[str, ...], tuple[str, ...] | None], ...]
    :param scope: the state column and its prefix when judged by state; else None
    :ptype scope: tuple[str, str] | None
    :param versions: each reloaded state's version when judged by state; else None
    :ptype versions: tuple[tuple[str | None, str], ...] | None
    :param incarnation: after a lost log, the incarnation read now; None otherwise
    :ptype incarnation: str | None
    :param states: the state column, the key column naming it (None: the row's) and the prefix; None when none is left
    :ptype states: tuple[str, str | None, str] | None
    :param listed: by position with ``files``, the keys its record names (IPC) or None (:func:`_held_files_of`)
    :ptype listed: tuple[bytes | None, ...]
    :param shared: by position with ``files``, how its record hears its file (:data:`HEAR_WHOLE`, :data:`HEAR_OWN`,
        :data:`HEAR_NONE`, :func:`_held_files_of`)
    :ptype shared: tuple[int, ...]
    :return: the keys heard (IPC), the files read, why the next could not be, and each file's states left and keys
    :rtype: tuple[bytes, int, str | None, tuple[tuple[tuple[str, ...], int], ...]]
    """
    _one_cpu()
    heard, read, why, left = _held_files_of(
        table, key, instants, root, files, scope, versions, incarnation, states, listed, shared
    )
    return ipc_bytes(heard), read, why, left


def _held_file_states_of(
    table: str, root: str, files: Sequence[str], column: str, prefix: str
) -> tuple[tuple[str, ...] | None, ...]:
    """the states each of some delta files a copy holds by name holds rows of, for a table keyed without its state:
    each file's state column alone read off the volume
    (:func:`~threetears.core.collections.delta_files.read_delta_file_states`), its distinct values made scopes. One
    set of states a file, never a key: what the copy keeps of the change (``copy_follower.CopyFollower
    ._take_held_files``). None for a file not known that way: missing or unreadable (the pass's own read of it waits
    for it, decision 29), or a row that left its state out.

    :param table: the table whose files they must be
    :ptype table: str
    :param root: the delta files' directory
    :ptype root: str
    :param files: the files, under ``root``
    :ptype files: Sequence[str]
    :param column: the state column
    :ptype column: str
    :param prefix: the scopes' prefix
    :ptype prefix: str
    :return: each file's states as scopes, sorted, or None, in the order given
    :rtype: tuple[tuple[str, ...] | None, ...]
    """
    found: list[tuple[str, ...] | None] = []  # function-local: one a file
    for file in files:
        try:
            values = read_delta_file_states(Path(root) / file, table=table, column=column)
        except FileNotFoundError, DeltaFileUnreadableError:
            # NOSILENT: returned as not known; the pass takes the change as before, and its read waits for the file
            found.append(None)
            continue
        if values.null_count:
            # a row that left its state out: a state not known
            found.append(None)
            continue
        found.append(tuple(str(scope) for scope in _distinct_scopes(_scope_texts(prefix, values))))
    return tuple(found)


def held_file_states_job(
    table: str, root: str, files: tuple[str, ...], column: str, prefix: str
) -> tuple[tuple[str, ...] | None, ...]:
    """:func:`_held_file_states_of`: the worker's job. The files are read here, off the volume.

    :param table: the table
    :ptype table: str
    :param root: the delta files' directory
    :ptype root: str
    :param files: the files, under ``root``
    :ptype files: tuple[str, ...]
    :param column: the state column
    :ptype column: str
    :param prefix: the scopes' prefix
    :ptype prefix: str
    :return: each file's states, or None
    :rtype: tuple[tuple[str, ...] | None, ...]
    """
    _one_cpu()
    return _held_file_states_of(table, root, files, column, prefix)


def scopes_by_epoch(heard: Any, named: Sequence[tuple[str, str]]) -> Any:
    """each key heard's scope, for keys whose every epoch's change holds rows of one state alone: that state, looked up
    by the key's epoch; null for a key of any other epoch. Arrow throughout, one value an epoch given, never a Python
    object a key, so a thread runs it with the interpreter lock mostly released.

    Why: a pass that takes a state past its bound alone stages it a slice at a time, by its keys' states
    (``copy_follower.CopyFollower._deferred_scopes``); found here from what the copy already knows of each change, its
    files are not read a second time for them.

    :param heard: the keys heard (``__epoch``)
    :ptype heard: pyarrow.Table
    :param named: each epoch and the one state its change holds rows of
    :ptype named: Sequence[tuple[str, str]]
    :return: each key's scope, in the order heard
    :rtype: pyarrow.Array
    """
    epochs = pa.array([epoch for epoch, _ in named], pa.string())
    scopes = pa.array([scope for _, scope in named], pa.string())
    return scopes.take(pc.index_in(heard.column(_EPOCH).combine_chunks(), value_set=epochs))


def heard_scopes_of(prefix: str, column: Any) -> tuple[str, ...]:
    """the distinct scopes the keys heard of a table name in their key (its state column's values), sorted.

    :param prefix: the scope's prefix
    :ptype prefix: str
    :param column: the keys' state column, as text
    :ptype column: pyarrow.Array | pyarrow.ChunkedArray
    :return: the scopes, one a state, never one a key
    :rtype: tuple[str, ...]
    """
    if not len(column):
        return ()
    return tuple(str(scope) for scope in _distinct_scopes(_scope_texts(prefix, column)))


def heard_scope_counts(columns: Sequence[tuple[str, Any]]) -> tuple[tuple[str, int], ...]:
    """how many keys heard each scope names, over several tables' keys: one count a scope (a state), never one a key.
    Arrow throughout (``value_counts``), so a thread runs it with the interpreter lock released.

    :param columns: each a scope's prefix and a batch's state column, as text
    :ptype columns: Sequence[tuple[str, pyarrow.Array | pyarrow.ChunkedArray]]
    :return: each scope and its keys, sorted by scope
    :rtype: tuple[tuple[str, int], ...]
    """
    counted: Counter[str] = Counter()  # function-local: one entry a scope
    for prefix, column in columns:
        if not len(column):
            continue
        found = pc.value_counts(_scope_texts(prefix, column))
        for scope, count in zip(
            found.field("values").to_pylist(), found.field("counts").to_pylist(), strict=True
        ):  # one a distinct scope, never one a key
            if scope is not None:
                counted[str(scope)] += int(count)
    return tuple(sorted(counted.items()))


def heard_split(
    prefix: str, column: str, batches: Sequence[Any], deferred: Collection[str], cut: str | None = None, room: int = 0
) -> tuple[tuple[Any, ...], tuple[Any, ...], int]:
    """a table's batches heard split by scope: those of no ``deferred`` scope, and those of one, each batch kept as it
    is (a reference, nothing copied) when its keys are all of one side, and cut in two only when they are not. Arrow
    throughout, so a thread runs it with the interpreter lock mostly released.

    Why (0.96.2, ``test_copy_start_budget``): a pass past :data:`~threetears.core.collections.copy_follower.PASS_STAGE_KEYS`
    takes a state or two of a start's backlog, and took every key heard to the worker to leave the others pending
    there: 6.7M keys at the first pass, all but 131,370 sent back, pass after pass. Stage time grew 0.4 s a million keys
    left (1.0 s at the last pass, 4.2 s at the first) and was 111 s of the 130 s start. Split here, a pass takes only its
    own states' keys.

    ``cut`` is a scope larger than the pass's room alone, taken in slices: its first ``room`` keys heard (in the order
    heard, oldest first) are taken, the rest held back like a deferred scope's. Why (start on 0.96.3, 2026-12-02): taken
    whole, one state's 740k keys were one pass against a bound of 250,000, and the copy worker reached 1.19-1.76 GB
    against its 1 GiB limit. The owner's rule: segments by size, not by state.

    :param prefix: the scope's prefix (``state:``)
    :ptype prefix: str
    :param column: the key column naming the scope
    :ptype column: str
    :param batches: the batches heard (key columns as text, ``__epoch``)
    :ptype batches: Sequence[pyarrow.Table]
    :param deferred: the scopes held back
    :ptype deferred: Collection[str]
    :param cut: the scope taken in a slice; None for none
    :ptype cut: str | None
    :param room: how many of ``cut``'s keys heard to take
    :ptype room: int
    :return: the batches to take, those held back, each in the order heard, and how many of ``cut``'s keys were taken
    :rtype: tuple[tuple[pyarrow.Table, ...], tuple[pyarrow.Table, ...], int]
    """
    take, keep, _, took = _split_by_scopes(
        ((batch, _scope_texts(prefix, batch.column(column))) for batch in batches if batch.num_rows),
        deferred,
        cut,
        room,
    )
    return take, keep, took


def heard_split_rows(
    batches: Sequence[Any], scopes: Any, deferred: Collection[str], cut: str | None = None, room: int = 0
) -> tuple[tuple[Any, ...], tuple[Any, ...], tuple[tuple[Any, Any], ...], int]:
    """:func:`heard_split` for a table whose key does not name its state: each key heard's scope given beside the
    batches (:func:`heard_row_scopes_of`), one a key heard in the order heard; a key whose scope is not known (null) is
    always taken, never held back nor counted in ``cut``'s slice.

    :param batches: the batches heard (key columns as text, ``__epoch``)
    :ptype batches: Sequence[pyarrow.Table]
    :param scopes: each key heard's scope, across the batches in order; null where not known
    :ptype scopes: pyarrow.Array | pyarrow.ChunkedArray
    :param deferred: the scopes held back
    :ptype deferred: Collection[str]
    :param cut: the scope taken in a slice; None for none
    :ptype cut: str | None
    :param room: how many of ``cut``'s keys heard to take
    :ptype room: int
    :return: as :func:`heard_split`, and with the batches held back each one and its keys' scopes (cut with it), so
        they go back heard carrying them
    :rtype: tuple[tuple[pyarrow.Table, ...], tuple[pyarrow.Table, ...], tuple[tuple[pyarrow.Table, pyarrow.Array],
        ...], int]
    """
    offsets = np.cumsum([0, *(batch.num_rows for batch in batches)])
    return _split_by_scopes(
        (
            (batch, scopes.slice(int(start), batch.num_rows))
            for batch, start in zip(batches, offsets[:-1], strict=True)
            if batch.num_rows
        ),
        deferred,
        cut,
        room,
    )


def _split_by_scopes(
    pairs: Iterable[tuple[Any, Any]], deferred: Collection[str], cut: str | None, room: int
) -> tuple[tuple[Any, ...], tuple[Any, ...], tuple[tuple[Any, Any], ...], int]:
    """batches heard split by their keys' scopes (:func:`heard_split`): each batch beside its keys' scopes, one batch's
    scopes made at a time; each batch held back is also answered beside its own keys' scopes.

    :param pairs: each batch heard (not empty) and its keys' scopes, a null where not known
    :ptype pairs: Iterable[tuple[pyarrow.Table, pyarrow.Array | pyarrow.ChunkedArray]]
    :param deferred: the scopes held back
    :ptype deferred: Collection[str]
    :param cut: the scope taken in a slice; None for none
    :ptype cut: str | None
    :param room: how many of ``cut``'s keys heard to take
    :ptype room: int
    :return: the batches taken, those held back, those held back each with its keys' scopes, and how many of
        ``cut``'s keys were taken
    :rtype: tuple[tuple[pyarrow.Table, ...], tuple[pyarrow.Table, ...], tuple[tuple[pyarrow.Table, pyarrow.Array],
        ...], int]
    """
    held_back = pa.array(sorted(deferred), pa.string())
    sliced = pa.array([cut] if cut is not None else [], pa.string())
    left = room
    took = 0
    take: list[Any] = []  # function-local: references to the batches
    keep: list[Any] = []  # function-local: references to the batches
    kept_scopes: list[tuple[Any, Any]] = []  # function-local: one a batch held back
    for batch, scopes in pairs:
        # a key whose scope is not known (null) is neither held back nor of the cut
        mask = pc.fill_null(pc.is_in(scopes, value_set=held_back), False)
        if cut is not None:
            of_cut = pc.fill_null(pc.is_in(scopes, value_set=sliced), False)
            # the cut scope's keys past the room left are held back: a running count of its keys in this batch
            counted = pc.cumulative_sum(pc.cast(of_cut, pa.int64()))
            past = pc.and_(of_cut, pc.greater(counted, left))
            here = int(pc.sum(of_cut).as_py() or 0)
            took += min(here, left)
            left = max(left - here, 0)
            mask = pc.or_(mask, past)
        kept = int(pc.sum(mask).as_py() or 0)
        if kept == 0:
            take.append(batch)
        elif kept == batch.num_rows:
            keep.append(batch)
            kept_scopes.append((batch, scopes))
        else:
            take.append(batch.filter(pc.invert(mask)))
            keep.append(batch.filter(mask))
            kept_scopes.append((keep[-1], scopes.filter(mask)))
    return tuple(take), tuple(keep), tuple(kept_scopes), took


def heard_scopes_job(prefix: str, column: bytes) -> tuple[str, ...]:
    """:func:`heard_scopes_of`: the worker's job.

    :param prefix: the scope's prefix
    :ptype prefix: str
    :param column: the keys' state column (a table of that one column), IPC
    :ptype column: bytes
    :return: the scopes
    :rtype: tuple[str, ...]
    """
    _one_cpu()
    return heard_scopes_of(prefix, from_ipc(column).column(0))


# -- a copy's record of recent deletes and clears (2026-12-05) ----------------------------------------
#
# Its rows are built here, in the worker a merge runs in (merged_job), from the deletes and clears the merge applied;
# shared_copy declares the record tables and imports these, so the worker imports nothing of the copy's backend.

#: a record table's own columns. Their prefix is the one ``arrow_keys`` reserves for 3tears' own columns beside a
#: table's (``PREFIX_WIDTH``), so a table with a key column named ``bucket``, ``depth`` or ``stamp`` cannot clash: the
#: entry's wall minute (``epoch_wall_ms(stamp) // 60000``, int64), how many of the key's leading columns it names (0
#: for a reset, the key's width for a delete), its epoch, and whether it is a writer's copy-only drop
RECORD_BUCKET: Final = "_3tears_bucket"
RECORD_DEPTH: Final = "_3tears_depth"

#: the epochs a wall minute spans, read off the encoding ``epoch_wall_ms`` names (its wall part above the logical
#: bits), so the record's bucket is computed in Arrow as one division with the encoding stated once:
#: ``(stamp >> bits) // 60000 == stamp // (60000 << bits)`` for an epoch, never negative
_EPOCHS_A_MINUTE: Final = 60_000 * ((1 << 62) // epoch_wall_ms(1 << 62))


def record_fill(table: str, typed: pa.Field) -> pa.Scalar:
    """the fixed value a record entry holds in key column ``typed`` past its depth: the type's zero ("" for text, 0
    for an integer, False for a boolean, the epoch's first instant for a timestamp: the types a delta-file table's key
    is held as, ``schema_backed.rail_arrow_types``).

    **Why fill, not null** (2026-12-05, chosen while building): every part the copy writes refuses a null in a key
    column, and keyed reads of a table holding one are refused. The depth is in the record's key, so a filled column
    never makes an entry equal to a deeper one, and a probe is filled the same way.

    :raises ValueError: for a type with no fixed value to fill with
    """
    kind = typed.type
    if pa.types.is_string(kind) or pa.types.is_large_string(kind):
        return pa.scalar("", kind)
    if pa.types.is_integer(kind) or pa.types.is_timestamp(kind):
        return pa.scalar(0, kind)
    if pa.types.is_boolean(kind):
        return pa.scalar(False, kind)
    raise ValueError(
        f"{table}: its key column {typed.name!r} is {kind}, a type the record of recent deletes has no fixed value to "
        "fill past an entry's depth with (text, integers, booleans and timestamps have one)"
    )


#: a :class:`RecordSpec` as it crosses into a worker process (:meth:`RecordSpec.plain`): the table, the record table,
#: the record's columns as an Arrow IPC schema, the key, the instant key columns, the one-spelling key columns and
#: their SQL types. Plain data (``process_workers.require_plain``)
_PlainRecord = tuple[str, str, bytes, tuple[str, ...], frozenset[str], tuple[tuple[str, str], ...]]


@dataclass(frozen=True, slots=True)
class RecordSpec:
    """what a worker builds a table's record rows by (:func:`record_rows`): the record's columns and the table's key,
    and the key columns the copy holds in one spelling (``instants=``, ``canonical=``), so an entry's key is spelled as
    the copy holds the table's rows. It crosses into a worker process as :meth:`plain`, rebuilt there by
    :meth:`of_plain`.

    :ivar table: the table the record is of
    :ivar name: its record table (``shared_copy.SharedCopyBackend.record_table``)
    :ivar schema: the record's columns
    :ivar key: the table's key columns
    :ivar instants: its key columns holding an instant as text
    :ivar canonical: its key columns held as text in one spelling, and their SQL types
    """

    table: str
    name: str
    schema: pa.Schema
    key: tuple[str, ...]
    instants: frozenset[str] = frozenset()
    canonical: tuple[tuple[str, str], ...] = ()

    def plain(self) -> _PlainRecord:
        """the spec as plain data, for a worker process's job (:meth:`of_plain` rebuilds it there).

        Why (2026-12-05): a worker process is handed plain data alone (``ProcessWorkers`` refuses anything else), and
        the spec holds an Arrow schema; handed as it was, every follower pass merging a table the copy keeps a record
        of was refused before its job ran. The schema crosses as Arrow IPC bytes, the rest as the text, tuples and
        frozensets it already is.

        :return: the spec, plain
        :rtype: _PlainRecord
        """
        return (
            self.table,
            self.name,
            self.schema.serialize().to_pybytes(),
            self.key,
            self.instants,
            self.canonical,
        )

    @classmethod
    def of_plain(cls, plain: _PlainRecord) -> RecordSpec:
        """the spec :meth:`plain` gave, rebuilt in the worker.

        :param plain: the spec as it crossed
        :ptype plain: _PlainRecord
        :return: the spec
        :rtype: RecordSpec
        """
        table, name, schema, key, instants, canonical = plain
        return cls(
            table=table,
            name=name,
            schema=pa_ipc.read_schema(pa.py_buffer(schema)),
            key=tuple(key),
            instants=frozenset(instants),
            canonical=tuple((column, kind) for column, kind in canonical),
        )


def record_rows(spec: RecordSpec, prefixes: pa.Table, stamps: pa.Array, copy_only: pa.Array) -> pa.Table:
    """a table's record rows for these entries (``shared_copy.SharedCopyBackend.record_page``), each key once: where two
    entries share a minute bucket, a depth and a key, the one with the newest stamp (a copy-only one at an equal
    stamp, which reaches its stamp itself). For the worker a merge runs in (``copy_key_work.merged_job``).

    :param spec: the record (``shared_copy.SharedCopyBackend.record_spec``)
    :ptype spec: RecordSpec
    :param prefixes: the keys and prefixes, as ``arrow_keys.prefix_table_schema`` holds them, one a row
    :ptype prefixes: pa.Table
    :param stamps: each entry's epoch, never null
    :ptype stamps: pa.Array
    :param copy_only: whether each entry is a writer's copy-only drop, never null
    :ptype copy_only: pa.Array
    :return: the record's rows
    :rtype: pa.Table
    :raises ValueError: for entries :func:`_record_page` refuses
    """
    return _record_page(spec.schema, spec.key, prefixes, stamps, copy_only, spec.instants, dict(spec.canonical))


def _record_page(
    schema: pa.Schema,
    key: Sequence[str],
    prefixes: pa.Table,
    stamps: pa.Array,
    copy_only: pa.Array,
    instants: Collection[str] = frozenset(),
    canonical: Mapping[str, str] = EMPTY,
) -> pa.Table:
    """a record's rows for these entries (``shared_copy.SharedCopyBackend.record_page``), in Arrow: no Python object a row.

    **The key's spelling** (2026-12-05): the copy keeps a table's instant and one-spelling text key columns respelled
    as each change is applied (``_respelled``), so an entry's named values are respelled here the same way, before the
    fill. The record table itself is never registered for that respelling: its fill past an entry's depth ("" in a
    text column) is no instant and no number, and is never respelled.

    :raises ValueError: for entries of other lengths, a null stamp, depth or flag, a negative stamp, a depth outside
        the key, or a null in a column an entry's depth names
    """
    count = prefixes.num_rows
    if len(stamps) != count or len(copy_only) != count:
        raise ValueError(
            f"a record's entries, stamps and flags are one a row: {count}, {len(stamps)}, {len(copy_only)}"
        )
    # each column one array, so the columns line up row for row however their chunks were cut
    prefixes = prefixes.combine_chunks()
    depth = pc.cast(_one_array(prefixes.column(PREFIX_WIDTH)), pa.int32())
    stamp = pc.cast(_one_array(stamps), pa.int64())
    flag = pc.cast(_one_array(copy_only), pa.bool_())
    if depth.null_count or stamp.null_count or flag.null_count:
        raise ValueError("a record entry's depth, stamp and copy-only flag are never null")
    if count and (pc.min(stamp).as_py() < 0 or pc.min(depth).as_py() < 0 or pc.max(depth).as_py() > len(key)):
        raise ValueError(f"a record entry's stamp is an epoch and its depth names 0 to {len(key)} key columns")
    columns = []
    # each named value cast and respelled by the one rule a probe of the record is (:func:`_record_keys`)
    for at, (column, values) in enumerate(
        zip(key, _record_keys(schema, key, prefixes, instants, canonical), strict=True)
    ):
        typed = schema.field(column)
        named = pc.greater(depth, at)
        if pc.any(pc.and_(named, pc.is_null(values))).as_py():
            raise ValueError(f"a record entry names {column!r} by its depth and holds a null there")
        columns.append(pc.if_else(named, values, record_fill(column, typed)))
    # an epoch is never negative, so its wall minute is one integer division (:data:`_EPOCHS_A_MINUTE`)
    bucket = pc.divide(stamp, pa.scalar(_EPOCHS_A_MINUTE, pa.int64()))
    page = pa.Table.from_arrays([bucket, depth, *columns, stamp, flag], schema=schema)
    return _newest_once(schema, key, page)


def _newest_once(schema: pa.Schema, key: Sequence[str], page: pa.Table) -> pa.Table:
    """``page`` (a record's rows) with each record key (bucket, depth, the table's key) once: its newest entry, a
    copy-only one at an equal stamp. In Arrow: a sort and a first a group, no Python object a row.

    Why apart from :func:`_record_page` (2026-12-05, record build order step 4): the clears of the files a pass
    applies as they are and the merge's own entries are built in two jobs, and one page of the record naming a key
    twice keeps its last row, not its newest; the two are joined here before either is judged.

    :param schema: the record's columns
    :ptype schema: pa.Schema
    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param page: the record's rows
    :ptype page: pa.Table
    :return: the rows, each record key once
    :rtype: pa.Table
    """
    count = page.num_rows
    if count < 2:
        return page
    # each record key once, its newest entry: a pass may apply a key's delete in two files, or one prefix's clear
    # twice, inside one minute. A sort, then each key's first row by its code (:func:`key_codes`), no row as Python
    named = [RECORD_BUCKET, RECORD_DEPTH, *key]
    newest = page.sort_by(
        [(column, "ascending") for column in named] + [(RECORD_STAMP, "descending"), (RECORD_COPY_ONLY, "descending")]
    )
    (codes,) = key_codes([newest], named)
    _, first = np.unique(codes, return_index=True)
    if len(first) == count:
        return page
    return newest.take(pa.array(np.sort(first))).select(schema.names).cast(schema)


def _one_array(values: pa.Array | pa.ChunkedArray) -> pa.Array:
    """``values`` as one array (a combined table's column is one chunk, so this copies nothing then)."""
    return values.combine_chunks() if isinstance(values, pa.ChunkedArray) else values


def _record_keys(
    schema: pa.Schema, key: Sequence[str], keys: pa.Table, instants: Collection[str], canonical: Mapping[str, str]
) -> list[pa.Array]:
    """``keys``' key columns as a record holds them: each cast to the record's type of it, an instant column and a
    one-spelling text column respelled as the copy holds them (:func:`_record_page`'s spelling), before any fill.

    :param schema: the record's columns
    :ptype schema: pa.Schema
    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param keys: the keys (their key columns; text or typed)
    :ptype keys: pa.Table
    :param instants: the key columns holding an instant as text
    :ptype instants: Collection[str]
    :param canonical: the key columns held as text in one spelling, and their SQL types
    :ptype canonical: Mapping[str, str]
    :return: one array a key column, in key order
    :rtype: list[pa.Array]
    """
    columns = []
    for column in key:
        values = pc.cast(_one_array(keys.column(column)), schema.field(column).type)
        if column in instants:
            values = stored_instants(values)
        elif column in canonical:
            values = _one_array(canonical_texts(values, canonical[column]))
        columns.append(values)
    return columns


def record_probes(
    schema: pa.Schema,
    key: Sequence[str],
    keys: pa.Table,
    buckets: Any,
    instants: Collection[str] = frozenset(),
    canonical: Mapping[str, str] = EMPTY,
) -> pa.Table:
    """the record keys a pass's keys are looked up by (``shared_copy.record_version_entries``): for each depth from the
    key's width down to 0, each distinct leading part of that many columns of ``keys`` (one at depth 0), filled past it
    as an entry is (:func:`record_fill`), in each of ``buckets``. In Arrow: no Python object a key.

    **Why every depth** (2026-12-05): an entry reaching a key is its own delete (the key's width), a clear of one of
    its leading parts, or a reset (depth 0, the key filled whole). Each is one exact record key, so a key's entries are
    found by ``width + 1`` keyed searches a bucket, never a range or a scan.

    :param schema: the record's columns
    :ptype schema: pa.Schema
    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param keys: the pass's keys (their key columns, as text)
    :ptype keys: pa.Table
    :param buckets: the minute buckets the record holds (int64)
    :ptype buckets: numpy.ndarray
    :param instants: the key columns holding an instant as text
    :ptype instants: Collection[str]
    :param canonical: the key columns held as text in one spelling, and their SQL types
    :ptype canonical: Mapping[str, str]
    :return: the probes: bucket, depth, the key columns; at most ``keys * (width + 1) * buckets`` rows
    :rtype: pa.Table
    """
    typed = _record_keys(schema, key, keys, instants, canonical)
    names = [RECORD_BUCKET, RECORD_DEPTH, *key]
    probe_schema = pa.schema([schema.field(name) for name in names])
    pieces = []
    for depth in range(len(key) + 1):
        if depth:
            named = pa.Table.from_arrays(typed[:depth], names=list(key[:depth]))
            distinct = distinct_keys(named, list(key[:depth]))
            count = distinct.num_rows
        else:
            distinct, count = None, 1 if keys.num_rows else 0
        if not count:
            continue
        columns = [
            _one_array(distinct.column(column))
            if distinct is not None and at < depth
            else pa.repeat(record_fill(column, schema.field(column)), count)
            for at, column in enumerate(key)
        ]
        pieces.append((depth, count, columns))
    held = np.asarray(buckets, dtype=np.int64)
    if not pieces or not len(held):
        return probe_schema.empty_table()
    depth_of = pa.array(np.concatenate([np.full(count, depth, dtype=np.int32) for depth, count, _ in pieces]))
    columns = [pa.concat_arrays([piece[2][at] for piece in pieces]) for at in range(len(key))]
    once = pa.Table.from_arrays([depth_of, *columns], names=[RECORD_DEPTH, *key])
    # each probe in every bucket: the probes repeated a bucket at a time, beside that bucket
    index = pa.array(np.tile(np.arange(once.num_rows, dtype=np.int64), len(held)))
    bucket = pa.array(np.repeat(held, once.num_rows))
    probes = once.take(index)
    return pa.Table.from_arrays([bucket, *probes.columns], names=names).cast(probe_schema)


def record_since(lows: Sequence[int | None]) -> int | None:
    """the oldest minute bucket of the record of recent deletes a pass must probe (``shared_copy.record_version_entries``'
    ``since``), from the lowest row epoch each of its epochs' commits stamped (``EpochChange.s_min``, or the durable
    list's): the bucket of the epoch just below the lowest. None when an epoch says none, or there is none: every
    bucket, as before.

    **Why** (dev replay 11, two pods, 2026-12-11): every bucket the record held was probed, about 20 at the window's
    full size (``cleanup_floor``, 20 minutes), so the same 34,001-row forecast pass's merge rose 0.30 -> 1.42 s over
    twelve minutes as the record grew a bucket a minute, the held read flat.

    **Why it misses nothing.** No clock is read: a bucket is its entry's stamp's minute (``stamp // _EPOCHS_A_MINUTE``,
    :func:`_record_page`) and ``since`` is the same division of a stamp, so the writers' clocks and their skew enter
    only as the stamps themselves, compared as L3 compares them. An entry of bucket ``b`` is stamped below the first
    epoch of minute ``b + 1``, so its bar (its stamp, a copy-only clear's plus one: :func:`_record_bars`) is at most
    that epoch. For ``b < since`` that is at most ``since`` minute's first epoch, at most ``low - 1``: below every
    stamp the pass's commits wrote (``EpochChange.s_min``: ``[s_min, s_max]`` brackets every row, marker and clear a
    commit wrote). So such an entry can neither turn away a row of the pass (``HeldDeltaRows._newer_or_unknown``: a row
    below the bar) nor stop a record row the pass hands back (:func:`record_above`: a row at or below the held bar),
    and the answer is the one every bucket gives. The bucket of ``low - 1``, not of ``low``, keeps that strict: an
    entry of ``low``'s previous minute can bar exactly ``low``. A late file of an old commit lowers ``low`` by itself.

    :param lows: each of the pass's epochs' lowest row epoch; None for one that says none
    :ptype lows: Sequence[int | None]
    :return: the oldest bucket to probe; None for every bucket
    :rtype: int | None
    """
    known = [low for low in lows if low is not None]
    since = None
    if lows and len(known) == len(lows):
        since = max(0, min(known) - 1) // _EPOCHS_A_MINUTE
    return since


def _record_bars(entries: pa.Table) -> pa.Array:
    """each record entry's floor: the stamp an upsert of a key it reaches must reach, its stamp (a copy-only clear's
    plus one, as it removes rows at or below its stamp: ``HeldDeltaRows``' bars)."""
    stamps = pc.cast(_one_array(entries.column(RECORD_STAMP)), pa.int64())
    flags = pc.cast(_one_array(entries.column(RECORD_COPY_ONLY)), pa.int64())
    bars: pa.Array = pc.add(stamps, flags)
    return bars


def _record_floors(spec: RecordSpec, keys: pa.Table, entries: pa.Table) -> Any:
    """each of a pass's keys' floor from the record's entries reaching it (``HeldDeltaRows.seed``): the newest bar
    (:func:`_record_bars`) of its own delete, of a clear of one of its leading parts, and of a reset; ``NO_FLOOR`` for a
    key none reaches. Matched by the record's own key columns, the pass's keys cast and respelled as the record holds
    them (:func:`_record_keys`): one keyed match a depth (:func:`~threetears.core.arrow_keys.greatest_at_keys`), the
    work of the keys and the entries, never of the record.

    :param spec: the record
    :ptype spec: RecordSpec
    :param keys: the pass's keys (their key columns, as text), in key position order
    :ptype keys: pa.Table
    :param entries: the record's entries read for them, its rows
    :ptype entries: pa.Table
    :return: one floor a key
    :rtype: numpy.ndarray
    """
    count = keys.num_rows
    floors = np.full(count, NO_FLOOR, dtype=np.int64)
    if not count or not entries.num_rows:
        return floors
    key = spec.key
    typed = _record_keys(spec.schema, key, keys, spec.instants, dict(spec.canonical))
    depths = np.asarray(pc.cast(_one_array(entries.column(RECORD_DEPTH)), pa.int32()).to_numpy(zero_copy_only=False))
    bars = _record_bars(entries)
    for depth in np.unique(depths):
        mine = depths == depth
        bar = bars.filter(pa.array(mine))
        # a reset (depth 0) floors every key: one scalar, the newest reset's bar, never a row read as Python
        if depth < 1:
            np.maximum(floors, int(pc.max(bar).as_py()), out=floors)
            continue
        named = list(key[: int(depth)])
        held = pa.Table.from_arrays(
            [_one_array(entries.column(column)).filter(pa.array(mine)) for column in named], names=named
        )
        newest, met = greatest_at_keys(held, bar, pa.Table.from_arrays(typed[: int(depth)], names=named), named)
        np.maximum(floors, newest, out=floors, where=met)
    return floors


def _above_recorded(spec: RecordSpec, page: pa.Table, entries: pa.Table) -> pa.Table | None:
    """the record rows of ``page`` above what the record holds already for their depth and key (``entries``, read for
    the pass's keys): :func:`record_above` by ``spec``'s columns and key."""
    return record_above(spec.schema, spec.key, page, entries)


def record_above(schema: pa.Schema, key: Sequence[str], page: pa.Table, entries: pa.Table) -> pa.Table | None:
    """the record rows of ``page`` above what the record holds already for their depth and key (``entries``, record
    rows read for them): a row whose bar (:func:`_record_bars`) is at or below the newest held bar of its depth and key
    is left out. None for none left.

    **Why** (2026-12-05): the apply replaces a record row by its key (bucket, depth, the table's key), so a later
    change's entry with a lower stamp in the same minute replaced the higher one, and a late upsert between the two
    came back. An entry not above the record's adds nothing in any bucket: a higher one is in its minute or a later one,
    so it outlives the lower. In Arrow, one keyed match of the page and the entries
    (:func:`~threetears.core.arrow_keys.greatest_at_keys`).

    :param schema: the record's columns
    :ptype schema: pa.Schema
    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param page: the record rows judged
    :ptype page: pa.Table
    :param entries: the record's rows held for them
    :ptype entries: pa.Table
    :return: the rows of ``page`` above the held ones, in ``page``'s order; None for none
    :rtype: pa.Table | None
    """
    named = [RECORD_DEPTH, *key]
    held, met = greatest_at_keys(entries.select(named), _record_bars(entries), page.select(named), named)
    # a row no held entry meets is above; a null bar compares as none (kept), as the join's null did
    above = pc.or_(pa.array(~met), pc.fill_null(pc.greater(_record_bars(page), pa.array(held)), True))
    kept = page.filter(above)
    if not kept.num_rows:
        return None
    return kept.select(schema.names).cast(schema)


def _unprobed(spec: RecordSpec, page: pa.Table, keys: pa.Table) -> tuple[pa.Table | None, pa.Table | None]:
    """``page``'s record rows split by whether the pass's record read probed their depth and key: the rows whose depth
    and key are among ``keys``' probes (:func:`record_probes`, one rule), and those whose are not. Only a clear can be
    among the second: a key's own delete is of a key merged, and a reset (depth 0) is probed whenever a key is. Each
    None for none.

    **Why** (2026-12-05): the record read finds the entries reaching the pass's keys, so a clear the pass applies whose
    prefix leads none of them (a commit clearing one state and writing another's rows) was never compared, and its row
    could replace a higher-stamped entry of its bucket, depth and prefix. The rows split here are judged by one keyed
    lookup of their own record keys (``shared_copy.record_version_above``), only when there are any. In Arrow, one
    keyed match of the page and the probes (:func:`~threetears.core.arrow_keys.rows_named`).

    :param spec: the record
    :ptype spec: RecordSpec
    :param page: the record rows the pass hands back
    :ptype page: pa.Table
    :param keys: the keys the pass merged (their key columns, as text)
    :ptype keys: pa.Table
    :return: the rows probed, the rows not probed
    :rtype: tuple[pa.Table | None, pa.Table | None]
    """
    named = [RECORD_DEPTH, *spec.key]
    probed = record_probes(
        spec.schema, spec.key, keys, np.zeros(1, dtype=np.int64), spec.instants, dict(spec.canonical)
    ).select(named)
    met = np.zeros(page.num_rows, dtype=bool)
    met[rows_named(page, probed, named)] = True
    if met.all():
        return page, None
    if not met.any():
        return None, page
    return page.filter(pa.array(met)), page.filter(pa.array(~met))


def heard_epochs_of(batches: Sequence[Any]) -> tuple[str, ...]:
    """the distinct epochs some batches heard name, sorted: one a commit, never one a key. Arrow (``unique``), so a
    thread runs it with the interpreter lock mostly released.

    :param batches: the batches heard (``__epoch``)
    :ptype batches: Sequence[pyarrow.Table]
    :return: the epochs
    :rtype: tuple[str, ...]
    """
    columns = [batch.column(_EPOCH) for batch in batches if batch.num_rows]
    if not columns:
        return ()
    distinct = pc.unique(pc.drop_null(pa.chunked_array([chunk for column in columns for chunk in column.chunks])))
    return tuple(sorted(str(epoch) for epoch in distinct.to_pylist()))  # one a distinct epoch, never one a key


def heard_row_scopes_of(
    table: str,
    key: Sequence[str],
    instants: Collection[str],
    scope: tuple[str, str],
    heard: Any,
    named: Sequence[tuple[str, str]],
    root: str | None,
) -> Any:
    """each key heard's scope, for a table that opts in to delta files and whose key does not name its state: the
    state its epoch's file holds for it (its last row of the key there, a delete marker's state included, decision 27),
    read off the volume a file at a time, the file's key and state columns alone
    (:func:`~threetears.core.collections.delta_files.read_delta_file_key_scopes`). Null where not known: an epoch naming
    no file, a file missing or unreadable (the pass's own read of it waits for it), a row that left the state column
    out. Arrow and numpy, never a Python object a key.

    Why: a pass bounds the keys it stages by whole states (``copy_follower.PASS_STAGE_KEYS``); such a table's keys were
    left out of the bound, and one pass staged 1,824,868 keys of them at once (2026-12-06, the serving process at
    4.96 GiB).

    :param table: the table
    :ptype table: str
    :param key: its key columns
    :ptype key: Sequence[str]
    :param instants: its timestamp key columns
    :ptype instants: Collection[str]
    :param scope: its scope column and the scope's prefix
    :ptype scope: tuple[str, str]
    :param heard: the keys heard, key columns as text and ``__epoch``, in the order heard
    :ptype heard: pyarrow.Table
    :param named: each epoch whose record names a file, and the file
    :ptype named: Sequence[tuple[str, str]]
    :param root: the delta files' directory; None when no volume is mounted
    :ptype root: str | None
    :return: each key heard's scope (``prefix`` and the state), in the order heard; null where not known
    :rtype: pyarrow.Array
    """
    count = heard.num_rows
    if root is None or not named or not count:
        return pa.nulls(count, pa.string())
    column, prefix = scope
    # function-local and read-only: each file's epochs (a commit of several records names one file), one a file
    of_file: dict[str, list[str]] = {}
    for epoch, name in named:
        of_file.setdefault(name, []).append(epoch)
    epochs = heard.column(_EPOCH)
    found_at: list[Any] = []  # function-local: each file's keys heard, by position
    found: list[Any] = []  # function-local: their scopes, one array a file
    for name, epochs_of in sorted(of_file.items()):
        mask = pc.fill_null(pc.is_in(epochs, value_set=pa.array(epochs_of, pa.string())), False)
        at = np.flatnonzero(np.asarray(mask.to_numpy(zero_copy_only=False), dtype=bool))
        if not len(at):
            continue
        try:
            rows = read_delta_file_key_scopes(Path(root) / name, table=table, column=column)
        except FileNotFoundError, DeltaFileUnreadableError:
            # NOSILENT: its keys' scopes are not known, so they are taken; the pass's own read of the file waits for
            # it, counted and logged at WARNING (copy_follower._merge_from_files)
            continue
        rows = rows.take(pa.array(last_rows(rows, key)))
        file_codes, heard_codes = key_codes([key_text_table(rows, key, instants), heard.take(pa.array(at))], key)
        places = pc.index_in(pa.array(heard_codes), value_set=pa.array(file_codes))
        values = rows.column(column).combine_chunks().take(places)
        found.append(pc.if_else(pc.is_valid(values), _scope_texts(prefix, values), pa.scalar(None, pa.string())))
        found_at.append(at)
    if not found:
        return pa.nulls(count, pa.string())
    index = np.full(count, -1, dtype=np.int64)
    index[np.concatenate(found_at)] = np.arange(sum(len(at) for at in found_at), dtype=np.int64)
    scopes = pa.chunked_array(found, pa.string()).combine_chunks()
    return scopes.take(pa.array(index, mask=index < 0))


def heard_row_scopes_job(
    table: str,
    key: tuple[str, ...],
    instants: frozenset[str],
    scope: tuple[str, str],
    heard: bytes,
    named: tuple[tuple[str, str], ...],
    root: str | None,
) -> bytes:
    """:func:`heard_row_scopes_of`: the worker's job. The files are read here, off the volume.

    :param table: the table
    :ptype table: str
    :param key: its key columns
    :ptype key: tuple[str, ...]
    :param instants: its timestamp key columns
    :ptype instants: frozenset[str]
    :param scope: its scope column and the scope's prefix
    :ptype scope: tuple[str, str]
    :param heard: the keys heard, IPC
    :ptype heard: bytes
    :param named: each epoch naming a file, and the file
    :ptype named: tuple[tuple[str, str], ...]
    :param root: the delta files' directory; None for none
    :ptype root: str | None
    :return: each key heard's scope, a table of the one column ``__scope``, IPC
    :rtype: bytes
    """
    _one_cpu()
    scopes = heard_row_scopes_of(table, key, instants, scope, from_ipc(heard), named, root)
    return ipc_bytes(pa.table({_SCOPE: scopes}))


def row_scope_counts(scopes: Sequence[Any]) -> tuple[tuple[tuple[str, int], ...], int]:
    """how many keys heard each scope names, over some tables' keys whose scopes were found beside them
    (:func:`heard_row_scopes_of`), and how many name none known: one count a scope, never one a key.

    :param scopes: each table's keys' scopes, a null where not known
    :ptype scopes: Sequence[pyarrow.Array | pyarrow.ChunkedArray]
    :return: each scope and its keys, sorted by scope; and the keys of no scope known
    :rtype: tuple[tuple[tuple[str, int], ...], int]
    """
    counted: Counter[str] = Counter()  # function-local: one entry a scope
    unknown = 0
    for column in scopes:
        unknown += column.null_count
        if len(column) == column.null_count:
            continue
        found = pc.value_counts(column)
        for scope, count in zip(
            found.field("values").to_pylist(), found.field("counts").to_pylist(), strict=True
        ):  # one a distinct scope, never one a key
            if scope is not None:
                counted[str(scope)] += int(count)
    return tuple(sorted(counted.items())), unknown
