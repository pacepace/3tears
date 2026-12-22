"""Collection registry — DI container + table_name lookup + cache coherence."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Callable, Iterator, Mapping, Sequence
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, cast
from uuid import uuid7

from pydantic import BaseModel, SerializerFunctionWrapHandler, ValidationError, model_serializer
from threetears.nats import KV_KEY_SCOPE_GRAMMAR, Subjects
from threetears.nats.errors import PublishError
from threetears.core.keyed import WholeReads
from threetears.core.collections.delta_files import (
    OWN_DELTA_SAVES,
    DeltaFileUnreadableError,
    DeltaKeys,
    delta_files_root,
    read_delta_file_keys,
    text_key_batch,
)
from threetears.core.collections.delta_list import DeltaListMismatchError, delta_list_listed, delta_list_position
from threetears.core.frozen_state import frozen, with_entries, with_entry, without_entry
from threetears.core.collections.invalidation_rows import InvalidatedRows, key_batch, row_ids
from threetears.core.collections.noted_keys import NotedKeysPage, NotedKeysReader, noted_key_pages
from threetears.core.collections.epoch_change import (
    LIST_NOT_REACHED,
    LIST_NOT_STARTED,
    LOG_RESTORING,
    RECORD_DROPPED,
    RESET_REASON,
    EpochChange,
    EpochChangeReader,
    EpochLogExtent,
    EpochQuiet,
    EpochWalk,
    complete_scopes,
    key_text,
    superseded_intents,
    walk_by_count,
)
from threetears.core.collections.generation import (
    GenerationMarks,
    GenerationVerdict,
    L2WriteGeneration,
    NoWriteGeneration,
    WriteGeneration,
    source_reads,
    split_generation_token,
)
from threetears.core.backends.protocol import DurableStore
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.cache.l1_sizes import L1_SIZES
from threetears.core.ddl.row_epoch import epoch_wall_ms, restore_floor
from threetears.core.collections.scan_cache import ScanCache
from threetears.core.exceptions import GenerationUnavailableError, InvalidL2ScopeError, L2ScopeNotConfiguredError
from threetears.core.process_memory import HolderSize, register_holder
from threetears.observe import contain, get_logger
from threetears.observe.metrics import counter, gauge

if TYPE_CHECKING:
    from pathlib import Path

    from threetears.core.process_workers import ProcessWorkers
    from threetears.core.backends import L3Backend
    from threetears.core.backends.protocol import L3PoolLike
    from threetears.core.collections.generation import GenerationSource

    # annotation-only. `Subjects` above is a genuine runtime use, but it lives
    # in a nats-py-free submodule, so importing it eagerly costs nothing.
    from threetears.nats import Publisher, SubscriptionHandle, TypedSubscriber

__all__ = [
    "CacheInvalidationMessage",
    "CollectionRegistry",
    "DerivedCacheRegistration",
    "ListCatchUp",
    "WantedFile",
]

log = get_logger(__name__)

#: the (registry, table) pairs whose key-batch caches were told the write in progress's keys as one Arrow batch
#: (:meth:`CollectionRegistry.keys_told`): a row message of such a table reaches only the caches that take none. A
#: context value, so it is the write's own and its tasks', never another coroutine's
_KEYS_TOLD: Final[ContextVar[frozenset[tuple[str, str]]]] = ContextVar("threetears_keys_told", default=frozenset())

# the epoch catch-up's instruments, fetched where they are moved, never held at import: a module that a
# fresh import of the package runs again would register them twice


def _epochs_applied() -> Any:
    return counter(
        "collection_epoch_changes_applied_total",
        description="epoch change records a follower fetched and applied because it had not heard every row of them",
        label_names=("table",),
    )


def _unconfirmed_files_waited() -> Any:
    return counter(
        "collection_unconfirmed_delta_files_waited_total",
        description="a failed load request's epochs, naming their file unconfirmed, that copies here wait for the writer "
        "to confirm from L3 (ruling C of 2026-11-23); nothing is read from L3 by the copy",
        label_names=("table",),
    )


def _unconfirmed_files_landed_nothing() -> Any:
    return counter(
        "collection_unconfirmed_delta_files_landed_nothing_total",
        description="a failed load request's epochs, naming their file unconfirmed, whose outcome says nothing of the "
        "load landed: applied as no change, with no wait and no ask of the writer",
        label_names=("table",),
    )


#: how a copy is told to wait for a load's unconfirmed file (``WantedFile.why``): the wait whose file, though it reads,
#: is read only once the writer has answered for it (``CopyFollower._await_files``), so the copy never applies the
#: request's own file, only the one the writer wrote again from L3; or none at all, when a later record supersedes it
UNCONFIRMED_FILE_WAIT: Final = "file_unconfirmed"

#: why a catch-up stops at a reset whose record names a file its table's owner still owes
#: (``EpochChange.delta_file_owed``): the behind reason it holds the mark with, until the owner has written it
OWED_FILE_WAIT: Final = "owed_file"

#: why a catch-up stops at a record naming the whole table with no key prefix, no partition and no reason (only a hub
#: older than 3tears 0.96.4 records one; none is supported from 0.98.0): refused, never a drop or a read, and the mark
#: held before it, so the table is said behind and its as-of stays true. WHY (0.98.0 review, "late is survivable,
#: wrong is not"): refused and passed, the copy served its old rows as current past a change it never applied
WHOLE_RECORD_REFUSED: Final = "whole_record_refused"

#: why a copy says a table behind once it refused a partition on columns no key leads (only a writer older than 3tears
#: 0.95.0 records one): ``CopyFollower`` holds the table behind until a whole read of it (a reset) covers the change or
#: the process restarts; never read whole for it. Same WHY as :data:`WHOLE_RECORD_REFUSED`
UNKEYED_PARTITION_REFUSED: Final = "unkeyed_partition_refused"

#: the reasons a catch-up from the durable list (:meth:`CollectionRegistry.catch_up_from_list`) waits on, reading the
#: list again next pass, rather than recovering the table: the writer has not begun this log's list yet, the log is
#: being restored from the mark's own, the log moved under the walk after the list's end, the list has not reached the
#: mark and the log's tail past it cannot be vouched within a bounded walk (the writer's next round lists it), or a file
#: the list names is owed by its table's owner and not written yet (as the log's walk waits on it). Every other reason
#: the list gives
#: (before its start, a gap, thinned, no list, the log let go past the list's end, another log with no lineage, a record
#: naming no file, a file not on the volume or unreadable that is not a failed load request's, a list disagreeing with
#: the mark) is a recovery from the writer's full, as an aged-out table always was
_LIST_WAITS: Final = frozenset({LIST_NOT_STARTED, LIST_NOT_REACHED, LOG_RESTORING, "record_missing", OWED_FILE_WAIT})


@dataclass(frozen=True, slots=True)
class ListCatchUp:
    """what a catch-up from the durable list did (:meth:`CollectionRegistry.catch_up_from_list`).

    :ivar files: each record applied from its delta file, in the list's order: (its epoch, its file, whether the file is
        keys-only), so a copy applies each epoch from that file without asking the log for a record it no longer holds
    :ivar reason: why the table is not caught up: a list wait, a recovery's list reason, or the behind reason a wait
        met while applying (an owed or unconfirmed file) or the log's tail left; None when caught up
    :ivar recover: nothing was applied and the table recovers from the writer's full, as before
    :ivar ranges: beside :attr:`files`, each record's range of row stamps as its list entry says it: (its epoch, its
        ``s_min``, its ``s_max``), None for a writer's from before the field. The copy's as-it-is check reads it
        (``copy_key_work.as_is_routed_of``, 2026-12-05), since the log no longer holds the record
    :ivar position_blocks: the list blocks the lookup of the mark's list position opened
    :ivar range_blocks: the list blocks the read of the records after it opened
    """

    files: tuple[tuple[str, str, bool], ...] = ()
    reason: str | None = None
    recover: bool = False
    ranges: tuple[tuple[str, int | None, int | None], ...] = ()
    position_blocks: int = 0
    range_blocks: int = 0


def _files_missing(root: Path, files: Sequence[str]) -> tuple[str, ...]:
    """those of ``files`` not on the volume: one existence check a file, by name. Blocking."""
    return tuple(file for file in files if not (root / file).is_file())


#: every reason a followed table falls behind, and what ends it: the one list the metric's description and the
#: ERROR are built from, so neither can leave a reason out
BEHIND_REASONS: Final[dict[str, str]] = {
    "record_missing": (
        "the epochs after the mark could not be walked in the log the mark is of: the log is absent, under another "
        "incarnation, or went mid-walk (or no change reader is wired, or a table kept in L2 holds no record at a count "
        "after the mark). The next pass judges the log as it then is: a replaced log is behind as replaced until the "
        "change-note keeper labels its restore; a copy recovers the table as a lost log; any other follower otherwise "
        "at a restart. A record the epoch log dropped for good is record_dropped, never this"
    ),
    # WHY (owner's ruling 2026-12-04): a record is never "not yet" on the epoch log's walk, so a dropped one never
    # comes back; its words say so, where record_missing's once said it "ends on its own once the record can be read"
    RECORD_DROPPED: (
        "the epoch log's walk stopped short of the generation read under the mark's own log, its front not past the "
        "mark: a record after the mark is gone from the log for good, and nothing brings it back. A copy recovers the "
        "table as a lost log (one starting from the delta-files volume waits for the writer's recovered full, any other "
        "reads the keys the change notes name); any other follower serves what it holds until a restart"
    ),
    "record_unreadable": "a record could not be read; the next catch-up pass reads it again",
    "keys_unknown": (
        "an epoch's writer named no rows, and its record carries no notes bracket (a broker built before it, or a "
        "lost write's recovery whose change notes could not name the rows) or this registry has no noted-keys reader; "
        "ends at a restart (a first sight of the table)"
    ),
    "notes_not_covered": (
        "an epoch's writer named too many rows to record, and the change notes no longer hold its bracket (or "
        "the broker has no l3.noted_keys door, or did not answer); every catch-up pass asks again, and it ends "
        "on its own when the door answers again or the change-note keeper's restore of a lost log is labelled "
        "and the mark is at or past covered_from. A restart ends it only where the start takes the mark at the "
        "head (a first sight); a copy follower restarted from a checkpoint older than the epoch adopts that "
        "checkpoint's mark and meets the same hole, until a checkpoint past the epoch is loaded or an operator "
        "forgets the table from the checkpoints (CopyCheckpoints.forget), whose next start reads it whole"
    ),
    "notes_unavailable": (
        "an epoch's writer named too many rows to record, and no change-note ring is installed to name them; "
        "every catch-up pass asks again, otherwise it ends at a restart"
    ),
    "replaced": (
        "the log is under another incarnation that does not continue the mark's; ends on its own when the "
        "change-note keeper labels its restore of the lost log and the mark is at or past covered_from, "
        "otherwise at a restart"
    ),
    "record_lost": (
        "the mark is older than the restored log's covered_from, so an epoch it missed may be one no change note "
        "names; ends at a restart"
    ),
    "aged_out": (
        "the log's retention passed the mark, so nobody can say whether the table was written since. A copy that "
        "starts from the delta-files volume waits for the writer's full past the mark and reloads the table from it: "
        "the writer recovers a table whose full's floor the log aged past (found by its quiet pass: after its start, "
        "each burst of fold rounds and each quiet pass interval) and publishes it at a position the log vouches for; "
        "the same pass keeps a quiet table's full at the log's head, so it ages out only past a writer away longer "
        "than the retention. Any other follower: a restart ends it only where the start takes the mark at "
        "the head (a first sight); one restarted from a checkpoint whose mark the log aged past meets it again"
    ),
    OWED_FILE_WAIT: (
        "a reset's record names a file the table's owning writer still owes (a reset the platform made itself, or "
        "restored): the catch-up stops before it, applies nothing past it and serves what it holds; ends on its own "
        "once the owner has written the file (its start or its durable list's walk finds the record; a copy's ask "
        "does too), then the reset is applied from it. Never a reload"
    ),
    "notes_whole": (
        "the change notes since the table was last current name a whole-table write (a reset, a file load, a large "
        "copy) whose reach they cannot say; said once a stretch of notes (a later pass answers it with no notes "
        "read). Every commit up to the generation the follower read is what is unknown, so a full holding the "
        "table at or past that generation brings it current; ends when the follower reloads the table from such a "
        "full, when the change-note keeper's restore of the log is labelled, otherwise at a restart. Never a read "
        "of the table"
    ),
    "restored": (
        "a restored change log's record of the table (EpochChange.restored): keys unknown, its bracket everything "
        "written since the restore's floor, which no pod pages. A copy of a table that opts in to delta files keeps "
        "serving what it holds and reloads the table from the writer's full at or past the record, asking the writer "
        "for it once; ends when that reload lands. Never a read of L3"
    ),
    WHOLE_RECORD_REFUSED: (
        "a record names the whole table with no key prefix, no partition and no reason (only a hub older than 3tears "
        "0.96.4 records one; none is supported from 0.98.0): refused, nothing dropped and nothing read, and the mark "
        "held before it, so the pod serves what it holds as of before that change. Ends at a restart where the start "
        "takes the mark at the head (a first sight); a copy follower restarted from a checkpoint older than the record "
        "meets it again until a checkpoint past it is loaded or an operator forgets the table from the checkpoints "
        "(CopyCheckpoints.forget)"
    ),
    UNKEYED_PARTITION_REFUSED: (
        "a copy follower was told a partition on columns no key of the table leads (only a writer older than 3tears "
        "0.95.0 records one) and refused it, reading nothing: the copy serves what it holds as of before that change. "
        "Ends when a whole read of the table (an operator's reset) covers the change, or at a restart"
    ),
}


def _epochs_behind() -> Any:
    return counter(
        "collection_epoch_behind_total",
        description=(
            "times a followed table fell behind, by why ("
            + "; ".join(f"{reason}: {what}" for reason, what in BEHIND_REASONS.items())
            + "); the pod serves what it holds"
        ),
        label_names=("table", "reason"),
    )


#: why a process drops a table whole from its caches, counted by table and why (``collection_whole_table_drops_total``);
#: a load or a clear names its key prefixes and drops nothing whole
WHOLE_TABLE_DROPS: Final = WholeReads(
    "collection_whole_table_drops_total",
    subject="tables a process dropped whole from its caches",
    whys={
        "reset": "an operator's reset (SchemaBackedCollection.reset), here or in an epoch record naming reason='reset'",
        "local": "this process dropped it itself, for a change it made (a schema migration, a failed reset)",
        "restored": (
            "a restored change log's record of the table (EpochChange.restored): its keys are not paged, so the "
            "table's cached rows are dropped once and read by key when next asked for; never a reset"
        ),
    },
    expected={"reset", "local"},
)


def _whole_records_refused() -> Any:
    return counter(
        "collection_epoch_whole_records_refused_total",
        description=(
            "epoch records naming the whole table with no key prefix, no partition and no reason that this process "
            "refused: only a hub older than 3tears 0.96.4 records one, none supported from 0.98.0; nothing is dropped, "
            "and the table is behind at it (whole_record_refused)"
        ),
        label_names=("table",),
    )


def _reaches_nothing(change: EpochChange) -> bool:
    """whether ``change`` names the whole table with no key prefix, no partition and no reason: the record only a hub
    older than 3tears 0.96.4 makes, refused from 0.98.0 (:data:`WHOLE_RECORD_REFUSED`).

    :param change: an epoch's change record
    :ptype change: EpochChange
    :return: whether it reaches nothing a copy can apply
    :rtype: bool
    """
    return change.whole_table and change.reason != RESET_REASON and not change.prefixes and not change.partition


def _refuse_whole_record(change: EpochChange) -> None:
    """count and log, at ERROR, a refused whole-table record naming no reach (:func:`_reaches_nothing`).

    :param change: the record
    :ptype change: EpochChange
    :return: nothing
    :rtype: None
    """
    _whole_records_refused().labels(table=change.table).inc()
    log.error(
        "an epoch record names the whole table with no reach: only a hub older than 3tears 0.96.4 records one, and "
        "none is supported from 0.98.0; refused, nothing dropped, and the table is behind at it",
        extra={"extra_data": {"table": change.table, "epoch": change.token}},
    )


def _tables_behind() -> Any:
    return gauge(
        "collection_epoch_tables_behind",
        description="followed tables this registry is behind on: an epoch it could not apply, awaiting its record in L2",
    )


def _as_l3_backend(l3_pool: L3PoolLike | None) -> L3Backend | DurableStore | None:
    """normalize a raw L3 transport to a :class:`DurableStore`-capable backend.

    The collection CRUD lifecycle routes through the structured
    :class:`~threetears.core.backends.protocol.DurableStore` ops, so the resolved
    ``l3_pool`` must expose them. A backend that already satisfies ``DurableStore``
    (the named :class:`~threetears.core.backends.sql.SqlL3Backend`, or a non-SQL
    backend such as the git store's ``GitDurableStore``) is returned **unchanged**. A raw
    transport that only speaks raw SQL (a bare asyncpg ``Pool`` or the
    ``NatsProxyL3Backend``) is wrapped in a ``SqlL3Backend`` so it gains the
    structured ops (which generate SQL). ``None`` passes through.

    :param l3_pool: a raw transport, a ``DurableStore`` backend, or ``None``.
    :ptype l3_pool: L3PoolLike | None
    :return: a ``DurableStore``-capable backend, or ``None``.
    :rtype: L3Backend | DurableStore | None
    """
    if l3_pool is None:
        return None
    if isinstance(l3_pool, DurableStore):
        return l3_pool
    return SqlL3Backend(l3_pool)


#: the rows of a page applied between yields to the event loop
_NOTED_ROWS_PER_YIELD: Final = 500

#: how far a follower's clock may run ahead of the database's: a notes bracket from it ends this much later
_NOTES_CLOCK_SKEW: Final = timedelta(seconds=60)


def _notes_floor(since: datetime) -> datetime:
    """where a notes bracket from a follower's point ``since`` starts: the restore's margin M before it
    (:func:`~threetears.core.ddl.row_epoch.restore_floor`), never only a clock skew.

    WHY M and not 60 s: a row is stamped when written, not when committed. A transaction may run 5 minutes (W) and its
    record land up to 4m55s after its commit (A), so a commit that lands after the follower's point can name rows
    stamped up to M = W + A + S = 10 minutes before it; a bracket from ``since - 60 s`` missed them. The restore reads
    back by the same M for the same reason, so both are one rule. Reading too far back only re-evicts keys.

    :param since: the follower's point, timezone-aware
    :ptype since: datetime
    :return: the bracket's start, UTC
    :rtype: datetime
    """
    return datetime.fromtimestamp(epoch_wall_ms(restore_floor(int(since.timestamp() * 1000))) / 1000, UTC)


def _data_token(token: str | None, quiet: EpochQuiet | None) -> str | None:
    """where a table's data stands as a catch-up read it: the table's newest record that is not quiet-time cleanup's
    when the log said it with the newest (:attr:`EpochQuiet.newest_data`), else the newest itself (``token``), as a log
    that cannot tell them apart always answered.

    :param token: the table's newest epoch as read
    :ptype token: str | None
    :param quiet: the log's answer read with it, or None when none was read
    :ptype quiet: EpochQuiet | None
    :return: the token to take as the data's
    :rtype: str | None
    """
    return token if quiet is None or quiet.newest_data is None else quiet.newest_data


def _moved_past(marks: GenerationMarks, table_name: str, token: str, *, cleanup: bool) -> None:
    """move a walk's mark to ``token``, the newest record it reached: the data with it (``advance_to``), unless that
    record is quiet-time cleanup's own, which changes nothing a reader sees, so the data stays at the newest record a
    reader sees (``vouch``; owner's ruling 2026-12-15, run 27).

    :param marks: the registry's marks
    :ptype marks: GenerationMarks
    :param table_name: the table
    :ptype table_name: str
    :param token: the record reached
    :ptype token: str
    :param cleanup: whether it is cleanup's own record
    :ptype cleanup: bool
    :return: nothing
    :rtype: None
    """
    if cleanup:
        marks.vouch(table_name, token)
    else:
        marks.advance_to(table_name, token)


#: why the notes could not name an epoch's keys, as a reader answers it -> the reason this registry is behind
_NOTES_BEHIND: Final[dict[str, str]] = {"not_covered": "notes_not_covered", "notes_unavailable": "notes_unavailable"}


async def _noted_pages(
    reader: NotedKeysReader, table: str, noted_between: tuple[datetime, datetime]
) -> AsyncGenerator[NotedKeysPage | str]:
    """a keys-unknown commit's noted keys, a page at a time, each read only once the one before is consumed.

    :param reader: what reads the change notes
    :ptype reader: NotedKeysReader
    :param table: the table
    :ptype table: str
    :param noted_between: the commit's notes bracket
    :ptype noted_between: tuple[datetime, datetime]
    :return: each page; or, last, the :data:`BEHIND_REASONS` key of why the notes cannot name the keys
    :rtype: AsyncGenerator[NotedKeysPage | str]
    """
    async with aclosing(noted_key_pages(reader, table, noted_between)) as pages:
        async for page in pages:
            yield page if isinstance(page, NotedKeysPage) else _NOTES_BEHIND.get(page, "notes_unavailable")


class CacheInvalidationMessage(BaseModel):
    """typed wire envelope for cross-pod cache invalidation broadcasts.

    publishers emit one message per write op; every other pod
    subscribed to :func:`Subjects.cache_invalidate` evicts the named
    entity from its local L1 cache. ``ids`` is always an array whose
    length matches the target collection's
    :attr:`BaseCollection.primary_key_columns` declaration -- single-pk
    collections emit length-1 arrays; composite-pk collections emit
    length-N arrays in declared column order.

    typed Pydantic envelope replaces the previous raw-JSON-bytes
    publish; the typed wrapper enforces wire-format consistency and
    surfaces drift at parse time rather than via opaque key errors
    deep in the listener.

    :ivar table: target table name (matches :attr:`BaseCollection.table_name`)
    :ivar ids: stringified pk values in declared column order
    :ivar origin: opaque per-registry id of the publisher. a receiving
        registry skips any message carrying its OWN origin -- a single
        pod both publishes and subscribes on this subject, and acting on
        its own invalidation would evict the L1 row it just wrote (the
        fresh value is already local; the broadcast is for OTHER pods).
        ``None`` for messages from a pre-origin publisher -> the receiver
        cannot prove self-origin and evicts (the historical behaviour),
        which is safe: a redundant local eviction only forces a
        pull-through, never stale data.
    :ivar l2_current_scope: the L2 key scope whose entry for this pk the
        publisher left current, set only by a revision-fenced write
        (:meth:`BaseCollection.l2_cas_mutate`). A receiver sharing that
        scope shares that key and skips its L2 eviction: the key already
        holds the newest value, and for a compare-and-swap counter it is
        the only copy newer than L3, so deleting it would move the counter
        backwards. ``None`` for every unfenced write, whose L2 put can land
        out of order and still needs the eviction to heal.
    :ivar generation: the table's write generation as the commit this row
        belongs to advanced it (:meth:`GenerationSource.advance`'s return).
        ``None`` from a publisher that advanced nothing: a table not switched
        on, or a release that predates the field. A receiver then evicts the
        row exactly as it always did and counts nothing.
    :ivar bump_rows: how many row messages the advance named in
        ``generation`` covers, this one included. One commit, flush or
        settled transaction advances a table once however many rows it
        wrote, so a receiver that has counted this many messages for the
        generation has heard all of that advance. Set whenever ``generation``
        is.
    :ivar columns: the values, as strings, of the columns the publishing
        collection declares in :attr:`BaseCollection.invalidation_columns`,
        taken from the row the write saw -- the row being deleted, for a
        delete -- so a receiver whose own entries are keyed by something
        other than the primary key needs no read to know which row this was.
        ``None`` when the collection declares none, or the write saw no row
        (an eviction that names only a key).

    :ivar rows: a write of many rows: every row it names, each handled exactly as a message of its own would be
        (and each counted toward ``bump_rows``), its keys packed as Arrow lays out text (:class:`InvalidatedRows`), so
        a receiver hands a copy one Arrow batch with no Python object a key. ``ids`` is then empty and ``columns``
        ``None``; ``table``, ``origin``, ``l2_current_scope``, ``generation`` and ``bump_rows`` are every row's.
        ``None`` for a message naming one row, which names it in ``ids``. Every write of many rows a
        :class:`BaseCollection` makes goes so (decided 2026-11-25, one cutover: a receiver from before the field
        evicted only a message's first row).

    Every field after ``ids`` but ``rows`` is optional and was added after the envelope first shipped; a message
    without it is handled as it was before the field existed.
    """

    table: str
    ids: list[str]
    origin: str | None = None
    l2_current_scope: str | None = None
    generation: str | None = None
    bump_rows: int | None = None
    columns: dict[str, str | None] | None = None
    rows: InvalidatedRows | None = None

    @model_serializer(mode="wrap")
    def _leave_out_rows_when_none(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """the message as serialized, without ``rows`` when it names one row in ``ids``: a one-row message is the
        message it always was, byte for byte.

        :param handler: pydantic's serializer
        :ptype handler: SerializerFunctionWrapHandler
        :return: the fields
        :rtype: dict[str, Any]
        """
        fields: dict[str, Any] = handler(self)
        if fields.get("rows") is None:
            fields.pop("rows", None)
        return fields

    @property
    def row_count(self) -> int:
        """how many rows this message names: one, or :attr:`rows`' count.

        :return: the count
        :rtype: int
        """
        return 1 if self.rows is None else self.rows.count

    def each_row(self, start: int = 0, stop: int | None = None) -> list[CacheInvalidationMessage]:
        """this message as one message a row, in order, from row ``start`` to ``stop``: itself when it names one row.
        A Python object a row: built only where a row is applied one at a time (a collection's L1 and L2, a cache that
        takes rows), a run at a time there (``CollectionRegistry._hear_broadcast``), never for a cache that takes key
        batches (:func:`~threetears.core.collections.invalidation_rows.key_batch`).

        :param start: the first row
        :ptype start: int
        :param stop: the row after the last; ``None`` is every row to the end
        :ptype stop: int | None
        :return: the messages, in order
        :rtype: list[CacheInvalidationMessage]
        """
        rows = self.rows
        if rows is None:
            return [self] if start == 0 and (stop is None or stop > 0) else []
        columns = rows.columns
        return [
            CacheInvalidationMessage(
                table=self.table,
                ids=ids,
                origin=self.origin,
                l2_current_scope=self.l2_current_scope,
                generation=self.generation,
                bump_rows=self.bump_rows,
                columns=None if columns is None else columns[at],
            )
            for at, ids in enumerate(row_ids(rows, start, stop), start=start)
        ]

    @classmethod
    def of_slice(cls, table: str, prefix: Mapping[str, str]) -> CacheInvalidationMessage:
        """a slice a load or a clear reaches (a key prefix) as the row message its columns make: the prefix's columns
        and values as :attr:`columns`, no key. A derived cache whose row handler evicts by declared columns hands it the
        slice (``on_partition``) and drops the entries under it alone; a handler that needs the row's key drops as for
        a row that does not say what it reaches, as it already does.

        :param table: the table
        :ptype table: str
        :param prefix: the key prefix, column onto its value as text
        :ptype prefix: Mapping[str, str]
        :return: the message
        :rtype: CacheInvalidationMessage
        """
        return cls(table=table, ids=[], columns=dict(prefix))


@dataclass(frozen=True, slots=True)
class _L2KeptChanges:
    """the epoch change log of a table kept in L2, read through its collection."""

    collection: Any

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        """the record of the advance that wrote ``token``, from beside the table's generation in L2.

        :param table_name: the table
        :ptype table_name: str
        :param token: the generation that advance wrote
        :ptype token: str
        :return: the record, or ``None`` when L2 does not hold it
        :rtype: EpochChange | None
        """
        record: EpochChange | None = await self.collection.l2_epoch_change(table_name, token)
        return record

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        """the table's epochs after ``after`` up to ``upto``: an L2-kept table numbers them one apart.

        :param table_name: the table
        :ptype table_name: str
        :param after: the mark
        :ptype after: str
        :param upto: the generation read
        :ptype upto: str
        :return: the walk
        :rtype: EpochWalk
        """
        return await walk_by_count(self, table_name, after, upto)


@dataclass(frozen=True, slots=True)
class DerivedCacheRegistration:
    """how one cache derived from a collection table hears that table change.

    :ivar on_row: called with each row message for the table -- a peer's broadcast, and this
        process's own writes -- to evict exactly the entries that row reaches
    :ivar on_table_dropped: called when the table is dropped in this process because the reach of
        a change is unknown; the cache drops every entry derived from the table
    :ivar on_caught_up: called when this registry's mark for the table moves after a catch-up: every
        epoch up to it is applied here, so a cache that stamps what it derives with the mark may take
        it; ``None`` for a cache that keeps no stamp
    :ivar on_first_sight: called when this registry first sights the table's generation and takes it as
        its mark: a cache that keeps its own marks starts them from it. Nothing is dropped: what the
        cache holds was derived after following began. ``None`` falls back to :attr:`on_caught_up`
    :ivar on_partition: called, in place of :attr:`on_table_dropped`, when a whole-table change is a load or a clear
        whose reach the record names (:attr:`~threetears.core.collections.epoch_change.EpochChange.prefixes`, or an
        older writer's :attr:`~threetears.core.collections.epoch_change.EpochChange.partition`): once per key prefix,
        the columns its rows hold and their values. Every derived cache takes it (decision 33): it drops only what is
        under the slice, never everything derived from the table. A cache that evicts by a row's declared columns can
        hand the slice to its row handler as :meth:`CacheInvalidationMessage.of_slice` makes it
    :ivar on_table_reset: called, in place of :attr:`on_table_dropped`, when the table is reset by an operator (a
        record naming :data:`~threetears.core.collections.epoch_change.RESET_REASON`): a copy reads it again as on a
        first start. It is given the reset's generation token when the record named it, else None (a reset made in
        this process is told before its advance is written): a copy that loads the table from a full on the
        delta-files volume takes only a full at or past that token. ``None`` drops the table
    :ivar on_file_prefixes: called, in place of :attr:`on_partition`, when a load's or a clear's record names its
        delta file (a table that opts in): the key prefixes the file clears (none for a load that replaced none) and
        the epoch, before each key the file names is told as a row message stamped with the epoch. A copy clears its
        own rows under them and applies the file's rows, reading no L3 (decision 23). ``None`` takes ``on_partition``
    :ivar on_file_wanted: called, in place of everything above, when an epoch the registry applies from its delta file
        (a load's or a clear's, :attr:`on_file_prefixes`; a commit too big to list its rows, decision 21) finds the
        file missing or unreadable (:class:`WantedFile`). A copy then waits for the writer to recreate it and reads
        nothing from L3 (decision 29). ``None`` keeps the paths before it: the record's prefixes for a load or a
        clear, the change notes for a commit too big to list
    :ivar on_keys: called, in place of :attr:`on_row` a key, with an epoch's keys as ONE Arrow batch: an epoch
        record's rows, a delta file's keys (a commit too big to list, a load's or a clear's). The batch holds one
        row a key, its key columns' values as text in key order, named ``k0``, ``k1``, ...; the epoch is the one each
        row message would have carried. A copy keeps it as it is: never a Python object a key (decision 35). ``None``
        is told each key by ``on_row``
    :ivar on_keys_with_file: called, in place of :attr:`on_keys` (which a cache that takes key batches still sets),
        with the same batch and epoch and the delta file the epoch's record names: None when the keys came with no
        record naming one (a peer's broadcast, a page of the change notes, this process's own write, an older writer's
        record). A copy keeps the file's write version (``delta_files.delta_file_version``) on the change it holds,
        with no read of the log (order B3 of ``design-copy-applies-finished-loads-under-a-write``). ``None``: told by
        :attr:`on_keys`, as a cache built before it is
    :ivar on_file_read: called with the file and the epoch when the registry applies an epoch from its delta file (a
        load's, a clear's or a commit too big to list), before anything of it is told: a copy waiting for that file
        under an earlier epoch (a load's intent record, named unconfirmed) ends that wait there, as the writer's
        ``superseded`` would, so the changes the later record brings are never held behind a file it applies itself
        (0.96.4, cobalt prod 2026-12-02: lsf_feed_why's wait for an intent's file counted its own later record's keys,
        and the back fill's next two loads', past the held cap, and reloaded 46 states whole). ``None`` is told nothing
    :ivar on_file_landed_nothing: called with the file and the epoch when a record names its file unconfirmed and says
        nothing of its load landed (:meth:`CollectionRegistry._apply_unconfirmed_prefixes`), after ``on_file_read``: a
        copy applies nothing for it and sends the writer one ask it never waits on (0.96.6's rolling upgrade, the
        migrate step: a 0.96.5 writer that restarted while the load ran holds the file waiting to be confirmed until a
        copy asks). ``None`` is told nothing
    """

    on_row: Callable[[CacheInvalidationMessage], None]
    on_table_dropped: Callable[[], None]
    on_partition: Callable[[Mapping[str, str]], None]
    on_caught_up: Callable[[], None] | None = None
    on_first_sight: Callable[[], None] | None = None
    on_table_reset: Callable[[str | None], None] | None = None
    on_file_prefixes: Callable[[Sequence[Mapping[str, str]], str], None] | None = None
    on_file_wanted: Callable[[WantedFile], None] | None = None
    on_keys: Callable[[Any, str | None], None] | None = None
    on_file_read: Callable[[str, str], None] | None = None
    on_file_landed_nothing: Callable[[str, str], None] | None = None
    on_keys_with_file: Callable[[Any, str | None, str | None], None] | None = None


def _tell_key_batch(registration: DerivedCacheRegistration, keys: Any, epoch: str | None, file: str | None) -> None:
    """tell a cache that takes key batches an epoch's keys as one Arrow batch: with the record's delta file when it
    takes it (:attr:`DerivedCacheRegistration.on_keys_with_file`), else as before
    (:attr:`DerivedCacheRegistration.on_keys`).

    :param registration: the cache
    :ptype registration: DerivedCacheRegistration
    :param keys: the keys, one row a key (``k0``, ``k1``, ...)
    :ptype keys: pyarrow.Table
    :param epoch: the epoch, or None
    :ptype epoch: str | None
    :param file: the delta file the epoch's record names, as it names it; None when none came with the keys
    :ptype file: str | None
    :return: nothing
    :rtype: None
    """
    if registration.on_keys_with_file is not None:
        registration.on_keys_with_file(keys, epoch, file)
    elif registration.on_keys is not None:
        registration.on_keys(keys, epoch)


@dataclass(frozen=True, slots=True)
class WantedFile:
    """an epoch's delta file the registry could not apply, told to each derived cache that waits for files.

    :ivar table: the table
    :ivar epoch: the epoch whose record names the file
    :ivar file: the file's name under the delta files' directory, as the record names it
    :ivar why: ``file_missing`` (not on the volume, or no volume mounted), ``file_unreadable`` (there, and not a
        delta file of the table: :class:`~threetears.core.collections.delta_files.DeltaFileUnreadableError`), or
        :data:`UNCONFIRMED_FILE_WAIT` (a failed load request's file, which reads, and is applied only once the writer
        has written it again from L3)
    :ivar keys_unknown: the record lists no rows (a commit too big to list, decision 21): its keys are only in the file,
        so the writer cannot recreate it by key and recovers the table instead (decision 28); otherwise the record
        names its key prefixes (a load's or a clear's) and the file is recreated under its name
    :ivar scopes: for a commit too big to list, the scopes (states, ``state:CA``) its record names it wrote, when the
        record marks them complete (:func:`~threetears.core.collections.epoch_change.complete_scopes`, read off its
        delta file's rows), sorted and each once: a copy whose file the current full covers loads only these states'
        parts of it (decision 54 (c)). Empty when the record marks them complete and names none (a commit that wrote
        no row): nothing to reload. ``None`` only when not known: the record names none or does not mark them complete
        (too many scopes, an older writer, a table declaring no state scope), which a copy reads as the whole table, or
        names its rows or prefixes instead (a keyed record's keys are heard at the epoch; a load's or a clear's
        prefixes are told beside this)
    :ivar prefixes: for a load's or a clear's record, the key prefixes it names (each read-only): what the file
        reaches, so a copy holds only the states they name while it waits, never every state (0.96.1: a load's intent
        record held all 1,261 scopes of the reports site through back-to-back LSF loads, cobalt prod 2026-12-01).
        Empty when the record names none
    :ivar intent: the record is a load's intent record (``EpochChange.unconfirmed_writer`` set) whose file reads: its
        load may still be running, so nothing has failed. Said only, never judged on: the wait, the ask and the drop
        are a failed load's exactly (ruling C of 2026-11-23), and only the writer knows when the load failed
        (``DeltaRecreator._intent_held``). Why (dev, 2026-12-14): every healthy load's intent heard before its confirm
        logged "a failed load request" at WARNING, 27 times in 15 minutes with no load failed
    """

    table: str
    epoch: str
    file: str
    why: str
    keys_unknown: bool
    scopes: tuple[str, ...] | None = None
    prefixes: tuple[Mapping[str, str], ...] = ()
    intent: bool = False


def _write_generation_kind(collection: Any) -> str:
    """which of the write-generation declarations a collection carries.

    Read off the instance rather than assumed, because a registry holds whatever was registered
    with it: a stand-in with no declaration is undeclared.

    :param collection: a registered collection, or a stand-in for one
    :ptype collection: Any
    :return: ``"on"``, ``"on_in_l2"``, ``"opted_out"`` or ``"undeclared"``
    :rtype: str
    """
    declared = getattr(collection, "write_generation", None)
    if isinstance(declared, WriteGeneration):
        return "on"
    if isinstance(declared, L2WriteGeneration):
        return "on_in_l2"
    if isinstance(declared, NoWriteGeneration):
        return "opted_out"
    return "undeclared"


class CollectionRegistry:
    """Registry for collection instances with dependency injection.

    Holds default L1/L2/L3 dependencies and per-collection overrides.
    Collections register themselves and resolve their dependencies through
    the registry.
    """

    def __init__(self) -> None:
        self._l1_backend: Any = None
        self._l2_client: Any = None
        self._l3_pool: L3Backend | DurableStore | None = None
        # The leading segment of every L2 key this registry's collections write
        # (``{scope}.{table}.{body}``). One per registry, because a registry is
        # the unit a principal wires: the scope is the sharing boundary, so every
        # collection on one registry must land in one place or replicas of the
        # same principal stop seeing each other's writes.
        self._kv_key_scope: str | None = None
        # Whether a collection on this registry may CREATE the shared collections
        # bucket, or must bind to one somebody else declared.
        #
        # ``True`` is the default and stays the default. ``NatsKvBucket._reopen``
        # re-runs the opener with this flag, and it exists because a single-node
        # NATS restart on ephemeral JetStream storage wiped every bucket and
        # silenced the wake scheduler in production -- a fleet that cannot
        # recreate the bucket runs with L2 off, at WARNING, until whoever
        # declares it restarts. Readers-not-writers is enforced by the NATS
        # GRANT, where a denied create is fail-closed by construction.
        #
        # It lives here rather than as a literal in ``base.py`` so one
        # deployment's bucket-ownership policy is not baked into the library.
        self._l2_create_if_missing: bool = True
        # table_name -> collection instance; every map below is an immutable value replaced whole on change
        self._collections: Mapping[str, Any] = frozen()
        self._overrides: Mapping[str, Mapping[str, Any]] = frozen()  # table_name -> {l1_backend, l2_client, l3_pool}
        # The write generation a negative-caching collection stamps its absences with. One per
        # registry: every collection on it answers to the same principal's view of the world.
        self._generation_source: GenerationSource | None = None
        self._l3_schema: str | None = None
        # Per followed table, the last write generation whose writes this registry has accounted
        # for. Empty until a table is followed (:meth:`follow_generation`).
        self._generation_marks = GenerationMarks()
        # table -> every follower's answer to whether its generation watch is running now
        self._watching: Mapping[str, tuple[Callable[[], bool], ...]] = frozen()
        # table -> why this registry is behind on it: an epoch whose change it could not apply. It keeps
        # serving what it holds, its derived caches included, and says so (log, counter, gauge).
        self._behind: Mapping[str, str] = frozen()
        # table -> the ``since`` whose change notes held a whole-table note (resolve_behind_from_notes): a pass asking
        # from the same ``since`` again is answered ``notes_whole`` with no notes read. A read-only snapshot replaced
        # whole; an entry leaves when the table is caught up
        self._notes_whole_since: Mapping[str, datetime] = frozen()
        # table -> the epoch of the newest restored record (EpochChange.restored) its caches here were dropped for: a
        # walk meeting it again while a copy waits for the writer's full drops nothing again, and the copy's wait is
        # for a full at or past it (restored_epoch). A read-only snapshot replaced whole; one entry a table at most
        self._restored_at: Mapping[str, str] = frozen()
        # names the keys of an epoch whose writer named too many rows to record, from the change notes: the bus's
        # l3.noted_keys door, taken from an L3 transport that has one (:meth:`configure`), or set
        self._noted_keys: NotedKeysReader | None = None
        # table_name -> the caches derived from it, in registration order.
        self._derived_caches: Mapping[str, tuple[DerivedCacheRegistration, ...]] = frozen()
        #: when the last catch_up_l2_generations pass ran, by time.monotonic(); None while none has
        self._l2_caught_up_at: float | None = None
        # Per-registry (effectively per-pod) identity stamped on every
        # invalidation this registry publishes, so its own listener can
        # skip self-published messages and avoid evicting rows it just
        # wrote. An opaque token, never used as a UUID.
        self._origin_id: str = str(uuid7())  # convert at border: invalidation wire-envelope origin token
        self._scan_cache: ScanCache | None = None
        # The invalidation listener's lifecycle state, set together by
        # :meth:`start_invalidation_listener` and cleared together by
        # :meth:`stop_invalidation_listener`. The subscription being non-``None``
        # IS the "a listener is live" answer -- deliberately not a separate
        # boolean, which would be one more thing to drift out of step with the
        # handle it describes. The client is retained solely so ``stop`` can
        # route the unsubscribe back through it, keeping the client's own
        # subscription bookkeeping correct.
        self._nats_client: TypedSubscriber | None = None
        self._invalidation_subscription: SubscriptionHandle | None = None
        # the advances heard and waiting past each followed table's mark, counted in the process's memory report: the
        # one per-change structure the registry keeps between catch-ups (a walk's records are a pass's locals)
        register_holder(self, "registry.heard_advances", CollectionRegistry._advances_size)

    def _advances_size(self) -> HolderSize:
        """the advances heard past each followed table's mark and still waiting
        (:meth:`~threetears.core.collections.generation.GenerationMarks.waiting_advances`): small entries, counted.

        :return: its size
        :rtype: HolderSize
        """
        return HolderSize(nbytes=None, count=self._generation_marks.waiting_advances())

    def configure(
        self,
        l1_backend: Any = None,
        l2_client: Any = None,
        l3_pool: L3PoolLike | None = None,
        kv_key_scope: str | None = None,
        l2_create_if_missing: bool | None = None,
    ) -> None:
        """Set default dependencies for all collections.

        **Every argument merges into existing state rather than replacing it** -- a ``None``
        leaves whatever was configured before untouched. That is what makes two-pass wiring
        (the scope in one call, the client in a later one) the normal shape it already is at
        several call sites.

        The L2-scope refusal is evaluated over the MERGED state at the end of the call,
        never over this call's arguments. A per-call check would refuse the first pass of
        every two-pass site.

        **The two passes are not interchangeable.** Scope first, then client, works because
        the first pass ends with no client and the second ends with both. CLIENT first
        RAISES: that call ends with a client and no scope, which is exactly the state the
        refusal exists to catch, and it cannot know a later call intends to supply one.
        Either order the scope before the client, or pass both together.

        :param l1_backend: default pod-local L1 backend, or ``None`` to leave it unchanged
        :ptype l1_backend: Any
        :param l2_client: default NATS client backing L2, or ``None`` to leave it unchanged
        :ptype l2_client: Any
        :param l3_pool: default durable L3, or ``None`` to leave it unchanged. a ``DurableStore``
            (``SqlL3Backend``, a git store) is held as given; a raw asyncpg-shaped pool (asyncpg's
            ``Pool``, ``NatsProxyL3Backend``) is wrapped in a ``SqlL3Backend`` (:func:`_as_l3_backend`)
        :ptype l3_pool: L3PoolLike | None
        :param kv_key_scope: the leading segment of every L2 key this registry's collections
            write, from :func:`threetears.nats.kv_key_scope_for`; ``None`` leaves it unchanged
        :ptype kv_key_scope: str | None
        :param l2_create_if_missing: whether this registry's collections may CREATE the
            shared collections bucket. defaults to ``True`` and should be left there until
            the declaring identity re-declares the bucket on every NATS reconnect --
            otherwise a NATS restart that wipes JetStream leaves L2 off fleet-wide, at
            WARNING, until that identity restarts. ``None`` leaves it unchanged
        :ptype l2_create_if_missing: bool | None
        :return: nothing
        :rtype: None
        :raises InvalidL2ScopeError: if ``kv_key_scope`` falls outside the scope grammar
        :raises L2ScopeNotConfiguredError: if the merged state holds an L2 client and no scope
        """
        if l2_create_if_missing is not None:
            self._l2_create_if_missing = l2_create_if_missing
        if kv_key_scope is not None:
            if not KV_KEY_SCOPE_GRAMMAR.match(kv_key_scope):
                raise InvalidL2ScopeError(
                    f"kv_key_scope {kv_key_scope!r} does not match "
                    f"{KV_KEY_SCOPE_GRAMMAR.pattern}; the scope is one NATS subject token, so a "
                    f"'.' or '/' in it renders two and the per-principal $KV grant stops matching"
                )
            self._kv_key_scope = kv_key_scope
        if l1_backend is not None:
            self._l1_backend = l1_backend
            # its tables' rows and bytes measured every minute, off the loop (threetears.core.cache.l1_sizes)
            L1_SIZES.watch(l1_backend)
            # a cache built over the previous backend would keep answering from
            # it; drop it so the next access rebuilds over the new one.
            self._scan_cache = None
        if l2_client is not None:
            self._l2_client = l2_client
        if l3_pool is not None:
            self._l3_pool = _as_l3_backend(l3_pool)
            if isinstance(l3_pool, NotedKeysReader):
                # the pod's broker transport names a keys-unknown epoch's keys from the notes, on its own tenant
                self._noted_keys = l3_pool
        if self._l2_client is not None and self._kv_key_scope is None:
            raise L2ScopeNotConfiguredError(
                "an L2 client is wired with no kv_key_scope: every collection on this registry "
                "would write into the shared collections bucket under a key no per-principal "
                "grant can name. pass kv_key_scope=threetears.nats.kv_key_scope_for(...)"
            )

    @property
    def kv_key_scope(self) -> str | None:
        """the leading segment of every L2 key this registry's collections write.

        Read by :meth:`BaseCollection.l2_key` on every L2 access. ``None`` means unwired, which
        is legitimate for an L1-only or L3-only registry and is a hard error for one holding an
        L2 client. All three wiring paths are gated: :meth:`configure` and :meth:`bind_table`
        each refuse an L2 client with no scope, and ``l2_key`` backstops the
        ``nats_client=``-direct construction path, which reaches neither.

        :return: the scope segment, or ``None`` when no scope is wired
        :rtype: str | None
        """
        return self._kv_key_scope

    @property
    def l2_create_if_missing(self) -> bool:
        """whether this registry's collections may create the shared collections bucket.

        Read by :meth:`BaseCollection._ensure_kv` when it resolves the bucket. ``True``
        remains the default; ``False`` says this process BINDS the bucket and never
        declares it, which is what a principal whose grant carries ``STREAM.INFO`` and no
        ``STREAM.CREATE`` must say -- a refused create is never answered, so leaving the
        default would spend a JetStream deadline at every startup and then bind anyway.
        Three processes in THIS repo set it -- the registry server's heartbeat registry,
        its rbac registry, and the tool pod -- and the agent pod does too, from the SDK.
        Each pairs it with an eager
        :func:`~threetears.core.collections.bind_collections_bucket`. It also turns off
        :meth:`threetears.nats.NatsKvBucket._reopen`'s restart self-heal, which is safe
        only because the DECLARING IDENTITY -- the hub, in its own lifespan, via
        ``ensure_kv_bucket`` registered on ``NatsClient.add_reconnect_callback`` --
        re-declares the bucket on every NATS reconnect. Nothing else may.

        :return: ``True`` when a collection may create the bucket
        :rtype: bool
        """
        return self._l2_create_if_missing

    def register(
        self,
        collection: Any,
        *,
        l1_backend: Any = None,
        l2_client: Any = None,
        l3_pool: L3PoolLike | None = None,
    ) -> None:
        """Register a collection instance with optional per-collection overrides.

        :param collection: the collection, keyed by its ``table_name``; a later one for the same
            table replaces the earlier
        :ptype collection: Any
        :param l1_backend: L1 backend override for this table
        :ptype l1_backend: Any
        :param l2_client: L2 client override for this table
        :ptype l2_client: Any
        :param l3_pool: L3 override for this table, held or wrapped as :meth:`configure` says
        :ptype l3_pool: L3PoolLike | None
        :return: nothing
        :rtype: None
        :raises ValueError: when the registry already holds a collection for the table that
            declares its write generation differently. One table has one generation, so two
            classes for it that disagree would leave some of its writes advancing it and others
            not, and a follower reading "the generation did not move" as "nothing changed" wrong
        """
        table = collection.table_name
        held = self._collections.get(table)
        if held is not None and held is not collection:
            ours, theirs = _write_generation_kind(collection), _write_generation_kind(held)
            if ours != theirs:
                raise ValueError(
                    f"two collections for table {table!r} disagree on write_generation: "
                    f"{type(held).__name__} is {theirs} and {type(collection).__name__} is {ours}. "
                    f"a table has one write generation; give it one collection class, or declare "
                    f"the same write_generation on both"
                )
        self._collections = with_entry(self._collections, table, collection)
        if getattr(collection, "keeps_write_generation_in_l2", False) is True:
            # its generation is in L2 beside its rows, watched (threetears.epoch.follow_l2_kept_tables) or
            # read on demand (catch_up_l2_generations): following it is what makes this registry count
            # the table's broadcasts and its own advances
            self.follow_generation(table)
        if l1_backend or l2_client or l3_pool:
            given: dict[str, Any] = {}
            if l1_backend:
                given["l1_backend"] = l1_backend
            if l2_client:
                given["l2_client"] = l2_client
            if l3_pool:
                given["l3_pool"] = _as_l3_backend(l3_pool)
            self._overrides = with_entry(self._overrides, table, frozen(given))

    def bind_table(
        self,
        table_name: str,
        *,
        l1_backend: Any = None,
        l2_client: Any = None,
        l3_pool: L3PoolLike | None = None,
    ) -> None:
        """pin per-table backend overrides BEFORE the Collection is constructed.

        :class:`BaseCollection.__init__` reads ``l3_pool`` (and friends)
        from the registry via :meth:`get_l3_pool` immediately and then
        auto-registers. :meth:`register`'s ``l3_pool=`` kwarg records
        an override but fires too late -- the Collection has already
        snapped its pool from the registry default. ``bind_table``
        records the override under the table name so the subsequent
        Collection construction reads the intended backend on its
        first :meth:`get_l3_pool` call.

        used by multi-pool agent-side bootstraps (three-tier-task-01
        Phase C2: the rbac metadata Collections need a separate
        :class:`NatsProxyL3Backend` pool bound to ``system.platform.rbac``
        because the broker route different namespaces to different
        schemas). every key left as ``None`` is ignored so callers can
        layer l1 / l2 / l3 bindings independently.

        :param table_name: target table name (matches
            :attr:`BaseCollection.table_name` on the Collection that
            will later be constructed)
        :ptype table_name: str
        :param l1_backend: L1 backend override for this table, or
            ``None`` to leave any existing binding untouched
        :ptype l1_backend: Any
        :param l2_client: L2 client override for this table. requires the registry to
            already carry a ``kv_key_scope`` -- see the raise below
        :ptype l2_client: Any
        :param l3_pool: L3 override for this table, held or wrapped as :meth:`configure` says
        :ptype l3_pool: L3PoolLike | None
        :return: nothing
        :rtype: None
        :raises L2ScopeNotConfiguredError: if ``l2_client`` is given while this registry
            has no ``kv_key_scope``. this is the THIRD way an L2 client reaches a
            collection (after :meth:`configure` and ``BaseCollection(nats_client=)``) and
            it was the one with no gate, so a registry wired only through here reached
            production unscoped and failed later, from ``l2_key``, in a request path.
            there is deliberately no per-table ``kv_key_scope`` parameter: the scope
            identifies the PRINCIPAL, and one process is one principal, so a per-table
            value would let a single process write under two identities' scopes -- the
            precise thing scoping exists to prevent. set it on the registry
        """
        if l1_backend is None and l2_client is None and l3_pool is None:
            return
        if l2_client is not None and self._kv_key_scope is None:
            raise L2ScopeNotConfiguredError(
                f"bind_table({table_name!r}, l2_client=...) with no kv_key_scope on this "
                f"registry: that collection would write into the shared collections bucket "
                f"under a key no per-principal grant can name. configure the registry first "
                f"-- registry.configure(kv_key_scope=threetears.nats.kv_key_scope_for(...))"
            )
        given: dict[str, Any] = {}
        if l1_backend is not None:
            given["l1_backend"] = l1_backend
        if l2_client is not None:
            given["l2_client"] = l2_client
        if l3_pool is not None:
            given["l3_pool"] = _as_l3_backend(l3_pool)
        self._overrides = with_entry(
            self._overrides, table_name, with_entries(self._overrides.get(table_name, frozen()), given)
        )

    def get_collection(self, table_name: str) -> Any | None:
        """Look up a registered collection by table name."""
        return self._collections.get(table_name)

    def registered_tables(self) -> tuple[str, ...]:
        """the table of every collection registered here.

        :return: the table names, in registration order
        :rtype: tuple[str, ...]
        """
        return tuple(self._collections)

    def get_l1_backend(self, table_name: str) -> Any:
        """Get L1 backend for a collection (override or default)."""
        overrides = self._overrides.get(table_name, {})
        return overrides.get("l1_backend", self._l1_backend)

    def set_generation_source(self, source: GenerationSource) -> None:
        """wire the write generation negative-caching collections on this registry stamp absences with.

        Required before constructing any collection that sets
        :attr:`BaseCollection.negative_cache_max_age` and has an L3 pool: without it an absence
        could only be invalidated by timing, which races.

        :param source: the generation source, normally ``threetears.epoch``'s
        :ptype source: GenerationSource
        :return: nothing
        :rtype: None
        """
        self._generation_source = source

    def set_noted_keys_reader(self, reader: NotedKeysReader | None) -> None:
        """name the reader that resolves a keys-unknown epoch's keys from the change notes; ``None`` for none.

        :meth:`configure` takes an L3 transport that is one (the pod's broker transport); this sets another, or
        none, in which case such an epoch leaves this registry behind on its table (``keys_unknown``).

        :param reader: the reader, or ``None``
        :ptype reader: NotedKeysReader | None
        :return: nothing
        :rtype: None
        """
        self._noted_keys = reader

    def behind_reason(self, table_name: str) -> str | None:
        """why this registry is behind on ``table_name`` (a :data:`BEHIND_REASONS` key), ``None`` when it is not.

        :param table_name: the table
        :ptype table_name: str
        :return: the reason, or ``None``
        :rtype: str | None
        """
        return self._behind.get(table_name)

    def restored_epoch(self, table_name: str) -> str | None:
        """the epoch of the newest restored record (``EpochChange.restored``) of ``table_name`` this registry heard: a
        copy behind on it (``restored``) waits for the writer's full at or past it.

        :param table_name: the table
        :ptype table_name: str
        :return: the epoch, or ``None`` when none was heard
        :rtype: str | None
        """
        return self._restored_at.get(table_name)

    def set_l3_schema(self, schema: str | None) -> None:
        """name the schema this registry's L3 writes land in, so an agent-schema table's records name their schema.

        A process that writes L3 itself and records each write's change (an epoch source that keeps the change
        log) keys a ``TENANT_BY_SCHEMA`` table's records by the schema the write ran in
        (:func:`~threetears.core.collections.generation.advance_for_write`). Unset, such a collection refuses to
        be built, and an advance of one is refused: its records would go on ``_all``, where none of that schema's
        pods read the table. A process whose writes go through the broker (a pod) never needs it: the broker names
        the schema.

        :param schema: the schema, or ``None`` to leave it unnamed
        :ptype schema: str | None
        :return: nothing
        :rtype: None
        """
        self._l3_schema = schema

    @property
    def l3_schema(self) -> str | None:
        """the schema this registry's L3 writes land in (:meth:`set_l3_schema`), or ``None``.

        :return: the schema, or ``None`` when unset
        :rtype: str | None
        """
        return self._l3_schema

    @property
    def generation_source(self) -> GenerationSource | None:
        """the write generation source wired on this registry, or ``None``.

        :return: the source, or ``None`` when none is wired
        :rtype: GenerationSource | None
        """
        return self._generation_source

    @property
    def readable_generation_source(self) -> GenerationSource | None:
        """the wired source when it can read a table's generation, for absence caching; else ``None``.

        :return: the source, or ``None`` when none is wired or it can only advance
            (:func:`~threetears.core.collections.generation.source_reads`)
        :rtype: GenerationSource | None
        """
        return self._generation_source if source_reads(self._generation_source) else None

    # ------------------------------------------------------------------
    # Following a table's write generation
    # ------------------------------------------------------------------

    def follow_generation(self, table_name: str) -> None:
        """start keeping this registry's mark for ``table_name``'s write generation.

        A followed table's row broadcasts are counted against the generation each names, and a
        catch-up pass (``threetears.epoch.generation_catchup_tick``, or the key watcher beside it)
        judges the mark against the table's current generation and, when a broadcast was missed,
        applies the missed epochs' rows (:meth:`catch_up_generation`); never a drop. Whoever follows a
        table also schedules the pass. The table need not be registered as a collection -- an agent pod
        follows the access tables it holds only derived caches of.

        :param table_name: the table to follow
        :ptype table_name: str
        :return: nothing
        :rtype: None
        """
        self._generation_marks.follow(table_name)

    def generation_kept_in_l2(self, table_name: str) -> bool:
        """whether ``table_name``'s write generation is kept in L2 by the collection registered for it.

        Such a table's generation is not in the epoch bucket: :meth:`catch_up_l2_generations` judges it,
        and a pass over the epoch bucket leaves it alone.

        :param table_name: the table
        :ptype table_name: str
        :return: ``True`` when the registered collection keeps its generation in L2
        :rtype: bool
        """
        collection = self._collections.get(table_name)
        return getattr(collection, "keeps_write_generation_in_l2", False) is True

    async def catch_up_l2_generations(self) -> int:
        """one catch-up pass over the followed tables whose write generation is kept in L2, returning how many it caught up.

        Each table's generation is read from L2 (``BaseCollection.l2_write_generation``) and caught up
        (:meth:`catch_up_generation`) from the change records its writers keep beside it in L2
        (``BaseCollection.l2_epoch_change``): each epoch this registry did not hear every row of is
        applied row by row. A record L2 does not hold leaves it behind on the table -- serving what it
        holds, logged and counted -- never a drop. A table seen for the first time takes its mark. A generation that cannot be read is logged and that table is left as it was; the
        next pass reads again. The caller's scheduler drives the cadence, as for
        ``threetears.epoch.generation_catchup_tick``, which runs this pass too.

        :return: how many tables this pass applied missed epochs to
        :rtype: int
        """
        caught_up = 0
        judged = False
        for table_name in self._generation_marks.followed:
            collection = self._collections.get(table_name)
            if not self.generation_kept_in_l2(table_name) or collection is None:
                continue
            try:
                token = await collection.l2_write_generation()
            except GenerationUnavailableError as exc:
                # NOSILENT: nothing is applied and the mark does not move; the next pass reads again
                log.warning(
                    "write generation unavailable in L2; the table is left as it is and the next pass reads again",
                    extra={"extra_data": {"table": table_name, "error": str(exc)}},
                )
                continue
            judged = True
            # the records are beside the generation, in L2, and the collection reads them
            verdict = await self.catch_up_generation(table_name, token, changes=_L2KeptChanges(collection))
            if verdict is GenerationVerdict.MISSED and not self.behind_on(table_name):
                caught_up += 1
        if judged:
            # a pass that could read no generation judged nothing, and does not count as run
            self._l2_caught_up_at = time.monotonic()
        return caught_up

    @property
    def l2_catch_up_age(self) -> timedelta | None:
        """how long since the last :meth:`catch_up_l2_generations` pass ran here, for a health surface.

        :return: the time since it ran; ``None`` when no pass has run
        :rtype: timedelta | None
        """
        if self._l2_caught_up_at is None:
            return None
        return timedelta(seconds=time.monotonic() - self._l2_caught_up_at)

    def l2_kept_tables(self) -> tuple[str, ...]:
        """the followed tables whose generation is kept in L2, for a host that watches each one.

        :return: their names
        :rtype: tuple[str, ...]
        """
        return tuple(table for table in self._generation_marks.followed if self.generation_kept_in_l2(table))

    def watched_by(self, table_name: str, watching: Callable[[], bool]) -> None:
        """say that a follower watches ``table_name``'s generation, and how to ask whether it still does.

        Called by each follower that runs a watch on the table (``threetears.epoch.TableFollower``); more than
        one may. A cache derived from the table trusts what it holds only while every one of them
        answers ``True`` (:meth:`tables_trusted`). The follower withdraws with :meth:`not_watched_by`.

        :param table_name: the table
        :ptype table_name: str
        :param watching: answers whether this follower's watch is running now
        :ptype watching: Callable[[], bool]
        :return: nothing
        :rtype: None
        """
        self._watching = with_entry(self._watching, table_name, (*self._watching.get(table_name, ()), watching))

    def not_watched_by(self, table_name: str, watching: Callable[[], bool]) -> None:
        """withdraw one follower's watch on ``table_name``, as given to :meth:`watched_by`. Idempotent.

        :param table_name: the table
        :ptype table_name: str
        :param watching: the callable the follower registered
        :ptype watching: Callable[[], bool]
        :return: nothing
        :rtype: None
        """
        followers = self._watching.get(table_name)
        if followers is None:
            return
        remaining = tuple(each for each in followers if each is not watching)
        if remaining:
            self._watching = with_entry(self._watching, table_name, remaining)
        else:
            self._watching = without_entry(self._watching, table_name)

    def tables_trusted(self, table_names: Sequence[str]) -> bool:
        """whether every one of ``table_names`` is followed here and every watch on it is running.

        A cache derived from them may serve and store only while this holds: a broadcast that
        never arrives is caught by the table's generation only while it is followed and watched,
        and a table one follower claims is not trusted while that follower's watch is down, even
        when another's runs.

        :param table_names: the tables
        :ptype table_names: Sequence[str]
        :return: ``True`` when every table is followed and all its watches run now
        :rtype: bool
        """
        for table in table_names:
            followers = self._watching.get(table)
            if not self._generation_marks.follows(table) or not followers:
                return False
            if not all(watching() for watching in followers):
                return False
        return True

    @property
    def generation_marks(self) -> GenerationMarks:
        """this registry's per-table generation marks, for the pass that judges them.

        :return: the marks
        :rtype: GenerationMarks
        """
        return self._generation_marks

    def account_generation(self, table_name: str, token: str) -> None:
        """record an advance one of this registry's own writes made.

        A registry skips its own broadcasts, so the collection that advanced a generation says so
        here; otherwise a registry that both writes and follows a table would find every one of
        its own writes unheard.

        :param table_name: the table advanced
        :ptype table_name: str
        :param token: the generation the advance wrote
        :ptype token: str
        :return: nothing
        :rtype: None
        """
        self._generation_marks.account(table_name, token)

    async def catch_up_generation(
        self, table_name: str, token: str | None, *, changes: EpochChangeReader | None
    ) -> GenerationVerdict:
        """judge ``table_name``'s generation as just read, and apply every epoch this registry has not heard.

        The one operation a follower runs, at startup, on every generation pushed or read, and after
        a gap: fetch the change record of each advance after this registry's mark that it did not hear
        every row of, in order, and apply exactly its rows (:meth:`apply_epoch_change`). A gap never
        drops the table.

        - :attr:`~GenerationVerdict.CURRENT`: nothing to apply.
        - :attr:`~GenerationVerdict.FIRST_SIGHT`: the mark is taken at the generation read, the head.
          A follower starts before it serves the table, so it holds nothing older; nothing is re-read.
        - :attr:`~GenerationVerdict.MISSED`: each unheard epoch's record is applied and the mark moves.
          The epochs are read by walking the table's records after the mark (``changes_after``). A
          record L2 does not hold holds the mark there, while the epochs after it are still applied:
          the registry is behind on the table, keeps serving what it holds, logs and counts it once,
          and the next judgement walks again from the mark. A record the epoch log dropped for good
          (``record_dropped``) is never read again: the walk meets the same drop until the table is
          recovered as a lost log (:data:`BEHIND_REASONS`).
        - :attr:`~GenerationVerdict.REPLACED`: the generation's store was replaced, so the epochs
          between the mark and the replacement cannot be named. The registry is behind, as above,
          until the mark's own epochs can be read again.

        :param table_name: a followed table
        :ptype table_name: str
        :param token: the table's current generation, or ``None`` when its store holds none
        :ptype token: str | None
        :param changes: reads each epoch's change record from L2; ``None`` when this registry has no
            reader, so every unheard epoch leaves it behind
        :ptype changes: EpochChangeReader | None
        :return: the verdict before catching up; :attr:`~GenerationVerdict.CURRENT` too when every epoch
            since the mark had been heard in full, so nothing was applied
        :rtype: GenerationVerdict
        :raises KeyError: when ``table_name`` is not followed
        :raises GenerationUnavailableError: when a record cannot be read; nothing after it is applied
        """
        marks = self._generation_marks
        verdict = marks.judge(table_name, token)
        extent = changes if isinstance(changes, EpochLogExtent) else None
        if verdict is GenerationVerdict.REPLACED and token is not None and extent is not None:
            # a restored log holds what the change notes say changed after their floor: a mark at or past it
            # is carried to the restored log's start and walks every record; an older one is behind
            carried = await self._carry_over_restore(table_name, token, extent)
            if carried is None:
                return verdict
            verdict = carried
        if verdict is GenerationVerdict.CURRENT:
            recorded = marks.recorded(table_name)
            quiet = None
            if extent is not None and recorded is not None:
                quiet = await extent.quiet_after(table_name, recorded)
            # the table's newest epoch, read for the judgement, at or below the mark: where the data stands, whatever
            # floor the mark was adopted at (GenerationMarks.saw_newest; no read added). Its newest record that is not
            # quiet-time cleanup's when the log says it (read with the newest, EpochQuiet.newest_data): a cleanup record
            # changes nothing a reader sees, so it is never the data's mark (owner's ruling 2026-12-15, run 27)
            marks.saw_newest(table_name, _data_token(token, quiet))
            if quiet is not None:
                if quiet.aged_out:
                    # retention took the epochs after the mark: whether the table was written since, nobody
                    # can say, so this registry is behind on it -- serving, said and counted, never current
                    self._fall_behind(table_name, reason="aged_out", detail={"read": token, "recorded": recorded})
                    return verdict
                if quiet.through is not None:
                    # the log holds nothing of the table after the mark: the mark moves with the log, so a
                    # quiet table's follower stays inside its retention; where its data stands does not move
                    # (owner's ruling 2026-12-15: two copies of the same rows hold the same marks), so the move vouches
                    marks.vouch(table_name, quiet.through)
                    self._tell_caught_up(table_name)
            self._caught_up(table_name)
            return verdict
        if verdict is GenerationVerdict.FIRST_SIGHT:
            # the head is the mark: a process starts following before it serves, so it holds nothing
            # older to bring forward, and nothing is re-read from any tier
            marks.adopt_generation(table_name, token)
            quiet = None
            if extent is not None and token is not None:
                quiet = await extent.quiet_after(table_name, token)
            # the token read is the table's newest epoch: the data stands at it (":0" names none, and says nothing), or
            # at its newest record that is not quiet-time cleanup's, read with it (EpochQuiet.newest_data): two copies
            # of the same rows started either side of a cleanup record hold the same mark (owner's ruling 2026-12-15)
            marks.saw_newest(table_name, _data_token(token, quiet))
            if quiet is not None and quiet.through is not None:
                marks.vouch(table_name, quiet.through)
            # a cache derived from the table keeps its own marks, and starts them from this one; like the
            # table's own rows, what it holds was derived after following began, so nothing is dropped
            for registration in tuple(self._derived_caches.get(table_name, ())):
                first_sight = registration.on_first_sight or registration.on_caught_up
                if first_sight is not None:
                    first_sight()
            self._caught_up(table_name)
            return verdict
        if verdict is GenerationVerdict.REPLACED or token is None:
            self._fall_behind(
                table_name,
                reason="replaced",
                detail={"read": token, "recorded": marks.recorded(table_name)},
            )
            return verdict
        assert token is not None  # narrow: a MISSED verdict reads a generation
        recorded = marks.recorded(table_name)
        after = recorded if recorded is not None else f"{token.rpartition(':')[0]}:0"
        if changes is None:
            incarnation, _, count = after.rpartition(":")
            walk = EpochWalk(changes=(), complete=False, first_missing=f"{incarnation}:{int(count) + 1}")
        else:
            try:
                walk = await changes.changes_after(table_name, after, token)
            except GenerationUnavailableError as exc:
                self._fall_behind(table_name, reason="record_unreadable", detail={"after": after, "error": str(exc)})
                raise
        return await self._apply_walk(table_name, token, walk, verdict)

    async def _apply_walk(
        self, table_name: str, token: str, walk: EpochWalk, verdict: GenerationVerdict
    ) -> GenerationVerdict:
        """apply a walk of the log after the table's mark up to ``token``: :meth:`catch_up_generation`'s own loop, and
        the log's tail after a catch-up from the durable list (:meth:`catch_up_from_list`), so both apply a record the
        same way.

        :param table_name: a followed table
        :ptype table_name: str
        :param token: the table's generation the walk ends at
        :ptype token: str
        :param walk: the log's walk after the mark
        :ptype walk: EpochWalk
        :param verdict: the verdict before catching up
        :ptype verdict: GenerationVerdict
        :return: as :meth:`catch_up_generation` answers
        :rtype: GenerationVerdict
        """
        marks = self._generation_marks
        # one hole holds the mark, never the epochs after it: they are applied, and the next walk skips
        # them as heard. A record whose writer named no rows is a hole no later read fills; it is told
        # apart in the log and the counter from a record the log does not hold.
        hole: tuple[str, str] | None = None if walk.complete else (walk.first_missing or token, walk.reason)
        reached: str | None = None
        # the walk's records that are quiet-time cleanup's own: the mark moves past each, and the data never stands at
        # one (GenerationMarks.passed); function-local
        cleanups = frozenset(change.token for change in walk.changes if change.cleanup)
        applied_any = False
        # a load's intent record whose file a later record of this walk names is applied by that record alone: never
        # told as a wait for the writer's confirmation, which a start with no writer (data updates frozen) waited out
        # until the held cap tripped (superseded_intents' why: 1,627 such waits, 17.5 min to Ready, 2026-12-01)
        superseded = superseded_intents(walk.changes)
        if superseded:
            log.info(
                "a catch-up skipped load intent records a later record of the walk names the file of: each is applied "
                "by that record alone",
                extra={"extra_data": {"table": table_name, "intents": len(superseded)}},
            )
        for index, change in enumerate(walk.changes):
            if index:
                # a walk of many records yields between them, so the loop answers everything else between: each
                # record is bounded (256 KiB, about 4,000 keys), a walk of them is not (150 records of a 600,000-key
                # commit held the loop seconds in one turn, the loop-stall guard, 2026-11-25)
                await asyncio.sleep(0)
            if change.cleanup and not marks.heard_in_full(table_name, change.token):
                # quiet-time cleanup's own commit costs a copy nothing: every row it removed is stamped below its floor
                # F, so no reader of this registry loses anything, and its notes are never walked (one l3.noted_keys
                # read a batch on every pod, and a load overlapping the batch would name its keys in the bracket with
                # no epoch, each re-read from L3). Safe only because a cleanup commit is ONLY cleanup: a transaction
                # mixing a cleanup delete with any other write is refused on both sides (CallerTransaction, the hub's
                # broker; broker_generation.cleanup_mix_refusal)
                if hole is None:
                    reached = change.token
                # the walk's mark moves past it; where the data stands does not (owner's ruling 2026-12-15, run 27)
                marks.passed(table_name, change.token)
                applied_any = True
                _epochs_applied().labels(table=table_name).inc()
                continue
            if change.token in superseded and not marks.heard_in_full(table_name, change.token):
                if hole is None:
                    reached = change.token
                marks.applied(table_name, change.token)
                applied_any = True
                _epochs_applied().labels(table=table_name).inc()
                continue
            if change.restored and not marks.heard_in_full(table_name, change.token) and self._restore_unpaged(change):
                # a restored log's record: its bracket is never paged (EpochChange.restored)
                why = self._apply_restored(change)
                if why is not None:
                    hole = hole or (change.token, why)
                    continue
                if hole is None:
                    reached = change.token
                marks.applied(table_name, change.token)
                applied_any = True
                _epochs_applied().labels(table=table_name).inc()
                continue
            if change.keys_unknown and not marks.heard_in_full(table_name, change.token):
                # a commit too large to record names its keys in its delta file when its record names one, which
                # never expires; else in the change notes, read a page at a time
                if not await self._apply_file_keys(change):
                    why = await self._apply_noted_keys(change)
                    if why is not None:
                        hole = hole or (change.token, why)
                        continue
                if hole is None:
                    reached = change.token
                marks.applied(table_name, change.token)
                applied_any = True
                _epochs_applied().labels(table=table_name).inc()
                continue
            if (
                change.whole_table
                and change.delta_file_owed is not None
                and not change.prefixes
                and not marks.heard_in_full(table_name, change.token)
                and not await self._owed_written(change)
            ):
                # a reset whose file its owner still owes: nothing past it is applied (a later write applied before
                # the clear would be cleared by it), the table keeps what it holds, and the next pass reads again
                hole = hole or (change.token, OWED_FILE_WAIT)
                break
            if _reaches_nothing(change) and not marks.heard_in_full(table_name, change.token):
                # refused, never applied: the mark holds before it and the table is said behind (WHOLE_RECORD_REFUSED),
                # never current past a change it did not apply. Said once a stretch behind, as _fall_behind says it
                if self._behind.get(table_name) != WHOLE_RECORD_REFUSED:
                    _refuse_whole_record(change)
                hole = hole or (change.token, WHOLE_RECORD_REFUSED)
                continue
            if hole is None:
                reached = change.token
            if marks.heard_in_full(table_name, change.token):
                continue
            if change.whole_table:
                # the mark moves first, so a cache derived from the table that re-bases on the drop
                # starts from this epoch rather than distrusting the one it is already at
                marks.applied(table_name, change.token)
                await self.apply_epoch_change(change)
            else:
                await self.apply_epoch_change(change)
                marks.applied(table_name, change.token)
            applied_any = True
            _epochs_applied().labels(table=table_name).inc()
            # a turn a record: a walk of a large commit's records (150 of 4,000 keys each) was one turn of the loop
            await asyncio.sleep(0)
        if hole is not None:
            if reached is not None:
                _moved_past(marks, table_name, reached, cleanup=reached in cleanups)
                self._tell_caught_up(table_name)
            self._fall_behind(
                table_name,
                reason=hole[1],
                detail={"epoch": hole[0], "read": token, "recorded": marks.recorded(table_name)},
            )
            return verdict
        _moved_past(marks, table_name, token, cleanup=token in cleanups)
        self._tell_caught_up(table_name)
        self._caught_up(table_name)
        # every epoch since the mark was heard in full: the broadcasts had already done the catching up
        return verdict if applied_any else GenerationVerdict.CURRENT

    async def catch_up_from_list(
        self,
        table_name: str,
        token: str,
        *,
        root: Path,
        workers: ProcessWorkers,
        changes: EpochChangeReader,
    ) -> ListCatchUp:
        """catch a table whose mark the log's retention passed (``aged_out``) up from the durable list of its records
        (:mod:`~threetears.core.collections.delta_list`): each record the list holds after the mark applied from its
        delta file, in the list's order, then the log walked from where the list ends.

        WHY (owner's rulings 2026-12-04, "the copy catches up from the saved files" and "T7b is option B"): an aged-out
        copy waited for the writer's recovered full and read the whole table off the volume. The list holds every
        record of the table for as long as the files, so the copy reads exactly what it missed: rows read equal rows
        changed. Once records leave the log as soon as they are listed, this is every catch-up past the log, so it is
        exact and cheap, not a rare path.

        **Decided before anything is applied, never part way** (the owner's line: never start on the files and then
        fall into a whole read). The list's position for the mark, the list's records and, when the generation is past
        where the list ends, the log's walk from there are all read first, and every typed reason the list or that walk
        gives is answered with nothing applied: a wait (:data:`_LIST_WAITS`) or a recovery (every other: the copy waits
        for the writer's full, as before). Then every file is checked on the volume by name, and every file's keys are
        read: a record naming no file, a file not on the volume or unreadable (at the check or at its read), a reset
        whose file does not say the clear, a whole-table file that clears nothing, are each a recovery, typed, with
        nothing applied; an owed file not yet written (not on the volume, or gone or unreadable at its read) is a wait
        (:data:`OWED_FILE_WAIT`), with nothing applied. A
        failed load request's file (named unconfirmed) missing or unreadable is neither: the writer writes it again,
        so it is told to the copy at its place as a file to wait for, as the walk tells it.

        **Applied as the walk applies it.** A list entry names no key and no prefix, so every record is applied from its
        file, the way a keys-unknown record's is (:meth:`_apply_file_keys`): its keys told from the file
        (:meth:`_tell_keys`), after the prefixes the file clears (:meth:`_drop_reach`, as :meth:`_apply_file_prefixes`
        tells them) or the reset's clear (:meth:`drop_table`, as :meth:`_reset_file_reach`). Nothing is read off the
        volume while applying: each file's keys are those read above. The waits the walk keeps stay waits: an owed file
        written but not confirmed stops here (:data:`OWED_FILE_WAIT`), an unconfirmed file not yet confirmed is told to
        the copy as the walk tells it (:data:`UNCONFIRMED_FILE_WAIT`). The log's tail after the list goes through the
        walk's own loop (:meth:`_apply_walk`).

        Reads, by key: the mark's list position (about ``2 * log2(B)`` existence checks and ``log2(B)`` blocks for a
        list of B blocks), ``ceil(R / 128) + 1`` blocks for R records, an existence check and the keys of each of the R
        files, and the log from the list's end. Nothing from L3, no whole read, no timer.

        :param table_name: a followed table the catch-up found ``aged_out``
        :ptype table_name: str
        :param token: the table's generation as read now
        :ptype token: str
        :param root: the delta files' root
        :ptype root: Path
        :param workers: the worker processes the list's blocks are read in
        :ptype workers: ProcessWorkers
        :param changes: the epoch change log
        :ptype changes: EpochChangeReader
        :return: the files applied (each epoch, its file, whether keys-only), and why not caught up, if not
        :rtype: ListCatchUp
        :raises GenerationUnavailableError: when the log cannot be read (the pass fails and is tried again)
        :raises OSError: when the volume itself fails a read
        """
        marks = self._generation_marks
        mark = marks.recorded(table_name)
        if mark is None:
            return self._from_list_refused(table_name, "no_mark", (0, 0))
        try:
            at = await delta_list_position(changes, root, table_name, mark, workers=workers)
            if at.position is None:
                return self._from_list_refused(table_name, at.reason or "no_list", (at.blocks_read, 0), at.detail)
            listed = await delta_list_listed(root, table_name, at.position, workers=workers)
        except DeltaListMismatchError as exc:
            log.warning(
                "a table's durable list disagrees with the copy's mark: it is recovered, never read past",
                extra={"extra_data": {"table": table_name, "mark": mark, "error": str(exc)}},
            )
            return self._from_list_refused(table_name, "list_mismatch", (0, 0))
        blocks = (at.blocks_read, listed.blocks_read)
        if listed.span.outcome != "complete" or listed.reached is None:
            return self._from_list_refused(table_name, listed.span.reason or "list_gap", blocks)
        through = listed.reached.token
        records = listed.span.records
        ends, now = split_generation_token(through), split_generation_token(token)
        if ends is None or now is None or ends[0] != now[0]:
            return self._from_list_refused(table_name, "incarnation", blocks)
        walk: EpochWalk | None = None
        if now[1] > ends[1]:
            walk = await changes.changes_after(table_name, through, token)
            if not walk.complete:
                # the log let go of what the list has not reached (the list's writer away past the log's retention, or
                # a record dropped for good): list_behind_log, final; a log moved under the walk is judged next pass
                why = "list_behind_log" if walk.reason in ("aged_out", RECORD_DROPPED) else walk.reason
                walked = (
                    f"the log's walk answered {walk.reason}: from {through} to {token}; first missing "
                    f"{walk.first_missing}"
                )
                return self._from_list_refused(table_name, why, blocks, walked)
        elif through == mark:
            # the list vouches for nothing past the mark, and the log no longer can: nobody can say
            return self._from_list_refused(table_name, "list_behind_log", blocks)
        named = [record for record in records if not record.cleanup and not record.superseded]
        if any(record.file is None for record in named):
            return self._from_list_refused(table_name, "no_file_named", blocks)
        files = [record.file for record in named if record.file is not None]
        missing = frozenset(await asyncio.to_thread(_files_missing, root, files))
        gone = [record for record in named if record.file in missing]
        if any(record.confirmed for record in gone):
            # a confirmed file not on the volume never comes back: a recovery
            return self._from_list_refused(table_name, "file_missing", blocks)
        if any(record.owed is not None for record in gone):
            # WHY (2026-12-05): a file its table's owner still owes is not written until the owner writes it, marked
            # confirmed; the log's walk waits on it (OWED_FILE_WAIT), so the list waits too, with nothing applied, and
            # reads the list again next pass
            return self._from_list_refused(table_name, OWED_FILE_WAIT, blocks)
        # every file's keys read before anything is applied, the whole-table records' checked for what they clear.
        # WHY (2026-12-05): a file present at the existence check and deleted before its read (a fold that deletes,
        # in between) was found part way through applying: the records before it were applied and it was told to the
        # copy as a lost file of unknown keys, a whole reload past a catch-up left half done. Read first, it is refused
        # as one missing at the check is, with nothing applied, and nothing in the apply below reads the volume (a
        # listed reset's file included, handed to apply_epoch_change as read here). The keys are held until applied:
        # each is handed to the copy, which holds them all as heard until its merge anyway, so this holds nothing more.
        # WHY (2026-12-05): a failed load request's file (named unconfirmed, owed by nobody) missing or unreadable is
        # kept as why: the writer writes such a file again from L3, so the log's walk tells each copy to wait for it
        # (_apply_unconfirmed_prefixes, decision 29) and never recovers the table; the list did, sending a copy to the
        # writer's full for a file that comes back. It is told to the copy at its place below, as the walk tells it
        reaches: dict[str, DeltaKeys | str] = {}
        for record in named:
            assert record.file is not None  # noqa: S101 -- refused above
            reach = (
                "file_missing"
                if record.file in missing
                else await self._reach_of(table_name, record.token, record.file)
            )
            if isinstance(reach, str):
                if not record.confirmed and record.owed is None:
                    reaches[record.token] = reach
                    continue
                if record.owed is not None:
                    # WHY (2026-12-05): an owed file on the volume at the check and gone at its read, or there and
                    # unreadable, is not written yet as far as anyone can tell: the log's walk waits on it
                    # (_owed_written reads either as not written, OWED_FILE_WAIT) and its owner writes it, marked
                    # confirmed. The list refused it as a recovery from the writer's full; it now waits as the walk
                    # does, with nothing applied, as an owed file missing at the check does
                    return self._from_list_refused(table_name, OWED_FILE_WAIT, blocks)
                return self._from_list_refused(table_name, reach, blocks)
            if record.whole_table and record.reset and {} not in reach.prefixes:
                return self._from_list_refused(table_name, "reset_names_no_clear", blocks)
            if record.whole_table and not record.reset and not reach.prefixes:
                return self._from_list_refused(table_name, "whole_table_clears_nothing", blocks)
            reaches[record.token] = reach
        applied: list[tuple[str, str, bool]] = []
        ranges: list[tuple[str, int | None, int | None]] = []
        hole: tuple[str, str] | None = None
        reached: str | None = None
        # the list's records that are quiet-time cleanup's own (as the walk's); function-local
        cleanups = frozenset(record.token for record in records if record.cleanup)
        for record in records:
            if marks.heard_in_full(table_name, record.token):
                reached = record.token
                continue
            if record.cleanup or record.superseded:
                # as the walk: cleanup's own commit moves no key a reader sees, so the mark moves past it and the data
                # does not (GenerationMarks.passed); a superseded intent is applied by the later record naming its file
                if record.cleanup:
                    marks.passed(table_name, record.token)
                else:
                    marks.applied(table_name, record.token)
                reached = record.token
                _epochs_applied().labels(table=table_name).inc()
                continue
            assert record.file is not None  # noqa: S101 -- refused above
            reach = reaches[record.token]
            prefixes = [] if isinstance(reach, str) else [dict(prefix) for prefix in reach.prefixes]
            if isinstance(reach, str) or (not record.confirmed and record.owed is None and not reach.confirmed):
                # a failed load request's file, not yet written again from L3 (missing or unreadable, or reading
                # unconfirmed): the copy waits for it, as the walk tells it (_apply_unconfirmed_prefixes), with the
                # prefixes the file clears when it reads (none known when it does not: the wait holds every state)
                # WHY (2026-12-05): never the file's copy-only drops (DeltaKeys.copy_only). A failed request's drops
                # never apply (the writer's confirm leaves them out, DeltaRecreator._confirmed_delta), and the walk's
                # wait holds only the record's prefixes, which name none; held here, their states waited for the
                # confirm for nothing. A confirmed file never comes here: its drops apply with it below
                waited = (
                    prefixes
                    if isinstance(reach, str)
                    else [prefix for at, prefix in enumerate(prefixes) if at not in reach.copy_only]
                )
                _unconfirmed_files_waited().labels(table=table_name).inc()
                why = reach if isinstance(reach, str) else UNCONFIRMED_FILE_WAIT
                if not await self._wanted(table_name, record.token, record.file, why, prefixes=waited):
                    hole = (record.token, UNCONFIRMED_FILE_WAIT)
                    break
            elif record.owed is not None and not reach.confirmed:
                # a reset whose file its owner still owes: nothing past it is applied (as the walk, OWED_FILE_WAIT)
                hole = (record.token, OWED_FILE_WAIT)
                break
            else:
                self._tell_read_from(table_name, record.file, record.token)
                if record.reset:
                    # through the one sanctioned whole-table apply (apply_epoch_change), as the log's own reset record
                    # is: the table dropped with the clear its file says, then the file's keys. WHY (2026-12-05): its
                    # file's keys handed in as read above, where they were checked to say the clear, so the file is
                    # read once, never again between that check and the drop
                    await self.apply_epoch_change(
                        EpochChange(
                            table=table_name,
                            token=record.token,
                            whole_table=True,
                            reason=RESET_REASON,
                            delta_file=record.file,
                        ),
                        reset_file=reach,
                    )
                else:
                    if prefixes:
                        await self._drop_reach(
                            table_name,
                            prefixes,
                            reason=f"epoch {record.token} loaded or cleared key prefixes, applied from the durable list",
                            cleared=(prefixes, record.token),
                        )
                    await self._tell_keys(table_name, record.token, reach, record.file)
                applied.append((record.token, record.file, reach.keys_only))
                ranges.append((record.token, record.s_min, record.s_max))
            marks.applied(table_name, record.token)
            reached = record.token
            _epochs_applied().labels(table=table_name).inc()
            # a turn a record, as the walk
            await asyncio.sleep(0)
        log.info(
            "a table whose mark the epoch log aged past caught up from its durable list of delta files",
            extra={
                "extra_data": {
                    "table": table_name,
                    "mark": mark,
                    "through": through,
                    "records": len(records),
                    "files": len(applied),
                    "blocks": blocks,
                    "stopped": hole,
                }
            },
        )
        if hole is not None:
            if reached is not None:
                _moved_past(marks, table_name, reached, cleanup=reached in cleanups)
                self._tell_caught_up(table_name)
            self._fall_behind(
                table_name,
                reason=hole[1],
                detail={"epoch": hole[0], "read": token, "recorded": marks.recorded(table_name)},
            )
            return ListCatchUp(
                files=tuple(applied),
                reason=hole[1],
                ranges=tuple(ranges),
                position_blocks=blocks[0],
                range_blocks=blocks[1],
            )
        # the list's reach is a position its walk vouched, not a record of the table: the data stands at the newest
        # record applied (each was marked applied above), never at the reach (GenerationMarks.vouch)
        marks.vouch(table_name, through)
        self._tell_caught_up(table_name)
        if walk is not None:
            await self._apply_walk(table_name, token, walk, GenerationVerdict.MISSED)
        else:
            self._caught_up(table_name)
        return ListCatchUp(
            files=tuple(applied),
            reason=self._behind.get(table_name),
            ranges=tuple(ranges),
            position_blocks=blocks[0],
            range_blocks=blocks[1],
        )

    def _from_list_refused(
        self, table_name: str, why: str, blocks: tuple[int, int], detail: str | None = None
    ) -> ListCatchUp:
        """the list's answer when it cannot catch the table up, with nothing applied: a wait (:data:`_LIST_WAITS`), or a
        recovery (every other reason). The table stays behind as it was (``aged_out``), so the copy's recovery is the
        one it always took; the list's reason is said here.

        :param table_name: the table
        :ptype table_name: str
        :param why: the list's or the log's typed reason
        :ptype why: str
        :param blocks: the list blocks the position lookup and the range read opened before it was answered
        :ptype blocks: tuple[int, int]
        :param detail: the log's walk that decided it, as text (``DeltaListAt.detail``, or the catch-up's own walk:
            its reason, from where to where), said on the line; None when no walk decided it. Why (dev round 2,
            2026-12-10): ``list_behind_log`` alone did not say which walk, from where to where, decided it
        :ptype detail: str | None
        :return: the answer
        :rtype: ListCatchUp
        """
        wait = why in _LIST_WAITS
        log.warning(
            "a table whose mark the epoch log aged past cannot catch up from its durable list: "
            + (
                "it waits, and the next pass reads the list again" if wait else "it is recovered from the writer's full"
            ),
            extra={"extra_data": {"table": table_name, "why": why, "blocks": blocks, "walk": detail}},
        )
        return ListCatchUp(reason=why, recover=not wait, position_blocks=blocks[0], range_blocks=blocks[1])

    async def _reach_of(self, table_name: str, token: str, file: str) -> DeltaKeys | str:
        """what ``file`` reaches, read off the volume: :meth:`_file_reach` for a record the list names, which carries no
        :class:`EpochChange`.

        :param table_name: the table
        :ptype table_name: str
        :param token: the record's epoch, for the log
        :ptype token: str
        :param file: the file
        :ptype file: str
        :return: the reach, or ``file_missing`` / ``file_unreadable``
        :rtype: DeltaKeys | str
        :raises OSError: when the volume itself fails the read
        """
        return await self._file_reach(EpochChange(table=table_name, token=token, keys_unknown=True, delta_file=file))

    def _tell_read_from(self, table_name: str, file: str, token: str) -> None:
        """:meth:`_tell_file_read` for a record the list names.

        :param table_name: the table
        :ptype table_name: str
        :param file: the file
        :ptype file: str
        :param token: the epoch
        :ptype token: str
        :return: nothing
        :rtype: None
        """
        for registration in self._derived_caches.get(table_name, ()):
            if registration.on_file_read is not None:
                registration.on_file_read(file, token)

    async def _wanted(
        self,
        table_name: str,
        token: str,
        file: str,
        why: str,
        *,
        prefixes: Sequence[Mapping[str, str]] = (),
    ) -> bool:
        """:meth:`_file_wanted` for a record the list names: each copy waiting for files is told the file cannot be
        applied yet, with the prefixes its file clears (none known for a file that cannot be read). Only a failed load
        request's file is told so, never a commit too big to list: ``keys_unknown`` is always False. WHY (2026-12-05):
        a listed file found gone part way through the apply was told here as keys-unknown; every file is now read
        before anything is applied, so that case is refused first and the argument was removed

        :return: whether it was told (False: no derived cache waits for files)
        :rtype: bool
        """
        derived = tuple(self._derived_caches.get(table_name, ()))
        waiting = [registration for registration in derived if registration.on_file_wanted is not None]
        if not waiting:
            return False
        wanted = WantedFile(
            table=table_name,
            epoch=token,
            file=file,
            why=why,
            keys_unknown=False,
            prefixes=tuple(frozen(prefix) for prefix in prefixes),
        )
        log.warning(
            "an epoch's delta file the durable list names cannot be applied yet: each copy of the table waits, reading "
            "nothing from L3",
            extra={"extra_data": {"table": table_name, "epoch": token, "file": file, "why": why}},
        )
        await self._drop_reach(
            table_name,
            list(prefixes),
            reason=f"epoch {token}'s delta file cannot be applied yet ({why})",
            wanted=wanted,
        )
        return True

    async def apply_epoch_change(self, change: EpochChange, *, reset_file: DeltaKeys | None = None) -> None:
        """apply one epoch's change here, exactly as hearing each of its row broadcasts would.

        A record that names the whole table invalidates the table, because that is what its write did.

        :param change: the epoch's change record
        :ptype change: EpochChange
        :param reset_file: for a reset naming its delta file, that file's keys already read off the volume and found to
            say the clear (a catch-up from the durable list, :meth:`catch_up_from_list`), so it is not read again; None
            reads it here
        :ptype reset_file: DeltaKeys | None
        :return: nothing
        :rtype: None
        """
        if change.whole_table:
            if change.reason == RESET_REASON and change.delta_file_owed is not None and await self._owed_unread(change):
                # its owner has not written its file yet: never a drop of the table (the catch-up waits on it)
                pass
            elif change.reason == RESET_REASON:
                # a reset is the one whole-table change an operator makes: this process's own caches drop the table
                # here, through the one drop, whether its record names a file or not. A file saying the clear is read
                # first, so a cache taking files is told the clear and then the file's keys, never to reload
                cleared = (
                    await self._reset_file_reach(change, known=reset_file) if change.delta_file is not None else None
                )
                self.drop_table(
                    change.table,
                    reason=f"epoch {change.token} reset the table",
                    why="reset",
                    token=change.token,
                    cleared_by_file=cleared is not None,
                )
                if cleared is not None:
                    await self._apply_reset_file_keys(change, cleared)
            elif change.prefixes and change.delta_file is not None and change.delta_file_unconfirmed:
                if not await self._apply_unconfirmed_prefixes(change):
                    # no copy here waits for files: this process's own caches drop the prefixes, as for a load naming
                    # no file (a read-through of each key on demand, never a copy reading the prefixes)
                    await self.drop_partitions(
                        change.table,
                        change.prefixes,
                        reason=f"epoch {change.token} loaded key prefixes; its file is unconfirmed",
                    )
            elif change.prefixes and change.delta_file is not None and await self._apply_file_prefixes(change):
                pass
            elif change.prefixes:
                await self.drop_partitions(
                    change.table, change.prefixes, reason=f"epoch {change.token} loaded or cleared key prefixes"
                )
            elif change.partition:
                await self.drop_partition(
                    change.table, change.partition, reason=f"epoch {change.token} loaded a partition"
                )
            else:
                # the whole table with no key prefix, no partition and no reason: a migration a hub older than 0.96.4
                # announced. No writer of 0.97.0 or later records one (from 0.96.4 an announcement records a reset), so
                # from 0.98.0 it is refused, loudly: never a drop, which every copy read again whole (the
                # rolling_upgrade read and this drop stayed until 0.98.0: owner ruling 2026-12-03). The table is said
                # behind (the catch-up's walk never hands one here: it holds the mark before it, WHOLE_RECORD_REFUSED)
                _refuse_whole_record(change)
                self._fall_behind(change.table, reason=WHOLE_RECORD_REFUSED, detail={"epoch": change.token})
            return
        batched = self._key_batch_takers(change.table)
        if batched:
            # a cache that takes key batches (a copy) is told the record's keys once, as Arrow
            keys = text_key_batch([row.ids for row in change.rows])
            for registration in batched:
                # with the record's file: a copy keeps its write version on the change, no log read (order B3)
                _tell_key_batch(registration, keys, change.token, change.delta_file)
        others = len(self._derived_caches.get(change.table, ())) > len(batched)
        if change.rows and not others:
            # no cache here needs a row message (the copy, told the batch, is the table's only one, or none is): the
            # scans the table's rows feed drop, as a row's message would drop them, this process's collection of the
            # table (when it holds one) evicts the record's rows at once, and none is built. Why: a row message a key on
            # the loop held it 2.3 s for a commit of 150 records of 4,000 keys, and a pydantic message a row for nobody
            # held it 1.38 s over a 600,000-key commit's records (test_copy_follower_loop_stall; the loop-stall guard,
            # 2026-11-25), as :meth:`_tell_keys` and :meth:`_tell_noted_page` already avoid for a file's or the notes'
            # keys
            changed = change.rows
            await self._evict_collection_keys(
                change.table,
                len(changed),
                len(changed[0].ids),
                lambda start, stop: [(row.ids, row.l2_current_scope) for row in changed[start:stop]],
            )
            return
        for index, row in enumerate(change.rows):
            if index and not index % _NOTED_ROWS_PER_YIELD:
                # a record of many rows yields between runs of them, so the loop answers everything else between
                await asyncio.sleep(0)
            # stamped with the epoch, as its broadcast was: a derived cache counts it toward the advance
            await self._apply_row_message(
                CacheInvalidationMessage(
                    table=change.table,
                    ids=list(row.ids),
                    l2_current_scope=row.l2_current_scope,
                    generation=change.token,
                    bump_rows=len(change.rows),
                    columns=dict(row.columns) if row.columns is not None else None,
                ),
                batched=bool(batched),
            )

    async def _apply_unconfirmed_prefixes(self, change: EpochChange) -> bool:
        """apply a failed load request's epoch, whose record names its file unconfirmed (ruling C of 2026-11-23): from
        the file once the writer has written it again from L3 (marked confirmed), as any load's; until then never from
        the file (it may hold rows L3 never took) and never from L3: each copy waits for the writer, as for a lost file
        (decision 29), and asks it to confirm the file (:class:`~threetears.core.collections.delta_recreate.
        DeltaRecreator`).

        The wait is told as :data:`UNCONFIRMED_FILE_WAIT`: a file that reads is read again only once the writer has
        answered for it, so the copy never applies the request's own file.

        A record whose outcome says nothing of the load landed (:attr:`~threetears.core.collections.epoch_change.
        EpochChange.load_outcome`: none committed, no COMMIT in doubt) changed no row:
        nothing is applied, nothing dropped and nothing waited for; the volume is not read. A copy still waiting for
        the same file under the load's intent record is told it is read here (``on_file_read``), so that wait ends
        too. Why: every copy held the load's states and asked the writer every few seconds until it confirmed the
        file, for a load that wrote nothing (cobalt prod 2026-12-03). Each copy is then told the record
        (``on_file_landed_nothing``) and sends the writer one ask it never waits on, for a 0.96.5 writer holding the
        file waiting to be confirmed (0.96.6's rolling upgrade, the migrate step). The process that saved the file and
        kept it for this record (``OWN_DELTA_SAVES``) hands it to its fold's deletes here, at the record's epoch: no
        record of 0.96.6 needs its rows, nothing else would ever delete it, and a copy older than
        0.96.6 still waiting for it keeps it until it is past the epoch (decision 54), never the bare orphan sweep.
        The record is kept for this process's fold too (``OWN_DELTA_SAVES.records_landed_nothing``): a writer restarted
        while the load still ran left the file waiting to be confirmed, which an ask may never reach (``DeltaFolds``).
        An outcome absent, not read whole, naming rows committed or a COMMIT in doubt: as above.

        :param change: a whole-table record of key prefixes naming its file unconfirmed
        :ptype change: EpochChange
        :return: ``True`` once applied from the confirmed file, once each copy waiting for files is told to wait, or
            when nothing landed; ``False`` when no copy here waits for files, for this process's own caches to drop the
            prefixes
        :rtype: bool
        :raises OSError: when the volume itself fails the read (an errno): the pass fails and is tried again
        """
        assert change.delta_file is not None and change.prefixes  # noqa: S101 -- the caller's condition
        outcome = change.load_outcome
        if outcome is not None and outcome.nothing_landed:
            self._tell_file_read(change)
            # the process that saved the file kept it for this record alone: its fold's to delete once every copy is
            # past this epoch; and a writer restarted while the load ran lets go of the file its walk left waiting
            held = OWN_DELTA_SAVES.record_landed_nothing(change.delta_file, epoch=change.token)
            _unconfirmed_files_landed_nothing().labels(table=change.table).inc()
            log.warning(
                "a failed load request's epoch says nothing of it landed: nothing is applied and nothing waits for "
                "the writer",
                extra={
                    "extra_data": {
                        "table": change.table,
                        "epoch": change.token,
                        "file": change.delta_file,
                        "held": held,
                    }
                },
            )
            # MIGRATE STEP (0.96.6 rolling upgrade; remove once no 0.96.5 writer can run): each copy sends the writer
            # one ask for the file, never waited on
            for registration in self._derived_caches.get(change.table, ()):
                if registration.on_file_landed_nothing is not None:
                    registration.on_file_landed_nothing(change.delta_file, change.token)
            return True
        reach = await self._file_reach(change)
        if not isinstance(reach, str) and reach.confirmed:
            return await self._apply_file_prefixes(change, known=reach)
        why = reach if isinstance(reach, str) else UNCONFIRMED_FILE_WAIT
        _unconfirmed_files_waited().labels(table=change.table).inc()
        said = {"table": change.table, "epoch": change.token, "file": change.delta_file, "why": why}
        if change.unconfirmed_writer is not None:
            # a load's intent record, written before its first commit: its load may still run, so it is said as that,
            # at INFO. Handled exactly as a failed load's (a copy cannot tell a running load from a crashed one; the
            # writer answers pending while the loading writer's beat is kept). Why (dev, 2026-12-14): 27 healthy loads
            # in 15 minutes each logged "a failed load request" here, every wait ended by the load's own confirming
            # record (median 0.21 s, longest 5.8 s)
            log.info(
                "a load's intent record names its file unconfirmed while its load may still run: copies hold its "
                "states until the load's confirming record or the writer's answer, reading nothing from L3",
                extra={"extra_data": {**said, "writer": change.unconfirmed_writer}},
            )
        else:
            log.warning(
                "a failed load request's epoch names its file unconfirmed: copies wait for the writer to write it again "
                "from L3, reading nothing from L3 themselves",
                extra={"extra_data": said},
            )
        return await self._file_wanted(change, why, keys_unknown=False)

    async def _apply_file_prefixes(self, change: EpochChange, *, known: DeltaKeys | None = None) -> bool:
        """apply a load's or a clear's epoch from the delta file its record names: the table's own caches drop it as
        for any load; a derived cache that takes files (``on_file_prefixes``) is told the prefixes the file clears and
        the epoch, and every key the file names is applied as its row message would be, stamped with the epoch. A
        derived cache that takes none is told the record's prefixes, or drops the table, as before.

        Why: a copy of a table that opts in applies the change from the file, clearing its own rows under each prefix
        the file names and applying the file's rows, so no pod reads the load's rows back from L3
        (``docs/design-pod-delta-files.md``, decisions 17 and 23).

        A record naming copy prefixes (``EpochChange.copy_prefixes``, a commit that dropped rows from the copy only) is
        applied here too, and needs nothing of its own: its file's clears include them, so every copy is told them with
        the rest, while this process's L1, a cache of L3, drops only the record's own prefixes (L3 still holds every row
        under a copy prefix).

        :param change: a whole-table record naming its key prefixes and its delta file
        :ptype change: EpochChange
        :param known: the file's reach, already read; None reads it
        :ptype known: DeltaKeys | None
        :return: ``True`` once applied, or once each copy waiting for files is told the file cannot be had
            (:meth:`_file_wanted`); ``False`` when it cannot be had (missing or unreadable) and no copy waits for files,
            for the prefixes to be read again as before
        :rtype: bool
        :raises OSError: when the volume itself fails the read (an errno): the pass fails and is tried again
        """
        assert change.delta_file is not None and change.prefixes  # noqa: S101 -- the caller's condition
        reach = known if known is not None else await self._file_reach(change)
        if isinstance(reach, str):
            if await self._file_wanted(change, reach, keys_unknown=False):
                return True
            log.warning(
                "a load's or a clear's delta file cannot be had: its key prefixes are read again",
                extra={
                    "extra_data": {
                        "table": change.table,
                        "epoch": change.token,
                        "file": change.delta_file,
                        "why": reach,
                    }
                },
            )
            return False
        self._tell_file_read(change)
        # the table's own caches drop the load's reach; a copy is told the prefixes the file clears, then its keys
        await self._drop_reach(
            change.table,
            change.prefixes,
            reason=f"epoch {change.token} loaded or cleared key prefixes, applied from its delta file",
            cleared=([dict(prefix) for prefix in reach.prefixes], change.token),
        )
        await self._tell_keys(change.table, change.token, reach, change.delta_file)
        log.info(
            "a load's or a clear's epoch applied from its delta file",
            extra={
                "extra_data": {
                    "table": change.table,
                    "epoch": change.token,
                    "file": change.delta_file,
                    "cleared": [dict(prefix) for prefix in reach.prefixes[:20]],
                    "keys": reach.keys.num_rows,
                }
            },
        )
        return True

    async def _reset_file_reach(self, change: EpochChange, *, known: DeltaKeys | None = None) -> DeltaKeys | None:
        """what a reset's delta file says (a writer from 0.97): the clear, the one empty prefix, then the rows the
        reset's transaction wrote after it. :meth:`apply_epoch_change` drops the table here as for any reset
        (:meth:`drop_table`), telling a derived cache that takes files (``on_file_prefixes``, a copy) the clear in place
        of the reset, then :meth:`_apply_reset_file_keys` tells it every key the file names.

        Why (study of unknown keys, 2026-12-02, cause 2): a reset's record named no file, so every copy started the table
        again from a full and every reader following by key met "keys unknown" there. The file says the change exactly:
        the copy empties its table and applies the file's keys, work the size of the rows the reset wrote.

        :param change: a reset's record naming its delta file
        :ptype change: EpochChange
        :param known: the file's reach, already read; None reads it
        :ptype known: DeltaKeys | None
        :return: the file's reach; ``None`` when the file cannot be had or does not say the clear, for the reset to be
            applied as one naming no file (the table read again as on a first start): a lost reset file is one of the
            allowed whole reloads, never a wait for a recreate (the writer rebuilds a reset's lost file since 2026-12-05,
            ``DeltaRecreator._reset_lost``, but this path does not ask for it)
        :rtype: DeltaKeys | None
        :raises OSError: when the volume itself fails the read (an errno): the pass fails and is tried again
        """
        assert change.delta_file is not None  # noqa: S101 -- the caller's condition
        reach = known if known is not None else await self._file_reach(change)
        if isinstance(reach, str) or {} not in reach.prefixes:
            log.warning(
                "a reset's delta file cannot be had or does not say the clear: the table is read again as on a first "
                "start",
                extra={
                    "extra_data": {
                        "table": change.table,
                        "epoch": change.token,
                        "file": change.delta_file,
                        "why": reach if isinstance(reach, str) else "no_clear",
                    }
                },
            )
            return None
        return reach

    async def _apply_reset_file_keys(self, change: EpochChange, reach: DeltaKeys) -> None:
        """after a reset's drop (:meth:`drop_table`, the clear told to each cache taking files), every key its file
        names, at the reset's epoch: the rows the reset's transaction wrote after the clear.

        :param change: a reset's record naming its delta file
        :ptype change: EpochChange
        :param reach: what the file says (:meth:`_reset_file_reach`)
        :ptype reach: DeltaKeys
        :return: nothing
        :rtype: None
        """
        await self._tell_keys(change.table, change.token, reach, change.delta_file)
        log.info(
            "a reset's epoch applied from its delta file: the table cleared, then its rows",
            extra={
                "extra_data": {
                    "table": change.table,
                    "epoch": change.token,
                    "file": change.delta_file,
                    "keys": reach.keys.num_rows,
                }
            },
        )

    async def _apply_file_keys(self, change: EpochChange) -> bool:
        """apply a keys-unknown epoch's rows as its delta file names them, each as its row message would be, stamped
        with the epoch: a copy follower of the table applies the whole file from it, every row and delete marker.

        Why the file and not the change notes: the notes are short-lived, so a follower restarted from a checkpoint
        older than their coverage could never name the commit's keys and stayed behind; the file is kept as long as
        any copy may need it, and names exactly the commit's keys (``docs/design-pod-delta-files.md``, decision 21).

        :param change: a keys-unknown record
        :ptype change: EpochChange
        :return: ``True`` once every key the file names is applied, or once each copy waiting for files is told the
            file cannot be had (:meth:`_file_wanted`: never the notes, never L3); ``False`` when the record names no
            file, or the file cannot be had and no copy waits for files, for the notes to name the keys instead
        :rtype: bool
        :raises OSError: when the volume itself fails the read (an errno): the pass fails and is tried again
        """
        if change.delta_file is None:
            return False
        reach = await self._file_reach(change)
        if isinstance(reach, str):
            if await self._file_wanted(change, reach, keys_unknown=True):
                return True
            log.warning(
                "a keys-unknown epoch's delta file cannot be had: its keys are named from the change notes",
                extra={
                    "extra_data": {
                        "table": change.table,
                        "epoch": change.token,
                        "file": change.delta_file,
                        "why": reach,
                    }
                },
            )
            return False
        self._tell_file_read(change)
        await self._tell_keys(change.table, change.token, reach, change.delta_file)
        return True

    def _tell_file_read(self, change: EpochChange) -> None:
        """tell each cache derived from the change's table that takes it (``on_file_read``) that the epoch is applied
        from its delta file, before anything of it is told.

        :param change: the record, naming its delta file
        :ptype change: EpochChange
        :return: nothing
        :rtype: None
        """
        assert change.delta_file is not None  # noqa: S101 -- the callers' condition
        for registration in self._derived_caches.get(change.table, ()):
            if registration.on_file_read is not None:
                registration.on_file_read(change.delta_file, change.token)

    def _key_batch_takers(self, table_name: str) -> list[DerivedCacheRegistration]:
        """the caches derived from ``table_name`` told an epoch's keys as one Arrow batch (``on_keys``).

        :param table_name: the table
        :ptype table_name: str
        :return: the registrations
        :rtype: list[DerivedCacheRegistration]
        """
        return [registration for registration in self._derived_caches.get(table_name, ()) if registration.on_keys]

    async def _tell_keys(self, table_name: str, token: str, reach: DeltaKeys, file: str | None) -> None:
        """apply each key a delta file names, as its row message stamped with the epoch would be applied: a cache that
        takes key batches (a copy, ``on_keys``) is told them once, as the file's Arrow; every other one, and this
        process's own caches of the table, a row message a key, as before.

        Why: a commit too big to list names hundreds of thousands of keys (337,000 in the 2026-11-23 audit); a row
        message a key cost the loop a key at a time, and the copy a Python object a key (decision 35). A row message
        is built only for a cache that needs one: none when the copy is the table's only cache here.

        :param table_name: the table
        :ptype table_name: str
        :param token: the epoch
        :ptype token: str
        :param reach: what the file names
        :ptype reach: DeltaKeys
        :param file: the file, as the epoch's record names it
        :ptype file: str | None
        :return: nothing
        :rtype: None
        """
        batched = self._key_batch_takers(table_name)
        keys = reach.keys
        if batched:
            positional = keys.rename_columns([f"k{at}" for at in range(keys.num_columns)])
            for registration in batched:
                _tell_key_batch(registration, positional, token, file)
        others = len(self._derived_caches.get(table_name, ())) > len(batched)
        if not others:
            # no cache here needs a row message: the scans the table's rows feed still drop, as a row's would, through
            # the one local scan drop every write path takes (a cached scan names no keys to drop it by), and this
            # process's collection of the table (when it holds one) evicts the file's keys at once. Why: a row message
            # a key here was 707,699 _apply_row_message calls, 9.4 s of the writer's own serving process, over a 12-run
            # LSF load applying its own commits' files (reports evidence-2026-12-01-lsf-load)
            await self._evict_collection_keys(
                table_name,
                keys.num_rows,
                keys.num_columns,
                lambda start, stop: _key_runs(keys, start, stop),
            )
            return
        count = keys.num_rows
        for start in range(0, count, _NOTED_ROWS_PER_YIELD):
            if start:
                # a large commit yields between runs of its keys, so the loop answers everything else between
                await asyncio.sleep(0)
            # a run of keys as Python, for the caches that take a row message a key: bounded by the run
            run = keys.slice(start, _NOTED_ROWS_PER_YIELD)
            for values in zip(*(run.column(at).to_pylist() for at in range(run.num_columns)), strict=True):
                await self._apply_row_message(
                    CacheInvalidationMessage(table=table_name, ids=list(values), generation=token, bump_rows=count),
                    batched=bool(batched),
                )

    async def _file_reach(self, change: EpochChange) -> DeltaKeys | str:
        """what the delta file an epoch's record names reaches, read off the volume (its key columns and metadata).

        :param change: a record naming its delta file
        :ptype change: EpochChange
        :return: the reach; or why it cannot be had: ``file_missing`` (no volume mounted, or not on it) or
            ``file_unreadable`` (on it, and not a delta file of the table: truncated, garbage, another format, another
            table's or write's)
        :rtype: DeltaKeys | str
        :raises OSError: when the volume itself fails the read (an errno): the pass fails and is tried again
        """
        assert change.delta_file is not None  # noqa: S101 -- the callers' condition
        root = delta_files_root()
        if root is None:
            return "file_missing"
        try:
            return await asyncio.to_thread(read_delta_file_keys, root / change.delta_file, table=change.table)
        except FileNotFoundError:
            return "file_missing"  # NOSILENT: returned as why; the caller counts and logs it, or waits for the file
        except DeltaFileUnreadableError as exc:
            log.warning(
                "an epoch's delta file is on the volume and cannot be read",
                extra={
                    "extra_data": {
                        "table": change.table,
                        "epoch": change.token,
                        "file": change.delta_file,
                        "error": str(exc),
                    }
                },
            )
            return "file_unreadable"

    async def _owed_written(self, change: EpochChange) -> bool:
        """whether an owed file (``EpochChange.delta_file_owed``) may be applied: its owner wrote it, marked confirmed;
        or no delta files' volume is mounted here, so no file is ever read here and the record is applied as a reset
        naming a file this process cannot have (as before).

        :param change: a record naming an owed file
        :ptype change: EpochChange
        :return: whether it may be applied now
        :rtype: bool
        :raises OSError: when the volume itself fails the read (an errno): the pass fails and is tried again
        """
        if delta_files_root() is None:
            return True
        reach = await self._file_reach(change)
        return not isinstance(reach, str) and reach.confirmed

    async def _owed_unread(self, change: EpochChange) -> bool:
        """an owed reset handed here whose file is not written yet (the catch-up never hands one, :data:`OWED_FILE_WAIT`):
        applied as nothing, said, never as a drop of the table; the catch-up's next pass applies it from its file.

        :param change: an owed reset's record
        :ptype change: EpochChange
        :return: True when it was not applied (the file is not written), False to apply it as before
        :rtype: bool
        """
        if await self._owed_written(change):
            return False
        log.warning(
            "an owed reset's file is not written yet: nothing applied here, the table kept as held",
            extra={"extra_data": {"table": change.table, "epoch": change.token, "file": change.delta_file}},
        )
        return True

    async def _file_wanted(self, change: EpochChange, why: str, *, keys_unknown: bool) -> bool:
        """an epoch's file cannot be had: when a derived cache waits for files (``on_file_wanted``, a copy), the epoch
        is applied here by telling it so; nothing is read from L3 or the change notes (decision 29).

        The table's own caches drop it as a load's reach drops them (:meth:`_drop_reach`): which rows the file held is
        not known here. Each derived cache that waits is told the file; one that does not is told the record's prefixes
        as :meth:`drop_partitions` tells them. A commit too big to list is applied so only when every derived cache
        waits for files: one that does not needs its keys, which only the change notes can still name.

        :param change: the record
        :ptype change: EpochChange
        :param why: ``file_missing`` or ``file_unreadable``
        :ptype why: str
        :param keys_unknown: the record lists no rows (a commit too big to list)
        :ptype keys_unknown: bool
        :return: whether it was told (False: no derived cache waits for files, or a commit too big to list has one that
            does not; the caller takes the path before them)
        :rtype: bool
        """
        derived = tuple(self._derived_caches.get(change.table, ()))
        waiting = [registration for registration in derived if registration.on_file_wanted is not None]
        if not waiting or (keys_unknown and len(waiting) != len(derived)):
            # a copy then hears the commit's keys from the notes at the epoch, and waits for the file when it stages
            # them (it reads nothing from L3 either way)
            return False
        assert change.delta_file is not None  # noqa: S101 -- the callers' condition
        wanted = WantedFile(
            table=change.table,
            epoch=change.token,
            file=change.delta_file,
            why=why,
            keys_unknown=keys_unknown,
            # the states a commit too big to list wrote, only when its record says they are every one
            # (complete_scopes): what a copy loads from the full covering the file, never the whole table (decision 54
            # (c)); a record not marked complete may name a strict subset, so it names none here (None) and the copy
            # reloads the table whole; one marked complete naming no state is empty: nothing to reload.
            # A tuple, so every copy told it holds it as is
            scopes=complete_scopes(change.scopes),
            # a load's or a clear's reach, so a copy holds only the states it names (read-only, as told); with the
            # prefixes the file drops from the copy only (EpochChange.copy_prefixes): their states wait on it too
            prefixes=tuple(frozen(prefix) for prefix in (*(change.prefixes or ()), *(change.copy_prefixes or ()))),
            # a load's intent record whose file reads: said as a running load's wait, never a failure (WantedFile.intent)
            intent=why == UNCONFIRMED_FILE_WAIT and change.unconfirmed_writer is not None,
        )
        said = {"table": change.table, "epoch": change.token, "file": change.delta_file, "why": why}
        if wanted.intent:
            log.info(
                "a load's intent record's delta file is not confirmed yet: each copy of the table waits for the load's "
                "confirming record or the writer's answer, reading nothing from L3",
                extra={"extra_data": said},
            )
        else:
            log.warning(
                "an epoch's delta file cannot be had: each copy of the table waits for the writer to recreate it, "
                "reading nothing from L3",
                extra={"extra_data": said},
            )
        await self._drop_reach(
            change.table,
            change.prefixes or [],
            reason=f"epoch {change.token}'s delta file cannot be had ({why})",
            wanted=wanted,
        )
        return True

    def _restore_unpaged(self, change: EpochChange) -> bool:
        """whether a restored record (``EpochChange.restored``) is applied with its bracket unpaged: unless a copy of
        the table here takes keys but waits for no file (a copy of a table that does not opt in to delta files).

        Why that copy keeps today's paging: dropping it is a whole read of the table from L3 (its ``on_table_dropped``),
        and it has no writer's full to wait for. Reports opts every table its pods copy into delta files, so the shape
        is unused today; the bracket is paged for it as before, never read whole.

        :param change: a restored record
        :ptype change: EpochChange
        :return: whether it is applied unpaged (:meth:`_apply_restored`)
        :rtype: bool
        """
        return all(registration.on_file_wanted is not None for registration in self._key_batch_takers(change.table))

    def _apply_restored(self, change: EpochChange) -> str | None:
        """apply a restored log's record without paging its bracket: no index page, no L3 read.

        The bracket is everything the table had written since the restore's floor: paged, it was bracket-sized L3
        work on every pod for one fault. Instead, once a record: the table's cached scans and rows here drop (each read
        again by key when next asked, as after a reset, though no reset callback is told and no writer owes anything),
        and every cache derived from it that takes no keys is told the table dropped. A copy of a table that opts in to
        delta files keeps serving what it holds: the registry is behind on the table (``restored``) and the copy takes
        the writer's full at or past the record (``CopyFollower._wait_for_recovery``, :meth:`restored_epoch`), from
        whose version its next walk starts, past the record. A walk meeting the same record again while the copy waits
        drops nothing again.

        :param change: a restored record, :meth:`_restore_unpaged`
        :ptype change: EpochChange
        :return: ``None`` once applied (no copy here); else ``restored``, the :data:`BEHIND_REASONS` key
        :rtype: str | None
        """
        table_name = change.table
        derived = tuple(self._derived_caches.get(table_name, ()))
        if self._restored_at.get(table_name) != change.token:
            self._restored_at = with_entry(self._restored_at, table_name, change.token)
            WHOLE_TABLE_DROPS.count("restored", table=table_name)
            self.drop_local_scans(table_name)
            collection = self._collections.get(table_name)
            rows = collection.drop_cached_table() if collection is not None else 0
            for registration in derived:
                if registration.on_keys is None:
                    registration.on_table_dropped()
            log.warning(
                "a restored change log's record of a table: its keys are not paged; the table's cached rows here drop "
                "and are read by key when next asked for, and a copy of it reloads from the writer's full at or past "
                "the record",
                extra={
                    "extra_data": {
                        "table": table_name,
                        "epoch": change.token,
                        "l1_rows": rows,
                        "copies": sum(1 for registration in derived if registration.on_keys is not None),
                    }
                },
            )
        return "restored" if any(registration.on_keys is not None for registration in derived) else None

    async def _apply_noted_keys(self, change: EpochChange) -> str | None:
        """apply a keys-unknown epoch's rows as the change notes name them, each as its row message would be.

        The record's bracket (:attr:`~threetears.core.collections.epoch_change.EpochChange.noted_between`) holds
        every note its commit wrote; the reader names them a page at a time, each page applied before the next is
        read, so memory holds one page. Keys another commit wrote in the bracket are evicted too, which costs a
        read again and is never wrong. A whole-table note in the bracket is another commit's truncate or load,
        recorded as its own whole-table epoch.

        :param change: a keys-unknown record
        :ptype change: EpochChange
        :return: ``None`` once every page is applied; else the :data:`BEHIND_REASONS` key of why the keys cannot
            be named (no bracket or no reader: ``keys_unknown``)
        :rtype: str | None
        """
        reader = self._noted_keys
        if change.noted_between is None or reader is None:
            return "keys_unknown"
        async with aclosing(_noted_pages(reader, change.table, change.noted_between)) as pages:
            async for page in pages:
                if isinstance(page, str):
                    return page
                await self._tell_noted_page(change.table, page)
        return None

    async def _tell_noted_page(self, table_name: str, page: NotedKeysPage) -> None:
        """apply a page of keys the change notes name, each as its row message would be applied: a cache that takes key
        batches (a copy, ``on_keys``) is told the page once, as Arrow (:meth:`NotedKeysPage.key_batch`); every other
        one, and this process's own caches of the table, a row message a key. None is built when the copy is the
        table's only cache here: the table's cached scans drop, as a row's message would drop them.

        Why: a commit too big to list names hundreds of thousands of keys, a page of them at a time; a row message a key
        cost the copy a Python object a key and the loop a key at a time (decision 35), as for a delta file's keys
        (:meth:`_tell_keys`).

        :param table_name: the table
        :ptype table_name: str
        :param page: the page
        :ptype page: NotedKeysPage
        :return: nothing
        :rtype: None
        """
        batched = self._key_batch_takers(table_name)
        if batched and page.keys:
            keys = page.key_batch()
            for registration in batched:
                # the notes name no epoch a key: the keys are heard as a row message names them, with none (no file)
                _tell_key_batch(registration, keys, None, None)
        others = len(self._derived_caches.get(table_name, ())) > len(batched)
        if not others:
            # no cache here needs a row message: the scans drop, and this process's collection of the table (when it
            # holds one) evicts the page's keys at once
            noted = page.keys
            await self._evict_collection_keys(
                table_name,
                len(noted),
                len(noted[0]) if noted else 0,
                lambda start, stop: [(ids, None) for ids in noted[start:stop]],
            )
            return
        columns = page.columns or (None,) * len(page.keys)
        for index, (ids, held) in enumerate(zip(page.keys, columns, strict=True)):
            if index and not index % _NOTED_ROWS_PER_YIELD:
                # a page of many rows yields between runs of them, so the loop answers everything else between
                await asyncio.sleep(0)
            await self._apply_row_message(
                CacheInvalidationMessage(table=table_name, ids=list(ids), columns=None if held is None else dict(held)),
                batched=bool(batched),
            )

    async def resolve_behind_from_notes(self, table_name: str, since: datetime, token: str) -> str | None:
        """end being behind on ``table_name`` from its change notes, never by reading the table: every key its notes
        name since ``since`` is applied as its row message would be, and ``token`` becomes its mark.

        For a follower that knows when it last held the table current (``since``, on its own clock; the bracket
        starts the restore's margin before it, :func:`_notes_floor`, and ends :data:`_NOTES_CLOCK_SKEW` past now):
        every commit after its mark wrote notes in it, and every commit
        up to ``token`` (read before the notes) is among them. Keys another commit wrote in the bracket are read again
        harmlessly. A whole-table note in it (a reset, a file load, a large copy) names no reach: the table stays
        behind (``notes_whole``) and is never read whole for it.

        ``notes_whole`` is what every commit up to ``token`` may have changed, unknown: a full holding the table at or
        past ``token`` (every commit up to it folded, under its incarnation) holds each of them, so a follower that
        starts from the delta-files volume brings the table current by reloading it alone from such a full and
        adopting the full's version as its mark (the reload a lost log takes); its next catch-up walks the log from
        there and ends the behind. Said once a ``since``: the follower's mark does not move while behind, so every
        later pass asked from the same ``since`` and read a bracket that only grew, holding the same whole note, and
        got the same answer. Now such a pass is answered ``notes_whole`` with no notes
        read and no key told again (the first answer told each key before the whole note; any after it were never
        told either way); a new ``since``, or the table caught up, reads them again.

        :param table_name: a table this registry is behind on
        :ptype table_name: str
        :param since: when the follower last held it current, timezone-aware
        :ptype since: datetime
        :param token: the table's generation, read before this call
        :ptype token: str
        :return: ``None`` once resolved; else the :data:`BEHIND_REASONS` key of why the notes cannot say
        :rtype: str | None
        """
        reader = self._noted_keys
        if reader is None:
            return "notes_unavailable"
        if self._notes_whole_since.get(table_name) == since:
            return "notes_whole"  # the same stretch of notes, only grown: the same whole note (docstring)
        bracket = (_notes_floor(since), datetime.now(tz=since.tzinfo) + _NOTES_CLOCK_SKEW)
        keys = 0
        async with aclosing(_noted_pages(reader, table_name, bracket)) as pages:
            async for page in pages:
                if isinstance(page, str):
                    return page
                if page.whole_table:
                    self._notes_whole_since = with_entry(self._notes_whole_since, table_name, since)
                    log.warning(
                        "the change notes since a table was last current name a whole-table write: it stays behind "
                        "until it is reloaded from a full at or past the generation read; later passes from the same "
                        "point read no notes",
                        extra={
                            "extra_data": {
                                "table": table_name,
                                "since": since.isoformat(),
                                "token": token,
                                "keys_told": keys,
                            }
                        },
                    )
                    return "notes_whole"
                await self._tell_noted_page(table_name, page)
                keys += len(page.keys)
        self._generation_marks.adopt_generation(table_name, token)
        self._caught_up(table_name)
        self._tell_caught_up(table_name)
        log.info(
            "caught up on a table from its change notes, without reading it",
            extra={"extra_data": {"table": table_name, "since": since.isoformat(), "keys": keys, "token": token}},
        )
        return None

    def behind_on(self, table_name: str) -> bool:
        """whether this registry is behind on ``table_name``: an epoch it has not been able to apply.

        :param table_name: the table
        :ptype table_name: str
        :return: ``True`` while an epoch of the table awaits its change record
        :rtype: bool
        """
        return table_name in self._behind

    async def _carry_over_restore(
        self, table_name: str, token: str, extent: EpochLogExtent
    ) -> GenerationVerdict | None:
        """carry the mark over to a restored log that continues the mark's own, or say this registry is behind.

        :param table_name: the table
        :ptype table_name: str
        :param token: the generation read, under the restored log's incarnation
        :ptype token: str
        :param extent: what the log can say of its own reach
        :ptype extent: EpochLogExtent
        :return: the verdict against the carried mark; :attr:`~GenerationVerdict.REPLACED` when the log
            continues another incarnation than the mark's; ``None`` when this registry fell behind
        :rtype: GenerationVerdict | None
        :raises GenerationUnavailableError: when the log cannot be read
        """
        marks = self._generation_marks
        restored = token.rpartition(":")[0]
        lineage = await extent.continues(restored)
        recorded = marks.recorded(table_name)
        # a log still being restored (LogRestoring) continues nothing yet: replaced, as before, until its label lands
        if not isinstance(lineage, tuple) or recorded is None or recorded.rpartition(":")[0] != lineage[0]:
            return GenerationVerdict.REPLACED
        lost, covered = lineage
        if marks.continue_under(table_name, lost, restored, covered):
            return marks.judge(table_name, token)
        # the mark is older than the notes reach: an epoch it missed may be one no note names
        self._fall_behind(
            table_name,
            reason="record_lost",
            detail={
                "read": token,
                "recorded": recorded,
                "covered_from": None if covered is None else f"{lost}:{covered}",
            },
        )
        return None

    def _fall_behind(self, table_name: str, *, reason: str, detail: Mapping[str, Any]) -> None:
        """record that the catch-up of ``table_name`` stopped short, and say so where an operator will see it.

        :param table_name: the table
        :ptype table_name: str
        :param reason: why
        :ptype reason: str
        :param detail: what the judgement saw, for the log
        :ptype detail: Mapping[str, Any]
        :return: nothing
        :rtype: None
        """
        if self._behind.get(table_name) == reason:
            # said once when it began; the gauge says how long it lasts
            return
        self._behind = with_entry(self._behind, table_name, reason)
        _epochs_behind().labels(table=table_name, reason=reason).inc()
        _tables_behind().set(len(self._behind))
        log.error(
            "behind on a table: an epoch's change could not be applied; serving what this process holds. "
            f"{reason}: {BEHIND_REASONS.get(reason, 'see collection_epoch_behind_total')}",
            extra={"extra_data": {"table": table_name, "reason": reason, **detail}},
        )

    def _tell_caught_up(self, table_name: str) -> None:
        """tell every cache derived from ``table_name`` that this registry's mark for it moved.

        :param table_name: the table
        :ptype table_name: str
        :return: nothing
        :rtype: None
        """
        for registration in tuple(self._derived_caches.get(table_name, ())):
            if registration.on_caught_up is not None:
                registration.on_caught_up()

    def _caught_up(self, table_name: str) -> None:
        """record that ``table_name`` is caught up to the generation last judged.

        :param table_name: the table
        :ptype table_name: str
        :return: nothing
        :rtype: None
        """
        if table_name in self._notes_whole_since:
            self._notes_whole_since = without_entry(self._notes_whole_since, table_name)
        if table_name in self._behind:
            self._behind = without_entry(self._behind, table_name)
            _tables_behind().set(len(self._behind))
            log.info("caught up on a table after being behind", extra={"extra_data": {"table": table_name}})

    def drop_table(
        self,
        table_name: str,
        *,
        reason: str,
        why: str = "local",
        token: str | None = None,
        cleared_by_file: bool = False,
    ) -> None:
        """drop everything this process holds of ``table_name``, because a write changed the whole table.

        For a write whose reach is the table itself: a truncate, a file load, an announced migration,
        here or (through its epoch's change record) in another process. A missed broadcast never
        comes here; it is caught up epoch by epoch (:meth:`catch_up_generation`). Dropped, in this
        process only:

        - every cached scan that depends on the table;
        - every row of it in L1, through its collection, which also stops trusting this
          process's own L2 entries for the table (:meth:`BaseCollection.drop_cached_table`);
        - every entry of every cache derived from it (:meth:`register_derived_cache`).

        Always safe: the next read of anything dropped goes back to the durable tier.

        :param table_name: the table to drop
        :ptype table_name: str
        :param reason: why, for the log
        :ptype reason: str
        :param why: a ``WHOLE_TABLE_DROPS`` why, as ``collection_whole_table_drops_total`` counts it. A reset
            tells each derived cache that takes one (``on_table_reset``) in place of dropping it
        :ptype why: str
        :param token: a reset's generation token, when the record that told it names one: what ``on_table_reset`` is
            given, so a copy loading the table from the delta-files volume waits for a full at or past it
        :ptype token: str | None
        :param cleared_by_file: a reset whose delta file says the clear (:meth:`_reset_file_reach`): a derived cache
            that takes files (``on_file_prefixes``, a copy) is told the clear, the one empty prefix, at ``token`` in
            place of the reset, and its caller then tells it the file's keys; no copy reloads the table
        :ptype cleared_by_file: bool
        :return: nothing
        :rtype: None
        """
        WHOLE_TABLE_DROPS.count(why, table=table_name)
        self.drop_local_scans(table_name)
        collection = self._collections.get(table_name)
        rows = collection.drop_cached_table() if collection is not None else 0
        derived = tuple(self._derived_caches.get(table_name, ()))
        for registration in derived:
            if cleared_by_file and token is not None and registration.on_file_prefixes is not None:
                registration.on_file_prefixes([{}], token)
            elif why == "reset" and registration.on_table_reset is not None:
                registration.on_table_reset(token)
            else:
                registration.on_table_dropped()
        log.warning(
            "dropped a table from this process's caches; the next read of it goes to the durable tier",
            extra={
                "extra_data": {
                    "table": table_name,
                    "reason": reason,
                    "why": why,
                    "l1_rows": rows,
                    "derived_caches": len(derived),
                }
            },
        )

    async def drop_partitions(self, table_name: str, prefixes: Sequence[Mapping[str, str]], *, reason: str) -> None:
        """:meth:`drop_partition` for a load or a clear that reached several key prefixes: the table's own caches drop
        it once, and each derived cache that takes a partition is told each prefix.

        :param table_name: the table
        :ptype table_name: str
        :param prefixes: each key prefix, the leading key columns and their values as text
        :ptype prefixes: Sequence[Mapping[str, str]]
        :param reason: why, for the log
        :ptype reason: str
        :return: nothing
        :rtype: None
        """
        await self._drop_reach(table_name, prefixes, reason=reason)

    async def drop_partition(self, table_name: str, partition: Mapping[str, str], *, reason: str) -> None:
        """what a load from files whose reach is known does here: the table's own caches drop it whole, and each
        derived cache that takes a partition is told it in place of dropping everything.

        A load's rows all hold its constants (:attr:`~threetears.core.collections.epoch_change.EpochChange.partition`),
        so a cache that keeps the table whole (a copy follower) reads those rows again rather than the table. The
        collection's own L1 and its cached scans drop as :meth:`drop_table` drops them; every derived cache is told the
        partition (``on_partition``).

        :param table_name: the table
        :ptype table_name: str
        :param partition: the columns the load's rows hold, and their values as text
        :ptype partition: Mapping[str, str]
        :param reason: why, for the log
        :ptype reason: str
        :return: nothing
        :rtype: None
        """
        await self._drop_reach(table_name, [partition], reason=reason)

    async def _drop_reach(
        self,
        table_name: str,
        prefixes: Sequence[Mapping[str, str]],
        *,
        reason: str,
        wanted: WantedFile | None = None,
        cleared: tuple[list[dict[str, str]], str] | None = None,
    ) -> None:
        """drop the table's own cached rows under each prefix and tell each derived cache each prefix (or drop it, when
        it takes none).

        :param table_name: the table
        :ptype table_name: str
        :param prefixes: the reach
        :ptype prefixes: Sequence[Mapping[str, str]]
        :param reason: why, for the log
        :ptype reason: str
        :param wanted: the delta file the reach's epoch names and that cannot be had: each derived cache that waits for
            files (``on_file_wanted``) is told it in place of the prefixes (:meth:`_file_wanted`)
        :ptype wanted: WantedFile | None
        :param cleared: the prefixes the reach's delta file clears and its epoch, when it was read: each derived cache
            that takes files (``on_file_prefixes``) is told them in place of the record's prefixes (none when the file
            clears none) (:meth:`_apply_file_prefixes`)
        :ptype cleared: tuple[list[dict[str, str]], str] | None
        :return: nothing
        :rtype: None
        """
        self.drop_local_scans(table_name)
        collection = self._collections.get(table_name)
        # only the rows under the reach leave this process's L1, never the table's other slices
        # the derived caches are told after the drop, as before: its L1 work runs on a thread meanwhile
        rows = await collection.drop_cached_prefixes(prefixes) if collection is not None else 0
        derived = tuple(self._derived_caches.get(table_name, ()))
        for registration in derived:
            if wanted is not None and registration.on_file_wanted is not None:
                registration.on_file_wanted(wanted)
            elif cleared is not None and registration.on_file_prefixes is not None:
                if cleared[0]:
                    registration.on_file_prefixes(cleared[0], cleared[1])
            else:
                # every derived cache takes a slice (decision 33): only what is under each prefix leaves it
                for prefix in prefixes:
                    registration.on_partition(dict(prefix))
        log.info(
            # a copy told to wait for the file (wanted) reads nothing again: it holds the reach's states until the file
            # reads (dev, 2026-12-14: every intent wait said "derived copies read it again" while reading nothing).
            # Said so only when every derived cache here waits: one that takes no file is told the prefixes and reads
            (
                "a load's partition reached this process: its rows under the reach left L1, derived copies wait for "
                "its delta file"
                if wanted is not None and all(registration.on_file_wanted is not None for registration in derived)
                else "a load's partition reached this process: its rows under the reach left L1, derived copies read "
                "it again"
            ),
            extra={
                "extra_data": {
                    "table": table_name,
                    "reason": reason,
                    "prefixes": [dict(prefix) for prefix in prefixes[:20]],
                    "prefix_count": len(prefixes),
                    "l1_rows": rows,
                    # how many prefixes the table's reads are now checked against (a table drop forgets them)
                    "distrusted_prefixes": (
                        sum(collection.distrusted_prefixes().values()) if collection is not None else 0
                    ),
                    "derived_caches": len(derived),
                }
            },
        )

    @staticmethod
    def slice_as_row(
        table_name: str, on_row: Callable[[CacheInvalidationMessage], None]
    ) -> Callable[[Mapping[str, str]], None]:
        """an ``on_partition`` for a derived cache whose row handler evicts by a row's declared columns: each slice is
        handed to ``on_row`` as the row message its prefix makes (:meth:`CacheInvalidationMessage.of_slice`), so the
        entries under it go and nothing else; a handler that cannot place it drops as for a row that does not say
        what it reaches, as it already does.

        :param table_name: the table
        :ptype table_name: str
        :param on_row: the cache's row handler
        :ptype on_row: Callable[[CacheInvalidationMessage], None]
        :return: the slice handler
        :rtype: Callable[[Mapping[str, str]], None]
        """

        def on_slice(prefix: Mapping[str, str]) -> None:
            on_row(CacheInvalidationMessage.of_slice(table_name, prefix))

        return on_slice

    def register_derived_cache(
        self,
        table_name: str,
        *,
        on_row: Callable[[CacheInvalidationMessage], None],
        on_table_dropped: Callable[[], None],
        on_partition: Callable[[Mapping[str, str]], None],
        on_caught_up: Callable[[], None] | None = None,
        on_first_sight: Callable[[], None] | None = None,
        on_table_reset: Callable[[str | None], None] | None = None,
        on_file_prefixes: Callable[[Sequence[Mapping[str, str]], str], None] | None = None,
        on_file_wanted: Callable[[WantedFile], None] | None = None,
        on_keys: Callable[[Any, str | None], None] | None = None,
        on_file_read: Callable[[str, str], None] | None = None,
        on_file_landed_nothing: Callable[[str, str], None] | None = None,
        on_keys_with_file: Callable[[Any, str | None, str | None], None] | None = None,
    ) -> Callable[[], None]:
        """tell a cache derived from ``table_name`` about each row that changes, and when to drop it all.

        A derived cache holds answers computed from a collection table's rows -- who may see
        what, resolved from the access tables -- under keys that are not the table's primary
        key. It registers, per table, how one row message reaches its own entries:

        - ``on_row`` gets every row message for the table: each peer's broadcast, and each write
          this process makes itself (a registry skips its own broadcasts, and the writer's cache
          is as stale as anyone's). It evicts the entries that row reaches and nothing else. The
          message's ``columns`` carry what the publishing collection declared in
          :attr:`BaseCollection.invalidation_columns`; a message without them names only the
          primary key.
        - ``on_table_dropped`` is called only when the table is dropped here
          (:meth:`drop_table`). That is the one time the cache empties everything derived from
          the table.

        Both run synchronously inside the handling of the change and must not block. One that
        raises fails that handling: a peer's row is then not counted as heard, and the next
        catch-up pass drops the table.

        :param table_name: the table the cache is derived from
        :ptype table_name: str
        :param on_row: evicts the entries one row message reaches
        :ptype on_row: Callable[[CacheInvalidationMessage], None]
        :param on_table_dropped: drops every entry derived from the table
        :ptype on_table_dropped: Callable[[], None]
        :param on_caught_up: told when the registry's mark for the table moves after a catch-up, so a
            cache stamping what it derives with the mark takes the new one; ``None`` for none
        :ptype on_caught_up: Callable[[], None] | None
        :param on_first_sight: told when the registry first sights the table and takes its mark, so a cache
            keeping its own marks starts them there; ``None`` uses ``on_caught_up``. A first sight drops nothing
        :ptype on_first_sight: Callable[[], None] | None
        :param on_partition: told, in place of ``on_table_dropped``, each key prefix a load or a clear reaches (the
            columns its rows hold and their values), so the cache drops only the rows under it (decision 33: every
            derived cache takes slices; none is dropped whole for one)
        :ptype on_partition: Callable[[Mapping[str, str]], None]
        :param on_table_reset: told, in place of ``on_table_dropped``, an operator's reset of the table, so a copy
            reads it again as on a first start, given the reset's generation token when known (else None); ``None``
            drops it all
        :ptype on_table_reset: Callable[[str | None], None] | None
        :param on_file_prefixes: told, in place of ``on_partition``, the key prefixes a load's or a clear's delta file
            clears and the epoch (:class:`DerivedCacheRegistration`); ``None`` takes ``on_partition``
        :ptype on_file_prefixes: Callable[[Sequence[Mapping[str, str]], str], None] | None
        :param on_file_wanted: told, in place of the rest, an epoch's delta file the registry could not apply (missing
            or unreadable), so a copy waits for the writer to recreate it (:class:`DerivedCacheRegistration`); ``None``
            keeps the paths before it
        :ptype on_file_wanted: Callable[[WantedFile], None] | None
        :param on_keys: told, in place of ``on_row`` a key, an epoch's keys as one Arrow batch (an epoch record's rows,
            a delta file's keys) and the epoch (:class:`DerivedCacheRegistration`); ``None`` is told each by ``on_row``
        :ptype on_keys: Callable[[pyarrow.Table, str | None], None] | None
        :param on_file_read: told the file and the epoch when an epoch is applied from its delta file, before anything
            of it (:class:`DerivedCacheRegistration`); ``None`` is told nothing
        :ptype on_file_read: Callable[[str, str], None] | None
        :param on_file_landed_nothing: told the file and the epoch of a record saying nothing of its load landed, after
            ``on_file_read`` (:class:`DerivedCacheRegistration`); ``None`` is told nothing
        :ptype on_file_landed_nothing: Callable[[str, str], None] | None
        :param on_keys_with_file: told, in place of ``on_keys`` (still set, to take key batches), the same batch and
            epoch and the delta file the epoch's record names, None when none came with them
            (:class:`DerivedCacheRegistration`); ``None`` is told by ``on_keys``
        :ptype on_keys_with_file: Callable[[pyarrow.Table, str | None, str | None], None] | None
        :return: a call that removes the registration
        :rtype: Callable[[], None]
        """
        registration = DerivedCacheRegistration(
            on_row=on_row,
            on_table_dropped=on_table_dropped,
            on_caught_up=on_caught_up,
            on_first_sight=on_first_sight,
            on_partition=on_partition,
            on_table_reset=on_table_reset,
            on_file_prefixes=on_file_prefixes,
            on_file_wanted=on_file_wanted,
            on_keys=on_keys,
            on_file_read=on_file_read,
            on_file_landed_nothing=on_file_landed_nothing,
            on_keys_with_file=on_keys_with_file,
        )
        self._derived_caches = with_entry(
            self._derived_caches, table_name, (*self._derived_caches.get(table_name, ()), registration)
        )

        def remove() -> None:
            registrations = self._derived_caches.get(table_name, ())
            if registration in registrations:
                left = tuple(each for each in registrations if each is not registration)
                self._derived_caches = (
                    with_entry(self._derived_caches, table_name, left)
                    if left
                    else without_entry(self._derived_caches, table_name)
                )

        return remove

    def has_derived_caches(self, table_name: str) -> bool:
        """whether any cache derived from ``table_name`` is registered here.

        For a caller about to build row messages only to hand them to derived caches: a bulk
        load on a registry with none builds nothing.

        :param table_name: the table
        :ptype table_name: str
        :return: ``True`` when at least one derived cache is registered for the table
        :rtype: bool
        """
        return bool(self._derived_caches.get(table_name))

    def tell_derived_caches(self, message: CacheInvalidationMessage) -> None:
        """hand one row message to every cache derived from its table: within :meth:`keys_told` of its table, only to
        those that take no key batches (the rest were told the write's keys as one batch).

        :param message: the row message
        :ptype message: CacheInvalidationMessage
        :return: nothing
        :rtype: None
        """
        for registration in self._row_takers(message.table):
            registration.on_row(message)

    def _row_takers(self, table_name: str) -> tuple[DerivedCacheRegistration, ...]:
        """the caches derived from ``table_name`` a row message of it is handed to now: every one, less those that take
        key batches within :meth:`keys_told` of the table.

        :param table_name: the table
        :ptype table_name: str
        :return: the registrations
        :rtype: tuple[DerivedCacheRegistration, ...]
        """
        registrations = tuple(self._derived_caches.get(table_name, ()))
        if (self._origin_id, table_name) not in _KEYS_TOLD.get():
            return registrations
        return tuple(registration for registration in registrations if registration.on_keys is None)

    def takes_key_batches(self, table_name: str) -> bool:
        """whether a cache derived from ``table_name`` takes key batches (a copy, ``on_keys``): a writer then tells it
        a write's keys once, as Arrow (:meth:`keys_told`).

        :param table_name: the table
        :ptype table_name: str
        :return: whether one does
        :rtype: bool
        """
        return bool(self._key_batch_takers(table_name))

    def needs_row_messages(self, table_name: str) -> bool:
        """whether a row message of ``table_name`` built now would reach a derived cache (:meth:`tell_derived_caches`):
        a writer with no bus builds none when none would.

        :param table_name: the table
        :ptype table_name: str
        :return: whether one would
        :rtype: bool
        """
        return bool(self._row_takers(table_name))

    @contextmanager
    def keys_told(self, table_name: str, keys: Any, generation: str | None) -> Iterator[None]:
        """tell every cache derived from ``table_name`` that takes key batches (a copy, ``on_keys``) a local write's
        keys once, as one Arrow batch at the write's epoch; within the block (and the tasks it starts), the write's row
        messages reach only the caches that take none. Why: a row message a key handed to the copy built a Python list
        a key on the event loop, part of ~10 s of loop stalls over a 40-minute local burst replay (2026-11-24); keys
        are Arrow end to end. A row message is still built for the bus, whose envelope names one row.

        :param table_name: the table written
        :ptype table_name: str
        :param keys: the write's keys (``delta_files.entity_key_batch``)
        :ptype keys: pyarrow.Table
        :param generation: the epoch the write's commit advanced the table to, or None
        :ptype generation: str | None
        :return: a block
        :rtype: Iterator[None]
        """
        for registration in self._key_batch_takers(table_name):
            # a local write's keys come with no record: no file named
            _tell_key_batch(registration, keys, generation, None)
        token = _KEYS_TOLD.set(_KEYS_TOLD.get() | {(self._origin_id, table_name)})
        try:
            yield
        finally:
            _KEYS_TOLD.reset(token)

    def row_message(
        self,
        table_name: str,
        entity_id: Any,
        *,
        l2_key_current: bool = False,
        generation: str | None = None,
        bump_rows: int | None = None,
        columns: Mapping[str, str | None] | None = None,
    ) -> CacheInvalidationMessage:
        """build the row message this registry publishes for one changed row.

        :param table_name: the row's table
        :ptype table_name: str
        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param l2_key_current: whether a revision-fenced write left this registry's scoped L2 key
            holding the newest value
        :ptype l2_key_current: bool
        :param generation: the write generation the row's commit advanced to, or ``None``
        :ptype generation: str | None
        :param bump_rows: how many row messages that advance covers, or ``None``
        :ptype bump_rows: int | None
        :param columns: the declared invalidation columns' values, or ``None``
        :ptype columns: Mapping[str, str | None] | None
        :return: the message, stamped with this registry's origin
        :rtype: CacheInvalidationMessage
        """
        values = entity_id if isinstance(entity_id, tuple) else (entity_id,)
        return CacheInvalidationMessage(
            table=table_name,
            ids=[key_text(v) for v in values],  # convert at border: invalidation wire-envelope pk values
            origin=self._origin_id,
            l2_current_scope=self._kv_key_scope if l2_key_current else None,
            generation=generation,
            bump_rows=bump_rows if generation is not None else None,
            columns=dict(columns) if columns is not None else None,
        )

    @property
    def scan_cache(self) -> ScanCache:
        """the pod's visibility-scan cache, created on first use.

        Built over the DEFAULT L1 backend rather than a per-table override: a
        scan spans tables (its visibility predicate reads the RBAC tables), so
        it has no single owning table's backend to live in. It caches a scan only while every
        table the scan depends on is followed with its watch running (:meth:`tables_trusted`).

        :return: the scan cache
        :rtype: ScanCache
        """
        if self._scan_cache is None:
            self._scan_cache = ScanCache(self._l1_backend, trusted=self.tables_trusted)
        return self._scan_cache

    def get_l2_client(self, table_name: str) -> Any:
        """Get L2 client for a collection (override or default)."""
        overrides = self._overrides.get(table_name, {})
        return overrides.get("l2_client", self._l2_client)

    def get_l3_pool(self, table_name: str) -> L3Backend | None:
        """Get L3 pool for a collection (override or default)."""
        overrides = self._overrides.get(table_name, {})
        return cast("L3Backend | None", overrides.get("l3_pool", self._l3_pool))

    # ------------------------------------------------------------------
    # Cache coherence -- cross-pod L1 invalidation via typed NATS pub/sub
    # ------------------------------------------------------------------

    async def start_invalidation_listener(self, nats_client: TypedSubscriber) -> None:
        """subscribe to cache invalidation signals from other pods.

        wire envelope is :class:`CacheInvalidationMessage` -- typed
        Pydantic, serialized via ``model_dump_json()``. on receipt the
        listener evicts the named entity from local L1 cache for the
        matching collection. callers must invoke after every
        Collection has registered.

        narrow exception scope: malformed payloads (Pydantic
        :class:`ValidationError`) and unknown-table receipts log and
        skip; programming errors (``AttributeError`` / ``TypeError``)
        propagate so wrapper drift / collection-misregistration
        surfaces immediately rather than as silent
        invalidation-skips.

        **idempotent while a listener is live.** a second call is a
        no-op rather than a second consumer: two subscriptions on one
        subject in one process means every broadcast is handled twice,
        and a teardown that releases one of them leaves the other
        running. call :meth:`stop_invalidation_listener` first to
        rebind to a different client.

        :param nats_client: connected typed NATS wrapper client (a NatsClient, or anything that subscribes a model and unsubscribes)
        :ptype nats_client: TypedSubscriber
        :return: nothing
        :rtype: None
        :raises SubscribeError: if the underlying subscribe fails to
            register (transport / config error)
        """
        if self._invalidation_subscription is not None:
            log.debug(
                "Invalidation listener already running",
                extra={"extra_data": {"subject": Subjects.cache_invalidate().path}},
            )
            return

        async def _on_invalidation(message: CacheInvalidationMessage) -> None:
            # Skip invalidations this registry published itself. A single
            # pod both publishes and subscribes on this subject; acting on
            # our own broadcast would evict the L1 row save_entity just
            # wrote, so a subsequent L1-only read of that entity (e.g. an
            # entity field accessor) would miss. The broadcast exists to
            # evict OTHER pods, which carry a different origin.
            if message.origin is not None and message.origin == self._origin_id:
                return
            await self._hear_broadcast(message)

        # SubscribeError propagates deliberately: cache coherence is not
        # optional, so a process that cannot subscribe must fail its startup
        # rather than run on silently as an island. Both fields stay unset on
        # that path, so a failed start leaves nothing behind for ``stop`` to
        # find and a retry is a clean first start.
        # sender-posture: unauthenticated open S3 -- the body names what to evict and the L2 scope
        subscription = await nats_client.subscribe_typed(
            subject=Subjects.cache_invalidate(),
            message_type=CacheInvalidationMessage,
            cb=_on_invalidation,
        )
        self._nats_client = nats_client
        self._invalidation_subscription = subscription

    async def _hear_broadcast(self, message: CacheInvalidationMessage) -> None:
        """apply a peer's broadcast: each row it names, in order, then count them toward their advance.

        A message naming many rows (:attr:`CacheInvalidationMessage.rows`) is told to a cache that takes key batches
        (a copy, ``on_keys``) once, as one Arrow batch made from the wire's buffers (decision 35: no Python object a
        key in the copy); a row message a row is built only when something here applies rows one at a time (this
        process holds the table as a collection, or a cache of it takes rows). A one-row message is the row message
        the copy coalesces with its neighbours (``CopyFollower._flush_rows``).

        :param message: the broadcast
        :ptype message: CacheInvalidationMessage
        :return: nothing
        :rtype: None
        """
        table, generation, bump_rows, rows = message.table, message.generation, message.bump_rows, message.rows
        # an advance this registry already applied from its epoch's record (the catch-up ran before the broadcast
        # landed) was told to the caches that take key batches then: told again, the copy read its keys from L3
        # twice for one change (the live refresh test, 2026-11-24). Every other cache still hears each row
        told = generation is not None and self._generation_marks.heard_in_full(table, generation)
        if rows is None:
            await self._apply_row_message(message, batched=told)
            # Counted as heard only once everything above has run to the end: a row whose
            # eviction raised part-way is one this registry cannot vouch for, and leaving it
            # uncounted is what makes the next catch-up apply its epoch's change record. A message naming no
            # generation -- a table not switched on, an older publisher -- counts nothing.
            if generation is not None and bump_rows is not None:
                self._generation_marks.hear(table, generation, bump_rows)
            return
        batched = [] if told else self._key_batch_takers(table)
        if batched:
            keys = key_batch(rows)
            for registration in batched:
                # a broadcast names no file: the record is not read for it (the copy learns it at its take)
                _tell_key_batch(registration, keys, generation, None)
        takes_rows = any(registration.on_keys is None for registration in self._derived_caches.get(table, ()))
        if not takes_rows:
            # nothing here applies a row one at a time (the copy, told the batch, is the table's only cache, or none
            # is): the scans the table feeds drop, as each row's message would drop them, this process's collection of
            # the table (when it holds one) evicts the message's rows at once, and no message a row is built.
            # Counted once everything has run to the end: an eviction that raised leaves the message uncounted
            scope = message.l2_current_scope
            await self._evict_collection_keys(
                table,
                rows.count,
                len(rows.keys),
                lambda start, stop: [(ids, scope) for ids in row_ids(rows, start, stop)],
            )
            if generation is not None and bump_rows is not None:
                self._generation_marks.hear(table, generation, bump_rows, rows=rows.count)
            return
        # A run of rows a turn, each run's row messages built as it comes (``each_row(start, stop)``), and the rows
        # applied to the end counted toward their advance once for the message, as the path above counts them; a row
        # whose eviction raised part-way, and every row after it, stays uncounted, as a row message a row left it.
        # Why: every row message built up front was one turn of the loop a row (0.10 s for a message of 25,000 keys),
        # and a count a row rebuilt the table's mark a row, copying every advance it holds heard and waiting: 194 us a
        # row with 4,000 waiting, 9.7 s of the loop over a message of 50,000 keys (3.5 us with none; 2026-11-25)
        applied = 0
        try:
            for start in range(0, rows.count, _NOTED_ROWS_PER_YIELD):
                if start:
                    # a message of many rows yields between runs of them, so the loop answers everything else between
                    await asyncio.sleep(0)
                for row in message.each_row(start, start + _NOTED_ROWS_PER_YIELD):
                    await self._apply_row_message(row, batched=bool(batched) or told)
                    applied += 1
        finally:
            if applied and generation is not None and bump_rows is not None:
                self._generation_marks.hear(table, generation, bump_rows, rows=applied)

    async def _evict_collection_keys(
        self,
        table_name: str,
        count: int,
        width: int,
        run: Callable[[int, int], Sequence[tuple[Sequence[str], str | None]]],
    ) -> None:
        """apply ``count`` changed rows of ``table_name`` at once, where no cache here takes a row message: what
        :meth:`_apply_row_message` does a row, done once for them all. The table's scans drop once; this process's
        collection of the table, when it holds one, deletes each row's L2 entry it may hold and then evicts every row
        from L1 in one eviction (:meth:`BaseCollection.evict_many_from_cache`: every key fenced before the one delete).

        A key's Python values are made only for a tier that holds the table, a run at a time (``run(start, stop)``:
        each row's key texts and the L2 scope its writer left current, or None): a collection with no L2 and no L1
        table of it (an LSF table on a reports pod, whose copy is its cache) makes none, whatever the count.

        Why: one row message a row, applied one at a time, was 707,699 :meth:`_apply_row_message` calls (9.4 s) and as
        many scan drops, L2 probes and L1 checks in the writer's own serving process over a 12-run LSF load of 722,000
        rows, each its own commit's file keys (reports evidence-2026-12-01-lsf-load). Ordering is kept: scans first,
        then L2, then L1, as a row's message does; a read in flight is fenced by the one L1 eviction, so it never
        caches a row the batch overtook. An eviction that raises leaves the caller's count of the rows unmade.

        :param table_name: the table
        :ptype table_name: str
        :param count: how many rows
        :ptype count: int
        :param width: how many values each row's key names
        :ptype width: int
        :param run: rows ``start`` to ``stop``, each its key's values as text and its L2 current scope
        :ptype run: Callable[[int, int], Sequence[tuple[Sequence[str], str | None]]]
        :return: nothing
        :rtype: None
        """
        self.drop_local_scans(table_name)
        collection = self._collections.get(table_name)
        if collection is None or not count:
            # unknown-table receipts are expected during partial rollouts, as for a row message
            return
        pk_cols = collection.primary_key_columns
        if width != len(pk_cols):
            log.warning(
                "Invalidation pk arity mismatch",
                extra={
                    "extra_data": {
                        "table": table_name,
                        "expected_columns": list(pk_cols),
                        "received_values": width,
                        "rows": count,
                    },
                },
            )
            return
        evicts_l2 = collection.evicts_l2()
        l1 = self.get_l1_backend(table_name)
        # as _evict_collection_row: no L1 here, or one never initialised with the table, holds no row of it
        holds_l1 = l1 is not None and not (hasattr(l1, "has_table") and not l1.has_table(table_name))
        if not evicts_l2 and not holds_l1:
            return
        # function-local: the rows' keys for the one L1 eviction below, only when L1 holds the table
        evicted: list[tuple[str, ...]] = []
        for start in range(0, count, _NOTED_ROWS_PER_YIELD):
            if start:
                # many rows yield between runs of them, so the loop answers everything else between
                await asyncio.sleep(0)
            for ids, l2_current_scope in run(start, start + _NOTED_ROWS_PER_YIELD):
                entity_id = tuple(ids)
                # skipped as for a row message: a revision-fenced writer left this scope's key current
                if evicts_l2 and (l2_current_scope is None or l2_current_scope != self._kv_key_scope):
                    await collection.delete_l2_entry(entity_id)
                if holds_l1:
                    evicted.append(entity_id)
        if evicted:
            await collection.evict_many_from_cache(evicted)

    async def _apply_row_message(self, message: CacheInvalidationMessage, *, batched: bool = False) -> None:
        """evict one changed row from everything this process holds of it: scans, derived caches, L2, L1.

        What hearing a peer's row broadcast does, and what applying an epoch's change record does for
        each of its rows.

        :param message: the row message
        :ptype message: CacheInvalidationMessage
        :param batched: the caches that take key batches (``on_keys``) were told this row with its epoch's batch, or
            from its epoch's record already
        :ptype batched: bool
        :return: nothing
        :rtype: None
        """
        # Evict dependent SCANS first, and unconditionally. Every check
        # below returns early for a table this pod does not hold as a
        # collection -- and `role_assignments` / `group_members` are exactly
        # that on an agent pod, while being precisely the tables whose write
        # must drop a cached visibility scan. Ordering this after those
        # guards would leave a revoked grant readable until the TTL lapsed.
        self.scan_cache.drop_for_table(message.table)
        # Derived caches next, and for the same reason ahead of every guard below: a cache
        # derived from the access tables lives on pods that hold none of them as collections.
        # One that raises must not cost the row its eviction, so the row is evicted either
        # way and the failure then surfaces, leaving the message uncounted.
        try:
            if batched:
                # the caches that take key batches were told this row with its epoch's batch
                for registration in tuple(self._derived_caches.get(message.table, ())):
                    if registration.on_keys is None:
                        registration.on_row(message)
            else:
                self.tell_derived_caches(message)
        finally:
            await self._evict_collection_row(message)

    async def _evict_collection_row(self, message: CacheInvalidationMessage) -> None:
        """evict one changed row from its collection's L2 entry and L1, when this process holds the table.

        :param message: the row message
        :ptype message: CacheInvalidationMessage
        :return: nothing
        :rtype: None
        """
        collection = self._collections.get(message.table)
        if collection is None:
            # unknown-table receipts are expected during partial
            # rollouts (sender has a Collection the receiver does
            # not). log + skip without warning.
            return

        pk_cols = collection.primary_key_columns
        if len(message.ids) != len(pk_cols):
            log.warning(
                "Invalidation pk arity mismatch",
                extra={
                    "extra_data": {
                        "table": message.table,
                        "expected_columns": list(pk_cols),
                        "received_values": len(message.ids),
                    },
                },
            )
            return
        entity_id = tuple(message.ids)

        # EVICT L2 HERE, ahead of the L1 guards below, and the placement is the
        # requirement rather than a preference.
        #
        # Keys are per-principal (``{scope}.{table}.{body}``), so the writer updates
        # only ITS OWN key. A peer that drops L1 and pulls through reads L2 first --
        # its own, still-stale key -- and re-caches the value the broadcast was sent
        # to retract. ``max_age`` on the bucket is unlimited and no collection sets an
        # L1 bound, so nothing heals it: a revoked grant would be enforced forever,
        # which is worse than the exposure per-principal keys exist to close. Under
        # the old single shared key this could not happen (the peer read the writer's
        # fresh value), so the eviction is a scoping-induced obligation and lands with
        # it.
        #
        # Behind ``l1 is None`` / ``not l1.has_table(...)`` it would skip exactly the
        # collections whose L1 schema was never initialised -- and those are precisely
        # the ones that would then keep the stale L2 value forever. L2 presence is
        # independent of L1 presence.
        #
        # NOT ``invalidate_cache``, which looks right and RE-PUBLISHES: the origin
        # filter above only skips SELF, so every receiver would rebroadcast under its
        # own origin, unbounded.
        #
        # The arity check is hoisted above this rather than left where it was, because
        # ``l2_key`` normalises the pk and raises on a mismatch; it touches no L1.
        #
        # Skipped only when a revision-fenced writer says it left THIS scope's key current:
        # the key is shared, already newest, and deleting it would discard the only copy of a
        # compare-and-swap value that L3 may not hold yet.
        if message.l2_current_scope is None or message.l2_current_scope != self._kv_key_scope:
            await collection.delete_l2_entry(entity_id)

        l1 = self.get_l1_backend(message.table)
        if l1 is None:
            return
        if hasattr(l1, "has_table") and not l1.has_table(message.table):
            # this pod's L1 backend was never initialize()'d with this
            # table's schema -- its OWN collections never touch it
            # locally, so there is nothing to evict. Same "unknown
            # receipts are expected during partial rollouts" treatment
            # as the `collection is None` case above: without this
            # check, `l1.delete_by_id` below raises straight through
            # (sqlite3.OperationalError: no such table / DuckDB's
            # equivalent CatalogException) on every single broadcast
            # for a table this pod doesn't cache, which is the common
            # case for any agent that doesn't use every framework
            # feature (e.g. a security-scanning agent hearing knowledge-
            # subsystem invalidations for `concepts`/`playbook_entries`
            # it never reads). `hasattr` guards backends (or test
            # doubles) that predate this method.
            return

        # through the collection, not the backend: a read of the key in flight on this pod read
        # it before the eviction, and the collection's fence is what stops it caching that.
        collection.evict_from_cache_sync(entity_id)

    async def close_collections(self) -> None:
        """close every registered collection that has something to shut down.

        The teardown owner for a collection's own background work: a write-behind coordination
        collection starts a periodic flusher from its write path, and the final flush is the
        difference between a clean shutdown losing nothing and losing one flush interval. Without
        an owner here, the only caller of that ``aclose`` was a test, and the task leaked at loop
        close.

        Runs beside :meth:`stop_invalidation_listener` in a process's shutdown path and follows
        the same rules: a no-op when nothing needs closing, and one collection's failure does not
        abandon the rest, because a teardown that stops halfway leaves the task it was there to
        stop still running.

        :return: nothing
        :rtype: None
        """
        for table, collection in list(self._collections.items()):
            try:
                # a declared seam on BaseCollection, not a getattr probe: the default is a no-op,
                # so a collection that starts nothing costs nothing, and a typo in an override is
                # a type error rather than a teardown that quietly skipped it.
                await collection.aclose()
            except Exception as exc:  # prawduct:allow prawduct/broad-except -- one table must not abandon the rest
                contain(
                    exc,
                    log=log,
                    what="closing a collection failed; continuing with the rest of the teardown",
                    extra={"table": table, "error": f"{type(exc).__name__}: {exc}"},
                    level="error",
                )

    @property
    def invalidation_listener_running(self) -> bool:
        """whether this registry's cross-pod invalidation listener is running.

        What hears a peer's row broadcasts, so whatever judges this registry's followed tables, or
        evicts a cache derived from them, needs it running first.

        :return: ``True`` between :meth:`start_invalidation_listener` and
            :meth:`stop_invalidation_listener`
        :rtype: bool
        """
        return self._invalidation_subscription is not None

    async def stop_invalidation_listener(self) -> None:
        """drop this registry's cache-invalidation subscription.

        the teardown half of :meth:`start_invalidation_listener`, for a
        process's shutdown path. after it returns the registry holds no
        subscription and no client, and a later ``start`` subscribes
        again -- the registry is reusable, not one-shot.

        **a no-op when no listener is live**, whether one was never
        started or was already stopped. callers run this from a
        ``finally`` / ``close()`` alongside other teardown, where a
        raise would abandon the teardown steps after it.

        **no exception handling here, deliberately.**
        :meth:`NatsClient.unsubscribe` already absorbs the transport
        failures a shutdown produces: it returns early on an
        already-closed subscription, and it wraps both the raw
        unsubscribe and the dispatch-task join in its own handlers that
        log at WARNING. so unsubscribing on a draining connection does
        not raise, and a catch here would be code that never runs while
        looking like it guards something. what WOULD reach a caller is a
        genuine programming error, which must surface.

        the handle is released before the unsubscribe is awaited, so the
        registry is restartable even on the paths that unwind slowly.

        :return: nothing
        :rtype: None
        """
        subscription = self._invalidation_subscription
        nats_client = self._nats_client
        if subscription is None or nats_client is None:
            return
        self._invalidation_subscription = None
        self._nats_client = None
        await nats_client.unsubscribe(subscription)
        log.info(
            "Invalidation listener stopped",
            extra={"extra_data": {"subject": Subjects.cache_invalidate().path}},
        )

    async def publish_invalidation(
        self,
        nats_client: Publisher | None,
        table_name: str,
        entity_id: Any,
        *,
        l2_key_current: bool = False,
        generation: str | None = None,
        bump_rows: int | None = None,
        columns: Mapping[str, str | None] | None = None,
    ) -> None:
        """publish cache invalidation signal for an entity.

        called by :class:`BaseCollection` after any write operation.
        emits :class:`CacheInvalidationMessage` via the typed wrapper.
        ``ids`` is the stringified pk-value tuple in declared column
        order.

        narrow exception scope: only :class:`PublishError` is logged
        and swallowed. The write has already succeeded, and nats-py
        buffers a publish issued while disconnected and flushes it on
        reconnect, so an ordinary outage loses nothing.

        The older justification here -- that a peer would "pull a
        stale-but-still-correct row from L3" -- does not hold and is
        recorded as wrong rather than deleted: a peer that missed the
        eviction keeps serving its own L1 and never re-reads. What
        actually bounds that staleness is the L1 max-age, and only for
        a collection that has opted into one. programming errors
        propagate.

        :param nats_client: connected typed NATS wrapper client;
            ``None`` short-circuits (no-op)
        :ptype nats_client: Publisher | None
        :param table_name: target table name
        :ptype table_name: str
        :param entity_id: pk value (single-pk) or tuple of pk values
            in declared order (composite-pk)
        :ptype entity_id: Any
        :param l2_key_current: the write was revision-fenced and left this
            registry's scoped L2 key holding the newest value, so receivers
            sharing the scope keep it (see
            :attr:`CacheInvalidationMessage.l2_current_scope`)
        :ptype l2_key_current: bool
        :param generation: the write generation the row's commit advanced the table to, when it
            advanced one (:attr:`CacheInvalidationMessage.generation`)
        :ptype generation: str | None
        :param bump_rows: how many row messages that advance covers
            (:attr:`CacheInvalidationMessage.bump_rows`); ignored without ``generation``
        :ptype bump_rows: int | None
        :param columns: the publishing collection's declared invalidation columns' values, from
            the row the write saw (:attr:`CacheInvalidationMessage.columns`)
        :ptype columns: Mapping[str, str | None] | None
        :return: nothing
        :rtype: None
        """
        # A LOCAL write evicts LOCAL scans, before anything touches the bus.
        #
        # The listener below deliberately ignores this registry's own
        # broadcasts: for a by-pk row that is right, because `save_entity` just
        # wrote the freshest copy into L1 and evicting it would force a needless
        # re-read. A SCAN is the opposite. The write changed WHICH ROWS MATCH,
        # so the result this pod has cached is stale the instant it commits --
        # and it is the one pod guaranteed never to hear about it.
        #
        # Shipped without this in 0.23.6: a hub that imported knowledge kept
        # serving the pre-import concept set until the TTL lapsed. Deploy
        # content, ask a question, get the old answer, with nothing to indicate
        # why. Caught by the concept-visibility tests, which write and then read
        # back through the same registry.
        #
        # Deliberately ahead of the `nats_client is None` return: local eviction
        # is not a broadcast and must not be skipped when there is no bus (devx,
        # tests, a pod whose NATS is down).
        self.drop_local_scans(table_name)
        if nats_client is None and not self.needs_row_messages(table_name):
            return
        message = self.row_message(
            table_name,
            entity_id,
            l2_key_current=l2_key_current,
            generation=generation,
            bump_rows=bump_rows,
            columns=columns,
        )
        # A LOCAL write also reaches LOCAL derived caches, for the reason it reaches local scans:
        # the listener skips this registry's own broadcasts, and a cache derived from the row is
        # stale here the instant the write commits. Ahead of the `nats_client is None` return too.
        self.tell_derived_caches(message)
        if nats_client is None:
            return
        try:
            await nats_client.publish(
                subject=Subjects.cache_invalidate(),
                message=message,
            )
        except PublishError as exc:
            log.warning(
                "Failed to publish invalidation signal",
                extra={
                    "extra_data": {
                        "table": table_name,
                        "entity_id": str(
                            entity_id
                        ),  # convert at border: invalidation-publish-failed log extra_data field
                        "error": str(exc),
                    },
                },
            )
        except ValidationError as exc:
            # wire envelope failed validation -- programming error,
            # but propagating would mask the calling write op. log
            # loud and continue; surfaces as a real failure in CI
            # (there is no such counter, and nothing in
            # test_cache_coherence.py asserts on one -- the claim this
            # comment used to make was simply untrue).
            log.error(
                "Invalidation envelope validation failed",
                extra={
                    "extra_data": {
                        "table": table_name,
                        "entity_id": str(
                            entity_id
                        ),  # convert at border: invalidation-envelope-invalid log extra_data field
                        "error": str(exc),
                    },
                },
            )

    async def publish_invalidations(
        self,
        nats_client: Publisher,
        table_name: str,
        batches: Sequence[InvalidatedRows],
        *,
        l2_key_current: bool = False,
        generation: str | None = None,
        bump_rows: int | None = None,
    ) -> None:
        """broadcast a write of many rows: one message a batch (:attr:`CacheInvalidationMessage.rows`), every row of
        it of one advance. The bus half only: the writer has already dropped this process's scans of the table and
        told its derived caches (``BaseCollection._publish_rows``). A failed publish is logged, as
        :meth:`publish_invalidation` logs one.

        :param nats_client: connected typed NATS wrapper client
        :ptype nats_client: Publisher
        :param table_name: the table every row is of
        :ptype table_name: str
        :param batches: the rows (:func:`~threetears.core.collections.invalidation_rows.invalidation_batches`)
        :ptype batches: Sequence[InvalidatedRows]
        :param l2_key_current: whether the write left this registry's scoped L2 key of every row holding the newest
            value
        :ptype l2_key_current: bool
        :param generation: the write generation the rows' commit advanced to, or ``None``
        :ptype generation: str | None
        :param bump_rows: how many row messages that advance covers, or ``None``
        :ptype bump_rows: int | None
        :return: nothing
        :rtype: None
        """
        for rows in batches:
            # a batch of one row goes as the one-row message it is: the copy coalesces those (_flush_rows)
            single = rows.count == 1
            envelope = CacheInvalidationMessage(
                table=table_name,
                ids=row_ids(rows)[0] if single else [],
                origin=self._origin_id,
                l2_current_scope=self._kv_key_scope if l2_key_current else None,
                generation=generation,
                bump_rows=bump_rows if generation is not None else None,
                columns=rows.columns[0] if single and rows.columns is not None else None,
                rows=None if single else rows,
            )
            try:
                await nats_client.publish(subject=Subjects.cache_invalidate(), message=envelope)
            except PublishError as exc:
                log.warning(
                    "Failed to publish invalidation signal",
                    extra={"extra_data": {"table": table_name, "rows": rows.count, "error": str(exc)}},
                )

    def drop_local_scans(self, table_name: str) -> None:
        """the local half of an invalidation: this process's cached scans of a table it just wrote.

        A write changes which rows match a scan, so every cached scan of the table is stale the
        moment it commits, and this process is the one never to hear its own broadcast. Every local
        write path drops them through here, with a bus or without one.

        :param table_name: the table written
        :ptype table_name: str
        :return: nothing
        :rtype: None
        """
        self.scan_cache.drop_for_table(table_name)

    def clear(self) -> None:
        """Remove all registered collections, overrides and L1 bounds (for tests).

        **Does NOT stop the invalidation listener**, and cannot: unsubscribing
        is awaitable and this method is synchronous. A registry cleared while a
        listener is live keeps that subscription and the callback goes on
        firing. The by-pk eviction below it is inert -- the collection lookup
        misses and returns -- but the scan-cache drop sits ABOVE that guard and
        runs on every broadcast regardless, so a cleared registry is not an
        idle one. Call :meth:`stop_invalidation_listener` alongside this in any
        teardown that started a listener.
        """
        self._collections = frozen()
        self._overrides = frozen()
        self._derived_caches = frozen()
        self._generation_marks = GenerationMarks()
        self._watching = frozen()


def _key_runs(keys: Any, start: int, stop: int) -> list[tuple[list[str], None]]:
    """rows ``start`` to ``stop`` of an Arrow key table (a delta file's keys, each column's values as text), each its
    key's values and no L2 current scope: made only for a tier that holds the table
    (:meth:`CollectionRegistry._evict_collection_keys`), a run at a time.

    :param keys: the keys, one column a key column
    :ptype keys: pyarrow.Table
    :param start: the first row
    :ptype start: int
    :param stop: the row after the last
    :ptype stop: int
    :return: the run's rows
    :rtype: list[tuple[list[str], None]]
    """
    run = keys.slice(start, max(0, stop - start))
    columns = [run.column(at).to_pylist() for at in range(run.num_columns)]
    return [(list(values), None) for values in zip(*columns, strict=True)]
