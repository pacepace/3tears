"""a caller-owned L3 transaction that collection writes join, with every cache settled after it ends.

``save_entity(entity, conn=conn)`` writes L3 inside a transaction the CALLER commits or rolls back,
so when the save returns its row is not yet a fact: L3 may still refuse the commit, or the caller
may roll it back. Anything a cache tier takes from it before then can outlive it:

- written to L2 or L1, a rolled-back row stays cached though L3 never held it;
- evicted instead, a reader in the window reads L3's committed -- older -- row and caches it, and
  once the caller commits nothing is left to evict that.

So the caches cannot be settled from inside the save. They are settled when the transaction has
ended, whichever way it ended, and only the code that ends it knows when that is. A
:class:`CallerTransaction` is that code: it opens the transaction on the caller's connection,
collection writes that join it (``conn=`` the same connection) record the keys they wrote, and when
the transaction has committed or rolled back each key is evicted from L1 and L2 and the eviction
is broadcast. The next read of the key takes whichever row L3 ended with.

On a collection switched on to carry a write generation
(:attr:`~threetears.core.collections.base.BaseCollection.write_generation`), settling is also where
the generation advances: once per table for the whole transaction, however many of its rows the
transaction wrote and however many collection instances of the table wrote them, with every row's
broadcast naming that one advance and the number of rows it covers. It advances whichever
way the transaction ended, for the reason the eviction runs either way.

On a table that opts in to delta files (:attr:`~threetears.core.collections.schema_backed.TableSchema.delta_files`),
the end is also where the commit's delta file is saved, BEFORE the commit (:mod:`~threetears.core.collections.delta_files`):
each write of the table records what it wrote here beside its enrollment (:meth:`record_rows`, :meth:`record_arrow`,
:meth:`record_deletes`, and a key-prefix delete its prefixes, :meth:`record_prefixes`), and a commit is refused, the
transaction rolled back, unless every key and every key prefix the transaction enrolled for the table is in the file
and the file is saved. That is the enforcement every writer of the table goes through: a write that enrolls a key or a
prefix it did not record, or a pod with no delta files directory configured, all refuse the commit rather than make a
version no file holds.

**A table's file can start saving before the end** (``last=True`` on a write, which reaches the record calls here):
the writer says the write is the table's last in the transaction, so the table's file starts saving in its worker as
soon as that write has enrolled and recorded its keys, while the write's own request and the transaction's later ones
are in flight, and the COMMIT waits for it as for any file. Why (design-delta-save-overlaps-the-copy.md, option (a),
owner's yes 2026-12-20): saved at the end, the file's full time was added to every page write (about 3-4 ms of a 30 ms
write at 382 rows, after every request). Nothing is guessed: any later enrolment or record of the table raises before
anything is sent, so the file stays one a table a write, under the transaction's one write id. A table never so marked
saves at the end, as before. A transaction that ends without its COMMIT landing (the body raised or was cancelled, a
step before the COMMIT failed, or the database refused it) waits for every save it started, notes their files not
landed, and removes them at once: no record can name them. A commit whose reply was lost keeps its files, as before.
A table whose file holds clears dropped from the copy only waits for the end even so: their stamp is the commit's
highest row epoch, known only then.

The names saved are :attr:`delta_files`, for the commit's epoch record; once the commit has landed,
:attr:`committed_generations` names the generation token it wrote for each table, which the writer folds the files by
(:meth:`~threetears.core.collections.delta_fold.DeltaFolds.committed`).

**Rows dropped from the copy only** (:meth:`CallerTransaction.record_copy_only_prefixes`; the owner's ruling of
2026-12-03 on the rows the copy's settle lets go). A writer names, inside its commit, key prefixes whose rows every copy
drops while L3 keeps them: no statement is sent for them. The commit's delta file names them among its clears (with
the scope it names) as clears that apply AFTER its rows (``TableDelta.copy_clears``; the owner's decision of
2026-12-03: one commit can write two runs of one group and drop the older, which it wrote itself), so every copy, the
fold, moved keys and the browsers' file sets drop them, the commit's own rows under them too; and the table's one epoch
record names them apart from what L3 changed
(``EpochChange.copy_prefixes``), whole-table by the prefixes the commit's own writes of the table reach, so every copy
hears the file's clears and the writer, rebuilding a lost file from L3, clears them and reads nothing under them. On the
hub's broker the commit carries them (``COPY_PREFIXES_FIELD``) and the broker writes that record; on a direct pool the
settle writes it. A commit names them only of a table it also writes, before or after its rows of that table.

**A cleanup commit is only cleanup.** A transaction that sends quiet-time cleanup's delete (a request made inside
``cleanup_deleting``, :mod:`~threetears.core.collections.quiet_cleanup`) makes no other write, and one that made another
write sends no such request: the second kind is refused before it is sent (``CleanupMixedWriteError``,
``broker_generation.cleanup_mix_refusal``; the hub's broker holds its sessions to the same rule). Every record of a
commit that carried cleanup's delete names its floor F, and a copy applies it by marking it applied, reading nothing
(``CollectionRegistry.catch_up_generation``): every row it removed is stamped below F. A write beside it would be
skipped by every copy too. The transaction is told of every statement, copy and key-prefix delete the L3 rail's
connection sends on it (``note_sent_request``), and of every collection write that joins it.

Evicting rather than writing the committed row is deliberate: it is correct whether the
transaction committed, rolled back, or rolled back a savepoint that a save joined, with no need to
know which. A save refuses a ``conn`` no :class:`CallerTransaction` opened, rather than guess.

Usage::

    async with pool.acquire() as conn:
        async with CallerTransaction(conn):
            await conn.execute(...)
            await collection.save_entity(entity, conn=conn)

**YugabyteDB may refuse the transaction with a conflict** (``asyncpg.SerializationError``, 40001), at a write or, on a
versioned table, at the touch of its scopes just before the COMMIT: every writer of a scope locks the same row there,
and one that loses the database's own 60 re-runs of the statement is refused (``backends.sql._LOAD_CONFLICT_ATTEMPTS``
says how often that was measured). The block cannot run its body again, so the refusal is raised to the caller, the
transaction rolled back and its keys evicted. A caller whose body is safe to run again (it reads what it decides on
inside the block) runs the whole block through :func:`~threetears.core.utils.retry_serialization_conflicts`, as a
load's own transactions do. PostgreSQL under READ COMMITTED raises no such refusal for these writes. A pod whose
connection is the L3 broker's sees the same error when the hub's reply names its ``sqlstate``; from a hub that does not,
it is the ``DataLayerUnavailableError`` every other refused statement is, and nothing runs it again.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from itertools import chain, repeat
from contextvars import ContextVar, Token
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType, TracebackType
from typing import TYPE_CHECKING, Any, Final, Protocol, cast

from asyncpg import PostgresError

from threetears.core.backends.broker_generation import (
    CopyPrefixesEntry,
    CleanupMixedWriteError,
    StampedScopes,
    cleanup_delete_floor,
    cleanup_mix_refusal,
    BlockNamed,
    holding_sent_requests,
    named_in_block,
    naming_in_block,
    releasing_sent_requests,
    collecting_advanced_generations,
    holding_touched_scopes,
    committed_generations_record,
    naming_commit_generations,
    naming_commit_s_max,
    naming_commit_s_min,
    naming_commit_scopes,
    named_delta_files,
    naming_copy_prefixes,
    naming_delta_files,
    releasing_touched_scopes,
    note_statement_stamp,
    reply_generations_since,
)
from threetears.core.collections.delta_files import (
    OWN_DELTA_SAVES,
    DeltaFileRefusedError,
    TableDelta,
    delta_files_root,
    versioned_write_id,
)
from threetears.core.collections.delta_save import remove_in_worker, save_in_worker
from threetears.core.collections.epoch_change import EVERY_STATE_NAMED, ChangedRow, recordable_scopes
from threetears.core.ddl.row_epoch import (
    MAX_TRANSACTION_AGE_MS,
    TransactionTooOldError,
    UnstampedWriteError,
    epoch_wall_ms,
    next_epoch,
    touch_last_epoch_sql,
    wall_clock_ms,
)
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.frozen_state import with_chunk
from threetears.core.loop_turns import LoopTurns, emptied, stepped
from threetears.core.sql_fragments import quote_identifier
from threetears.observe import contain, get_logger

if TYPE_CHECKING:
    import pyarrow as pa

    from threetears.core.collections.base import BaseCollection

__all__ = ["CallerTransaction", "SharedAdvance", "outcome_known", "save_delta_files", "shared_advance_for"]

log = get_logger(__name__)

#: the most scopes one touch statement names (:meth:`CallerTransaction._touch_scopes`), one array of them, as
#: ``ScopeEpochs`` batches its own
_TOUCH_BATCH: Final = 500

#: the SQLSTATE classes a database answers with when it cannot say how a statement or commit ended: a connection
#: exception (``08``), an operator intervention such as a shutdown (``57``), an internal error (``XX``)
_OUTCOME_UNKNOWN_CLASSES: Final = frozenset({"08", "57", "XX"})


def outcome_known(error: BaseException) -> bool:
    """whether a write that raised ``error`` is known not to have committed: the database answered it with its own error
    (``asyncpg.PostgresError``, which the L3 rail's proxy raises as well), and not one of a lost connection, a shutdown
    or an internal failure. Anything else -- a dropped connection during ``COMMIT``, a timeout waiting for the reply,
    a cancellation -- leaves the outcome unknown: the write may have landed.

    :param error: what the write raised
    :ptype error: BaseException
    :return: whether the write is known not to have landed
    :rtype: bool
    """
    if not isinstance(error, PostgresError):
        return False
    state = f"{getattr(error, 'sqlstate', '') or ''}"
    return state[:2] not in _OUTCOME_UNKNOWN_CLASSES


#: every CallerTransaction open in this context, outermost first. A context variable, so a task
#: started inside the transaction still finds it, and one started outside never does.
_OPEN: ContextVar[tuple[CallerTransaction, ...]] = ContextVar("threetears_caller_transactions", default=())


@dataclass(slots=True)
class SharedAdvance:
    """one table's write-generation advance for a settling transaction that more than one collection
    instance of the table wrote.

    The first instance to advance makes it, for every row of the table the transaction wrote; each
    later one stamps its broadcasts with that same advance. A follower then counts the advance
    complete only once it has heard every row's broadcast, whichever instance sent it.

    :ivar changed: every row of the table the transaction settles, across every instance: the
        advance's change record and its row count
    :ivar bump: the advance, once the first instance has made it; ``None`` before
    """

    changed: list[ChangedRow]
    bump: object | None = None

    @property
    def rows(self) -> int:
        """how many rows of the table the transaction settles, across every instance.

        :return: the count
        :rtype: int
        """
        return len(self.changed)


class _PrefixSettling(Protocol):
    """a collection that deleted key prefixes on a caller's transaction, settled by them when it ends
    (:meth:`~threetears.core.collections.schema_backed.SchemaBackedCollection.delete_prefixes`).
    """

    @property
    def table_name(self) -> str:
        """the table.

        :return: its name
        :rtype: str
        """
        ...

    @property
    def writes_delta_files(self) -> bool:
        """whether the table opts in to delta files, which a key-prefix delete cannot keep.

        :return: whether it does
        :rtype: bool
        """
        ...

    def key_prefix_of(self, constants: Mapping[str, Any]) -> dict[str, str]:
        """the longest run of the key's leading columns ``constants`` names, as text: how a row appended beside the
        table's run markers is named in the commit's reach.

        :param constants: leading key columns and their values
        :ptype constants: Mapping[str, Any]
        :return: the prefix
        :rtype: dict[str, str]
        """
        ...

    async def settle_prefixes(self, prefixes: Sequence[Mapping[str, str]]) -> None:
        """settle every cache of the rows of ``prefixes`` once the transaction that deleted them has ended: the prefixes
        it deleted, then, for a versioned table it also appended rows to after its run markers, those rows' prefixes.

        :param prefixes: each prefix, the key's leading columns and their values as text
        :ptype prefixes: Sequence[Mapping[str, str]]
        :return: nothing
        :rtype: None
        :raises GenerationUnavailableError: when the table's write generation had to advance and could not
        """
        ...


class _ResetSettling(Protocol):
    """a collection that reset its versioned table on a caller's transaction (its reset marker), settled whole when it
    ends (:meth:`~threetears.core.collections.schema_backed.SchemaBackedCollection.reset_table`).
    """

    @property
    def table_name(self) -> str:
        """the table.

        :return: its name
        :rtype: str
        """
        ...

    @property
    def writes_delta_files(self) -> bool:
        """whether the table opts in to delta files: its reset then owes a file, the clear and its rows after it.

        :return: whether it does
        :rtype: bool
        """
        ...

    async def settle_reset(self) -> None:
        """settle every cache of the table once the transaction that reset it has ended: the whole table, a reset, the
        rows it appended after the marker among them.

        :return: nothing
        :rtype: None
        :raises GenerationUnavailableError: when the table's write generation had to advance and could not
        """
        ...


class _DeltaKeeping(Protocol):
    """a collection whose writes a transaction records for its table's delta file."""

    @property
    def table_name(self) -> str:
        """the table.

        :return: its name
        :rtype: str
        """
        ...

    def table_delta(self) -> TableDelta:
        """an empty delta of the table, for the transaction to record its writes in.

        :return: the delta
        :rtype: TableDelta
        """
        ...


class _CopyClearing(_PrefixSettling, _DeltaKeeping, Protocol):
    """a collection whose table a transaction drops key prefixes of from the copy only
    (:meth:`CallerTransaction.record_copy_only_prefixes`), settled by them and its own writes' reach when it ends.
    """

    async def settle_prefixes(
        self, prefixes: Sequence[Mapping[str, str]], *, copy_prefixes: Sequence[Mapping[str, str]] = ()
    ) -> None:
        """settle every cache of the rows of ``prefixes`` once the transaction has ended, its epoch record naming
        ``copy_prefixes`` apart (``EpochChange.copy_prefixes``).

        :param prefixes: each prefix the transaction's writes of the table reach, as text
        :ptype prefixes: Sequence[Mapping[str, str]]
        :param copy_prefixes: each prefix it dropped from the copy only, as text
        :ptype copy_prefixes: Sequence[Mapping[str, str]]
        :return: nothing
        :rtype: None
        :raises GenerationUnavailableError: when the table's write generation had to advance and could not
        """
        ...


@dataclass(frozen=True, slots=True)
class _SettleNaming:
    """what a commit names while its writes are settled (:meth:`CallerTransaction._settle_named`).

    :ivar files: table -> its delta file; empty for a commit that saved none or did not land
    :ivar scopes: the scopes the commit touched, bounded
    :ivar s_min: the commit's lowest row epoch; None when it stamped none or did not land
    :ivar s_max: its highest
    :ivar generations: table -> the token the broker's reply named
    :ivar outcome: what came of the commit
    """

    files: Mapping[str, str]
    scopes: Sequence[str]
    s_min: int | None
    s_max: int | None
    generations: Mapping[str, str]
    outcome: CommitOutcome


@dataclass(frozen=True, slots=True)
class _CopyOnly:
    """the key prefixes a transaction drops from one table's copy only (:meth:`CallerTransaction
    .record_copy_only_prefixes`).

    :ivar collection: the collection that named them first, which settles the table
    :ivar prefixes: each prefix as text (``key_prefix_of``), each once, as the record names them
    :ivar added: how many entries they added to the table's delta file's prefixes (a prefix the file already cleared in
        the same scope adds none): what the file's prefixes are counted against at the commit (:func:`_owed_deltas`)
    """

    collection: _CopyClearing
    prefixes: tuple[dict[str, str], ...]
    added: int


#: the shared advances of the transaction settling in this context, by table.
_SHARED: ContextVar[Mapping[str, SharedAdvance]] = ContextVar("threetears_shared_advances", default={})


def shared_advance_for(table_name: str) -> SharedAdvance | None:
    """the advance a settling transaction shares among the instances of ``table_name``, if any.

    :param table_name: the table a collection is advancing
    :ptype table_name: str
    :return: the shared advance, or ``None`` when the collection advances on its own
    :rtype: SharedAdvance | None
    """
    return _SHARED.get().get(table_name)


class CommitOutcome(StrEnum):
    """what came of the commit of a transaction being settled (:func:`naming_commit_outcome`). An enum, not text, so
    the type checker refuses a misspelt outcome and each reader handles every member: an outcome read as "landed" by
    a fall-through tells every copy, the path that reloaded 5.2 M rows for 0 rows changed (2026-12-05)."""

    #: the commit landed: L3 holds what it wrote, and its record names its delta files
    LANDED = "landed"
    #: the commit did not land, beyond doubt: its body raised (rolled back, no COMMIT sent), or the database refused its
    #: COMMIT with its own error. L3 holds nothing it wrote, and no record of it is ever written
    NOT_LANDED = "not_landed"
    #: the commit was sent and its outcome is unknown (a lost reply, a timeout, a cancel): it may have landed
    IN_DOUBT = "in_doubt"


#: what came of the commit of the transaction settling in this context (:func:`naming_commit_outcome`); ``None``
#: outside a settle
_COMMIT_OUTCOME: ContextVar[BlockNamed[CommitOutcome | None] | None] = ContextVar(
    "threetears_commit_outcome", default=None
)


@contextmanager
def naming_commit_outcome(outcome: CommitOutcome) -> Iterator[None]:
    """name, while a caller's transaction is settled, what came of its commit (:class:`CommitOutcome`), so a collection that settles key prefixes can tell a commit
    that changed L3 from one that cannot have (``SchemaBackedCollection.settle_prefixes``).

    :param outcome: what came of the commit
    :ptype outcome: CommitOutcome
    :return: a context in which it is named
    :rtype: Iterator[None]
    """
    with naming_in_block(_COMMIT_OUTCOME, outcome):
        yield


def named_commit_outcome() -> CommitOutcome | None:
    """what came of the commit of the transaction settling in this context (:func:`naming_commit_outcome`).

    :return: what came of it; ``None`` outside a settle
    :rtype: CommitOutcome | None
    """
    return named_in_block(_COMMIT_OUTCOME, None)


def _commit_outcome(*, body_raised: bool, landed: bool, heard: bool) -> CommitOutcome:
    """what came of a transaction's commit, from how it ended (:meth:`CallerTransaction._end`).

    :param body_raised: whether the body raised, so the transaction was rolled back and no COMMIT was sent
    :ptype body_raised: bool
    :param landed: whether the connection's transaction ended without raising
    :ptype landed: bool
    :param heard: whether the COMMIT may have landed: sent, and answered or never answered
    :ptype heard: bool
    :return: what came of it
    :rtype: CommitOutcome
    """
    if body_raised:
        return CommitOutcome.NOT_LANDED
    if landed:
        return CommitOutcome.LANDED
    # a COMMIT that raised: in doubt unless the database answered it with its own error (outcome_known)
    return CommitOutcome.IN_DOUBT if heard else CommitOutcome.NOT_LANDED


#: from how many enrolled rows a settling transaction groups them and builds their change records on a worker thread,
#: not the loop: fewer cost less there than the thread does (the count from which L1 evictions leave the loop too)
_SETTLE_OFF_LOOP_ROWS: Final = 64

_ByCollection = dict[int, tuple["BaseCollection[Any]", list[Any], list[dict[str, Any] | None]]]

#: one enrollment: the collection that wrote a row, its key, and the row as the write saw it
type _Enrollment = tuple["BaseCollection[Any]", Any, dict[str, Any] | None]

#: one restatement: how many enrollments were made before it, the collection, and each key onto its row as stored. A
#: many-key restatement's mapping is the transaction's own copy (:meth:`CallerTransaction.restate_many`), read only
#: until the settle has laid it over the enrollments, then emptied off the loop (:func:`_released`)
type _Restatement = tuple[int, "BaseCollection[Any]", Mapping[Any, dict[str, Any]]]


def _enrollments(
    chunks: Sequence[tuple[_Enrollment, ...]],
    restated: Sequence[tuple[_Restatement, ...]],
    loop: asyncio.AbstractEventLoop | None = None,
) -> list[_Enrollment]:
    """a transaction's enrollments, in order, each restatement laid over the latest enrollment of each of its keys
    made before it (:meth:`CallerTransaction.restate_many`); pure, so a thread may make them.

    :param chunks: the enrollments, oldest chunk first
    :ptype chunks: Sequence[tuple[_Enrollment, ...]]
    :param restated: the restatements, oldest chunk first
    :ptype restated: Sequence[tuple[_Restatement, ...]]
    :param loop: the caller's event loop, handed the thread's turns (:class:`LoopTurns`); None on the loop itself
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: the enrollments, a list of this call's own
    :rtype: list[_Enrollment]
    """
    turns = LoopTurns(loop) if loop is not None else None
    enrolled = list(chain.from_iterable(chunks))
    for upto, collection, rows in chain.from_iterable(restated):
        left = dict(rows)
        indices = range(upto - 1, -1, -1)
        for index in indices if turns is None else stepped(indices, turns):
            if not left:
                break
            enrolled_by, key, _ = enrolled[index]
            if enrolled_by is collection and key in left:
                enrolled[index] = (collection, key, left.pop(key))
    return enrolled


#: the prefix shapes of each versioned table whose run markers a transaction wrote, by table: each shape the leading key
#: columns one of its markers names, in key order
type _MarkedShapes = Mapping[str, tuple[tuple[str, ...], ...]]

#: what the rows appended beside a table's run markers reach, by table: each distinct (shape, its values in key order)
type _BesideReach = Mapping[str, tuple[tuple[tuple[str, ...], tuple[Any, ...]], ...]]


@dataclass(frozen=True, slots=True)
class _Beside:
    """what a transaction appended beside versioned tables' run markers: the prefixes its rows fall in, and the
    collection instances that wrote them.

    :ivar reach: table -> each distinct (shape, values) its rows fall in (:func:`_beside_reach`)
    :ivar writers: each collection instance that appended such rows, once
    """

    reach: _BesideReach
    writers: tuple[BaseCollection[Any], ...] = ()


_NOTHING_BESIDE: Final = _Beside(reach=MappingProxyType({}))


def _grouped_enrollments(
    chunks: Sequence[tuple[_Enrollment, ...]],
    restated: Sequence[tuple[_Restatement, ...]],
    loop: asyncio.AbstractEventLoop | None = None,
    marked: _MarkedShapes | None = None,
) -> tuple[list[_Enrollment], _ByCollection, dict[str, SharedAdvance], _Beside]:
    """:func:`_enrollments`, then :func:`_grouped` of them, in one call; pure, so a thread may make them.

    The rows appended beside a versioned table's run markers (``marked``) are not grouped: their table is settled once,
    by its reach (:func:`_beside_reach`), never a key at a time beside it.

    :param chunks: the enrollments, oldest chunk first
    :ptype chunks: Sequence[tuple[_Enrollment, ...]]
    :param restated: the restatements, oldest chunk first
    :ptype restated: Sequence[tuple[_Restatement, ...]]
    :param loop: the caller's event loop, handed the thread's turns; None on the loop itself
    :ptype loop: asyncio.AbstractEventLoop | None
    :param marked: the prefix shapes of each table whose run markers the transaction wrote; None or empty for none
    :ptype marked: Mapping[str, tuple[tuple[str, ...], ...]] | None
    :return: the enrollments, their grouping as :func:`_grouped` makes it, and what was appended beside run markers
    :rtype: tuple[list[_Enrollment], _ByCollection, dict[str, SharedAdvance], _Beside]
    """
    enrolled = _enrollments(chunks, restated, loop)
    if not marked:
        by_collection, shared = _grouped(enrolled, loop)
        return enrolled, by_collection, shared, _NOTHING_BESIDE
    keyed = [enrollment for enrollment in enrolled if enrollment[0].table_name not in marked]
    by_collection, shared = _grouped(keyed, loop)
    return enrolled, by_collection, shared, _beside_reach(enrolled, marked, loop)


def _grouped_enrollments_taken(
    handed: list[tuple[Sequence[tuple[_Enrollment, ...]], Sequence[tuple[_Restatement, ...]]]],
    loop: asyncio.AbstractEventLoop | None = None,
    marked: _MarkedShapes | None = None,
) -> tuple[list[_Enrollment], _ByCollection, dict[str, SharedAdvance], _Beside]:
    """:func:`_grouped_enrollments` of the enrollments and restatements taken from ``handed``, for a thread: what the
    thread holds of them is its own, let go of as it returns, never kept by the thread pool after.

    :param handed: the enrollments and restatements, taken from it
    :ptype handed: list[tuple[Sequence[tuple[_Enrollment, ...]], Sequence[tuple[_Restatement, ...]]]]
    :param loop: the caller's event loop, handed the thread's turns; None on the loop itself
    :ptype loop: asyncio.AbstractEventLoop | None
    :param marked: as :func:`_grouped_enrollments` takes it
    :ptype marked: Mapping[str, tuple[tuple[str, ...], ...]] | None
    :return: as :func:`_grouped_enrollments` answers
    :rtype: tuple[list[_Enrollment], _ByCollection, dict[str, SharedAdvance], _Beside]
    """
    chunks, restated = handed.pop()
    return _grouped_enrollments(chunks, restated, loop, marked)


def _beside_reach(
    enrolled: Sequence[_Enrollment], marked: _MarkedShapes, loop: asyncio.AbstractEventLoop | None = None
) -> _Beside:
    """the distinct prefixes the rows appended beside each table's run markers fall in, in each shape its markers name:
    what the table's one record names beside the markers' own prefixes, so a follower reads them again as key ranges.
    Pure, for a thread. Each distinct prefix once, in the order first seen: a run's thousands of rows are one prefix.

    WHY the rows' prefixes and not their keys: the commit is recorded as ONE epoch of the table (the hub's broker records
    one a commit), and a record names its rows or its prefixes, never both; prefixes, because the markers' are prefixes.

    :param enrolled: the transaction's enrollments
    :ptype enrolled: Sequence[_Enrollment]
    :param marked: the prefix shapes of each table whose run markers the transaction wrote
    :ptype marked: Mapping[str, tuple[tuple[str, ...], ...]]
    :param loop: the caller's event loop, handed the thread's turns; None on the loop itself
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: each distinct (shape, values) the rows of each table fall in, and the instances that wrote them
    :rtype: _Beside
    """
    turns = LoopTurns(loop) if loop is not None else None
    # function-local: each distinct prefix onto nothing, in the order first seen (a run's rows are one entry)
    seen: dict[str, dict[tuple[tuple[str, ...], tuple[Any, ...]], None]] = {}
    writers: dict[int, BaseCollection[Any]] = {}
    for collection, entity_id, _ in enrolled if turns is None else stepped(enrolled, turns):
        shapes = marked.get(collection.table_name)
        if shapes is None:
            continue
        writers.setdefault(id(collection), collection)
        key = entity_id if isinstance(entity_id, tuple) else (entity_id,)
        found = seen.setdefault(collection.table_name, {})
        for shape in shapes:
            found.setdefault((shape, tuple(key[: len(shape)])), None)
    return _Beside(
        reach=MappingProxyType({table: tuple(found) for table, found in seen.items()}), writers=tuple(writers.values())
    )


def _mixed_writes(table: str) -> str:
    """the refusal of a keyed write and a key-prefix delete of one table in one transaction.

    :param table: the table
    :ptype table: str
    :return: the message
    :rtype: str
    """
    return (
        f"{table}: one transaction both deleted key prefixes of the table and wrote rows of it by key; its commit is "
        f"recorded as one epoch, which names rows or prefixes, never both. Write the rows in a transaction of their own "
        f"(only a versioned table takes both in one: its run markers first, then its appends, save_rows or save_arrow)"
    )


def _marker_after_rows(table: str) -> str:
    """the refusal of a run marker of a versioned table written after the transaction appended rows of it.

    :param table: the table
    :ptype table: str
    :return: the message
    :rtype: str
    """
    return (
        f"{table}: this transaction appended rows of the table before deleting key prefixes of it. A run marker hides "
        f"every row under its prefix older than itself, so one written after the transaction's own rows would hide "
        f"them. Delete the prefixes first, then append the rows"
    )


def _rows_before_marker(table: str, epoch: int, marker: int) -> str:
    """the refusal of rows of a versioned table stamped before the transaction's run marker of it.

    :param table: the table
    :ptype table: str
    :param epoch: the rows' epoch
    :ptype epoch: int
    :param marker: the newest run marker's epoch
    :ptype marker: int
    :return: the message
    :rtype: str
    """
    return (
        f"{table}: rows stamped at epoch {epoch} were enrolled after this transaction's run marker at epoch {marker}, "
        f"which would hide them: their stamp was drawn before the marker's (a write begun before the delete). Append "
        f"the rows once delete_prefixes has returned"
    )


def _grouped(
    enrolled: list[tuple[BaseCollection[Any], Any, dict[str, Any] | None]],
    loop: asyncio.AbstractEventLoop | None = None,
) -> tuple[_ByCollection, dict[str, SharedAdvance]]:
    """a settling transaction's enrollments, by collection, and the advances its tables share; pure, so a thread may
    make them.

    One call per collection, with every key it wrote, in the order written: a load of many rows settles them together
    rather than one round trip at a time. Only a table more than one instance wrote, and one of them advances, shares an
    advance; no change record is built for any other here: an instance that advances alone builds its own, and one
    that advances nothing needs none. The 33,786 records of a shared advance no instance made cost the commit a
    garbage collection pass with the GIL held, 12 ms on top (2026-11-16).

    :param enrolled: every key the transaction's writes enrolled, in order
    :ptype enrolled: list[tuple[BaseCollection[Any], Any, dict[str, Any] | None]]
    :param loop: the caller's event loop, handed the thread's turns (:class:`LoopTurns`): without them a 33,786-key
        commit's grouping held the interpreter lock 1.6-3.3 ms at a stretch (2026-11-16); None on the loop itself
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: each collection with its keys and the rows its writes saw; each table more than one instance wrote,
        with the advance they share
    :rtype: tuple[dict[int, tuple[BaseCollection[Any], list[Any], list[dict[str, Any] | None]]],
        dict[str, SharedAdvance]]
    """
    turns = LoopTurns(loop) if loop is not None else None
    by_collection: _ByCollection = {}
    for collection, entity_id, row in enrolled if turns is None else stepped(enrolled, turns):
        _, keys, rows = by_collection.setdefault(id(collection), (collection, [], []))
        keys.append(entity_id)
        rows.append(row)
    instances: dict[str, list[tuple[BaseCollection[Any], list[Any], list[dict[str, Any] | None]]]] = {}
    for each in by_collection.values():
        instances.setdefault(each[0].table_name, []).append(each)
    shared = {
        table: SharedAdvance(
            changed=[
                collection.changed_row(key, row)
                for collection, keys, rows in written
                for key, row in (
                    zip(keys, rows, strict=True) if turns is None else stepped(zip(keys, rows, strict=True), turns)
                )
            ]
        )
        for table, written in instances.items()
        if len(written) > 1 and any(collection.advances_write_generation for collection, _, _ in written)
    }
    return by_collection, shared


def _released(
    enrolled: list[tuple[BaseCollection[Any], Any, dict[str, Any] | None]],
    by_collection: _ByCollection,
    shared: list[Mapping[str, SharedAdvance]],
    loop: asyncio.AbstractEventLoop | None = None,
    laid: Sequence[list[Any] | dict[Any, Any]] = (),
) -> None:
    """empty a settled transaction's enrollments, their grouping and its shared advances' change records a slice at a
    time, taking turns with the caller's loop (:func:`~threetears.core.loop_turns.emptied`); for a thread. A slice's
    rows are freed in one C call that keeps the GIL throughout: 1,024 rows of 179 columns a slice, with no turns
    between, held the loop 4-5 ms a slice (the WD2 bench, 2026-11-16).

    The grouping's lists were lent to each collection's ``invalidate_cache_many`` for the call, which keeps none of
    them; emptying them in place frees their rows here rather than wherever the last reference happens to drop.

    :param enrolled: the transaction's enrollments, settled
    :ptype enrolled: list[tuple[BaseCollection[Any], Any, dict[str, Any] | None]]
    :param by_collection: their grouping by collection (:func:`_grouped`)
    :ptype by_collection: dict[int, tuple[BaseCollection[Any], list[Any], list[dict[str, Any] | None]]]
    :param shared: the advances its tables' instances shared (:func:`_grouped`), the one reference the settle keeps to
        them, in a list this takes it from: an advance made handed its records to the generation source, which may
        keep them, so they are only let go of, and let go of here, a record at a time; dropped whole as the settle
        returned, a shared advance's 33,786 records held the loop 16-18 ms (2026-12-02)
    :ptype shared: list[Mapping[str, SharedAdvance]]
    :param loop: the caller's event loop, handed the thread's turns; None off any loop
    :ptype loop: asyncio.AbstractEventLoop | None
    :param laid: what the settle laid over the enrollments and holds alone after: the transaction's own copies of its
        restatements, whose keys nothing else holds, and the enrollments as first made, a restated one replaced in
        ``enrolled``. Dropped whole, a returning delete's 33,786 keys held the loop 26-30 ms on a busy host, freed by
        whichever thread let go of them last (2026-12-02)
    :ptype laid: Sequence[list[Any] | dict[Any, Any]]
    :return: nothing
    :rtype: None
    """
    advances = shared.pop()
    # an advance made handed its records to the generation source, which may keep them: this thread's own list of
    # them is emptied, so each record the source did not keep is freed here once the advance below is let go of. One
    # no instance made never left this module, and is emptied itself
    held: list[list[Any]] = [advance.changed for advance in advances.values() if advance.bump is None]
    handed = [list(advance.changed) for advance in advances.values() if advance.bump is not None]
    del advances
    for _, keys, rows in by_collection.values():
        held += (rows, keys)
    emptied([*held, *handed, enrolled, *laid], loop)


class CallerTransaction:
    """open a transaction on a caller's L3 connection, and settle the caches its writes touched once it ends.

    Nests: an inner one on the same connection opens a savepoint (whatever the connection's own
    ``transaction()`` does when nested) and leaves settling to the outermost, which is the only one
    whose end makes the writes final.

    :ivar conn: the connection the transaction is open on
    """

    __slots__ = (
        "_after_commit",
        "_before_commit",
        "_cleaned",
        "_committed_generations",
        "_copy_named",
        "_copy_only",
        "_deltas",
        "_done",
        "_early_files",
        "_enrolled",
        "_enrolled_count",
        "_lanes",
        "_marker_epochs",
        "_options",
        "_outermost",
        "_reaches",
        "_request_token",
        "_resets",
        "_restated",
        "_s_max",
        "_s_min",
        "_saved_delta_files",
        "_scopes",
        "_started",
        "_states",
        "_token",
        "_touch_token",
        "_touched",
        "_transaction",
        "_write_id",
        "_write_version",
        "_wrote_other",
        "conn",
    )

    def __init__(self, conn: Any, *, timeout_ms: int | None = None, **options: Any) -> None:
        """name the connection to open the transaction on.

        :param conn: the backend-specific connection (an asyncpg connection, or the proxy
            connection :class:`~threetears.core.backends.nats_proxy.NatsProxyL3Backend` yields)
        :ptype conn: Any
        :param timeout_ms: the transaction's deadline, for a write sized to its work: handed to a connection that
            takes one (``takes_transaction_timeout``, the L3 broker's: its statements' timeout, and how long the hub
            lets each of its requests wait for a slot). A direct pool has no broker to queue at and takes none: its
            statements run under the database's own timeout. None for the connection's own
        :ptype timeout_ms: int | None
        :param options: passed to the connection's ``transaction()`` -- isolation, and the like
        :ptype options: Any
        """
        self.conn = conn
        if timeout_ms is not None and getattr(conn, "takes_transaction_timeout", False) is True:
            options = {**options, "timeout_ms": timeout_ms}
        self._options = options
        # every key the transaction's writes enrolled, in order: append-only chunks, each a tuple, merged
        # log-structured (with_chunk) and replaced whole, never changed in place; restatements are laid over them when
        # read (_enrollments), so a thread handed them never sees them change
        self._enrolled: tuple[tuple[_Enrollment, ...], ...] = ()
        self._enrolled_count = 0
        self._restated: tuple[tuple[_Restatement, ...], ...] = ()
        # the key prefixes deleted whole, a table's collection and prefixes each: settled by prefix, never a key at a
        # time. A tuple replaced whole: a transaction deletes the prefixes of a table or two, looked up by name
        self._reaches: tuple[tuple[_PrefixSettling, tuple[dict[str, str], ...]], ...] = ()
        # the newest run marker's epoch of each versioned table whose prefixes the transaction deleted, by table: rows
        # appended beside them are taken only stamped newer (enroll_all). Read-only, replaced whole
        self._marker_epochs: Mapping[str, int] = MappingProxyType({})
        # the versioned tables reset in the transaction (enroll_reset), each collection once: settled whole, as a
        # reset, never by key or prefix. A tuple replaced whole
        self._resets: tuple[_ResetSettling, ...] = ()
        self._outermost: CallerTransaction | None = None
        self._token: Token[tuple[CallerTransaction, ...]] | None = None
        self._transaction: Any = None
        # the transaction's own state, owned by the task that runs it: each map a read-only snapshot replaced whole,
        # never changed in place, so what a thread is handed is never changed under it
        # what each table that opts in to delta files was written, by table: saved as its file before the commit
        self._deltas: Mapping[str, TableDelta] = MappingProxyType({})
        # the key prefixes each table's commit drops from the copy only (record_copy_only_prefixes), by table: in its
        # delta file as clears, named apart on its record; read-only, replaced whole
        self._copy_only: Mapping[str, _CopyOnly] = MappingProxyType({})
        # what the commit names of them (COPY_PREFIXES_FIELD), by table: made where its files are saved, before it
        self._copy_named: Mapping[str, CopyPrefixesEntry] = MappingProxyType({})
        self._saved_delta_files: Mapping[str, str] = MappingProxyType({})
        self._committed_generations: Mapping[str, str] = MappingProxyType({})
        # the scopes (states) the writer's seqlock touched in this transaction (ScopeEpochs.touch), each once: its
        # commit names them beside its delta files (decision 31)
        self._scopes: frozenset[str] = frozenset()
        # every state the delta files' rows are of, read off them when saved (TableDelta.named_states); None when any
        # one table's cannot be told: the commit's scopes are then not marked complete (decision 54 (c))
        self._states: frozenset[str] | None = None
        # the write's version its data writes took their turn at (ScopeEpochs.touch): its delta files are named by it
        # (decision 53); None for a transaction no fenced write joined, whose files keep the older, unversioned name
        self._write_version: int | None = None
        # the lowest and highest row epoch this transaction stamped (row_epoch): the lowest is its commit's s_min, and
        # its age at the COMMIT (refused past W); the highest is what its writer's scope epochs record as last_epoch
        self._s_min: int | None = None
        self._s_max: int | None = None
        # what runs on the transaction's connection just before its COMMIT, given the highest stamp, in order
        # (before_commit): a tuple replaced whole, owned by the task that runs the transaction
        self._before_commit: tuple[Callable[[Any, int], Awaitable[None]], ...] = ()
        # what runs once the COMMIT landed (or was sent and never answered), in order (after_commit): a tuple replaced
        # whole, owned by the task that runs the transaction; a savepoint's are handed to its enclosing transaction
        # when it is released, and dropped when it is rolled back
        self._after_commit: tuple[Callable[[], Awaitable[None]], ...] = ()
        # the scope epochs scopes this transaction's stamped writes touched, by scope epochs table: each one's last_epoch
        # raised to the highest stamp just before the COMMIT (_touch_scopes). Read off the rows by the store
        # (stamped_send) and named by ScopeEpochs.touch alike, so a scope both name is one index entry. A read-only
        # map of frozensets replaced whole, owned by the task that runs the transaction; a scope count, never a row's
        self._touched: Mapping[str, frozenset[str]] = MappingProxyType({})
        # the lane this transaction's data writes took their turn in, by scope epochs table: the prefix of its marks
        # (ScopeEpochs' "Lanes"), which the scopes touched there are raised on instead of the scopes' own rows (another
        # lane's commit moves those, and would wait on this transaction's lock). A read-only map replaced whole, owned
        # by the task that runs the transaction
        self._lanes: Mapping[str, str] = MappingProxyType({})
        self._touch_token: Token[Any] | None = None
        # whether a request marked quiet-time cleanup's (cleanup_deleting) was sent in this transaction, and whether a
        # write not so marked was: never both (cleanup_mix_refusal, _note_request)
        self._cleaned = False
        self._wrote_other = False
        self._request_token: Token[Any] | None = None
        # the tables whose writes were marked done (``last=True``): any later enrolment or record of one raises. A
        # frozenset replaced whole, owned by the task that runs the transaction
        self._done: frozenset[str] = frozenset()
        # each done table's file save started at its mark, by table: awaited before the COMMIT, and on every other end
        # (shielded). A read-only map replaced whole, this transaction's own, emptied once awaited
        self._started: Mapping[str, asyncio.Task[tuple[dict[str, str], frozenset[str] | None]]] = MappingProxyType({})
        # the files those saves made, once awaited: removed at once when the commit is known not to have landed
        self._early_files: tuple[str, ...] = ()
        # the one write id every delta file of this transaction is named by, minted at its first save
        self._write_id: str | None = None

    @property
    def delta_files(self) -> Mapping[str, str]:
        """each delta file this transaction saved before its commit, by table: the names, under the delta files'
        directory, its epoch record names. Empty until the transaction has ended, and for a transaction that wrote no
        table that opts in.

        :return: table -> its file's name
        :rtype: Mapping[str, str]
        """
        return self._saved_delta_files

    @property
    def s_min(self) -> int | None:
        """the lowest row epoch this transaction stamped: its commit's ``s_min``, which every epoch record of it names.
        A caller that advances the tables it wrote after the transaction ended names it the same way
        (``naming_commit_s_min``). None when it stamped no row.

        :return: the stamp, or None
        :rtype: int | None
        """
        return self._s_min

    @property
    def committed_generations(self) -> Mapping[str, str]:
        """each generation token this transaction's commit wrote, by table: what a part folded past its delta file is
        current to (:meth:`~threetears.core.collections.delta_fold.DeltaFolds.committed`). Through the L3 broker, every
        token its commit reply named (``l3.tx.commit``); on a direct pool, each token the advances its settling made
        wrote. Empty until the outermost transaction has ended, and for one that rolled back or whose commit failed.

        :return: table -> the token
        :rtype: Mapping[str, str]
        """
        return self._committed_generations

    def _delta_of(self, collection: _DeltaKeeping) -> TableDelta:
        """the delta this transaction keeps for ``collection``'s table, made at its first write.

        :param collection: a collection whose table opts in to delta files
        :ptype collection: _DeltaKeeping
        :return: the table's delta
        :rtype: TableDelta
        """
        delta = self._deltas.get(collection.table_name)
        if delta is None:
            delta = collection.table_delta()
            self._deltas = MappingProxyType({**self._deltas, collection.table_name: delta})
        return delta

    def _refuse_done(self, table: str) -> None:
        """refuse a write of ``table`` after its writes were marked done (``last=True``), before anything is sent: its
        file may already be saving, and must hold every row the commit wrote.

        :param table: the table
        :ptype table: str
        :return: nothing
        :rtype: None
        :raises ValueError: when the table was marked done
        """
        if table in self._done:
            raise ValueError(
                f"{table}: a write of the table came after its last one (last=True) in this transaction; its delta "
                f"file may already be saving, so nothing more of the table is taken. Mark only the table's last write"
            )

    def _recording(self, collection: _DeltaKeeping, *, given: int, last: bool) -> TableDelta | None:
        """the delta a record of ``given`` entries goes into, refusing a table marked done; None for an empty last
        record of a table nothing was recorded for yet, which makes no delta (an empty write with ``last``, whose
        table then owes no file).

        :param collection: the collection recording
        :ptype collection: _DeltaKeeping
        :param given: how many rows, keys or prefixes the record holds
        :ptype given: int
        :param last: the record is the table's last
        :ptype last: bool
        :return: the delta, or None
        :rtype: TableDelta | None
        :raises ValueError: when the table was marked done
        """
        self._refuse_done(collection.table_name)
        if last and not given and collection.table_name not in self._deltas:
            return None
        return self._delta_of(collection)

    def _files_write_id(self) -> str:
        """the one write id this transaction's delta files are named by, minted at its first save: by its write's
        version (decision 53) when one was noted, else unversioned.

        :return: the write id
        :rtype: str
        """
        if self._write_id is None:
            unique = uuid.uuid7().hex
            version = self._write_version
            self._write_id = unique if version is None else versioned_write_id(version, unique)
        return self._write_id

    def _finish(self, collection: _DeltaKeeping) -> None:
        """mark ``collection``'s table done: every key of it enrolled and recorded, so its file starts saving now, a
        task held on this transaction (module docstring). A table with nothing recorded owes no file; one whose file
        holds clears dropped from the copy only saves at the end (their stamp is the commit's highest row epoch).

        Cost: no row is walked here. The table's check (every key enrolled is recorded, :func:`_owed_deltas`) and the
        states its rows are of are read in the task, on a thread past :data:`_SETTLE_OFF_LOOP_ROWS` enrollments, over
        the enrollments as they stand now (immutable chunks, handed over whole).

        :param collection: the collection whose last write this is
        :ptype collection: _DeltaKeeping
        :return: nothing
        :rtype: None
        """
        table = collection.table_name
        self._done = self._done | {table}
        delta = self._deltas.get(table)
        if delta is None or (delta.stamps and delta.copy_prefixes):
            return
        resets = frozenset(
            each.table_name for each in self._resets if each.table_name == table and each.writes_delta_files
        )
        reaches = tuple(reach for reach in self._reaches if reach[0].table_name == table)
        held = self._copy_only.get(table)
        copied = MappingProxyType({} if held is None else {table: held.added})
        task = asyncio.get_running_loop().create_task(
            _save_done(
                table,
                self._enrolled,
                self._enrolled_count >= _SETTLE_OFF_LOOP_ROWS,
                reaches,
                delta,
                resets,
                copied,
                self._files_write_id(),
            ),
            name=f"delta file save: {table}",
        )
        self._started = MappingProxyType({**self._started, table: task})

    def record_rows(
        self,
        collection: BaseCollection[Any],
        rows: Sequence[Mapping[str, Any]],
        written: Sequence[str] | Sequence[Sequence[str]],
        *,
        last: bool = False,
    ) -> None:
        """record rows ``collection`` wrote in this transaction, as written, and the columns their statements set in a
        row L3 already held, for its table's delta file; nothing for a table that does not opt in. One row a key the
        write enrolled.

        :param collection: the collection that wrote them
        :ptype collection: BaseCollection
        :param rows: the rows, each keyed by column
        :ptype rows: Sequence[Mapping[str, Any]]
        :param written: the columns set (:func:`~threetears.core.backends.schema_sql.upsert_set_columns`): one list
            for every row (a bulk statement's), or one a row
        :ptype written: Sequence[str] | Sequence[Sequence[str]]
        :param last: the write's keys are all enrolled and this is the table's last record in the transaction: its file
            starts saving now (module docstring), and any later enrolment or record of the table raises
        :ptype last: bool
        :return: nothing
        :rtype: None
        :raises ValueError: when the table's writes were already marked done
        """
        if collection.writes_delta_files:
            delta = self._recording(collection, given=len(rows), last=last)
            if delta is not None:
                delta.rows(rows, written)
            if last:
                self._finish(collection)

    def record_arrow(
        self, collection: BaseCollection[Any], rows: Any, written: Sequence[str], *, last: bool = False
    ) -> None:
        """:meth:`record_rows` for rows written as an Arrow table, one statement's ``SET`` list for them all.

        :param collection: the collection that wrote them
        :ptype collection: BaseCollection
        :param rows: the rows, a column each
        :ptype rows: pyarrow.Table
        :param written: the columns the statement sets in a row already held
        :ptype written: Sequence[str]
        :param last: as :meth:`record_rows`
        :ptype last: bool
        :return: nothing
        :rtype: None
        :raises ValueError: when the table's writes were already marked done
        """
        if collection.writes_delta_files:
            delta = self._recording(collection, given=int(rows.num_rows), last=last)
            if delta is not None:
                delta.arrow(rows, written)
            if last:
                self._finish(collection)

    def record_deletes(
        self,
        collection: BaseCollection[Any],
        keys: Sequence[Sequence[Any]] | pa.Table,
        *,
        scope: Any = None,
        epoch: int | None = None,
        last: bool = False,
    ) -> None:
        """record keys ``collection`` deleted in this transaction, each its values in key order (or an Arrow table of
        the key columns, as ``delete_arrow`` records them: bulk keys never as Python objects), as its table's delete
        markers; nothing for a table that does not opt in. One key a key the delete enrolled.

        :param collection: the collection that deleted them
        :ptype collection: BaseCollection
        :param keys: the keys
        :ptype keys: Sequence[Sequence[Any]] | pyarrow.Table
        :param scope: for a table whose key does not name a row's state, the keys' state, which each marker carries
            (:meth:`~threetears.core.collections.delta_files.TableDelta.deletes`, decision 27); None otherwise
        :ptype scope: Any
        :param epoch: the delete's row epoch, the stamp its gone versions are appended at in L3, which each marker
            carries (:meth:`~threetears.core.collections.delta_files.TableDelta.deletes`); None for a table whose rows
            carry none
        :ptype epoch: int | None
        :param last: as :meth:`record_rows`
        :ptype last: bool
        :return: nothing
        :rtype: None
        :raises DeltaFileRefusedError: when the table's markers carry a state and none is given
        :raises ValueError: when the table's writes were already marked done
        """
        if collection.writes_delta_files:
            delta = self._recording(collection, given=len(keys), last=last)
            if delta is not None:
                delta.deletes(keys, scope=scope, epoch=epoch)
            if last:
                self._finish(collection)

    def record_prefixes(
        self,
        collection: BaseCollection[Any],
        prefixes: Sequence[Mapping[str, Any]],
        *,
        scope: Any = None,
        epoch: int | None = None,
        last: bool = False,
    ) -> None:
        """record key prefixes ``collection`` deleted whole in this transaction, as its table's delta file names them
        (decision 23: a copy and the fold clear their own rows under each); nothing for a table that does not opt in.
        Every prefix the delete enrolled (:meth:`enroll_prefixes`).

        :param collection: the collection that deleted them
        :ptype collection: BaseCollection
        :param prefixes: each prefix, the key's leading columns and their values
        :ptype prefixes: Sequence[Mapping[str, Any]]
        :param scope: for a table whose key does not name a row's state, the state the prefixes were cleared in, which
            the file carries beside each (:meth:`~threetears.core.collections.delta_files.TableDelta.clears`); None for
            none named
        :ptype scope: Any
        :param epoch: the epoch of the run markers the delete wrote, which the file carries beside each prefix
            (:meth:`~threetears.core.collections.delta_files.TableDelta.clears`); None for a table whose delete writes
            none
        :ptype epoch: int | None
        :param last: as :meth:`record_rows`
        :ptype last: bool
        :return: nothing
        :rtype: None
        :raises ValueError: when a scope is named for a table whose file carries none, or the table's writes were
            already marked done
        """
        if collection.writes_delta_files:
            delta = self._recording(collection, given=len(prefixes), last=last)
            if delta is not None:
                delta.clears(prefixes, scope=scope, epoch=epoch)
            if last:
                self._finish(collection)

    def record_reset(self, collection: BaseCollection[Any], *, epoch: int | None = None) -> None:
        """record that ``collection`` reset its table in this transaction (:meth:`enroll_reset`), as its delta file
        names it: the whole table cleared, the one empty prefix (:meth:`~threetears.core.collections.delta_files
        .TableDelta.clears_table`), before the rows the transaction appends after the marker; nothing for a table that
        does not opt in.

        :param collection: the collection that reset it
        :ptype collection: BaseCollection
        :param epoch: the reset marker's epoch, which the file carries beside its clear; None for none
        :ptype epoch: int | None
        :return: nothing
        :rtype: None
        :raises ValueError: when the transaction recorded rows of the table first, or its writes were marked done
        """
        if collection.writes_delta_files:
            self._refuse_done(collection.table_name)
            self._delta_of(collection).clears_table(epoch=epoch)

    def record_copy_only_prefixes(
        self, collection: _CopyClearing, prefixes: Sequence[Mapping[str, Any]], *, scope: Any = None
    ) -> None:
        """name key prefixes of ``collection``'s table whose rows every copy drops at this commit while L3 keeps them:
        no statement is sent, and nothing is deleted or read.

        Written to the commit's delta file as clears that apply after its rows
        (:meth:`~threetears.core.collections.delta_files.TableDelta.copy_clears`, with ``scope`` beside each, as
        ``delete_prefixes(delta_scope=)`` names it), so every copy, the fold, moved keys and the browsers' file sets
        clear them, the commit's own rows under them included; and the table's epoch record names them apart from what
        L3 changed (``EpochChange.copy_prefixes``),
        whole-table by the prefixes the commit's own writes of the table reach, so every copy hears the file's clears
        and a lost file is written again with their clear and no row under them (module docstring, "Rows dropped from
        the copy only"). Why (owner's ruling, 2026-12-03): the copy's settle let rows go that no change file named, so
        nothing downstream could know which keys moved.

        **In a commit that writes the table, before or after its rows.** The clear applies after the commit's rows
        (the owner's decision of 2026-12-03): a commit writing two runs of one group drops the older, which it wrote
        itself, so every row of the commit under a named prefix is dropped from the copies as well, whenever it was
        written. A commit naming them of a table it writes nothing of is refused at its end: its record would name no
        reach.

        :param collection: the collection of the table
        :ptype collection: _CopyClearing
        :param prefixes: each prefix, the key's leading columns and their values
        :ptype prefixes: Sequence[Mapping[str, Any]]
        :param scope: for a table whose key does not name a row's state, the state of every row under the prefixes
            (the value of ``TableSchema.delta_scope`` in them); None for none named
        :ptype scope: Any
        :return: nothing
        :rtype: None
        :raises ValueError: when the table does not opt in to delta files, a prefix does not lead the key, a scope is
            named for a table whose file carries none, or the transaction is quiet-time cleanup's
            (``CleanupMixedWriteError``), or the table's writes were marked done
        """
        table = collection.table_name
        if not collection.writes_delta_files:
            raise ValueError(
                f"{table}: a prefix is dropped from the copy only through its table's delta file, and the table does "
                f"not opt in to delta files"
            )
        if not prefixes:
            return
        # a commit naming them carries a change every copy applies, so it is never cleanup's (which copies skip)
        self._note_write()
        self._refuse_done(table)
        delta = self._delta_of(collection)
        before = len(delta.copy_prefixes)
        # checked as a key-prefix delete's are (off the key's lead, a scope the table carries none of); applied after
        # the table's rows, so named before or after them alike
        delta.copy_clears(prefixes, scope=scope)
        added = len(delta.copy_prefixes) - before
        held = self._copy_only.get(table)
        named = list(held.prefixes) if held is not None else []
        for prefix in prefixes:
            text = collection.key_prefix_of(prefix)
            if text not in named:
                named.append(text)
        entry = _CopyOnly(
            collection=collection if held is None else held.collection,
            prefixes=tuple(named),
            added=added + (held.added if held is not None else 0),
        )
        self._copy_only = MappingProxyType({**self._copy_only, table: entry})

    @staticmethod
    def enclosing(conn: Any) -> CallerTransaction | None:
        """the outermost :class:`CallerTransaction` open on ``conn`` in this context, or ``None``.

        :param conn: the connection a write was handed
        :ptype conn: Any
        :return: the transaction whose end settles the write's caches, or ``None``
        :rtype: CallerTransaction | None
        """
        found: CallerTransaction | None = None
        for scope in _OPEN.get():
            if scope.conn is conn:
                found = scope
                break
        return found

    @staticmethod
    def stamp_for(conn: Any, table: str) -> int:
        """the stamp one write statement of a stamped table (``ROW_STAMPED``) carries: from ``conn``'s transaction when
        it joins one (:meth:`in_place_epoch`, counted in the commit's ``s_min``), else from the process clock, noted as
        that one-statement write's own ``s_min`` (``note_statement_stamp``), so the epoch record of its own commit
        names it and the restore scrub checks its margin. The one draw of every stamped write, the ones sent outside
        the store's stamped requests too (a keyed update's ``stamped_values``, a declared table's ``write_row``).

        :param conn: the connection the write runs on, or None for the pool
        :ptype conn: Any
        :param table: the table written, as its advance names it
        :ptype table: str
        :return: the stamp
        :rtype: int
        """
        transaction = None if conn is None else CallerTransaction.enclosing(conn)
        if transaction is not None:
            return transaction.in_place_epoch()
        stamp = next_epoch()
        note_statement_stamp(table, stamp)
        return stamp

    @staticmethod
    def join(conn: Any, *, writer: str) -> CallerTransaction:
        """the :class:`CallerTransaction` a write handed ``conn`` joins; refuse a connection none opened.

        The one refusal every collection write that takes ``conn=`` makes: a row written inside a
        transaction the caller ends later is not final when the write returns, and only the
        transaction's end is where every cache of it can be settled. A connection whose transaction
        this class did not open has no such end to settle at.

        :param conn: the connection the write was handed
        :ptype conn: Any
        :param writer: the refusing call, as the caller wrote it (``"Schedules.resume"``)
        :ptype writer: str
        :return: the outermost :class:`CallerTransaction` open on ``conn``
        :rtype: CallerTransaction
        :raises ValueError: when no :class:`CallerTransaction` is open on ``conn`` in this context
        """
        found = CallerTransaction.enclosing(conn)
        if found is None:
            raise ValueError(
                f"{writer}(conn=...) needs the connection's transaction opened by "
                f"threetears.core.collections.CallerTransaction(conn): the row is not final until the "
                f"caller's transaction ends, and only that is where every cache of it can be settled"
            )
        return found

    def enroll(self, collection: BaseCollection[Any], entity_id: Any, *, row: dict[str, Any] | None = None) -> None:
        """record that ``collection`` wrote ``entity_id`` in this transaction, to be evicted when it ends.

        A key written twice is evicted twice, which costs one more L2 delete and nothing else.

        :param collection: the collection that wrote the row
        :ptype collection: BaseCollection
        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param row: the row as the write sent it, when the write saw one; the eviction's broadcast
            takes the collection's declared invalidation columns from it
        :ptype row: dict[str, Any] | None
        :return: nothing
        :rtype: None
        :raises ValueError: when the transaction deleted key prefixes of the table (:meth:`enroll_prefixes`), or the
            table's writes were marked done (``last=True``)
        """
        self._note_write()
        self._refuse_done(collection.table_name)
        if self._reaches or self._resets:
            self._refuse_keyed_beside_prefixes((collection.table_name,))
        self._enroll_chunk(((collection, entity_id, row),))

    @staticmethod
    def enrollments(
        collection: BaseCollection[Any],
        entity_ids: Sequence[Any],
        rows: Sequence[dict[str, Any] | None],
        turns: LoopTurns | None = None,
    ) -> list[tuple[BaseCollection[Any], Any, dict[str, Any] | None]]:
        """the enrollments :meth:`enroll` makes for each of ``entity_ids`` with its row, in order, for
        :meth:`enroll_all`; pure, so a thread may make them.

        A write of many rows makes them on a worker thread and hands them to :meth:`enroll_all` on the loop: one
        enrollment a key, 33,786 of them made on the loop, set off the collector there too (CPython 3.14 walks its
        old generation in increments a young collection starts), the loop held with them.

        :param collection: the collection that wrote the rows
        :ptype collection: BaseCollection
        :param entity_ids: each row's pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_ids: Sequence[Any]
        :param rows: each row as the write sent it, or None, as :meth:`enroll`'s ``row``; as many as ``entity_ids``
        :ptype rows: Sequence[dict[str, Any] | None]
        :param turns: the making thread's turns with the caller's loop (:func:`~threetears.core.loop_turns.stepped`);
            None to make them in one call
        :ptype turns: LoopTurns | None
        :return: the enrollments
        :rtype: list[tuple[BaseCollection, Any, dict[str, Any] | None]]
        :raises ValueError: when ``rows`` and ``entity_ids`` differ in length
        """
        made = zip(repeat(collection, len(entity_ids)), entity_ids, rows, strict=True)
        return list(made if turns is None else stepped(made, turns))

    def enroll_all(
        self,
        enrollments: Sequence[tuple[BaseCollection[Any], Any, dict[str, Any] | None]],
        *,
        epoch: int | None = None,
    ) -> None:
        """record every one of ``enrollments`` (:meth:`enrollments`), in order, as :meth:`enroll` records one.

        **Appends beside run markers.** A versioned table whose run markers this transaction wrote
        (:meth:`enroll_prefixes` with ``marker_epoch``) takes appends after them, in the same transaction, when the
        write names the one epoch its rows carry (``epoch``) and it is newer than the table's newest marker: a marker
        hides only rows older than itself, so the rows stay visible, and the commit replaces a run atomically (the
        markers, then the run's new rows). The process clock gives every stamp drawn after the marker's a newer one
        (``next_epoch``: ``max(last + 1, wall)``, one clock a process); the comparison here refuses a write whose stamp
        was drawn before the marker's and enrolled after it, which ordering by enrollment alone would let through.

        :param enrollments: the enrollments
        :ptype enrollments: Sequence[tuple[BaseCollection, Any, dict[str, Any] | None]]
        :param epoch: the epoch every row of the write carries, for a versioned table's append; None for any other
            write, which a table whose prefixes the transaction deleted refuses
        :ptype epoch: int | None
        :return: nothing
        :rtype: None
        :raises ValueError: when the transaction deleted key prefixes of a table they name (:meth:`enroll_prefixes`),
            unless the table is versioned and ``epoch`` is newer than its run markers, or a table they name was marked
            done (``last=True``)
        """
        if enrollments:
            self._note_write()
        if self._done and enrollments:
            # only once a table was marked done: a pass over the enrollments' collections, as the prefix check's below
            for table in {collection.table_name for collection, _, _ in enrollments} & self._done:
                self._refuse_done(table)
        if self._reaches or self._resets:
            self._refuse_keyed_beside_prefixes({collection.table_name for collection, _, _ in enrollments}, epoch=epoch)
        self._enroll_chunk(tuple(enrollments))

    def _enroll_chunk(self, chunk: tuple[_Enrollment, ...]) -> None:
        """append ``chunk`` to the enrollments, which are replaced whole.

        :param chunk: the enrollments, in order
        :ptype chunk: tuple[_Enrollment, ...]
        :return: nothing
        :rtype: None
        """
        if chunk:
            self._enrolled = with_chunk(self._enrolled, chunk)
            self._enrolled_count += len(chunk)

    def note_scopes(self, scopes: Sequence[str]) -> None:
        """record that this transaction's writes touched ``scopes`` (the states, ``state:CA``, as the writer's seqlock
        names them): a commit that saves a delta file names them (``COMMIT_SCOPES_FIELD``), so a record its broker
        writes keys unknown names the states to re-read should the file be lost (decision 31).

        :param scopes: the scopes
        :ptype scopes: Sequence[str]
        :return: nothing
        :rtype: None
        """
        self._scopes = self._scopes | frozenset(scopes)

    def note_write_version(self, version: int) -> None:
        """record the write version this transaction's data writes took their turn at
        (:meth:`~threetears.core.collections.scope_epochs.ScopeEpochs.touch`): its delta files are named by it
        (:func:`~threetears.core.collections.delta_files.versioned_write_id`, decision 53), so a full's manifest covers
        them exactly. One version a transaction: a second, different one is refused (a transaction fenced at two writes
        would name its files by neither).

        :param version: the write's version
        :ptype version: int
        :return: nothing
        :rtype: None
        :raises ValueError: when the transaction already noted another version, or named a delta file with none
        """
        if self._write_version is None and self._write_id is not None:
            raise ValueError(
                f"a transaction's delta files were named before its data writes took their turn at write {version}: "
                f"its files are named by that write's version, so take the turn before any table's last write"
            )
        if self._write_version is not None and self._write_version != version:
            raise ValueError(
                f"a transaction's data writes took their turn at write {self._write_version}, not {version}: its delta "
                f"files are named by one write's version"
            )
        self._write_version = version

    def row_epoch(self, table: str) -> int:
        """a fresh epoch for one write statement of ``table`` on this transaction, for a table that declares a row epoch
        (:mod:`~threetears.core.ddl.row_epoch`): the process's hybrid logical clock's next stamp, so it sorts newer than
        every epoch drawn before it, in this transaction or any other of the write, and than the previous writer's
        (``ScopeEpochs.begin`` moved the clock past its ``last_epoch``). Only once the transaction took a write's turn
        (:meth:`note_write_version`): that turn is the fence that orders this writer after the previous one.

        :param table: the table written, for the refusal
        :ptype table: str
        :return: the epoch
        :rtype: int
        :raises UnstampedWriteError: when no write took its turn in this transaction: its rows would carry no version
        """
        if self._write_version is None:
            raise UnstampedWriteError(
                f"{table} declares a row epoch, so every write carries its write's epoch, and this transaction took no "
                f"write's turn: call ScopeEpochs.touch(version, ...) on it before writing the table"
            )
        return self.in_place_epoch()

    def in_place_epoch(self) -> int:
        """a fresh epoch for one write statement on this transaction, with or without a write's turn: the process
        clock's next stamp, counted in the transaction's lowest and highest stamps (its ``s_min``, its age refusal, its
        ``before_commit`` steps). What a stamped table's write (``ROW_STAMPED``: one row a key, updated in place) takes
        when its transaction took no turn (``SchemaBackedCollection._epoch_stamp``).

        WHY a stamped table needs no write's turn (:meth:`row_epoch` needs one): its row's epoch rises on every write
        (``GREATEST(epoch + 1, <new>)``, ``rising_epoch_assignment``), so it never goes back whichever process's clock
        stamped it, and a restore reads every row stamped since X. The turn orders a versioned table's versions against
        the previous writer's, which a stamped table does not keep. The hub's own tables have no seqlock writer to
        take a turn from.

        :return: the epoch
        :rtype: int
        """
        epoch = next_epoch()
        # the clock only rises in this process, so its first stamp is the lowest it draws
        if self._s_min is None:
            self._s_min = epoch
        # WHY the max (2026-12-05): a stamped write's rows the store read back (:meth:`_take_stamped_scopes`) can carry
        # a stamp above this process's clock, a stamped table's epoch rising in place past it. Assigned, a draw after
        # such a write lowered the transaction's highest stamp, so its scopes were touched, and its steps told, below a
        # stamp it wrote
        self._s_max = epoch if self._s_max is None else max(self._s_max, epoch)
        return epoch

    def before_commit(self, step: Callable[[Any, int], Awaitable[None]]) -> None:
        """run ``step(conn, s_max)`` on this transaction's connection just before its COMMIT, once the body ended
        cleanly and only when the transaction stamped a row epoch: ``s_max`` is the highest it stamped. In the order
        given. A step that raises refuses the commit: the transaction is rolled back and settled, and the error is the
        caller's. How ``ScopeEpochs`` records the stamp a write left on the scopes it touched (``last_epoch``).

        :param step: the step
        :ptype step: Callable[[Any, int], Awaitable[None]]
        :return: nothing
        :rtype: None
        """
        self._before_commit = (*self._before_commit, step)

    def after_commit(self, step: Callable[[], Awaitable[None]]) -> None:
        """run ``step()`` once the transaction's COMMIT has landed, after its enrolled keys are settled; never after a
        rollback. In the order given, each on the transaction's own end, shielded from a cancellation as the settle is.

        For a write whose announcement must not outlive a rollback: a delete joined to the caller's transaction
        (``BaseCollection.delete(conn=...)``) announces its row and the rows its foreign-key actions reached here, so
        a transaction rolled back tells no cache of a delete L3 never took. An enrolled key is settled however the
        transaction ends (its eviction is right either way); a step is not.

        **The unknown-outcome rule.** A COMMIT sent and never answered (a dropped connection, a timeout, a
        cancellation; :func:`outcome_known`) may have landed, so its steps run as for one that landed: a spurious
        announcement costs a reader one re-read, a missed one leaves every pod serving what L3 no longer holds. A body
        that raised, a commit refused before it was sent (its delta files, its age), or one the database refused with
        its own error runs none.

        **Savepoints.** The step belongs to the innermost transaction open on the connection: when that savepoint is
        released its steps pass to the transaction around it, and when it is rolled back they are dropped.

        A step that fails to advance a write generation is the transaction's ``GenerationUnavailableError`` (raised
        when the body ended cleanly, as a settle's failure is); the steps after it still run.

        :param step: the step
        :ptype step: Callable[[], Awaitable[None]]
        :return: nothing
        :rtype: None
        """
        holder = self
        for scope in _OPEN.get():
            if scope.conn is self.conn:
                holder = scope
        if holder is not self:
            # the innermost open on the connection holds it; its own call lands here with itself the holder
            holder.after_commit(step)
            return
        self._after_commit = (*self._after_commit, step)

    def touch_scopes(self, epochs: str, scopes: Iterable[str]) -> None:
        """raise ``last_epoch`` of ``scopes`` of the scope epochs table ``epochs`` to this transaction's highest stamp
        just before its COMMIT, when it stamped one: how a stamped write's scopes reach the restore, which finds the
        scopes changed since X by ``last_epoch`` alone (``ddl.row_epoch``). Every scope named across the transaction is
        touched once, by one statement a batch of scopes, whoever named it (the store, from the rows it sent; or
        ``ScopeEpochs.touch``).

        :param epochs: the scope epochs table, as the transaction's connection names it
        :ptype epochs: str
        :param scopes: the scopes
        :ptype scopes: Iterable[str]
        :return: nothing
        :rtype: None
        """
        named = frozenset(scopes)
        if not named:
            return
        held = self._touched.get(epochs, frozenset())
        if named <= held:
            return
        self._touched = MappingProxyType({**self._touched, epochs: held | named})

    def take_lane(self, epochs: str, marks: str) -> None:
        """record that this transaction's data writes took their turn in a lane of the scope epochs table ``epochs``
        (``ScopeEpochs.touch(..., lane=...)``): every scope touched there (:meth:`touch_scopes`) has ``last_epoch``
        raised on the lane's mark of it, ``marks + scope``, never on the scope's own row. One lane a table a transaction.

        :param epochs: the scope epochs table, as the transaction's connection names it
        :ptype epochs: str
        :param marks: the prefix of the lane's marks (``*lane:<name>|``)
        :ptype marks: str
        :return: nothing
        :rtype: None
        :raises ValueError: when the transaction already took another lane's turn in ``epochs``
        """
        taken = self._lanes.get(epochs)
        if taken is not None and taken != marks:
            raise ValueError(
                f"a transaction's data writes took their turn in one lane of {epochs} ({taken!r}), not {marks!r}: its "
                "stamps land on one lane's marks"
            )
        self._lanes = MappingProxyType({**self._lanes, epochs: marks})

    def _take_stamped_scopes(self, touched: StampedScopes) -> None:
        """take one stamped write's scopes and stamps, read off its rows by the store (``stamped_send``): its scopes to
        touch, and its stamps into the transaction's lowest and highest, which its age and its touch are measured by.

        :param touched: the write's scopes and stamps
        :ptype touched: StampedScopes
        :return: nothing
        :rtype: None
        """
        self.touch_scopes(touched.epochs, touched.scopes)
        self._s_min = touched.s_min if self._s_min is None else min(self._s_min, touched.s_min)
        self._s_max = touched.s_max if self._s_max is None else max(self._s_max, touched.s_max)

    async def _touch_scopes(self, s_max: int) -> None:
        """touch every scope this transaction's stamped writes named with ``s_max`` (:meth:`touch_scopes`), on its
        connection, just before its COMMIT: one statement a batch of scopes, the scopes in order.

        :param s_max: the highest stamp the transaction wrote
        :ptype s_max: int
        :return: nothing
        :rtype: None
        """
        for epochs, scopes in sorted(self._touched.items()):
            marks = self._lanes.get(epochs)
            ordered = sorted(scopes if marks is None else {s if s.startswith(marks) else marks + s for s in scopes})
            quoted = quote_identifier(epochs)
            for start in range(0, len(ordered), _TOUCH_BATCH):
                batch = ordered[start : start + _TOUCH_BATCH]
                await self.conn.execute(touch_last_epoch_sql(quoted), s_max, batch)

    async def _ready_to_commit(self) -> None:
        """refuse a commit older than W, touch the scopes its stamped writes named (:meth:`touch_scopes`), then run the
        steps owed before the COMMIT (:meth:`before_commit`).

        :return: nothing
        :rtype: None
        :raises TransactionTooOldError: when the transaction's first stamp is older than
            :data:`~threetears.core.ddl.row_epoch.MAX_TRANSACTION_AGE_MS`
        """
        if self._s_min is None or self._s_max is None:
            return
        age = wall_clock_ms() - epoch_wall_ms(self._s_min)
        if age > MAX_TRANSACTION_AGE_MS:
            # WHY: a restore reads back by M = W + A + S from the keeper's mark; a row committed older than W could sit
            # below that floor and be missed (design-append-only-l3.md, decision 3)
            raise TransactionTooOldError(
                f"this transaction's first row epoch is {age} ms old, past the {MAX_TRANSACTION_AGE_MS} ms a "
                "transaction may run: its commit is refused and it is rolled back. Write in smaller transactions"
            )
        steps, s_max = self._before_commit, self._s_max
        await self._touch_scopes(s_max)
        for step in steps:
            await step(self.conn, s_max)

    def enroll_prefixes(
        self,
        collection: _PrefixSettling,
        prefixes: Sequence[Mapping[str, str]],
        *,
        marker_epoch: int | None = None,
    ) -> None:
        """record that ``collection`` deleted every row of ``prefixes`` in this transaction, to be settled by those
        prefixes when it ends: the table's caches dropped and its generation advanced once, its epoch naming the
        prefixes (a follower reads each as a key range), never a key at a time.

        **One kind of write a table a transaction**, but for a versioned table's run markers. A table whose prefixes
        this transaction deletes takes no keyed write in it, before or after, and the reverse: its commit is recorded as
        ONE epoch, which names either rows or prefixes. Write the table's new rows in a transaction of their own.

        A versioned table's run markers (``marker_epoch``) may be followed by appends of the table in the same
        transaction (:meth:`enroll_all`), never preceded: a marker after the transaction's own rows would hide them. The
        commit is then recorded as one epoch naming the markers' prefixes and the prefixes the rows fall in, settled
        once (:meth:`_settle`).

        :param collection: the collection that deleted them
        :ptype collection: _PrefixSettling
        :param prefixes: each prefix, the key's leading columns and their values as text
        :ptype prefixes: Sequence[Mapping[str, str]]
        :param marker_epoch: for a versioned table, the epoch its run markers carry; None for a delete
        :ptype marker_epoch: int | None
        :return: nothing
        :rtype: None
        :raises ValueError: when the transaction wrote keyed rows of the table, or its writes were marked done
        """
        self._note_write()
        self._refuse_done(collection.table_name)
        table = collection.table_name
        if any(enrolled.table_name == table for chunk in self._enrolled for enrolled, _, _ in chunk):
            raise ValueError(_mixed_writes(table) if marker_epoch is None else _marker_after_rows(table))
        if marker_epoch is not None:
            newest = max(marker_epoch, self._marker_epochs.get(table, marker_epoch))
            self._marker_epochs = MappingProxyType({**self._marker_epochs, table: newest})
        reaches = self._reaches
        at = next((index for index, (each, _) in enumerate(reaches) if each.table_name == table), None)
        owner, held = (collection, ()) if at is None else reaches[at]
        kept = list(held)
        # function-local: each prefix kept, by its items, so a repeat is found in one look, never a walk of ``kept``
        # (a whole load's 3,734 prefixes held the loop 0.13 s by the walk, H-9)
        seen = {frozenset(each.items()) for each in kept}
        for prefix in prefixes:
            named = dict(prefix)
            items = frozenset(named.items())
            if items not in seen:
                seen.add(items)
                kept.append(named)
        entry = (owner, tuple(kept))
        self._reaches = (*reaches, entry) if at is None else (*reaches[:at], entry, *reaches[at + 1 :])

    def enroll_reset(self, collection: _ResetSettling, *, marker_epoch: int) -> None:
        """record that ``collection`` reset its versioned table in this transaction (its reset marker at
        ``marker_epoch``), to be settled whole, as a reset, when it ends: every cache drops the table and every
        follower reads it again as on a first start, the rows the transaction appends after the marker among them.

        As a run marker is, a reset marker may be followed by appends of the table in the same transaction
        (:meth:`enroll_all`, each stamped newer than the marker, so none is hidden), never preceded: a marker after the
        transaction's own rows would hide them. Those rows are settled by the reset, never key by key. A table that opts
        in to delta files owes a file like any commit (:meth:`record_reset`): the clear, then those rows, and the reset's
        record names it, so a reader following changes by key applies the reset as it applies any change (study of
        unknown keys, 2026-12-02, cause 2: a reset's record named no file, and every reader met "keys unknown" there).

        :param collection: the collection that reset it
        :ptype collection: _ResetSettling
        :param marker_epoch: the epoch its reset marker carries
        :ptype marker_epoch: int
        :return: nothing
        :rtype: None
        :raises ValueError: when the transaction already wrote rows of the table, or its writes were marked done
        """
        self._note_write()
        self._refuse_done(collection.table_name)
        table = collection.table_name
        if any(enrolled.table_name == table for chunk in self._enrolled for enrolled, _, _ in chunk):
            raise ValueError(_marker_after_rows(table))
        newest = max(marker_epoch, self._marker_epochs.get(table, marker_epoch))
        self._marker_epochs = MappingProxyType({**self._marker_epochs, table: newest})
        if all(each.table_name != table for each in self._resets):
            self._resets = (*self._resets, collection)

    def _note_write(self) -> None:
        """note a collection write joining this transaction, marked cleanup's when made inside ``cleanup_deleting``:
        how a transaction on a connection the L3 rail does not carry (a direct pool) is held to the rule too.

        :return: nothing
        :rtype: None
        :raises CleanupMixedWriteError: when it would mix cleanup's delete with another write (:meth:`_note_request`)
        """
        self._note_request(cleanup_delete_floor() is not None, True)

    def _note_request(self, cleanup: bool, writes: bool) -> None:
        """refuse a request that would put quiet-time cleanup's delete beside another write in this transaction, before
        it is sent (``cleanup_mix_refusal``): its commit's records then name cleanup's floor, and every copy skips them
        reading nothing, which is right only while the commit is ONLY cleanup. Told of every statement and write the L3
        rail's connection sends on this transaction (``note_sent_request``) and of every collection write joining it.

        :param cleanup: the request is marked cleanup's
        :ptype cleanup: bool
        :param writes: the request writes a table
        :ptype writes: bool
        :return: nothing
        :rtype: None
        :raises CleanupMixedWriteError: when the transaction already made the other kind of write
        """
        # told on the outermost transaction alone: it holds the sink, and every write joins it (join)
        refusal = cleanup_mix_refusal(cleanup=cleanup, writes=writes, cleaned=self._cleaned, wrote=self._wrote_other)
        if refusal is not None:
            raise CleanupMixedWriteError(refusal)
        if cleanup:
            self._cleaned = True
        elif writes:
            self._wrote_other = True

    def _refuse_keyed_beside_prefixes(self, tables: Iterable[str], *, epoch: int | None = None) -> None:
        """refuse a keyed write of a table whose prefixes this transaction deleted (:meth:`enroll_prefixes`), but for
        an append of a versioned table stamped newer than its run markers (:meth:`enroll_all`).

        :param tables: the tables the keyed write names
        :ptype tables: Iterable[str]
        :param epoch: the epoch the write's rows carry, for a versioned table's append; None for any other write
        :ptype epoch: int | None
        :return: nothing
        :rtype: None
        :raises ValueError: when one of them had prefixes deleted, and the write is no append stamped after its markers
        """
        cleared = {collection.table_name for collection, _ in self._reaches}
        cleared |= {collection.table_name for collection in self._resets}
        for table in tables:
            if table not in cleared:
                continue
            marker = self._marker_epochs.get(table)
            if marker is None or epoch is None:
                raise ValueError(_mixed_writes(table))
            if epoch <= marker:
                raise ValueError(_rows_before_marker(table, epoch, marker))

    def restate(self, collection: BaseCollection[Any], entity_id: Any, *, row: dict[str, Any]) -> None:
        """replace the row ``collection``'s latest enrollment of ``entity_id`` carries, once the write knows it as stored.

        A write enrolls before it writes, with the row as sent. A write that read its row back
        restates it, so the eviction's broadcast takes its invalidation columns from the row as
        stored. A key not enrolled is left alone.

        :param collection: the collection that wrote the row
        :ptype collection: BaseCollection
        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param row: the row as stored
        :ptype row: dict[str, Any]
        :return: nothing
        :rtype: None
        """
        self._restated = with_chunk(
            self._restated, ((self._enrolled_count, collection, MappingProxyType({entity_id: row})),)
        )

    def restate_many(
        self,
        collection: BaseCollection[Any],
        rows: Mapping[Any, dict[str, Any]],
        turns: LoopTurns | None = None,
        *,
        owned: bool = False,
    ) -> None:
        """:meth:`restate` each key of ``rows`` with its row, in one pass over the enrollments.

        Recorded here, on the loop, as one restatement replaced whole into the transaction's; it is laid over the
        enrollments when they are read (:func:`_enrollments`), off the loop for a large transaction: a bulk delete of
        5,000 rows restated a key at a time took about a second and a half, and 33,786 keys restated in one pass held
        the loop 2.6 ms (2026-11-16). It covers the enrollments made before the call: one a later write makes keeps its
        own row.

        :param collection: the collection that enrolled them
        :ptype collection: BaseCollection[Any]
        :param rows: each key, as enrolled, onto the row it now names
        :ptype rows: Mapping[Any, dict[str, Any]]
        :param turns: turns with the caller's loop while ``rows`` is copied (:func:`~threetears.core.loop_turns.stepped`);
            None to copy it in one call
        :ptype turns: LoopTurns | None
        :param owned: ``rows`` is a dict the caller made for this call and hands over, kept as it is and never copied:
            33,786 keys copied on the loop held it 0.8 ms of a bulk delete's 1.3 ms turn (a 10-core Apple host,
            2026-12-19); the caller neither reads nor changes it after
        :ptype owned: bool
        :return: nothing
        :rtype: None
        """
        held = (
            rows
            if owned and type(rows) is dict
            else dict(rows.items() if turns is None else stepped(rows.items(), turns))
        )
        # the dict itself, never a proxy over it: the settle empties it off the loop once it is laid over the
        # enrollments (_released), and a proxy's dict cannot be emptied. Nothing reads it but _enrollments
        self._restated = with_chunk(self._restated, ((self._enrolled_count, collection, held),))

    async def __aenter__(self) -> CallerTransaction:
        """open the transaction and make it findable from the writes that join it.

        :return: this transaction
        :rtype: CallerTransaction
        """
        self._outermost = CallerTransaction.enclosing(self.conn)
        transaction = self.conn.transaction(**self._options)
        await transaction.__aenter__()
        self._transaction = transaction
        self._token = _OPEN.set((*_OPEN.get(), self))
        if self._outermost is None:
            # the store hands every stamped write made on this connection its scopes here, before it is sent
            self._touch_token = holding_touched_scopes(self.conn, self._take_stamped_scopes)
            # and tells it of every statement and write it sends, so a cleanup delete never shares a commit
            self._request_token = holding_sent_requests(self.conn, self._note_request)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        """end the transaction, then -- outermost only -- evict every key its writes touched.

        The eviction runs however the transaction ended, a failed commit included, and runs to
        completion even when the caller is cancelled meanwhile: an eviction left half done leaves
        exactly the stale row it exists to remove.

        :param exc_type: the exception type the body raised, or ``None``
        :ptype exc_type: type[BaseException] | None
        :param exc: the exception the body raised, or ``None``
        :ptype exc: BaseException | None
        :param traceback: its traceback, or ``None``
        :ptype traceback: TracebackType | None
        :return: whatever the connection's transaction returned, so it may suppress as it would alone
        :rtype: bool
        :raises GenerationUnavailableError: when the transaction ended cleanly and a collection
            switched on to carry a write generation could not advance it. Every row was still
            evicted and broadcast. A body or a commit that raised keeps its own error
        :raises DeltaFileRefusedError: when a table that opts in to delta files cannot have its file saved before
            the commit; the transaction was rolled back
        :raises ValueError: when a table marked done (``last=True``) was written after its mark
        """
        if self._outermost is None and exc_type is None:
            # saved before the commit, so every committed version has its file; a save that fails ends the
            # transaction as a body that raised does, rolled back and settled, and its error is the caller's. A
            # commit older than W, or a step owed before it that fails, ends it the same way
            try:
                await self._ready_to_commit()
                # the tables never marked done saved here, as before; then every save started at a done mark awaited
                # (each ran beside the requests after its mark), so the COMMIT is sent only once every file exists
                self._saved_delta_files = MappingProxyType(await self._save_delta_files())
                await self._await_started()
            except BaseException as error:  # prawduct:allow prawduct/broad-except -- the commit is refused: rolled back and settled, then re-raised
                await self._end(type(error), error, error.__traceback__)
                raise
            finally:
                self._deltas = MappingProxyType({})
        suppressed, generation_failure = await self._end(exc_type, exc, traceback)
        if generation_failure is not None and exc_type is None:
            raise generation_failure
        return suppressed

    async def _await_started(self) -> None:
        """wait for every save started at a done mark (:meth:`_finish`), and take their files into
        :attr:`delta_files` and their rows' states into the commit's. Waits without cancelling them: a caller
        cancelled meanwhile leaves them to :meth:`_end`, which waits for them shielded.

        :return: nothing
        :rtype: None
        :raises DeltaFileRefusedError: as :meth:`_save_delta_files`, for the first save that failed (left to
            :meth:`_end`)
        :raises OSError: when a file cannot be written
        """
        started = self._started
        if not started:
            return
        await asyncio.wait(started.values())
        for task in started.values():
            failure = task.exception()
            if failure is not None:
                raise failure
        files: dict[str, str] = {}
        states: list[frozenset[str] | None] = []
        for task in started.values():
            saved, named = task.result()
            if saved:
                files.update(saved)
                states.append(named)
        late = self._saved_delta_files
        if late:
            # the states of the files saved at the end (_save_delta_files), None when any one's cannot be told
            states.append(self._states)
        told = [named for named in states if named is not None]
        # every file's states told, or the commit's scopes are not marked complete (decision 54 (c))
        self._states = frozenset(chain.from_iterable(told)) if told and len(told) == len(states) else None
        self._early_files = tuple(files.values())
        self._saved_delta_files = MappingProxyType({**files, **late})
        self._started = MappingProxyType({})

    async def _end(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> tuple[bool, GenerationUnavailableError | None]:
        """end the connection's transaction as the body ended, then -- outermost only -- settle every key its writes
        touched.

        :param exc_type: the exception type the body raised, or ``None``
        :ptype exc_type: type[BaseException] | None
        :param exc: the exception the body raised, or ``None``
        :ptype exc: BaseException | None
        :param traceback: its traceback, or ``None``
        :ptype traceback: TracebackType | None
        :return: whether the connection's transaction suppressed the exception, and the first failure to advance a
            write generation
        :rtype: tuple[bool, GenerationUnavailableError | None]
        """
        generation_failure: GenerationUnavailableError | None = None
        # a commit names its delta files: its l3.tx.commit carries them to the broker that writes its epoch records,
        # and an advance this process records itself names them. Only a commit that landed: a record naming the file
        # of a commit that failed would hand every copy rows L3 never took
        files: Mapping[str, str] = self._saved_delta_files if exc_type is None else MappingProxyType({})
        # the states only a commit with a delta file names, bounded: one too wide names none (decision 31); marked
        # complete only when read off its files' rows (decision 54 (c))
        scopes = _commit_scopes(self._scopes, self._states) if files else []
        # the commit's lowest row epoch: its l3.tx.commit carries it, and every epoch record of it names it (s_min)
        s_min = self._s_min if exc_type is None else None
        # and its highest: with s_min the bracket every row it wrote is stamped in (EpochChange.s_max), which the
        # durable list of delta files keeps so a lost file is rebuilt by an epoch range at any age (plan T9)
        s_max = self._s_max if exc_type is None and s_min is not None else None
        landed = False
        # whether the COMMIT (or RELEASE) may have landed: sent, and answered or never answered (after_commit)
        heard = False
        after, self._after_commit = self._after_commit, ()
        # the broker's reply to the commit replaces this task's record of its generations; a direct pool's commit
        # leaves it, so a record that did not change since names nothing of this commit's
        before = committed_generations_record()
        try:
            with (
                naming_delta_files(files),
                # only beside the files that clear them: a commit that saved none names none
                naming_copy_prefixes(self._copy_named if files else {}),
                naming_commit_scopes(scopes),
                naming_commit_s_min(s_min),
                naming_commit_s_max(s_max),
            ):
                suppressed = await self._transaction.__aexit__(exc_type, exc, traceback)
            landed = True
        except BaseException as error:  # prawduct:allow prawduct/broad-except -- its outcome noted, then re-raised
            heard = exc_type is None and not outcome_known(error)
            raise
        finally:
            heard = heard or (landed and exc_type is None)
            if self._saved_delta_files:
                # a commit that did not land leaves its files orphans, the only files the fold's sweep removes
                OWN_DELTA_SAVES.settled(list(self._saved_delta_files.values()), landed=landed and exc_type is None)
            if self._request_token is not None:
                releasing_sent_requests(self._request_token)
                self._request_token = None
            if self._touch_token is not None:
                releasing_touched_scopes(self._touch_token)
                self._touch_token = None
            if self._token is not None:
                _OPEN.reset(self._token)
                self._token = None
            if self._outermost is not None and landed and exc_type is None and after:
                # a released savepoint's steps are its enclosing transaction's (the innermost still open on the
                # connection, now this one has left), run or dropped as that one ends
                for step in after:
                    self._outermost.after_commit(step)
            if self._outermost is None:
                # the broker's tokens for this commit, read before the settle: a collection that advances nothing
                # itself (its table advanced by the broker's trigger) stamps the keys it tells a copy with its table's,
                # so the copy merges them from the commit's delta file and reads none from L3 (named_commit_generation)
                replied = reply_generations_since(before) if landed and exc_type is None else {}
                outcome = _commit_outcome(body_raised=exc_type is not None, landed=landed, heard=heard)
                naming = _SettleNaming(
                    files=files if landed else {},
                    scopes=scopes if landed else [],
                    s_min=s_min if landed else None,
                    s_max=s_max if landed else None,
                    generations=replied,
                    outcome=outcome,
                )
                # the saves started at done marks and never awaited (the body raised or was cancelled, or a step before
                # the COMMIT failed), and every file of a commit known not to have landed: no record can name them, so
                # each is waited for and removed at once (design-delta-save-overlaps-the-copy.md, question 3); a
                # commit in doubt keeps its files, as before
                started, self._started = self._started, MappingProxyType({})
                self._early_files = ()
                unlanded = tuple(self._saved_delta_files.values()) if outcome is CommitOutcome.NOT_LANDED else ()
                generation_failure, advanced = await asyncio.shield(
                    self._ended(
                        naming,
                        committed=exc_type is None,
                        after=after if heard else (),
                        started=tuple(started.values()),
                        unlanded=unlanded,
                    )
                )
                if landed and exc_type is None:
                    self._committed_generations = MappingProxyType({**replied, **advanced})
        return bool(suppressed), generation_failure

    async def _save_delta_files(self) -> dict[str, str]:
        """save each delta file this transaction owes, before its commit, and name them.

        :return: table -> its file's name under the delta files' directory; empty when no table written opts in
        :rtype: dict[str, str]
        :raises DeltaFileRefusedError: when a table that opts in cannot have its file: a key or a key prefix enrolled
            that no write recorded, or no delta files directory configured
        :raises OSError: when a file cannot be written
        """
        # frozen as handed over: a thread counts them while the loop runs on, and never sees a list the loop changes
        enrolled = tuple(chain.from_iterable(self._enrolled))
        reaches = self._reaches
        deltas = self._deltas
        # a table reset in the transaction owes its file like any commit: the clear, then the rows appended after it
        resets = frozenset(collection.table_name for collection in self._resets if collection.writes_delta_files)
        copy_only = self._copy_only
        copied = {table: held.added for table, held in copy_only.items()}
        # the counts below, and the save, take only the tables whose file did not start at a done mark (_finish):
        # each of those was checked and is saved on its own, in its task. The few tables' maps are narrowed here; the
        # enrollments where they are counted (on a thread for a large commit). The copy-only reach below still reads
        # every table's
        early = frozenset(self._started)
        counted_reaches, counted_deltas, counted_resets, counted_copied = reaches, deltas, resets, copied
        if early:
            counted_reaches = tuple(reach for reach in reaches if reach[0].table_name not in early)
            counted_deltas = MappingProxyType({table: delta for table, delta in deltas.items() if table not in early})
            counted_resets = resets - early
            counted_copied = {table: added for table, added in copied.items() if table not in early}
        args = (early, enrolled, counted_reaches, counted_deltas, counted_resets, counted_copied)
        if not counted_deltas and len(enrolled) < _SETTLE_OFF_LOOP_ROWS:
            owed = _owed_beside(*args)[0] if early else _owed_deltas(*args[1:])
        elif not counted_deltas and not enrolled:
            owed = {}
        else:
            # a key a row of a commit of 33,786 rows: counted off the loop, as settling groups them, and the states its
            # rows are of read there too
            owed, self._states = await asyncio.to_thread(_owed_beside, *args)
        if copy_only:
            # the reach of each such table's own writes, named with the commit (COPY_PREFIXES_FIELD): one pass over the
            # enrollments, off the loop for a large commit as the count above is
            self._copy_named = MappingProxyType(
                _copy_entries(enrolled, reaches, copy_only, resets)
                if len(enrolled) < _SETTLE_OFF_LOOP_ROWS
                else await asyncio.to_thread(_copy_entries, enrolled, reaches, copy_only, resets)
            )
        # its highest row epoch stamps its copy-only clears (save_delta_files): known here, after _ready_to_commit
        # touched its scopes with it, and no write of the transaction comes after
        if not owed:
            return {}
        return await _save_owed(owed, write_id=self._files_write_id(), s_max=self._s_max)

    async def _ended(
        self,
        naming: _SettleNaming,
        *,
        committed: bool,
        after: Sequence[Callable[[], Awaitable[None]]],
        started: Sequence[asyncio.Task[tuple[dict[str, str], frozenset[str] | None]]],
        unlanded: Sequence[str],
    ) -> tuple[GenerationUnavailableError | None, Mapping[str, str]]:
        """the end's shielded work: wait for every save still running from a done mark, remove the files no record
        can name, then :meth:`_settle_named`. One shielded task, so a caller cancelled meanwhile leaves none of it
        half done: a save left running would write a file after its names were settled.

        :param naming: as :meth:`_settle_named`
        :ptype naming: _SettleNaming
        :param committed: as :meth:`_settle_named`
        :ptype committed: bool
        :param after: as :meth:`_settle_named`
        :ptype after: Sequence[Callable[[], Awaitable[None]]]
        :param started: the saves started at done marks and not yet awaited
        :ptype started: Sequence[asyncio.Task]
        :param unlanded: the files of a commit known not to have landed, already settled not landed
        :ptype unlanded: Sequence[str]
        :return: as :meth:`_settle_named`
        :rtype: tuple[GenerationUnavailableError | None, Mapping[str, str]]
        """
        await _drop_unlanded(started, unlanded)
        return await self._settle_named(naming, committed=committed, after=after)

    async def _settle_named(
        self, naming: _SettleNaming, *, committed: bool, after: Sequence[Callable[[], Awaitable[None]]]
    ) -> tuple[GenerationUnavailableError | None, Mapping[str, str]]:
        """:meth:`_settle_collecting` inside the commit's naming: every record the settle and its steps write names
        the commit's files, scopes, stamps and tokens.

        WHY the naming is entered here, inside the shielded task, not around the shield: a naming reaches only while
        its block is open (``broker_generation.BlockNamed``), and a caller cancelled during the settle leaves the block
        around the shield while the shielded settle runs on; the settle's own block ends only when the settle does.

        :param naming: what the commit names
        :ptype naming: _SettleNaming
        :param committed: as :meth:`_settle`
        :ptype committed: bool
        :param after: as :meth:`_settle_collecting`
        :ptype after: Sequence[Callable[[], Awaitable[None]]]
        :return: as :meth:`_settle_collecting`
        :rtype: tuple[GenerationUnavailableError | None, Mapping[str, str]]
        """
        with (
            naming_delta_files(naming.files),
            naming_commit_scopes(naming.scopes),
            naming_commit_s_min(naming.s_min),
            naming_commit_s_max(naming.s_max),
            naming_commit_generations(naming.generations),
            naming_commit_outcome(naming.outcome),
        ):
            return await self._settle_collecting(committed=committed, after=after)

    async def _settle_collecting(
        self, *, committed: bool, after: Sequence[Callable[[], Awaitable[None]]] = ()
    ) -> tuple[GenerationUnavailableError | None, Mapping[str, str]]:
        """:meth:`_settle`, then each of ``after`` (:meth:`after_commit`), collecting the token each advance they make
        writes, by table: the collector is this task's own (the shielded settle's), and the caller gets a read-only copy
        back, never a dict the settle fills.

        :param committed: as :meth:`_settle`
        :ptype committed: bool
        :param after: the steps owed once the commit landed or went unanswered; empty after a rollback
        :ptype after: Sequence[Callable[[], Awaitable[None]]]
        :return: the first failure to advance, and table -> the token its advance wrote
        :rtype: tuple[GenerationUnavailableError | None, Mapping[str, str]]
        """
        advanced: dict[str, str] = {}
        with collecting_advanced_generations(advanced):
            failure = await self._settle(committed=committed)
            for step in after:
                try:
                    await step()
                except GenerationUnavailableError as exc:
                    # logged where the advance failed; the step's caches were dropped
                    if failure is None:
                        failure = exc
        return failure, MappingProxyType(dict(advanced))

    async def _settle(self, *, committed: bool) -> GenerationUnavailableError | None:
        """evict every key a write joined to this transaction touched, from L1 and L2, and broadcast it.

        One call per collection, and one advance per table: when two collection instances of one
        table wrote rows, the first to advance does so for the rows of both (:class:`SharedAdvance`),
        so every broadcast names the same advance and the same count. One collection's failed advance
        does not stop the next collection's rows being settled.

        :param committed: whether the body finished without raising, for the log; the commit itself
            may still have failed, and the eviction is the same either way
        :ptype committed: bool
        :return: the first failure to advance a write generation, for the caller to raise; ``None``
            when every advance that was owed was made
        :rtype: GenerationUnavailableError | None
        """
        chunks, restated, reaches, count = self._enrolled, self._restated, self._reaches, self._enrolled_count
        resets = self._resets
        copy_only = self._copy_only
        marked = _with_copy_shapes(_marked_shapes(reaches, self._marker_epochs, resets), copy_only)
        self._enrolled, self._restated, self._reaches, self._enrolled_count = (), (), (), 0
        self._resets = ()
        self._marker_epochs = MappingProxyType({})
        self._copy_only, self._copy_named = MappingProxyType({}), MappingProxyType({})
        if count < _SETTLE_OFF_LOOP_ROWS:
            enrolled, by_collection, shared, beside = _grouped_enrollments(chunks, restated, None, marked)
        else:
            # a commit of 33,786 rows held the loop 41-71 ms here grouping its keys and building a change record
            # a key (the WD2 bench, 2026-11-16, 179 columns, save_rows and save_arrow alike); on a thread the loop
            # is handed a turn every half millisecond (LoopTurns). Pure work over this transaction's own list, awaited
            # before anything is settled, so the order every cache hears its keys in is unchanged
            # handed in a list the thread takes them from: the thread pool keeps a call's arguments until its thread
            # next runs, and on a busy host that was after the settle had let go of the rows, so the enrollments were
            # freed there whole, 80-100 ms of the interpreter lock (2026-12-02)
            handed: list[tuple[Sequence[tuple[_Enrollment, ...]], Sequence[tuple[_Restatement, ...]]]] = [
                (chunks, restated)
            ]
            enrolled, by_collection, shared, beside = await asyncio.to_thread(
                _grouped_enrollments_taken, handed, asyncio.get_running_loop(), marked
            )
        # the chunks no longer hold the rows alone: the enrollments do, freed off the loop below (_released). What the
        # chunks and restatements hold alone (each restated key, each enrollment a restatement replaced) is freed there
        # too: dropped here, or by the thread that grouped them, it was freed in one stretch
        laid: list[list[Any] | dict[Any, Any]] = []
        if count >= _SETTLE_OFF_LOOP_ROWS:
            laid = [list(chain.from_iterable(chunks))]
            laid += [rows for _, _, rows in chain.from_iterable(restated) if isinstance(rows, dict)]
        del chunks, restated
        sharing = _SHARED.set(shared)
        try:
            failure = await self._settle_each(by_collection)
        finally:
            _SHARED.reset(sharing)
        reset = frozenset(collection.table_name for collection in resets)
        for resetting in resets:
            try:
                # a table reset in the transaction is settled once, whole, as a reset: its run markers' prefixes and
                # the rows appended after its marker are all within it
                await resetting.settle_reset()
            except GenerationUnavailableError as exc:
                # logged where the advance failed; the table's caches were dropped
                if failure is None:
                    failure = exc
        settled: dict[str, list[dict[str, str]]] = {}
        # the copy prefixes of each table the commit's files clear them in (named only once the commit landed): a
        # commit that did not land names none, and its tables are settled by their reach alone
        files = named_delta_files()
        copying = {table: held.prefixes for table, held in copy_only.items() if table not in reset and table in files}
        prefix_settlers: list[tuple[_PrefixSettling | _CopyClearing, Sequence[Mapping[str, str]]]] = [
            (collection, prefixes) for collection, prefixes in reaches if collection.table_name not in reset
        ]
        # a table named copy prefixes of and deleted by no prefix is settled by its rows' reach alone, as rows beside
        # run markers are; one it wrote nothing of (its commit was refused) has nothing to settle
        held_tables = {collection.table_name for collection, _ in reaches}
        prefix_settlers += [
            (held.collection, ())
            for table, held in copy_only.items()
            if table not in reset and table not in held_tables
        ]
        for collection, prefixes in prefix_settlers:
            reach = _with_rows_reach(collection, prefixes, beside.reach.get(collection.table_name, ()))
            if not reach:
                continue
            settled[collection.table_name] = reach
            copied = copying.get(collection.table_name)
            try:
                # a versioned table appended to beside its run markers is settled here once, by the markers' prefixes
                # and its rows': one epoch of the table, as the broker records the commit; a table the commit dropped
                # prefixes of from the copy only names them apart on that one epoch (EpochChange.copy_prefixes)
                if copied:
                    await cast("_CopyClearing", collection).settle_prefixes(reach, copy_prefixes=copied)
                else:
                    await collection.settle_prefixes(reach)
            except GenerationUnavailableError as exc:
                # logged where the advance failed; the table's caches were dropped
                if failure is None:
                    failure = exc
        settling = {id(collection) for collection, _ in prefix_settlers} | {id(collection) for collection in resets}
        for writer in beside.writers:
            if id(writer) in settling:
                continue
            if writer.table_name in reset:
                # another instance that appended beside the reset marker: the reset's record drops the table from
                # every instance the registry holds; one it does not hold hears no record, so drops its own here
                registry = writer.registry
                if registry is None or registry.get_collection(writer.table_name) is not writer:
                    writer.drop_cached_table()
            elif writer.table_name in settled:
                # another instance that appended beside the markers drops its own cached rows of the reach; the one
                # advance above is the table's
                await writer.drop_cached_prefixes(settled[writer.table_name])
        if count >= _SETTLE_OFF_LOOP_ROWS:
            # the enrollments often hold the only reference to the rows a write sent: freeing 33,786 rows of 179
            # columns at once held the loop 25 ms (save_rows, the WD2 bench); freed a slice at a time on a thread
            # the advances handed over in a list the thread takes them from: the settle keeps no reference of its own
            handing: list[Mapping[str, SharedAdvance]] = [shared]
            del shared
            await asyncio.to_thread(_released, enrolled, by_collection, handing, asyncio.get_running_loop(), laid)
        if count:
            log.debug(
                "caller transaction ended; the rows its writes touched were evicted from every cache",
                extra={"extra_data": {"rows": count, "body_completed": committed}},
            )
        return failure

    @staticmethod
    async def _settle_each(by_collection: _ByCollection) -> GenerationUnavailableError | None:
        """settle each collection's keys, in turn.

        :param by_collection: each collection with the keys it wrote and the rows it saw
        :ptype by_collection: dict[int, tuple[BaseCollection, list[Any], list[dict[str, Any] | None]]]
        :return: the first failure to advance a write generation; ``None`` when there was none
        :rtype: GenerationUnavailableError | None
        """
        failure: GenerationUnavailableError | None = None
        for collection, keys, rows in by_collection.values():
            try:
                if collection.invalidation_columns:
                    await collection.invalidate_cache_many(keys, rows=rows)
                else:
                    # the call every collection has always been given, so one that overrides it
                    # without the keyword is still settled
                    await collection.invalidate_cache_many(keys)
            except GenerationUnavailableError as exc:
                # logged where the advance failed; this collection's rows were all evicted
                if failure is None:
                    failure = exc
        return failure


def _marked_shapes(
    reaches: Sequence[tuple[_PrefixSettling, Sequence[Mapping[str, str]]]],
    marker_epochs: Mapping[str, int],
    resets: Sequence[_ResetSettling] = (),
) -> _MarkedShapes:
    """the prefix shapes of each versioned table whose run markers a transaction wrote (``marker_epochs``), each once;
    a table it reset (``resets``) names none, its rows settled by the reset alone, never by key.

    :param reaches: the key prefixes the transaction deleted, by collection
    :ptype reaches: Sequence[tuple[_PrefixSettling, Sequence[Mapping[str, str]]]]
    :param marker_epochs: the newest run marker's epoch of each such table
    :ptype marker_epochs: Mapping[str, int]
    :param resets: the collections whose tables the transaction reset
    :ptype resets: Sequence[_ResetSettling]
    :return: table -> its markers' shapes, each the leading key columns in key order
    :rtype: Mapping[str, tuple[tuple[str, ...], ...]]
    """
    shapes: dict[str, tuple[tuple[str, ...], ...]] = {collection.table_name: () for collection in resets}
    for collection, prefixes in reaches:
        if collection.table_name not in marker_epochs or any(
            each.table_name == collection.table_name for each in resets
        ):
            continue
        named = shapes.get(collection.table_name, ())
        for prefix in prefixes:
            shape = tuple(prefix)
            if shape not in named:
                named = (*named, shape)
        shapes[collection.table_name] = named
    return MappingProxyType(shapes)


def _with_rows_reach(
    collection: _PrefixSettling,
    prefixes: Sequence[Mapping[str, str]],
    rows: Sequence[tuple[tuple[str, ...], tuple[Any, ...]]],
) -> list[dict[str, str]]:
    """``prefixes``, then each prefix the rows appended beside them fall in (:func:`_beside_reach`) as text, each once.

    :param collection: the collection whose key names the prefixes' text
    :ptype collection: _PrefixSettling
    :param prefixes: the markers' prefixes, as text
    :ptype prefixes: Sequence[Mapping[str, str]]
    :param rows: each distinct (shape, values) the rows fall in
    :ptype rows: Sequence[tuple[tuple[str, ...], tuple[Any, ...]]]
    :return: the reach
    :rtype: list[dict[str, str]]
    """
    reach = [dict(prefix) for prefix in prefixes]
    for shape, values in rows:
        prefix = collection.key_prefix_of(dict(zip(shape, values, strict=True)))
        if prefix and prefix not in reach:
            reach.append(prefix)
    return reach


def _copy_shapes(copy_only: Mapping[str, _CopyOnly]) -> dict[str, tuple[tuple[str, ...], ...]]:
    """the prefix shapes of each table's copy prefixes, each once: the shapes its own rows' reach is named in.

    :param copy_only: the copy prefixes, by table
    :ptype copy_only: Mapping[str, _CopyOnly]
    :return: table -> its shapes, each the leading key columns in key order
    :rtype: dict[str, tuple[tuple[str, ...], ...]]
    """
    shapes: dict[str, tuple[tuple[str, ...], ...]] = {}
    for table, held in copy_only.items():
        named: tuple[tuple[str, ...], ...] = ()
        for prefix in held.prefixes:
            if tuple(prefix) not in named:
                named = (*named, tuple(prefix))
        shapes[table] = named
    return shapes


def _with_copy_shapes(marked: _MarkedShapes, copy_only: Mapping[str, _CopyOnly]) -> _MarkedShapes:
    """``marked``, with each table's copy prefixes' shapes added (:func:`_copy_shapes`): a table named copy prefixes of
    is settled once by its rows' reach, as rows beside run markers are, never a key at a time. A table it reset keeps
    none, as before.

    :param marked: the run markers' shapes, by table
    :ptype marked: Mapping[str, tuple[tuple[str, ...], ...]]
    :param copy_only: the copy prefixes, by table
    :ptype copy_only: Mapping[str, _CopyOnly]
    :return: the shapes, by table
    :rtype: Mapping[str, tuple[tuple[str, ...], ...]]
    """
    if not copy_only:
        return marked
    shapes = dict(marked)
    for table, named in _copy_shapes(copy_only).items():
        if table in shapes and not shapes[table]:
            # a reset table: settled whole by its reset
            continue
        held = shapes.get(table, ())
        shapes[table] = (*held, *(shape for shape in named if shape not in held))
    return MappingProxyType(shapes)


def _copy_entries(
    enrolled: Sequence[_Enrollment],
    reaches: Sequence[tuple[_PrefixSettling, Sequence[Mapping[str, str]]]],
    copy_only: Mapping[str, _CopyOnly],
    resets: frozenset[str] = frozenset(),
) -> dict[str, CopyPrefixesEntry]:
    """what a commit names of each table it dropped key prefixes of from the copy only (``COPY_PREFIXES_FIELD``): those
    prefixes, and the reach of its own writes of the table: the prefixes it deleted, then each prefix its rows fall in,
    in the copy prefixes' shapes (:func:`_beside_reach`). Pure, for a thread: one pass over the enrollments, the size
    of the commit. A table it reset is named whole by the reset, never here.

    WHY the rows' prefixes and not their keys: the table's commit is ONE record, which names rows or prefixes, never
    both, and only a record of prefixes has every copy hear the file's clears (``CollectionRegistry
    ._apply_file_prefixes``).

    :param enrolled: the transaction's enrollments
    :ptype enrolled: Sequence[_Enrollment]
    :param reaches: the key prefixes it deleted, by collection
    :ptype reaches: Sequence[tuple[_PrefixSettling, Sequence[Mapping[str, str]]]]
    :param copy_only: the copy prefixes, by table
    :ptype copy_only: Mapping[str, _CopyOnly]
    :param resets: the tables it reset
    :ptype resets: frozenset[str]
    :return: table -> its entry
    :rtype: dict[str, CopyPrefixesEntry]
    :raises DeltaFileRefusedError: when a table's writes reach no prefix (it wrote nothing of the table)
    """
    named = {table: held for table, held in copy_only.items() if table not in resets}
    if not named:
        return {}
    beside = _beside_reach(enrolled, MappingProxyType(_copy_shapes(named)))
    entries: dict[str, CopyPrefixesEntry] = {}
    for table, held in named.items():
        deleted = [
            dict(prefix) for collection, prefixes in reaches if collection.table_name == table for prefix in prefixes
        ]
        reach = _with_rows_reach(held.collection, deleted, beside.reach.get(table, ()))
        if not reach:
            raise DeltaFileRefusedError(
                f"{table}: the transaction dropped key prefixes from the copy only of a table it wrote nothing of; name "
                f"them in the commit that writes the table, whose record names the prefixes its writes reach"
            )
        entries[table] = CopyPrefixesEntry(copy=[dict(prefix) for prefix in held.prefixes], reach=reach)
    return entries


def _commit_scopes(touched: frozenset[str], states: frozenset[str] | None) -> list[str]:
    """the scopes a commit with delta files names (``COMMIT_SCOPES_FIELD``): those its writes touched, and, when its
    files' rows said every state they are of (:meth:`~threetears.core.collections.delta_files.TableDelta.named_states`),
    those states and the mark that they are complete
    (:data:`~threetears.core.collections.epoch_change.EVERY_STATE_NAMED`). Bounded whole (``recordable_scopes``): too
    many names none, never a subset.

    Why the mark only from the rows: the touched scopes are the writer's word, which nothing ties to the rows it wrote;
    a record naming fewer states than its commit wrote would leave a copy that reloads just those states with the old
    rows of the rest (decision 54 (c)).

    :param touched: the scopes the transaction's writes touched (``ScopeEpochs.touch``)
    :ptype touched: frozenset[str]
    :param states: every state its delta files' rows are of; None when any table's cannot be told
    :ptype states: frozenset[str] | None
    :return: the scopes to name; empty for none
    :rtype: list[str]
    """
    if states is None:
        return recordable_scopes(touched) or []
    return recordable_scopes(touched | states | {EVERY_STATE_NAMED}) or []


def _owed_and_states(
    enrolled: Sequence[tuple[BaseCollection[Any], Any, dict[str, Any] | None]],
    reaches: Sequence[tuple[_PrefixSettling, Sequence[Mapping[str, str]]]],
    deltas: Mapping[str, TableDelta],
    resets: frozenset[str] = frozenset(),
    copied: Mapping[str, int] = MappingProxyType({}),
) -> tuple[dict[str, TableDelta], frozenset[str] | None]:
    """:func:`_owed_deltas`, and every state the owed deltas' rows are of (None when any one's cannot be told). Pure,
    for a thread.

    :param enrolled: the transaction's enrollments
    :ptype enrolled: Sequence[tuple[BaseCollection, Any, dict[str, Any] | None]]
    :param reaches: the key prefixes it deleted, by collection
    :ptype reaches: Sequence[tuple[_PrefixSettling, Sequence[Mapping[str, str]]]]
    :param deltas: what its writes recorded, by table
    :ptype deltas: Mapping[str, TableDelta]
    :param resets: the tables it reset that opt in to delta files, each owing the clear
    :ptype resets: frozenset[str]
    :param copied: as :func:`_owed_deltas`
    :ptype copied: Mapping[str, int]
    :return: the owed deltas, and their states
    :rtype: tuple[dict[str, TableDelta], frozenset[str] | None]
    :raises DeltaFileRefusedError: as :func:`_owed_deltas`
    """
    owed = _owed_deltas(enrolled, reaches, deltas, resets, copied)
    states: frozenset[str] = frozenset()
    for delta in owed.values():
        named = delta.named_states()
        if named is None:
            return owed, None
        states |= named
    return owed, states if owed else None


def _owed_deltas(
    enrolled: Sequence[tuple[BaseCollection[Any], Any, dict[str, Any] | None]],
    reaches: Sequence[tuple[_PrefixSettling, Sequence[Mapping[str, str]]]],
    deltas: Mapping[str, TableDelta],
    resets: frozenset[str] = frozenset(),
    copied: Mapping[str, int] = MappingProxyType({}),
) -> dict[str, TableDelta]:
    """the delta each table that opts in owes a file for, checked whole: every key a write enrolled for the table is
    a row or delete marker some write recorded, and nothing was recorded that no write enrolled. Pure, for a thread.

    A table the transaction reset (``resets``, each opting in) owes one like any commit: its delta names the clear (the
    one empty prefix, :meth:`~threetears.core.collections.delta_files.TableDelta.clears_table`) and the rows appended
    after the marker, each counted as any keyed write's; its run markers' prefixes beside the reset are within the
    clear, so they are not counted. A reset recorded without its clear is refused: its record would name a file whose
    rows a reader applies over the old table.

    A table it dropped key prefixes of from the copy only (``copied``) holds them among its file's copy-only clears
    (``TableDelta.copy_prefixes``), counted beside the prefixes it deleted; such a table must also be written, or its
    record would name no reach.

    :param enrolled: the transaction's enrollments
    :ptype enrolled: Sequence[tuple[BaseCollection, Any, dict[str, Any] | None]]
    :param reaches: the key prefixes it deleted, by collection
    :ptype reaches: Sequence[tuple[_PrefixSettling, Sequence[Mapping[str, str]]]]
    :param deltas: what its writes recorded, by table
    :ptype deltas: Mapping[str, TableDelta]
    :param resets: the tables it reset that opt in to delta files, each owing the clear
    :ptype resets: frozenset[str]
    :param copied: table -> how many copy-only clears its file holds (prefixes dropped from the copy only)
        (:meth:`CallerTransaction.record_copy_only_prefixes`)
    :ptype copied: Mapping[str, int]
    :return: table -> its delta, for each table that opts in
    :rtype: dict[str, TableDelta]
    :raises DeltaFileRefusedError: when a table that opts in is not wholly recorded, or a table is named copy prefixes
        of and not written
    """
    for table in sorted(resets):
        # the clear first; a run deleted after it, stamped newer, may follow it (TableDelta.clears, 2026-12-05)
        if table not in deltas or deltas[table].prefixes[:1] != ({},):
            raise DeltaFileRefusedError(
                f"{table}: the transaction reset a table that opts in to delta files and did not record the clear for "
                f"its file (record_reset); refused rather than committed with a file a reader would apply over the "
                f"old table"
            )
    if resets:
        # a reset's run markers beside it are within its clear: the file names the clear, and a run's prefix only where
        # its stamp is newer than the reset's (TableDelta.clears), so their count is not checked
        reaches = [reach for reach in reaches if reach[0].table_name not in resets]
    # counted, as keys are: an enrolled prefix is its values as text (str), a recorded one as a key names them
    # (prefix_text), and the two spell a time differently; each holds a prefix once
    reached: dict[str, int] = {}
    for collection, prefixes in reaches:
        if collection.writes_delta_files:
            reached[collection.table_name] = reached.get(collection.table_name, 0) + len(prefixes)
    counts = Counter(collection.table_name for collection, _, _ in enrolled if collection.writes_delta_files)
    unwritten = sorted(
        table for table in copied if table not in counts and table not in reached and table not in resets
    )
    if unwritten:
        raise DeltaFileRefusedError(
            f"{unwritten}: the transaction dropped key prefixes from the copy only of a table it wrote nothing of; name "
            f"them in the commit that writes the table (the one whose rows make them obsolete), whose record names the "
            f"prefixes its writes reach"
        )
    expected = {table: reached.get(table, 0) + copied.get(table, 0) for table in (*reached, *copied)}
    for table in resets:
        # a reset's clear holds every prefix it deleted (checked above); one dropped from the copy beside it is a
        # copy-only clear of its file, applied after the rows the reset's transaction wrote
        expected.pop(table, None)
    for table, count in expected.items():
        # the prefixes it deleted, then those it dropped from the copy only (applied after its rows), each counted
        recorded = len(deltas[table].prefixes) + len(deltas[table].copy_prefixes) if table in deltas else 0
        if recorded != count:
            raise DeltaFileRefusedError(
                f"{table}: the transaction deleted {count} key prefixes of a table that opts in to delta files and "
                f"recorded {recorded} for its file (record_prefixes); refused rather than committed without them"
            )
    for table, count in counts.items():
        recorded = deltas[table].entries if table in deltas else 0
        if recorded != count:
            raise DeltaFileRefusedError(
                f"{table}: the transaction wrote {count} keys of a table that opts in to delta files and recorded "
                f"{recorded} for its file; a write that records none is refused rather than committed without them"
            )
    unenrolled = sorted(set(deltas) - set(counts) - set(reached) - resets)
    if unenrolled:
        raise DeltaFileRefusedError(
            f"{unenrolled}: rows were recorded for a delta file that no write enrolled, a write that would reach L3 "
            f"without settling its keys; it is refused"
        )
    return {table: deltas[table] for table in (*counts, *reached, *sorted(resets))}


async def save_delta_files(
    deltas: Mapping[str, TableDelta], *, version: int | None, s_max: int | None = None
) -> dict[str, str]:
    """save each table's delta file before the commit that wrote it, one write id for them all, in a worker process
    (:func:`~threetears.core.collections.delta_save.save_in_worker`).

    The one way a write saves its files: a caller's transaction (:class:`CallerTransaction`) and a load from files
    (:meth:`~threetears.core.collections.schema_backed.SchemaBackedCollection.load_files`) alike.

    :param deltas: table -> what the write wrote to it
    :ptype deltas: Mapping[str, TableDelta]
    :param version: the write's version (``ScopeEpochs.begin``), which names the files (decision 53: a full covers
        every file below a version, exactly); None names them in the older, unversioned form, which a recovery always
        reads (decision 53's expand step). Required, no default: a writer under a lease says its version at the call
    :ptype version: int | None
    :param s_max: the write's highest row epoch: a transaction's ``s_max`` (the one its record names and its scopes'
        ``last_epoch`` is raised to), a load's row constant. The stamp of every copy-only clear of a table whose writer
        stamps (:meth:`~threetears.core.collections.delta_files.TableDelta.stamp_copy_clears`); None for a write that
        stamped no row, whose copy-only clears then stay unstamped and whose file claims no stamps
    :ptype s_max: int | None
    :return: table -> its file's name under the delta files' directory, as the commit's epoch record names it
    :rtype: dict[str, str]
    :raises DeltaFileRefusedError: when no delta files directory is configured
    :raises OSError: when a file cannot be written
    """
    if not deltas:
        return {}
    write_id = uuid.uuid7().hex if version is None else versioned_write_id(version, uuid.uuid7().hex)
    return await _save_owed(deltas, write_id=write_id, s_max=s_max)


async def _save_owed(deltas: Mapping[str, TableDelta], *, write_id: str, s_max: int | None) -> dict[str, str]:
    """:func:`save_delta_files` under a write id already minted: a transaction's one id for all its files, whether
    saved at a done mark (:func:`_save_done`) or at its end.

    :param deltas: table -> what the write wrote to it
    :ptype deltas: Mapping[str, TableDelta]
    :param write_id: the write's id
    :ptype write_id: str
    :param s_max: as :func:`save_delta_files`
    :ptype s_max: int | None
    :return: as :func:`save_delta_files`
    :rtype: dict[str, str]
    :raises DeltaFileRefusedError: when no delta files directory is configured
    :raises OSError: when a file cannot be written
    """
    if not deltas:
        return {}
    root = delta_files_root()
    if root is None:
        raise DeltaFileRefusedError(
            f"{sorted(deltas)}: the table opts in to delta files and no delta files directory is configured "
            f"(THREETEARS_DELTA_FILES_DIR); the write is refused rather than committed without its file"
        )
    for delta in deltas.values():
        if delta.stamps and delta.copy_prefixes and s_max is not None:
            # a copy-only clear sends no statement, so L3 holds no stamp for it: it takes its commit's highest row epoch
            # (owner's ruling, 2026-12-05, correcting the one of the same day that drew a new stamp here). With "at or
            # below" that covers exactly its own commit's rows, and every later writer already stays above it: the
            # commit raises its scopes' last_epoch to s_max, and the next writer's begin moves its clock past that. A
            # stamp drawn here lay above s_max, where another process's writer with a slower clock could stamp a row
            # at or below it, and a reader would wrongly drop that row. No draw, no statement. With no s_max named the
            # clears stay unstamped and the file claims no stamps (TableDelta.stamped): the file's order, as before
            delta.stamp_copy_clears(s_max)
    # in flight from here until the commit settles (:data:`~threetears.core.collections.delta_files.OWN_DELTA_SAVES`): what the orphan sweep goes by
    names = OWN_DELTA_SAVES.saving(list(deltas), write_id)
    try:
        # built and saved in a worker process; the commit waits for the files (decision 11)
        return await save_in_worker(root, dict(deltas), write_id)
    except BaseException:
        # the commit is refused: a file saved before the one that failed is an orphan
        OWN_DELTA_SAVES.settled(names, landed=False)
        raise


def _owed_beside(
    early: frozenset[str],
    enrolled: Sequence[tuple[BaseCollection[Any], Any, dict[str, Any] | None]],
    reaches: Sequence[tuple[_PrefixSettling, Sequence[Mapping[str, str]]]],
    deltas: Mapping[str, TableDelta],
    resets: frozenset[str],
    copied: Mapping[str, int],
) -> tuple[dict[str, TableDelta], frozenset[str] | None]:
    """:func:`_owed_and_states` at a transaction's end, beside the tables whose files started at a done mark
    (``early``): their enrollments left out, the rest counted as before. Pure, for a thread.

    :param early: the tables saved at their marks
    :ptype early: frozenset[str]
    :param enrolled: the transaction's enrollments, every table's
    :ptype enrolled: Sequence[tuple[BaseCollection, Any, dict[str, Any] | None]]
    :param reaches: as :func:`_owed_deltas`, without the early tables'
    :ptype reaches: Sequence[tuple[_PrefixSettling, Sequence[Mapping[str, str]]]]
    :param deltas: as :func:`_owed_deltas`, without the early tables'
    :ptype deltas: Mapping[str, TableDelta]
    :param resets: as :func:`_owed_deltas`, without the early tables
    :ptype resets: frozenset[str]
    :param copied: as :func:`_owed_deltas`, without the early tables'
    :ptype copied: Mapping[str, int]
    :return: as :func:`_owed_and_states`
    :rtype: tuple[dict[str, TableDelta], frozenset[str] | None]
    :raises DeltaFileRefusedError: as :func:`_owed_deltas`
    """
    if early:
        enrolled = [each for each in enrolled if each[0].table_name not in early]
    return _owed_and_states(enrolled, reaches, deltas, resets, copied)


def _owed_table(
    table: str,
    chunks: tuple[tuple[tuple[BaseCollection[Any], Any, dict[str, Any] | None], ...], ...],
    reaches: Sequence[tuple[_PrefixSettling, Sequence[Mapping[str, str]]]],
    delta: TableDelta,
    resets: frozenset[str],
    copied: Mapping[str, int],
) -> tuple[dict[str, TableDelta], frozenset[str] | None]:
    """:func:`_owed_and_states` for one table marked done: its enrollments taken from the transaction's (every
    table's, as they stood at the mark), checked whole against its delta. Pure, for a thread.

    :param table: the table
    :ptype table: str
    :param chunks: the transaction's enrollments, its immutable chunks
    :ptype chunks: tuple
    :param reaches: the table's key prefixes deleted, by collection
    :ptype reaches: Sequence[tuple[_PrefixSettling, Sequence[Mapping[str, str]]]]
    :param delta: what its writes recorded
    :ptype delta: TableDelta
    :param resets: the table, when the transaction reset it
    :ptype resets: frozenset[str]
    :param copied: as :func:`_owed_deltas`, the table's alone
    :ptype copied: Mapping[str, int]
    :return: as :func:`_owed_and_states`
    :rtype: tuple[dict[str, TableDelta], frozenset[str] | None]
    :raises DeltaFileRefusedError: as :func:`_owed_deltas`
    """
    enrolled = [each for each in chain.from_iterable(chunks) if each[0].table_name == table]
    return _owed_and_states(enrolled, reaches, {table: delta}, resets, copied)


async def _save_done(
    table: str,
    chunks: tuple[tuple[tuple[BaseCollection[Any], Any, dict[str, Any] | None], ...], ...],
    off_loop: bool,
    reaches: Sequence[tuple[_PrefixSettling, Sequence[Mapping[str, str]]]],
    delta: TableDelta,
    resets: frozenset[str],
    copied: Mapping[str, int],
    write_id: str,
) -> tuple[dict[str, str], frozenset[str] | None]:
    """the file of one table marked done (:meth:`CallerTransaction._finish`), checked and saved while the
    transaction's requests run on: a task the transaction holds and awaits before its COMMIT.

    :param table: the table
    :ptype table: str
    :param chunks: as :func:`_owed_table`
    :ptype chunks: tuple
    :param off_loop: check on a thread (past :data:`_SETTLE_OFF_LOOP_ROWS` enrollments)
    :ptype off_loop: bool
    :param reaches: as :func:`_owed_table`
    :ptype reaches: Sequence[tuple[_PrefixSettling, Sequence[Mapping[str, str]]]]
    :param delta: as :func:`_owed_table`
    :ptype delta: TableDelta
    :param resets: as :func:`_owed_table`
    :ptype resets: frozenset[str]
    :param copied: as :func:`_owed_table`
    :ptype copied: Mapping[str, int]
    :param write_id: the transaction's write id
    :ptype write_id: str
    :return: table -> its file's name (empty when it owes none), and the states its rows are of
    :rtype: tuple[dict[str, str], frozenset[str] | None]
    :raises DeltaFileRefusedError: as :func:`_owed_deltas`, or when no delta files directory is configured
    :raises OSError: when the file cannot be written
    """
    args = (table, chunks, reaches, delta, resets, copied)
    owed, states = await asyncio.to_thread(_owed_table, *args) if off_loop else _owed_table(*args)
    # no copy-only clear of a stamping table reaches here (_finish), so no s_max is owed to stamp one
    return await _save_owed(owed, write_id=write_id, s_max=None), states


async def _drop_unlanded(
    started: Sequence[asyncio.Task[tuple[dict[str, str], frozenset[str] | None]]], unlanded: Sequence[str]
) -> None:
    """wait for every save still running from a done mark, note each file it made not landed, and remove those and
    ``unlanded`` (already noted so) from the volume, in the save worker: no record can name a file whose commit is
    known not to have landed. A save that failed noted and removed its own. A removal that fails leaves the files
    orphans, for the fold's sweep, as before.

    :param started: the saves
    :ptype started: Sequence[asyncio.Task]
    :param unlanded: files already noted not landed
    :ptype unlanded: Sequence[str]
    :return: nothing
    :rtype: None
    """
    names = list(unlanded)
    if started:
        await asyncio.wait(started)
        for task in started:
            if task.cancelled() or task.exception() is not None:
                continue
            made = list(task.result()[0].values())
            OWN_DELTA_SAVES.settled(made, landed=False)
            names.extend(made)
    root = delta_files_root()
    if not names or root is None:
        return
    try:
        await remove_in_worker(root, names)
    except Exception as error:  # prawduct:allow prawduct/broad-except -- contained: the files stay orphans, which the fold's sweep removes
        contain(
            error,
            log=log,
            what="a delta file of a commit that did not land could not be removed at once; left to the sweep",
            extra={"files": names},
        )
        return
    OWN_DELTA_SAVES.swept(names)
