"""a committed write whose epoch advance was lost is announced again, from the tables' own rows, with no L3 write a
commit.

A write to a generation-switched table commits to L3 and is advanced after, outside its transaction. Three ways an
advance can be lost, and what announces each one again:

- **The advance failed or was cancelled, the writer alive.** :func:`~threetears.core.collections.epoch_change
  .advance_recording` hands it to the process's ledger (:mod:`threetears.core.utils.write_ledger`) before raising, and
  :meth:`WriteBackstop.repair_pass` makes it again, exactly as it was, until it lands.
- **The writer died between its commit and its advance.** Each writer process publishes its ledger's watermark W (the
  oldest start of a write that may still lack its advance) to a NATS KV key every :data:`_BEAT_SECONDS`
  (:meth:`WriteBackstop.beat`). The replica holding the recovery lease (:meth:`WriteBackstop.recover_pass`) takes a key
  whose beat is older than :data:`_STALE_SECONDS` for a dead writer: every switched table with rows stamped in
  ``[W - skew, min(beat + grace, now) + skew]`` is advanced from those rows (:func:`announce_window`), and the key is
  deleted. A process stopping cleanly deletes its own key after its repairs land (:meth:`WriteBackstop.stop`).
- **A data migration wrote rows** (no collection, no advance). The migration runner hands its run's window to
  :meth:`WriteBackstop.announce_window` (``MigrationRunner(announcer=...)``).

**How a window is announced** (:func:`_changes_of`; append-only L3, ``design-append-only-l3.md`` decision 3, chunk 7).
Every committed write stamped each row it wrote with an epoch inside the window (a hybrid logical clock stamp, on a
writer's clock the skew already widens the window by), so a table's rows stamped in the window's epoch range
(:func:`~threetears.core.collections.epoch_reads.epoch_range`) name every row its lost writes changed: a versioned
table's versions and gone markers, a scope at a time through its ``(scope, epoch, key...)`` index; a stamped table's
rows, gone ones too, in each of its 16 ``(epoch_bucket, epoch)`` ranges (the restore's own read,
:mod:`~threetears.core.collections.epoch_reads`, narrowed to the window). Maybe rows other writes changed then too,
which a follower reads again harmlessly. Few enough rows are recorded by name; more are recorded keys unknown with the
window as their bracket, which each follower pages from the same read (``l3.noted_keys``,
:func:`~threetears.core.collections.change_notes.noted_keys_page`) and evicts exactly. A run deleted in the window (its
run marker, :mod:`~threetears.core.ddl.run_markers`) is re-recorded whole by its prefixes: the ONE whole change this
module records, and only for the window's own deletes. Its record names each prefix's delete epoch beside the prefix
(``EpochChange.run_deleted_at``: L3 hides every row under it stamped below). No follower reads the field yet: a copy of
a table that opts in to delta files still refuses the record and reloads the states its prefixes name from the
writer's next full, and any other follower drops the prefixes (``docs/design-pod-delta-files.md`` decision 56 says
what the reading half needs). The window's whole changes are recorded
before its named or bracketed rows: a follower that clears a prefix at its record's epoch then reads the rows the
window wrote again after it at a later epoch, never the other way round. A run deleted's prefixes too many for one
record are one advance a run of them, in order, each record within the bound (:func:`_whole_parts`).

**Redo.** A table's window is announced whole or not at all: an advance of it that fails (one run of a split change
too) fails the table (:func:`announce_window`). A dead writer's key is deleted only once no table of its window failed,
and a table that failed is announced again, every advance of it, at the recoverer's next try
(:meth:`WriteBackstop._recover_dead`, its ``landed`` tables aside); a migration's table is held in the ledger and
announced again the same way. So a prefix may be named twice (a follower drops it twice, harmlessly), never not at all.

**Owed files** (``owners_write_owed``). For a table whose owner declared it writes owed files (the capability is the
owner's, so the caller says it per relation: asked with the relation as its restore declaration names it, schema,
table and tenancy, never the bare name two owners' schemas may share; ``None``, the default, is today's records), each
advance names an owed file
(:mod:`~threetears.core.collections.epoch_change`) its owner writes by key, so no reader meets keys unknown or reloads:
named rows and a run deleted (its prefixes) owe a ``keys`` file, a reset a ``cleared`` one, and a window of too many
rows a ``keys`` file of the window's bracket ``[s_min, s_max]`` (:func:`~threetears.core.collections.epoch_reads
.epoch_range`, the bracket the owner reads by the restore index's range read). The whole changes are recorded first
then: a reader applies the clear, then reads every named key's current row, so a row written after a reset in the
window stays (a reset recorded after it would clear it again).

**A bracket's file holds cleanup** (:mod:`~threetears.core.collections.owed_holds`, Pace 2026-12-03). Right after the
append naming a bracket's ``keys`` file lands, one row is inserted into the owner's own schema's holds table
(:func:`~threetears.core.collections.owed_holds.hold_owed_file`, idempotent, by its key): quiet cleanup keeps every
version from ``cleanup_floor(s_min)`` up until the owner confirms the file, since it reads them by the restore index.
A ``cleared`` file and a ``keys`` file of named rows or prefixes read nothing from L3 and are held by nothing. A crash
between the append and the insert leaves that one file unheld, as before holds; a failed insert fails the table's
announce, which is retried.

**Only under the key the owner reads** (:func:`_under_owner_key`). The owner writes an owed file only from a record its
own reader finds: ``PodTenants(schema=<its schema>).keys_for(<the relation's tenancy>)``
(:func:`~threetears.core.tenancy.owner_reads`), ``s-<schema>`` for a schema table and ``_all`` for every other. Every
record's key is the one rule (:func:`~threetears.core.tenancy.record_tenant`), the same rule that reader reads by: a
relation's rowless records and its rows go under ``s-<schema>`` for a schema table and ``_all`` for any other (a table
that declares no tenancy in a pod's schema too: one record, under the key its owner reads). Only a column table's rows
go under several keys, each row's tenant's, so only its record under the owner's key (``_all``) names an owed file;
a customer's record is the one recorded before owed files (it names none). A record naming one under a key the
owner never reads is a file nobody writes, and every platform reader of ``*.<table>.e`` waits on it for ever.

**One relation at a time.** Owners keep their tables in schemas of their own, so two schemas may hold a table of one
name. A window is read and recorded a relation at a time (:func:`_announce_table_window`): each relation's rows, its
whole changes and its owed files are its own, never one advance shared across owners, so one owner's owed file is
never named by another owner's records, and a relation of too many rows never stops another's whole changes from being
read.

**What a table is switched on by.** Its epoch: every table whose writes advance a generation carries ``epoch BIGINT
NOT NULL`` (:func:`tables_switched_by_epoch`), versioned or stamped, its restore index declaring it in the catalog
(:func:`~threetears.core.collections.table_restore.restored_tables`), which a writer that imports no class for the
table (the hub's broker, committing a tool pod's write) reads. Until 0.95 the change-note row trigger was the switch,
and before it the per-row write-mark trigger (coordination v006 took those down, v008 their table).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any, Final, Protocol

from uuid import uuid7

from threetears.nats.subject_permissions import WRITER_BEAT_KEY_SCOPE
from threetears.observe import contain, get_logger
from threetears.observe.periodic import PeriodicTask
from threetears.observe.metrics import counter, gauge

from threetears.core.collections.epoch_change import (
    OWED_CLEARED,
    OWED_KEYS,
    RESET_REASON,
    ChangedRow,
    OwedKind,
    advance_recording,
    changed_prefix_runs,
    owed_delta_file_name,
    records_changes,
)
from threetears.core.collections.epoch_reads import RangeRow, epoch_range, range_rows, whole_changes
from threetears.core.collections.noted_change import NotedChange
from threetears.core.collections.owed_holds import hold_owed_file
from threetears.core.collections.table_restore import RestoredTable, restored_tables
from threetears.core.collections.generation import GenerationSource, written_l2_first
from threetears.core.coordination.lease import RELEASED_MARKER_TTL, KVLease, LeaseUnavailable
from threetears.core.ddl.epoch_catalog import tables_carrying_epoch
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.collections.undeclared_tables import is_undeclared_table
from threetears.core.collections.whole_reloads import LOST_WRITES, WHOLE_RELOADS
from threetears.core.declared import whole_read_block
from threetears.core.tenancy import owner_reads, record_tenant
from threetears.core.utils.write_ledger import CLOCK_SKEW, WRITE_GRACE, WriteLedger, process_write_ledger

__all__ = [
    "WriteBackstop",
    "WriterBeats",
    "announce_window",
    "tables_switched_by_epoch",
]

log = get_logger(__name__)

#: how often a writer publishes its watermark: a dead writer is seen within the stale time after its last beat
_BEAT_SECONDS: Final = 5.0

#: a beat older than this is a dead writer's: six beats missed, never a slow one (a beat is one KV put). A writer only
#: cut off from NATS that long is announced too, which costs one extra advance of the tables it wrote, never a miss
_STALE_SECONDS: Final = 30.0

#: the KV key prefix a writer's beat is kept under, then its database (the ring's schema) and its process: the key
#: scope a tool pod opted in to delta files is granted to read them by, so the two never drift
_BEAT_PREFIX: Final = WRITER_BEAT_KEY_SCOPE

#: the longest a dead writer whose window failed in part waits before its next try: the wait doubles from one beat
#: (:data:`_BEAT_SECONDS`) a failure, up to this. Why: a table that kept failing had every pass
#: (each beat) announce the whole window again, every other table of it too: each such advance costs every follower a
#: re-read of the window's keys, and a window holding a run deleted a whole reload of that table by every copy
_RECOVERY_RETRY_MAX_SECONDS: Final = 60.0

#: the lease one recoverer holds for a pass, and how long a dead holder's hold lasts
_LEASE_KEY: Final = "write-ledger-recovery"
_LEASE_TTL_SECONDS: Final = 15

#: the most rows one announced table's epoch names from the table's epoch range; more are advanced as keys unknown with
#: the window as their bracket (the count the ring's whole-copy rule kept, unchanged)
_MAX_NOTED_ROWS: Final = 10_000

_ANNOUNCED = counter(
    "collection_lost_write_tables_announced_total",
    description="tables advanced again from the change notes of a lost write's window, by why: recovery (a dead "
    "writer), migration (a data migration's run), repair",
    label_names=("why",),
)
_KEYS_UNKNOWN = counter(
    "collection_lost_write_keys_unknown_total",
    description="announced tables whose window's rows no one record names, advanced keys unknown, by why: "
    "too_many_rows (with the window as its notes bracket), not_covered or notes_unavailable (every follower is "
    "behind on the table, never told to drop it)",
    label_names=("table", "reason"),
)
_RECOVERIES = counter(
    "collection_lost_write_recoveries_total",
    description="dead writers' windows announced by the recovery lease holder, by outcome: recovered, failed "
    "(retried next pass)",
    label_names=("outcome",),
)
_WRITERS = gauge(
    "collection_lost_write_writers",
    description="writer beats the recovery holder read on its last pass, live and stale",
    label_names=("state",),
)


class SqlConnection(Protocol):
    """one database connection (an asyncpg ``Connection``)."""

    async def fetch(self, query: str, *args: Any) -> list[Any]:
        """rows of ``query``."""
        ...

    async def execute(self, query: str, *args: Any) -> str:
        """run ``query``; its status."""
        ...


class SqlPool(SqlConnection, Protocol):
    """what the backstop needs of an L3 pool (an ``asyncpg.Pool`` is one)."""

    def acquire(self) -> AbstractAsyncContextManager[Any]:
        """one connection, for a statement sequence that must share a session (the DDL lock's)."""
        ...


async def tables_switched_by_epoch(pool: SqlConnection, schema: str, tables: Iterable[str]) -> frozenset[str]:
    """the named tables of ``schema`` switched on by the database itself: each carrying an epoch
    (:func:`~threetears.core.ddl.epoch_catalog.tables_carrying_epoch`, ``epoch BIGINT NOT NULL``), versioned or
    stamped. The epoch is the switch append-only L3 keeps (chunk 7): every write stamps it, and every reader of what a
    table changed reads it (:mod:`~threetears.core.collections.epoch_reads`). Until the ring retired the change-note
    row trigger was the switch, and before it the write-mark trigger.

    A writer that imports no class for the table -- the hub's broker, committing a tool pod's write to the pod's own
    tables -- reads the switch here. A catalogue read: no DDL, no lock.

    :param pool: the L3 pool, or one connection
    :ptype pool: SqlConnection
    :param schema: the schema the tables live in
    :ptype schema: str
    :param tables: the table names
    :ptype tables: Iterable[str]
    :return: those that carry an epoch
    :rtype: frozenset[str]
    """
    names = sorted(set(tables))
    if not names:
        return frozenset()
    return await tables_carrying_epoch(pool, schema, names)


async def _switched_tables(pool: SqlConnection) -> dict[str, tuple[RestoredTable, ...]]:
    """every table of the database a lost write's window may have changed: each one carrying an epoch, versioned or
    stamped (its restore index's declaration, :func:`~threetears.core.collections.table_restore.restored_tables`),
    but the tables written L2-first (their epoch is advanced, naming their rows, before the row reaches L3).

    A catalogue read: no DDL, no lock.

    :param pool: the L3 pool, or one connection
    :ptype pool: SqlConnection
    :return: table name -> each relation of that name, in schema order
    :rtype: dict[str, tuple[RestoredTable, ...]]
    """
    found: dict[str, list[RestoredTable]] = {}
    for relation in await restored_tables(pool):
        table = relation.table
        # a table no class declares (a tool pod's own) is never written L2-first: asked of no registry, so no
        # undeclared lookup is reported for it; its records' key is its restore declaration's tenancy alone
        # (record_tenant), so no registry is asked for that either
        if is_undeclared_table(table) or not written_l2_first(table):
            found.setdefault(table, []).append(relation)
    return {table: tuple(relations) for table, relations in found.items()}


@dataclass(frozen=True)
class _Advance:
    """one advance an announced table's window is recorded as.

    :ivar rows: the rows the notes name; ``None`` for a rowless record
    :ivar tenant: a rowless record's tenant, ``None`` for ``_all``
    :ivar keys_unknown: whether no one record names its rows
    :ivar noted_between: a keys-unknown record's bracket: its rows too many for one record, a follower pages them
        from the table's versions in it (:func:`~threetears.core.collections.change_notes.noted_keys_page`)
    :ivar whole: a whole-table record's change, with the reach its run markers named
    """

    rows: list[ChangedRow] | None = None
    tenant: str | None = None
    keys_unknown: bool = False
    noted_between: tuple[datetime, datetime] | None = None
    whole: NotedChange | None = None


@dataclass(frozen=True)
class _TableAnnounced:
    """what one table's window was recorded as.

    :ivar table: the table
    :ivar tokens: each advance's token, in the order made; empty when the window holds no note of the table
    :ivar records: what each advance recorded, for the log
    """

    table: str
    tokens: tuple[str | None, ...]
    records: tuple[Mapping[str, Any], ...]


async def _changes_of(
    pool: SqlConnection,
    *,
    table: str,
    relations: Sequence[RestoredTable],
    since: datetime,
    until: datetime,
    tenant: str | None,
    rows_in_range: Callable[..., AsyncIterator[list[RangeRow]]] = range_rows,
) -> list[_Advance]:
    """what the window's writes to ``table`` changed, from the table's own rows stamped in the window: each advance
    to record.

    Every committed write stamped its rows with epochs inside the window (on a writer's clock the skew already widens
    it by), so the versions (a stamped table's rows) in the window's epoch range name every row its lost writes
    changed, gone markers included (and maybe rows other writes changed then, which a follower reads again
    harmlessly). Read as the restore reads them (:func:`~threetears.core.collections.epoch_reads.range_rows`): a
    scope's or a bucket's index range a keyset page at a time, stopped as soon as more distinct rows are held than one
    record names. Few enough rows are named, each under its own tenant with every declared invalidation column (a row
    a write moved, again with the tenant and values it left); a reset in the window (its reset marker) is recorded
    whole as a reset, and a run deleted in it (its run marker) whole under its tenant, naming its prefixes and each
    prefix's delete epoch (:func:`~threetears.core.collections.epoch_reads.whole_changes`). The whole changes come
    first, the rows after them (module docstring). More rows than one record names are recorded keys unknown with
    the window as their bracket, under the relation's tenant, which each follower pages from the table's versions
    in it (:func:`~threetears.core.collections.change_notes.noted_keys_page`), said at WARNING and counted.

    :param pool: the L3 pool
    :ptype pool: SqlConnection
    :param table: the table
    :ptype table: str
    :param relations: its relations the window's writes ran in
    :ptype relations: Sequence[RestoredTable]
    :param since: the window's start
    :ptype since: datetime
    :param until: the window's end
    :ptype until: datetime
    :param tenant: the relation's tenant (:func:`~threetears.core.tenancy.record_tenant`): its rowless records' key,
        and its rows' unless a column table's row names its own
    :ptype tenant: str | None
    :param rows_in_range: the read of a relation's rows stamped in an epoch range, a page at a time
        (:func:`~threetears.core.collections.epoch_reads.range_rows`, the default)
    :ptype rows_in_range: Callable[..., AsyncIterator[list[RangeRow]]]
    :return: each advance to record; empty when the window holds no row of the table
    :rtype: list[_Advance]
    """
    floor, ceiling = epoch_range((since, until))
    # function-local: the distinct rows, keyed by tenant, key and invalidation columns (a moved row's values before and
    # after are two), at most one record's worth plus one
    named: dict[
        tuple[str | None, tuple[str, ...], tuple[tuple[str, str | None], ...]], dict[str, str | None] | None
    ] = {}
    too_many = False
    whole: list[NotedChange] = []
    for relation in relations:
        by_column = relation.tenancy.kind == "column"
        async for rows in rows_in_range(pool, relation, floor, ceiling, page=_MAX_NOTED_ROWS + 1):
            for row in rows:
                held = tuple(row.columns.items()) if row.columns else ()
                named.setdefault((row.tenant if by_column else tenant, row.keys, held), row.columns)
            if len(named) > _MAX_NOTED_ROWS:
                too_many = True
                break
        # a reset, a run deleted: whole changes no key names, read by the run-marker table's key. The read is the
        # declared statement itself (the gate covers a whole_read_block's body)
        with whole_read_block(
            kind="recovery",
            reason="a lost write's window (a dead writer's, or a migration run's) held a reset or a run deleted: each is recorded whole again, as it was written",
            ruling="Pace 2026-11-26: recovery reloads stay, but are never silent (a dead writer's whole change is counted, collection_whole_reloads_total{why=lost_writes})",
            proof="packages/core/tests/unit/collections/test_lost_writes.py::test_only_a_lost_writes_window_reaches_the_whole_changes_and_a_live_writer_never_does",
        ):
            whole.extend(await whole_changes(pool, relation, floor, ceiling))
        if too_many:
            break
    # first, before the rows: a follower clearing a run's prefixes at their record's epoch then reads every row the
    # window wrote again under them at a later one
    advances = [_Advance(tenant=change.tenant, whole=change) for change in whole]
    if not too_many:
        if named:
            advances.append(
                _Advance(
                    rows=[
                        ChangedRow(ids=list(keys), columns=columns, tenant=tenant)
                        for (tenant, keys, _held), columns in named.items()
                    ]
                )
            )
        return advances
    _KEYS_UNKNOWN.labels(table=table, reason="too_many_rows").inc()
    log.warning(
        "a lost write's window is advanced keys unknown: more rows than one record names, so each follower pages "
        "their keys from the table's versions in the window",
        extra={"extra_data": {"table": table, "reason": "too_many_rows", "whole_changes": len(whole)}},
    )
    # a run deleted in the window is a write of its own whose advance may have been lost too: recorded whole beside
    # the bracket, since a follower applying the bracket's keys never acts on a run in it. The whole changes come
    # first (module docstring). One bracket, under the relation's one key (record_tenant): a column table's rows of
    # every customer are read by its followers there too
    unnamed = _Advance(tenant=tenant, keys_unknown=True, noted_between=(since, until))
    return [*advances, unnamed]


def _owed_of(table: str, advance: _Advance) -> tuple[str, OwedKind, int | None, int | None]:
    """the owed file one advance names, its kind, and its bracket: a reset's clear alone, else the keys it names (its
    rows, its run's prefixes, or its window's bracket).

    :param table: the table
    :ptype table: str
    :param advance: the advance
    :ptype advance: _Advance
    :return: ``(name, kind, s_min, s_max)``
    :rtype: tuple[str, OwedKind, int | None, int | None]
    :raises ValueError: for a whole change naming no prefixes that is no reset
    """
    whole = advance.whole
    name = owed_delta_file_name(table)
    if whole is not None and not whole.prefixes:
        # Why a refusal and not an answer: a window's whole changes are ``epoch_reads.whole_changes``' alone, which
        # are ``table_resets``' (each a reset) and ``run_marker_changes``' (each naming at least one prefix), so
        # nothing records this one. Answered as a reset it would owe a clear of the whole table, and every copy
        # would drop rows L3 still holds; answered as keys it would name none. A new kind of whole change says here
        # what it owes before it is recorded
        if whole.reason != RESET_REASON:
            raise ValueError(
                f"{table}: a whole change that names no prefix and is no reset (reason {whole.reason!r}); "
                "nothing records one, and what it owes is not decided"
            )
        return name, OWED_CLEARED, None, None
    if advance.noted_between is not None:
        s_min, s_max = epoch_range(advance.noted_between)
        return name, OWED_KEYS, s_min, s_max
    return name, OWED_KEYS, None, None


def _under_owner_key(advances: Sequence[_Advance], relation: RestoredTable) -> list[tuple[_Advance, bool]]:
    """each advance with whether it names an owed file: only one whose records go under a key the relation's owner
    reads (:func:`~threetears.core.tenancy.owner_reads`, the owner's own ``PodTenants.keys_for``). The owner alone
    writes an owed file, from a record its reader finds; one named under another key is never written, and every
    platform reader of the table waits on it for ever. A rowless advance goes under its tenant; an advance of rows is
    split by its rows' tenants (a column table's), each tenant's its own advance, so no owed file spans two keys. Every
    advance under another key is the record it was before owed files: it names none.

    :param advances: the relation's advances
    :ptype advances: Sequence[_Advance]
    :param relation: the relation
    :ptype relation: RestoredTable
    :return: ``(advance, owes)`` per advance, in order
    :rtype: list[tuple[_Advance, bool]]
    """
    keyed: list[tuple[_Advance, bool]] = []
    for advance in advances:
        if advance.rows is None:
            keyed.append((advance, owner_reads(relation.schema, relation.tenancy, advance.tenant)))
            continue
        # function-local: at most one record's worth of rows (_MAX_NOTED_ROWS), grouped by their key
        groups: dict[str | None, list[ChangedRow]] = {}
        for row in advance.rows:
            groups.setdefault(row.tenant, []).append(row)
        keyed.extend(
            (_Advance(rows=rows), owner_reads(relation.schema, relation.tenancy, tenant))
            for tenant, rows in groups.items()
        )
    return keyed


async def _announce_table_window(
    pool: SqlConnection,
    *,
    generation_source: GenerationSource,
    table: str,
    since: datetime,
    until: datetime,
    relations: Sequence[RestoredTable],
    schema: str | None = None,
    owed: Callable[[RestoredTable], Awaitable[bool]] | None = None,
    rows_in_range: Callable[..., AsyncIterator[list[RangeRow]]] = range_rows,
) -> _TableAnnounced:
    """advance ``table`` once for each change its rows stamped in the window name; nothing when there are none. Each
    relation of the name (one a schema holding it) is read and recorded on its own (module docstring, "One relation at
    a time").

    :param pool: the L3 pool
    :ptype pool: SqlConnection
    :param generation_source: advances the table (the epoch bucket's writer)
    :ptype generation_source: GenerationSource
    :param table: the table
    :ptype table: str
    :param since: the window's start, by the database's clock, already widened by the clocks' skew
    :ptype since: datetime
    :param until: the window's end, likewise
    :ptype until: datetime
    :param relations: the table's relations (:func:`_switched_tables`)
    :ptype relations: Sequence[RestoredTable]
    :param schema: the one schema the window's writes ran in (a migration run's); ``None`` for any
    :ptype schema: str | None
    :param owed: whether a relation's owner writes owed files: each advance of a relation it answers yes for names one
        (module docstring), whole changes first; ``None`` names none
    :ptype owed: Callable[[RestoredTable], Awaitable[bool]] | None
    :param rows_in_range: the read of a relation's rows stamped in the window (:func:`_changes_of`)
    :ptype rows_in_range: Callable[..., AsyncIterator[list[RangeRow]]]
    :return: what was recorded
    :rtype: _TableAnnounced
    :raises GenerationUnavailableError: when an advance failed; the advances before it stand
    """
    held = [relation for relation in relations if schema is None or relation.schema == schema]
    tokens: list[str | None] = []
    records: list[Mapping[str, Any]] = []
    for relation in held:
        await _announce_relation_window(
            pool,
            generation_source=generation_source,
            relation=relation,
            since=since,
            until=until,
            owed=owed is not None and await owed(relation),
            tokens=tokens,
            records=records,
            rows_in_range=rows_in_range,
        )
    return _TableAnnounced(table=table, tokens=tuple(tokens), records=tuple(records))


async def _announce_relation_window(
    pool: SqlConnection,
    *,
    generation_source: GenerationSource,
    relation: RestoredTable,
    since: datetime,
    until: datetime,
    owed: bool,
    tokens: list[str | None],
    records: list[Mapping[str, Any]],
    rows_in_range: Callable[..., AsyncIterator[list[RangeRow]]] = range_rows,
) -> None:
    """advance one relation once for each change its rows stamped in the window name, adding each token and record.

    :param pool: the L3 pool
    :ptype pool: SqlConnection
    :param generation_source: advances the table
    :ptype generation_source: GenerationSource
    :param relation: the relation
    :ptype relation: RestoredTable
    :param since: the window's start
    :ptype since: datetime
    :param until: the window's end
    :ptype until: datetime
    :param owed: the relation's owner writes owed files: each advance under a key its reader reads names one (module
        docstring, "Only under the key the owner reads"), whole changes first
    :ptype owed: bool
    :param tokens: each advance's token, added to (function-local to the caller)
    :ptype tokens: list[str | None]
    :param records: what each advance recorded, added to (function-local to the caller)
    :ptype records: list[Mapping[str, Any]]
    :param rows_in_range: the read of the relation's rows stamped in the window (:func:`_changes_of`)
    :ptype rows_in_range: Callable[..., AsyncIterator[list[RangeRow]]]
    :return: nothing
    :rtype: None
    :raises GenerationUnavailableError: when an advance failed; the advances before it stand
    """
    table = relation.table
    advances = await _changes_of(
        pool,
        table=table,
        relations=[relation],
        since=since,
        until=until,
        # one change, one key: the key its owner's reader reads it by (record_tenant, the rule keys_for reads by)
        tenant=record_tenant(relation.schema, relation.tenancy),
        rows_in_range=rows_in_range,
    )
    keyed = _under_owner_key(advances, relation) if owed else [(advance, False) for advance in advances]
    if owed:
        # the clears first, then the keys: a reader reads each named key's current row after the clear, so a row
        # written after a reset in the window is kept (module docstring)
        keyed = [each for each in keyed if each[0].whole is not None] + [
            each for each in keyed if each[0].whole is None
        ]
    for advance, owes in keyed:
        whole = advance.whole
        parts = _whole_parts(table, whole, generation_source)
        for part, (prefixes, deleted_at) in enumerate(parts):
            # each run of a split change names its own owed file beside its own delete dates (one file a record, as a
            # restore's records do): the owner writes each from its record's own prefixes alone
            owed_file, owed_kind, s_min, s_max = _owed_of(table, advance) if owes else (None, None, None, None)
            # the caller holds the window itself for a retry: a failed advance here is not handed to the ledger again.
            # One run's advance failing fails the table: the whole table, every run, is announced again by the retry
            # (module docstring, "redo"), so no prefix is left unnamed; one named twice is dropped twice, harmlessly
            token = await advance_recording(
                generation_source,
                table,
                advance.rows,
                keys_unknown=advance.keys_unknown,
                tenant=advance.tenant,
                noted_between=advance.noted_between,
                prefixes=prefixes,
                reason=whole.reason if whole is not None else None,
                run_deleted_at=deleted_at,
                repair=False,
                s_min=s_min,
                s_max=s_max,
                owed_delta_file=owed_file,
                owed_kind=owed_kind,
            )
            if owed_file is not None and s_min is not None and s_max is not None:
                # the bracket's keys file: its owner reads every key stamped in [s_min, s_max] through the restore
                # index when it writes it, so quiet cleanup holds the table at cleanup_floor(s_min) until the owner
                # confirms it (owed_holds; Pace 2026-12-03). Written AFTER the append that names it, never before: a
                # crash between the two leaves this one file with no hold, as before holds. One insert by the hold's
                # key, in the owner's own schema; a listed-keys or cleared file reads nothing from L3 and is held by
                # nothing
                await hold_owed_file(pool, relation.schema, table, file=owed_file, s_min=s_min, s_max=s_max)
            tokens.append(token)
            named: dict[str, Any] | None = None
            if whole is not None:
                named = {
                    "reason": whole.reason,
                    "prefixes": len(whole.prefixes) if prefixes is None else len(prefixes),
                    "dated": bool(whole.prefix_epochs),
                }
                if len(parts) > 1:
                    # which run of the change this record is: the change is one reload, counted at run 0
                    # (announce_window)
                    named["run"], named["runs"] = part, len(parts)
            records.append(
                {
                    "epoch": token,
                    "tenant": advance.tenant,
                    "rows": None if advance.rows is None else len(advance.rows),
                    "keys_unknown": advance.keys_unknown,
                    "bracket": None
                    if advance.noted_between is None
                    else [t.isoformat() for t in advance.noted_between],
                    "whole": named,
                    "owed": owed_kind,
                    "schema": relation.schema,
                }
            )


def _whole_parts(
    table: str, whole: NotedChange | None, generation_source: GenerationSource
) -> list[tuple[list[Mapping[str, str]] | None, list[int] | None]]:
    """the prefixes (and their delete epochs) of each advance one announced change is recorded as: one, but for a run
    deleted's prefixes too many for one record, which are one a run of them, in order, each record within the bound.

    Why (2026-12-05): one whole-table record of a window's every run deleted passes the 262,144-byte record bound past
    about 2,500 runs (the restore's of a 3,734-run load was 392,639 bytes); the advance raised on every try and the
    dead writer's window was never repaired. Split by :func:`~threetears.core.collections.epoch_change
    .changed_prefix_runs`, as a commit of too many rows is one advance a run of ``changed_row_runs``. Only a source
    that records the change has the bound: any other makes one plain advance as before, never one a run. One run is
    the call (and the record) as it always was.

    :param table: the table
    :ptype table: str
    :param whole: the advance's whole change; ``None`` for one of rows or keys unknown
    :ptype whole: NotedChange | None
    :param generation_source: the source the advances go through
    :ptype generation_source: GenerationSource
    :return: per advance, its prefixes and their delete epochs (``None`` for none)
    :rtype: list[tuple[list[Mapping[str, str]] | None, list[int] | None]]
    :raises GenerationUnavailableError: when one prefix alone is past the bound (the advance would refuse it too)
    """
    if whole is None:
        return [(None, None)]
    if whole.prefixes and records_changes(generation_source):
        runs = changed_prefix_runs(table, whole.prefixes, whole.prefix_epochs)
        if len(runs) > 1:
            return [(list(run.prefixes), list(run.deleted_at) or None) for run in runs]
    # a run deleted names each prefix's delete epoch (module docstring); a reset names none
    return [(list(whole.prefixes) or None, list(whole.prefix_epochs) or None if whole.prefixes else None)]


@dataclass(frozen=True)
class _WindowAnnounced:
    """what announcing one window did.

    :ivar advanced: the tables advanced (the window held notes of them)
    :ivar failed: the tables whose advance failed, with why
    """

    advanced: tuple[str, ...]
    failed: Mapping[str, str]


async def announce_window(
    pool: SqlConnection,
    *,
    generation_source: GenerationSource,
    notes_schema: str,
    since: datetime,
    until: datetime,
    why: str,
    schema: str | None = None,
    tables: Mapping[str, tuple[RestoredTable, ...]] | None = None,
    owners_write_owed: Callable[[RestoredTable], Awaitable[bool]] | None = None,
    rows_in_range: Callable[..., AsyncIterator[list[RangeRow]]] = range_rows,
) -> _WindowAnnounced:
    """advance every switched table the window's change notes name, each from its own notes.

    One keyed read of the ring a table, by its ``(table_name, noted_at)`` index: no table holding no note in the window
    is advanced. One failing table never stops the rest.

    :param pool: the L3 pool holding the ring
    :ptype pool: SqlConnection
    :param generation_source: advances each table
    :ptype generation_source: GenerationSource
    :param notes_schema: the platform schema. No record's key is read from it (each relation's is
        :func:`~threetears.core.tenancy.record_tenant`); kept for its callers
    :ptype notes_schema: str
    :param since: the window's start, by the database's clock, already widened by the clocks' skew
    :ptype since: datetime
    :param until: the window's end, likewise
    :ptype until: datetime
    :param why: ``recovery``, ``migration`` or ``repair``, for the log and the count
    :ptype why: str
    :param schema: the one schema the window's writes ran in; ``None`` for any
    :ptype schema: str | None
    :param tables: the switched tables (:func:`_switched_tables`); ``None`` reads them
    :ptype tables: Mapping[str, tuple[RestoredTable, ...]] | None
    :param owners_write_owed: whether a relation's owner declared it writes owed files (module docstring), so its
        advances name them. Asked with each relation as its restore declaration names it (schema, table, tenancy),
        never the bare name; the pool is one database, so the gate is built for it. ``None``, the default, names none
        (today's records)
    :ptype owners_write_owed: Callable[[RestoredTable], Awaitable[bool]] | None
    :param rows_in_range: the read of a relation's rows stamped in the window, called as
        ``rows_in_range(pool, relation, floor, ceiling, page=...)`` and yielding each page's rows;
        :func:`~threetears.core.collections.epoch_reads.range_rows`, the default, reads them from L3. A test hands in
        its own rows here
    :ptype rows_in_range: Callable[..., AsyncIterator[list[RangeRow]]]
    :return: what was done
    :rtype: _WindowAnnounced
    """
    if until < since:
        raise ValueError(f"a window ends after it starts: {since.isoformat()} .. {until.isoformat()}")
    switched = tables if tables is not None else await _switched_tables(pool)
    advanced: list[str] = []
    failed: dict[str, str] = {}
    for table, relations in sorted(switched.items()):
        if schema is not None and all(relation.schema != schema for relation in relations):
            continue
        try:
            done = await _announce_table_window(
                pool,
                generation_source=generation_source,
                table=table,
                since=since,
                until=until,
                relations=relations,
                schema=schema,
                owed=owners_write_owed,
                rows_in_range=rows_in_range,
            )
        # prawduct:allow prawduct/broad-except -- one table that cannot be advanced is reported and retried by the caller; the rest are announced
        except Exception as exc:
            failed[table] = f"{type(exc).__name__}: {exc}"
            contain(
                exc,
                log=log,
                what="a table a lost write's window holds notes of could not be advanced; it is retried",
                extra={"table": table, "why": why, "since": since.isoformat(), "until": until.isoformat()},
                level="error",
            )
            continue
        if done.tokens:
            advanced.append(table)
            _ANNOUNCED.labels(why=why).inc()
            if why == "recovery":
                # a dead writer's whole change recorded again: every copy reloads the table whole, a recovery never
                # silent (counted and said at WARNING, a replay fails on it; Pace, 2026-11-26). A migration's window
                # (and its retry, ``repair``) is the run's own write, not a lost one. One naming an owed file is no
                # reload: every copy applies the owner's file
                for record in done.records:
                    # a change recorded as several runs of its prefixes is one reload, counted at its first run
                    if record["whole"] is not None and record["owed"] is None and record["whole"].get("run", 0) == 0:
                        WHOLE_RELOADS.count(LOST_WRITES, table=table)
            log.info(
                "a table was advanced from the change notes of a lost write's window",
                extra={
                    "extra_data": {
                        "table": table,
                        "why": why,
                        "since": since.isoformat(),
                        "until": until.isoformat(),
                        "recorded": list(done.records),
                    }
                },
            )
    return _WindowAnnounced(advanced=tuple(advanced), failed=failed)


@dataclass(frozen=True)
class _WriterBeat:
    """one writer process's beat, as it publishes it.

    :ivar process: the writer's process id
    :ivar watermark: its ledger's watermark when it beat
    :ivar beat_at: when it beat, by its clock
    :ivar grace_seconds: how long its writes' starts are kept after they end (the bound on commit-to-advance)
    """

    process: str
    watermark: datetime
    beat_at: datetime
    grace_seconds: float

    def encode(self) -> bytes:
        """the beat as the KV value.

        :return: JSON bytes
        :rtype: bytes
        """
        return json.dumps(
            {
                "process": self.process,
                "watermark": self.watermark.isoformat(),
                "beat_at": self.beat_at.isoformat(),
                "grace_seconds": self.grace_seconds,
            },
            separators=(",", ":"),
        ).encode()

    @classmethod
    def decode(cls, raw: bytes) -> _WriterBeat:
        """a beat from its KV value.

        :param raw: the value
        :ptype raw: bytes
        :return: the beat
        :rtype: _WriterBeat
        :raises ValueError: when the value is not a beat
        """
        try:
            value = json.loads(raw)
            return cls(
                process=str(value["process"]),
                watermark=datetime.fromisoformat(value["watermark"]),
                beat_at=datetime.fromisoformat(value["beat_at"]),
                grace_seconds=float(value["grace_seconds"]),
            )
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError(f"not a writer beat: {raw!r}") from exc

    def window(self, now: datetime) -> tuple[datetime, datetime]:
        """the window a dead writer's lost advances lie in: from its watermark to the last time it could have
        committed (its beat plus the grace, or now if sooner), widened by the clocks' skew at both ends.

        :param now: the recoverer's clock
        :ptype now: datetime
        :return: ``(since, until)``
        :rtype: tuple[datetime, datetime]
        """
        last = min(self.beat_at + timedelta(seconds=self.grace_seconds), now)
        return self.watermark - CLOCK_SKEW, max(last, self.watermark) + CLOCK_SKEW


@dataclass(frozen=True)
class _Retrying:
    """a dead writer's window this recoverer announced in part: what it is not announced again for, and when it is
    tried next.

    :ivar revision: the beat key's revision it was read at: a key written since is another window, tried whole
    :ivar landed: the tables advanced (or holding no note in the window) by an earlier try: never announced again
    :ivar failures: the tries that left a table failed
    :ivar next_at: the earliest clock (wall seconds) of its next try
    """

    revision: int
    landed: frozenset[str]
    failures: int
    next_at: float


@dataclass(frozen=True)
class _RecoveryPass:
    """what one recovery pass did.

    :ivar skipped: another replica held the recovery lease
    :ivar live: writers whose beat was fresh
    :ivar recovered: dead writers whose window was announced and whose key was deleted
    :ivar failed: dead writers whose window could not be announced in full; kept for the next pass
    :ivar waiting: dead writers whose window failed in part before, not tried this pass: their wait is not over
    """

    skipped: bool = False
    live: int = 0
    recovered: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    waiting: tuple[str, ...] = ()


class WriterBeats:
    """whether a writer's beat is still kept: the liveness every writer process already publishes (:meth:`WriteBackstop
    .beat`), read by its key, for a reader told which writer to ask after (a load's intent record names its loading
    writer's beat key: ``EpochChange.unconfirmed_writer``, read by ``delta_recreate.DeltaRecreator``).

    A writer is gone once its key is: a writer stopping cleanly deletes its own (:meth:`WriteBackstop.stop`), and the
    replica holding the recovery lease deletes a dead writer's once it has announced its window
    (:meth:`WriteBackstop.recover_pass`). This reader keeps no clock of its own: a key still there is a writer not yet
    gone, however old its beat (the recovery judges that, once, for every reader).

    :param lease: a factory over the bucket the beats are kept in (the platform's ``leases``), opened as it is: a
        reader granted the beat keys alone builds it with ``create_if_missing=False``
    :ptype lease: KVLease
    """

    def __init__(self, lease: KVLease) -> None:
        self._lease = lease

    async def gone(self, key: str) -> bool:
        """whether the writer whose beat is kept under ``key`` is gone: the key holds no beat.

        :param key: the beat's key as stored (:attr:`WriteBackstop.key`)
        :ptype key: str
        :return: ``True`` once the key holds no value
        :rtype: bool
        :raises Exception: what the bucket's read raised (the caller asks again; never read as gone)
        """
        if not key.startswith(f"{_BEAT_PREFIX}."):
            raise ValueError(f"not a writer beat's key: {key!r}")
        bucket = await self._lease.bucket()
        return await bucket.get_entry(key=key) is None


class WriteBackstop:
    """one process's backstop for lost epoch advances: its heartbeat, its repairs and, under a lease, recovery.

    Every process writing to an L3 database holding switched tables runs one per database (the hub, the gateway,
    identity-core), over a pool built with :func:`~threetears.core.utils.write_ledger.write_ledger_connection_class`:

    - :meth:`beat` publishes the ledger's watermark to ``write-ledger.<notes_schema>.<process>`` in the lease's bucket
      (memory, replicated: the platform's ``leases``), every :data:`_BEAT_SECONDS`;
    - :meth:`repair_pass` makes each advance this process lost again until it lands;
    - :meth:`recover_pass` (``recover=True``), under the ``write-ledger-recovery`` lease, announces each dead writer's
      window of this database and deletes its key;
    - :meth:`announce_window` is the migration runner's hook (``MigrationRunner(announcer=...)``).

    :meth:`start` runs the three as tasks; :meth:`stop` ends them, drains the repairs and deletes this process's key.
    The passes are public so a caller with its own scheduler runs them itself.

    :param pool: the L3 pool (a ``write_ledger_connection_class`` one for the writes it keeps; any for the reads here)
    :ptype pool: SqlPool
    :param generation_source: the process's source, the epoch bucket's writer
    :ptype generation_source: GenerationSource
    :param notes_schema: the schema holding the change-note ring: names the database in the beat's key
    :ptype notes_schema: str
    :param lease: the KV lease factory whose bucket holds the beats and whose lease one recoverer holds
    :ptype lease: KVLease
    :param process_id: this process's id in its key, one NATS token; ``None`` mints one
    :ptype process_id: str | None
    :param ledger: the ledger; ``None`` for the process's
    :ptype ledger: WriteLedger | None
    :param recover: whether this process takes part in recovery (a replica of the database's owner: the hub,
        identity-core); a process that only writes beats and repairs passes ``False``
    :ptype recover: bool
    :param clock: wall-clock seconds since the epoch
    :ptype clock: Callable[[], float]
    :param owners_write_owed: whether a relation's owner declared it writes owed files, so a window's advances of it
        name them (:func:`announce_window`): asked with the relation (schema, table, tenancy) of this database;
        ``None``, the default, names none (today's records)
    :ptype owners_write_owed: Callable[[RestoredTable], Awaitable[bool]] | None
    :param rows_in_range: the read of a relation's rows stamped in a window (:func:`announce_window`);
        :func:`~threetears.core.collections.epoch_reads.range_rows`, the default, reads them from L3
    :ptype rows_in_range: Callable[..., AsyncIterator[list[RangeRow]]]
    """

    def __init__(
        self,
        pool: SqlPool,
        *,
        generation_source: GenerationSource,
        notes_schema: str,
        lease: KVLease,
        process_id: str | None = None,
        ledger: WriteLedger | None = None,
        recover: bool = True,
        beat_seconds: float = _BEAT_SECONDS,
        stale_seconds: float = _STALE_SECONDS,
        clock: Callable[[], float] = time.time,
        owners_write_owed: Callable[[RestoredTable], Awaitable[bool]] | None = None,
        rows_in_range: Callable[..., AsyncIterator[list[RangeRow]]] = range_rows,
    ) -> None:
        if stale_seconds <= beat_seconds:
            raise ValueError("a writer is stale only after more than one beat was missed")
        self._pool = pool
        self._source = generation_source
        self._notes_schema = notes_schema
        self._lease = lease
        self._process = process_id or f"w{uuid7().hex}"
        if not self._process.replace("-", "").replace("_", "").isalnum():
            raise ValueError(f"a process id is one NATS token: {self._process!r}")
        self._ledger = ledger if ledger is not None else process_write_ledger()
        self._recover = recover
        self._beat_seconds = beat_seconds
        self._stale_seconds = stale_seconds
        self._clock = clock
        self._owed = owners_write_owed
        self._rows_in_range = rows_in_range
        #: each dead writer's window announced in part by this recoverer, by its beat key: replaced whole by the
        #: recovery pass (its one writer), never changed in place. Held in this process only: a recoverer that takes
        #: the lease over without it announces the window whole once, as before (a table advanced twice costs its
        #: followers a re-read, never a miss)
        self._retrying: Mapping[str, _Retrying] = MappingProxyType({})
        # the passes, each its own loop; a failed pass is logged and the next one runs
        self._loops = [
            # the first beat runs at once, in the loop, not in start(): the hub declares the leases bucket, and a
            # service the hub waits on (identity-core, whose health the hub's start depends on) would otherwise fail
            # its own start until the hub is up, which it never is (2026-11-22 replay: identity-core crash-looped on
            # "bucket=aibots-leases does not exist"). A beat that cannot land is retried each interval; the
            # watermark keeps every lost advance's start (WriteLedger.watermark), so the first beat that lands
            # covers them
            PeriodicTask(self.beat, interval=beat_seconds, first_delay=0, name="write-ledger-beat", logger=log),
            PeriodicTask(self.repair_pass, interval=1.0, name="write-ledger-repair", logger=log),
        ]
        if recover:
            self._loops += [
                PeriodicTask(self.recover_pass, interval=beat_seconds, name="write-ledger-recovery", logger=log),
            ]

    @property
    def key(self) -> str:
        """this process's beat key, as stored.

        :return: the key
        :rtype: str
        """
        return self._lease.stored_key(f"{_BEAT_PREFIX}.{self._notes_schema}.{self._process}")

    @property
    def ledger(self) -> WriteLedger:
        """the ledger this backstop beats and repairs.

        :return: it
        :rtype: WriteLedger
        """
        return self._ledger

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self._clock(), tz=UTC)

    async def beat(self) -> _WriterBeat:
        """publish the ledger's watermark.

        :return: the beat published
        :rtype: _WriterBeat
        """
        beat = _WriterBeat(
            process=self._process,
            watermark=self._ledger.watermark(),
            beat_at=self._now(),
            grace_seconds=WRITE_GRACE.total_seconds(),
        )
        bucket = await self._lease.bucket()
        await bucket.put(key=self.key, value=beat.encode())
        return beat

    async def repair_pass(self, *, deadline: float | None = None) -> int:
        """make each lost advance of this process again; release those that land.

        :param deadline: a ``time.monotonic()`` past which no retry runs on (:meth:`WriteLedger.repair_pending`)
        :ptype deadline: float | None
        :return: how many are still held
        :rtype: int
        """
        return await self._ledger.repair_pending(deadline=deadline)

    async def announce_window(self, since: datetime, until: datetime, *, schema: str | None = None) -> _WindowAnnounced:
        """announce a migration run's window: every switched table of ``schema`` the window's notes name.

        A table that fails is held in the ledger and retried with the same window until it lands; a window whose
        switched tables cannot even be read is held whole the same way.

        :param since: the run's start, by the database's clock
        :ptype since: datetime
        :param until: the run's end
        :ptype until: datetime
        :param schema: the schema the run wrote in
        :ptype schema: str | None
        :return: what was done
        :rtype: _WindowAnnounced
        """
        start, end = since - CLOCK_SKEW, until + CLOCK_SKEW
        try:
            switched = await _switched_tables(self._pool)
        # prawduct:allow prawduct/broad-except -- the window is held whole in the ledger and announced by a retry
        except Exception as exc:
            contain(
                exc,
                log=log,
                what="a migration run's switched tables could not be read; its window is held and announced by a retry",
                extra={"schema": schema, "since": start.isoformat(), "until": end.isoformat()},
            )
            self._ledger.lost_advance(
                f"migration window of {schema}",
                self._retry_window(start, end, schema),
                error=f"{type(exc).__name__}: {exc}",
            )
            return _WindowAnnounced(advanced=(), failed={"*": f"{type(exc).__name__}: {exc}"})
        done = await announce_window(
            self._pool,
            generation_source=self._source,
            notes_schema=self._notes_schema,
            since=start,
            until=end,
            why="migration",
            schema=schema,
            tables=switched,
            owners_write_owed=self._owed,
            rows_in_range=self._rows_in_range,
        )
        for table, error in done.failed.items():
            self._ledger.lost_advance(table, self._retry_table(table, switched[table], start, end, schema), error=error)
        return done

    def _retry_window(self, since: datetime, until: datetime, schema: str | None) -> Callable[[], Any]:
        async def again() -> _WindowAnnounced:
            done = await announce_window(
                self._pool,
                generation_source=self._source,
                notes_schema=self._notes_schema,
                since=since,
                until=until,
                why="repair",
                schema=schema,
                owners_write_owed=self._owed,
                rows_in_range=self._rows_in_range,
            )
            if done.failed:
                raise GenerationUnavailableError(f"a held window's tables are still not advanced: {dict(done.failed)}")
            return done

        return again

    def _retry_table(
        self, table: str, relations: tuple[RestoredTable, ...], since: datetime, until: datetime, schema: str | None
    ) -> Callable[[], Any]:
        async def again() -> _TableAnnounced:
            return await _announce_table_window(
                self._pool,
                generation_source=self._source,
                table=table,
                since=since,
                until=until,
                relations=relations,
                schema=schema,
                owed=self._owed,
                rows_in_range=self._rows_in_range,
            )

        return again

    async def recover_pass(self) -> _RecoveryPass:
        """under the recovery lease, announce each dead writer's window of this database and delete its key.

        :return: what the pass did
        :rtype: _RecoveryPass
        """
        try:
            handle = await self._lease.acquire(_LEASE_KEY, ttl_seconds=_LEASE_TTL_SECONDS, max_wait_seconds=0)
        except LeaseUnavailable:
            return _RecoveryPass(skipped=True)
        try:
            return await self._recover_dead()
        finally:
            await handle.release()

    async def _recover_dead(self) -> _RecoveryPass:
        bucket = await self._lease.bucket()
        prefix = self._lease.stored_key(f"{_BEAT_PREFIX}.{self._notes_schema}.")
        now = self._now()
        live = 0
        recovered: list[str] = []
        failed: list[str] = []
        waiting: list[str] = []
        switched: dict[str, tuple[RestoredTable, ...]] | None = None
        # function-local: this pass's view of the windows announced in part, set whole on the backstop at its end
        retrying: dict[str, _Retrying] = {}
        for key in await bucket.list_keys(prefix=prefix):
            entry = await bucket.get_entry(key=key)
            if entry is None:
                continue
            raw, revision = entry
            try:
                beat = _WriterBeat.decode(raw)
            except ValueError as exc:
                contain(exc, log=log, what="a writer beat key holds no beat; left as it is", extra={"key": key})
                continue
            if (now - beat.beat_at).total_seconds() <= self._stale_seconds:
                live += 1
                continue
            before = self._retrying.get(key)
            if before is not None and before.revision != revision:
                before = None
            if before is not None and now.timestamp() < before.next_at:
                # its last try failed in part: tried again once its wait is over, never at every pass
                retrying[key] = before
                waiting.append(beat.process)
                continue
            since, until = beat.window(now)
            if switched is None:
                switched = await _switched_tables(self._pool)
            landed = frozenset() if before is None else before.landed
            done = await announce_window(
                self._pool,
                generation_source=self._source,
                notes_schema=self._notes_schema,
                since=since,
                until=until,
                why="recovery",
                # only the tables an earlier try left failed: one advanced already is never announced again for it
                tables={table: relations for table, relations in switched.items() if table not in landed},
                owners_write_owed=self._owed,
                rows_in_range=self._rows_in_range,
            )
            if done.failed:
                # kept, and tried again after a wait doubling a failure up to _RECOVERY_RETRY_MAX_SECONDS: only the
                # tables that failed, over the window as it is then (each table's advance covers the window up to
                # its own try, as one whole recovery's does)
                failures = 1 if before is None else before.failures + 1
                wait = min(self._beat_seconds * 2 ** (failures - 1), _RECOVERY_RETRY_MAX_SECONDS)
                retrying[key] = _Retrying(
                    revision=revision,
                    landed=landed | frozenset(table for table in switched if table not in done.failed),
                    failures=failures,
                    next_at=now.timestamp() + wait,
                )
                failed.append(beat.process)
                _RECOVERIES.labels(outcome="failed").inc()
                log.warning(
                    "a dead writer's window was announced in part: the tables that failed are tried again after a wait",
                    extra={
                        "extra_data": {
                            "process": beat.process,
                            "failed": sorted(done.failed),
                            "landed": len(retrying[key].landed),
                            "failures": failures,
                            "wait_seconds": wait,
                        }
                    },
                )
                continue
            # a lapsing marker: the key names a process that is gone, so a plain delete's marker was a key nobody
            # writes again, kept (and listed by every later pass) until the hub's next start swept it
            await bucket.delete(key=key, revision=revision, marker_ttl=RELEASED_MARKER_TTL)
            recovered.append(beat.process)
            _RECOVERIES.labels(outcome="recovered").inc()
            log.warning(
                "a dead writer's window was announced from the change notes",
                extra={
                    "extra_data": {
                        "process": beat.process,
                        "since": since.isoformat(),
                        "until": until.isoformat(),
                        "beat_at": beat.beat_at.isoformat(),
                        "tables": list(done.advanced),
                    }
                },
            )
        # a key recovered, deleted or written again since is forgotten: only this pass's windows in part are kept
        self._retrying = MappingProxyType(retrying)
        _WRITERS.labels(state="live").set(live)
        _WRITERS.labels(state="stale").set(len(failed) + len(waiting))
        return _RecoveryPass(live=live, recovered=tuple(recovered), failed=tuple(failed), waiting=tuple(waiting))

    async def start(self) -> None:
        """run the beat (its first at once), the repairs and (with ``recover``) recovery, each a
        :class:`~threetears.observe.periodic.PeriodicTask`. Never waits on the leases bucket.

        :return: nothing
        :rtype: None
        """
        self._ledger.attach_repairer()
        for loop in self._loops:
            loop.start()

    async def stop(self, *, drain_seconds: float = 30.0) -> int:
        """end the loops, retry the lost advances until none is left or ``drain_seconds`` pass, then delete this
        process's key; with any left, beat once more instead, so recovery announces them.

        :param drain_seconds: how long to keep retrying
        :ptype drain_seconds: float
        :return: how many lost advances are still held
        :rtype: int
        """
        for loop in self._loops:
            await loop.stop()
        deadline = time.monotonic() + drain_seconds
        left = await self.repair_pass(deadline=deadline)
        while left and time.monotonic() < deadline:
            await asyncio.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
            left = await self.repair_pass(deadline=deadline)
        self._ledger.detach_repairer()
        try:
            if left:
                await self.beat()
            else:
                bucket = await self._lease.bucket()
                # a lapsing marker, as the recovery removes a dead writer's: this process's key is never written again
                await bucket.delete(key=self.key, marker_ttl=RELEASED_MARKER_TTL)
        # prawduct:allow prawduct/broad-except -- a key left behind is a stale beat: recovery announces its window once
        except Exception as exc:
            contain(exc, log=log, what="could not settle this writer's beat key on stop; recovery reads it as stale")
        return left
