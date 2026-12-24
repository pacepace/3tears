"""Epochs per scope, kept in L3: the version of the data each part of it was last changed at.

**Why per scope.** A result is cached under its epoch (a CDN URL ``.../v{epoch}.json``, a derived
value keyed on ``(view, scope, epoch)``), so a new epoch is a new key and nothing is ever purged
or invalidated: old keys age out. One epoch for all the data would change every key on every write
and empty every cache; an epoch per scope (a race, a state) changes only the keys of the scopes a
write touched, and every other scope keeps its keys and its cached copies.

**Why in L3.** The value escapes the process: it is in URLs browsers and the CDN hold. A counter
that reset would hand out ``v1`` again for different data, at an address caches still hold. So the
epochs are rows of an L3 table the owner declares (:func:`scope_epochs_schema`), moved in the
writer's own transaction, and they survive anything a broker or a pod restart does.

**The version is the epoch.** Each write takes the next version number (:meth:`ScopeEpochs.begin`)
and, when it commits, moves every scope it changed to that number (:meth:`ScopeEpochs.commit`). A
scope's epoch is therefore the version of the last write that changed it: it only moves forward,
it may move by more than one, and the epoch it replaced is recorded, never inferred, for a reader
that must still serve the one before. A write's rows may carry the same number (``source_version``)
so a reader can tell which write left each row.

**A seqlock for readers.** The table holds one more row, :data:`WHOLE`, whose epoch is the last
committed version and whose ``writing`` names a write begun and not committed. A writer commits
``begin`` before its first data write and ``commit`` in the transaction of its last, so a reader
that finds no write in progress and the same version before and after reading every data table
(:meth:`ScopeEpochs.settled`, the ``settled`` a
:class:`~threetears.core.collections.copy_follower.CopyFollower` takes) read one state of all of them.
A write that never commits leaves ``writing`` set: readers keep the state they have until the next
write commits, rather than reading rows a partial write left. The next write takes a number above
it, so no number a partial write may have stamped rows with is used twice.

**Order: write, commit, then the epochs.** The epochs move in the same transaction as the commit
of the last data write (or after it), never before, so a reader that learns of a new epoch finds
its data already committed.

**Telling other replicas.** The epochs' collection broadcasts each committed change as any
collection does (when it has a bus); :meth:`ScopeEpochs.on_change` calls back on a peer's
broadcast as on this process's own write. A replica that missed the broadcast learns the same by
reading :meth:`ScopeEpochs.snapshot`, which is the truth either way.

**One writer at a time, fenced in the database.** A writer holds the write's lease (a
:class:`~threetears.core.coordination.coalesced_run.CoalescedRun`), but a lease can lapse under a
writer that has not noticed. So the version is also a fencing token: ``begin`` takes the next number
under the row's lock, never waiting for it: a ``begin`` racing another, or one behind a data
transaction still open, is refused at once (:class:`EpochRecordBusyError`), so two writes never
share a number. The latest ``begin`` supersedes any write still in progress. ``commit`` moves
anything only while its version is still the write in progress, checked in the same statement that
clears it, inside the caller's transaction: a writer whose lease lapsed, and was followed by another,
is refused and its transaction moves nothing.

**A hung writer's hold is bounded.** Each data transaction holds the row's share lock (``touch``)
until it ends, so a writer that hangs with one open keeps every later ``begin`` refused until that
transaction ends. Through the L3 broker it ends within the broker's idle bound: a transaction session
idle past ``tx_idle_timeout_seconds`` (60 s on the hub) is rolled back by its sweep (every 10 s), and
each statement is bounded by the session's statement timeout. On a direct Postgres connection pass
``idle_timeout`` (sized to the write's lease): every transaction ``begin`` and ``touch`` join sets
``idle_in_transaction_session_timeout`` for itself, so the server ends a stalled one. The broker
refuses ``SET``, so leave it unset there.

**A write whose writer is gone is abandoned.** Given the lease every writer holds while it writes
(:class:`WriterLease`), :meth:`ScopeEpochs.settled` abandons a write in progress whose lease is free:
its writer let go (its run ended, a failure included) or died and the lease lapsed. A live writer,
however slow, renews its lease and is never abandoned; nor is a write with a data transaction still
open, which holds the version row (the abandon takes it without waiting, as ``begin`` does). The abandon
is a commit of what the write left: every scope it touched, and the data's version, move to its number
(so the rows it committed are named by an epoch of their own, never by the one before), and ``writing``
clears. A writer that comes back is refused by the fence, as one a later write superseded. Without a
lease nothing is abandoned, and readers keep what they hold until the next write commits.

**A new holding clears the write the holding before it left** (owner ruling 2026-12-09). A reader asks only whether the
lease is held, so a holding that died mid-write and was followed at once by another holding of the same key (a pod
replaced under the same pod id) leaves its write in progress for as long as the lease stays held: its pending scopes
hold every copy at their last committed epoch until the next holding's own write commits (reports' local replay,
2026-12-09: 390 scopes, a load waiting on its own commit). So a writer's ``begin`` that finds its lane's record naming a
write in progress this writer did not begin abandons it first, in the begin's own transaction, under the record's lock
it already takes, exactly as a reader's abandon would once the lease is free (the same commit, the same withholds); then
it begins. Only where a lease is given (``writer=``, ``writers=``): every writer holds it from before its ``begin``, so
a write in progress another writer began, met at this writer's begin, is a holding's that is gone. A write this writer
began itself is superseded as before, never abandoned (a holding that re-took its own lease after a blip, beginning
again). A data transaction still open refuses the begin, as it always did, and the write stands. WHY at the begin and
not by a token on the record: the begin already holds the record and knows its own writes, so no column, no record
format and no read of the lease is added, and a record an older release wrote reads as it did.

**A reader reads only what changed.** :meth:`ScopeEpochs.snapshot` keeps the snapshot it last read and, after its
first, reads only the rows of a change: :data:`WHOLE`, every scope still pending, and every scope whose epoch passed
the version it last read. That is every row a write can have changed since: a touch marks a scope pending, and a
commit (an abandon included) moves each scope it settles to its own version, which is above every version committed
before it began. :data:`WHOLE` is read first, in the read's first statement, so a commit landing while a read pages
moves its scopes past the version that read keeps, and the next read takes them. A record it cannot trust (the
writer's record recreated or gone, a version or an epoch gone back, a scope held as pending neither pending nor moved)
is read whole again, counted (``scope_epochs_whole_reads_total``). A scope's row deleted outright, or an epoch set back
by hand below the version held, is not seen: nothing here does either. Whatever the read, the answer is the one a whole
read gives.

**Newest-wins across writers: ``last_epoch``** (append-only L3, ``design-append-only-l3.md`` decision 3). A row's epoch
is its writing process's own hybrid logical clock (:mod:`~threetears.core.ddl.row_epoch`), with no counter the writers
share, so two writers' clocks may disagree. The table carries the order across them: every data transaction that stamped
a row epoch records the highest it stamped as ``last_epoch`` on the scopes it touched, just before its COMMIT
(``CallerTransaction.before_commit``), rows its touch already holds, so no new row is contended. A commit folds the
``last_epoch`` of every scope it settles into :data:`WHOLE`'s, and :meth:`ScopeEpochs.begin` reads :data:`WHOLE`'s and
every pending scope's (a write superseded or dead before its commit) and moves this process's clock past the highest
(:func:`~threetears.core.ddl.row_epoch.observe_epoch`). A data transaction of the previous write still open refuses the
``begin`` (the fence), so every stamp it left is committed and read: the next write's versions always sort above it.

**Scopes a write touched are recorded as it writes.** :meth:`ScopeEpochs.touch`, in the transaction
of each data write, marks the scopes that write changed as pending. ``commit`` moves every pending
scope, the ones an abandoned write left included: rows a write committed before it died are then
covered by the next write's epochs, even when that write does not change those scopes itself.

**A commit may withhold scopes** (``commit(version, scopes, withheld=...)``; reports, Pace 2026-11-25: one slow or
failed page never throws a whole load away). The write commits -- :data:`WHOLE` moves to its version, every other scope
it touched moves -- except the scopes withheld, which stay pending: their epochs do not move, so every reader keeps what
it holds of them (a copy follower holds a pending scope at the epoch it last applied it at, as it holds one a write in
progress touched) and never reads the rows a write left there part way. A withheld scope keeps its mark, ``pending`` set
to the withholding version negated, until a later write touches it again (a touch sets ``pending`` to that write's
version) and commits without withholding it: only then does it move, to that version. A commit that does not touch it
leaves it withheld, so a writer that finishes the scope later, however many commits on, is the one that releases it;
an abandon (a commit of what a dead write left) leaves it withheld too, unless the dead write touched it again.
WHY the sign, not a column: the mark is the ``pending`` the partial index already holds, so every read of the pending
scopes (a commit's, a reader's change) reads the withheld ones with no new column, index or migration on the owners'
tables; a positive ``pending`` is a touch, as ever.

**A write begun withheld** (``begin(lane=..., withheld=True)``; reports, Pace 2026-12-01: publish switches whole
states, never partial; stale is fine, missing or partial is not). A write whose rows land over many transactions (an LSF
update's pages and file loads, each committed as it goes) leaves rows part way if its writer dies. An abandon commits
what a write left, and the lane's next commit moves every scope its marks hold, so either would publish them. A write
begun withheld marks its lane's record so (``pending`` set to its version negated, where a write begun without it sets
its version), and then:

- *its own commit* moves every scope it touched, as any commit does;
- *an abandon of it* withholds every scope its lane's marks hold (each mark's ``pending`` set to the version negated,
  the mark a commit's withhold leaves) and then commits it, so it moves no scope: readers keep what they hold;
- *a later begin of its lane*, by another writer under the writers' lease, abandons it (the module's "A new holding
  clears the write the holding before it left"), so its marks are withheld as above; by the same writer, or with no
  lease given, it supersedes it while it is still in progress and withholds the same marks first. Either way the next
  commit moves only the scopes that write touches again.

- *a load of it still landing* after that (a hub's ``load_files`` request in flight when its pod died: a load's touch
  has no fence) marks its scopes withheld too (``ddl.row_epoch.touch_lane_marks``), and a lane's commit leaves
  withheld any mark still pending by such a write (one whose touch raced the withhold), never moving it.

A scope so withheld moves once a later write touches it and commits, as one a commit withheld does. Lanes only: the
default lane's record is :data:`WHOLE`, the data's version, whose ``pending`` no reader reads. A write begun without it
sends the statements it always sent; WHY on the record and not in the process: the abandon runs in a reader, and the
begin that supersedes runs in the next writer, neither of which began the write.

**Lanes: two kinds of write by one writer, each its own write in progress** (Pace 2026-11-28). One write in progress a
table made the ENR pod's two sides take turns: a 15k-row AP upload waited ~60 s for a concurrent LSF load's commit
(local replay, 2026-11-28), and LSF pages were cut at every AP commit. A writer that declares lanes
(``ScopeEpochs(lanes=("ap", "lsf"))``) begins, touches and commits each lane on its own, on the one version sequence:

- *the rows*: a lane's record ``*lane:<name>`` holds its write in progress (``writing``, and ``pending`` set to the same
  version, so a reader finds it through the pending index it already reads), and a mark ``*lane:<name>|<scope>`` holds
  each scope the lane touched (``pending``, ``last_epoch``). A lane's data transactions lock only its own rows: its
  record (the fence, shared) and its marks. :data:`WHOLE` is locked only by a ``begin`` (the shared counter, below) and a
  commit, each a short transaction, so one lane never waits on the other's write, nor on its data transactions;
- *begin* takes its own record ``FOR UPDATE NOWAIT`` (so it supersedes, and is fenced by, its own lane alone), then the
  next number from the shared counter :data:`WHOLE` ``.issued``: versions strictly increase across lanes;
- *touch* fences on its own record and marks its own scopes; the transaction's stamps raise ``last_epoch`` on the marks
  (``CallerTransaction.take_lane``), never on a scope's row the other lane's commit moves;
- *commit* moves only the scopes its lane's marks name, and takes a commit epoch: its own version when no ``begin`` took
  a number since (so a lane alone, and the default lane, commit at their version as ever), else the next number. A
  scope's epoch, and :data:`WHOLE`'s, then only move forward whatever order the lanes commit in, and a reader's read of
  the scopes moved past the version it last read still finds every commit. The commit epoch is the commit's term (a
  delta fold publishes at it); the version still names the write's rows and delta files, and
  :attr:`ScopeEpochs.in_flight_from` the oldest write this process has open;
- *readers* need declare nothing: a scope a lane's mark holds is pending (held at its last committed epoch) until that
  lane commits it, whichever other lane commits meanwhile, and :attr:`EpochSnapshot.writing` is the oldest write in
  progress of any lane;
- *abandon* is per lane: a lane whose :class:`WriterLease` (``writers=``) is free is committed alone, its record taken
  without waiting; the other lane's write stands.

**A fresh number with no data change** (:meth:`ScopeEpochs.fresh_version`; reports, the owner's ruling of 2026-12-11
19:46Z: the hand rebuild of one report's files takes a fresh version number). A consumer that rewrites what it made from
the data (a report's browser files) needs a number above every one it listed, when no commit has come since to give it
one. It takes the next number from the lanes' counter (:data:`WHOLE` ``.issued``, the one statement ``begin`` takes it
by) and moves nothing else: no scope, no ``epoch``, no ``writing``, no ``pending``, no row message. So the data's version
and every reader stand as they were, and the number is never a commit's: every later ``begin`` takes a number above it,
and every later commit epoch is above it (``issued`` past a lane's version makes its commit take the next number).
It answers the data's version as it found it (:class:`FreshVersion`): every commit at or below that is in L3, every one
after is above the number, so a caller labelling a copy's rows with the number reads them from a copy holding at least
that version. Refused (:class:`FreshVersionRefusedError`) on a table no write has taken the counter on: a write of the
default lane alone takes its number from ``epoch`` and ``writing`` and would take the very number handed out.

**A family of scopes moved to one lane** (``commit(release_from=...)``; reports, the owner's ruling of 2026-12-11,
option A1). A lane's commit moves only its own marks, so a scope written on two lanes and left withheld on one by a
dead write stays withheld after the other lane rewrites it, and is never loaded again by a writer that waits for it to
be released (reports' forecast scopes were written on both ``ap`` and ``lsf``). A writer moving a family of scopes onto
one lane names the old lane in ``release_from`` on the new lane's commits: a withheld mark the old lane holds of a scope
this commit moves (its write touched it and commits it) is moved with it, as if it were the new lane's mark that a
touch had overwritten. A mark a write in progress touched is left. One keyed statement a commit: the marks
``*lane:<old>|<scope>`` of the scopes moved (one for a commit of one scope), changing none when no such mark is left.
An expand step: the caller drops ``release_from`` once no database holds such a mark.

**Lanes own scope families** (``ScopeEpochs(owns=LaneOwnership(...))``; reports, the owner's rulings of 2026-12-13: a
row counts for a state only once that state committed at the row's write, and each loader owns its states). The rule a
reader of a write in progress obeys, ``complete_copy.committed_bounds``, is exact only while each scope family is
written on one lane (a lane's commit moves only its own marks, so a scope written on two lanes and held by a dead write
on one had its epoch moved past that write by the other's commit) and every write of a lane whose dead writes must stay
out is begun withheld. A writer declaring ``owns`` makes both a contract, checked in memory with no read:

- *a touch, or a commit's named scopes*, of a scope whose family (a declared key prefix) another lane owns is refused
  (:class:`LaneOwnershipError`, naming the lane, the scope and its owner) before anything is sent. A scope no prefix
  leads is any lane's; the default lane owns none;
- *a begin* of a lane declared to begin withheld, not withheld, is refused the same way;
- *a commit of a lane* (an abandon's included: a reader's, a new holding's begin, :meth:`ScopeEpochs.abandon_own`) that
  finds among its pending rows one holding a scope another lane owns -- an older writer's, since this writer's touch
  refuses it: an old pod's AP-lane mark of an ``lsf:`` scope, left by a write that died during a rolling upgrade --
  withholds it at its own write's version (``pending`` negated, ``+D`` becoming ``-D``) and moves it not. Only the
  owning lane's commit of that scope then releases it (``release_from`` naming the old lane, the expand step kept until
  no such mark remains), a write that touched it. A load of the dead write landing later puts the mark back to ``+D``;
  the lane's next commit withholds it again.

WHY ``committed_bounds`` stays exact: the scope's epoch does not move at that commit, and the mark stays a holder of the
scope at ``-D`` with its own epoch (its lane's last commit of the scope, which came before ``D`` began: a lane has one
write in progress, and ``D``'s touch of the mark followed every earlier commit of it), so the bound is below ``D``
whatever another lane commits meanwhile. WHY ``D``'s own version and not the committing one: a commit after a
supersede (no lease given) has a version above ``D``, and ``|pending| - 1`` would then reach ``D``. WHY at the commit
and not at the begin's abandon alone: every path that moves a lane's marks is a commit of that lane, so one place
covers the abandon, the supersede and the late load. Undeclared, nothing here runs, and every statement is as it was;
declared, a commit sends one statement more only when such a mark is found. Give ``owns`` to every instance given a
lease, readers included: the abandon runs in whichever holds one.

The default lane (no ``lane=``) is the write this module always described: a writer declaring no lane sends exactly the
statements it sent before (no ``issued``, no lane row). Lanes need the nullable column ``issued`` (expand: declared
nullable, so old writers and readers ignore it; a lane on a table without it is refused with how to add it,
:class:`_LanesNeedIssuedError`).

WHY the commit epoch, not the version: with two writes in progress the later-begun may commit first; a scope then moved
to the earlier version would sit below the version a reader last read, and the read of the scopes moved past it would
miss it. WHY rows, not columns: a lane is a row of the table every reader already reads by its change, so no reader
needs a new read, and a lane adds no index and no column a reader needs.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import asyncpg
from threetears.interfaces.errors import PicklesWhole
from threetears.interfaces.keyed.rows import KeyColumn
from threetears.observe import contain, get_logger

from threetears.core.keyed import (
    Fragment,
    KeyBatch,
    Lock,
    Sort,
    WholeReads,
    keyset_rows,
    prefix_conditions,
    read_keyed,
    read_row,
    read_value,
)
from threetears.core.sql_fragments import quote_identifier
from threetears.core.declared import whole_read
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.complete_copy import DEFAULT_PAGE_SIZE, Unsettled, read_l3_rows
from threetears.core.frozen_state import frozen, with_entries
from threetears.core.collections.schema_backed import (
    BIGINT_TYPE,
    DATETIMETZ_TYPE,
    STRING_TYPE,
    Column,
    Index,
    SchemaBackedCollection,
    TableSchema,
    collection_for_schema,
)
from threetears.core.coordination.lease import KVLease
from threetears.core.ddl.row_epoch import LANE_MARK_SEPARATOR, LANE_PREFIX, observe_epoch
from threetears.core.entities.base import BaseEntity
from threetears.core.eviction import Declared, Policy
from threetears.core.tenancy import TENANT_BY_SCHEMA

__all__ = [
    "SCOPE_EPOCHS_TABLE",
    "CommittedEpoch",
    "STALLED_WRITE_SECONDS",
    "WHOLE",
    "EpochRecordBusyError",
    "EpochSnapshot",
    "FreshVersion",
    "FreshVersionRefusedError",
    "LaneOwnership",
    "LaneOwnershipError",
    "ScopeEpochs",
    "WriterLease",
    "changed_scopes",
    "scope_epochs_collection",
    "scope_epochs_schema",
]

log = get_logger(__name__)

#: the table's default name
SCOPE_EPOCHS_TABLE: Final = "scope_epochs"

#: the row holding the data's version and any write in progress; not a scope a caller may name
WHOLE: Final = "*"

#: what leads a lane's rows: its record ``*lane:<name>``, and its marks ``*lane:<name>|<scope>`` (the module's "Lanes");
#: no scope a caller names may start with it. Declared in ``ddl.row_epoch``, which a load's own touch names them by
_LANE_PREFIX: Final = LANE_PREFIX

#: what parts a lane's mark from the scope it holds
_MARK: Final = LANE_MARK_SEPARATOR

#: a lane's name: short, plain, never holding the mark's separator
_LANE_NAME: Final = re.compile(r"[a-z0-9_-]{1,40}")

#: the columns a snapshot reads
_COLUMNS: Final = ("scope", "epoch", "previous_epoch", "writing", "pending", "date_created", "date_updated")

#: why a snapshot reads the epochs table whole, counted by table and why (``scope_epochs_whole_reads_total``). Only
#: ``first`` (an instance's first read) is expected; every other is a record a read of its changes could not be trusted
#: to follow. Each is a cold start (coordinator ruling 2026-11-12): the table emptied or replaced, or restored behind
#: the version held
_WHOLE_READS: Final = WholeReads(
    "scope_epochs_whole_reads_total",
    subject="whole reads of a scope epochs table",
    whys={
        "first": "the first read of an instance: every scope is read once",
        "reset": "the writer's record was recreated or is gone (the table emptied or replaced)",
        "version_backwards": "the data's version went back (the table restored from behind)",
    },
    expected={"first"},
)

#: why a change names scopes the rows held cannot be merged with, each read again by key, never the table whole
#: (coordinator ruling 2026-11-12): a scope's epoch went back, or a scope held as pending is neither pending nor moved
#: (its mark cleared without a commit moving it)
_REREAD_BY_KEY: Final = frozenset({"epoch_backwards", "pending_lost"})

#: scopes one statement names when touching
_TOUCH_BATCH: Final = 500

#: the predicate of the partial index on the pending scopes (:func:`scope_epochs_schema`), which a read of them states
_PENDING: Final = "pending IS NOT NULL"

#: where this module's reads are
_HERE: Final = "packages/core/src/threetears/core/collections/scope_epochs.py"

#: the plan tests of the epochs table's two indexes
_PLANS: Final = "packages/core/tests/integration/test_scope_epochs_incremental.py"

#: a write in progress longer than this has most likely died: readers say so at warning, not info
STALLED_WRITE_SECONDS: Final = 600


class _LanesNeedIssuedError(RuntimeError):
    """a lane began on an epochs table without the ``issued`` column, the lanes' shared counter (the module's "Lanes").

    Declare the table from :func:`scope_epochs_schema` (it declares ``issued`` nullable) and let the owner's declared
    tables add it (``ALTER TABLE ... ADD COLUMN IF NOT EXISTS issued BIGINT``) before a writer declares lanes; writers and
    readers declaring none ignore it.
    """


def _lane_record(lane: str) -> str:
    """a lane's record: the row holding its write in progress.

    :param lane: the lane
    :ptype lane: str
    :return: ``*lane:<lane>``
    :rtype: str
    """
    return f"{_LANE_PREFIX}{lane}"


def _lane_mark(lane: str, scope: str) -> str:
    """a lane's mark of a scope it touched.

    :param lane: the lane
    :ptype lane: str
    :param scope: the scope
    :ptype scope: str
    :return: ``*lane:<lane>|<scope>``
    :rtype: str
    """
    return f"{_LANE_PREFIX}{lane}{_MARK}{scope}"


def _lane_row(key: str) -> tuple[str, str | None]:
    """a lane row's lane, and the scope its mark holds (None for the lane's record).

    :param key: the row's key, led by :data:`_LANE_PREFIX`
    :ptype key: str
    :return: (lane, scope or None)
    :rtype: tuple[str, str | None]
    """
    lane, mark, scope = key.removeprefix(_LANE_PREFIX).partition(_MARK)
    return lane, scope if mark else None


def _held_scope(key: str) -> str:
    """the scope a pending row holds: a mark's scope, or the row's own.

    :param key: a scope's key, or a lane's mark
    :ptype key: str
    :return: the scope
    :rtype: str
    """
    if key.startswith(_LANE_PREFIX):
        _, scope = _lane_row(key)
        if scope is not None:
            return scope
    return key


class EpochRecordBusyError(RuntimeError):
    """the version row is locked by another transaction, so no write may begin now.

    Held by a data transaction still open (the fence of :meth:`ScopeEpochs.touch`), or by another
    ``begin`` racing this one. Waiting on a hung data transaction would stall this write as long as it
    hangs, so ``begin`` refuses at once instead; the next request to write begins once the holder has
    ended (a hung one within the bound the module describes).
    """


async def changed_scopes(pool: Any, schema: str, epochs: str, floor: int) -> list[str]:
    """the scopes of the scope epochs table ``schema.epochs`` a stamped write touched at ``floor`` or later: their
    ``last_epoch`` at or above it, read through the table's ``last_epoch`` index a page at a time. A restore's read
    (``table_restore``, ``epoch_reads``), written here beside the table's declaration (:func:`scope_epochs_schema`),
    whose index names it.

    :param pool: the keeper's L3 pool
    :ptype pool: Any
    :param schema: the table's schema
    :ptype schema: str
    :param epochs: the scope epochs table
    :ptype epochs: str
    :param floor: X
    :ptype floor: int
    :return: the scopes, :data:`WHOLE` and the lanes' records left out, a lane's mark read as the scope it holds (a
        lane's data transactions raise ``last_epoch`` on its marks: the module's "Lanes"), each once
    :rtype: list[str]
    """
    rows = await keyset_rows(
        pool,
        f"{schema}.{epochs}",
        columns=("last_epoch", "scope"),
        by={},
        order=[Sort("last_epoch", cast="bigint"), Sort("scope")],
        where=[Fragment('t."last_epoch" >= $1', (floor,))],
    )
    found: dict[str, None] = {}
    for row in rows:
        key = str(row["scope"])
        if key == WHOLE or (key.startswith(_LANE_PREFIX) and _lane_row(key)[1] is None):
            continue
        found[_held_scope(key)] = None
    return list(found)


def scope_epochs_schema(name: str = SCOPE_EPOCHS_TABLE) -> TableSchema:
    """the epochs table, for the owner to declare among its tables.

    It lives among its owner's tables, in the owner's own schema, so its tenancy is that schema
    (``TENANT_BY_SCHEMA``): a change record of it belongs to that owner alone, and a pod reads it under its own
    schema's key (``s-<schema>.<table>.e``), the key the hub writes it under and grants the owner.

    :param name: the table's name
    :ptype name: str
    :return: the schema, keyed on ``scope``
    :rtype: TableSchema
    """
    return TableSchema(
        name=name,
        primary_key="scope",
        columns=[
            Column("scope", STRING_TYPE),
            Column("epoch", BIGINT_TYPE),
            Column("previous_epoch", BIGINT_TYPE, nullable=True),
            Column("writing", BIGINT_TYPE, nullable=True),
            Column("pending", BIGINT_TYPE, nullable=True),
            # the highest row epoch a committed transaction stamped while it touched the scope (the module's
            # "Newest-wins across writers"); WHOLE's folds those of every scope a commit settled. NULL until a write
            # that stamps row epochs touches it
            Column("last_epoch", BIGINT_TYPE, nullable=True),
            # the highest version any lane's begin took: the lanes' one counter, on WHOLE alone (the module's "Lanes").
            # Nullable, the expand step: writers and readers declaring no lane never name it
            Column("issued", BIGINT_TYPE, nullable=True),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            Column("date_updated", DATETIMETZ_TYPE),
        ],
        indexes=(
            # WHY (d1, 2026-11-14): a commit and a reader's read of a change both find the scopes a write touched and
            # no commit moved yet. Without this index each read every scope's row for them (cobalt's reports table
            # holds every state, race and county a night writes: tens of thousands of rows for the few hundred a
            # write touches; 531 the most one write moved, 2026-11-07). Partial, so it holds only the pending rows
            # (a write's own, gone at its commit) and costs a write that touches none nothing; led by the scope in
            # order (range-sharded on YugabyteDB) so the scopes are read a keyset page at a time under the rail's
            # row cap, in the order the commit enrols them
            Index(
                f"{name}_pending",
                "scope",
                where=_PENDING,
                asc="scope",
                purpose=(
                    f"{_HERE}::ScopeEpochs._pending_rows",
                    f"{_HERE}::ScopeEpochs._read_changed",
                ),
                plan_test=f"{_PLANS}::test_the_pending_scopes_are_read_through_their_partial_index",
                reason="the scopes a write touched and no commit moved, a few hundred among tens of thousands",
            ),
            # WHY (Pace 2026-12-01, 0.96.2): a lane's pending marks are a range of its key prefix,
            # ``*lane:<name>|``, compared in code points (``COLLATE "C"``: a linguistic collation orders the marks
            # apart from the prefix's bound, 2026-11-28). The index above is in the database's collation, so it cannot
            # seek that range: a lane commit's read of its marks, and a lane load's check for its write's withheld
            # marks (the late-load fence, ``ddl.row_epoch._lane_touch_sql``), filtered every pending row. The same
            # partial rows, C-ordered, seek it. A new name beside the old, never the old redefined: a data-space
            # upgrade adds an index online and drops one only for a cover of the same collation, so the old stays.
            # The purpose names the fence's read; a lane commit's (``_pending_rows``, a keyset page whose range is a
            # run-time fragment) plans through it too, which the plan test holds
            Index(
                f"{name}_pending_c",
                "scope",
                where=_PENDING,
                asc="scope",
                collate={"scope": "C"},
                purpose="packages/core/src/threetears/core/ddl/row_epoch.py::_lane_touch_sql",
                plan_test=f"{_PLANS}::test_a_lane_s_pending_marks_are_read_through_their_c_ordered_index",
                reason="a lane's pending marks, a code-point range of its key prefix among every pending scope",
            ),
            # WHY (d1, 2026-11-14): a reader's read of a change finds the scopes moved past the version it last
            # read. Without this index that is every scope's row read for the few a commit moved (the copy follower
            # asks twice a pass). Led by the epoch in order (range-sharded on YugabyteDB, where a hashed epoch would
            # seek no range), then the scope, so the read is a range of it a keyset page at a time. Each commit moves
            # its scopes in it: one index entry a scope a write changes, on a table of a few thousand writes a night
            Index(
                f"{name}_epoch",
                "epoch",
                "scope",
                asc="epoch",
                purpose=f"{_HERE}::ScopeEpochs._read_changed",
                plan_test=f"{_PLANS}::test_the_scopes_moved_past_a_version_are_read_through_the_epoch_index",
                reason="the scopes a commit moved past the version a reader last read, by epoch then scope",
            ),
            # WHY (append-only L3, design-append-only-l3.md decision 3, Pace 2026-11-25): a lost change log is rebuilt
            # from each versioned table's versions since the keeper's mark, a scope at a time; the scopes to read are
            # the ones a stamped write touched since then, found here by their last_epoch rather than by scanning a
            # data table. Led by last_epoch in order (range-sharded on YugabyteDB, as the epoch index is), then the
            # scope, so the read is one range. A data transaction already updates last_epoch on the scopes it touched
            # (CallerTransaction.before_commit): one index entry a touched scope a transaction
            Index(
                f"{name}_last_epoch",
                "last_epoch",
                "scope",
                asc="last_epoch",
                purpose=f"{_HERE}::changed_scopes",
                plan_test=(
                    "packages/core/tests/integration/test_table_restore_plans_live.py::"
                    "test_a_restore_finds_its_scopes_through_the_last_epoch_index"
                ),
                reason="the scopes a stamped write touched since a restore's floor, by last_epoch then scope",
            ),
        ),
        on_conflict="update",
        tenancy=TENANT_BY_SCHEMA,
        l1_eviction=Declared(Policy.KEEP, "a writer's epoch and settle state: a reader treats it as complete"),
    )


class _ScopeEpoch(BaseEntity):
    """one scope's epoch."""

    primary_key_field = "scope"


def scope_epochs_collection(name: str = SCOPE_EPOCHS_TABLE) -> type[SchemaBackedCollection[Any]]:
    """a collection class over the epochs table; build it once and keep it.

    :param name: the table's name
    :ptype name: str
    :return: the collection class
    :rtype: type[SchemaBackedCollection[Any]]
    """
    return collection_for_schema(scope_epochs_schema(name), entity_class=_ScopeEpoch)


@dataclass(frozen=True)
class WriterLease:
    """the lease every writer of the epochs holds from before its ``begin`` until its write ends.

    Its being free is what tells a write in progress whose writer is gone from a slow one: the holder
    renews it while it writes, and lets it go (or stops renewing, and it lapses) once it does not.

    :ivar lease: the lease factory the writers hold it through
    :ivar key: the lease's name
    """

    lease: KVLease
    key: str


@dataclass(frozen=True)
class FreshVersion:
    """a number taken from the one version sequence with no data change (:meth:`ScopeEpochs.fresh_version`).

    :ivar version: the number: above every version and commit epoch before it, below every one after
    :ivar committed: the data's version (:data:`WHOLE`'s epoch) as the take found it: every commit at or below it is
        in L3, and every commit after the take takes a number above :attr:`version`. A caller writing a copy's rows at
        :attr:`version` reads them from a copy holding at least this, so no commit between is labelled by it
    """

    version: int
    committed: int


class FreshVersionRefusedError(RuntimeError):
    """a fresh version asked of a table whose writes do not take the lanes' counter: a default-lane ``begin`` there
    takes its number from ``epoch`` and ``writing`` alone, and could take the very number handed out."""


@dataclass(frozen=True)
class LaneOwnership:
    """which lane owns which scope families, and which lanes' writes all begin withheld (the module's "Lanes own scope
    families"): ``ScopeEpochs(owns=...)``.

    :ivar families: each owning lane's scope prefixes (``{"lsf": ("lsf:", "keep:")}``): a scope led by one of them is
        that lane's alone. A scope no prefix leads is owned by no lane, and any lane may touch it
    :ivar withheld: the lanes every write of which is begun withheld (``begin(lane=..., withheld=True)``)
    :raises ValueError: when a lane's name is not a lane's, a prefix is empty or leads a lane's rows, or two lanes'
        prefixes overlap (one leads the other), so a scope would be owned by both
    """

    families: Mapping[str, tuple[str, ...]] = field(default_factory=frozen)
    withheld: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        """check the declaration and keep it read-only."""
        for name in sorted({*self.families, *self.withheld}):
            if not _LANE_NAME.fullmatch(name):
                raise ValueError(f"a lane's name is lowercase letters, digits, '_' or '-', at most 40; got {name!r}")
        owned: list[tuple[str, str]] = []
        for lane, prefixes in sorted(self.families.items()):
            for prefix in prefixes:
                if not prefix or prefix.startswith(_LANE_PREFIX) or prefix.startswith(WHOLE):
                    raise ValueError(
                        f"lane {lane!r} declares the prefix {prefix!r}, which leads no scope a caller names"
                    )
                owned.append((prefix, lane))
        for prefix, lane in owned:
            for other, other_lane in owned:
                if other_lane != lane and other.startswith(prefix):
                    raise ValueError(
                        f"lanes {lane!r} and {other_lane!r} would both own the scopes led by {other!r} "
                        f"({prefix!r} leads it): a scope family is one lane's"
                    )
        object.__setattr__(
            self, "families", frozen({lane: tuple(prefixes) for lane, prefixes in self.families.items()})
        )
        object.__setattr__(self, "withheld", frozenset(self.withheld))

    def owner(self, scope: str) -> str | None:
        """the lane that owns ``scope``, or None when no lane does. Pure, no IO.

        :param scope: the scope
        :ptype scope: str
        :return: the owning lane, or None
        :rtype: str | None
        """
        for lane, prefixes in self.families.items():
            if scope.startswith(prefixes):
                return lane
        return None


class LaneOwnershipError(PicklesWhole, ValueError):
    """a write reached what its lane may not (the module's "Lanes own scope families"): a touch or a commit of a scope
    another lane owns, or a begin of a lane declared to begin withheld that was not. Refused before anything is sent.

    :ivar lane: the writing lane (None the default one)
    :ivar scope: the scope refused; None for a begin
    :ivar owner: the lane that owns ``scope``; None for a begin
    """

    def __init__(self, message: str, *, lane: str | None, scope: str | None = None, owner: str | None = None) -> None:
        super().__init__(message)
        self.lane = lane
        self.scope = scope
        self.owner = owner


class CommittedEpoch(int):
    """what :meth:`ScopeEpochs.commit` answers: the commit epoch, an ``int`` wherever one was used before, and the
    scopes the commit moved to it (:attr:`moved`), never those it withheld.

    WHY (reports, 2026-12-13): a commit-gated fold (``DeltaFolds.settled``) needs each commit's moved scopes and its
    epoch, and the commit already holds them (the pending rows it read to move); answering only the epoch made the
    writer read them again. An ``int`` so every caller that took the epoch keeps working unchanged (the expand step).

    :ivar moved: the scopes the commit moved to its epoch, as the caller names them (a lane's marks by the scope they
        hold)
    """

    moved: frozenset[str]

    def __new__(cls, epoch: int, moved: Iterable[str] = ()) -> CommittedEpoch:
        """the epoch and the scopes it moved.

        :param epoch: the commit epoch
        :ptype epoch: int
        :param moved: the scopes it moved
        :ptype moved: Iterable[str]
        :return: the answer
        :rtype: CommittedEpoch
        """
        made = super().__new__(cls, epoch)
        made.moved = frozenset(moved)
        return made

    @property
    def settled(self) -> Mapping[str, int]:
        """each moved scope -> the commit epoch: what ``DeltaFolds.settled`` takes.

        :return: a read-only map
        :rtype: Mapping[str, int]
        """
        return frozen(dict.fromkeys(self.moved, int(self)))


@dataclass(frozen=True)
class EpochSnapshot:
    """every scope's epoch, and the data's version, as read at one moment.

    :ivar version: the last committed write's commit epoch (its version, unless another lane began since); 0 before any
    :ivar writing: the version of a write begun and not committed, or None; with lanes, the oldest of any lane
    :ivar epochs: each scope's epoch, by scope (:data:`WHOLE` left out)
    :ivar previous: the epoch each scope's last move replaced (None after its first move), by scope;
        :data:`WHOLE`'s is the version before the current one
    :ivar writing_since: when the write in progress began; None when none is
    :ivar pending: the scopes a write has touched and no commit has moved since (:meth:`ScopeEpochs.touch`), the
        withheld among them: a reader holds each at the epoch it has, never reading its rows
    :ivar withheld: of the pending scopes, those a commit withheld (the module's "A commit may withhold scopes") and no
        write has touched since
    :ivar writes: each write in progress, by lane (None the default lane's): its version (the module's "Lanes")
    :ivar writes_since: when each write in progress began, by lane
    :ivar lanes: the lanes the table records (their records read), whether writing or not
    :ivar holders: every pending row by its key, its ``pending``: a scope's own (the default lane's touch or withhold) and
        each lane's mark (``*lane:<name>|<scope>``); :attr:`pending` and :attr:`withheld` are read from them
    :ivar holders_since: when each pending row of :attr:`holders` was last written (its ``date_updated``), by its key:
        for a withheld scope, when the commit or abandon withheld it, so an operator's check can say how long a scope
        has been left withheld
    :ivar lane_epochs: each lane row's epoch, by its key: a mark's is its lane's last commit epoch of the scope it names
        (``_move_lane`` sets it), a lane's record its lane's last commit epoch; 0 before the lane first commits it. Kept
        for the copy that applies finished loads under a write (:func:`~threetears.core.collections.complete_copy.committed_bounds`):
        each lane's own commit epoch says which of its writes finished a scope another lane's commit moved since
    """

    version: int
    writing: int | None
    epochs: Mapping[str, int]
    previous: Mapping[str, int | None]
    writing_since: datetime | None = None
    pending: frozenset[str] = frozenset()
    withheld: frozenset[str] = frozenset()
    writes: Mapping[str | None, int] = field(default_factory=frozen)
    writes_since: Mapping[str | None, datetime] = field(default_factory=frozen)
    lanes: frozenset[str] = frozenset()
    holders: Mapping[str, int] = field(default_factory=frozen)
    lane_epochs: Mapping[str, int] = field(default_factory=frozen)
    holders_since: Mapping[str, datetime] = field(default_factory=frozen)

    def epoch(self, scope: str) -> int:
        """one scope's epoch; 0 for a scope no write has changed.

        :param scope: the scope
        :ptype scope: str
        :return: the epoch
        :rtype: int
        """
        return self.epochs.get(scope, 0)


class ScopeEpochs:
    """per-scope epochs over the owner's epochs table.

    :param collection: the epochs table's collection (:func:`scope_epochs_collection`); give it the
        pod's bus so its commits reach the other replicas
    :ptype collection: SchemaBackedCollection
    :param page_size: rows per L3 page when reading every scope
    :ptype page_size: int
    :param idle_timeout: on a direct Postgres connection, how long a transaction ``begin`` or
        ``touch`` joined may sit idle before the server ends it (``idle_in_transaction_session_timeout``),
        sized to the write's lease; None sets nothing (through the L3 broker, whose own idle sweep
        bounds it and which refuses ``SET``)
    :ptype idle_timeout: timedelta | None
    :param writer: the lease every writer holds while it writes; a write in progress whose lease is
        free is abandoned (the module's "A write whose writer is gone is abandoned"). None abandons nothing
    :ptype writer: WriterLease | None
    :param lanes: the lanes this writer writes beside the default one (the module's "Lanes"); none for a writer of the
        default lane alone, whose statements are those it always sent. A reader declares none: it reads every lane
    :ptype lanes: Iterable[str]
    :param writers: a lane's own lease, by lane, where it holds one apart from ``writer``: a lane's write in progress is
        abandoned when its lease (this, else ``writer``) is free
    :ptype writers: Mapping[str, WriterLease] | None
    :param owns: which lane owns which scope families and which lanes begin withheld (the module's "Lanes own scope
        families"); None declares nothing, and every statement and answer is as it was. Give it to every instance given
        a lease (``writer=``, ``writers=``), a reader's included: an abandon runs in whichever holds one
    :ptype owns: LaneOwnership | None
    :raises ValueError: when ``idle_timeout`` is not positive, or a lane's name is not a plain short name
    """

    def __init__(
        self,
        collection: SchemaBackedCollection[Any],
        *,
        page_size: int = DEFAULT_PAGE_SIZE,
        idle_timeout: timedelta | None = None,
        writer: WriterLease | None = None,
        lanes: Iterable[str] = (),
        writers: Mapping[str, WriterLease] | None = None,
        owns: LaneOwnership | None = None,
    ) -> None:
        if idle_timeout is not None and idle_timeout <= timedelta(0):
            raise ValueError(f"idle_timeout must be positive; got {idle_timeout}")
        declared = frozenset(lanes)
        for name in sorted(declared | frozenset(writers or ())):
            if not _LANE_NAME.fullmatch(name):
                raise ValueError(f"a lane's name is lowercase letters, digits, '_' or '-', at most 40; got {name!r}")
        #: the lanes this writer begins (the module's "Lanes"); read-only
        self._lanes = declared
        #: each lane's own lease, where it has one; read-only
        self._writers: Mapping[str, WriterLease] = frozen(writers or {})
        #: which lane owns which scope families (the module's "Lanes own scope families"); None declares nothing
        self._owns = owns
        #: the write each lane of this process has open (None the default lane's), by lane: what a full may not claim
        #: (:attr:`in_flight_from`). An immutable value replaced whole on change
        self._open: Mapping[str | None, int] = frozen()
        self._collection = collection
        self._page_size = page_size
        self._writer = writer
        self._table = quote_identifier(collection.table_name)
        #: the table's key (:func:`scope_epochs_schema`): a scope's row, and the record's, are read by it
        self._key_column: KeyColumn = quote_identifier("scope")
        self._idle_ms = None if idle_timeout is None else max(1, int(idle_timeout.total_seconds() * 1000))
        # the snapshot last read, the rows it was built from (by scope), and the version a read of the changes reads past
        self._held: EpochSnapshot | None = None
        #: an immutable value replaced whole on change
        self._rows: Mapping[str, Mapping[str, Any]] = frozen()
        self._since = 0
        self._reading = asyncio.Lock()
        #: the read the next caller joins, not yet started (it waits on ``_reading``); None when none is queued.
        #: Owned here alone: set by :meth:`snapshot`, cleared by the read itself the moment it starts
        self._next: asyncio.Task[EpochSnapshot] | None = None

    @property
    def in_flight_from(self) -> int | None:
        """the oldest write this process has begun and not committed, of any lane; None when none is open.

        A delta fold's ``in_flight_from`` (``DeltaFolds.committed``): a full claims no delta file of a write still open,
        and with lanes one lane's write may stay open across the other's commits.

        :return: the version, or None
        :rtype: int | None
        """
        return min(self._open.values()) if self._open else None

    def _refuse_owned_elsewhere(self, lane: str | None, scopes: Iterable[str]) -> None:
        """refuse a write of ``lane`` reaching a scope whose family another lane owns (the module's "Lanes own scope
        families"). Pure, no IO: the declaration alone; nothing when none was given.

        :param lane: the writing lane; None the default one
        :ptype lane: str | None
        :param scopes: the scopes it would mark
        :ptype scopes: Iterable[str]
        :return: nothing
        :rtype: None
        :raises LaneOwnershipError: naming the lane, the first such scope and its owner
        """
        if self._owns is None:
            return
        for scope in scopes:
            owner = self._owns.owner(scope)
            if owner is not None and owner != lane:
                raise LaneOwnershipError(
                    f"{self._collection.table_name}: a write of lane {lane or 'default'!r} may not mark {scope!r}: "
                    f"its family is lane {owner!r}'s (ScopeEpochs(owns=...)); write it on lane {owner!r}",
                    lane=lane,
                    scope=scope,
                    owner=owner,
                )

    def _owned_elsewhere(self, lane: str | None, rows: Iterable[Mapping[str, Any]]) -> list[str]:
        """of a commit's pending rows of ``lane``, the keys holding a scope another lane owns: an older writer's, since
        this writer's touch refuses them (the module's "Lanes own scope families"). Pure, no IO.

        :param lane: the committing lane; None the default one
        :ptype lane: str | None
        :param rows: the pending rows the commit read, ``scope`` among their columns
        :ptype rows: Iterable[Mapping[str, Any]]
        :return: their keys, in the order read; empty when nothing was declared
        :rtype: list[str]
        """
        if self._owns is None:
            return []
        found = []
        for row in rows:
            owner = self._owns.owner(_held_scope(str(row["scope"])))
            if owner is not None and owner != lane:
                found.append(str(row["scope"]))
        return found

    def _laned(self) -> bool:
        """whether this table's writes take the lanes' counter: this writer declares lanes, or the table records one.

        :return: True when the commit epoch and the counter apply
        :rtype: bool
        """
        return bool(self._lanes) or (self._held is not None and bool(self._held.lanes))

    @property
    def table_name(self) -> str:
        """the epochs table's name: every replica hears its row messages when a write begins or commits."""
        return self._collection.table_name

    async def _bound_idle(self, conn: Any) -> None:
        """bound how long the caller's transaction may sit idle, when an idle timeout was given.

        :param conn: the caller's connection, its transaction open
        :ptype conn: Any
        :return: nothing
        :rtype: None
        """
        if self._idle_ms is not None:
            # an int this class computed; SET takes no parameters
            await conn.execute(f"SET LOCAL idle_in_transaction_session_timeout = {int(self._idle_ms)}")

    async def snapshot(self) -> EpochSnapshot:
        """every scope's epoch and the data's version, read from L3: whole at the first read, then only what changed.

        The module's "A reader reads only what changed": the answer is the one a whole read gives.

        Callers share reads: every caller arriving while a read is in flight takes the answer of the one read queued
        behind it, never a read of its own (WHY, 2026-11-28 local replay: each caller sent its own read behind
        ``_reading``, so during a write the copy follower's ``settled()``, the replica checks and per-state readers
        finished one L3 round trip after another, 0.1-0.45 s apart). The ordering rule: a caller only takes the answer
        of a read that STARTED after it called. The read in flight when it arrives may predate a commit the caller
        made or heard of (its own, or a peer's it learned of by any road), so it is never reused; the queued read
        starts once that one ends and answers everyone who joined before it started. An error reaches every caller
        sharing the read, and the next call queues a fresh one. A caller cancelled leaves the read to the others.

        :return: the snapshot
        :rtype: EpochSnapshot
        """
        queued = self._next
        # done before it started only when cancelled waiting (a loop shutting down): never hand that on
        if queued is None or queued.done():
            queued = self._next = asyncio.get_running_loop().create_task(
                self._snapshot_read(), name="scope epochs read"
            )
            # read here so a read whose every caller was cancelled never logs its error as never retrieved; each
            # caller still awaiting it gets the error itself
            queued.add_done_callback(_retrieved)
        return await asyncio.shield(queued)

    async def held(self) -> EpochSnapshot:
        """the writer's record of the scopes held pending, read by key: what a restarted writer's fold needs to know
        which writes committed which scopes (``DeltaFolds.start``'s ``scopes``), never every scope's row.

        Three keyed reads: every pending row (a scope's own, a lane's record writing, a lane's mark) through the pending
        partial index a keyset page at a time; then :data:`WHOLE` and each held scope's own row by the table's key. Rows
        read: the pending rows, plus one per held scope and one for :data:`WHOLE`; nothing grows with the scopes no write
        holds. The answer is :meth:`snapshot`'s for every held scope (its epoch, its holders, its lane's commit epochs,
        :attr:`EpochSnapshot.pending` and :attr:`EpochSnapshot.withheld`, the writes in progress) and the data's version;
        :attr:`EpochSnapshot.epochs` names the held scopes alone. Keeps nothing: a reader's :meth:`snapshot` is
        unchanged by it.

        WHY not :meth:`snapshot`: its first read in a process is the declared cold-start whole read of every scope's row,
        and a writer's fold starts at every holding of the write lease (reports' dev, 2026-12-13: 372 withheld marks
        among every state's scopes; the fold needs the 372, never the rest).

        :return: the held scopes' snapshot
        :rtype: EpochSnapshot
        """
        l3 = self._collection.required_l3_pool
        # the same pending-index read a commit makes (every lane's rows: the default lane's form)
        pending = await self._pending_rows(l3, _COLUMNS, lane=None)
        read = {str(row["scope"]) for row in pending}
        # each held scope's own row (its epoch), where only a lane's mark holds it, and the writer's record
        held = {
            _held_scope(key)
            for key in read
            if key != WHOLE and (not key.startswith(_LANE_PREFIX) or _lane_row(key)[1] is not None)
        }
        own = sorted(({WHOLE} | held) - read)
        rows = await read_keyed(l3, self.table_name, keys=KeyBatch(("scope",), [own]), columns=_COLUMNS)
        # the record first, as a whole read orders it: the snapshot reads each row in turn
        ordered = sorted([*(dict(row) for row in rows), *pending], key=lambda row: str(row["scope"]) != WHOLE)
        return _snapshot_of(ordered)

    async def _snapshot_read(self) -> EpochSnapshot:
        """the queued read: waits for the read in flight, then starts, and from then on a new caller queues the next.

        :return: the snapshot
        :rtype: EpochSnapshot
        """
        async with self._reading:
            # started: whoever joined so far called before this read began; a caller from here on queues the next
            self._next = None
            held = self._held
            why = "first"
            if held is not None:
                changed = await self._read_changed()
                distrust = self._distrust(held, changed)
                if distrust is None:
                    return self._merge(held, changed)
                if distrust in _REREAD_BY_KEY:
                    return await self._reread(held, changed)
                why = distrust
            return await whole_read(
                self._read_whole(why),
                kind="cold_start",
                reason="every scope's epoch is read once into a reader holding none (its first read), and again only when "
                "the table was emptied, replaced or restored behind the version held: no row held answers for it",
                ruling="Pace 2026-11-12: cold start fills read whole; coordinator 2026-11-12: a reset and a restore are one",
                proof="packages/core/tests/integration/test_scope_epochs_incremental.py::"
                "test_read_whole_is_reached_only_at_a_first_read_a_reset_or_a_restore",
                speed="packages/core/tests/integration/test_scope_epochs_incremental.py::test_read_whole_speed_at_real_size",
            )

    async def _read_whole(self, why: str) -> EpochSnapshot:
        """read every row, keep it, and answer its snapshot; counted by why.

        The version the next read reads past is read first, on its own: a commit landing while the rows page then
        moves its scopes past it, and the next read takes them.

        :param why: why the table is read whole (:data:`_WHOLE_READS`)
        :ptype why: str
        :return: the snapshot
        :rtype: EpochSnapshot
        """
        _WHOLE_READS.count(why, table=self._collection.table_name)
        l3 = self._collection.required_l3_pool
        record = await read_value(l3, self.table_name, by={"scope": WHOLE}, column="epoch")
        rows = await whole_read(
            read_l3_rows(l3, self._collection.table_name, _COLUMNS, ("scope",), page_size=self._page_size),
            kind="cold_start",
            reason="every scope's epoch is read once into a reader holding none (its first read), and again only when "
            "the table was emptied, replaced or restored behind the version held: no row held answers for it",
            ruling="Pace 2026-11-12: cold start fills read whole; coordinator 2026-11-12: a reset and a restore are one",
            proof="packages/core/tests/integration/test_scope_epochs_incremental.py::"
            "test_read_whole_is_reached_only_at_a_first_read_a_reset_or_a_restore",
            speed="packages/core/tests/integration/test_scope_epochs_incremental.py::test_read_whole_speed_at_real_size",
        )
        self._rows = frozen({str(row["scope"]): row for row in rows})
        self._since = int(record) if record is not None else 0
        self._held = _snapshot_of(rows)
        return self._held

    async def _read_changed(self) -> list[dict[str, Any]]:
        """the rows of what changed since the last read: :data:`WHOLE`, every pending scope, and every scope moved past it.

        One statement of three keyed legs (the module's "A reader reads only what changed"), each read through its
        own key: :data:`WHOLE` by the table's key, the pending scopes through their partial index in scope order, and
        the scopes moved past the version held through the epoch index in epoch order. Each scope leg stops at half a
        page, so the statement answers no more than a page (the rail answers at most ``L3_RAIL_ROW_CAP`` rows a
        statement and drops the rest without saying so). The legs are one snapshot, so a scope both pending and moved
        is the same row in both. A leg that filled its half (a change of perhaps more scopes than that) has both scope
        legs continued past the statement's last row of each, a keyset page a statement through the same indexes, the
        pending ones first: a scope a commit moves in between is then read moved by the epoch leg after, as one read
        paging through every changed scope took it. :data:`WHOLE` is kept from the first statement alone, so a commit landing after it moves its
        scopes past the version kept, and the next read takes them.

        WHY legs (d1, 2026-11-14): the one statement this was (``WHERE scope = '*' OR pending IS NOT NULL OR epoch >
        $since``) is an OR no index answers, so each read read every scope's row for the few a change names.

        :return: the rows, :data:`WHOLE`'s first; each scope once
        :rtype: list[dict[str, Any]]
        """
        l3 = self._collection.required_l3_pool
        since = int(self._since)
        columns = ", ".join(quote_identifier(column) for column in _COLUMNS)
        half = max(1, (self._page_size - 1) // 2)
        # the legs' columns written as they are named (scope_epochs_schema's), so the no-whole-reads rule reads each
        # leg's key and index as the database does
        found = await l3.fetch(
            f'(SELECT 0 AS "later", {columns} FROM {self._table} WHERE {self._key_column} = $1) '  # noqa: S608 - the owner's table name
            f'UNION ALL (SELECT 1 AS "later", {columns} FROM {self._table} WHERE "pending" IS NOT NULL '
            'ORDER BY "scope" LIMIT $3) '
            f'UNION ALL (SELECT 2 AS "later", {columns} FROM {self._table} WHERE "epoch" > $2 '
            f'AND {self._key_column} <> $1 ORDER BY "epoch", "scope" LIMIT $3)',
            WHOLE,
            since,
            half,
        )
        legs: list[list[Any]] = [[], [], []]
        for row in found:
            legs[int(row["later"])].append(row)
        if max(len(legs[1]), len(legs[2])) >= half:
            # each scope leg continued past the last row the statement read of it, never read again from its start
            # (both legs were read again whole, the statement's rows thrown away). The pending leg first,
            # then the epoch leg past its own cut even when it did not fill: a scope a commit moves in between leaves
            # the pending leg and is read moved by the epoch leg, as one read paging through every changed scope took
            # it. Past a place by the leading bound and its expansion, so YugabyteDB's range index seeks it as
            # PostgreSQL's does
            pending_past = (Fragment('t."scope" > $1', (str(legs[1][-1]["scope"]),)),) if legs[1] else ()
            epoch_past: tuple[Fragment, ...] = ()
            if legs[2]:
                cut_epoch, cut_scope = int(legs[2][-1]["epoch"]), str(legs[2][-1]["scope"])
                epoch_past = (
                    Fragment(
                        't."epoch" >= $1 AND (t."epoch" > $2 OR t."scope" > $3)', (cut_epoch, cut_epoch, cut_scope)
                    ),
                )
            legs[1] = legs[1] + await keyset_rows(
                l3,
                self.table_name,
                columns=_COLUMNS,
                by={},
                order=[Sort("scope")],
                page=self._page_size,
                where=[Fragment('t."pending" IS NOT NULL'), *pending_past],
            )
            legs[2] = legs[2] + await keyset_rows(
                l3,
                self.table_name,
                columns=_COLUMNS,
                by={},
                order=[Sort("epoch", cast="bigint"), Sort("scope")],
                page=self._page_size,
                where=[Fragment('t."epoch" > $1', (since,)), *epoch_past],
            )
        changed: dict[str, dict[str, Any]] = {}
        for leg, rows in enumerate(legs):
            for row in rows:
                named = str(row["scope"])
                if leg and named == WHOLE:
                    continue
                # a later leg's row is the later read of its scope
                changed[named] = {column: row[column] for column in _COLUMNS}
        return list(changed.values())

    def _distrust(self, held: EpochSnapshot, changed: list[dict[str, Any]]) -> str | None:
        """why the rows of a change cannot be merged into the rows held, or None when they can.

        :param held: the snapshot held
        :ptype held: EpochSnapshot
        :param changed: the rows :meth:`_read_changed` read
        :ptype changed: list[dict[str, Any]]
        :return: the why (:data:`_WHOLE_READS`, or :data:`_REREAD_BY_KEY`), or None
        :rtype: str | None
        """
        record = next((row for row in changed if str(row["scope"]) == WHOLE), None)
        kept = self._rows.get(WHOLE)
        if kept is not None and (record is None or _instant(record["date_created"]) != _instant(kept["date_created"])):
            return "reset"
        if kept is not None and record is not None and int(record["epoch"]) < int(kept["epoch"]):
            return "version_backwards"
        for row in changed:
            before = self._rows.get(str(row["scope"]))
            if before is not None and int(row["epoch"]) < int(before["epoch"]):
                return "epoch_backwards"
        read = {str(row["scope"]) for row in changed}
        if not set(held.holders) <= read:
            return "pending_lost"
        return None

    async def _reread(self, held: EpochSnapshot, changed: list[dict[str, Any]]) -> EpochSnapshot:
        """the snapshot when a change names scopes the rows held cannot be merged with: an epoch gone back, or a pending
        mark cleared without its epoch moving past the last read. Those scopes alone are read again, by key, and the
        snapshot built from the rows held, the change's and theirs: what a whole read answers, read by key.

        :param held: the snapshot held
        :ptype held: EpochSnapshot
        :param changed: the rows :meth:`_read_changed` read
        :ptype changed: list[dict[str, Any]]
        :return: the snapshot
        :rtype: EpochSnapshot
        """
        read = {str(row["scope"]) for row in changed}
        backwards = {
            str(row["scope"])
            for row in changed
            if (before := self._rows.get(str(row["scope"]))) is not None and int(row["epoch"]) < int(before["epoch"])
        }
        named = sorted(backwards | (set(held.holders) - read))
        again = await read_keyed(
            self._collection.required_l3_pool,
            self.table_name,
            keys=KeyBatch(("scope",), [list(named)]),
            columns=_COLUMNS,
        )
        found = {str(row["scope"]): dict(row) for row in again}
        rows = {**self._rows, **{str(row["scope"]): row for row in changed}}
        for scope in named:
            if scope in found:
                rows[scope] = found[scope]
            else:
                rows.pop(scope, None)
        self._rows = frozen(rows)
        record = self._rows.get(WHOLE)
        self._since = int(record["epoch"]) if record is not None else 0
        self._held = _snapshot_of(self._rows.values())
        return self._held

    def _merge(self, held: EpochSnapshot, changed: list[dict[str, Any]]) -> EpochSnapshot:
        """merge the rows of a change into the rows held, and answer the snapshot; the one held when nothing moved.

        :param held: the snapshot held
        :ptype held: EpochSnapshot
        :param changed: the rows :meth:`_read_changed` read, trusted
        :ptype changed: list[dict[str, Any]]
        :return: the snapshot
        :rtype: EpochSnapshot
        """
        record = next((row for row in changed if str(row["scope"]) == WHOLE), None)
        self._since = int(record["epoch"]) if record is not None else 0
        moved = [row for row in changed if self._rows.get(str(row["scope"])) != row]
        if not moved:
            return held
        self._rows = with_entries(self._rows, {str(row["scope"]): row for row in moved})
        self._held = _snapshot_of(moved, held)
        return self._held

    async def settled(self) -> EpochSnapshot | Unsettled:
        """the snapshot, or :class:`Unsettled` (which write, how long it has run, what it touched) while one is in progress.

        The :class:`Unsettled` names every scope's epoch and the scopes the write has touched, so a reader may
        read a scope the write has not touched while it runs (a touch commits with the write's first rows there).

        A write in progress whose writer is gone (its :class:`WriterLease` free) is abandoned first, and the
        snapshot read again.

        :return: the snapshot when no write is in progress
        :rtype: EpochSnapshot | Unsettled
        """
        snapshot = await self.snapshot()
        abandoned = False
        # each lane's write on its own lease (the module's "Lanes"): one lane abandoned leaves the other's standing
        for lane, version in sorted(snapshot.writes.items(), key=lambda write: write[1]):
            if await self._writer_gone(lane) and await self._abandon(version, lane=lane):
                abandoned = True
        if abandoned:
            snapshot = await self.snapshot()
        settled: EpochSnapshot | Unsettled = snapshot
        if snapshot.writing is not None:
            since = snapshot.writing_since
            seconds = None if since is None else round((datetime.now(UTC) - since).total_seconds(), 1)
            settled = Unsettled(
                f"write {snapshot.writing} in progress for {seconds} s",
                epochs=snapshot.epochs,
                pending=snapshot.pending,
                version=snapshot.version,
                holders=snapshot.holders,
                lane_epochs=snapshot.lane_epochs,
                writes=snapshot.writes,
                laned=self._laned(),
                withheld=snapshot.withheld,
            )
            stalled = seconds is not None and seconds > STALLED_WRITE_SECONDS
            # a write that began long ago and never committed is one that died: say so, with its age
            log.log(
                logging.WARNING if stalled else logging.INFO,
                "a write is in progress; readers keep what they hold"
                + (
                    "; it has run so long it has most likely died, and the next write supersedes it"
                    if stalled and self._writer is None
                    else "; it has run long, and its writer still holds its lease"
                    if stalled
                    else ""
                ),
                extra={
                    "extra_data": {
                        "table": self._collection.table_name,
                        "version": snapshot.writing,
                        "seconds": seconds,
                    }
                },
            )
        return settled

    async def _writer_gone(self, lane: str | None = None) -> bool:
        """whether the lease of ``lane``'s writers is free, so no writer writes it now; False without a lease, or when
        it cannot be read.

        :param lane: the lane (None the default one): its own lease when it has one, else the writers'
        :ptype lane: str | None
        :return: True only when the lease was read and is free
        :rtype: bool
        """
        writer = self._lease_of(lane)
        if writer is None:
            return False
        try:
            return await writer.lease.held(writer.key) is None
        except Exception as exc:  # a lease that cannot be read proves nothing about its writer: the write stands
            contain(exc, log=log, what="the writers' lease could not be read; the write in progress stands")
            return False

    def _lease_of(self, lane: str | None) -> WriterLease | None:
        """the lease ``lane``'s writers hold: its own when it has one, else the writers'.

        :param lane: the lane; None the default one
        :ptype lane: str | None
        :return: the lease, or None when none was given
        :rtype: WriterLease | None
        """
        return self._writers.get(lane, self._writer) if lane is not None else self._writer

    async def _abandon(self, version: int, *, lane: str | None = None) -> bool:
        """abandon write ``version`` of ``lane``, whose writer is gone: commit what it left, in a transaction of its own.

        The lane's record (:data:`WHOLE` for the default lane) is locked without waiting: a data transaction still open
        (of this write, or a ``begin`` racing) holds it, and then the writer is not provably gone and nothing is done.
        Under the lock the write must still be the lane's in progress; a later ``begin`` of it superseded it otherwise.
        Another lane's rows are never locked, read or moved.

        :param version: the write in progress
        :ptype version: int
        :param lane: its lane; None the default one
        :ptype lane: str | None
        :return: True when it was abandoned
        :rtype: bool
        """
        abandoned = False
        try:
            async with self._collection.required_l3_pool.acquire() as conn, CallerTransaction(conn):
                row = await read_row(
                    conn,
                    self.table_name,
                    by={"scope": WHOLE if lane is None else _lane_record(lane)},
                    columns=("writing",) if lane is None else ("writing", "pending"),
                    records=True,
                    lock=Lock.UPDATE_NOWAIT,
                )
                if row is not None and row["writing"] is not None and int(row["writing"]) == version:
                    await self._commit_left(
                        version, lane, row, conn=conn, why="its writer's lease is free, so no writer writes it"
                    )
                    abandoned = True
        except asyncpg.exceptions.LockNotAvailableError:
            # NOSILENT: logged at info; a data transaction still open holds the row, so its writer may yet write
            log.info(
                "a write whose writer's lease is free still has a transaction open; it is not abandoned",
                extra={"extra_data": {"table": self._collection.table_name, "version": version}},
            )
        return abandoned

    async def _commit_left(
        self, version: int, lane: str | None, record: Mapping[str, Any], *, conn: Any, why: str
    ) -> None:
        """abandon write ``version`` of ``lane`` in the caller's transaction, which holds the lane's record (``record``,
        as read under its lock): one begun withheld has every scope it touched withheld first (the module's "A write
        begun withheld"); then what it left is committed. A reader's abandon and a new holding's begin both abandon so.

        :param version: the write in progress, the record's ``writing``
        :ptype version: int
        :param lane: its lane; None the default one
        :ptype lane: str | None
        :param record: the lane's record as read, ``writing`` (and a lane's ``pending``) among its columns
        :ptype record: Mapping[str, Any]
        :param conn: the caller's connection, holding the record
        :ptype conn: Any
        :param why: why its writer is gone, for the log
        :ptype why: str
        :return: nothing
        :rtype: None
        """
        if lane is not None and _begun_withheld(record) == version:
            # begun withheld (the module's "A write begun withheld"): every scope it touched stays withheld, and the
            # commit below moves none of them
            await self._withhold_left(version, lane, conn=conn, why="abandoned")
        else:
            log.warning(
                "a write in progress is abandoned: "
                + why
                + "; the scopes it touched move to its version, and its writer, should it come back, is refused",
                extra={"extra_data": {"table": self._collection.table_name, "version": version, "lane": lane}},
            )
        await self.commit(version, (), conn=conn, lane=lane)

    async def abandon_own(self, version: int, *, conn: Any, lane: str) -> bool:
        """abandon this writer's own write ``version`` of ``lane`` now, under its lease, in the caller's transaction:
        the lane's record locked without waiting, then what the write left committed as a reader's abandon and a new
        holding's begin commit it (:meth:`_commit_left`: a write begun withheld has every scope its lane's marks hold
        withheld first, so no scope moves). The write leaves :attr:`in_flight_from`.

        WHY (reports' dev, 2026-12-13 05:41Z, the forecast loader waiting on itself): an LSF update died part way on an
        L3 statement timeout and the process stayed up. Its write stayed in progress until the lane's next begin, and
        the loader would not begin again until its copy caught up with that write's own commits, which a write in
        progress keeps held. Closed at once, its scopes are only withheld, and the writer's note lets those commits go
        (``WriterDrops``' "A scope a dead write withheld").

        The statements are those a supersede and a reader's abandon already send (a keyed lock of one record, the
        lane's own marks through the pending index, the commit's), so old and new pods roll side by side. Asked again
        for a write no longer in progress (a retry after an L3 failure, or after another begin or abandon closed it), it
        changes nothing.

        :param version: the write, as :meth:`begin` answered it
        :ptype version: int
        :param conn: the caller's connection, its transaction opened by ``CallerTransaction``; commit it to make the
            abandon stick
        :ptype conn: Any
        :param lane: the write's lane, one this writer declared
        :ptype lane: str
        :return: True when it abandoned the write; False when the write was no longer the lane's in progress (nothing
            changed)
        :rtype: bool
        :raises EpochRecordBusyError: when a data transaction of the write, or a racing ``begin``, holds the lane's
            record (refused at once, never waited on)
        :raises ValueError: when ``lane`` is not one this writer declared
        """
        if lane not in self._lanes:
            raise ValueError(f"lane {lane!r} was not declared (ScopeEpochs(lanes=...) declares {sorted(self._lanes)})")
        CallerTransaction.join(conn, writer="ScopeEpochs.abandon_own")
        await self._bound_idle(conn)
        try:
            record = await read_row(
                conn,
                self.table_name,
                by={"scope": _lane_record(lane)},
                columns=("writing", "pending"),
                records=True,
                lock=Lock.UPDATE_NOWAIT,
            )
        except asyncpg.exceptions.LockNotAvailableError as exc:
            # the one type a refused NOWAIT arrives as, on a direct pool and through the L3 broker alike
            raise EpochRecordBusyError(
                f"{self._collection.table_name}: a data transaction of write {version}, or a racing begin, holds the "
                f"record of lane {lane}; the write cannot be abandoned until it ends"
            ) from exc
        if record is None or record["writing"] is None or int(record["writing"]) != version:
            # closed already: committed, superseded, or abandoned by an earlier call
            if self._open.get(lane) == version:
                self._open = frozen({held: begun for held, begun in self._open.items() if held != lane})
            return False
        await self._commit_left(version, lane, record, conn=conn, why="its own writer abandoned it")
        return True

    async def begin(self, *, conn: Any, lane: str | None = None, withheld: bool = False) -> int:
        """take the next version for a write, and record the write as in progress.

        Under the row's lock, taken without waiting: a ``begin`` racing another, or behind a data
        transaction still open, is refused at once, so two writes never share a number. The latest
        supersedes any write still in progress (only it may commit); one this writer did not begin, under the writers'
        lease, it abandons first (the module's "A new holding clears the write the holding before it left"). The number
        is above both
        the last committed version and any write begun before, so no number a partial write may have
        stamped rows with is used again. Commit the caller's transaction before the write's first
        data row: until then a reader cannot tell the write has begun.

        A lane's (the module's "Lanes") locks its own record without waiting, so it supersedes, and is refused behind,
        its own lane's writes alone; its number comes from the lanes' one counter, :data:`WHOLE`'s ``issued``, taken
        in this short transaction (it waits at most for another ``begin`` or commit to end, never for a write).

        :param conn: the caller's connection, its transaction opened by ``CallerTransaction``
        :ptype conn: Any
        :param lane: the lane, as this writer declared it; None for the default lane
        :ptype lane: str | None
        :param withheld: begin the write withheld (the module's "A write begun withheld"): its scopes move only at its
            own commit, never at an abandon of it or at the commit of a later write that supersedes it
        :ptype withheld: bool
        :return: the write's version
        :rtype: int
        :raises EpochRecordBusyError: when a data transaction of an earlier write (of the lane), or a racing
            ``begin``, holds its record (refused at once, never waited on)
        :raises ValueError: when ``lane`` is not one this writer declared, or a write of the default lane is begun
            withheld
        :raises LaneOwnershipError: when ``lane`` is declared to begin withheld (``owns``) and ``withheld`` is False;
            refused before anything is sent
        :raises _LanesNeedIssuedError: when the table lacks the lanes' ``issued`` column
        """
        if lane is not None and lane not in self._lanes:
            raise ValueError(f"lane {lane!r} was not declared (ScopeEpochs(lanes=...) declares {sorted(self._lanes)})")
        if withheld and lane is None:
            raise ValueError("a write begun withheld names its lane: the default lane's record holds no mark of it")
        if not withheld and self._owns is not None and lane in self._owns.withheld:
            raise LaneOwnershipError(
                f"{self._collection.table_name}: every write of lane {lane!r} is begun withheld "
                "(ScopeEpochs(owns=LaneOwnership(withheld=...))); begin it with withheld=True",
                lane=lane,
            )
        transaction = CallerTransaction.join(conn, writer="ScopeEpochs.begin")
        await self._bound_idle(conn)
        record = WHOLE if lane is None else _lane_record(lane)
        try:
            # the record's lock, taken without waiting: a data transaction left open by a stale writer
            # holds it, and waiting on it would stall this write for as long as that one hangs. A lane's record also
            # says whether the write it supersedes was begun withheld (the module's "A write begun withheld")
            held = await read_row(
                conn,
                self.table_name,
                by={"scope": record},
                columns=("writing",) if lane is None else ("writing", "pending"),
                records=True,
                lock=Lock.UPDATE_NOWAIT,
            )
        except asyncpg.exceptions.LockNotAvailableError as exc:
            # the one type a refused NOWAIT arrives as, on a direct pool and through the L3 broker alike
            raise EpochRecordBusyError(
                f"{self._collection.table_name}: a data transaction of an earlier write, or a racing begin, "
                f"holds the version row{'' if lane is None else f' of lane {lane}'}; no write may begin until it ends"
            ) from exc
        superseded = _begun_withheld(held)
        left = None if held is None or held["writing"] is None else int(held["writing"])
        if left is not None and left != self._open.get(lane) and self._lease_of(lane) is not None:
            # a write in progress this writer did not begin, met under the lease every writer holds from before its
            # begin: the holding that began it is gone (the module's "A new holding clears the write the holding before
            # it left"), so it is abandoned here as a reader abandons one whose lease is free
            await self._commit_left(
                left,
                lane,
                held,
                conn=conn,
                why="a writer holding the writers' lease began this lane and did not begin it, so its holding is gone",
            )
        elif lane is not None and superseded is not None:
            await self._withhold_left(superseded, lane, conn=conn, why="superseded")
        if lane is None and not self._laned():
            row = await conn.fetchrow(
                f"INSERT INTO {self._table} (scope, epoch, writing, date_created, date_updated) "  # noqa: S608 - the owner's table name
                "VALUES ($1, 0, 1, now(), now()) "
                "ON CONFLICT (scope) DO UPDATE SET "
                f"writing = GREATEST({self._table}.epoch, COALESCE({self._table}.writing, 0)) + 1, date_updated = now() "
                "RETURNING writing, last_epoch",
                WHOLE,
            )
            version = int(row["writing"])
        else:
            version, settled = await self._issue(lane, conn=conn, withheld=withheld)
            row = {"last_epoch": settled}
        transaction.enroll(self._collection, WHOLE)
        if lane is not None:
            transaction.enroll(self._collection, record)
        self._open = with_entries(self._open, {lane: version})
        await self._observe_last_epochs(row["last_epoch"], conn=conn, lane=lane)
        log.info(
            "write begun",
            extra={
                "extra_data": {
                    "table": self._collection.table_name,
                    "version": version,
                    "lane": lane,
                    **({"withheld": True} if withheld else {}),
                }
            },
        )
        return version

    async def _issue(self, lane: str | None, *, conn: Any, withheld: bool = False) -> tuple[int, int | None]:
        """take the next number from the lanes' counter and record it as ``lane``'s write in progress.

        The number is above the last commit epoch, every write in progress of the default lane and every number issued:
        every lane's versions strictly increase together.

        :param lane: the lane; None for the default lane of a table that has lanes
        :ptype lane: str | None
        :param conn: the caller's connection, holding the lane's record
        :ptype conn: Any
        :param withheld: the write is begun withheld: its record's ``pending`` is its version negated
        :ptype withheld: bool
        :return: the version, and :data:`WHOLE`'s ``last_epoch``
        :rtype: tuple[int, int | None]
        :raises _LanesNeedIssuedError: when the table lacks the ``issued`` column
        """
        t = self._table
        nxt = f"GREATEST({t}.epoch, COALESCE({t}.writing, 0), COALESCE({t}.issued, 0)) + 1"
        try:
            row = await conn.fetchrow(
                f"INSERT INTO {t} (scope, epoch, writing, issued, date_created, date_updated) "  # noqa: S608 - the owner's table name
                f"VALUES ($1, 0, $2, 1, now(), now()) ON CONFLICT (scope) DO UPDATE SET issued = {nxt}, "
                + (f"writing = {nxt}, " if lane is None else "")
                + "date_updated = now() RETURNING issued, last_epoch",
                WHOLE,
                1 if lane is None else None,
            )
        except asyncpg.exceptions.UndefinedColumnError as exc:
            raise _LanesNeedIssuedError(
                f"{self._collection.table_name} has no column issued, the lanes' counter: declare the table from "
                "scope_epochs_schema (it declares issued BIGINT NULL) so the owner's declared tables add it "
                "(ALTER TABLE ... ADD COLUMN IF NOT EXISTS issued BIGINT) before a writer declares lanes"
            ) from exc
        version = int(row["issued"])
        if lane is not None and withheld:
            # the record's pending is the version negated: a reader's abandon, and the next begin, read it so (the
            # module's "A write begun withheld"); still not NULL, so a reader finds the record through its pending index
            await conn.execute(
                f"INSERT INTO {t} (scope, epoch, writing, pending, date_created, date_updated) "  # noqa: S608 - the owner's table name
                "VALUES ($1, 0, $2, -$2::bigint, now(), now()) "
                "ON CONFLICT (scope) DO UPDATE SET writing = $2, pending = -$2::bigint, date_updated = now()",
                _lane_record(lane),
                version,
            )
        elif lane is not None:
            await conn.execute(
                f"INSERT INTO {t} (scope, epoch, writing, pending, date_created, date_updated) "  # noqa: S608 - the owner's table name
                "VALUES ($1, 0, $2, $2, now(), now()) "
                "ON CONFLICT (scope) DO UPDATE SET writing = $2, pending = $2, date_updated = now()",
                _lane_record(lane),
                version,
            )
        return version, None if row["last_epoch"] is None else int(row["last_epoch"])

    async def fresh_version(self, *, conn: Any) -> FreshVersion:
        """take the next number from the lanes' counter with no data change (the module's "A fresh number with no data
        change"): one keyed statement on :data:`WHOLE`, moving its ``issued`` alone.

        :param conn: the caller's connection, its transaction opened by ``CallerTransaction``; commit it before the
            number is used, so every later ``begin`` and commit sees it taken
        :ptype conn: Any
        :return: the number, and the data's version as the take found it
        :rtype: FreshVersion
        :raises FreshVersionRefusedError: when no write of the table has ever taken the lanes' counter
        :raises _LanesNeedIssuedError: when the table lacks the lanes' ``issued`` column
        """
        CallerTransaction.join(conn, writer="ScopeEpochs.fresh_version")
        await self._bound_idle(conn)
        t = self._table
        nxt = f"GREATEST({t}.epoch, COALESCE({t}.writing, 0), {t}.issued) + 1"
        try:
            # WHY nothing enrolled: nothing a reader reads moved (``epoch``, ``writing`` and ``pending`` are as they
            # were), so no row message is sent and no reader is woken; the counter is read only by ``begin`` and commit
            row = await conn.fetchrow(
                f"UPDATE {t} SET issued = {nxt}, date_updated = now() "  # noqa: S608 - the owner's table name
                f"WHERE {self._key_column} = $1 AND issued IS NOT NULL RETURNING issued, epoch",
                WHOLE,
            )
        except asyncpg.exceptions.UndefinedColumnError as exc:
            raise _LanesNeedIssuedError(
                f"{self._collection.table_name} has no column issued, the lanes' counter: declare the table from "
                "scope_epochs_schema (it declares issued BIGINT NULL) before a fresh version is taken"
            ) from exc
        if row is None:
            raise FreshVersionRefusedError(
                f"{self._collection.table_name}: no write has taken the lanes' counter, so a write of the default lane "
                "alone would take its next number without it; a fresh version is taken only on a table its writers "
                "write in lanes (ScopeEpochs(lanes=...))"
            )
        taken = FreshVersion(version=int(row["issued"]), committed=int(row["epoch"]))
        log.info(
            "fresh version taken, no data change",
            extra={
                "extra_data": {
                    "table": self._collection.table_name,
                    "version": taken.version,
                    "committed": taken.committed,
                }
            },
        )
        return taken

    async def _observe_last_epochs(self, settled: int | None, *, conn: Any, lane: str | None = None) -> None:
        """move this process's clock past the highest row epoch any earlier write left (the module's "Newest-wins across
        writers"): :data:`WHOLE`'s ``last_epoch`` (``settled``), and every pending scope's, read a keyset page at a time
        through their partial index; a lane's, its own marks' alone (its other lanes are this process's, on its clock).

        :param settled: :data:`WHOLE`'s ``last_epoch``, as ``begin`` read it under the row's lock; None when none
        :ptype settled: int | None
        :param conn: the caller's connection, holding :data:`WHOLE`'s lock
        :ptype conn: Any
        :param lane: the lane beginning; None the default one
        :ptype lane: str | None
        :return: nothing
        :rtype: None
        """
        pending = await self._pending_rows(conn, ("scope", "last_epoch"), lane=lane)
        highest = _highest_last_epoch(pending, settled)
        if highest is not None:
            observe_epoch(highest)

    async def _pending_rows(self, conn: Any, columns: tuple[str, ...], *, lane: str | None) -> list[dict[str, Any]]:
        """the pending rows a write of ``lane`` reads, a keyset page at a time through their partial index: every
        pending row for the default lane, a lane's own marks alone (a code-point range of their keys).

        :param conn: the caller's connection
        :ptype conn: Any
        :param columns: the columns to read, ``scope`` among them
        :ptype columns: tuple[str, ...]
        :param lane: the lane; None the default one
        :ptype lane: str | None
        :return: the rows
        :rtype: list[dict[str, Any]]
        """
        if lane is None:
            return await keyset_rows(
                conn,
                self.table_name,
                columns=columns,
                by={},
                order=[Sort("scope")],
                page=DEFAULT_PAGE_SIZE,
                where=[Fragment('t."pending" IS NOT NULL')],
            )
        # the marks' range: every key led by "*lane:<name>|", in code-point order (prefix_conditions: COLLATE "C").
        # WHY not bare bounds (2026-11-28): in a linguistic collation (PostgreSQL's default en_US.utf8)
        # '*lane:ap|state:TX' < '*lane:ap}' is false, so a commit found none of its lane's marks and moved nothing
        # (the YugabyteDB test database orders scopes in code points, where the bare range held). Where the column's
        # collation is not C the range is a filter over the pending partial index's rows, never the table's
        marks, bounds = prefix_conditions({"scope": _lane_mark(lane, "")}, alias="t")
        return await keyset_rows(
            conn,
            self.table_name,
            columns=columns,
            by={},
            order=[Sort("scope")],
            page=DEFAULT_PAGE_SIZE,
            where=[
                Fragment('t."pending" IS NOT NULL'),
                Fragment(" AND ".join(marks), tuple(bounds)),
            ],
        )

    async def _withhold_left(self, version: int, lane: str, *, conn: Any, why: str) -> None:
        """withhold every scope ``lane``'s marks hold pending, for write ``version`` begun withheld whose writer is gone
        (the module's "A write begun withheld"): each mark's ``pending`` set to the version negated, as a commit's
        withhold sets it, in the caller's transaction, which holds the lane's record. A scope withheld already keeps its
        mark.

        :param version: the write begun withheld
        :ptype version: int
        :param lane: its lane
        :ptype lane: str
        :param conn: the caller's connection, holding the lane's record
        :ptype conn: Any
        :param why: ``abandoned`` (a reader's settle) or ``superseded`` (the lane's next begin), for the log
        :ptype why: str
        :return: nothing
        :rtype: None
        """
        transaction = CallerTransaction.join(
            conn, writer="ScopeEpochs.begin" if why == "superseded" else "ScopeEpochs.commit"
        )
        rows = await self._pending_rows(conn, ("scope", "pending"), lane=lane)
        marks = [str(row["scope"]) for row in rows if int(row["pending"]) > 0]
        for start in range(0, len(marks), _TOUCH_BATCH):
            await conn.execute(
                f"UPDATE {self._table} SET pending = -$1::bigint, date_updated = now() "  # noqa: S608 - the owner's table name
                "WHERE pending > 0 AND scope = ANY($2::text[])",
                version,
                marks[start : start + _TOUCH_BATCH],
            )
        for mark in marks:
            transaction.enroll(self._collection, mark)
        log.warning(
            "a write begun withheld is "
            + why
            + ": its writer is gone, and every scope it touched stays withheld; readers keep what they hold until a "
            "later write touches each and commits",
            extra={
                "extra_data": {
                    "table": self._collection.table_name,
                    "version": version,
                    "lane": lane,
                    "withheld": len(marks),
                    "examples": [_held_scope(mark) for mark in marks[:10]],
                }
            },
        )

    async def _raise_last_epoch(self, conn: Any, scopes: list[str], s_max: int) -> None:
        """record ``s_max`` as ``last_epoch`` on ``scopes``, never lowering it: a step run just before the COMMIT of a
        transaction that stamped row epochs (``CallerTransaction.before_commit``), on rows the transaction already holds.

        :param conn: the transaction's connection
        :ptype conn: Any
        :param scopes: the scopes, distinct; :data:`WHOLE` only from a commit, which holds its row
        :ptype scopes: list[str]
        :param s_max: the highest row epoch the transaction stamped
        :ptype s_max: int
        :return: nothing
        :rtype: None
        """
        for start in range(0, len(scopes), _TOUCH_BATCH):
            await conn.execute(
                f"UPDATE {self._table} SET last_epoch = GREATEST(COALESCE(last_epoch, 0), $1::bigint) "  # noqa: S608 - the owner's table name
                "WHERE scope = ANY($2::text[])",
                s_max,
                scopes[start : start + _TOUCH_BATCH],
            )

    async def touch(self, version: int, scopes: Iterable[str], *, conn: Any, lane: str | None = None) -> None:
        """record, in the transaction of a data write, that the write changed ``scopes``.

        Fenced as :meth:`commit` is: in the same transaction, the write must still be the one in
        progress, or this raises and the caller's data transaction rolls back with it. So a writer
        whose lease lapsed, and was followed by another that committed, cannot land rows under a
        scope's epoch that will never move for them. The fence holds the version row's share lock
        until the data transaction ends, so no later write can begin, and this write cannot commit, in
        between; the write's other data transactions share it and run alongside.

        The next commit moves every touched scope, whichever write touched it: a write that dies
        after committing some of its rows leaves them covered by the next write's epochs.

        :param version: the write's version
        :ptype version: int
        :param scopes: the scopes the data write changed
        :ptype scopes: Iterable[str]
        :param conn: the data write's connection, its transaction opened by ``CallerTransaction``
        :ptype conn: Any
        :param lane: the write's lane (the module's "Lanes"): the fence is its record, the marks its own, and the
            transaction's stamps raise ``last_epoch`` on its marks; None for the default lane
        :ptype lane: str | None
        :return: nothing
        :rtype: None
        :raises ValueError: when ``version`` is no longer the write in progress (of its lane), a scope is
            :data:`WHOLE` or a lane's row, or the transaction already took another lane's turn
        :raises LaneOwnershipError: when a scope's family is another lane's (``owns``); refused before anything is sent
        """
        named = _named(scopes)
        self._refuse_owned_elsewhere(lane, named)
        transaction = CallerTransaction.join(conn, writer="ScopeEpochs.touch")
        if lane is not None:
            # before the fence: a transaction's stamps land on one lane's marks, so it takes one lane's turn
            transaction.take_lane(self.table_name, _lane_mark(lane, ""))
        await self._bound_idle(conn)
        # the row's share lock, held to the end of the data transaction: it conflicts with begin's
        # FOR UPDATE NOWAIT and commit's UPDATE, not with this write's other data transactions (a lane's: its own
        # record, so the other lane's begin and commit never wait on it)
        fenced = await read_row(
            conn,
            self.table_name,
            by={"scope": WHOLE if lane is None else _lane_record(lane), "writing": version},
            columns=("writing",),
            records=True,
            lock=Lock.SHARE,
        )
        if fenced is None:
            raise ValueError(
                f"write {version} is no longer in progress (a later write began); its data write is refused"
            )
        # the transaction's delta files are named by this version (decision 53): a full then covers them exactly
        transaction.note_write_version(version)
        await self._mark_pending(version, named, conn=conn, lane=lane)
        # the highest row epoch the transaction stamps, on the scopes it touched, just before its COMMIT: the next
        # writer's begin moves its clock past it (the module's "Newest-wins across writers"). Named to the transaction's
        # one touch, which the store also hands the scopes its rows name (stamped_send): a scope both name is one
        # index entry, and one the writer leaves out here is still touched
        transaction.touch_scopes(self.table_name, named)

    async def _mark_pending(self, version: int, scopes: list[str], *, conn: Any, lane: str | None = None) -> None:
        """mark ``scopes`` pending on the caller's transaction, a batch of statements at a time: their own rows for the
        default lane, a lane's marks of them for a lane.

        :param version: the write's version
        :ptype version: int
        :param scopes: the scopes, distinct, :data:`WHOLE` excluded
        :ptype scopes: list[str]
        :param conn: the caller's connection
        :ptype conn: Any
        :param lane: the lane; None the default one
        :ptype lane: str | None
        :return: nothing
        :rtype: None
        """
        transaction = CallerTransaction.join(conn, writer="ScopeEpochs.touch")
        keys = scopes if lane is None else [_lane_mark(lane, scope) for scope in scopes]
        for start in range(0, len(keys), _TOUCH_BATCH):
            batch = keys[start : start + _TOUCH_BATCH]
            values = ", ".join(f"(${index + 2}, 0, $1, now(), now())" for index in range(len(batch)))
            await conn.execute(
                f"INSERT INTO {self._table} (scope, epoch, pending, date_created, date_updated) "  # noqa: S608 - the owner's table name
                f"VALUES {values} "
                f"ON CONFLICT (scope) DO UPDATE SET pending = GREATEST(COALESCE({self._table}.pending, 0), $1)",
                version,
                *batch,
            )
        for key in keys:
            transaction.enroll(self._collection, key)
        # the transaction's commit names them: a keys-unknown record of a table it wrote names the states it touched,
        # so a lost delta file of a commit too big to list is recovered by those states (decision 31)
        transaction.note_scopes(scopes)

    async def commit(
        self,
        version: int,
        scopes: Iterable[str],
        *,
        conn: Any,
        withheld: Iterable[str] = (),
        lane: str | None = None,
        release_from: Iterable[str] = (),
    ) -> CommittedEpoch:
        """record the write as committed and move every scope it changed, or touched before, to its commit epoch --
        except the scopes withheld, and those an earlier commit withheld that no write touched since, which stay pending.

        In the caller's transaction, with the write's last data write or after it commits; never
        before. Refused, and nothing moves (raise inside the transaction to roll it back), when
        ``version`` is no longer the write in progress or a scope to move is already at or past it.

        The commit epoch is ``version`` itself unless another lane's ``begin`` took a number since, when it is the next
        number (the module's "Lanes"): the default lane of a table without lanes always commits at its version. A
        lane's commit moves only the scopes its own marks name; every other lane's write, marks and scopes stand.

        :param version: the write's version, as :meth:`begin` answered it
        :ptype version: int
        :param scopes: scopes the write changed and did not :meth:`touch`
        :ptype scopes: Iterable[str]
        :param conn: the caller's connection, its transaction opened by ``CallerTransaction``
        :ptype conn: Any
        :param withheld: scopes whose rows the write left part way (the module's "A commit may withhold scopes"):
            each one pending stays pending, its epoch unmoved, until a later write touches it and commits it; one
            not pending is nothing to withhold
        :ptype withheld: Iterable[str]
        :param lane: the write's lane; None for the default lane
        :ptype lane: str | None
        :param release_from: other lanes whose withheld mark of a scope this lane's commit moves is moved with it (the
            module's "A family of scopes moved to one lane"); none for a commit of the default lane
        :ptype release_from: Iterable[str]
        :return: the commit epoch: the epoch the moved scopes and the data's version now carry, the commit's term; an
            ``int`` that also names the scopes it moved (:class:`CommittedEpoch`), for ``DeltaFolds.settled``
        :rtype: CommittedEpoch
        :raises ValueError: when ``version`` is not the write in progress (of its lane), a scope is :data:`WHOLE` or a
            lane's row, a scope is both named and withheld, or a scope to move is already at or past the commit epoch
        :raises LaneOwnershipError: when a scope named is of a family another lane owns (``owns``); refused before
            anything is sent
        """
        transaction = CallerTransaction.join(conn, writer="ScopeEpochs.commit")
        named = _named(scopes)
        self._refuse_owned_elsewhere(lane, named)
        holding = frozenset(_named(withheld))
        both = sorted(holding.intersection(named))[:5]
        if both:
            raise ValueError(f"commit of version {version} refused: {both} are both named to move and withheld")
        laned = lane is not None or self._laned()
        record = WHOLE if lane is None else _lane_record(lane)
        # the fence: clears the marker only while this write is still the one in progress (of its lane)
        if not laned:
            fenced = await conn.fetchrow(
                f"UPDATE {self._table} SET previous_epoch = epoch, epoch = $1, writing = NULL, "  # noqa: S608 - the owner's table name
                f"date_updated = now() WHERE {self._key_column} = $2 AND writing = $1 RETURNING epoch",
                version,
                WHOLE,
            )
        elif lane is None:
            fenced = await conn.fetchrow(
                f"UPDATE {self._table} SET {self._commit_epoch_sets()}, writing = NULL, date_updated = now() "  # noqa: S608 - the owner's table name
                f"WHERE {self._key_column} = $2 AND writing = $1 RETURNING epoch",
                version,
                WHOLE,
            )
        else:
            fenced = await conn.fetchrow(
                f"UPDATE {self._table} SET writing = NULL, pending = NULL, date_updated = now() "  # noqa: S608 - the owner's table name
                f"WHERE {self._key_column} = $2 AND writing = $1 RETURNING scope",
                version,
                record,
            )
            if fenced is not None:
                # the lanes' counter, in this short transaction: the data's version moves to the commit epoch
                fenced = await conn.fetchrow(
                    f"UPDATE {self._table} SET {self._commit_epoch_sets()}, date_updated = now() "  # noqa: S608 - the owner's table name
                    f"WHERE {self._key_column} = $2 RETURNING epoch",
                    version,
                    WHOLE,
                )
        if fenced is None:
            raise ValueError(
                f"commit of version {version} refused: it is not the write in progress (a later write "
                "began, or this one never did); nothing moved"
            )
        # the default lane of a table without lanes commits at its version, as it always did
        epoch = int(fenced["epoch"]) if laned else version
        transaction.enroll(self._collection, WHOLE)
        if lane is not None:
            transaction.enroll(self._collection, record)
        await self._mark_pending(version, named, conn=conn, lane=lane)
        # the pending scopes, read first in pages through their partial index under the rail's row cap: an UPDATE ...
        # RETURNING of them answers one row a scope, which a write of more scopes than the cap (cobalt prod moved 531
        # in one write, 2026-11-07) would have cut without saying so, and the scopes past the cut would never be
        # enrolled. Their epochs come with them: one read, where a look for any already at or past the version was a
        # second (WHY d1, 2026-11-14: both read every scope's row before the partial index). WHOLE is never pending
        # (a touch refuses it), and is left out should a hand have marked it. A lane reads its own marks alone; the
        # default lane of a table with lanes leaves the lanes' rows to them
        rows = await self._pending_rows(conn, ("scope", "epoch", "pending", "last_epoch"), lane=lane)
        if lane is None and laned:
            rows = [row for row in rows if not str(row["scope"]).startswith(_LANE_PREFIX)]
        # every pending scope's last_epoch folds into WHOLE's, which this transaction holds (the fence above), and so
        # does the highest stamp this transaction itself writes, just before its COMMIT: a begin reads WHOLE's and the
        # scopes still pending (the module's "Newest-wins across writers")
        folded = _highest_last_epoch(rows, None)
        if folded is not None:
            await self._raise_last_epoch(conn, [WHOLE], folded)
        transaction.before_commit(lambda on, s_max: self._raise_last_epoch(on, [WHOLE], s_max))
        # a negative pending is a scope an earlier commit withheld and no write has touched since: it stays withheld
        touched = [row for row in rows if str(row["scope"]) != WHOLE and int(row["pending"]) > 0]
        elsewhere = self._owned_elsewhere(lane, touched)
        if elsewhere:
            # an older writer's mark on this lane of a scope another lane owns (the module's "Lanes own scope
            # families"): withheld at its own write's version, never moved, from the rows already read
            await self._withhold_owned_elsewhere(version, lane, elsewhere, conn=conn)
            left = frozenset(elsewhere)
            touched = [row for row in touched if str(row["scope"]) not in left]
        if lane is not None:
            # a lane's mark pending by a write begun withheld whose writer is gone (its marks withheld by its abandon or
            # the next begin: the module's "A write begun withheld"), touched by a load of it that landed after the
            # withhold, stays withheld: never moved by another write's commit
            gone = {-int(row["pending"]) for row in rows if int(row["pending"]) < 0}
            late = {
                str(row["scope"]) for row in touched if int(row["pending"]) != version and int(row["pending"]) in gone
            }
            holding = holding | {_held_scope(mark) for mark in late}
        pending = [row for row in touched if _held_scope(str(row["scope"])) not in holding]
        behind = [str(row["scope"]) for row in pending if int(row["epoch"]) >= epoch][:5]
        if behind:
            raise ValueError(f"commit of version {version} refused: {behind} are already at or past it")
        moved = [str(row["scope"]) for row in pending]
        kept = [str(row["scope"]) for row in touched if _held_scope(str(row["scope"])) in holding]
        if kept:
            # withheld: the mark is the version negated (the module's why), its epoch unmoved; a later touch overwrites
            # it with that write's version, and that write's commit moves it
            await conn.execute(
                f"UPDATE {self._table} SET pending = -$1::bigint, date_updated = now() "  # noqa: S608 - the owner's table name
                "WHERE pending > 0 AND scope <> $2 AND scope = ANY($3::text[])",
                version,
                WHOLE,
                kept,
            )
            for scope in kept:
                transaction.enroll(self._collection, scope)
        if lane is None:
            # only the scopes read: whatever else is pending by the UPDATE stays pending for the next commit, never
            # moved unenrolled (the fence keeps a touch out until this transaction ends; this holds the commit to what
            # it read)
            await conn.execute(
                f"UPDATE {self._table} SET previous_epoch = NULLIF(epoch, 0), epoch = $1, pending = NULL, "  # noqa: S608 - the owner's table name
                "date_updated = now() WHERE pending IS NOT NULL AND scope <> $2 AND scope = ANY($3::text[])",
                epoch,
                WHOLE,
                moved,
            )
        else:
            await self._move_lane(epoch, record, moved, conn=conn)
            others = sorted(frozenset(release_from) - {lane})
            if others and moved:
                await self._release_other_lanes(epoch, others, [_held_scope(mark) for mark in moved], conn=conn)
        for scope in moved:
            transaction.enroll(self._collection, scope)
        if self._open.get(lane) == version:
            self._open = frozen({held: begun for held, begun in self._open.items() if held != lane})
        log.info(
            "write committed and its scopes' epochs moved",
            extra={
                "extra_data": {
                    "table": self._collection.table_name,
                    "version": version,
                    "epoch": epoch,
                    "lane": lane,
                    "scopes": len(moved),
                    "withheld": kept[:20],
                }
            },
        )
        # the scopes moved, from the rows already read (a lane's marks by the scope each holds): never a read more
        return CommittedEpoch(epoch, (_held_scope(scope) for scope in moved))

    async def _withhold_owned_elsewhere(self, version: int, lane: str | None, keys: list[str], *, conn: Any) -> None:
        """withhold, in a commit's transaction, the pending rows ``keys`` of ``lane`` that hold a scope another lane
        owns, each at its own write's version (``pending`` negated), never at the committing one (the module's "Lanes
        own scope families": why the mark's own version). One keyed statement a batch; the rows were read by the commit.

        :param version: the committing write, for the log
        :ptype version: int
        :param lane: the committing lane; None the default one
        :ptype lane: str | None
        :param keys: the rows' keys (a lane's marks, or the default lane's scopes' own rows)
        :ptype keys: list[str]
        :param conn: the commit's connection
        :ptype conn: Any
        :return: nothing
        :rtype: None
        """
        transaction = CallerTransaction.join(conn, writer="ScopeEpochs.commit")
        for start in range(0, len(keys), _TOUCH_BATCH):
            await conn.execute(
                f"UPDATE {self._table} SET pending = -pending, date_updated = now() "  # noqa: S608 - the owner's table name
                "WHERE pending > 0 AND scope <> $1 AND scope = ANY($2::text[])",
                WHOLE,
                keys[start : start + _TOUCH_BATCH],
            )
        for key in keys:
            transaction.enroll(self._collection, key)
        log.warning(
            "a commit withheld marks an older writer left on its lane of scopes another lane owns: they stay out until "
            "the owning lane writes each scope and commits it",
            extra={
                "extra_data": {
                    "table": self._collection.table_name,
                    "version": version,
                    "lane": lane,
                    "withheld": len(keys),
                    "examples": keys[:10],
                }
            },
        )

    def _commit_epoch_sets(self) -> str:
        """the SET clause taking a commit's epoch from the lanes' counter, ``$1`` the write's version: the version when
        no ``begin`` took a number since (``issued`` is still it), else the next number, which ``issued`` then holds.
        WHY: the module's "Lanes" (a later-begun lane may commit first).

        :return: the clause
        :rtype: str
        """
        epoch = "CASE WHEN COALESCE(issued, 0) <= $1 THEN $1 ELSE issued + 1 END"
        return f"previous_epoch = epoch, epoch = {epoch}, issued = {epoch}"

    async def _move_lane(self, epoch: int, record: str, marks: list[str], *, conn: Any) -> None:
        """move a lane's committed scopes to ``epoch``: each scope its marks name (its row made when it has none, never
        moved back), then the marks and the lane's record, so a reader's read of the scopes moved past the version it
        last read takes all three.

        :param epoch: the commit epoch
        :ptype epoch: int
        :param record: the lane's record
        :ptype record: str
        :param marks: the lane's marks moving, read under the fence
        :ptype marks: list[str]
        :param conn: the caller's connection
        :ptype conn: Any
        :return: nothing
        :rtype: None
        """
        transaction = CallerTransaction.join(conn, writer="ScopeEpochs.commit")
        scopes = [_held_scope(mark) for mark in marks]
        if scopes:
            # the commit epoch is above every epoch committed before (the module's "Lanes"); the guard keeps a scope a
            # hand set past it where it is rather than moving it back
            t = self._table
            await conn.execute(
                f"INSERT INTO {t} (scope, epoch, date_created, date_updated) "  # noqa: S608 - the owner's table name
                "SELECT unnest($2::text[]), $1::bigint, now(), now() ON CONFLICT (scope) DO UPDATE SET "
                f"previous_epoch = NULLIF({t}.epoch, 0), epoch = EXCLUDED.epoch, date_updated = now() "
                f"WHERE {t}.epoch < EXCLUDED.epoch",
                epoch,
                scopes,
            )
            for scope in scopes:
                transaction.enroll(self._collection, scope)
        await conn.execute(
            f"UPDATE {self._table} SET previous_epoch = NULLIF(epoch, 0), epoch = $1, pending = NULL, "  # noqa: S608 - the owner's table name
            "date_updated = now() WHERE scope = ANY($2::text[])",
            epoch,
            [*marks, record],
        )

    async def _release_other_lanes(self, epoch: int, lanes: list[str], scopes: list[str], *, conn: Any) -> None:
        """move each withheld mark another lane holds of a scope this lane's commit moves (the module's "A family of
        scopes moved to one lane"), as :meth:`_move_lane` moves a mark. By key: the marks ``*lane:<other>|<scope>`` of
        the scopes moved alone, one statement; a mark a write in progress touched (``pending`` positive) is left.

        :param epoch: the commit epoch
        :ptype epoch: int
        :param lanes: the other lanes
        :ptype lanes: list[str]
        :param scopes: the scopes this commit moves
        :ptype scopes: list[str]
        :param conn: the caller's connection, in the commit's transaction
        :ptype conn: Any
        :return: nothing
        :rtype: None
        """
        transaction = CallerTransaction.join(conn, writer="ScopeEpochs.commit")
        keys = [_lane_mark(other, scope) for other in lanes for scope in scopes]
        released = await conn.fetch(
            f"UPDATE {self._table} SET previous_epoch = NULLIF(epoch, 0), epoch = $1, pending = NULL, "  # noqa: S608 - the owner's table name
            "date_updated = now() WHERE pending < 0 AND scope = ANY($2::text[]) RETURNING scope",
            epoch,
            keys,
        )
        marks = [str(row["scope"]) for row in released]
        for mark in marks:
            transaction.enroll(self._collection, mark)
        if marks:
            log.warning(
                "a commit moved withheld marks another lane left of the scopes it moved: they are now one lane's",
                extra={
                    "extra_data": {
                        "table": self._collection.table_name,
                        "epoch": epoch,
                        "released": len(marks),
                        "examples": marks[:10],
                    }
                },
            )

    def on_change(self, listener: Callable[[], None]) -> Callable[[], None]:
        """call ``listener`` whenever an epoch changes: this process's commit, or a peer's broadcast.

        It runs synchronously inside the change and must not raise; schedule work, do not do it.

        :param listener: called with no arguments
        :ptype listener: Callable[[], None]
        :return: a call that removes the listener
        :rtype: Callable[[], None]
        """
        return self._collection.add_l1_change_listener(lambda _scope: listener())


def _retrieved(read: asyncio.Task[EpochSnapshot]) -> None:
    """mark a shared read's outcome retrieved; its callers each await it and get its error themselves.

    :param read: the read, done
    :ptype read: asyncio.Task[EpochSnapshot]
    :return: nothing
    :rtype: None
    """
    if not read.cancelled():
        read.exception()


def _highest_last_epoch(rows: Iterable[Mapping[str, Any]], highest: int | None) -> int | None:
    """the highest ``last_epoch`` of ``rows`` and ``highest``.

    :param rows: scope rows read with their ``last_epoch``
    :ptype rows: Iterable[Mapping[str, Any]]
    :param highest: a ``last_epoch`` already known; None when none
    :ptype highest: int | None
    :return: the highest; None when no row and no ``highest`` carries one
    :rtype: int | None
    """
    for row in rows:
        value = row["last_epoch"]
        if value is not None and (highest is None or int(value) > highest):
            highest = int(value)
    return highest


def _snapshot_of(rows: Iterable[Mapping[str, Any]], held: EpochSnapshot | None = None) -> EpochSnapshot:
    """the snapshot built from the rows read: every row of a whole read, or a held snapshot and the rows of a change,
    each row replacing what was held of its scope. One way to read a row for both, so a read of the changes answers
    what a whole read would. The maps it builds are this call's own; the snapshot holds read-only copies.

    A lane's record names its write in progress, and a lane's mark holds the scope it names pending (the module's
    "Lanes"); neither is a scope of its own. Each keeps its epoch, its lane's last commit
    (:attr:`EpochSnapshot.lane_epochs`).

    :param rows: the rows, in order
    :ptype rows: Iterable[Mapping[str, Any]]
    :param held: the snapshot held, to start from; None to start from nothing
    :ptype held: EpochSnapshot | None
    :return: the snapshot
    :rtype: EpochSnapshot
    """
    version = 0 if held is None else held.version
    epochs: dict[str, int] = {} if held is None else dict(held.epochs)
    previous: dict[str, int | None] = {} if held is None else dict(held.previous)
    holders: dict[str, int] = {} if held is None else dict(held.holders)
    writes: dict[str | None, int] = {} if held is None else dict(held.writes)
    since: dict[str | None, datetime] = {} if held is None else dict(held.writes_since)
    lanes: set[str] = set() if held is None else set(held.lanes)
    lane_epochs: dict[str, int] = {} if held is None else dict(held.lane_epochs)
    holders_since: dict[str, datetime] = {} if held is None else dict(held.holders_since)
    for row in rows:
        scope = str(row["scope"])
        before = None if row["previous_epoch"] is None else int(row["previous_epoch"])
        if scope == WHOLE or (scope.startswith(_LANE_PREFIX) and _lane_row(scope)[1] is None):
            lane = None if scope == WHOLE else _lane_row(scope)[0]
            if scope == WHOLE:
                version = int(row["epoch"])
                previous[scope] = before
            else:
                lanes.add(lane)  # type: ignore[arg-type]
                lane_epochs[scope] = int(row["epoch"])
            if row["writing"] is None:
                writes.pop(lane, None)
                since.pop(lane, None)
            else:
                writes[lane] = int(row["writing"])
                since[lane] = _instant(row["date_updated"])
            continue
        if row["pending"] is not None:
            holders[scope] = int(row["pending"])
            if row.get("date_updated") is not None:
                holders_since[scope] = _instant(row["date_updated"])
        else:
            holders.pop(scope, None)
            holders_since.pop(scope, None)
        if scope.startswith(_LANE_PREFIX):
            lanes.add(_lane_row(scope)[0])
            lane_epochs[scope] = int(row["epoch"])
            continue
        if int(row["epoch"]) > 0:
            epochs[scope] = int(row["epoch"])
            previous[scope] = before
        else:
            # a scope only touched has not moved yet: it has no epoch to name
            epochs.pop(scope, None)
            previous.pop(scope, None)
    # a negative pending is a commit's withhold (the module's "A commit may withhold scopes"): a scope is withheld while
    # every row holding it withholds it, and pending while any holds it
    touched = {_held_scope(key) for key, mark in holders.items() if mark >= 0}
    withholding = {_held_scope(key) for key, mark in holders.items() if mark < 0}
    oldest = min(writes, key=lambda lane: writes[lane]) if writes else None
    return EpochSnapshot(
        version=version,
        writing=writes[oldest] if writes else None,
        epochs=frozen(epochs),
        previous=frozen(previous),
        writing_since=since.get(oldest) if writes else None,
        pending=frozenset(touched | withholding),
        withheld=frozenset(withholding - touched),
        writes=frozen(writes),
        writes_since=frozen(since),
        lanes=frozenset(lanes),
        holders=frozen(holders),
        lane_epochs=frozen(lane_epochs),
        holders_since=frozen(holders_since),
    )


def _begun_withheld(record: Mapping[str, Any] | None) -> int | None:
    """the write in progress a lane's record names when it was begun withheld (its ``pending`` its version negated: the
    module's "A write begun withheld"), else None.

    :param record: the lane's record as read, with ``writing`` and ``pending``; None when it has no row
    :ptype record: Mapping[str, Any] | None
    :return: the write's version, or None
    :rtype: int | None
    """
    if record is None or record.get("writing") is None or record.get("pending") is None:
        return None
    writing = int(record["writing"])
    return writing if int(record["pending"]) == -writing else None


def _instant(value: Any) -> datetime:
    """a timestamp as read: a datetime from Postgres, ISO text over the L3 rail.

    :param value: the value read
    :ptype value: Any
    :return: the instant
    :rtype: datetime
    """
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value))


def _named(scopes: Iterable[str]) -> list[str]:
    """the scopes, each once, in order; :data:`WHOLE` refused.

    :param scopes: the scopes
    :ptype scopes: Iterable[str]
    :return: the sorted distinct scopes
    :rtype: list[str]
    :raises ValueError: when :data:`WHOLE`, or a key led by :data:`_LANE_PREFIX`, is among them
    """
    named = sorted(set(scopes))
    if WHOLE in named:
        raise ValueError(f"{WHOLE!r} is reserved for the data's version; it is not a scope")
    lanes = [scope for scope in named if scope.startswith(_LANE_PREFIX)][:5]
    if lanes:
        raise ValueError(
            f"{lanes} name a lane's rows ({_LANE_PREFIX!r} is reserved for the lanes); they are not scopes"
        )
    return named
