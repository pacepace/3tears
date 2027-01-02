"""collection write generations over the epoch change log: an epoch is its change, numbered by the stream.

:class:`EpochGenerationSource` implements
:class:`threetears.core.collections.generation.GenerationSource`: a collection that caches absences
stamps every recorded absence with the table's generation, and a collection switched on to carry a
write generation advances it once per commit and stamps the token on that commit's row broadcasts.
It declares and writes the log, so it is for a principal granted both -- the hub, the gateway.

:class:`EpochGenerationReader` is the other half, for a pod that only FOLLOWS: it binds the log,
reads a table's generation, an epoch's change and the epochs since a mark, and watches a table's
newest epoch. It never writes, so a pod cannot fake an advance the fleet acts on.

**The epoch is the stream's sequence.** The log (``{ns}-epoch-changes``, a
:class:`~threetears.nats.kv.NatsChangeLog`) is one memory stream, shaped as a KV bucket so a pod's
ordinary bucket grant reads it, whose every key keeps its history. An advance appends ONE record -- the
commit's changed rows, the whole table, or keys unknown -- under the table's key, and the sequence the
stream gives it is the epoch: no per-table counter, so concurrent writers never contend, and the number
and the change can never disagree. An append carries ``Nats-Msg-Id``, so one retried inside the dedup
window records once.

**A token is ``"{incarnation}:{sequence}"``.** The incarnation is the log's own, carried in its stream
metadata, minted when the log is declared. A log put back after the broker lost it is a new incarnation
that, once its last restored record is appended and not before, names the lost one and the sequence from
which the L3 change notes cover it (``continues``, ``covered_from``;
:mod:`threetears.core.collections.change_notes`): a pod whose mark is at or past it walks every record and
catches up, and one older is behind. While the restore is under way the log is marked ``restoring`` and
continues nothing, so every pod of the lost log is behind until it is whole. A table's generation is the sequence of
its newest record (``:0`` for a table with none): it moves with every write to the table, which is all
an absence's stamp needs. A table's sequences are not consecutive -- other tables' records sit between
them -- so a follower catches up by walking the table's records after its mark
(:meth:`EpochGenerationReader.changes_after`), never by counting.

**Two databases, one log** (2026-11-16). The hub's platform database and identity-core's both advance through
this log and both note a table of one name (3tears' ``coordination_revocations``). A source built with ``database``
(its ring's schema) names it on every record it appends, a restore's included, and a reader built with it walks past
a record naming another database: that database's keys, truncates and notes brackets are not this one's rows. A
record naming none (an older writer's) is walked as before, as every record is by a reader naming none (a pod's).
Why on the record: :mod:`threetears.core.collections.epoch_change`'s module docstring.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import aclosing
from dataclasses import dataclass
from functools import partial
from datetime import datetime, timedelta
from operator import attrgetter
from typing import TYPE_CHECKING, Any, Final, TypeVar

from threetears.core.collections.change_notes import RESTORE_BUDGET_RATIO, NotedChange
from threetears.core.collections.table_restore import RestoredTable
from threetears.core.tenancy import (
    ALL_TENANTS,
    PodTenants,
    epoch_change_filter,
    epoch_change_key,
    owner_reads,
)
from threetears.core.collections.epoch_change import (
    EPOCH_CHANGE_MAX_AGE,
    LOG_ANCHOR_TABLE,
    ChangedRow,
    EpochChange,
    EpochQuiet,
    EpochWalk,
    LogRestoring,
    OWED_CLEARED,
    OWED_KEYS,
    RECORD_DROPPED,
    RESET_REASON,
    OwedKind,
    PrefixRun,
    changed_prefix_runs,
    changed_row_runs,
    check_change_form,
    entry_newest_data,
    epoch_body_from,
    epoch_body_naming_data,
    epoch_body_naming_prev,
    epoch_change_body,
    owed_delta_file_name,
    read_epoch_change_body,
    read_logged_epoch_change,
    record_too_large,
    stored_prev,
)
from threetears.core.collections.generation import split_generation_token, tenancy_of_table
from threetears.core.collections.l2_degrade import degrade_l2
from threetears.core.collections.undeclared_tables import is_undeclared_table
from threetears.core.frozen_state import EMPTY, HashedMap, hashed_map, with_entry, without_entry
from threetears.core.loop_turns import LoopTurns, stepped
from threetears.core.exceptions import (
    ChangeLogKeyRefusedError,
    GenerationUnavailableError,
    L2LostError,
    RestoreTooLargeError,
)
from threetears.nats.capabilities import ChangeLogBinder
from threetears.nats.change_log import ChangeLogEntry, ChangeLogLike, ChangeLogState
from threetears.nats.errors import (
    ChangeLogKeyMovedError,
    KvBucketNotFoundError,
    KvError,
    KvFullError,
    KvReadRefusedError,
    KvRollupRefusedError,
    KvValueTooLargeError,
)
from threetears.observe import BuildOnce, contain, get_logger
from threetears.observe.metrics import counter, gauge
from threetears.observe.resilience import retry_until_done
from uuid_utils import uuid7


if TYPE_CHECKING:
    from threetears.nats.kv_watch import KvKeyUpdate

__all__ = [
    "EPOCH_CHANGES_BUCKET",
    "EPOCH_CHANGES_FILL_WARN_RATIO",
    "EpochChangeRetention",
    "EpochGenerationReader",
    "EpochGenerationSource",
    "generation_kv_key",
]

log = get_logger(__name__)

#: the change log every table's epochs are appended to. Memory storage, like every L2 bucket: a broker
#: restart empties it, and the change-note keeper puts it back from the L3 change notes under a new
#: incarnation; until then a follower whose epoch it cannot read is behind.
EPOCH_CHANGES_BUCKET: Final = "epoch-changes"

#: the fraction of its byte bound the change log may hold before it is warned on. Past its bound it refuses
#: every append, failing the write that made it, so the warning comes while a quarter of the bound is left
#: to raise it or find what fills it. Alert on ``threetears_epoch_changes_fill_ratio`` above this.
EPOCH_CHANGES_FILL_WARN_RATIO: Final = 0.75
_FILL_WARN_RATIO: Final = EPOCH_CHANGES_FILL_WARN_RATIO

#: the bytes a restored record takes in the log beyond its key and body, as a sizing estimate: subject
#: prefix, the dedup header and the stream's own per-message overhead, rounded up
_RESTORED_RECORD_OVERHEAD: Final = 160

#: how long a write waits for the change-note keeper to put a lost log back, where the keeper owns it
_RESTORE_WAIT: Final = timedelta(seconds=10)
_RESTORE_POLL_SECONDS: Final = 0.1

#: how often a watch on a log not yet declared looks again. A follower starts before the first write
#: declares the log, and an absent log is a table with no epoch, not a failure: the watch waits for it.
#: Nothing is missed meanwhile -- a key watch pushes the key's newest record first -- but an epoch whose
#: broadcasts were lost is caught only once the watch binds, so this bounds how late that is: one
#: second, a follower's first restart delay, never backed off.
_ABSENT_LOG_POLL: Final = timedelta(seconds=1)


#: the most refused tries in a row an append makes where the key's last record, read again, did not move: a refusal
#: with no other writer's record landing is no race, and trying on would loop. A refusal after which the key's last
#: record moved is another writer's append landing, so each such round some writer progresses and the tries go on: N
#: processes appending to one key at once settle in at most N rounds (the live test's 32 writers on one key)
_CHAIN_STALLS: Final = 3


def _key_moved() -> Any:
    """the count of appends the log refused because the key's last record was not the one they named (plan 2 T7b),
    fetched where it is moved, never held at import: each is one keyed read and one more try."""
    return counter(
        "collection_epoch_change_key_moved_total",
        description="epoch change appends refused because the key's last record moved (another writer, or it left the "
        "log); each read the key's last record again by key and tried again",
    )


def _changes_refused() -> Any:
    """the count of change records the log refused, fetched where it is moved, never held at import."""
    return counter(
        "collection_epoch_change_refused_total",
        description="epoch change records the change log refused (full, absent, unreachable) after a committed write",
        label_names=("table",),
    )


def _other_database_records() -> Any:
    """the count of records a walk skipped as another database's, fetched where it is moved, never held at import."""
    return counter(
        "threetears_epoch_change_other_database_records_total",
        description=(
            "records of a followed table a walk skipped as another database's table of the same name (the shared "
            "change log names a table by its bare name)"
        ),
        label_names=("table",),
    )


#: schema tables whose record with no tenant was already said: one WARNING per table per process
_UNTENANTED_SAID: BuildOnce[str, bool] = BuildOnce()


def _note_untenanted(table_name: str) -> None:
    """say and count a record of an agent-schema table that names no schema: it goes on ``_all``, which no pod
    reads that table under (:class:`~threetears.core.tenancy.PodTenants`), so its pods miss it.

    :param table_name: the table
    :ptype table_name: str
    """
    # a table no listed module declares (a tool pod's own, recovered by the hub) is asked of no registry: its records
    # go on _all, the key its owner reads it by (record_tenant), so there is nothing to say, and nothing reported
    if is_undeclared_table(table_name) or tenancy_of_table(table_name).kind != "schema":
        return
    counter(
        "threetears_epoch_change_schema_record_untenanted_total",
        description=(
            "records of an agent-schema table appended with no schema tenant, so on _all, where no pod reads the "
            "table: its pods miss them. The writer must name the schema (advance_with_change(tenant=...))"
        ),
        label_names=("table",),
    ).labels(table=table_name).inc()
    _UNTENANTED_SAID.get(table_name, lambda: _say_untenanted(table_name))


def _say_untenanted(table_name: str) -> bool:
    """WARN, once per table (through :data:`_UNTENANTED_SAID`), that its change records name no schema.

    :param table_name: the table
    :ptype table_name: str
    :return: True, the mark that it was said
    :rtype: bool
    """
    log.warning(
        "an agent-schema table's change record names no schema; it goes on _all, where its pods do not read it",
        extra={"extra_data": {"table": table_name}},
    )
    return True


def _fill_ratio() -> Any:
    """the change log's fill gauge, fetched where it is set."""
    return gauge(
        "threetears_epoch_changes_fill_ratio",
        description="bytes the epoch change log holds over its max_bytes; it refuses appends at 1",
    )


@dataclass(frozen=True, slots=True)
class EpochChangeRetention:
    """how long, and how much of, the epoch change log L2 keeps.

    A follower reads only the records of epochs it did not hear, which on a live pod are seconds
    old; ``max_age`` bounds how long a partitioned pod can be away and still catch up from L2. The
    log refuses an append past ``max_bytes`` rather than evicting a record a pod may still need, so
    a full log is a loud write failure, never a silent loss.

    :ivar max_age: how long a record is kept
    :ivar max_bytes: the most the log holds, per replica
    :ivar replicas: how many servers hold it; ``None`` creates on one (a local single-node broker). A
        platform declares three: durable state is never in a one-replica bucket, and the hub's source
        passes them (its start and reconnect sweep raises any stream it finds below three as well).
    """

    max_age: timedelta = EPOCH_CHANGE_MAX_AGE
    max_bytes: int = 64 * 1024 * 1024
    replicas: int | None = None


#: how long a source waits before it has a log labelled again that has no label yet
_LABEL_EVERY_SECONDS: Final = 60.0

#: what a source keeps unless told otherwise.
_DEFAULT_EPOCH_CHANGE_RETENTION: Final = EpochChangeRetention()


#: the room at the top of the log that only a reset may use. An ordinary append is refused once the log holds more than
#: ``max_bytes`` less this, so a full log still takes a reset, which then frees its table's older records (NATS stores a
#: rollup first and purges after, so a log at its bound refuses a reset too). Why 4 MiB: a reset record is at most 455
#: bytes (measured, every record of the live local log, 2026-12-05), so 4 MiB holds thousands of them; the rest is for
#: appends other writers have in flight against an older fill, each at most 256 KiB (``_EPOCH_CHANGE_MAX_RECORD_BYTES``
#: in core's epoch_change.py): 16 of them. GUESS on 16 in flight: not measured. For scale, the restore that filled the
#: local 64 MiB log (2026-12-05) was 37.0 MiB, its largest record 261,521 bytes.
_RESET_RESERVE_BYTES: Final = 4 * 1024 * 1024

#: the reserve's share of a smaller log at most: 1/16, which is exactly 4 MiB of the 64 MiB default, so a log declared
#: small (a test's few KiB) keeps fifteen sixteenths of itself for ordinary appends
_RESET_RESERVE_MAX_SHARE: Final = 16


def _reset_reserve(max_bytes: int) -> int:
    """the room at the top of a log of ``max_bytes`` only a reset may use.

    :param max_bytes: the log's bound
    :ptype max_bytes: int
    :return: the reserve in bytes
    :rtype: int
    """
    return min(_RESET_RESERVE_BYTES, max_bytes // _RESET_RESERVE_MAX_SHARE)


def generation_kv_key(table_name: str, tenant: str | None = None) -> str:
    """the key under which ``table_name``'s epochs for ``tenant`` are appended: ``{tenant}.{table}.e``.

    The one derivation the source, the reader and a grant for either use
    (:func:`threetears.core.tenancy.epoch_change_key`).

    :param table_name: the collection's table
    :ptype table_name: str
    :param tenant: the tenant token; ``None`` for ``_all``
    :ptype tenant: str | None
    :return: the key
    :rtype: str
    """
    return epoch_change_key(table_name, tenant)


def _anchor_record(database: str | None, s_min: int | None) -> tuple[str, bytes]:
    """the change log's anchor: its key and its record, the one place their shape is made.

    A keys-unknown record of :data:`~threetears.core.collections.epoch_change.LOG_ANCHOR_TABLE` on ``_all``, a key
    no reset names, so no rollup removes it and the log's first sequence moves only by age. The log's declaration
    appends it first (:meth:`EpochGenerationSource.start_log`, :meth:`EpochGenerationSource.begin_restore`), and the
    keeper's later anchors go through :meth:`EpochGenerationSource.advance_with_change`, which builds them here too.

    :param database: the database the source names on every record, or None
    :ptype database: str | None
    :param s_min: the lowest stamp it vouches for, so the cleanup floor stays defined while it is the oldest record
    :ptype s_min: int | None
    :return: ``(key, record)``
    :rtype: tuple[str, bytes]
    """
    body = epoch_change_body(LOG_ANCHOR_TABLE, None, keys_unknown=True, database=database, s_min=s_min)
    return generation_kv_key(LOG_ANCHOR_TABLE, ALL_TENANTS), body


def _token(incarnation: str, seq: int) -> str:
    """the generation token of the epoch at ``seq`` under ``incarnation``.

    :param incarnation: the log's incarnation
    :ptype incarnation: str
    :param seq: the sequence
    :ptype seq: int
    :return: ``{incarnation}:{seq}``
    :rtype: str
    """
    return f"{incarnation}:{seq}"


#: the most sequences apart two epochs asked together may lie and be read in one run (:meth:`changes_of`): what a
#: run may walk past of the table's records it did not ask for. A pass's epochs of one load lie a few apart (the other
#: tables' commits between them); one held back for a scope a write held may lie far back, read in a run of its own
_EPOCH_RUN_GAP: Final = 256


def _held_seq(token: str, state: ChangeLogState) -> int | None:
    """the sequence of ``token`` when the log as ``state`` holds it: its incarnation, within its retention.

    :param token: the epoch
    :ptype token: str
    :param state: the log's state
    :ptype state: ChangeLogState
    :return: the sequence, or None
    :rtype: int | None
    """
    parts = split_generation_token(token)
    if parts is None or parts[0] != state.incarnation or not state.held_from <= parts[1] <= state.last_seq:
        return None
    return parts[1]


def _epoch_runs(seqs: Iterable[int], gap: int) -> list[tuple[int, int]]:
    """sorted sequences cut into runs, each its first and last: a new run where the next lies more than ``gap`` on.

    :param seqs: the sequences, ascending, distinct
    :ptype seqs: Iterable[int]
    :param gap: the most two neighbours of one run lie apart
    :ptype gap: int
    :return: the runs, ascending
    :rtype: list[tuple[int, int]]
    """
    runs: list[tuple[int, int]] = []
    for seq in seqs:
        if runs and seq - runs[-1][1] <= gap:
            runs[-1] = (runs[-1][0], seq)
        else:
            runs.append((seq, seq))
    return runs


def _chain_break(
    entries: Sequence[ChangeLogEntry],
    resets: frozenset[int],
    keys: tuple[str, ...] | None,
    low: int,
    held_from: int,
    turns: LoopTurns | None = None,
) -> str | None:
    """why a walk of one table's records after ``low`` misses one, judged by each key's chain (plan 2 T7b, option B:
    the owner's ruling), or ``None`` when it misses none.

    Each record names its key's previous record (:func:`~threetears.core.collections.epoch_change.stored_prev`), the
    log having checked it at the append. Per key, in the log's order:

    - a link is trusted when the record names its previous one and the record before it in the walk names its own too
      (or it is the key's first in the walk, the mark before it): then the walk misses nothing between them exactly
      when the named record is the one before it (or, for the first, at or before the mark). One that names another
      is a record that left the log: the walk misses it, whatever the log's age says;
    - a link with a record naming none (a writer built before it, the rolling upgrade's old half) is judged as before,
      by the log's age: nothing between the two left the log only where the first lies at or past how far it aged out;
    - a reset (a whole-table record of reason ``reset``) voids every older record of its table, so its own link is
      never a miss;
    - after the key's last record in the walk, up to the generation read, only the log's age can say: nothing left the
      log there only where that record (or the mark) lies at or past how far it aged out. No record names the key's
      next one, so a later one that aged out with nothing after it is told only so. A key of ``keys`` with no record in
      the walk is judged so from the mark; a reader of every key (``keys`` ``None``, the wildcard) cannot name the keys
      it met none of, so past the log's age it misses records as before.

    :param entries: the walk's records, ascending, of every key read
    :ptype entries: Sequence[ChangeLogEntry]
    :param resets: the sequences of the resets among them
    :ptype resets: frozenset[int]
    :param keys: the keys read, or ``None`` for the wildcard
    :ptype keys: tuple[str, ...] | None
    :param low: the mark the walk is after
    :ptype low: int
    :param held_from: how far the log has aged out, plus one (:attr:`~threetears.nats.change_log.ChangeLogState.
        held_from`)
    :ptype held_from: int
    :param turns: on a thread (:func:`_walk_read`), its turns with the caller's loop, taken a record at a time; None on
        the loop itself, for a walk below :data:`_INLINE_BODIES` records
    :ptype turns: LoopTurns | None
    :return: ``aged_out`` where a missed record lies below where the log aged out, :data:`RECORD_DROPPED` where it
        lies within it; ``None`` when nothing is missed
    :rtype: str | None
    """
    if keys is None and low + 1 < held_from:
        return "aged_out"
    # each key met: its last record in the walk and whether that names its own previous one (function-local)
    met: dict[str, tuple[int, bool]] = {}
    for entry in entries:
        if turns is not None:
            turns.take()
        prev = stored_prev(entry.value)
        at, names = met.get(entry.key, (low, True))
        if entry.seq not in resets:
            if prev is not None and names:
                if (prev > low) if entry.key not in met else (prev != at):
                    return "aged_out" if at + 1 < held_from else RECORD_DROPPED
            elif at + 1 < held_from:
                return "aged_out"
        met[entry.key] = (entry.seq, prev is not None)
    tails = [met.get(key, (low, True))[0] for key in keys] if keys is not None else [at for at, _ in met.values()]
    return "aged_out" if any(at + 1 < held_from for at in tails) else None


#: below this many records a walk's bodies are read on the event loop, from it on on a thread taking turns with it
#: (:func:`_walk_read`, :mod:`threetears.core.loop_turns`). Why (cobalt dev, 2026-12-15): a writer's start, its quiet
#: pass and a copy's catch-up walked the records since the last fold (thousands) and read every body with pydantic on
#: the loop in one turn: 9 of 10 loop stalls of 50-230 ms were that read (``read_epoch_change_body``, its
#: ``_names_its_reach``, ``stored_prev``). Measured 2026-12-15 (macOS arm64, Python 3.14, pydantic 2): a body of 236
#: bytes reads in 6.5-7.1 us (validating the stored form 3.0, building the record 3.9; ``model_construct`` alone 3.5,
#: so a record checked in a worker process and built again here would still hold the loop half the time); 5,000
#: bodies held one turn 32-36 ms. On a plain thread (``asyncio.to_thread``) the loop waited on the interpreter lock
#: 18-25 ms at a time, the read being Python throughout; on a thread taking turns the longest turn was 1.5 ms over the
#: whole read (37.5 ms of wall, against 32 on the loop). A thread's round trip is 24-26 us, about four bodies: below 64
#: bodies (about 0.45 ms, :data:`threetears.core.loop_turns._HOLD_SECONDS`) the read stays where it is
_INLINE_BODIES: Final = 64

_Item = TypeVar("_Item")


def _in_turns(items: Iterable[_Item], turns: LoopTurns | None) -> Iterable[_Item]:
    """``items``, taking ``turns`` with the caller's loop as they go (:func:`~threetears.core.loop_turns.stepped`) on
    a thread; as they are on the loop itself (``turns`` None).

    :param items: the items
    :ptype items: Iterable[_Item]
    :param turns: the thread's turns with the caller's loop; None on the loop itself
    :ptype turns: LoopTurns | None
    :return: the items, in order
    :rtype: Iterable[_Item]
    """
    return items if turns is None else stepped(items, turns)


def _read_bodies(
    entries: Sequence[ChangeLogEntry], tokens: Sequence[str], table_name: str, turns: LoopTurns | None
) -> list[EpochChange]:
    """each entry's record, read as :func:`~threetears.core.collections.epoch_change.read_epoch_change_body` reads
    it, at its token; on a thread taking ``turns`` a record at a time (a record is bounded, 256 KiB; a walk of them is
    not), or on the loop with ``turns`` None.

    :param entries: the log's entries
    :ptype entries: Sequence[ChangeLogEntry]
    :param tokens: each entry's epoch, in order
    :ptype tokens: Sequence[str]
    :param table_name: the table every one must be of
    :ptype table_name: str
    :param turns: the thread's turns with the caller's loop; None on the loop itself
    :ptype turns: LoopTurns | None
    :return: the records, in order; built here and handed back whole, never shared while built
    :rtype: list[EpochChange]
    :raises GenerationUnavailableError: when one is malformed, or another table's
    """
    read: list[EpochChange] = []  # function-local, handed back whole
    for entry, token in zip(entries, tokens, strict=True):
        if turns is not None:
            turns.take()
        read.append(read_epoch_change_body(entry.value, table_name, token))
    return read


@dataclass(frozen=True, slots=True)
class _AskedRuns:
    """the epochs a :meth:`EpochGenerationReader.changes_of` asked, as the log holds them (:func:`_asked_runs`): built
    on one thread and handed back whole.

    :ivar seqs: each epoch's sequence, in the order asked; None for one the log cannot hold (:func:`_held_seq`)
    :ivar runs: the runs to read them in (:func:`_epoch_runs`)
    """

    seqs: tuple[int | None, ...]
    runs: tuple[tuple[int, int], ...]


def _asked_runs(
    tokens: Sequence[str], state: ChangeLogState, gap: int, loop: asyncio.AbstractEventLoop | None
) -> _AskedRuns:
    """each epoch's sequence where the log as ``state`` holds it, and the runs to read them in; on a thread taking
    turns with ``loop`` an epoch at a time, or on the loop itself with ``loop`` None (fewer than
    :data:`_INLINE_BODIES` epochs).

    :param tokens: the epochs
    :ptype tokens: Sequence[str]
    :param state: the log's state
    :ptype state: ChangeLogState
    :param gap: the reader's run gap
    :ptype gap: int
    :param loop: the caller's event loop, handed the turns; None when run on it
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: the sequences and the runs
    :rtype: _AskedRuns
    """
    turns = LoopTurns(loop) if loop is not None else None
    seqs = tuple([_held_seq(token, state) for token in _in_turns(tokens, turns)])
    wanted = sorted({seq for seq in _in_turns(seqs, turns) if seq is not None})  # function-local
    return _AskedRuns(seqs=seqs, runs=tuple(_epoch_runs(_in_turns(wanted, turns), gap)))


@dataclass(frozen=True, slots=True)
class _ChangesOf:
    """the records a :meth:`EpochGenerationReader.changes_of` found (:func:`_changes_found`): built on one thread and
    handed back whole.

    :ivar answers: each epoch's record in the order asked; None where the log holds none for it
    :ivar unfound: the places (in the order asked) of the epochs the log should hold and the read found no record of
    """

    answers: tuple[EpochChange | None, ...]
    unfound: tuple[int, ...]


def _changes_found(
    tokens: Sequence[str],
    seqs: Sequence[int | None],
    walked: Sequence[Sequence[ChangeLogEntry]],
    table_name: str,
    loop: asyncio.AbstractEventLoop | None,
) -> _ChangesOf:
    """each epoch's record among the runs' reads, read as
    :func:`~threetears.core.collections.epoch_change.read_epoch_change_body` reads it; on a thread taking turns with
    ``loop`` a record at a time, or on the loop itself with ``loop`` None (fewer than :data:`_INLINE_BODIES` epochs).

    :param tokens: the epochs, in the order asked
    :ptype tokens: Sequence[str]
    :param seqs: each epoch's sequence (:func:`_asked_runs`)
    :ptype seqs: Sequence[int | None]
    :param walked: each run's records of each key
    :ptype walked: Sequence[Sequence[ChangeLogEntry]]
    :param table_name: the table every one must be of
    :ptype table_name: str
    :param loop: the caller's event loop, handed the turns; None when run on it
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: the records, and the epochs the log should hold that the reads did not find
    :rtype: _ChangesOf
    :raises GenerationUnavailableError: when one is malformed, or another table's
    """
    turns = LoopTurns(loop) if loop is not None else None
    found: dict[int, ChangeLogEntry] = {}  # function-local
    for entries in walked:
        found.update((entry.seq, entry) for entry in _in_turns(entries, turns))
    places: list[int] = []  # function-local: where each record found goes
    held: list[ChangeLogEntry] = []  # function-local
    unfound: list[int] = []  # function-local
    for place, seq in _in_turns(enumerate(seqs), turns):
        if seq is None:
            continue
        entry = found.get(seq)
        if entry is None:
            unfound.append(place)
        else:
            places.append(place)
            held.append(entry)
    read = _read_bodies(held, [tokens[place] for place in _in_turns(places, turns)], table_name, turns)
    answers: list[EpochChange | None] = [None] * len(tokens)  # function-local, handed back whole
    for place, record in _in_turns(zip(places, read, strict=True), turns):
        answers[place] = record
    return _ChangesOf(answers=tuple(answers), unfound=tuple(unfound))


@dataclass(frozen=True, slots=True)
class _WalkRead:
    """what a walk's records say (:func:`_walk_read`): built on one thread and handed back whole.

    :ivar changes: the records of this reader's database, in the log's order
    :ivar resets: the sequences of the resets among every record read
    :ivar skipped: the newest sequence walked past as another database's, 0 for none
    :ivar last: the newest sequence read, the mark's for none
    :ivar broken: :func:`_chain_break`'s answer
    """

    changes: tuple[EpochChange, ...]
    resets: tuple[int, ...]
    skipped: int
    last: int
    broken: str | None


def _of_another_database(change: EpochChange, database: str | None) -> bool:
    """whether ``change`` was written in another database than a reader's ``database``: it names one, and not this one.

    :param change: a record of a table the reader follows
    :ptype change: EpochChange
    :param database: the reader's database; None reads every record as its own
    :ptype database: str | None
    :return: whether a walk skips it
    :rtype: bool
    """
    return database is not None and change.database is not None and change.database != database


def _walk_read(
    walked: Sequence[Sequence[ChangeLogEntry]],
    table_name: str,
    incarnation: str,
    database: str | None,
    keys: tuple[str, ...] | None,
    low: int,
    held_from: int,
    loop: asyncio.AbstractEventLoop | None,
) -> _WalkRead:
    """a walk's records read and judged (:meth:`EpochGenerationReader.changes_after`): every key's records merged by
    the log's sequence, every body read, the resets found, another database's records walked past and each key's chain
    judged. On a thread taking turns with ``loop`` a record at a time, or on the loop itself with ``loop`` None (a walk
    below :data:`_INLINE_BODIES` records).

    :param walked: each key's records, each ascending
    :ptype walked: Sequence[Sequence[ChangeLogEntry]]
    :param table_name: the table
    :ptype table_name: str
    :param incarnation: the log's incarnation, each record's token's
    :ptype incarnation: str
    :param database: the reader's database; None reads every record as its own
    :ptype database: str | None
    :param keys: the keys read, or ``None`` for the wildcard (:func:`_chain_break`)
    :ptype keys: tuple[str, ...] | None
    :param low: the mark the walk is after
    :ptype low: int
    :param held_from: how far the log has aged out, plus one
    :ptype held_from: int
    :param loop: the caller's event loop, handed the turns; None when run on it
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: what the records say
    :rtype: _WalkRead
    :raises GenerationUnavailableError: when a record is malformed, or another table's
    """
    turns = LoopTurns(loop) if loop is not None else None
    # every per-record pass here takes its turns (_in_turns): a pass that took none (the tokens made, the records
    # sorted by a Python key, the resets found) held the loop 1-2 ms at 4,000 records on a fast host and past 5 ms on
    # the pool's slowest (brooks-nas, 2026-12-16)
    entries = sorted(
        (entry for each in walked for entry in _in_turns(each, turns)), key=attrgetter("seq")
    )  # function-local
    tokens = [_token(incarnation, entry.seq) for entry in _in_turns(entries, turns)]  # function-local
    read = _read_bodies(entries, tokens, table_name, turns)
    changes: list[EpochChange] = []  # function-local, handed back whole
    resets: list[int] = []  # function-local
    skipped = 0
    for entry, change in _in_turns(zip(entries, read, strict=True), turns):
        if change.whole_table and change.reason == RESET_REASON:
            resets.append(entry.seq)
        if _of_another_database(change, database):
            # WHY (2026-11-16): another database's table of this name (the hub's and identity-core's
            # coordination_revocations); its keys, truncates and brackets are not this database's rows. Walked
            # past, so the mark still reaches the head (its link in its key's chain is judged all the same)
            _other_database_records().labels(table=table_name).inc()
            skipped = entry.seq
            continue
        changes.append(change)
    # judged by each key's chain, not by the log's age alone (plan 2 T7b, option B): a walk past where the log aged
    # out is complete when every key's records link back to the mark, and one within it misses a record whose
    # successor names it, which age alone never told
    broken = _chain_break(entries, frozenset(resets), keys, low, held_from, turns)
    return _WalkRead(
        changes=tuple(changes),
        resets=tuple(resets),
        skipped=skipped,
        last=entries[-1].seq if entries else low,
        broken=broken,
    )


async def _records_between(log: ChangeLogLike, after: int, upto: int, key: str) -> list[ChangeLogEntry]:
    """one key's records after ``after`` up to ``upto``: one named consumer's read.

    :param log: the change log
    :ptype log: ChangeLogLike
    :param after: the sequence to read past
    :ptype after: int
    :param upto: the last sequence wanted
    :ptype upto: int
    :param key: the key or filter
    :ptype key: str
    :return: the records
    :rtype: list[ChangeLogEntry]
    """
    return await log.records_after(key, after, upto)


class _ChangeLogReading:
    """what a source and a reader share: reading the change log, never declaring it.

    A reader built with a pod's :class:`~threetears.core.tenancy.PodTenants` reads each table under the keys
    its declared tenancy names (:meth:`~threetears.core.tenancy.PodTenants.keys_for`), which are exactly the
    keys the pod's grant names; one built without reads every tenant through the wildcard (a platform
    service). Either way a table's records are merged by the log's sequence, and its generation is the
    newest of them.
    """

    def __init__(
        self,
        nats_client: ChangeLogBinder,
        *,
        tenants: PodTenants | None = None,
        absent_log_poll: timedelta = _ABSENT_LOG_POLL,
        database: str | None = None,
        epoch_run_gap: int = _EPOCH_RUN_GAP,
    ) -> None:
        """capture the client and the tenants it reads; no I/O.

        :param nats_client: a connected client that binds change logs
        :ptype nats_client: ChangeLogBinder
        :param tenants: the pod's tenants; ``None`` reads every tenant
        :ptype tenants: PodTenants | None
        :param absent_log_poll: how often a watch on a log not yet declared looks again
        :ptype absent_log_poll: timedelta
        :param database: the database this process writes and follows, by its change-note ring's schema: a source
            names it on every record, and a walk skips a record naming another (module docstring). ``None`` names
            none and walks every record, as before
        :ptype database: str | None
        :param epoch_run_gap: the most sequences apart two epochs read in one run of :meth:`changes_of` may lie;
            :data:`_EPOCH_RUN_GAP` by default
        :ptype epoch_run_gap: int
        :return: nothing
        :rtype: None
        :raises TypeError: when ``tenants`` is anything but a :class:`~threetears.core.tenancy.PodTenants`
        """
        if tenants is not None and not isinstance(tenants, PodTenants):
            raise TypeError(f"a pod's reader takes its PodTenants, never a list of tenants; got {tenants!r}")
        self._nats = nats_client
        self._tenants = tenants
        self._database = database
        # read-only snapshots replaced whole on a change (decision 41); one entry per table
        self._tenants_of: Mapping[str, tuple[str, ...]] = EMPTY
        # each table this pod's tenants cannot read, with why, and the subject the broker refused (``None`` when
        # the tenants name no key for it): a wiring error, so a later read is answered at once rather than waiting
        # on the broker again, for as long as the client still holds the refusal (a new credential clears it)
        self._refused: Mapping[str, tuple[ChangeLogKeyRefusedError, str | None]] = EMPTY
        self._absent_log_poll = absent_log_poll
        self._epoch_run_gap = epoch_run_gap
        # the keys of each watched table whose consumer NATS took and that has it still, and those that had one since
        # the table's watch was last started
        self._open: HashedMap[str, frozenset[str]] = hashed_map()
        self._seen_open: HashedMap[str, frozenset[str]] = hashed_map()
        # what is told of a watch that lost its consumer, or has one again (:meth:`tell_consumer_change`); replaced whole
        self._on_consumer_change: tuple[Callable[[], None], ...] = ()

    def _table_tenants(self, pod: PodTenants, table_name: str) -> tuple[str, ...]:
        """the tenants this pod reads ``table_name`` under, by the table's declared tenancy.

        :param pod: this reader's tenants
        :ptype pod: PodTenants
        :param table_name: the table
        :ptype table_name: str
        :return: the tenant tokens
        :rtype: tuple[str, ...]
        :raises ChangeLogKeyRefusedError: when the table is a schema table and the pod reads no schema
        """
        tenants = self._tenants_of.get(table_name)
        if tenants is None:
            try:
                tenants = pod.keys_for(tenancy_of_table(table_name))
            except ValueError as exc:
                refused = ChangeLogKeyRefusedError(
                    f"{table_name!r} cannot be read by this pod: {exc}; it is wired as {pod!r}. A pod that owns a "
                    f"space is wired with PodTenants(schema=<its ns_<hex>>), whose key its host grants "
                    f"(s-<schema>.>)",
                    table=table_name,
                    keys=(),
                    tenants=pod,
                )
                self._refused = with_entry(self._refused, table_name, (refused, None))
                raise refused from exc
            self._tenants_of = with_entry(self._tenants_of, table_name, tenants)
        return tenants

    def _keys(self, table_name: str) -> tuple[str, ...]:
        """the keys (or the one wildcard filter) this reader reads ``table_name``'s records under.

        :param table_name: the table
        :ptype table_name: str
        :return: the keys
        :rtype: tuple[str, ...]
        :raises ChangeLogKeyRefusedError: when this pod cannot read the table at all (no key for it, or a key the
            broker refused it before)
        """
        if self._tenants is None:
            return (epoch_change_filter(table_name),)
        refused = self._refused.get(table_name)
        if refused is not None:
            if self._still_refused(refused[1]):
                raise refused[0]
            self._refused = without_entry(self._refused, table_name)
        return tuple(epoch_change_key(table_name, tenant) for tenant in self._table_tenants(self._tenants, table_name))

    def _still_refused(self, subject: str | None) -> bool:
        """whether a refusal this reader remembered still holds.

        :param subject: the subject the broker refused, or ``None`` when the pod's tenants name no key (which
            holds for the reader's life: its tenants never change)
        :ptype subject: str | None
        :return: ``True`` while the client still records the refusal; a client that keeps no record (the
            in-memory fake) holds it for the reader's life
        :rtype: bool
        """
        if subject is None:
            return True
        refused_since = getattr(self._nats, "publish_refused_since", None)
        if not callable(refused_since):
            return True
        return refused_since(subject, 0.0) is not None

    async def _each_key[T](self, table_name: str, read: Callable[[str], Awaitable[T]]) -> list[T]:
        """``read`` of each key this reader reads ``table_name`` under, together; a key refused is remembered.

        :param table_name: the table
        :ptype table_name: str
        :param read: one key's read
        :ptype read: Callable[[str], Awaitable[T]]
        :return: each key's answer, in key order
        :rtype: list[T]
        :raises ChangeLogKeyRefusedError: when this pod cannot read the table, or the broker refused one of its
            keys (the pod's grant does not name it), which later reads of the table answer at once while the
            client still holds the refusal
        :raises KvBucketNotFoundError: when the log is absent
        :raises KvError: when the log cannot be read
        """
        keys = self._keys(table_name)
        try:
            return list(await asyncio.gather(*(read(key) for key in keys)))
        except KvReadRefusedError as exc:
            refused = ChangeLogKeyRefusedError(
                f"{table_name!r}'s change-log keys {list(keys)} were refused to this pod, wired as {self._tenants!r}: "
                f"{exc}. Its host grants a tool pod s-<its schema>.> and the platform tables' keys; check that the "
                f"pod's schema (PodTenants.schema) is the space the hub granted it",
                table=table_name,
                keys=keys,
                tenants=self._tenants,
            )
            self._refused = with_entry(self._refused, table_name, (refused, exc.subject))
            raise refused from exc

    @property
    def database(self) -> str | None:
        """the database this source or reader names, by its change-note ring's schema; ``None`` when it names none.

        :return: the name
        :rtype: str | None
        """
        return self._database

    async def _newest(self, table_name: str, held_from: int = 0) -> ChangeLogEntry | None:
        """the newest record of ``table_name`` among the keys this reader reads, that the log holds within its age.

        A key whose last record lies below ``held_from`` (how far the log aged out:
        :attr:`~threetears.nats.change_log.ChangeLogState.held_from`) answers none, as a key whose records all aged out
        does: such a record is held only because it is kept, and a later record of the key that was not kept may have
        aged out after it with nothing left in the log to name it (plan 2 T7b). Answering the kept one would move the
        table's generation back to it, and a walk to it would vouch past the one that went.

        :param table_name: the table
        :ptype table_name: str
        :param held_from: the first sequence the log holds every record from, as the state read before this names it
        :ptype held_from: int
        :return: the record, or ``None`` when it has none
        :rtype: ChangeLogEntry | None
        :raises KvBucketNotFoundError: when the log is absent
        :raises KvError: when the log cannot be read
        """
        newest, _ = await self._newest_and_data(table_name, held_from)
        return newest

    async def _newest_and_data(self, table_name: str, held_from: int = 0) -> tuple[ChangeLogEntry | None, int]:
        """:meth:`_newest`, and from the same records the table's newest record that is not quiet-time cleanup's: each
        key's last record says its own (:func:`~threetears.core.collections.epoch_change.entry_newest_data`), and the
        table's is the newest of them. No read beyond :meth:`_newest`'s: one direct get a key.

        :param table_name: the table
        :ptype table_name: str
        :param held_from: as :meth:`_newest`
        :ptype held_from: int
        :return: the newest record (``None`` when none), and the newest data record's sequence (``0`` for none)
        :rtype: tuple[ChangeLogEntry | None, int]
        :raises KvBucketNotFoundError: when the log is absent
        :raises KvError: when the log cannot be read
        """
        log = self._log()
        entries = await self._each_key(table_name, log.last)
        held = [entry for entry in entries if entry is not None and entry.seq >= held_from]
        if not held:
            return None, 0
        return max(held, key=lambda entry: entry.seq), max(entry_newest_data(entry.seq, entry.value) for entry in held)

    def _log(self) -> ChangeLogLike:
        """the change log, bound through the client.

        :return: the log
        :rtype: ChangeLogLike
        :raises GenerationUnavailableError: when the client binds no change log
        """
        if not isinstance(self._nats, ChangeLogBinder):
            raise GenerationUnavailableError(
                f"{type(self._nats).__name__} binds no change log, so no epoch can be read"
            )
        return self._nats.change_log(EPOCH_CHANGES_BUCKET)

    @property
    def closed(self) -> bool:
        """whether the client's connection is closed, so no watch through it can deliver again.

        :return: ``True`` once the client reports itself closed
        :rtype: bool
        """
        return getattr(self._nats, "is_closed", False) is True

    async def _state(self) -> ChangeLogState | None:
        """the log's state, or ``None`` when the broker holds no log.

        :return: the state
        :rtype: ChangeLogState | None
        :raises GenerationUnavailableError: when the log cannot be read
        """
        try:
            return await self._log().state()
        except KvError as exc:
            raise GenerationUnavailableError(f"the epoch change log could not be read: {exc}") from exc

    async def log_state(self) -> ChangeLogState | None:
        """what the change log holds, or ``None`` when the broker holds none.

        :return: the state
        :rtype: ChangeLogState | None
        :raises GenerationUnavailableError: when the log cannot be read
        """
        return await self._state()

    async def newest_epochs(self, tables: Sequence[str]) -> tuple[ChangeLogState | None, dict[str, int]]:
        """the log's state, then the sequence of each table's newest epoch (``0`` for none), in one pass.

        The state is read first, so an epoch appended after it is seen in the table's newest, never
        hidden behind the state's head: what the follower's quiet pass needs to move a mark safely.

        :param tables: the tables
        :ptype tables: Sequence[str]
        :return: the state, ``None`` when the broker holds no log (and then no tables), and each table's newest
        :rtype: tuple[ChangeLogState | None, dict[str, int]]
        :raises GenerationUnavailableError: when the log cannot be read
        """
        state = await self._state()
        if state is None or not tables:
            return state, {}
        try:
            newest = await asyncio.gather(*(self._newest(table, state.held_from) for table in tables))
        except KvBucketNotFoundError:
            # NOSILENT: the log went between the reads: as absent as before the first
            return None, {}
        except KvError as exc:
            raise GenerationUnavailableError(f"the newest epochs could not be read: {exc}") from exc
        return state, {
            table: entry.seq if entry is not None else 0 for table, entry in zip(tables, newest, strict=True)
        }

    async def newest_data_epochs(self, tables: Sequence[str]) -> tuple[ChangeLogState | None, dict[str, int]]:
        """:meth:`newest_epochs`, each table's newest record that is not quiet-time cleanup's in place of its newest
        (:meth:`_newest_and_data`): the same reads, one pass.

        WHY (owner's ruling 2026-12-15, run 27): the writer's quiet pass judged a table written by its newest record,
        and a table under cleanup always had a cleanup record past its full, so its full never moved and every new
        writer holding asked a refold of its states for nothing (``DeltaFolds._refold_stale``).

        :param tables: the tables
        :ptype tables: Sequence[str]
        :return: the state, ``None`` when the broker holds no log (and then no tables), and each table's newest data
            record (``0`` for none)
        :rtype: tuple[ChangeLogState | None, dict[str, int]]
        :raises GenerationUnavailableError: when the log cannot be read
        """
        state = await self._state()
        if state is None or not tables:
            return state, {}
        try:
            newest = await asyncio.gather(*(self._newest_and_data(table, state.held_from) for table in tables))
        except KvBucketNotFoundError:
            # NOSILENT: the log went between the reads: as absent as before the first
            return None, {}
        except KvError as exc:
            raise GenerationUnavailableError(f"the newest epochs could not be read: {exc}") from exc
        return state, {table: data for table, (_, data) in zip(tables, newest, strict=True)}

    async def read(self, table_name: str) -> str | None:
        """the table's current generation: the sequence of its newest epoch, or ``:0`` when it has none.

        :param table_name: the collection's table
        :ptype table_name: str
        :return: the token ``incarnation:sequence``, or ``None`` when the broker holds no log (lost,
            or never declared)
        :rtype: str | None
        :raises GenerationUnavailableError: when the log cannot be read
        """
        state = await self._state()
        if state is None:
            return None
        try:
            newest = await self._newest(table_name, state.held_from)
        except KvBucketNotFoundError:
            # NOSILENT: the log went between the two reads: as absent as before the first
            return None
        except KvError as exc:
            raise GenerationUnavailableError(f"write generation for {table_name!r} could not be read: {exc}") from exc
        return _token(state.incarnation, newest.seq if newest is not None else 0)

    async def read_data(self, table_name: str) -> str | None:
        """:meth:`read`, the table's newest record that is not quiet-time cleanup's in place of its newest
        (:meth:`_newest_and_data`): the same reads (the log's state, then one direct get a key of the table), no other.

        WHY (prod 2026-12-19, lsf_county_projections: a history load stalled 8 hours, 35 states behind, both followers
        current): a copy's mark of a table is its newest data record (``GenerationMarks.held_at``); a cleanup record
        only vouches and never moves it. Compared against :meth:`read`, a quiet table whose newest record is cleanup's
        is behind for ever, as nothing writes data to move it. What a takeover's readiness is judged against
        (``WriterDrops``), as the fold's quiet pass judges by :meth:`newest_data_epochs` (owner's ruling 2026-12-15).

        :param table_name: the collection's table
        :ptype table_name: str
        :return: the token ``incarnation:sequence`` (``:0`` when the log holds no data record of it), or ``None`` when
            the broker holds no log
        :rtype: str | None
        :raises GenerationUnavailableError: when the log cannot be read
        """
        state = await self._state()
        if state is None:
            return None
        try:
            _, data = await self._newest_and_data(table_name, state.held_from)
        except KvBucketNotFoundError:
            # NOSILENT: the log went between the two reads: as absent as before the first
            return None
        except KvError as exc:
            raise GenerationUnavailableError(f"write generation for {table_name!r} could not be read: {exc}") from exc
        return _token(state.incarnation, data)

    async def read_vouched(self, table_name: str) -> str | None:
        """the table's generation as a position the log vouches for: what a full, or a copy's cold-start mark, is
        stamped at, its rows read AFTER this returns.

        The sequence of the table's newest epoch when the log holds one; when it holds none, the log's newest sequence
        (``last_seq``) as the state was read before the table's newest. WHY (2026-11-28): :meth:`read` answers ``:0``
        for a table whose every epoch aged out of the log's retention, the same as one never written. A full stamped
        ``:0`` there sits before the log's oldest record, so every copy loading it judged ``aged_out`` (the log can no
        longer say what came after ``:0``) and waited for ever for a recovered full no rebuild made: a rebuild stamped
        ``:0`` again (local replay, 2026-11-28: three static geography tables, 6,853 rows each, unsettled after a pod
        start more than 24 h after their last write). ``last_seq`` is where the log can vouch from: the state is read
        first, so an epoch of the table appended after it is seen as its newest (and is the answer), and one appended
        after both reads lies past ``last_seq`` and is walked as usual; the rows, read after, hold every change up to
        it. :meth:`read` keeps its compare-only ``:0``, so another table's writes never move this table's token and a
        follower never judges an epoch missed that was not this table's.

        :param table_name: the collection's table
        :ptype table_name: str
        :return: the token ``incarnation:sequence``, or ``None`` when the broker holds no log
        :rtype: str | None
        :raises GenerationUnavailableError: when the log cannot be read
        """
        state = await self._state()
        if state is None:
            return None
        try:
            newest = await self._newest(table_name, state.held_from)
        except KvBucketNotFoundError:
            # NOSILENT: the log went between the two reads: as absent as before the first
            return None
        except KvError as exc:
            raise GenerationUnavailableError(f"write generation for {table_name!r} could not be read: {exc}") from exc
        return _token(state.incarnation, newest.seq if newest is not None else state.last_seq)

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        """the change of the epoch ``token``, or ``None`` when the log does not hold it.

        :param table_name: the table
        :ptype table_name: str
        :param token: the epoch
        :ptype token: str
        :return: the record; ``None`` when the log is absent, of another incarnation, or no longer
            keeps it -- the follower is then behind
        :rtype: EpochChange | None
        :raises GenerationUnavailableError: when the log cannot be read, or holds another table's
            record at that sequence
        """
        parts = split_generation_token(token)
        state = await self._state()
        if parts is None or state is None or parts[0] != state.incarnation:
            return None
        seq = parts[1]
        if seq < state.held_from or seq > state.last_seq:
            # retention took it (or the log has aged past it: ChangeLogState.held_from), or the log never held it: the
            # follower is behind
            return None
        try:
            # WHY (2026-11-24): read by the table's keys, never by sequence. A message get by sequence
            # ($JS.API.STREAM.MSG.GET) carries its subject in the request body, where no grant can narrow it, so
            # the hub grants no pod that verb on the shared log: a pod writer's delta-file recreate asked for its
            # epoch so, was refused, and waited out a 5 s deadline on every try (local replay, 2026-11-24). Each
            # key's named consumer from ``seq - 1`` (its filter rides in the create subject, which pod grants
            # name) finds the table's record at ``seq`` when the log holds one there.
            log = self._log()
            walked = await self._each_key(table_name, lambda key: log.records_after(key, seq - 1, seq))
        except KvBucketNotFoundError:
            # NOSILENT: the log went between the two reads
            return None
        except KvError as exc:
            raise GenerationUnavailableError(
                f"the change of {table_name!r} at {token!r} could not be read: {exc}"
            ) from exc
        entry = next((entry for entries in walked for entry in entries if entry.seq == seq), None)
        if entry is None:
            after = await self._state()
            if after is None or after.incarnation != state.incarnation or seq < after.held_from:
                # retention took it (or the log went) between the reads: the follower is behind, as before them
                return None
            # the log holds ``seq`` under none of the keys this reader reads ``table_name`` by
            raise GenerationUnavailableError(
                f"the epoch {token!r} is not one of {table_name!r}'s records under the keys this reader reads"
            )
        return read_epoch_change_body(entry.value, table_name, token)

    async def changes_of(self, table_name: str, tokens: Sequence[str]) -> tuple[EpochChange | None, ...]:
        """each epoch's record as :meth:`change` answers it, read together: one read of the log a key for each run of
        the epochs asked (:func:`_epoch_runs`), never one an epoch.

        Why (reports' replay run 20, 2026-11-29): a copy follower's pass of one load read its 560 epochs' records with
        :meth:`change`, each the log's state and a named consumer made, read and deleted a key, and spent 23-47 s of
        the pass staging. A run's read walks the table's own records between its first epoch and its last (the
        consumer's filter skips every other table's on the broker) and keeps those asked; a run ends where the next
        epoch asked lies more than the reader's run gap (:data:`_EPOCH_RUN_GAP` by default) sequences on, so a pass never walks past more than that of
        records it did not ask for, and never makes more reads than :meth:`change` made.

        :param table_name: the table
        :ptype table_name: str
        :param tokens: the epochs
        :ptype tokens: Sequence[str]
        :return: each epoch's record in the order asked; ``None`` where :meth:`change` answers ``None``
        :rtype: tuple[EpochChange | None, ...]
        :raises GenerationUnavailableError: when the log cannot be read, or holds another table's record at an epoch
            asked
        """
        if not tokens:
            return ()
        state = await self._state()
        if state is None:
            return (None,) * len(tokens)
        # every per-epoch pass (each epoch's sequence, the runs, the records matched, read and put in order) runs on a
        # thread taking turns with the loop for a pass of hundreds (_INLINE_BODIES' why), never on the loop: done there
        # around the thread's read of the bodies, 4,000 epochs held the loop 2 ms a turn on a fast host and past 5 ms
        # on the pool's slowest (brooks-nas, 2026-12-16)
        loop = asyncio.get_running_loop() if len(tokens) >= _INLINE_BODIES else None
        if loop is None:
            asked = _asked_runs(tokens, state, self._epoch_run_gap, None)
        else:
            asked = await asyncio.to_thread(_asked_runs, tokens, state, self._epoch_run_gap, loop)
        walked: list[Sequence[ChangeLogEntry]] = []  # function-local: each run's reads, a list per key
        try:
            log = self._log()
            for low, high in asked.runs:
                walked.extend(await self._each_key(table_name, partial(_records_between, log, low - 1, high)))
        except KvBucketNotFoundError:
            # NOSILENT: the log went between the reads: as absent as before the first
            return (None,) * len(tokens)
        except KvError as exc:
            raise GenerationUnavailableError(f"the changes of {table_name!r} could not be read: {exc}") from exc
        # each epoch asked that the log holds, read as change reads it
        if loop is None:
            found = _changes_found(tokens, asked.seqs, walked, table_name, None)
        else:
            found = await asyncio.to_thread(_changes_found, tokens, asked.seqs, walked, table_name, loop)
        if not found.unfound:
            return found.answers
        after = await self._state()
        for place in found.unfound:
            seq = asked.seqs[place]
            if (
                after is not None
                and after.incarnation == state.incarnation
                and seq is not None
                and seq >= after.held_from
            ):
                # the log holds ``seq`` under none of the keys this reader reads ``table_name`` by
                raise GenerationUnavailableError(
                    f"the epoch {tokens[place]!r} is not one of {table_name!r}'s records under the keys this reader "
                    "reads"
                )
        # retention took each (or the log went) between the reads: the follower is behind, as for one never held
        return found.answers

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        """every epoch of ``table_name`` after ``after`` and up to ``upto``, as the log holds them, in order.

        Judged by each key's chain (:func:`_chain_break`; plan 2 T7b, option B): every record names its key's previous
        one, so a walk misses nothing exactly when each key's records link back to the mark, whatever the log's age,
        and is told a record that left the log (aged out, removed once listed, or kept out) whenever a later record of
        its key names it. Where no record names the next (after a key's last record in the walk, and for a record a
        writer built before the chain appended) the log's age judges, as before
        (:attr:`~threetears.nats.change_log.ChangeLogState.held_from`).

        :param table_name: the table
        :ptype table_name: str
        :param after: the follower's mark
        :ptype after: str
        :param upto: the generation read
        :ptype upto: str
        :return: the walk
        :rtype: EpochWalk
        :raises GenerationUnavailableError: when the log cannot be read
        """
        low = split_generation_token(after)
        high = split_generation_token(upto)
        state = await self._state()
        if low is None or high is None or state is None or low[0] != state.incarnation or high[0] != low[0]:
            # the log moved (absent, or another incarnation than the mark's): record_missing, the walk's default; the
            # next pass judges the log as it then is
            return EpochWalk(changes=(), complete=False, first_missing=upto)
        within_age = state.held_from <= low[1] + 1
        # a walk that stops short of the generation read lost a record for good. WHY (owner's ruling 2026-12-04): a
        # record is never "not yet" on this walk: the head it walks to is one the log itself reported, a record's
        # sequence exists only once it is stored, and a short read raises (record_unreadable). Answered as
        # record_missing, three readers took it as a wait that ends on its own and held on it for ever; its own reason
        # is final everywhere
        reason = RECORD_DROPPED if within_age else "aged_out"
        try:
            # each key this reader reads, read through its own filtered consumer, merged by the log's sequence
            log = self._log()
            walked = await self._each_key(table_name, lambda key: log.records_after(key, low[1], high[1]))
        except KvBucketNotFoundError:
            # NOSILENT: the log went mid-walk; nothing read is trusted, and the follower is behind (record_missing: the
            # log moved, and the next pass judges it as it then is)
            return EpochWalk(changes=(), complete=False, first_missing=_token(state.incarnation, low[1] + 1))
        except KvError as exc:
            raise GenerationUnavailableError(f"the epochs of {table_name!r} could not be read: {exc}") from exc
        keys = None if self._tenants is None else self._keys(table_name)
        if sum(len(entries) for entries in walked) < _INLINE_BODIES:
            read = _walk_read(
                walked, table_name, state.incarnation, self._database, keys, low[1], state.held_from, None
            )
        else:
            # thousands of records since a fold are read on a thread taking turns with the loop (_INLINE_BODIES' why)
            read = await asyncio.to_thread(
                _walk_read,
                walked,
                table_name,
                state.incarnation,
                self._database,
                keys,
                low[1],
                state.held_from,
                asyncio.get_running_loop(),
            )
        broken, seq = read.broken, read.last
        complete = broken is None
        if broken is not None:
            reason = broken
        if seq < high[1]:
            # the generation read is past the newest record the walk found: that record is gone, for good
            complete = False
        first_missing = None if complete else _token(state.incarnation, low[1] + 1)
        return EpochWalk(
            changes=read.changes,
            complete=complete,
            first_missing=first_missing,
            reason=reason,
            resets=read.resets,
            # read and skipped, said only where every chain read is intact: a skipped record past a broken link
            # vouches nothing of what the break lost (EpochWalk.skipped_to)
            skipped_to=read.skipped if broken is None else 0,
        )

    async def continues(self, incarnation: str) -> tuple[str, int | None] | LogRestoring | None:
        """the lost log's incarnation the log ``incarnation`` continues, and the sequence its notes cover it from.

        One read of the log's state (``STREAM.INFO``: its metadata), no record.

        :param incarnation: the log's incarnation, as a generation read names it
        :ptype incarnation: str
        :return: ``(lost incarnation, covered from)``; the second is ``None`` when the notes vouched for none
            of the lost log. :class:`~threetears.core.collections.epoch_change.LogRestoring` while the keeper is
            still restoring ``incarnation`` (marked ``restoring``, not labelled yet). ``None`` when the log was not
            restored, or is no longer ``incarnation``
        :rtype: tuple[str, int | None] | LogRestoring | None
        :raises GenerationUnavailableError: when the log cannot be read
        """
        state = await self._state()
        if state is None or state.incarnation != incarnation:
            return None
        if state.continues is None:
            # WHY a third answer (study of unknown keys 2026-12-02, cause 5): "being restored" and "continues nothing"
            # were both None, so a reader of the lost log could not tell a wait from a log that will never bridge
            return None if state.restoring is None else LogRestoring(lost=state.restoring)
        return state.continues, state.covered_from

    async def quiet_after(self, table_name: str, mark: str) -> EpochQuiet:
        """what the log can vouch for of ``table_name`` after ``mark``: how far the mark may move, or that it aged out.

        The log's state is read before the table's newest epoch, so an epoch of the table appended
        between the two is seen, and never skipped.

        :param table_name: the table
        :ptype table_name: str
        :param mark: the follower's mark
        :ptype mark: str
        :return: the log's answer; nothing to vouch for when the mark is of another incarnation
        :rtype: EpochQuiet
        :raises GenerationUnavailableError: when the log cannot be read
        """
        parts = split_generation_token(mark)
        state = await self._state()
        if parts is None or state is None or parts[0] != state.incarnation:
            return EpochQuiet(through=None)
        aged_out = state.held_from > parts[1] + 1 and state.last_seq > parts[1]
        try:
            newest, data = await self._newest_and_data(table_name, state.held_from)
        except KvBucketNotFoundError:
            # NOSILENT: the log went between the reads; nothing is vouched for, and the next judgement reads again
            return EpochQuiet(through=None)
        except KvError as exc:
            raise GenerationUnavailableError(f"the epochs of {table_name!r} could not be read: {exc}") from exc
        written = newest.seq if newest is not None else 0
        quiet = written <= parts[1] and state.last_seq > parts[1]
        return EpochQuiet(
            through=_token(state.incarnation, state.last_seq) if quiet else None,
            aged_out=aged_out,
            # where the data stands, from the same read (a cleanup record changes nothing a reader sees)
            # (``:0`` when the log holds only cleanup records of it: nothing is learned of the data)
            newest_data=_token(state.incarnation, data) if newest is not None else None,
        )

    async def watch(self, table_name: str) -> AsyncGenerator[str | None]:
        """the table's newest epoch, then each later one, until the caller stops.

        Pushed by the broker through one named consumer on the table's key in the log, which the
        bucket grant a pod holds admits. A table with no epoch yields nothing until it has one.

        :param table_name: the collection's table
        :ptype table_name: str
        :return: the generation tokens, in order
        :rtype: AsyncGenerator[str | None]
        :raises GenerationUnavailableError: when the log cannot be read or watched
        :raises KvError: when the connection closes, so nothing can ever be delivered again
        """
        self._open = self._open.set(table_name, frozenset())
        self._seen_open = self._seen_open.set(table_name, frozenset())
        await self._until_declared(table_name)
        async with aclosing(self._watch_keys(table_name)) as updates:
            async for update in updates:
                # the incarnation is read with each push: a log lost and declared again numbers from
                # one under a new one, and a push read against the old would look already applied
                now = await self._state()
                yield None if now is None else _token(now.incarnation, update.revision)

    def watch_open(self, table_name: str) -> bool:
        """whether the running watch of ``table_name`` had a consumer the server took, on every key it reads: a later
        epoch would be pushed. A watch never raises for a consumer NATS refuses, so only this tells.

        :param table_name: the table
        :ptype table_name: str
        :return: ``True`` while each key's watch has its consumer
        :rtype: bool
        """
        opened: frozenset[str] = self._open.get(table_name, frozenset())
        return opened.issuperset(self._keys(table_name))

    def _opened(self, table_name: str, key: str) -> None:
        """note that the watch of one key of a table has its consumer.

        :param table_name: the table
        :ptype table_name: str
        :param key: the key
        :ptype key: str
        :return: nothing
        :rtype: None
        """
        again = key in self._seen_open.get(table_name, frozenset())
        self._open = self._open.set(table_name, self._open.get(table_name, frozenset()) | {key})
        self._seen_open = self._seen_open.set(table_name, self._seen_open.get(table_name, frozenset()) | {key})
        if again:
            for tell in self._on_consumer_change:
                tell()

    def _gone(self, table_name: str, key: str) -> None:
        """note that the watch of one key of a table has no consumer until it is opened again.

        :param table_name: the table
        :ptype table_name: str
        :param key: the key
        :ptype key: str
        :return: nothing
        :rtype: None
        """
        self._open = self._open.set(table_name, self._open.get(table_name, frozenset()) - {key})
        for tell in self._on_consumer_change:
            tell()

    def tell_consumer_change(self, tell: Callable[[], None]) -> Callable[[], None]:
        """call ``tell`` each time a watch loses its consumer, and each time it has one again.

        The log may be what was lost: one that is gone never gives the watch a consumer again, and one that is back empty
        pushes nothing that would say so.

        :param tell: what to call; it must not block
        :ptype tell: Callable[[], None]
        :return: what ends it
        :rtype: Callable[[], None]
        """
        self._on_consumer_change = (*self._on_consumer_change, tell)

        def stop() -> None:
            self._on_consumer_change = tuple(each for each in self._on_consumer_change if each is not tell)

        return stop

    async def _until_declared(self, table_name: str) -> None:
        """return once the broker holds the change log, looking again every ``absent_log_poll`` while it is absent.

        The wait is :func:`~threetears.observe.resilience.retry_until_done` at a fixed pace: it never gives
        up, since only the first write declares the log, and it ends early only on cancellation or a close.

        :param table_name: the table whose watch waits
        :ptype table_name: str
        :return: nothing
        :rtype: None
        :raises GenerationUnavailableError: when the log cannot be read
        :raises KvError: when the connection closes while it waits
        """
        poll = self._absent_log_poll.total_seconds()
        looks = 0

        async def declared() -> bool:
            nonlocal looks
            if looks and self.closed:
                # the close the watch promises as KvError: a read through a closed client would
                # surface as GenerationUnavailableError, which a caller takes for a log it may retry
                raise KvError(f"the connection closed while {table_name!r} waited for the change log")
            looks += 1
            held = await self._state() is not None
            if not held and looks == 1:
                log.info(
                    "the epoch change log is not declared yet; the table is watched once its first write declares it",
                    extra={"extra_data": {"table": table_name, "poll_seconds": poll}},
                )
            return held

        # #1172: before this wait a watch on an undeclared log failed, backed off to a minute and
        # reported the table unwatched -- metallm's production API logged 968 failures in a row per access table
        # until a write declared the log. The pace is kept as #1172 tuned it: one look per absent_log_poll (1 s by
        # default, a follower's first restart delay), first_delay == max_delay so it is NEVER backed off (a backed-off
        # look would bound a lost broadcast's lateness by the ceiling, not the second); no attempt or time bound, since
        # only the first write declares the log. retry_until_done is the shared never-give-up loop, so the class
        # holds no sleep loop of its own (tests/enforcement no_bespoke_reuse); a close still ends it, as a KvError, as watch promises.
        await retry_until_done(declared, first_delay=poll, max_delay=poll)

    async def _watch_keys(self, table_name: str) -> AsyncGenerator[KvKeyUpdate]:
        """every key this reader reads of ``table_name``, watched together: each one's newest, then each later.

        :param table_name: the table
        :ptype table_name: str
        :return: the updates, as each key's watch delivers them
        :rtype: AsyncGenerator[KvKeyUpdate]
        """
        keys = self._keys(table_name)
        if len(keys) == 1:
            async with aclosing(
                self._log().watch(
                    keys[0],
                    on_open=partial(self._opened, table_name, keys[0]),
                    on_gone=partial(self._gone, table_name, keys[0]),
                )
            ) as updates:
                async for update in updates:
                    yield update
            return
        queue: asyncio.Queue[KvKeyUpdate] = asyncio.Queue()

        async def pump(key: str) -> None:
            async with aclosing(
                self._log().watch(
                    key, on_open=partial(self._opened, table_name, key), on_gone=partial(self._gone, table_name, key)
                )
            ) as updates:
                async for update in updates:
                    await queue.put(update)

        pumps = {asyncio.create_task(pump(key), name=f"epoch-watch-{key}") for key in keys}
        try:
            while True:
                getter = asyncio.ensure_future(queue.get())
                done, _ = await asyncio.wait({getter, *pumps}, return_when=asyncio.FIRST_COMPLETED)
                if getter in done:
                    yield getter.result()
                    continue
                getter.cancel()
                for task in done:
                    # a key's watch ended: its error is this watch's, raised here
                    task.result()
                    pumps.discard(task)
                if not pumps:
                    return
        finally:
            for task in pumps:
                task.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)


def _by_tenant(rows: Sequence[ChangedRow]) -> list[tuple[str | None, list[ChangedRow]]]:
    """``rows`` grouped by tenant, in the order each tenant first appears.

    :param rows: the rows
    :ptype rows: Sequence[ChangedRow]
    :return: ``(tenant, rows)`` per tenant
    :rtype: list[tuple[str | None, list[ChangedRow]]]
    """
    groups: dict[str | None, list[ChangedRow]] = {}
    for row in rows:
        groups.setdefault(row.tenant, []).append(row)
    return list(groups.items())


def _owed_whole(change: NotedChange) -> OwedKind | None:
    """the owed file's kind a restored whole-table change names: a reset's clear alone, a load's or a run's prefixes
    as a keys file of no keys; ``None`` for the plain whole table (notes naming no reach: no file describes it).

    :param change: the change
    :ptype change: NotedChange
    :return: the kind, or None
    :rtype: OwedKind | None
    """
    if change.prefixes:
        return OWED_KEYS
    return OWED_CLEARED if change.reason == RESET_REASON else None


def _owing(body: bytes, table: str) -> bytes:
    """a prebuilt keyed record's body (``NotedChange.bodies``), naming an owed ``keys`` file of its own: the two fields
    spliced in before its closing brace, a copy of the bytes and no decode (the body is one JSON object
    :func:`~threetears.core.collections.epoch_change.epoch_change_body` made naming neither field; the record is read by
    its fields' names, never their order). Never a restored record's: the restore's record names no relation, so no
    owner is asked of it (:mod:`~threetears.core.collections.table_restore`).

    :param body: the record's body
    :ptype body: bytes
    :param table: its table
    :ptype table: str
    :return: the body naming a fresh owed file
    :rtype: bytes
    :raises ValueError: when the body is no JSON object
    """
    if not body.endswith(b"}"):
        raise ValueError("a restored record's body is one JSON object")
    named = json.dumps(owed_delta_file_name(table)).encode()
    return body[:-1] + b',"owed_delta_file":' + named + b',"owed_kind":"' + OWED_KEYS.encode() + b'"}'


def _owner_reads_change(change: NotedChange) -> RestoredTable | None:
    """the relation an owner is asked about for ``change``: its declared relation when the change goes under a key the
    owner's own reader reads (:func:`~threetears.core.tenancy.owner_reads`), else ``None`` (no owner is asked).

    :param change: the change
    :ptype change: NotedChange
    :return: the relation to ask about, or None
    :rtype: RestoredTable | None
    """
    declared = change.declared
    if declared is None or not owner_reads(declared.schema, declared.tenancy, change.tenant):
        return None
    return declared


async def _ask_owners(
    changes: Sequence[NotedChange],
    owed: Callable[[RestoredTable], Awaitable[bool]] | None,
    answers: dict[RestoredTable, bool],
) -> None:
    """ask the owners' gate about each relation of ``changes`` not yet asked, once a relation: never a row or a record
    (the hub answers by one keyed read, its primary key). The answers are kept in ``answers`` for the whole restore.

    :param changes: the changes about to be recorded
    :ptype changes: Sequence[NotedChange]
    :param owed: whether a relation's owner declared it writes owed files; ``None`` asks nothing
    :ptype owed: Callable[[RestoredTable], Awaitable[bool]] | None
    :param answers: each relation already asked, with its answer; added to (function-local to the restore)
    :ptype answers: dict[RestoredTable, bool]
    :return: nothing
    :rtype: None
    """
    if owed is None:
        return
    for change in changes:
        relation = _owner_reads_change(change)
        if relation is not None and relation not in answers:
            answers[relation] = await owed(relation)


def _restored_records(
    changes: Sequence[NotedChange], database: str | None, owing: Mapping[RestoredTable, bool] | None = None
) -> list[tuple[str, bytes]]:
    """the records a restore of ``changes`` appends: per table its row runs within the record bound (or the bodies the
    keeper built before the append, its restored record), or the whole table.

    A whole-table record keeps the reach its notes named, as the writer's record named it: a load's key prefixes
    (one prefix also as the older ``partition``), or an operator's reset. Only notes naming no reach come back as the
    plain whole table. A change's prefixes (a run deleted's with each one's delete epoch, ``run_deleted_at``) are as
    many consecutive whole-table records as fit them within the record bound (:func:`changed_prefix_runs`), never one
    past it.

    For a table whose owner writes owed files (``owed``), each record names one of its own the owner writes by key
    (:mod:`~threetears.core.collections.epoch_change`, "owed files"): a reset the clear alone (``cleared``), a load's
    or a run's prefixes (each split run its own file beside its own delete dates) and each record of rows a ``keys``
    file. One file a record, since a restored record is a change of its own (no parts): its keys are the record's alone.
    The keys-unknown record the restore writes of what a table wrote since its floor (``restored``) names no relation,
    so it names no owed file: an opted-in owner's copies take the writer's full once after a log loss. The owner is asked by the change's relation
    (``NotedChange.declared``: its schema, table and tenancy), never its bare name, which two owners' schemas may both
    hold; a change naming no relation is asked of no owner and names no file. Only a change under a key the owner's
    reader reads names one (:func:`~threetears.core.tenancy.owner_reads`: ``s-<schema>`` for a schema table, ``_all``
    for any other): the owner writes the file from a record it finds, so one under another key (a column table's rows
    under a customer's) is never written, and names none, as before owed files.

    :param changes: what the notes say changed, per table
    :ptype changes: Sequence[NotedChange]
    :param database: the database whose notes they are, named on each record (the worker's bodies name it already)
    :ptype database: str | None
    :param owing: each relation's owner's answer, asked before (:func:`_ask_owners`, once a relation); ``None``, the
        default, names none
    :ptype owing: Mapping[RestoredTable, bool] | None
    :return: ``(key, body)`` per record
    :rtype: list[tuple[str, bytes]]
    """
    records: list[tuple[str, bytes]] = []
    for change in changes:
        # only a record under a key the owner's own reader reads (owner_reads): it writes the file from that record
        # alone, and a record under any other key is the one recorded before owed files (it names none)
        relation = _owner_reads_change(change)
        owes = owing is not None and relation is not None and owing.get(relation, False)
        if change.whole_table and change.prefixes:
            # its prefixes split into records each within the bound, in order (changed_prefix_runs): after a whole
            # load one record of a table's runs deleted was 392,639 bytes, past the bound, and no restore landed. Each
            # record names its own owed keys file beside its own run's delete dates: one file a record
            kind = _owed_whole(change) if owes else None
            bodies = [
                epoch_change_body(
                    change.table,
                    None,
                    partition=run.prefixes[0] if len(run.prefixes) == 1 else None,
                    prefixes=run.prefixes,
                    reason=change.reason,
                    database=database,
                    s_min=change.s_min,
                    owed_delta_file=None if kind is None else owed_delta_file_name(change.table),
                    owed_kind=kind,
                    run_deleted_at=run.deleted_at or None,
                )
                for run in changed_prefix_runs(change.table, change.prefixes, change.prefix_epochs)
            ]
        elif change.whole_table:
            # a reset owes the clear alone (cleared); the plain whole table owes nothing (no file describes it)
            kind = _owed_whole(change) if owes else None
            bodies = [
                epoch_change_body(
                    change.table,
                    None,
                    reason=change.reason,
                    database=database,
                    s_min=change.s_min,
                    owed_delta_file=None if kind is None else owed_delta_file_name(change.table),
                    owed_kind=kind,
                )
            ]
        elif change.rows:
            bodies = [
                epoch_change_body(
                    change.table,
                    run,
                    database=database,
                    s_min=change.s_min,
                    owed_delta_file=owed_delta_file_name(change.table) if owes else None,
                    owed_kind=OWED_KEYS if owes else None,
                )
                for run in changed_row_runs(change.table, change.rows)
            ]
        elif change.bodies:
            # built by the keeper before the append (a restore's one record a table, core.collections.table_restore),
            # each within the record bound: appended as they are, never decoded here. An owed file's two fields are
            # spliced into a keyed body only (_owing, a copy of the bytes; the bound keeps _RECORD_OVERHEAD_BYTES free
            # for them): the restore's restored record names no relation, so no owner is asked of it and it names no
            # owed file (EpochChange.restored: a copy takes the writer's full)
            bodies = [_owing(body, change.table) for body in change.bodies] if owes else list(change.bodies)
        else:
            continue
        records.extend((generation_kv_key(change.table, change.tenant), body) for body in bodies)
    return records


def _restored_bytes(records: Sequence[tuple[str, bytes]]) -> int:
    """the bytes ``records`` take in the log, by the restore's estimate.

    :param records: ``(key, body)`` per record
    :ptype records: Sequence[tuple[str, bytes]]
    :return: the estimate
    :rtype: int
    """
    return sum(len(key) + len(body) + _RESTORED_RECORD_OVERHEAD for key, body in records)


async def _each(changes: Sequence[NotedChange] | AsyncIterable[NotedChange]) -> AsyncIterator[NotedChange]:
    """the changes one at a time, whether held or streamed.

    :param changes: the changes
    :ptype changes: Sequence[NotedChange] | AsyncIterable[NotedChange]
    :return: each change
    :rtype: AsyncIterator[NotedChange]
    """
    if isinstance(changes, Sequence):
        for change in changes:
            yield change
        return
    async for change in changes:
        yield change


def _writer_prefix_runs(
    table_name: str, prefixes: Sequence[Mapping[str, str]], run_deleted_at: Sequence[int] | None
) -> list[PrefixRun] | None:
    """a writer's whole-table change's prefixes as the runs its records name, when they are too many for one record.

    Split by :func:`~threetears.core.collections.epoch_change.changed_prefix_runs`, the one rule the restore and
    lost-writes recovery split by. Only a change whose every field is the commit's alone, carried on each record as a
    split commit of rows carries them, is split here: one naming an unconfirmed file (a load's intent, or a stopped
    load's outcome), or copy prefixes, stays one record, which the bound refuses past it as before (H-9: readers judge
    an intent superseded by a later record naming its file, so the commit's own later part would read as one).

    :param table_name: the table
    :ptype table_name: str
    :param prefixes: the change's key prefixes, at least one
    :ptype prefixes: Sequence[Mapping[str, str]]
    :param run_deleted_at: each prefix's delete epoch, or None
    :ptype run_deleted_at: Sequence[int] | None
    :return: the runs, in order; None when they fit one record
    :rtype: list[PrefixRun] | None
    :raises GenerationUnavailableError: when one prefix alone is past the bound
    """
    runs = changed_prefix_runs(table_name, prefixes, run_deleted_at or ())
    return runs if len(runs) > 1 else None


class EpochGenerationSource(_ChangeLogReading):
    """advances collection write generations by appending each epoch's change to the change log.

    **A lost log has one owner.** In a deployment that runs the log keeper
    (:class:`~threetears.core.collections.log_keeper.LogKeeper`), the keeper puts a lost log back
    from the tables' own epochs in L3, so every process's source there is built with ``restored_from_l3=True``: it
    never declares a log. While the log is absent a write waits up to ``restore_wait`` for the keeper, then
    fails (its rows and their notes committed, its epoch not appended, logged and counted as any refused
    append); a read of the generation fails at once, so its caller asks L3. The keeper alone starts the log
    (:meth:`begin_restore` and :meth:`finish_restore`, or :meth:`start_log` when its ring has never seen one). Elsewhere a lost
    log is declared again under a new incarnation, and every follower is behind (``replaced``) until it
    restarts (:attr:`~threetears.epoch.table_follow.TableFollower.needs_restart`).
    """

    def __init__(
        self,
        nats_client: ChangeLogBinder,
        *,
        change_retention: EpochChangeRetention = _DEFAULT_EPOCH_CHANGE_RETENTION,
        restored_from_l3: bool = False,
        restore_wait: timedelta = _RESTORE_WAIT,
        database: str | None = None,
        owners_write_owed: Callable[[RestoredTable], Awaitable[bool]] | None = None,
        keeps_records: bool = False,
    ) -> None:
        """capture the client; no I/O.

        :param nats_client: connected client able to declare and write the change log
        :ptype nats_client: ChangeLogBinder
        :param change_retention: how the log is kept, declared on its first use
        :ptype change_retention: EpochChangeRetention
        :param restored_from_l3: a lost log is put back by the change-note keeper, so this source never
            declares one; set in every process of a deployment that runs the keeper
        :ptype restored_from_l3: bool
        :param restore_wait: how long a write waits for the keeper to put a lost log back
        :ptype restore_wait: timedelta
        :param database: the database this process writes, by its change-note ring's schema, named on every record
            it appends (module docstring); set in every writer of a log another database shares. ``None`` names none
        :ptype database: str | None
        :param owners_write_owed: whether a relation's owner declared it writes owed files, so a restore's records of
            it name them (:func:`_restored_records`). Asked with the relation as its restore declaration names it
            (:data:`~threetears.core.collections.table_restore.RestoredTable`: schema, table, tenancy), since owners
            keep their tables in schemas of their own and two may name a table alike; the source writes one
            database, so the gate is built for it. ``None``, the default, names none (today's records)
        :ptype owners_write_owed: Callable[[RestoredTable], Awaitable[bool]] | None
        :param keeps_records: the log's owner turns the log's kept records on (``allow_msg_ttl``, never off again) when
            it raises the bound (:meth:`raise_bound`). A change to the site that runs the log, so set only where that
            site's owner agreed it (the owner's ruling). Off, the default: the log is updated as before, and no
            record is kept
        :ptype keeps_records: bool
        :return: nothing
        :rtype: None
        """
        super().__init__(nats_client, database=database)
        self._owners_write_owed = owners_write_owed
        self._keeps_records = keeps_records
        self._change_retention = change_retention
        self._restored_from_l3 = restored_from_l3
        self._restore_wait = restore_wait
        self._declared: ChangeLogState | None = None
        # when this source last had the log labelled (:meth:`_label_log`)
        self._labelled_at: float | None = None
        # each key this source appended to: the log's incarnation and the sequence of the key's last record it appended
        # (plan 2 T7b, option B). The next record of the key names it and the log checks it, so an append reads nothing
        # while this holds. A persistent map replaced on each append (log32 of the keys a change), one entry a key
        # (tables x tenants), never shared mutable state. Third, that record's newest data record (itself unless it is
        # quiet-time cleanup's), which the key's next cleanup record names (epoch_body_naming_data)
        self._last_of: HashedMap[str, tuple[str, int, int]] = hashed_map()
        # one lock a key this source appended to: its appends to one key run one at a time, each naming the one before
        # from :attr:`_last_of`, so concurrent commits of one table in this process never refuse each other (only
        # another process's appends do). A persistent map gaining a lock the first time a key is appended to
        self._key_locks: HashedMap[str, asyncio.Lock] = hashed_map()

    async def start_log(self, *, anchor_s_min: int | None = None) -> str:
        """declare the log where the broker holds none, for the keeper when its ring has never seen one. Given
        ``anchor_s_min`` (the keeper always gives it) the log's anchor is its first record (:func:`_anchor_record`), and
        a live log still open only to its anchor is opened.

        :param anchor_s_min: the anchor's ``s_min``: X of the keeper's mark; ``None`` declares no anchor
        :ptype anchor_s_min: int | None
        :return: the log's incarnation
        :rtype: str
        :raises GenerationUnavailableError: when it can be neither declared nor read
        """
        return (await self._declare_now(anchor_s_min, anchored=anchor_s_min is not None)).incarnation

    async def _declare(self) -> ChangeLogState:
        """the log to append to: declared, or -- where the keeper owns a lost log -- waited for.

        :return: the log's state
        :rtype: ChangeLogState
        :raises GenerationUnavailableError: when it can be neither declared nor read, or was not put back
            within the wait
        """
        if not self._restored_from_l3:
            return await self._declare_now()
        deadline = time.monotonic() + self._restore_wait.total_seconds()
        while True:
            state = await self._state()
            # a restored log that holds only its anchor still refuses this write as absent: its declaration opens it
            # to every key right after the anchor, so the write waits for that as for the log itself
            if state is not None and state.open_to_writers:
                self._declared = state
                return state
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(_RESTORE_POLL_SECONDS)
        log.error(
            "the epoch change log is lost and was not put back from L3 within the wait; this write's epoch is not "
            "appended. Check that the change-note keeper is running",
            extra={"extra_data": {"waited_seconds": self._restore_wait.total_seconds()}},
        )
        raise GenerationUnavailableError("the epoch change log is lost and waits for its restore from L3")

    async def _declare_now(self, anchor_s_min: int | None = None, *, anchored: bool = False) -> ChangeLogState:
        """declare the log; a log the broker lost since is declared again, under a new incarnation.

        Only the keeper's declaration appends the anchor first: a writer that declares the log itself runs where no
        keeper restores it, so no follower is ever carried to the log's start.

        :param anchor_s_min: the anchor's ``s_min``
        :ptype anchor_s_min: int | None
        :param anchored: append the anchor first (the keeper's declaration)
        :ptype anchored: bool
        :return: the log's state
        :rtype: ChangeLogState
        :raises GenerationUnavailableError: when it can be neither declared nor read
        """
        retention = self._change_retention
        try:
            state = await self._log().declare(
                max_age=retention.max_age,
                max_bytes=retention.max_bytes,
                replicas=retention.replicas,
                anchor=_anchor_record(self._database, anchor_s_min) if anchored else None,
            )
        except KvError as exc:
            raise GenerationUnavailableError(f"the epoch change log could not be declared: {exc}") from exc
        if self._declared is not None and self._declared.incarnation != state.incarnation:
            log.warning(
                "the epoch change log was lost and declared again under a new incarnation, not put back from the "
                "change notes; every follower is behind (replaced) until it restarts. A deployment that runs the "
                "change-note keeper builds every source with restored_from_l3=True, so only the keeper declares it",
                extra={"extra_data": {"was": self._declared.incarnation, "now": state.incarnation}},
            )
        self._declared = state
        return state

    async def current(self, table_name: str) -> str:
        """the table's current generation, declaring the log when there is none and this source may.

        :param table_name: the collection's table
        :ptype table_name: str
        :return: the generation token, ``incarnation:sequence``
        :rtype: str
        :raises GenerationUnavailableError: when the generation cannot be read or the log declared, or the
            log is lost and the keeper owns putting it back
        """
        token = await self.read(table_name)
        if token is not None:
            return token
        if self._restored_from_l3:
            raise GenerationUnavailableError("the epoch change log is lost and waits for its restore from L3")
        state = await self._declare_now()
        return _token(state.incarnation, 0)

    @property
    def reads_data(self) -> bool:
        """whether :meth:`current_data` answers a table's newest data record: always, it reads the log itself
        (``threetears.core.collections.writer_drops.LogHead``: a consumer checks it as it starts).

        :return: ``True``
        :rtype: bool
        """
        return True

    async def current_data(self, table_name: str) -> str:
        """the table's newest data record (:meth:`read_data`), declaring the log when there is none and this source may:
        what a copy's data mark is judged against (``threetears.core.collections.writer_drops.LogHead.current_data``).

        :param table_name: the collection's table
        :ptype table_name: str
        :return: the generation token, ``incarnation:sequence``
        :rtype: str
        :raises GenerationUnavailableError: when the generation cannot be read or the log declared, or the log is
            lost and the keeper owns putting it back
        """
        token = await self.read_data(table_name)
        if token is not None:
            return token
        if self._restored_from_l3:
            raise GenerationUnavailableError("the epoch change log is lost and waits for its restore from L3")
        state = await self._declare_now()
        return _token(state.incarnation, 0)

    async def current_vouched(self, table_name: str) -> str:
        """the table's generation as a position the log vouches for (:meth:`read_vouched`), declaring the log when
        there is none and this source may: what a writer stamps a full it rebuilds or recovers at, its rows read after.

        :param table_name: the collection's table
        :ptype table_name: str
        :return: the generation token, ``incarnation:sequence``
        :rtype: str
        :raises GenerationUnavailableError: when the generation cannot be read or the log declared, or the log is
            lost and the keeper owns putting it back
        """
        token = await self.read_vouched(table_name)
        if token is not None:
            return token
        if self._restored_from_l3:
            raise GenerationUnavailableError("the epoch change log is lost and waits for its restore from L3")
        state = await self._declare_now()
        return _token(state.incarnation, state.last_seq)

    async def advance(self, table_name: str) -> str:
        """move the table's generation on for a write whose rows nobody named: its keys are unknown.

        :param table_name: the collection's table
        :ptype table_name: str
        :return: the generation token this advance wrote
        :rtype: str
        :raises GenerationUnavailableError: when the epoch could not be appended
        """
        return await self.advance_with_change(table_name, None, keys_unknown=True)

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        tenant: str | None = None,
        partition: Mapping[str, str] | None = None,
        noted_between: tuple[datetime, datetime] | None = None,
        prefixes: Sequence[Mapping[str, str]] | None = None,
        reason: str | None = None,
        delta_file: str | None = None,
        scopes: Sequence[str] | None = None,
        unconfirmed_delta_file: str | None = None,
        unconfirmed_writer: str | None = None,
        s_min: int | None = None,
        cleanup_floor: int | None = None,
        s_max: int | None = None,
        keys_delta_file: str | None = None,
        owed_delta_file: str | None = None,
        owed_kind: OwedKind | None = None,
        copy_prefixes: Sequence[Mapping[str, str]] | None = None,
        unconfirmed_outcome: Mapping[str, Any] | None = None,
        run_deleted_at: Sequence[int] | None = None,
        keep: bool = False,
    ) -> str:
        """append the epochs of one committed write: the rows it changed, the whole table, or keys unknown.

        The sequence the log gives the append is the epoch. Each record names its key's previous one and the log checks
        it (:meth:`_append_chained`), so appends to one key take turns: this process's one at a time, another
        process's refused and tried again at once, and concurrent writers to one table each get theirs. Rows too many for one record are appended as
        one record per run (:func:`~threetears.core.collections.epoch_change.changed_row_runs`), in
        order, and the write's epoch is the last: a follower that missed it applies each run by key.

        :param table_name: the table
        :ptype table_name: str
        :param rows: the rows the committed write changed; ``None`` when it changed the whole table
        :ptype rows: Sequence[ChangedRow] | None
        :param keys_unknown: the writer named no rows and did not change the whole table (a broker
            advancing for a commit that sent no ``changed_rows``); requires ``rows=None``
        :ptype keys_unknown: bool
        :param tenant: the tenant of the write, from a writer that knows it (a broker, the schema it ran the
            statement in): a whole-table or keys-unknown record's key, and that of any row naming none.
            ``None`` puts such a record on ``_all``, as a platform table's must be
        :ptype tenant: str | None
        :param partition: a whole-table change's partition, the columns a load's rows hold and their values
            (:attr:`~threetears.core.collections.epoch_change.EpochChange.partition`); requires ``rows=None``
        :ptype partition: Mapping[str, str] | None
        :param noted_between: a keys-unknown change's notes bracket
            (:attr:`~threetears.core.collections.epoch_change.EpochChange.noted_between`); requires ``keys_unknown``
        :ptype noted_between: tuple[datetime, datetime] | None
        :param prefixes: a whole-table change's key prefixes, a load's or a clear's
            (:attr:`~threetears.core.collections.epoch_change.EpochChange.prefixes`); requires ``rows=None``
        :ptype prefixes: Sequence[Mapping[str, str]] | None
        :param reason: a whole-table change's reason, ``"reset"`` only
            (:attr:`~threetears.core.collections.epoch_change.EpochChange.reason`); requires ``rows=None``
        :ptype reason: str | None
        :param delta_file: the write's delta file of the table
            (:attr:`~threetears.core.collections.epoch_change.EpochChange.delta_file`), named by every record the write
            appends, so a follower that reaches any of them has the whole commit
        :ptype delta_file: str | None
        :param scopes: a keys-unknown change's scopes, the states its commit touched
            (:attr:`~threetears.core.collections.epoch_change.EpochChange.scopes`); requires ``keys_unknown``
        :ptype scopes: Sequence[str] | None
        :param unconfirmed_delta_file: a whole-table change's file of a load request that failed after it may have
            committed some rows (:attr:`~threetears.core.collections.epoch_change.EpochChange.delta_file_unconfirmed`),
            stored under its own field so an older reader never applies it; requires ``rows=None`` and ``prefixes``
        :ptype unconfirmed_delta_file: str | None
        :param unconfirmed_writer: beside ``unconfirmed_delta_file`` on a load's intent record (written before its
            first commit), the loading writer's beat key
            (:attr:`~threetears.core.collections.epoch_change.EpochChange.unconfirmed_writer`)
        :ptype unconfirmed_writer: str | None
        :param s_min: the commit's lowest row epoch, named by every record the write appends
            (:attr:`~threetears.core.collections.epoch_change.EpochChange.s_min`)
        :ptype s_min: int | None
        :param cleanup_floor: for quiet-time cleanup's own delete, the floor it was worked out against, named by every
            record the write appends (:attr:`~threetears.core.collections.epoch_change.EpochChange.cleanup_floor`), so
            a change-log gate does not hear cleanup's own batches as a load
        :ptype cleanup_floor: int | None
        :param s_max: the commit's highest row epoch, named by every record the write appends beside ``s_min``
            (:attr:`~threetears.core.collections.epoch_change.EpochChange.s_max`): the bracket the durable list of
            delta files keeps, so a lost file is rebuilt by an epoch range once its record has left the log
        :ptype s_max: int | None
        :param keys_delta_file: a keys-only file naming the change's keys without their rows
            (:attr:`~threetears.core.collections.epoch_change.EpochChange.delta_file_keys_only`): lost-write recovery's
            or a log restore's, stored under its own field so an older reader never opens it; requires ``rows=None``
        :ptype keys_delta_file: str | None
        :param owed_delta_file: a file the table's owning writer owes
            (:attr:`~threetears.core.collections.epoch_change.EpochChange.delta_file_owed`), named by every record the
            write appends beside ``owed_kind``, stored under its own field so an older reader never waits on it. Its
            records go under one key, the owner's (:func:`~threetears.core.tenancy.owner_reads`), so rows of more than
            one tenant naming one are refused
        :ptype owed_delta_file: str | None
        :param owed_kind: what the owed file holds (``cleared`` or ``keys``)
        :ptype owed_kind: OwedKind | None
        :param copy_prefixes: a whole-table change's key prefixes dropped from the copy only
            (:attr:`~threetears.core.collections.epoch_change.EpochChange.copy_prefixes`), beside ``prefixes`` and
            ``delta_file``; requires ``rows=None``
        :ptype copy_prefixes: Sequence[Mapping[str, str]] | None
        :param unconfirmed_outcome: beside ``unconfirmed_delta_file`` on a stopped load's record, exactly what of the
            request landed (:attr:`~threetears.core.collections.epoch_change.EpochChange.unconfirmed_outcome`)
        :ptype unconfirmed_outcome: Mapping[str, Any] | None
        :param run_deleted_at: on a whole-table change of a run deleted, each prefix's delete epoch
            (:attr:`~threetears.core.collections.epoch_change.EpochChange.run_deleted_at`)
        :ptype run_deleted_at: Sequence[int] | None
        :param keep: the table has a durable list of delta files (its writer said so on the commit,
            ``COMMIT_LISTED_FIELD``): every record of the write is appended kept (``Nats-TTL: never``) and stays until the
            hub removes it once the list holds it and the log has aged past it (:meth:`remove_listed`; plan 2 T7b,
            the owner's ruling). Only where the log keeps records (``ChangeLogState.keeps_records``): on any other log the
            write is appended as before
        :ptype keep: bool
        :return: the generation token the advance wrote
        :rtype: str
        :raises GenerationUnavailableError: when the epoch could not be appended
        :raises ValueError: when ``keys_unknown`` is set with rows, or an owed file is named on rows of more than one
            tenant, before anything is appended
        """
        check_change_form(rows, keys_unknown=keys_unknown)
        if tenant is not None and rows:
            rows = [row if row.tenant is not None else row.model_copy(update={"tenant": tenant}) for row in rows]
        if owed_delta_file is not None and rows and len({row.tenant for row in rows}) > 1:
            # the owner writes an owed file from the records its own reader finds, all under its one key
            # (threetears.core.tenancy.owner_reads): split over two keys, part of it is under a key it never reads
            raise ValueError(
                f"an owed file of {table_name!r} is named under one key, its owner's; these rows are of "
                f"{len({row.tenant for row in rows})} tenants: advance each tenant's rows apart, naming it on the owner's"
            )
        # each tenant's rows under its own key; a rowless record under the write's tenant, else ``_all``
        named_file = (
            delta_file is not None
            or unconfirmed_delta_file is not None
            or keys_delta_file is not None
            or owed_delta_file is not None
        )
        bodies: list[tuple[str | None, bytes]]
        prefix_runs = (
            _writer_prefix_runs(table_name, prefixes, run_deleted_at)
            if rows is None and not keys_unknown and prefixes and unconfirmed_delta_file is None and not copy_prefixes
            else None
        )
        if table_name == LOG_ANCHOR_TABLE and rows is None:
            # the keeper's anchor: its shape is made in one place
            bodies = [(ALL_TENANTS, _anchor_record(self._database, s_min)[1])]
        elif prefix_runs is not None:
            # a whole-table change of more prefixes than one record holds (H-9: a delete_prefixes of a whole load's
            # 3,734 runs made one record of 392,189 bytes, past the bound): one record a run of them, in order, as the
            # restore and lost-writes recovery append them (changed_prefix_runs) and as a commit of too many rows is
            # (changed_row_runs). Each is a whole-table record naming only its run's prefixes (and their delete epochs),
            # so a follower drops exactly every prefix across them; every commit-wide field is on every record, its
            # file with its place among them, as for a split commit of rows; the write's epoch is the last
            bodies = [
                (
                    tenant,
                    epoch_change_body(
                        table_name,
                        None,
                        partition=partition or (run.prefixes[0] if len(run.prefixes) == 1 else None),
                        prefixes=run.prefixes,
                        database=self._database,
                        delta_file=delta_file,
                        s_min=s_min,
                        cleanup_floor=cleanup_floor,
                        part=(index, len(prefix_runs)) if named_file else None,
                        s_max=s_max,
                        keys_delta_file=keys_delta_file,
                        owed_delta_file=owed_delta_file,
                        owed_kind=owed_kind,
                        run_deleted_at=run.deleted_at or None,
                    ),
                )
                for index, run in enumerate(prefix_runs)
            ]
        elif rows is None or not rows:
            bodies = [
                (
                    tenant,
                    epoch_change_body(
                        table_name,
                        rows,
                        keys_unknown=keys_unknown,
                        partition=partition,
                        noted_between=noted_between,
                        prefixes=prefixes,
                        reason=reason,
                        database=self._database,
                        delta_file=delta_file,
                        scopes=scopes,
                        unconfirmed_delta_file=unconfirmed_delta_file,
                        unconfirmed_writer=unconfirmed_writer,
                        s_min=s_min,
                        cleanup_floor=cleanup_floor,
                        part=(0, 1) if named_file else None,
                        s_max=s_max,
                        keys_delta_file=keys_delta_file,
                        owed_delta_file=owed_delta_file,
                        owed_kind=owed_kind,
                        copy_prefixes=copy_prefixes,
                        unconfirmed_outcome=unconfirmed_outcome,
                        run_deleted_at=run_deleted_at,
                    ),
                )
            ]
        else:
            runs = [(tenant, run) for tenant, group in _by_tenant(rows) for run in changed_row_runs(table_name, group)]
            # every record naming the commit's file says its place among them (EpochChange.part): another commit's
            # record of the table may be appended between two of them, so the writer rebuilding the file knows it
            # holds the whole commit by its indexes, never by where the records sit
            bodies = [
                (
                    tenant,
                    epoch_change_body(
                        table_name,
                        run,
                        database=self._database,
                        delta_file=delta_file,
                        s_min=s_min,
                        cleanup_floor=cleanup_floor,
                        part=(index, len(runs)) if named_file else None,
                        s_max=s_max,
                        # an owed file of the listed keys is named by every record of them, as a delta file is
                        owed_delta_file=owed_delta_file,
                        owed_kind=owed_kind,
                    ),
                )
                for index, (tenant, run) in enumerate(runs)
            ]
        if any(owner is None for owner, _ in bodies):
            _note_untenanted(table_name)
        state = self._declared or await self._declare()
        # a reset voids every older record of its table (each follower already reloads on it), so it replaces them
        # on the log and frees their room; nothing else does: any other record may be a follower's only news of a row
        supersedes = reason == "reset" and rows is None and not keys_unknown
        cleanup = cleanup_floor is not None
        # each part of a commit that names a file says where the first went (EpochChange.part_from)
        chained = named_file and len(bodies) > 1
        seq, state = await self._append_commit(
            table_name, bodies, state, supersedes=supersedes, keep=keep, cleanup=cleanup, chained=chained
        )
        # the log this source last declared may have been put back since by another process (the keeper's
        # restore, under a new incarnation): the append landed in whichever log is there now, so its token
        # names that log's incarnation, read after the append
        after = await self._state()
        if after is None:
            # lost between the append and this read. One back empty under its old settings took the append, and keeps
            # it as it is begun again; one that is gone took it with it, so it is appended again either way
            state = await self._declare()
            seq, state = await self._append_commit(
                table_name, bodies, state, supersedes=supersedes, keep=keep, cleanup=cleanup, chained=chained
            )
            after = await self._state()
        if after is None:
            raise GenerationUnavailableError(f"the epoch change log vanished as {table_name!r} advanced")
        if after.incarnation != state.incarnation:
            log.info(
                "the epoch change log is under a new incarnation since this source last read it",
                extra={"extra_data": {"was": state.incarnation, "now": after.incarnation}},
            )
        self._declared = after
        if not after.tells_its_loss and not self._restored_from_l3:
            await self._label_log()
        return _token(after.incarnation, seq)

    async def _append_commit(
        self,
        table_name: str,
        bodies: Sequence[tuple[str | None, bytes]],
        state: ChangeLogState,
        *,
        supersedes: bool,
        keep: bool,
        cleanup: bool,
        chained: bool,
    ) -> tuple[int, ChangeLogState]:
        """append every record of one write in order, declaring the log again where it went meanwhile.

        :param table_name: the table
        :ptype table_name: str
        :param bodies: each record's tenant and stored change
        :ptype bodies: Sequence[tuple[str | None, bytes]]
        :param state: the log as last seen
        :ptype state: ChangeLogState
        :param supersedes: whether each replaces its key's older records (a reset)
        :ptype supersedes: bool
        :param keep: whether each is kept until it is listed, where the log keeps records
        :ptype keep: bool
        :param cleanup: whether the write is quiet-time cleanup's own delete
        :ptype cleanup: bool
        :param chained: whether each later record names where the first one went
        :ptype chained: bool
        :return: the last record's sequence, and the log as last declared
        :rtype: tuple[int, ChangeLogState]
        :raises GenerationUnavailableError: when a record could not be appended
        """
        # kept only where the log takes it: a stream without allow_msg_ttl refuses the header (10166), and the log a write
        # last saw says so (allow_msg_ttl is never turned off, so a log that kept records still does)
        kept = keep and state.keeps_records
        seq = 0
        first: int | None = None
        for owner, stored in bodies:
            # a later part names where its commit's first record went (EpochChange.part_from): a reader finds the
            # commit's earlier records between the two by key
            body = stored if first is None else epoch_body_from(stored, first)
            try:
                seq = await self._append(table_name, body, owner, supersedes=supersedes, keep=kept, cleanup=cleanup)
            except KvBucketNotFoundError:
                state = await self._declare()
                kept = keep and state.keeps_records
                try:
                    seq = await self._append(table_name, body, owner, supersedes=supersedes, keep=kept, cleanup=cleanup)
                except KvBucketNotFoundError as exc:
                    raise GenerationUnavailableError(
                        f"the epoch change log vanished as {table_name!r} advanced"
                    ) from exc
            if first is None and chained:
                first = seq
        return seq, state

    async def _label_log(self) -> None:
        """have the log labelled with its first record, now that it holds one; tried at most once in
        :data:`_LABEL_EVERY_SECONDS`, since a server that refuses it answers nothing and costs the call's deadline.

        :return: nothing
        :rtype: None
        """
        if self._labelled_at is not None and time.monotonic() - self._labelled_at < _LABEL_EVERY_SECONDS:
            return
        self._labelled_at = time.monotonic()
        try:
            await self._declare_now()
        except GenerationUnavailableError as exc:
            # the write's epoch is appended; only the label waits
            contain(exc, log=log, what="the change log could not be labelled with its first record; tried again later")

    async def advance_continuing(self, table_name: str, rows: Sequence[ChangedRow]) -> str:
        """append one epoch that IS a write's commit, never declaring a log: an L2-first collection's commit.

        A log the broker lost is not started again here: an epoch started in a new log is one no pod
        could follow from its mark, and the change-note keeper puts the lost one back.

        :param table_name: the table
        :ptype table_name: str
        :param rows: the rows the write changed, with their values
        :ptype rows: Sequence[ChangedRow]
        :return: the generation token the append wrote
        :rtype: str
        :raises L2LostError: when the log is absent
        :raises GenerationUnavailableError: when the append failed otherwise
        """
        groups = _by_tenant(rows)
        if len(groups) > 1:
            raise ValueError(f"an L2-first commit of {table_name!r} is one record, so it names one tenant's rows")
        tenant = groups[0][0] if groups else None
        state = await self._state()
        if state is None:
            raise L2LostError(f"the epoch change log is absent; {table_name!r}'s write does not commit")
        try:
            seq = await self._append(
                table_name, epoch_change_body(table_name, list(rows), database=self._database), tenant
            )
        except KvBucketNotFoundError as exc:
            raise L2LostError(f"the epoch change log went; {table_name!r}'s write does not commit") from exc
        return _token(state.incarnation, seq)

    async def _append(
        self,
        table_name: str,
        body: bytes,
        tenant: str | None,
        *,
        supersedes: bool = False,
        keep: bool = False,
        cleanup: bool = False,
    ) -> int:
        """append one epoch's body under the table's key for ``tenant``, and say its sequence.

        An ordinary append is refused, as a full log refuses it, once the log holds more than its bound less the
        reset reserve (:data:`_RESET_RESERVE_BYTES`). A superseding one (a reset) may use the reserve, and replaces
        its key's older records; a log that does not permit that yet takes it as a plain append.

        :param table_name: the table
        :ptype table_name: str
        :param body: the stored change
        :ptype body: bytes
        :param tenant: the tenant token; ``None`` for ``_all``
        :ptype tenant: str | None
        :param supersedes: whether the record replaces its key's older records (a reset)
        :ptype supersedes: bool
        :param keep: whether the record never expires by age (a listed table's, on a log that keeps records)
        :ptype keep: bool
        :param cleanup: the record is quiet-time cleanup's own delete: it names its key's newest data record
            (:func:`~threetears.core.collections.epoch_change.epoch_body_naming_data`)
        :ptype cleanup: bool
        :return: the sequence
        :rtype: int
        :raises KvBucketNotFoundError: when the log is absent
        :raises ChangeRecordTooLargeError: when the log refused it for its size; counted, nothing appended
        :raises GenerationUnavailableError: when the log refused it otherwise or could not be reached
        """
        key = generation_kv_key(table_name, tenant)
        msg_id = str(uuid7())
        change_log = self._log()
        try:
            if not supersedes:
                await self._refuse_inside_reserve()
            else:
                try:
                    return await self._append_chained(
                        change_log, key, body, msg_id, supersedes=True, keep=keep, cleanup=cleanup
                    )
                except KvRollupRefusedError as exc:
                    # a log whose owner has not permitted rollups yet (mid-deploy) takes the reset plainly, as before;
                    # it then frees nothing. Counted and logged as an L2 refusal, so a log left without rollups shows
                    degrade_l2(
                        exc,
                        table=table_name,
                        op="rollup",
                        what="the epoch change log does not permit rollups yet, so a reset is appended plainly and "
                        "frees none of its table's older records",
                    )
            return await self._append_chained(change_log, key, body, msg_id, keep=keep, cleanup=cleanup)
        except KvBucketNotFoundError:
            raise
        except KvError as exc:
            _changes_refused().labels(table=table_name).inc()
            full = isinstance(exc, KvFullError)
            too_large = isinstance(exc, KvValueTooLargeError)
            log.error(
                "an epoch was not appended after a committed write; a follower that missed its broadcasts cannot "
                "apply it"
                + (": the change log is FULL" if full else "")
                + (": the record is TOO LARGE" if too_large else ""),
                extra={"extra_data": {"table": table_name, "error": str(exc), "full": full, "too_large": too_large}},
            )
            if isinstance(exc, KvValueTooLargeError):
                # the log's own size refusal: a record carrying its rows' values (an L2-first commit) is stored whole,
                # never held to the 256 KiB record bound, so only the log's limit (the broker's max_payload) refuses
                # it. Typed and counted as the bound's refusals are; the same record is refused every time, so it is
                # never retried, cut short or turned into a whole-table change
                limit = exc.limit
                raise record_too_large(
                    f"the epoch record of {table_name!r} is {len(body)} bytes, refused by the change log for its size "
                    f"(its limit {limit if limit is not None else 'unknown'} bytes): {exc}",
                    table_name,
                    len(body),
                    limit,
                ) from exc
            raise GenerationUnavailableError(f"the epoch of {table_name!r} could not be appended: {exc}") from exc

    async def _append_chained(
        self,
        change_log: ChangeLogLike,
        key: str,
        body: bytes,
        msg_id: str,
        *,
        supersedes: bool = False,
        keep: bool = False,
        incarnation: str | None = None,
        cleanup: bool = False,
    ) -> int:
        """append ``body`` under ``key`` naming the key's previous record, checked by the log (plan 2 T7b, option B).

        The record names the sequence of the key's last record (:func:`~threetears.core.collections.epoch_change.
        epoch_body_naming_prev`) and the append carries the same as ``Nats-Expected-Last-Subject-Sequence``, so it lands
        only where that is still the key's last record: a reader then notices any record of the key that went missing
        after (aged out, removed, or never heard), whoever wrote it, by a link that does not meet.

        The writer knows the key's last record without reading: :attr:`_last_of` holds the one it appended last. On a
        miss (a key it never appended to, a new incarnation, a start) or a refused append (another writer appended to
        the key first, or the record it named left the log) it reads the key's last record by key, once
        (:meth:`_key_last`), and appends again. Never a scan. Its appends to one key run one at a time (a lock a key), so
        only another process's append refuses one; each such refusal is that process's record landing, so the tries go
        on while the key's last record moves, and stop after :data:`_CHAIN_STALLS` refusals in a row where it did not.

        :param change_log: the log
        :ptype change_log: ChangeLogLike
        :param key: the key
        :ptype key: str
        :param body: the stored change, naming no previous record yet
        :ptype body: bytes
        :param msg_id: the append's identity, the same on every try: a try whose answer was lost records once
        :ptype msg_id: str
        :param supersedes: a reset's rollup
        :ptype supersedes: bool
        :param keep: a kept record
        :ptype keep: bool
        :param incarnation: the log appended to, as last read; ``None``: the one this source last read
        :ptype incarnation: str | None
        :param cleanup: the record is quiet-time cleanup's own delete: it also names its key's newest data record, the
            previous record's own (:func:`~threetears.core.collections.epoch_change.epoch_body_naming_data`), known
            beside it in :attr:`_last_of` or read with it by key (:meth:`_key_last`); no read is added
        :ptype cleanup: bool
        :return: the sequence
        :rtype: int
        :raises KvError: when the log refused it, or refused it again with the key's last record unmoved
        """
        if incarnation is None and self._declared is not None:
            incarnation = self._declared.incarnation
        lock = self._key_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._key_locks = self._key_locks.set(key, lock)
        async with lock:
            return await self._append_chained_held(
                change_log,
                key,
                body,
                msg_id,
                supersedes=supersedes,
                keep=keep,
                incarnation=incarnation,
                cleanup=cleanup,
            )

    async def _append_chained_held(
        self,
        change_log: ChangeLogLike,
        key: str,
        body: bytes,
        msg_id: str,
        *,
        supersedes: bool,
        keep: bool,
        incarnation: str | None,
        cleanup: bool,
    ) -> int:
        """:meth:`_append_chained` under the key's lock.

        :param change_log: the log
        :ptype change_log: ChangeLogLike
        :param key: the key
        :ptype key: str
        :param body: the stored change, naming no previous record yet
        :ptype body: bytes
        :param msg_id: the append's identity
        :ptype msg_id: str
        :param supersedes: a reset's rollup
        :ptype supersedes: bool
        :param keep: a kept record
        :ptype keep: bool
        :param incarnation: the log appended to
        :ptype incarnation: str | None
        :param cleanup: as :meth:`_append_chained`
        :ptype cleanup: bool
        :return: the sequence
        :rtype: int
        :raises KvError: when the log refused it, or refused it again with the key's last record unmoved
        """
        known = self._last_of.get(key)
        prev = known[1] if known is not None and known[0] == incarnation else None
        # the newest data record at or before ``prev`` (epoch_body_naming_data), known with it
        data = known[2] if known is not None and prev is not None else 0
        expected = prev
        # the last record a refused try named, and how many refusals in a row found the key's last record unmoved
        refused: int | None = None
        stalls = 0
        while True:
            if expected is None or prev is None:
                expected, named, named_data = await self._key_last(change_log, key)
                # never below what this source appended last: that record may have left the log since (aged out, or
                # removed once listed), and a reader must still be able to say it is missing
                if prev is None or named > prev:
                    prev, data = named, named_data
                stalls = stalls + 1 if refused is not None and expected == refused else 0
                if stalls >= _CHAIN_STALLS:
                    raise KvError(
                        f"the epoch change log refused {_CHAIN_STALLS} appends in a row under {key!r} naming its last "
                        f"record {expected}, which did not move"
                    )
            try:
                seq = await change_log.append(
                    key,
                    epoch_body_naming_prev(epoch_body_naming_data(body, data) if cleanup else body, prev),
                    msg_id=msg_id,
                    supersedes=supersedes,
                    keep=keep,
                    expected_last=expected,
                )
            except ChangeLogKeyMovedError:
                # NOSILENT: counted; the key's last record is read again by key and the append tried again
                _key_moved().inc()
                refused, expected = expected, None
                continue
            if incarnation is not None:
                held = self._last_of.get(key)
                if held is None or held[0] != incarnation or held[1] < seq:
                    # a cleanup record's newest data is the one it named; any other record's is itself
                    self._last_of = self._last_of.set(key, (incarnation, seq, data if cleanup else seq))
            return seq

    async def _key_last(self, change_log: ChangeLogLike, key: str) -> tuple[int, int, int]:
        """what an append to ``key`` names, read by key: the key's last record the log must hold for the append to land,
        the previous record the new one names, and the newest record that is not quiet-time cleanup's at or before it,
        which a cleanup record names (:func:`~threetears.core.collections.epoch_change.epoch_body_naming_data`).

        Exact (the two the same) where the log's own order says nothing of the key can have left it after its last
        record held: that record is not kept (records age out oldest first, a removal takes only a key's older records,
        a reset's rollup only older ones), or it is kept and the log's oldest record that is not kept is the very next
        sequence. Otherwise the key's records after it, if any, left the log at or below where it has aged out, so the
        record names that point (the log's oldest unkept record less one): a reader whose mark is at or past it loses
        nothing, and one behind it is told a gap, never walked past one. Where the log holds no unkept record from
        there on (every one aged out, or the hub removed the rest), the point is the newest sequence the log no longer
        holds (``ChangeLogLike.newest_gone``), never the log's head (the owner's ruling 2026-12-11 19:58Z).

        Reads, by key: the key's last record (one direct get on its subject). Then only where the log does not hold
        the key's last record as an unkept one: the log's state (one ``STREAM.INFO``), and on a log that keeps records
        its oldest unkept record (reads by sequence, one per kept record passed, plus one); where it holds none, the
        read back from the head (``newest_gone``: one read by sequence per kept record appended since the last
        record that left, plus one).

        :param change_log: the log
        :ptype change_log: ChangeLogLike
        :param key: the key
        :ptype key: str
        :return: ``(expected last, named previous, newest data)``; ``0`` expected where the log holds none of the key.
            The newest data is the named record's own (:func:`~threetears.core.collections.epoch_change.
            entry_newest_data`) where the named record is the key's last held, else the named point itself: a record
            of the key after the one held may have left the log, so nothing older can be vouched for. Stored on the
            record, so every reader of it reads the same
        :rtype: tuple[int, int, int]
        :raises KvError: when the log cannot be read
        """
        entry = await change_log.last(key)
        if entry is not None and not entry.kept:
            return entry.seq, entry.seq, entry_newest_data(entry.seq, entry.value)
        held = entry.seq if entry is not None else 0
        # the newest data record when the record named is the key's last held: its own (no read beyond the one above)
        exact = entry_newest_data(entry.seq, entry.value) if entry is not None else 0
        state = await change_log.state()
        if state is None:
            # not left to the append: one back empty under its old settings would take it, as the lost log's
            raise KvBucketNotFoundError(f"change log {EPOCH_CHANGES_BUCKET} is lost", bucket=EPOCH_CHANGES_BUCKET)
        start = held + 1 if entry is not None else state.first_seq
        gone: int | None = None
        try:
            oldest, _ = await change_log.oldest_unkept(start) if state.keeps_records else (state.first_seq, 0)
            if oldest is None:
                # WHY (the owner's ruling 2026-12-11 19:58Z): with no unkept record held, "the oldest unkept record
                # less one" has nothing to stand on, and the head named before is past records appended a moment ago
                # (another table's, kept): a burst of 40 tables after the log aged out every unkept record, or after the
                # hub removed a table's listed records, named each previous table's record, and every list behind them
                # wrote a gap, so every reader reloaded whole (plan 2 T7b, the catch-up test). No marker record and no
                # clock: what left the log is read from the log. Key of the read: the log's sequence, from its head
                # down. Bound: every record held between the answer and the head is kept, so the reads are the kept
                # records appended since the last record that left, plus one: a burst's commits, never the log's length
                gone, _ = await change_log.newest_gone(start, state.last_seq)
        except KvReadRefusedError as exc:
            # a writer granted no read by sequence names the log's head, past anything that left it: a reader behind
            # it is told a gap, never walked past one. Counted and logged, so a writer left without the grant shows
            degrade_l2(
                exc,
                table=key,
                op="chain",
                what="the writer may not read the change log by sequence, so a record after a kept one names the "
                "log's head as its previous record",
            )
            return held, state.last_seq, state.last_seq
        if entry is not None and oldest == start:
            return held, held, exact
        if entry is None and not state.keeps_records:
            return 0, max(state.first_seq - 1, 0), max(state.first_seq - 1, 0)
        # no unkept record held from ``start`` on: the newest sequence the log no longer holds, or, where it holds every
        # one from ``start`` to its head, the one before ``start`` (the key's last record held, or the log's front)
        named = oldest - 1 if oldest is not None else gone if gone is not None else max(start - 1, 0)
        return held, named, exact if entry is not None and named == held else named

    async def _refuse_inside_reserve(self) -> None:
        """refuse an ordinary append, as a full log does, while the log holds more than its bound less the reserve.

        Judged on the state this source last read (after its last append), so it adds no read while there is room.
        Inside the reserve the state is read again before refusing: room freed since (by age, or a reset) lets the
        append through.

        :return: None
        :rtype: None
        :raises KvFullError: when the log is inside the reserve
        """
        seen = self._declared
        if seen is None or not seen.max_bytes or seen.bytes <= seen.max_bytes - _reset_reserve(seen.max_bytes):
            return
        fresh = await self._state()
        if fresh is not None:
            self._declared = fresh
            seen = fresh
        if seen.max_bytes and seen.bytes > seen.max_bytes - _reset_reserve(seen.max_bytes):
            raise KvFullError(
                f"change log {EPOCH_CHANGES_BUCKET} refused an append: maximum bytes exceeded less the "
                f"{_reset_reserve(seen.max_bytes)} bytes kept for resets ({seen.bytes} of {seen.max_bytes} held)",
                bucket=EPOCH_CHANGES_BUCKET,
            )

    async def begin_restore(self, lost: str, *, anchor_s_min: int | None = None) -> str | None:
        """declare the log a restore of ``lost`` fills, before the notes are read, where the broker holds none.

        Declared at once so a write waiting for the log (``restored_from_l3``, up to ``restore_wait``) appends
        to it rather than timing out while the notes are read. The log is marked as being restored from
        ``lost`` and continues nothing yet: a follower of ``lost`` stays behind (``replaced``) until
        :meth:`finish_restore` labels it, and then walks every record from the log's start, the writes that
        landed meanwhile included.

        The log's anchor is its first record, before any write waiting for it or any restored record
        (:func:`_anchor_record`). Where a log is already there it is declared anyway, as nothing: a declare of a live
        log changes nothing but to open one still open only to its anchor (a declare whose opening failed).

        :param lost: the lost log's incarnation
        :ptype lost: str
        :param anchor_s_min: the anchor's ``s_min``: X of the lost log's oldest mark
        :ptype anchor_s_min: int | None
        :return: the new log's incarnation; ``None`` when a log was already there
        :rtype: str | None
        :raises GenerationUnavailableError: when the log cannot be created or read
        """
        retention = self._change_retention
        restored = str(uuid7())
        try:
            state = await self._log().declare(
                max_age=retention.max_age,
                max_bytes=retention.max_bytes,
                replicas=retention.replicas,
                incarnation=restored,
                restoring=lost,
                anchor=_anchor_record(self._database, anchor_s_min),
            )
        except KvError as exc:
            raise GenerationUnavailableError(
                f"the epoch change log could not be declared for its restore: {exc}"
            ) from exc
        if state.incarnation != restored:
            return None
        self._declared = state
        return restored

    async def finish_restore(
        self,
        changes: Sequence[NotedChange] | AsyncIterable[NotedChange],
        *,
        incarnation: str,
        lost: str,
        covered_from: int | None,
    ) -> int:
        """append one record per change into the log :meth:`begin_restore` declared, then label it restored.

        Each change is appended as the record a write would append: its distinct rows, split into runs
        within the record bound, or the whole table. ``changes`` may be streamed (the keeper reads the notes
        a page at a time), so memory stays bounded by one change. Only after the last append is the log
        labelled as continuing ``lost`` from ``covered_from``, so a follower never carries its mark over to a
        partial restore. Safe to run again after an interrupted run: every append carries a fresh id (the
        broker would drop a repeated one inside its dedup window), and a record appended twice is evicted
        twice.

        The restore may fill at most :data:`RESTORE_BUDGET_RATIO` of ``max_bytes`` with its own records (what the
        log already holds is the log's own bound to refuse). A sequence is sized first and nothing is appended when it would pass; a stream is counted as
        it goes, and the restore stops, unlabelled, before the append that would pass it (the keeper's next
        pass sizes again, from the log as it then is).

        :param changes: what the notes say changed, per table (:mod:`threetears.core.collections.change_notes`)
        :ptype changes: Sequence[NotedChange] | AsyncIterable[NotedChange]
        :param incarnation: the log :meth:`begin_restore` declared
        :ptype incarnation: str
        :param lost: the lost log's incarnation
        :ptype lost: str
        :param covered_from: the lost log's sequence from which the notes cover every epoch; ``None`` when
            they vouch for none of it, so every follower of the lost log is behind
        :ptype covered_from: int | None
        :return: the records appended
        :rtype: int
        :raises RestoreTooLargeError: when the restore would pass its budget; the log is left unlabelled
        :raises GenerationUnavailableError: when the log is not the one being restored, or cannot be written
        """
        state = await self._state()
        if state is None or state.incarnation != incarnation or state.restoring != lost:
            raise GenerationUnavailableError(
                f"the epoch change log is not the restore of {lost!r} under {incarnation!r}: {state}"
            )
        appended = await self._append_restored(changes, state, incarnation=incarnation, lost=lost)
        try:
            labelled = await self._log().label_restored(continues=(lost, covered_from))
        except KvError as exc:
            raise GenerationUnavailableError(f"the epoch change log could not be restored: {exc}") from exc
        self._declared = labelled
        return appended

    async def put_back(
        self,
        changes: Sequence[NotedChange] | AsyncIterable[NotedChange],
        *,
        incarnation: str,
        lost: str,
    ) -> int:
        """append one record per change into the log restored from ``lost``, and label nothing: a second ring's part.

        One change log is shared by every database whose writers advance through it, and each database notes its
        own writes in its own ring; the log's owner (the hub's keeper) puts a lost log back from its ring alone and
        labels it (:meth:`begin_restore`, :meth:`finish_restore`). A ring in another database (identity-core's) puts
        its own notes back with this, into the same log, while it is being restored or once it is labelled: the
        label stays the owner's, so the log's lifecycle keeps one owner. A record appended after the label reaches a
        follower that carried its mark over as any write's record does: it walks every record of the new log.

        The same budget as :meth:`finish_restore`: at most :data:`RESTORE_BUDGET_RATIO` of ``max_bytes`` with its own
        records. Run again after an
        interruption, it appends afresh; a record appended twice is evicted twice.

        :param changes: what the ring's notes say changed, per table
        :ptype changes: Sequence[NotedChange] | AsyncIterable[NotedChange]
        :param incarnation: the restored log
        :ptype incarnation: str
        :param lost: the lost log's incarnation, the one the ring's notes cover
        :ptype lost: str
        :return: the records appended
        :rtype: int
        :raises RestoreTooLargeError: when the changes would pass the budget; a sequence appends nothing, a stream
            stops before the append that would pass it
        :raises GenerationUnavailableError: when the log is not ``lost``'s restore, or cannot be written
        """
        state = await self._state()
        if state is None or state.incarnation != incarnation or lost not in (state.restoring, state.continues):
            raise GenerationUnavailableError(
                f"the epoch change log is not the restore of {lost!r} under {incarnation!r}: {state}"
            )
        return await self._append_restored(changes, state, incarnation=incarnation, lost=lost)

    async def _append_restored(
        self,
        changes: Sequence[NotedChange] | AsyncIterable[NotedChange],
        state: ChangeLogState,
        *,
        incarnation: str,
        lost: str,
    ) -> int:
        """append one record per change into the restored log ``state`` names, within the restore's budget.

        :param changes: what the notes say changed, per table
        :ptype changes: Sequence[NotedChange] | AsyncIterable[NotedChange]
        :param state: the log as read before the first append
        :ptype state: ChangeLogState
        :param incarnation: the restored log
        :ptype incarnation: str
        :param lost: the lost log's incarnation
        :ptype lost: str
        :return: the records appended
        :rtype: int
        :raises RestoreTooLargeError: when the changes would pass the budget
        :raises GenerationUnavailableError: when the log cannot be written
        """
        # the restore's own bytes, never what the log holds already: one small record a table changed, so refusing it
        # because writes landed meanwhile would only put every follower behind; a log truly full refuses the append
        budget = None if not state.max_bytes else state.max_bytes * RESTORE_BUDGET_RATIO
        # each relation's owner is asked once for the whole restore, before its records are built
        owing: dict[RestoredTable, bool] = {}
        if isinstance(changes, Sequence):
            await _ask_owners(changes, self._owners_write_owed, owing)
            needed = _restored_bytes(_restored_records(changes, self._database, owing))
            if budget is not None and needed > budget:
                raise RestoreTooLargeError(
                    f"the restore of {lost!r} needs {needed} bytes and the log holds {state.bytes} of "
                    f"{state.max_bytes}; it may fill at most {RESTORE_BUDGET_RATIO:.0%}"
                )
        attempt = uuid7().hex
        appended = 0
        used = 0
        try:
            async for change in _each(changes):
                await _ask_owners([change], self._owners_write_owed, owing)
                for key, body in _restored_records([change], self._database, owing):
                    used += _restored_bytes([(key, body)])
                    if budget is not None and used > budget:
                        raise RestoreTooLargeError(
                            f"the restore of {lost!r} passed its budget of {int(budget)} bytes after {appended} "
                            "records; left unlabelled"
                        )
                    # chained as every append is (plan 2 T7b): the restore is the restored log's first writer, so
                    # each key's first record names none, and each next one the restore's own last of the key
                    await self._append_chained(
                        self._log(), key, body, f"restore-{incarnation}-{attempt}-{appended}", incarnation=incarnation
                    )
                    appended += 1
        except KvError as exc:
            raise GenerationUnavailableError(f"the epoch change log could not be restored: {exc}") from exc
        return appended

    async def epoch_at(self, seq: int) -> EpochChange | None:
        """the record the log holds at ``seq`` under its current incarnation, of whichever table.

        :param seq: the sequence
        :ptype seq: int
        :return: the record; ``None`` when the log is absent or no longer holds it
        :rtype: EpochChange | None
        :raises GenerationUnavailableError: when the log cannot be read, or the record is malformed
        """
        state = await self._state()
        if state is None:
            return None
        try:
            entry = await self._log().at(seq)
        except KvBucketNotFoundError:
            # NOSILENT: the log went between the two reads; the scrub reads it again next pass
            return None
        except KvError as exc:
            raise GenerationUnavailableError(f"the epoch at {seq} could not be read: {exc}") from exc
        if entry is None:
            return None
        return read_logged_epoch_change(entry.value, _token(state.incarnation, seq))

    async def oldest_held(self, seq: int) -> EpochChange | None:
        """the first record the log holds at or after ``seq`` under its current incarnation, of whichever table: the
        oldest record of a window whose state named ``seq`` as its first, even where that one aged out since.

        One message get from ``seq`` on (``NatsChangeLog.first_held``), not a read of ``seq`` alone: the log's front
        ages out at about 1.5 records a second, and a fixed-sequence read after a state read missed it on 3 of 6
        cleanup passes on cobalt dev (the owner's ruling 2026-12-15: the floor comes from whichever record is oldest
        when read). The record's token names the sequence the log answered, never ``seq``.

        :param seq: the sequence to look from (the state's ``first_seq``)
        :ptype seq: int
        :return: the record; ``None`` when the log is absent or holds none from ``seq`` on
        :rtype: EpochChange | None
        :raises GenerationUnavailableError: when the log cannot be read, or the record is malformed
        """
        state = await self._state()
        if state is None:
            return None
        try:
            entry = await self._log().first_held(seq)
        except KvBucketNotFoundError:
            # NOSILENT: the log went between the two reads; the caller's bound is then unknown and nothing is removed
            return None
        except KvError as exc:
            raise GenerationUnavailableError(f"the oldest epoch from {seq} could not be read: {exc}") from exc
        if entry is None:
            return None
        return read_logged_epoch_change(entry.value, _token(state.incarnation, entry.seq))

    async def raise_bound(self, *, rollups: bool) -> None:
        """raise a live log's bound to the one this source declares, and with ``rollups`` permit superseding appends.

        Why here: a log declared before its bound was raised keeps the bound it was created with (``declare`` keeps a
        live log as it is), and only an in-place update of the stream moves it. That update needs the bound this
        source was built with, which only the source holds, so the log's owner (the keeper) asks the source. The log
        raises the bound and never lowers it, and turns rollups on and never off
        (:meth:`threetears.nats.NatsChangeLog.raise_bound`). What changed is logged at INFO.

        :param rollups: whether to permit superseding appends on the log
        :ptype rollups: bool
        :return: None
        :rtype: None
        :raises GenerationUnavailableError: when the log is absent or cannot be read or updated
        """
        try:
            if self._keeps_records:
                changes = await self._log().raise_bound(
                    self._change_retention.max_bytes, rollups=rollups, keep_records=True
                )
            else:
                changes = await self._log().raise_bound(self._change_retention.max_bytes, rollups=rollups)
        except KvError as exc:
            raise GenerationUnavailableError(f"the epoch change log's bound could not be raised: {exc}") from exc
        if changes:
            log.info(
                "the epoch change log was updated in place",
                extra={"extra_data": {field: list(change) for field, change in changes.items()}},
            )

    async def label_cleanup_floor(self, floor: int) -> ChangeLogState:
        """publish the restore window's cleanup floor F in the log's state, for its current incarnation: what a pod's
        reader, which may not read the log by sequence, learns F from (``ChangeLogState.cleanup_floor``). The log's
        owner (its keeper) calls it when F moved.

        :param floor: F
        :ptype floor: int
        :return: what the log holds after
        :rtype: ChangeLogState
        :raises GenerationUnavailableError: when the log is absent or cannot be updated
        """
        try:
            return await self._log().label_cleanup_floor(floor)
        except KvError as exc:
            raise GenerationUnavailableError(f"the change log's cleanup floor could not be published: {exc}") from exc

    async def publish_aged_out_through(self) -> int | None:
        """publish how far the log has aged out, N, beside it (``ChangeLogState.aged_out_through``), where it moved: the
        oldest record the log holds that was not kept, less one. The log's owner (its keeper) calls it at each mark.

        WHY (the owner's ruling): a kept record never expires, so once one is the log's oldest the stream's
        ``first_seq`` stays on it while the records after it age out; every reader judges age by N instead
        (``ChangeLogState.held_from``). Read from what the log holds, never from a clock: a record is aged out only once
        NATS let it go.

        Cost: nothing on a log that keeps no records (the stream's ``allow_msg_ttl`` off: no record can be kept, and
        ``first_seq`` alone is exact). Else one state read and one read by sequence of each kept record between the N
        last published and the oldest unkept record, plus one: each kept record is read past once, as the log ages past
        it, never again; with no kept record at the front, one read. One stream update when N moved.

        Known limit, named: N is as fresh as the keeper's last mark (every 30 s). A reader whose mark lies between the
        N published and how far the log has truly aged by its read, while a kept record holds the front, is judged as
        if nothing there aged; a record of an unkept table that aged in that span is not seen missing. Without a kept
        record at the front, ``first_seq`` is exact and decides alone, as before.

        :return: N as published now, or None when the log keeps no records or is absent
        :rtype: int | None
        :raises GenerationUnavailableError: when the log cannot be read or updated
        """
        try:
            state = await self._log().state()
            if state is None or not state.keeps_records:
                return None
            published = state.aged_out_through
            start = max(state.first_seq, (published or 0) + 1)
            if start > state.last_seq:
                return published
            oldest, _reads = await self._log().oldest_unkept(start)
            through = (oldest - 1) if oldest is not None else state.last_seq
            if through < state.first_seq or (published is not None and through <= published):
                # the log's front is an unkept record (first_seq is exact and decides: held_from), or N did not move:
                # no stream update
                return published
            await self._log().label_aged_out_through(through)
        except KvError as exc:
            raise GenerationUnavailableError(
                f"how far the change log has aged out could not be published: {exc}"
            ) from exc
        return through

    async def remove_listed(self, key: str, incarnation: str, through: int) -> int | None:
        """remove a table's records under ``key`` that its durable list holds and the log has aged past: every record
        of the key up to ``through``, capped at how far the log has aged out (``ChangeLogState.aged_out_through``). The
        hub calls it for a pod's ask (``threetears.nats.listed_note_requests``), with ``key`` one of the keys that pod
        reads the table under; no pod removes anything from the shared log itself (the owner's ruling).

        WHY capped at N: a record younger than the log's age may still be some follower's only news of a row; the log
        lets go of it only as it would by age. Past N every reader already judges it aged out and reads the list.

        Cost: one state read and, when there is something to remove, one purge of the key's subject.

        :param key: the table's key in the log
        :ptype key: str
        :param incarnation: the log the list holds the records of
        :ptype incarnation: str
        :param through: the newest sequence the list holds every record of the table through
        :ptype through: int
        :return: the sequence removed through, or None when nothing may be removed (another incarnation, a log that
            keeps no records or published no N, or nothing at or below N)
        :rtype: int | None
        :raises GenerationUnavailableError: when the log cannot be read or the purge failed
        """
        try:
            state = await self._log().state()
            if (
                state is None
                or state.incarnation != incarnation
                or not state.keeps_records
                or state.aged_out_through is None
            ):
                return None
            upto = min(through, state.aged_out_through)
            if upto < state.first_seq:
                return None
            await self._log().remove_through(key, upto)
        except KvError as exc:
            raise GenerationUnavailableError(f"listed records under {key!r} could not be removed: {exc}") from exc
        return upto

    async def observe_change_log_fill(self) -> float | None:
        """measure how full the change log is, set ``threetears_epoch_changes_fill_ratio``, and warn near full.

        :return: bytes held over ``max_bytes``; ``None`` when the log is absent, unbounded or unreadable
        :rtype: float | None
        """
        try:
            state = await self._state()
        except GenerationUnavailableError as exc:
            # NOSILENT: an unreadable log has no fill to report; the next observation reads again
            log.warning("the epoch change log's fill could not be read", extra={"extra_data": {"error": str(exc)}})
            return None
        if state is None or not state.max_bytes:
            return None
        ratio = state.bytes / state.max_bytes
        _fill_ratio().set(ratio)
        if ratio >= _FILL_WARN_RATIO:
            log.warning(
                "the epoch change log is nearly full; at its bound it refuses every epoch after a committed write",
                extra={"extra_data": {"bytes": state.bytes, "max_bytes": state.max_bytes, "ratio": round(ratio, 3)}},
            )
        return ratio


class EpochGenerationReader(_ChangeLogReading):
    """reads and watches collection write generations in the change log, and never writes them.

    What a pod that follows a table holds: it binds the log the hub declared rather than creating it,
    and reports a table with no log as having no generation -- a follower has no write to declare one
    with, and "no generation yet" is itself something its mark records.
    """

    def __init__(
        self,
        nats_client: ChangeLogBinder,
        *,
        create_if_missing: bool = False,
        tenants: PodTenants | None = None,
        absent_log_poll: timedelta = _ABSENT_LOG_POLL,
        database: str | None = None,
        epoch_run_gap: int = _EPOCH_RUN_GAP,
    ) -> None:
        """capture the client and the tenants it reads; no I/O.

        :param nats_client: connected client able to bind the change log
        :ptype nats_client: ChangeLogBinder
        :param create_if_missing: kept for the callers that pass it; a reader never creates the log
        :ptype create_if_missing: bool
        :param tenants: an agent or tool pod's tenants, each table read under the keys its declared tenancy
            names; ``None`` reads every tenant, for a platform service
        :ptype tenants: PodTenants | None
        :param absent_log_poll: how often a watch on a log not yet declared looks again; a second by
            default, which bounds how late an epoch whose broadcasts were lost is caught after the log's
            first write
        :ptype absent_log_poll: timedelta
        :param database: the database whose tables this process follows, by its change-note ring's schema: a walk
            skips a record another database wrote of a table of the same name (module docstring). ``None`` walks
            every record: a pod, which reads only the platform database's tables
        :ptype database: str | None
        :param epoch_run_gap: the most sequences apart two epochs read in one run of :meth:`changes_of` may lie;
            :data:`_EPOCH_RUN_GAP` by default, a test's smaller one to see runs split
        :ptype epoch_run_gap: int
        :return: nothing
        :rtype: None
        """
        super().__init__(
            nats_client,
            tenants=tenants,
            absent_log_poll=absent_log_poll,
            database=database,
            epoch_run_gap=epoch_run_gap,
        )
        self._create_if_missing = create_if_missing
