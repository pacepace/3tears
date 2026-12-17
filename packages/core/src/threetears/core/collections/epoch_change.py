"""an epoch is its change set: the rows one advance of a table's write generation covered.

A table's write generation (:mod:`threetears.core.collections.generation`) tells a pod THAT it
missed a write. The epoch's change record tells it WHICH rows: the writer that advances the
generation to ``{incarnation}:{N}`` stores, beside it, the rows that commit changed, addressable
by table and token. A pod that finds an advance it did not hear in full fetches that record and
evicts exactly those rows, through the same path a heard row broadcast takes. Catching up after a
missed broadcast, after a pod restart and after a partition is the same operation: fetch epochs
``mine+1 .. head`` and apply them.

A gap never drops a table. A record that cannot be read leaves the pod serving what it holds,
counted and logged as behind, until the record can be read. A record that names the whole table
(:attr:`EpochChange.whole_table`) is the change itself -- a truncate, a file load, a migration
whose rows nobody listed -- and invalidates the table because that is what the write did. Only a
write whose caller changed the whole table records one: a commit of many rows is recorded as
several consecutive keyed records (:func:`changed_row_runs`), each within the record bound, and its
epoch is the last of them.

The records live in L2 (a memory bucket, replicated); the writer that advances writes them, and
core holds only the format and the two protocols, as it does for the generation itself.

**A record names the database it was written in** (:attr:`EpochChange.database`; Pace 2026-11-16). One log is
shared by every database whose writers advance through it -- the hub's platform database and identity-core's -- and
a record names its table by its bare name, so two databases noting a table of one name write records no reader could
tell apart. They do today: 3tears' coordination tables (``coordination_revocations``) are migrated into each one's
schema and noted in each one's ring. Read by name alone, a hub truncate dropped identity's whole cache of it, a hub
key evicted identity's row of that key, a hub keys-unknown record was paged from identity's ring (behind, until a
restart, once its bracket was older than that ring's coverage), and each ring's scrub reported the other's every
write as a missing note. So a source built with its database (its ring's schema, which the keeper checks) names it
on every record, a reader built with it walks only its own database's records and those naming none, and each scrub
judges only its own.

Why a name on the record rather than refusing a second ring's claim on a name: the colliding table is 3tears' own,
declared once and migrated into both databases, so neither database can rename it; and the record's key cannot
change without every older reader losing it. Why it is rolled out safely: the field is new and optional. An older
reader ignores a field it does not know (no model here forbids one), so it reads a new record as before; a record
from an older writer names no database and every reader walks it as before. Once every writer of a shared log names
its database, a contract release may treat a record naming none as another database's.

**A record names its commit's delta file** (:attr:`EpochChange.delta_file`; ``docs/design-pod-delta-files.md``, decision
4). A table that opts in to delta files (:mod:`~threetears.core.collections.delta_files`) has each commit's rows saved
as a file on the pods' shared volume before the commit; the commit's record names that file, so a pod fetches exactly
it and nothing lists the volume. Every record of the commit for the table names it (a commit too large for one record
is several), so a follower that reaches any of them has the whole commit. Rolled out as :attr:`database` was: the
field is optional, an older reader ignores it, and a record from an older writer names none.

**A keys-unknown record names the scopes its commit touched** (:attr:`EpochChange.scopes`; ``docs/design-pod-delta-files
.md``, decision 31). A commit too big to list its rows has its keys only in its delta file (decision 21); should that
file be lost past the change notes' window, nothing else names them. So the record also names the scopes (the states,
``state:CA``, as the writer's seqlock names them: :class:`~threetears.core.collections.scope_epochs.ScopeEpochs`) the
commit's transaction touched, and the writer recovers by re-reading just those states from L3
(:meth:`~threetears.core.collections.delta_fold.DeltaFolds.recover_table`). Bounded (:data:`_EPOCH_SCOPES_MAX`, each
:data:`_SCOPE_MAX_CHARS`): a commit touching more names none, and its recovery then has only the notes. Rolled out as
:attr:`delta_file` was: optional, an older reader ignores it, a record from an older writer names none.

**A record's scopes are known complete only when it says so** (:data:`EVERY_STATE_NAMED`; decision 54 (c)). A commit's
scopes were what its transaction touched (``ScopeEpochs.touch``), which nothing ties to the rows it wrote: a write
that touched fewer states than it wrote would name a strict subset, and a copy reloading just those states from the
full would keep the old rows of the others. So a commit names the mark among its scopes only when its delta files'
own rows say which state each row and delete marker is of
(:attr:`~threetears.core.collections.schema_backed.TableSchema.delta_state_scope`), and then names every one of those
states: complete by construction, from the data. A record without the mark (an older writer, a table that declares no
state scope, a load) is read as naming its states incompletely (:func:`complete_scopes` answers None), so a reader
that must have every state goes by the whole table. The mark is one more scope, so the broker carries it as it carries
the rest (whole, or none past the bound) and an older reader that filters scopes by a table's prefix never sees it.

**A load request that failed after committing some rows names its file unconfirmed** (stored as
``unconfirmed_delta_file``; read as :attr:`EpochChange.delta_file` with :attr:`EpochChange.delta_file_unconfirmed`
set; ruling C of 2026-11-23). A load commits a transaction per 50k rows, so a request that fails part way leaves a
leading part of its file's rows in L3, and its file (saved before the request, holding every row it sent) may hold
rows L3 never took. Its record names the file under a field of its own, never ``delta_file``: an older reader ignores
the unknown field and reads the record as a load naming no file (its prefixes read again, as before), so it never
applies the file. A newer reader never applies it as it stands either: a copy waits, as for a lost file (decision
29), and the writer reads the request's keys (from the file) from L3 by key, once, and writes the file again under its
name holding exactly what L3 holds, marked confirmed
(:attr:`~threetears.core.collections.delta_files.DeltaKeys.confirmed`); the copies then apply it. Named only on a
whole-table record of a load's key prefixes, and never beside ``delta_file``.

**A load names its file unconfirmed BEFORE its first commit, with its writer** (stored as ``unconfirmed_writer``,
read as :attr:`EpochChange.unconfirmed_writer`; Pace's ruling of 2026-11-23, the intent record). A hub that crashed
after a commit and before any record would leave rows no record names, and a pod could not tell a crashed hub from
one still copying. So the hub names the file unconfirmed before the load's first commit, beside the key of its own
liveness: its writer beat in the platform's ``leases`` bucket (:class:`~threetears.core.collections.lost_writes
.WriterBeats`). The writer confirms such a record only once a later record of the table names the same file
(the hub's own confirmed record on success, or its unconfirmed record naming no writer on a failure it answered:
the intent is then superseded and applied by that record alone), or once the named beat is gone: deleted by the
writer stopping cleanly, or by the platform's recovery once it declared the writer dead. Never by elapsed time. Named
only beside ``unconfirmed_delta_file``; a reader built before it ignores it (an older pod reads a load naming no
file, as before ruling C).

**A change known only by its keys names a keys-only file** (stored as ``keys_delta_file``; read as
:attr:`EpochChange.delta_file` with :attr:`EpochChange.delta_file_keys_only` set; study of unknown keys, 2026-12-02,
causes 5 and 6). Lost-write recovery and a log restore know which keys a change moved, not its rows; their records
named no file, so every reader following by key met "keys unknown" there. They now save a keys-only file
(:func:`~threetears.core.collections.delta_files.build_keys_file_table`) and name it under a field of its own: an older
reader ignores the field and reads the record as before (keys unknown, or the whole table), so it never opens the file
and never applies its null columns. A newer reader takes the keys from it as from any file
(:func:`delta_range_keys`: known); a copy reads those keys' current rows by key from the durable store.

**A record may name a file its table's owning writer still owes** (stored as ``owed_delta_file`` and ``owed_kind``;
read as :attr:`EpochChange.delta_file` with :attr:`EpochChange.delta_file_unconfirmed` and
:attr:`EpochChange.delta_file_owed` set; study of resets the hub makes itself, 2026-12-02, option (c)). Some records
are written by a process that cannot write the table's file: it has no access to the owner's volume and does not know
the table's typed columns (the platform's own table resets, lost-write recovery, a restore of the log after a loss).
Such a record names the file the owner must write and, by its kind (:data:`_OWED_KINDS`), what it must hold:
``cleared`` (the table was emptied and this change wrote nothing: the file is the clear alone, the one empty prefix) or
``keys`` (a keys-only file of the keys the record itself describes: the rows it lists, or every key stamped in its
bracket ``[s_min, s_max]``, after the clears of the prefixes it names, the empty prefix for a reset). Every reader
waits on it as on any unconfirmed file, keeping what it holds; the owner writes it marked confirmed
(:mod:`~threetears.core.collections.owed_files`) and every reader then applies it. Under fields of its own: an older
reader ignores them and reads the record as before (a reset naming no file, keys unknown, or its rows), never a file
not yet written. Named only by a producer told that the table's owner confirms owed files.

**A stopped load's record says exactly what landed** (stored as ``unconfirmed_outcome``, read as
:attr:`EpochChange.unconfirmed_outcome` and, parsed, :attr:`EpochChange.load_outcome`). Beside
``unconfirmed_delta_file`` on the record the hub writes after a load stopped, the hub's ``L3LoadOutcome``:
``rows_committed``, ``whole_files``, ``stopped_file``, ``stopped_file_rows``, ``rows_in_doubt``,
``not_started_from`` (:class:`~threetears.core.backends.protocol.LoadOutcome`). Only ``rows_in_doubt`` is unknown. The
writer confirms a file whose outcome says nothing landed (none committed, none in doubt) as empty, reading nothing from
L3. Named only beside ``unconfirmed_delta_file``; a reader built before it ignores it, and an outcome absent or not read
whole is today's reading: the file confirmed from L3 by key.

**A run deleted names each prefix's delete epoch** (stored and read as ``run_deleted_at``, :attr:`EpochChange
.run_deleted_at`). A whole-table record of key prefixes naming no file is either a run deleted (its run markers:
:mod:`~threetears.core.ddl.run_markers`) or an older writer's load, and a copy of a table that opts in to delta files
cannot tell them apart, so it refuses it and reloads the states its prefixes name from the next full. The record of a
run deleted that a dead writer's window held (:mod:`~threetears.core.collections.lost_writes`) now names, one per
prefix and in its order, the epoch of the prefix's newest run marker it read. L3 hides every row under a prefix stamped
below a newer marker of it (the run markers' own read rule), so a follower holding its rows' epochs could remove
exactly those rows under each prefix from its own copy, reading nothing, and keep rows stamped at or above it (written
again after the delete) whatever order the records come in. No follower does yet: this is the record half alone, and
every reader, this one included, reads the record as before (a copy of an opted-in table refuses it and reloads; any
other follower drops the prefixes); ``docs/design-pod-delta-files.md`` decision 56 says what the reading half needs. A
field of its own, never a new ``reason``, so a reader built before it ignores it. Named only on a whole-table record of
prefixes with no reason and no file but an owed one (a dead writer's run deleted, for an owner that confirms owed files,
names the file the owner owes beside its dates, each split run its own file and its own dates); one that does not read
whole (not a count a prefix), or one stored beside a load's own or a keys-only file, is read as none, today's reading.

**A restored log's record says so** (stored and read as ``restored``, :attr:`EpochChange.restored`). After NATS loses
the change log, the log keeper puts it back with ONE keys-unknown record a table changed, its ``noted_between``
bracketing everything written since the restore's floor (:mod:`~threetears.core.collections.table_restore`), never
offered to an owner that confirms owed files: it names no owed file. In form
it is a lost write's record too (:mod:`~threetears.core.collections.lost_writes` records a window keys unknown with the
same kind of bracket), and nothing else on it says which it is. A follower pages a lost write's bracket, as before; a
restored one's it never pages (on every pod, that is bracket-sized L3 work for one fault): a plain cache drops the
table and reads its rows by key when next asked, a copy of a table that opts in to delta files takes the writer's full
at or past the record (``CollectionRegistry.catch_up_generation``). A field of its own, never a new ``reason``, so a
reader built before it ignores it (the body reader ignores keys it does not know) and pages the bracket as it always
did: slow, never wrong. Named only on a keys-unknown record with a bracket and no file and no scopes; one stored on any
other form is read as not restored, today's reading.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import uuid

from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, runtime_checkable

from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from threetears.core.backends.broker_generation import (
    BrokerGenerationSource,
    cleanup_delete_floor,
    named_delta_files,
)
from threetears.core.backends.protocol import LoadOutcome
from threetears.core.cache.base import stored_instant
from threetears.core.exceptions import (
    ChangeRecordTooLargeError,
    CommittedEpochHeldError,
    GenerationNotCommittedError,
    GenerationUnavailableError,
)
from threetears.core.utils.write_ledger import process_write_ledger
from threetears.observe.metrics import counter

if TYPE_CHECKING:
    from threetears.core.collections.delta_files import DeltaKeyRows
    from threetears.core.collections.generation import GenerationSource
    from threetears.nats.change_log import ChangeLogState

__all__ = [
    "EPOCH_CHANGE_MAX_AGE",
    "LOAD_KEY_PREFIXES_MAX_BYTES",
    "key_prefixes_bytes",
    "OWED_CLEARED",
    "OWED_KEYS",
    "OwedKind",
    "RESET_REASON",
    "WholeReach",
    "key_text",
    "ChangedRow",
    "DeltaFileRange",
    "DeltaFileRecord",
    "DeltaRangeKeys",
    "delta_file_ranges",
    "delta_range_keys",
    "EpochChange",
    "EpochChangeReader",
    "EpochLogExtent",
    "EpochLogNewest",
    "LIST_NOT_REACHED",
    "LIST_NOT_STARTED",
    "LOG_RESTORING",
    "OWED_WAIT",
    "RECORD_DROPPED",
    "UNCONFIRMED_WAIT",
    "LogRestoring",
    "EpochQuiet",
    "EpochLogNewestData",
    "EpochWalk",
    "epoch_change_body",
    "epoch_body_from",
    "epoch_body_naming_data",
    "epoch_body_naming_prev",
    "entry_newest_data",
    "read_epoch_change_body",
    "read_logged_epoch_change",
    "recordable_scopes",
    "record_too_large",
    "EVERY_STATE",
    "EVERY_STATE_NAMED",
    "complete_scopes",
    "names_file_after",
    "stored_prev",
    "superseded_intents",
    "walk_by_count",
    "read_changes",
    "advance_recording",
    "records_changes",
    "changed_row_runs",
    "changed_prefix_runs",
    "PrefixRun",
    "check_change_form",
    "check_delta_file",
    "owed_delta_file_name",
    "check_whole_reach",
    "epoch_change_record",
    "read_epoch_change",
    "quiet_pass_interval",
]

#: the one reason a whole-table record names: a reset (``SchemaBackedCollection.reset``, ``reset_table``). A reset of a
#: table that opts in to delta files names its file from 0.97 (the clear, the empty prefix, then its rows), and a
#: follower applies it from that file; one naming no file (an older writer's, a table that does not opt in) a follower
#: reads as that table's cold start. A whole-table record naming no reason and no key prefix is an older writer's
RESET_REASON: Final = "reset"

#: what an owed file must hold (module docstring, "A record may name a file its table's owning writer still owes"):
#: ``cleared``, the clear alone (a reset that wrote nothing); ``keys``, a keys-only file of the keys the record describes
OwedKind = Literal["cleared", "keys"]
#: the owed kind of a reset that wrote nothing: its file is the clear alone, written with no read
OWED_CLEARED: Final = "cleared"
#: the owed kind of a change the record describes by its keys, its bracket or its prefixes: a keys-only file
OWED_KEYS: Final = "keys"
#: every owed kind a record may name
_OWED_KINDS: Final[frozenset[str]] = frozenset({OWED_CLEARED, OWED_KEYS})

#: the reason a range read across a log's incarnations answers while the new log is still being restored from the
#: reader's (:class:`LogRestoring`): a wait, never final. When the keeper's restore is whole its label lands, and the same
#: read then carries the reader onto the new log (``delta_list.delta_file_ranges_at``) or says why it cannot
LOG_RESTORING: Final = "log_restoring"

#: the reason a range read by list position (``delta_list.delta_file_ranges_at``, ``delta_list.delta_list_position``)
#: answers when the table's writer keeps a durable list of it but has not begun the list of the reader's log
#: incarnation yet (its first round under that log not run: a full's cut made before it): a wait, never final. The
#: writer begins it at its next round, and the same read then gives the range. Told apart from ``no_list`` (the table no
#: writer has ever listed: final) by the table's list directory, by name (``delta_list``, "No list yet")
LIST_NOT_STARTED: Final = "list_not_started"

#: the reason a range read by list position (``delta_list.delta_file_ranges_at``, ``delta_list.delta_list_position``,
#: ``delta_list.delta_list_past``) answers when the walk of the log's tail past the writer's list stopped short of a
#: quiet mark (a record of another table) with the table written again past it, and the second walk that would vouch
#: nothing of the table lay between is more than ``delta_list._WALKED_SPAN`` records to read: a wait, never final. The
#: writer's next list round lists the table's records to its generation (its newest record, past the mark), and the same
#: read then reads the span from the list by key, with no walk; a record the log really dropped there is the list's gap
#: (``list_gap``), as before. WHY (cobalt dev 2026-12-16): that second walk ran from the writer's reach to the table's
#: newest whatever the span, after an idle or restarted writer the ~100k cleanup records from :945032 to :1050406
#: (~64 MiB a pod over NATS), which tripped NATS' slow-consumer limit on both pods
LIST_NOT_REACHED: Final = "list_not_reached"

#: the reason the epoch log's walk (``threetears.epoch.EpochGenerationReader.changes_after``) answers when it stopped
#: short of the generation read under the mark's own incarnation, the log's front not past the mark: a record of the
#: table in that span is gone from the log for good. Final, never a wait: a record is never "not yet" on this walk (the
#: head it walks to is one the log itself reported, a record's sequence exists only once it is stored, and a short read
#: raises), so nothing brings it back. Each reader takes the path it already takes for a log that let go of records: a
#: copy recovers the table as a lost log, a list read answers ``list_behind_log``, the writer's list round writes the
#: span as a gap. Told apart from ``record_missing``, which the walk now answers only when the log moved under it (another
#: incarnation, or gone mid-walk) and the next pass judges the log as it then is (owner's ruling 2026-12-04)
RECORD_DROPPED: Final = "record_dropped"

#: the reason :func:`delta_range_keys` waits at a record naming a file its table's owner owes
#: (:attr:`DeltaFileRecord.owed`) and has not written yet: a wait, never final. The owner writes it marked confirmed,
#: and the same read then takes its keys as any file's
OWED_WAIT: Final = "owed"

#: the reason :func:`delta_range_keys` waits at a record naming its file unconfirmed (a load request that failed part
#: way, or its intent) that no read shows confirmed yet: a wait, never final. Its writer confirms it, or a later record
#: supersedes it
UNCONFIRMED_WAIT: Final = "unconfirmed"


@dataclass(frozen=True, slots=True)
class LogRestoring:
    """:meth:`EpochLogExtent.continues`'s answer for a log the keeper is still restoring from a lost one: declared,
    its records being appended, not labelled yet. Neither "continues nothing" (it will continue ``lost``) nor a lineage
    (its ``covered_from`` is not known until the label): a reader of the lost log waits.

    :ivar lost: the incarnation of the lost log being put back
    """

    lost: str


@dataclass(frozen=True, slots=True)
class WholeReach:
    """what a whole-table change reached, as its record names it: the key prefixes of a load or a clear, or an
    operator's reset (:data:`RESET_REASON`). A follower reads each prefix as a key range, and a reset as that table's
    cold start.

    :ivar prefixes: each prefix, the leading key columns and their values as text
    :ivar reason: :data:`RESET_REASON`, or None
    :ivar copy_prefixes: key prefixes the change dropped from the copy only, as text (:attr:`EpochChange.copy_prefixes`):
        L3 keeps their rows, so nothing reads them; empty for none
    """

    prefixes: tuple[Mapping[str, str], ...] = ()
    reason: str | None = None
    copy_prefixes: tuple[Mapping[str, str], ...] = ()


#: how long a change record is kept, wherever it is kept: long enough for a partitioned pod to catch
#: up from it. A record gone is a pod behind, never a drop.
EPOCH_CHANGE_MAX_AGE: Final = timedelta(hours=24)

#: the table the log keeper's anchors name (``log_keeper``): a keys-unknown record on ``_all.<this>.e``, written when
#: the keeper declares or restores the log and again every quiet-pass interval. No table, collection or follower has
#: this name and no reset ever names it, so a reset's rollup (``Nats-Rollup: sub``, its own subject only) never removes
#: an anchor, and the log's first sequence moves only by age, so no follower is judged ``aged_out`` by a rollup. The
#: readers that hear every record skip it: the keeper's scrub, and a change-log load gate
#: (``quiet_cleanup._ChangeLogFeed``)
LOG_ANCHOR_TABLE: Final = "threetears_log_anchor"

#: how many quiet passes run per retention window of the change log: a follower's (``threetears.epoch.generation_tick``)
#: and the writer's fold's (``delta_fold``, a quiet table's full moved to the log's head). A quiet table's position is
#: moved several times before retention could take the epoch after it, so one late or failed pass is never the one
#: that lets it age out
_QUIET_PASSES_PER_RETENTION: Final = 4


def quiet_pass_interval(state: ChangeLogState | None) -> timedelta:
    """how long between quiet passes: well inside the change log's retention.

    The log's own declared retention (``max_age``) over :data:`_QUIET_PASSES_PER_RETENTION`; where the log
    does not say, the retention a source declares by default (:data:`EPOCH_CHANGE_MAX_AGE`).

    :param state: the log's state, or ``None``
    :ptype state: ChangeLogState | None
    :return: the interval
    :rtype: timedelta
    """
    retention = state.max_age if state is not None and state.max_age else EPOCH_CHANGE_MAX_AGE
    return retention / _QUIET_PASSES_PER_RETENTION


#: the largest record of a commit's rows. A commit whose rows would not fit in one is recorded as
#: several consecutive records, each naming its run of the rows (:func:`changed_row_runs`); never as
#: the whole table. Well under a broker's default message limit.
_EPOCH_CHANGE_MAX_RECORD_BYTES: Final = 256 * 1024

#: what a record holds beside its rows (the table, the token, the field names), kept free under the bound.
_RECORD_OVERHEAD_BYTES: Final = 1024

#: the most a load's key prefixes, with the prefixes its last request drops from the copies, may hold together, as
#: :func:`key_prefixes_bytes` measures them: half the record bound, because a load's whole-table record is never split
#: and must leave room for its file, its token and its fields. ONE bound for both ends: the hub's broker records a load
#: past it by its constants alone (dropping its prefixes), and a pod refuses such a load of a table that opts in to
#: delta files before sending anything (``SchemaBackedCollection.load_files``), since there the dropped record of a
#: stopped load would name no file
LOAD_KEY_PREFIXES_MAX_BYTES: Final = _EPOCH_CHANGE_MAX_RECORD_BYTES // 2


def key_prefixes_bytes(prefixes: Iterable[Mapping[str, str]]) -> int:
    """what key prefixes take in a record, as the hub's broker measures a load's: each prefix's JSON text, summed.

    Shared so the pod's refusal and the broker's bound (:data:`LOAD_KEY_PREFIXES_MAX_BYTES`) can never measure apart:
    a pod passing a load the broker then drops would put back the fileless record the refusal exists to prevent. The
    prefixes as text (each value a string), each once. ASCII JSON (``json.dumps``' default), so its length is its bytes.

    :param prefixes: the prefixes
    :ptype prefixes: Iterable[Mapping[str, str]]
    :return: the bytes they take
    :rtype: int
    """
    return sum(len(json.dumps(prefix)) for prefix in prefixes)


#: records refused for their size (:func:`record_too_large`): left past the bound after the writer's splitting, or
#: refused by the log itself for its size, so nothing of the record is appended. Counted rather than logged and passed
#: over, so a table whose writes are refused shows on a dashboard; what to do about one is the alerting's, configured
#: where the metrics are
_RECORDS_REFUSED = counter(
    "threetears_change_log_records_refused_total",
    description="change-log records refused for their size, by table: past the 256 KiB record bound even after "
    "splitting (one row or key prefix alone too large, or a built record past it), or refused by the log itself for "
    "its size (an L2-first record, stored whole); nothing of the record was appended",
    label_names=("table",),
)

#: a delta file's name as a record holds it, ``<table>/<write id>.arrow`` under the delta files' directory
#: (``delta_files._delta_file_name``): relative, one directory deep, so a reader never opens anything outside the
#: volume
_DELTA_FILE_NAME: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*/[A-Za-z0-9_-]+\.arrow$")
#: the most scopes a keys-unknown record names (:attr:`EpochChange.scopes`), and the longest each: 57 states and
#: territories and a national scope are far under it, and at the bound a record is about 33 KB, well under
#: :data:`_EPOCH_CHANGE_MAX_RECORD_BYTES` (a keys-unknown record holds no rows). A commit touching more names none: its
#: recovery then has only the change notes (decision 31)
_EPOCH_SCOPES_MAX: Final = 256
_SCOPE_MAX_CHARS: Final = 128

#: the longest delta file name a record holds, out of the overhead kept free under the bound, so a record of a full
#: run of rows still fits: a 63-character table name and a 32-character write id come to 102
_DELTA_FILE_MAX_CHARS: Final = 256


def key_text(value: Any, *, instant: bool = False) -> str:
    """a key's or an invalidation column's value as a change record, a row message and a change note name it.

    A time zone-aware ``datetime`` (a ``timestamptz``) is named in UTC, to the microsecond, in ISO form
    (``2026-11-09T10:22:10.082658+00:00``): the form a table restore's read spells it in, whatever zone the value
    came in, so a restored record and a written record of one row name it in one spelling, and a key read back from
    the table binds as the same instant. Anything else is its
    ``str``. Every key derived from a row's key values (its L2 key, its fence key) is built from these forms too, so a
    message's text values land on the key the typed values made.

    With ``instant`` (the value is of a ``timestamptz`` column, ``DATETIMETZ_TYPE``), the column's other spellings
    of an instant name it in that one form too: the ISO text the L3 rail answers (``2026-11-03T21:45:00Z``, which a
    delta file and a copy's full load hold), Postgres' own (``2026-11-03 21:45:00+00``), and a naive time, which such a
    column holds as UTC. Why: a delta file named a timestamp key ``...Z`` while the epoch record and the change note
    named it ``....000000+00:00``, so a copy of a table keyed by a timestamp (reports' ``result_snapshots_by_id``)
    never found the keys it heard in the file (2026-11-24). Text that is no instant is kept as it is.

    :param value: the value
    :ptype value: Any
    :param instant: the value is a ``timestamptz`` column's, as a datetime or any ISO text of one
    :ptype instant: bool
    :return: its text
    :rtype: str
    """
    if instant and isinstance(value, str):
        text: str = value
        try:
            value = datetime.fromisoformat(text.strip())
        except ValueError:
            return text  # NOSILENT: not an instant's text, so no instant's canonical text can equal it either way
    if isinstance(value, datetime) and (instant or value.utcoffset() is not None):
        # the L1 keeps a timestamp column in this text too, so an eviction naming the key finds its row; a naive
        # time of a timestamptz column is UTC
        return stored_instant(value if value.utcoffset() is not None else value.replace(tzinfo=UTC))
    return str(value)


class ChangedRow(BaseModel):
    """one row an epoch changed, as a row broadcast names it.

    :ivar ids: the primary key's values as strings, in declared column order
    :ivar l2_current_scope: the L2 key scope whose entry the writer left holding the newest value,
        as :attr:`CacheInvalidationMessage.l2_current_scope`; ``None`` for an unfenced write
    :ivar columns: the declared invalidation columns' values from the row the write saw, as
        :attr:`CacheInvalidationMessage.columns`; ``None`` when none are declared or none was seen
    :ivar l3_pending: the write committed in L2 first (:mod:`threetears.core.collections.l2_first`), so
        L3 is made to match L2 for this row after the commit; ``False`` for a write L3 took first. With
        :attr:`value` ``None`` it is a delete
    :ivar value: the row's stored bytes, as the write put them in L2, for an epoch that is the write's
        commit (an L2-first collection): the row is applied to L2 from here, and a saver puts back any
        row L2 is missing before it saves to L3. ``None`` where the record only names the row
    :ivar l2_revision: the revision of the row's L2 key the committing writer read before its commit. The
        saver applies :attr:`value` only while the key is still at it: a writer that died after its commit
        left it there, and any write applied since moved it on
    :ivar tenant: the tenant the row belongs to (:mod:`threetears.core.tenancy`), whose key the
        record is appended under; ``None`` for ``_all``. Not stored in the record: its key carries it
    """

    model_config = ConfigDict(ser_json_bytes="base64", val_json_bytes="base64")

    ids: list[str]
    l2_current_scope: str | None = None
    columns: dict[str, str | None] | None = None
    l3_pending: bool = False
    value: bytes | None = None
    l2_revision: int | None = None
    tenant: str | None = Field(default=None, exclude=True)


class EpochChange(BaseModel):
    """the change one advance of a table's write generation made.

    :ivar table: the table
    :ivar token: the generation the advance wrote, ``{incarnation}:{count}``
    :ivar whole_table: the advance covered every row of the table (a truncate, a load, an
        announced migration); :attr:`rows` is then empty
    :ivar keys_unknown: the advance's writer named no rows and did not change the whole table (a
        broker advancing for a write that sent no ``changed_rows``): a follower that missed it cannot
        apply it, and is behind on the table for that epoch -- serving, logged and counted as
        ``keys_unknown``, never a drop. :attr:`rows` is then empty
    :ivar rows: the rows the advance covered, one per row broadcast of its commit
    :ivar partition: for a whole-table record of a load from files, the columns every row it loaded holds and their
        values as text (the load's constants): the rows whose columns equal these are the load's reach, and a follower
        that knows the field reads those rows again rather than the table. A follower built before it reads the
        record as the whole table, which the record also says, so it is never misled. A record of exactly one key
        prefix names it here too, for a follower that knows this field but not :attr:`prefixes`
    :ivar prefixes: for a whole-table record of a load or a clear, the SET of primary-key prefixes it reached, each the
        leading key columns and their values as text (an AP load of a state names each office's key): a follower reads
        each prefix's rows again as a key range, never the table. A follower built before it reads :attr:`partition`,
        or the whole table
    :ivar reason: for a whole-table record, why the whole table: only :data:`RESET_REASON` (an operator's reset). A
        follower built before it reads the record as the whole table
    :ivar noted_between: for a keys-unknown record of a commit whose rows were too many to name, the database clock's
        bracket of the commit's change notes, ``(transaction start, just before COMMIT)`` on the committing
        connection: every note the commit wrote (:mod:`~threetears.core.collections.change_notes`) is in it, so a
        follower resolves the keys from the notes (perhaps with other commits' keys, which it reads again harmlessly).
        A follower built before it reads the record as keys unknown and is behind, never misled
    :ivar database: the database whose write (or whose ring's restore) appended the record, by its ring's schema
        (module docstring); ``None`` from a writer that names none, or one built before the field
    :ivar delta_file: the commit's delta file of the table, its name under the delta files' directory (module
        docstring); ``None`` for a table that does not opt in, and from a writer built before the field
    :ivar delta_file_unconfirmed: the file is a failed load request's (stored as ``unconfirmed_delta_file``, module
        docstring): it may hold rows L3 never took, so it is applied only once the writer has written it again from
        L3 and marked it confirmed; never applied as it stands. Set only on a whole-table record of key prefixes
    :ivar unconfirmed_writer: for a record naming its file unconfirmed BEFORE the load's first commit (the intent
        record, module docstring), the key of the loading writer's beat (:class:`~threetears.core.collections
        .lost_writes.WriterBeats`): the file is confirmed only once a later record names it, or that beat is gone.
        ``None`` on a record written after the load stopped (decision 43), which the writer confirms when asked
    :ivar unconfirmed_outcome: beside an unconfirmed file on a stopped load's record, exactly what of the request
        landed, as the hub names it (module docstring), kept as stored; :attr:`load_outcome` reads it. ``None`` when
        the record names none (the intent record, a hub or a reader before the field)
    :ivar scopes: for a keys-unknown record of a commit that saved a delta file, the scopes its transaction touched
        (the states, ``state:CA``, as the writer's seqlock names them; module docstring): what the writer re-reads
        from L3 should the file be lost past the notes' window. ``None`` when unknown, past :data:`_EPOCH_SCOPES_MAX`,
        or from a writer built before the field
    :ivar s_min: the lowest row epoch the commit stamped (the row epoch's hybrid logical clock,
        :mod:`~threetears.core.ddl.row_epoch`), on every record of the commit: a scrub of a restore proves its margin
        held by it (a record after the keeper's mark whose ``s_min`` is below the restore's floor is a violation,
        ``design-append-only-l3.md`` decision 3). ``None`` for a commit that stamped no row, and from a writer built
        before the field
    :ivar s_max: the highest row epoch the commit stamped, on every record of the commit beside :attr:`s_min`: with it,
        the bracket ``[s_min, s_max]`` every row the commit wrote is stamped in, so the writer can read a commit's rows
        back from L3 by an epoch range of the table's restore index once its record has left the log (the durable list
        of delta files keeps it: :mod:`~threetears.core.collections.delta_list`). ``None`` for a commit that stamped no
        row, a write that joined no transaction, and from a writer built before the field (an expand-only field: a
        reader built before it ignores it)
    :ivar run_deleted_at: for a whole-table record of a run deleted (module docstring), each prefix's newest run
        marker's epoch, one per :attr:`prefixes` entry in its order: every row under the prefix stamped below it is
        gone in L3. ``None`` on every other record, from a writer built before the field, and when stored not whole
    :ivar cleanup_floor: the record is of quiet-time cleanup's own delete (:mod:`~threetears.core.collections
        .quiet_cleanup`), sent marked with the floor F it was worked out against (``CLEANUP_FLOOR_FIELD`` on the
        wire): every row it removed is stamped below F, so no follower or restore reads it, a follower applies it by
        marking it applied, reading nothing (``CollectionRegistry.catch_up_generation``; a cleanup commit carries no
        other write, ``broker_generation.cleanup_mix_refusal``), and a gate fed by the change log
        (``LoadGate.from_change_log``) does not hear it as a load. ``None`` for every other write, and from
        a writer built before the field
    :ivar part: on every record of a commit that names a delta file, ``(index, count)``: this record is the commit's
        ``index``-th of ``count`` records naming that file (a commit too large for one record is several,
        :func:`changed_row_runs`). The commit's records are appended one by one, and a concurrent commit's record of
        the table may land between them, so a reader gathering a commit's records (the writer rebuilding its file,
        :meth:`~threetears.core.collections.delta_recreate.DeltaRecreator._run_of`) knows it has them all when it holds
        every index, whatever sits between. ``None`` from a writer built before the field, whose run cannot be known
        whole
    :ivar part_from: beside :attr:`part` on every record of the commit but its first, the log sequence the first was
        appended at, in the record's own incarnation: the commit's earlier records lie at or after it, so a reader
        finds them by key between it and this record, never walking further back. ``None`` on the first record, a
        commit of one record, and from a writer built before the field
    :ivar delta_file_keys_only: the file names the change's keys without their rows (stored as ``keys_delta_file``,
        module docstring; :data:`~threetears.core.collections.delta_files._KEYS_ONLY_METADATA`): a reader taking keys
        takes them from it as from any file; a reader taking rows reads those keys' current rows by key from the
        durable store, never the file's null columns. Never beside an unconfirmed file, but an owed one of kind
        ``keys`` (:attr:`delta_file_owed`)
    :ivar delta_file_owed: the file is owed by the table's owning writer, of this kind (stored as ``owed_delta_file``
        and ``owed_kind``, module docstring): :attr:`delta_file` names it, :attr:`delta_file_unconfirmed` is set, so
        every reader waits until the owner writes it marked confirmed. ``None`` on every other record
    :ivar copy_prefixes: on a whole-table record of a commit that names its delta file, the key prefixes the commit
        dropped from the COPY only (module docstring, "Copy prefixes"): its file clears them, every copy, the fold and
        every reader of the file apply them as clears, and L3 keeps every row under them, so nothing reads them from
        L3 (a lost file is written again with their clear and no row under them). Kept apart from :attr:`prefixes`,
        which name what L3 changed; never beside a reset, an unconfirmed or keys-only file, or a record naming no
        :attr:`prefixes`. ``None`` on every other record
    :ivar restored: the record is a restored change log's (module docstring): keys unknown, its bracket everything the
        table had written since the restore's floor, never paged by a follower. False on every other record, and from
        a keeper built before the field
    """

    table: str
    token: str
    whole_table: bool = False
    keys_unknown: bool = False
    rows: list[ChangedRow] = []
    partition: dict[str, str] | None = None
    prefixes: list[dict[str, str]] | None = None
    reason: str | None = None
    noted_between: tuple[datetime, datetime] | None = None
    database: str | None = None
    delta_file: str | None = None
    scopes: list[str] | None = None
    delta_file_unconfirmed: bool = False
    unconfirmed_writer: str | None = None
    unconfirmed_outcome: dict[str, Any] | None = None
    s_min: int | None = None
    cleanup_floor: int | None = None
    part: tuple[int, int] | None = None
    part_from: int | None = None
    s_max: int | None = None
    delta_file_keys_only: bool = False
    delta_file_owed: OwedKind | None = None
    copy_prefixes: list[dict[str, str]] | None = None
    run_deleted_at: list[int] | None = None
    restored: bool = False

    @property
    def load_outcome(self) -> LoadOutcome | None:
        """the stopped load's outcome this record names beside its unconfirmed file, read whole or not at all
        (:meth:`~threetears.core.backends.protocol.LoadOutcome.from_wire`): None when it names none, names one not
        beside an unconfirmed file, or names one that does not read whole. None is today's reading: any row of the
        request may have landed.

        :return: the outcome, or None
        :rtype: LoadOutcome | None
        """
        if not self.delta_file_unconfirmed:
            return None
        return LoadOutcome.from_wire(self.unconfirmed_outcome)

    @property
    def cleanup(self) -> bool:
        """whether the record is quiet-time cleanup's own delete (:attr:`cleanup_floor` set): it removed only rows
        stamped below its floor, which no reader reads, so it moves no key a copy or a full holds, and it names no file
        by design. The one test every reader of the log makes: the copies' catch-up marks it applied and reads nothing
        (``CollectionRegistry._apply_walk``), and the writer never counts it a write its delta files may not hold
        (:attr:`fileless_write`).

        :return: whether it is cleanup's
        :rtype: bool
        """
        return self.cleanup_floor is not None

    @property
    def fileless_write(self) -> bool:
        """whether the record is a write naming no delta file: no file named, and not quiet-time cleanup's own delete
        (:attr:`cleanup`). One no restore wrote (not :attr:`restored`) holds the writer's full where it is, at its start
        and while it runs, and holds a restored record's recovery back (``delta_fold._unread_writes``); a restored one
        owes the writer's start a ``log_lost`` recovery, which vouches for the restore's window.

        WHY cleanup is left out: cleanup's commits name no file by design and change no row any reader sees, so
        counting one called the log lost at every writer start after a quiet stretch with cleanup (cobalt dev
        2026-12-14, ``lsf_projections``: an empty recovery, 0 keys read, and a false ``log_lost`` on a metric meant to
        mean real loss). Any other record naming no file is still one, loudly, as before.

        :return: whether it is a write naming no file
        :rtype: bool
        """
        return self.delta_file is None and not self.cleanup

    @model_validator(mode="after")
    def _names_its_reach(self) -> EpochChange:
        """refuse a record that is not exactly one of: its rows, the whole table, or keys unknown.

        :return: the record
        :rtype: EpochChange
        :raises ValueError: when the reach is empty or contradictory
        """
        if [bool(self.rows), self.whole_table, self.keys_unknown].count(True) != 1:
            raise ValueError(
                f"an epoch change of {self.table!r} at {self.token!r} names exactly one of its rows, the whole "
                f"table, or keys unknown"
            )
        if self.partition is not None and (not self.whole_table or not self.partition):
            raise ValueError(
                f"an epoch change of {self.table!r} at {self.token!r} names a partition only as a whole-table record, "
                f"and names at least one column"
            )
        check_whole_reach(self.prefixes, self.reason, whole_table=self.whole_table)
        _check_copy_prefixes(
            self.copy_prefixes,
            self.prefixes,
            delta_file=self.delta_file,
            plain_file=not self.delta_file_unconfirmed and not self.delta_file_keys_only,
        )
        _check_noted_between(self.noted_between, keys_unknown=self.keys_unknown)
        _check_delta_file(self.delta_file)
        _check_scopes(self.scopes, keys_unknown=self.keys_unknown)
        _check_s_min(self.s_min)
        _check_s_max(self.s_max, self.s_min)
        if self.delta_file_owed is not None:
            if not self.delta_file_unconfirmed or self.unconfirmed_writer is not None:
                raise ValueError("an owed delta file is read as unconfirmed, and names no loading writer")
            _check_owed(
                self.delta_file,
                self.delta_file_owed,
                rows=bool(self.rows),
                reason=self.reason,
                prefixes=self.prefixes,
                s_min=self.s_min,
                s_max=self.s_max,
            )
            if self.delta_file_keys_only != (self.delta_file_owed == OWED_KEYS):
                raise ValueError("an owed file of kind keys is read as keys-only, and one of kind cleared is not")
        elif self.delta_file_unconfirmed:
            _check_unconfirmed(self.delta_file, None, whole_table=self.whole_table, prefixes=self.prefixes)
        _check_unconfirmed_writer(self.unconfirmed_writer, self.delta_file if self.delta_file_unconfirmed else None)
        _check_unconfirmed_outcome(self.unconfirmed_outcome, self.delta_file if self.delta_file_unconfirmed else None)
        _check_cleanup_floor(self.cleanup_floor)
        _check_part(self.part, self.part_from, named_file=self.delta_file is not None)
        if self.delta_file_keys_only and (
            self.delta_file is None or (self.delta_file_unconfirmed and self.delta_file_owed is None)
        ):
            raise ValueError(
                "a record marks a delta file keys-only only when it names one, and never unconfirmed but owed"
            )
        # an owed file is the one file a run deleted may name beside its dates (module docstring)
        _check_run_deleted_at(
            self.run_deleted_at, self.prefixes, self.reason, self.delta_file if self.delta_file_owed is None else None
        )
        if self.restored and not _restored_form(
            keys_unknown=self.keys_unknown,
            noted_between=self.noted_between,
            delta_file=self.delta_file,
            scopes=self.scopes,
        ):
            raise ValueError(_RESTORED_FORM)
        return self


#: why a record naming itself restored is refused: the one form a restore writes (module docstring)
_RESTORED_FORM: Final = "a restored record is keys unknown with a notes bracket, and names no file and no scopes"


def _restored_form(
    *,
    keys_unknown: bool,
    noted_between: tuple[datetime, datetime] | None,
    delta_file: str | None,
    scopes: Sequence[str] | None,
) -> bool:
    """whether a record has the one form a restore writes: keys unknown with a bracket, no file, no scopes.

    :param keys_unknown: whether the record is keys unknown
    :ptype keys_unknown: bool
    :param noted_between: its bracket, or None
    :ptype noted_between: tuple[datetime, datetime] | None
    :param delta_file: its file (confirmed or not), or None
    :ptype delta_file: str | None
    :param scopes: its scopes, or None
    :ptype scopes: Sequence[str] | None
    :return: whether it has
    :rtype: bool
    """
    return keys_unknown and noted_between is not None and delta_file is None and scopes is None


def _check_s_min(s_min: int | None) -> None:
    """refuse an ``s_min`` that is no row epoch: a positive BIGINT.

    :param s_min: the commit's lowest stamp, or None
    :ptype s_min: int | None
    :return: nothing
    :rtype: None
    :raises ValueError: when it is refused
    """
    if s_min is not None and not 0 < s_min < 1 << 63:
        raise ValueError(f"a record's s_min is a row epoch, a positive BIGINT: got {s_min}")


def _check_s_max(s_max: int | None, s_min: int | None) -> None:
    """refuse an ``s_max`` that is no row epoch, or one below its commit's ``s_min``: the bracket ``[s_min, s_max]``
    holds every stamp of the commit, so it is never empty.

    :param s_max: the commit's highest stamp, or None
    :ptype s_max: int | None
    :param s_min: the commit's lowest stamp, or None
    :ptype s_min: int | None
    :return: nothing
    :rtype: None
    :raises ValueError: when it is refused
    """
    if s_max is None:
        return
    if not 0 < s_max < 1 << 63:
        raise ValueError(f"a record's s_max is a row epoch, a positive BIGINT: got {s_max}")
    if s_min is not None and s_max < s_min:
        raise ValueError(f"a record's s_max {s_max} is below its s_min {s_min}: the commit's bracket is never empty")


def _check_part(part: tuple[int, int] | None, part_from: int | None, *, named_file: bool) -> None:
    """refuse a :attr:`EpochChange.part` that is no place among a commit's records, or one on a record naming no file;
    and a :attr:`EpochChange.part_from` that is no log sequence, or on a record that is not a later part.

    :param part: ``(index, count)``, or None
    :ptype part: tuple[int, int] | None
    :param part_from: the commit's first record's sequence, or None
    :ptype part_from: int | None
    :param named_file: the record names a delta file (confirmed or not)
    :ptype named_file: bool
    :return: nothing
    :rtype: None
    :raises ValueError: when it is refused
    """
    if part is not None:
        index, count = part
        if not named_file:
            raise ValueError(
                "a record's part is its place among its commit's records naming one delta file: it names one"
            )
        if not 0 <= index < count:
            raise ValueError(f"a record's part is (index, count) with 0 <= index < count: got {part}")
    if part_from is not None:
        if part is None or part[0] == 0:
            raise ValueError("a record names its commit's first record's sequence only as a later part of the commit")
        if part_from < 1:
            raise ValueError(f"a record's part_from is a log sequence, at least 1: got {part_from}")


def _check_cleanup_floor(floor: int | None) -> None:
    """refuse a ``cleanup_floor`` that is no row epoch: a positive BIGINT, as the wire's ``CLEANUP_FLOOR_FIELD``.

    :param floor: the floor cleanup's delete was worked out against, or None
    :ptype floor: int | None
    :return: nothing
    :rtype: None
    :raises ValueError: when it is refused
    """
    if floor is not None and not 0 < floor < 1 << 63:
        raise ValueError(f"a record's cleanup_floor is a row epoch, a positive BIGINT: got {floor}")


def _check_run_deleted_at(
    deleted_at: Sequence[int] | None,
    prefixes: Sequence[Mapping[str, str]] | None,
    reason: str | None,
    delta_file: str | None,
) -> None:
    """refuse a run's delete epochs anywhere but a whole-table record of key prefixes naming no reason and no file but
    an owed one, or not one a prefix, each a positive BIGINT (module docstring). An owed file is never passed here: a
    dead writer's run deleted, for an owner that confirms owed files, names the file the owner owes beside its dates.

    :param deleted_at: each prefix's delete epoch, or None
    :ptype deleted_at: Sequence[int] | None
    :param prefixes: the record's key prefixes
    :ptype prefixes: Sequence[Mapping[str, str]] | None
    :param reason: the record's reason
    :ptype reason: str | None
    :param delta_file: the file the record names other than an owed one: a load's own (confirmed or not) or a keys-only
        file
    :ptype delta_file: str | None
    :return: nothing
    :rtype: None
    :raises ValueError: when they are refused
    """
    if deleted_at is None:
        return
    if not prefixes or reason is not None or delta_file is not None:
        raise ValueError(
            "a run's delete epochs are named only on a record of key prefixes naming no reason and no file but an owed one"
        )
    if len(deleted_at) != len(prefixes):
        raise ValueError(f"a run's delete epochs are one a prefix: {len(deleted_at)} for {len(prefixes)} prefixes")
    if any(isinstance(epoch, bool) or not 0 < epoch < 1 << 63 for epoch in deleted_at):
        raise ValueError(f"a run's delete epoch is a row epoch, a positive BIGINT: got {list(deleted_at)}")


def _read_run_deleted_at(stored: Any, prefixes: Sequence[Mapping[str, str]] | None) -> list[int] | None:
    """a stored record's run delete epochs, read whole or not at all: None (today's reading) for one absent, not a
    list of counts, or not one a prefix. Never makes the record malformed.

    :param stored: the field as stored
    :ptype stored: Any
    :param prefixes: the record's key prefixes
    :ptype prefixes: Sequence[Mapping[str, str]] | None
    :return: the epochs, or None
    :rtype: list[int] | None
    """
    if not isinstance(stored, list) or not prefixes or len(stored) != len(prefixes):
        return None
    if any(isinstance(epoch, bool) or not isinstance(epoch, int) or not 0 < epoch < 1 << 63 for epoch in stored):
        return None
    return list(stored)


def _check_unconfirmed(
    unconfirmed: str | None,
    delta_file: str | None,
    *,
    whole_table: bool,
    prefixes: Sequence[Mapping[str, str]] | None,
) -> None:
    """refuse an unconfirmed delta file anywhere but a load's record: a whole-table record of key prefixes naming no
    confirmed file beside it (module docstring).

    :param unconfirmed: the unconfirmed file's name
    :ptype unconfirmed: str | None
    :param delta_file: the confirmed file named beside it, if any
    :ptype delta_file: str | None
    :param whole_table: whether the record is whole-table
    :ptype whole_table: bool
    :param prefixes: the record's key prefixes
    :ptype prefixes: Sequence[Mapping[str, str]] | None
    :return: nothing
    :rtype: None
    :raises ValueError: when it is refused
    """
    if unconfirmed is None:
        raise ValueError("a record marks a delta file unconfirmed only when it names one")
    _check_delta_file(unconfirmed)
    if delta_file is not None:
        raise ValueError("a record names a delta file confirmed or unconfirmed, never both")
    if not whole_table or not prefixes:
        raise ValueError("an unconfirmed delta file is named only on a whole-table record of a load's key prefixes")


def _check_owed(
    owed: str | None,
    kind: str | None,
    *,
    rows: bool,
    reason: str | None,
    prefixes: Sequence[Mapping[str, str]] | None,
    s_min: int | None,
    s_max: int | None,
) -> None:
    """refuse an owed file (module docstring) a record cannot describe: a name that is no delta file's, a kind not
    known, a ``cleared`` file on anything but a reset that names no rows, or a ``keys`` file on a record naming none of
    the keys, a bracket, a prefix or a reset.

    :param owed: the owed file's name
    :ptype owed: str | None
    :param kind: its kind, one of :data:`_OWED_KINDS`
    :ptype kind: str | None
    :param rows: the record lists rows
    :ptype rows: bool
    :param reason: the record's whole-table reason
    :ptype reason: str | None
    :param prefixes: the record's key prefixes
    :ptype prefixes: Sequence[Mapping[str, str]] | None
    :param s_min: the record's lowest row epoch
    :ptype s_min: int | None
    :param s_max: the record's highest row epoch
    :ptype s_max: int | None
    :return: nothing
    :rtype: None
    :raises ValueError: when it is refused
    """
    if owed is None or kind is None:
        raise ValueError("a record names an owed delta file with its kind, both or neither")
    _check_delta_file(owed)
    if kind not in _OWED_KINDS:
        raise ValueError(f"an owed delta file's kind is one of {sorted(_OWED_KINDS)}, not {kind!r}")
    if kind == OWED_CLEARED and (reason != RESET_REASON or rows or prefixes):
        raise ValueError("an owed file of kind cleared is named only on a reset that wrote nothing")
    bracket = s_min is not None and s_max is not None
    if kind == OWED_KEYS and not (rows or bracket or prefixes or reason == RESET_REASON):
        raise ValueError(
            "an owed file of kind keys is named only on a record naming its keys, its bracket [s_min, s_max], its "
            "prefixes or a reset: the owner writes the file from them alone"
        )


def _check_owed_alone(
    owed: str | None,
    kind: str | None,
    *,
    others: Sequence[str | None],
    rows: bool,
    reason: str | None,
    prefixes: Sequence[Mapping[str, str]] | None,
    s_min: int | None,
    s_max: int | None,
) -> None:
    """refuse an owed file named beside another file, or one :func:`_check_owed` refuses; nothing when none is named.

    :param owed: the owed file's name, or None
    :ptype owed: str | None
    :param kind: its kind, or None
    :ptype kind: str | None
    :param others: the record's other files (confirmed, unconfirmed, keys-only)
    :ptype others: Sequence[str | None]
    :param rows: the record lists rows
    :ptype rows: bool
    :param reason: the record's reason
    :ptype reason: str | None
    :param prefixes: the record's prefixes
    :ptype prefixes: Sequence[Mapping[str, str]] | None
    :param s_min: the record's lowest row epoch
    :ptype s_min: int | None
    :param s_max: the record's highest row epoch
    :ptype s_max: int | None
    :return: nothing
    :rtype: None
    :raises ValueError: when it is refused
    """
    if owed is None and kind is None:
        return
    if any(other is not None for other in others):
        raise ValueError("a record names an owed delta file alone, never beside another file")
    _check_owed(owed, kind, rows=rows, reason=reason, prefixes=prefixes, s_min=s_min, s_max=s_max)


def _check_unconfirmed_writer(writer: str | None, unconfirmed: str | None) -> None:
    """refuse a writer named anywhere but beside an unconfirmed file, or one that is no key.

    :param writer: the loading writer's beat key, or None
    :ptype writer: str | None
    :param unconfirmed: the unconfirmed file named beside it, if any
    :ptype unconfirmed: str | None
    :return: nothing
    :rtype: None
    :raises ValueError: when it is refused
    """
    if writer is None:
        return
    if unconfirmed is None:
        raise ValueError("a record names a loading writer only beside a delta file it names unconfirmed")
    if not writer or len(writer) > _UNCONFIRMED_WRITER_MAX_CHARS or any(ch.isspace() for ch in writer):
        raise ValueError(f"a loading writer is named by its beat key, one KV key: got {writer!r}")


def _check_unconfirmed_outcome(outcome: Mapping[str, Any] | None, unconfirmed: str | None) -> None:
    """refuse a stopped load's outcome named anywhere but beside an unconfirmed file. Its fields are not checked here:
    a reader reads an outcome that does not read whole as none (:attr:`EpochChange.load_outcome`), today's reading.

    :param outcome: the outcome as named, or None
    :ptype outcome: Mapping[str, Any] | None
    :param unconfirmed: the unconfirmed file named beside it, if any
    :ptype unconfirmed: str | None
    :return: nothing
    :rtype: None
    :raises ValueError: when it is refused
    """
    if outcome is not None and unconfirmed is None:
        raise ValueError("a record names a stopped load's outcome only beside a delta file it names unconfirmed")


#: the longest beat key a record names as its loading writer (``write-ledger.<schema>.<process>``)
_UNCONFIRMED_WRITER_MAX_CHARS: Final = 255


def _check_keys_file(keys_file: str | None, delta_file: str | None, unconfirmed: str | None) -> None:
    """refuse a keys-only file that is no file name, or one named beside another file.

    :param keys_file: the keys-only file's name, or None
    :ptype keys_file: str | None
    :param delta_file: the confirmed file named beside it, if any
    :ptype delta_file: str | None
    :param unconfirmed: the unconfirmed file named beside it, if any
    :ptype unconfirmed: str | None
    :return: nothing
    :rtype: None
    :raises ValueError: when it is refused
    """
    if keys_file is None:
        return
    _check_delta_file(keys_file)
    if delta_file is not None or unconfirmed is not None:
        raise ValueError("a record names a keys-only file alone, never beside another file")


def _check_scopes(scopes: Sequence[str] | None, *, keys_unknown: bool) -> None:
    """refuse scopes on a record that is not keys unknown, or scopes no record holds (:func:`recordable_scopes`).

    :param scopes: the scopes, or None
    :ptype scopes: Sequence[str] | None
    :param keys_unknown: whether the record is keys unknown
    :ptype keys_unknown: bool
    :return: nothing
    :rtype: None
    :raises ValueError: when they are refused
    """
    if scopes is None:
        return
    if not keys_unknown:
        raise ValueError("a change's scopes are named only on a keys-unknown record: a keyed one names its rows")
    if recordable_scopes(scopes) is None or len(set(scopes)) != len(scopes):
        raise ValueError(
            f"a record names 1 to {_EPOCH_SCOPES_MAX} distinct scopes of 1 to {_SCOPE_MAX_CHARS} characters, "
            f"got {len(scopes)}"
        )


#: the scope a commit's record names beside its states when they are every state its delta files' rows are of
#: (module docstring, decision 54 (c)): no scope of a product's (``state:``, ``race:``) begins ``3tears:``
EVERY_STATE_NAMED: Final = "3tears:every-state-named"

#: the state a copy's ask for some states of a table's full names to ask for every state of it
#: (``DeltaRecreateRequester.full_of_states``), and a quiet fold's round folds (``DeltaFolds.fold_open``): every state,
#: whatever its share of its part. No product scope (``state:``, ``race:``) begins with a NUL. Why (0.96.2, cobalt prod
#: 2026-12-01 09:23): a copy past its held cap on a table whose key names no state waited for the whole table's full
#: and asked the writer for nothing (the ask named states alone), so no fold ever published it and every report
#: answered empty for over ten minutes
EVERY_STATE: Final = "\x00every state"


def complete_scopes(scopes: Sequence[str] | None) -> tuple[str, ...] | None:
    """a record's scopes when they are known to name every state its commit wrote (:data:`EVERY_STATE_NAMED` among
    them), the mark left out; None when they are not known complete (no mark: an older writer, a table declaring no
    state scope) or there are none. Why: a reader reloading only these states must have every state the commit wrote,
    or it keeps the old rows of one it missed (module docstring).

    The mark alone (a commit whose delta files hold no row and no delete marker, so it wrote no state, and touched none)
    is empty: known complete, nothing to reload. None is only "not known", which a reader reads as the whole table
    (2026-12-03: such a record widened a copy's reload to the table).

    :param scopes: the record's scopes (:attr:`EpochChange.scopes`)
    :ptype scopes: Sequence[str] | None
    :return: the states, the mark left out (empty when it names none); or None when not known complete
    :rtype: tuple[str, ...] | None
    """
    if not scopes or EVERY_STATE_NAMED not in scopes:
        return None
    return tuple(scope for scope in scopes if scope != EVERY_STATE_NAMED)


def names_file_after(changes: Iterable[EpochChange], file: str, epoch: str) -> bool:
    """whether a record among ``changes`` other than ``epoch``'s names ``file`` (confirmed or not): the rule a load's
    intent record is superseded by (module docstring, the intent record). The one definition the writer's answer
    (``delta_recreate``) and a copy judging it itself (``CopyFollower``, the registry's walk) share.

    :param changes: records of the table after ``epoch``, as a walk of the log gives them
    :ptype changes: Iterable[EpochChange]
    :param file: the intent's file
    :ptype file: str
    :param epoch: the intent's epoch
    :ptype epoch: str
    :return: whether one does
    :rtype: bool
    """
    return any(change.delta_file == file and change.token != epoch for change in changes)


def superseded_intents(changes: Sequence[EpochChange]) -> frozenset[str]:
    """the epochs of the load intent records in one walk of a table's log that a later record of the same walk names
    the file of (:func:`names_file_after`): each is applied by that later record alone, so a reader skips it and waits
    for nobody.

    Why (0.96.2, cobalt prod 2026-12-01): a reports pod started while data updates were frozen (no writer holds the
    lease) and its catch-up walked 1,627 intent records whose loads had committed, each superseded by the hub's
    confirmed record later in the same walk. Each was told to the copy as a wait for the writer's confirmation, asked
    6,761 times, every answer ``no_writer``, until 500,000 held changes tripped the cap and reloaded 50 states: 17.5
    minutes to Ready. The walk already holds the superseding record; nothing more is read.

    :param changes: one walk's records of a table, in order
    :ptype changes: Sequence[EpochChange]
    :return: the superseded intents' epochs
    :rtype: frozenset[str]
    """
    last: dict[str, int] = {}  # function-local: each file's last index in the walk
    for index, change in enumerate(changes):
        if change.delta_file is not None:
            last[change.delta_file] = index
    return frozenset(
        change.token
        for index, change in enumerate(changes)
        if change.unconfirmed_writer is not None
        and change.delta_file is not None
        and last.get(change.delta_file, index) > index
    )


def recordable_scopes(scopes: Iterable[str]) -> list[str] | None:
    """the scopes a commit touched as a keys-unknown record names them (:attr:`EpochChange.scopes`): each once,
    sorted; ``None`` when there are none, more than :data:`_EPOCH_SCOPES_MAX`, or one longer than a record holds, so a
    record never grows past its bound and a commit too wide names none (its recovery then has only the notes).

    :param scopes: the scopes, perhaps with repeats
    :ptype scopes: Iterable[str]
    :return: the scopes to name, or None
    :rtype: list[str] | None
    """
    named = sorted(set(scopes))
    if not named or len(named) > _EPOCH_SCOPES_MAX:
        return None
    if any(not isinstance(scope, str) or not scope or len(scope) > _SCOPE_MAX_CHARS for scope in named):
        return None
    return named


def _check_delta_file(delta_file: str | None) -> None:
    """refuse a delta file name that is not one :mod:`~threetears.core.collections.delta_files` makes: a reader opens
    the name on the shared volume, so it never reaches outside it, and a long one would push a full record past its
    bound.

    :param delta_file: the name, or None
    :ptype delta_file: str | None
    :return: nothing
    :rtype: None
    :raises ValueError: when it is not ``<table>/<write id>.arrow`` within :data:`_DELTA_FILE_MAX_CHARS`
    """
    if delta_file is not None and (len(delta_file) > _DELTA_FILE_MAX_CHARS or not _DELTA_FILE_NAME.match(delta_file)):
        raise ValueError(f"a record names a delta file as <table>/<write id>.arrow, got {delta_file!r}")


def owed_delta_file_name(table: str) -> str:
    """a fresh name for an owed delta file of ``table`` (module docstring), as a write's file is named
    (``<table>/<write id>.arrow``): its write id ``owed-`` and a fresh uuid7's hex, so two producers never name one file
    (the same 32 hex characters a uuid4 gave, so the name's shape and bound are unchanged).

    :param table: the table
    :ptype table: str
    :return: the name
    :rtype: str
    :raises ValueError: when the name would be refused (a table name no record carries)
    """
    name = f"{table}/owed-{uuid.uuid7().hex}.arrow"
    _check_delta_file(name)
    return name


def check_delta_file(delta_file: str | None) -> None:
    """refuse a delta file name an epoch record would refuse: the one check the record makes
    (:meth:`EpochChange` and :func:`epoch_change_body` run it), public so a broker checks a name a pod sent it by the
    record's own rule rather than by building a record to see whether it is refused.

    :param delta_file: the name, or None
    :ptype delta_file: str | None
    :return: nothing
    :rtype: None
    :raises ValueError: when it is not ``<table>/<write id>.arrow`` within the record's bound
    """
    _check_delta_file(delta_file)


def check_whole_reach(prefixes: Sequence[Mapping[str, str]] | None, reason: str | None, *, whole_table: bool) -> None:
    """refuse key prefixes or a reason on a record that is not whole-table, an empty prefix, or a reason not known.

    :param prefixes: the record's key prefixes, or None
    :ptype prefixes: Sequence[Mapping[str, str]] | None
    :param reason: the record's reason, or None
    :ptype reason: str | None
    :param whole_table: whether the record is whole-table
    :ptype whole_table: bool
    :return: nothing
    :rtype: None
    :raises ValueError: when it is refused
    """
    if (prefixes is not None or reason is not None) and not whole_table:
        raise ValueError("a change names key prefixes or a reason only as a whole-table record")
    if prefixes is not None and (not prefixes or not all(prefixes)):
        raise ValueError("a change's key prefixes are at least one, each naming at least one column")
    if reason is not None and reason != RESET_REASON:
        raise ValueError(f"a whole-table change's reason is {RESET_REASON!r} or none, not {reason!r}")
    if reason is not None and prefixes is not None:
        raise ValueError("a reset names the whole table, never key prefixes")


def _check_copy_prefixes(
    copy_prefixes: Sequence[Mapping[str, str]] | None,
    prefixes: Sequence[Mapping[str, str]] | None,
    *,
    delta_file: str | None,
    plain_file: bool = True,
) -> None:
    """refuse copy prefixes (:attr:`EpochChange.copy_prefixes`) on a record that is not a whole-table record of key
    prefixes naming its commit's own delta file, or an empty one.

    WHY each condition: a copy hears a file's clears only from a record of key prefixes naming the file
    (``CollectionRegistry._apply_file_prefixes``); a record naming no prefix reads as the whole table to every reader
    that knows only :attr:`EpochChange.prefixes` (a reset in the durable list, a dropped table); and a copy prefix is
    the file's own clear, so an unconfirmed or keys-only file, which is not the commit's own, cannot carry one.

    :param copy_prefixes: the record's copy prefixes, or None
    :ptype copy_prefixes: Sequence[Mapping[str, str]] | None
    :param prefixes: the record's key prefixes, or None
    :ptype prefixes: Sequence[Mapping[str, str]] | None
    :param delta_file: the record's delta file, or None
    :ptype delta_file: str | None
    :param plain_file: the file is the commit's own, confirmed and holding its rows
    :ptype plain_file: bool
    :return: nothing
    :rtype: None
    :raises ValueError: when it is refused
    """
    if copy_prefixes is None:
        return
    if not copy_prefixes or not all(copy_prefixes):
        raise ValueError("a change's copy prefixes are at least one, each naming at least one column")
    if not prefixes:
        raise ValueError("a change names copy prefixes only beside the key prefixes its writes reached")
    if delta_file is None or not plain_file:
        raise ValueError("a change names copy prefixes only beside its own delta file, which clears them")


def _check_noted_between(noted_between: tuple[datetime, datetime] | None, *, keys_unknown: bool) -> None:
    """refuse a notes bracket on a record that is not keys unknown, or one that ends before it starts.

    :param noted_between: the bracket, or None
    :ptype noted_between: tuple[datetime, datetime] | None
    :param keys_unknown: whether the record is keys unknown
    :ptype keys_unknown: bool
    :return: nothing
    :rtype: None
    :raises ValueError: when it is refused
    """
    if noted_between is None:
        return
    if not keys_unknown:
        raise ValueError("a change's notes bracket is named only on a keys-unknown record")
    if noted_between[1] < noted_between[0]:
        raise ValueError(f"a change's notes bracket ends before it starts: {noted_between}")


@runtime_checkable
class EpochChangeReader(Protocol):
    """reads the change record of one advance of a table's write generation."""

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        """the record of the advance that wrote ``token``.

        :param table_name: the table
        :ptype table_name: str
        :param token: the generation that advance wrote
        :ptype token: str
        :return: the record, or ``None`` when L2 does not hold it (never written, lost with the
            store, or past its retention): the follower is then behind
        :rtype: EpochChange | None
        :raises GenerationUnavailableError: when the store cannot be read
        """
        ...

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        """every epoch of ``table_name`` after ``after`` and up to ``upto``, in order: what a follower applies.

        :param table_name: the table
        :ptype table_name: str
        :param after: the follower's mark, ``{incarnation}:{count}``
        :ptype after: str
        :param upto: the generation read, under the same incarnation
        :ptype upto: str
        :return: the epochs the log holds in that range, and whether it may be missing any
        :rtype: EpochWalk
        :raises GenerationUnavailableError: when the log cannot be read
        """
        ...


@runtime_checkable
class _EpochChangesReader(Protocol):
    """reads the change records of some epochs of one table together: a log whose read costs a round trip a read.

    :class:`threetears.epoch.EpochGenerationReader` is: one read of the log a key for the run of epochs asked.
    """

    async def changes_of(self, table_name: str, tokens: Sequence[str]) -> tuple[EpochChange | None, ...]:
        """each epoch's record, as :meth:`EpochChangeReader.change` answers it, read together.

        :param table_name: the table
        :ptype table_name: str
        :param tokens: the epochs, each a generation an advance wrote
        :ptype tokens: Sequence[str]
        :return: each epoch's record in the order asked, ``None`` where the log does not hold it
        :rtype: tuple[EpochChange | None, ...]
        :raises GenerationUnavailableError: when the log cannot be read
        """
        ...


async def read_changes(
    reader: EpochChangeReader, table_name: str, tokens: Sequence[str]
) -> tuple[EpochChange | None, ...]:
    """the records of some epochs of one table: read together when the reader can (:class:`_EpochChangesReader`),
    else one at a time.

    Why together: a copy follower's pass of one load read its 560 epochs' records one at a time, each a read of the
    change log (its state, and a named consumer made, read and deleted a key), and spent 23-47 s of the pass staging
    (reports' replay run 20, 2026-11-29). Read together they are one read of the log a key.

    :param reader: the log
    :ptype reader: EpochChangeReader
    :param table_name: the table
    :ptype table_name: str
    :param tokens: the epochs
    :ptype tokens: Sequence[str]
    :return: each epoch's record in the order asked, ``None`` where the log does not hold it
    :rtype: tuple[EpochChange | None, ...]
    :raises GenerationUnavailableError: when the log cannot be read
    """
    if not tokens:
        return ()
    if isinstance(reader, _EpochChangesReader):
        return await reader.changes_of(table_name, tokens)
    return tuple([await reader.change(table_name, token) for token in tokens])


def split_generation_token(token: str) -> tuple[str, int] | None:
    """split a followable generation token into its incarnation and its count.

    The incarnation names one lifetime of the store holding the generation: it changes when the store is replaced,
    so a count under one incarnation is never compared with a count under another. The count moves on by one with
    every advance.

    Defined here, beside the log whose tokens it reads, so this module reads tokens with it too (:func:`walk_by_count`);
    :mod:`~threetears.core.collections.generation`, which exports it, imports this module.

    :param token: a generation token
    :ptype token: str
    :return: ``(incarnation, count)``, or ``None`` when the token is not ``{incarnation}:{count}``
    :rtype: tuple[str, int] | None
    """
    incarnation, separator, count = token.rpartition(":")
    if not separator or not incarnation or not count.isdigit():
        return None
    return incarnation, int(count)


@dataclass(frozen=True, slots=True)
class EpochWalk:
    """the epochs of one table a follower reads to catch up, in order.

    :ivar changes: each epoch's record the log holds in the range, oldest first
    :ivar complete: ``False`` when the log may be missing an epoch in the range -- a record lost or
        aged out -- so the follower is behind on the table even after applying :attr:`changes`
    :ivar first_missing: the oldest epoch known or suspected missing, for the log line; ``None`` when
        :attr:`complete`
    :ivar reason: why the walk is not complete: the reason the registry falls behind with, one of
        :data:`threetears.core.collections.registry.BEHIND_REASONS`. The epoch log's own walk answers ``aged_out``
        (retention passed the mark), :data:`RECORD_DROPPED` (a record gone for good) or ``record_missing`` (the log
        moved under the walk: another incarnation, or gone mid-walk), the default
    :ivar resets: the sequence of every reset the walk met, of any database: a reset's rollup removes its key's older
        records whoever wrote them, so a walk that skips another database's records (and so its reset) still says it
        met one. Empty from a reader that names none (every reset is then among :attr:`changes`)
    :ivar skipped_to: the sequence of the newest record the walk read on the table's keys and skipped as another
        database's table of the name, when every key's chain it read is intact (it missed none of what it read); ``0``
        when it skipped none, or a chain it read is broken. What a judge of the walk's reach counts as read
        (``delta_list._found_the_newest``): the log's newest record of the table's keys may be such a record, which
        :attr:`changes` never holds
    """

    changes: tuple[EpochChange, ...]
    complete: bool
    first_missing: str | None = None
    reason: str = "record_missing"
    resets: tuple[int, ...] = ()
    skipped_to: int = 0


async def walk_by_count(reader: EpochChangeReader, table_name: str, after: str, upto: str) -> EpochWalk:
    """the walk of a log that numbers one table's epochs one apart: each count in turn.

    For a log that keeps a table's epochs at consecutive counts (a table kept in L2, a test's log). A count
    the log does not hold is an epoch missing; the counts after it are still read. A mark and a generation read of
    different incarnations (or either not a token) read nothing and answer incomplete at ``upto``, as the epoch log's
    own reader (``threetears.epoch.EpochGenerationReader.changes_after``) does.

    :param reader: reads one epoch's record
    :ptype reader: EpochChangeReader
    :param table_name: the table
    :ptype table_name: str
    :param after: the mark
    :ptype after: str
    :param upto: the generation read
    :ptype upto: str
    :return: the walk
    :rtype: EpochWalk
    :raises GenerationUnavailableError: when a record cannot be read
    """
    low, high = split_generation_token(after), split_generation_token(upto)
    if low is None or high is None or low[0] != high[0]:
        # the mark and the generation read are not of one incarnation (the store was replaced since), or one is no
        # token: no count of one names an epoch of the other, so nothing is read, as the epoch log's own reader answers
        return EpochWalk(changes=(), complete=False, first_missing=upto)
    incarnation = low[0]
    changes: list[EpochChange] = []
    missing: str | None = None
    for count in range(low[1] + 1, high[1] + 1):
        token = f"{incarnation}:{count}"
        change = await reader.change(table_name, token)
        if change is None:
            missing = missing or token
            continue
        changes.append(change)
    return EpochWalk(changes=tuple(changes), complete=missing is None, first_missing=missing)


@dataclass(frozen=True, slots=True)
class DeltaFileRecord:
    """one commit's record of one table, as a reader of its delta files needs it: which file, and whether it may be
    read as the change yet.

    Nothing here says whether the writer recreated the file (``delta_recreate``): a recreate rewrites it under the same
    name and changes no record, so the log cannot tell. The file itself tells it
    (:attr:`~threetears.core.collections.delta_files.DeltaKeyRows.recreated`), as it tells a failed load's file rewritten
    from L3 (:attr:`~threetears.core.collections.delta_files.DeltaKeyRows.confirmed`); :func:`delta_range_keys` reads
    both with the records.

    :ivar token: the epoch, ``{incarnation}:{N}``
    :ivar file: the commit's delta file, under the delta files' directory (``<table>/<write id>.arrow``); None when the
        record names none (a table that does not opt in, an older writer's record, quiet-time cleanup's)
    :ivar confirmed: False when the record names its file unconfirmed (a load that may have failed part way, or its
        intent before its first commit): the file may hold rows L3 never took, so a reader stops before it, unless
        :attr:`superseded`
    :ivar superseded: a load's intent record that a later record in the same range names the file of
        (:func:`superseded_intents`): that later record alone applies it, so a reader skips this one and waits for nobody
    :ivar whole_table: the record reaches the whole table: a reset, a clear's key prefixes (which its file names, as
        :attr:`~threetears.core.collections.delta_files.DeltaKeyRows.prefixes`), or a load's reach, which its file never
        names: a load only inserts, so its file's rows are its whole change
        (:attr:`~threetears.core.collections.delta_files.DeltaKeyRows.load`; :func:`delta_range_keys`)
    :ivar reset: the record is an operator's reset (:data:`RESET_REASON`), or an older writer's whole table naming no
        reach: the table's old files no longer describe it. When it names its file (:attr:`file`), that file says the
        clear (the empty prefix) and the rows written after it, and a reader applies it as any change; when it names
        none, a reader starts again from a full
    :ivar keys_unknown: a commit too big to list its rows in the record: its keys are only in its file
    :ivar cleanup: the record is quiet-time cleanup's own delete (:attr:`EpochChange.cleanup_floor`): it removed only
        rows stamped below its floor, which no follower reads, so it moves no key a reader of the copy sees; it names no
        file
    :ivar position: the record's position in the table's durable list (:mod:`~threetears.core.collections.delta_list`),
        where the read gave one (``delta_list.delta_file_ranges_at``); None from the log's own range read
    :ivar keys_only: :attr:`file` names the change's keys without their rows (:attr:`EpochChange.delta_file_keys_only`):
        a reader taking keys takes them from it; a reader taking rows reads those keys' rows by key
    :ivar owed: :attr:`file` is owed by the table's owning writer, of this kind (:attr:`EpochChange.delta_file_owed`):
        a reader waits until the owner writes it marked confirmed; None on every other record
    :ivar s_min: the commit's lowest row epoch (:attr:`EpochChange.s_min`), or None
    :ivar s_max: the commit's highest row epoch (:attr:`EpochChange.s_max`), or None (a writer built before the field):
        with :attr:`s_min`, the range a copy's as-it-is check orders whole files by (2026-12-05)
    """

    token: str
    file: str | None
    confirmed: bool
    superseded: bool
    whole_table: bool
    reset: bool
    keys_unknown: bool
    cleanup: bool = False
    position: int | None = None
    keys_only: bool = False
    owed: str | None = None
    s_min: int | None = None
    s_max: int | None = None


@dataclass(frozen=True, slots=True)
class DeltaFileRange:
    """every commit's record of one table after one position and up to another, in commit order; or why the log cannot
    give them all (:func:`delta_file_ranges`).

    :ivar table: the table
    :ivar after: the position the range starts after (exclusive)
    :ivar upto: the position it ends at (inclusive)
    :ivar outcome: ``complete``: :attr:`records` is every record in the range; ``aged_out``: the log's retention
        (:data:`EPOCH_CHANGE_MAX_AGE`) has passed ``after``, so a reader starts again from a full; ``incomplete``: the
        log may be missing a record in the range for another reason (:attr:`reason`). Anything but ``complete`` holds
        no records: a reader never makes a change around a gap it cannot place
    :ivar records: the records, oldest first; empty unless :attr:`outcome` is ``complete``
    :ivar reason: why not complete: the walk's reason (``record_missing`` and the registry's other behind reasons,
        :data:`threetears.core.collections.registry.BEHIND_REASONS`); None when complete
    :ivar first_missing: the oldest epoch known or suspected missing; None when complete
    """

    table: str
    after: str
    upto: str
    outcome: Literal["complete", "aged_out", "incomplete"]
    records: tuple[DeltaFileRecord, ...] = ()
    reason: str | None = None
    first_missing: str | None = None


async def _delta_file_range(reader: EpochChangeReader, table: str, after: str, upto: str) -> DeltaFileRange:
    """each commit's delta file of ``table`` after ``after`` (exclusive) and up to ``upto`` (inclusive), in commit
    order, from the epoch log: one walk of the table's own records in that range (:meth:`EpochChangeReader.changes_after`,
    the follower's ``mine+1 .. head`` read), by key; never a directory listing, nothing outside the range, nothing from
    the volume or L3.

    Why (the reports' browser delta, ``design-frontend-full-and-delta-loads.md``, "Rework: how the browser files are
    made"): a cut at position H, made by a pod whose copy holds position P, is extended by the commits from H to P, each
    its own file. A file's name carries a uuid, so only its record finds it; and a copy coalesces epochs into one pass,
    so it cannot say which files a pass applied. The range read names them, so the work is sized to the change.

    A commit too large for one record is several consecutive records naming the same file: each is answered, and a
    reader reads the file once. A load's intent record superseded within the range is marked so (:func:`superseded_intents`).

    :param reader: the epoch change log
    :ptype reader: EpochChangeReader
    :param table: the table
    :ptype table: str
    :param after: the position the range starts after, ``{incarnation}:{N}``
    :ptype after: str
    :param upto: the position it ends at, under the same incarnation
    :ptype upto: str
    :return: the records, or why the log cannot give them all
    :rtype: DeltaFileRange
    :raises GenerationUnavailableError: when the log cannot be read
    """
    if after == upto:
        return DeltaFileRange(table=table, after=after, upto=upto, outcome="complete")
    walk = await reader.changes_after(table, after, upto)
    if not walk.complete:
        return DeltaFileRange(
            table=table,
            after=after,
            upto=upto,
            outcome="aged_out" if walk.reason == "aged_out" else "incomplete",
            reason=walk.reason,
            first_missing=walk.first_missing,
        )
    superseded = superseded_intents(walk.changes)
    return DeltaFileRange(
        table=table,
        after=after,
        upto=upto,
        outcome="complete",
        records=tuple(
            DeltaFileRecord(
                token=change.token,
                file=change.delta_file,
                confirmed=not change.delta_file_unconfirmed,
                superseded=change.token in superseded,
                whole_table=change.whole_table,
                reset=change.whole_table
                and (change.reason == RESET_REASON or (not change.prefixes and change.partition is None)),
                keys_unknown=change.keys_unknown,
                cleanup=change.cleanup,
                keys_only=change.delta_file_keys_only,
                owed=change.delta_file_owed,
                s_min=change.s_min,
                s_max=change.s_max,
            )
            for change in walk.changes
        ),
    )


async def delta_file_ranges(
    reader: EpochChangeReader, ranges: Mapping[str, tuple[str, str]]
) -> tuple[DeltaFileRange, ...]:
    """:func:`_delta_file_range` for several tables, each its own positions (a table's epochs are its own), read
    together.

    :param reader: the epoch change log
    :ptype reader: EpochChangeReader
    :param ranges: each table, onto ``(after, upto)``
    :ptype ranges: Mapping[str, tuple[str, str]]
    :return: each table's range, in the order given
    :rtype: tuple[DeltaFileRange, ...]
    :raises GenerationUnavailableError: when the log cannot be read
    """
    return tuple(
        await asyncio.gather(
            *(_delta_file_range(reader, table, after, upto) for table, (after, upto) in ranges.items())
        )
    )


@dataclass(frozen=True, slots=True)
class DeltaRangeKeys:
    """whether one table's changed keys over a range can be taken from its delta files (:func:`delta_range_keys`).

    :ivar outcome: ``known``: every key the range moved is in its files' rows and prefixes, so a change sized to them
        is the whole change; ``unknown``: some are not (the reader starts again from a full of the table); ``wait``: a
        record names its file unconfirmed and nothing has confirmed or superseded it yet, so no reader may pass it; or
        the reader's log is still being restored (:data:`LOG_RESTORING`); or the writer has not begun the table's list
        of the reader's log yet (:data:`LIST_NOT_STARTED`); or its list has not reached the reader's position and the
        log's tail cannot be vouched within a bounded walk (:data:`LIST_NOT_REACHED`). A wait's ``why`` is always one of
        :data:`LIST_NOT_STARTED`, :data:`LIST_NOT_REACHED`, :data:`LOG_RESTORING`, :data:`OWED_WAIT` and
        :data:`UNCONFIRMED_WAIT`, never a bare literal
    :ivar why: what decided it (``aged_out``, ``incomplete``, ``reset``, ``no_file``, ``file_unread``,
        ``recreated_partial``, ``unnamed_reach``, ``unconfirmed``, ``owed``, ``log_restoring``,
        ``list_not_started``, ``list_not_reached``); None when known.
        ``recreated`` is no longer
        answered (plan T8): a recreated file names its commit's keys
    :ivar token: the epoch whose record decided it; None when known, or when the range itself did
    """

    outcome: Literal["known", "unknown", "wait"]
    why: str | None = None
    token: str | None = None


def delta_range_keys(span: DeltaFileRange, reads: Mapping[str, DeltaKeyRows]) -> DeltaRangeKeys:
    """whether ``span``'s changed keys are known from its delta files: the one rule a reader taking the changed keys
    from delta files (the reports' browser delta, ``design-frontend-full-and-delta-loads.md``, "Rework") applies, so no
    product re-derives it. Pure: it reads the records and the keys-only reads given, nothing else, no I/O.

    The records are taken oldest first and the first that is not known decides:

    - the range is ``incomplete`` because the reader's log is still being restored under a new incarnation
      (:data:`LOG_RESTORING`): wait, why ``log_restoring``; the read carries the reader over once the restore's label
      lands;
    - the range is ``incomplete`` because the table's writer has not begun its list of the reader's log yet
      (:data:`LIST_NOT_STARTED`): wait, why ``list_not_started``; the writer's next round begins it;
    - the range is ``incomplete`` because the writer's list has not reached the reader's position and the log's tail
      past it cannot be vouched within a bounded walk (:data:`LIST_NOT_REACHED`): wait, why ``list_not_reached``; the
      writer's next round lists it;
    - the range is otherwise not ``complete`` (``aged_out``, ``incomplete``): unknown, a record may be missing;
    - a record superseded within the range (a load's intent, :attr:`DeltaFileRecord.superseded`) is skipped: the later
      record naming its file carries it; quiet-time cleanup's (:attr:`DeltaFileRecord.cleanup`) is skipped: it moves
      no key a reader sees;
    - a record naming its file unconfirmed whose read is not :attr:`~threetears.core.collections.delta_files
      .DeltaKeyRows.confirmed`: wait, why :data:`UNCONFIRMED_WAIT` (the writer confirms it, or a later record
      supersedes it); :data:`OWED_WAIT` for a file the table's owner owes (:attr:`DeltaFileRecord.owed`), which it
      writes marked confirmed: then known as any file;
    - a reset naming its file (a writer from 0.97, study of unknown keys 2026-12-02, cause 2): known, when the file
      says the clear, the one empty prefix (``{}`` among :attr:`~threetears.core.collections.delta_files.DeltaKeyRows
      .prefixes`): the read carries the clear and then the keys the reset's transaction wrote after it, so a reader
      drops every row of the table it holds and applies those keys, as for any prefix a file clears. A reset naming no
      file (an older writer's), or a file that does not say the clear: unknown, the table's old files no longer
      describe it; a reset whose file could not be read: unknown, ``file_unread``;
    - a record naming no file, or whose file is not in ``reads`` (lost, unreadable, deleted once a full covered it):
      unknown, its keys are nowhere a reader can take them;
    - a file the writer recreated (:attr:`~threetears.core.collections.delta_files.DeltaKeyRows.recreated`) is taken as
      the original: it names exactly its commit's keys and prefixes, every record of a commit split over several
      (``delta_recreate``). Its delete flags are L3's at the recreate, which a reader deciding upsert or delete by its
      own copy never reads, and a delete of a table keyed without its state may carry none, which the read reports per
      row (:attr:`~threetears.core.collections.delta_files.DeltaKeyRows.state_unknown`) for the reader to send to every
      state. The mark stays readable as information. Why (plan T8, 2026-12-02): answered unknown before, every lost file
      sent the reader back to a full of the table;
    - a recreated file marked partial (:attr:`~threetears.core.collections.delta_files.DeltaKeyRows.recreated_partial`:
      the log could not show where its commit's records start or end): unknown, its keys may be fewer than the
      commit's;
    - a load request's file (:attr:`~threetears.core.collections.delta_files.DeltaKeyRows.load`, or a file without that
      word in the form only a load's takes, :attr:`~threetears.core.collections.delta_files.DeltaKeyRows.load_form`):
      known from its rows, whatever its whole-table record's reach. A load from files only inserts (a ``COPY`` with no
      conflict clause, ``SchemaBackedCollection.load_files``; the hub's ``l3.load_files``), and the rows it makes
      obsolete leave by a commit of their own whose file names them (``LoadDelta.replaces``) or by the copy-only clears
      its last file names, so its rows are its record's whole change. The record names the load's reach (a prefix a
      state) and the file never clears it: clearing it would drop every other run of each state. Why the unmarked form
      is a load's alone: every other whole-table record that names a file and is not a reset is a clear's, whose file
      names its prefixes (``CallerTransaction.record_prefixes``), a copy-only drop's (its file names them), a reset's,
      or an owed or keys-only file's (never this form). Reports dev round 1 (2026-12-09): answered unknown before, three
      loads of ``lsf_projections`` (10,445 rows) froze 565 browser cuts for good;
    - any other whole-table record whose file names no prefix: unknown, its reach is not in the file (a recreated file
      of a record naming no prefix, a hand-made shape no writer makes);
    - a keys-only file (:attr:`DeltaFileRecord.keys_only`, lost-write recovery's or a log restore's): known, as any
      file: it names every key the change moved and the prefixes it cleared, perhaps more keys than moved, which is
      harmless, since a reader decides upsert or delete from each key's current row (its delete flags are all false,
      :attr:`~threetears.core.collections.delta_files.DeltaKeyRows.keys_only`);
    - else known, a keys-unknown record (:attr:`DeltaFileRecord.keys_unknown`) included: its keys are not in the record
      but are all in its file, and a lost keys-unknown file is never recreated (it goes to the recovery, which deletes
      it), so a file read here is the original.

    :param span: one table's range (:func:`delta_file_ranges`)
    :ptype span: DeltaFileRange
    :param reads: each readable file the range's records name, onto its keys-only read
        (:func:`~threetears.core.collections.delta_files.read_delta_key_rows`); a file that could not be read left out.
        Its prefixes carry the scope each was cleared in for a table keyed without its scope
        (``arrow_keys.PREFIX_SCOPE``), so a reader taking the keys this answers known files each clear from the read
        it already holds
    :ptype reads: Mapping[str, DeltaKeyRows]
    :return: known, unknown or wait, and what decided it
    :rtype: DeltaRangeKeys
    """
    if span.outcome != "complete":
        if span.reason == LOG_RESTORING:
            # the reader's log is being put back under a new incarnation: once labelled, the same range read carries
            # the reader onto it (delta_list), so this is a wait, never unknown
            return DeltaRangeKeys(outcome="wait", why=LOG_RESTORING, token=span.first_missing)
        if span.reason == LIST_NOT_STARTED:
            # the writer lists the table and has not begun this log's list: its next round does, and the same range
            # read then gives the range (delta_list), so this is a wait, never unknown
            return DeltaRangeKeys(outcome="wait", why=LIST_NOT_STARTED, token=span.first_missing)
        if span.reason == LIST_NOT_REACHED:
            # the writer's list has not reached the reader's position, and vouching the log's tail would walk more than
            # a bounded span: its next round lists it, and the same range read then gives the range, a wait
            return DeltaRangeKeys(outcome="wait", why=LIST_NOT_REACHED, token=span.first_missing)
        return DeltaRangeKeys(outcome="unknown", why=span.outcome)
    for record in span.records:
        if record.superseded or record.cleanup:
            continue
        read = reads.get(record.file) if record.file is not None else None
        if not record.confirmed and (read is None or not read.confirmed):
            # an owed file (written by its table's owner, module docstring) is waited on as any unconfirmed one: the
            # reader keeps what it holds and passes it once the owner has written it marked confirmed
            return DeltaRangeKeys(
                outcome="wait", why=OWED_WAIT if record.owed is not None else UNCONFIRMED_WAIT, token=record.token
            )
        if record.reset and (record.file is None or read is None or not read.clears_table):
            if record.file is not None and read is None:
                return DeltaRangeKeys(outcome="unknown", why="file_unread", token=record.token)
            # an older writer's reset, naming no file (or a file that does not say the clear): its keys are nowhere
            return DeltaRangeKeys(outcome="unknown", why="reset", token=record.token)
        if record.file is None:
            return DeltaRangeKeys(outcome="unknown", why="no_file", token=record.token)
        if read is None:
            return DeltaRangeKeys(outcome="unknown", why="file_unread", token=record.token)
        if read.recreated_partial:
            return DeltaRangeKeys(outcome="unknown", why="recreated_partial", token=record.token)
        if record.whole_table and not read.prefixes.num_rows and not (read.load or read.load_form):
            # a load's file names its rows and never its reach: known from them (read.load, read.load_form), never
            # unknown. Before, every load's record stopped here: reports dev round 1 (2026-12-09), 3 loads of
            # lsf_projections froze 565 browser cuts, which held their position for good
            return DeltaRangeKeys(outcome="unknown", why="unnamed_reach", token=record.token)
    return DeltaRangeKeys(outcome="known")


@dataclass(frozen=True, slots=True)
class EpochQuiet:
    """what a log can vouch for after a follower's mark, when the table's generation reads at or below it.

    :ivar through: the newest epoch through which the log holds nothing of the table after the mark, so
        the mark may move to it; ``None`` when the log holds an epoch of the table (or one it cannot
        name) after the mark, or cannot say
    :ivar aged_out: the log no longer holds the epoch after the mark (retention took it), so it cannot say
        whether the table was written since: the follower is behind (``aged_out``), never current
    :ivar newest_data: the table's newest record that is not quiet-time cleanup's, as a token, read with the table's
        newest record by the same keyed read (:func:`entry_newest_data`): where a copy's data stands
        (``GenerationMarks.saw_newest``), since a cleanup record changes nothing a reader sees. ``None`` when the log
        holds no record of the table, or the reader cannot say (one built before it): the newest itself is taken
    """

    through: str | None
    aged_out: bool = False
    newest_data: str | None = None


@runtime_checkable
class EpochLogNewest(Protocol):
    """a change log read in one pass: its state, then each table's newest epoch (the quiet passes' read).

    :class:`threetears.epoch.EpochGenerationReader` and ``EpochGenerationSource`` are.
    """

    async def newest_epochs(self, tables: Sequence[str]) -> tuple[ChangeLogState | None, dict[str, int]]:
        """the log's state, then each table's newest epoch's sequence (``0`` for none).

        :param tables: the tables
        :ptype tables: Sequence[str]
        :return: the state (``None`` when the broker holds no log) and each table's newest
        :rtype: tuple[ChangeLogState | None, dict[str, int]]
        :raises GenerationUnavailableError: when the log cannot be read
        """
        ...


@runtime_checkable
class EpochLogNewestData(Protocol):
    """:class:`EpochLogNewest`'s one pass, answering each table's newest record that is not quiet-time cleanup's
    (:func:`entry_newest_data`), from the same keyed reads: what the writer's quiet pass judges a table quiet by, since
    a cleanup record changes nothing a reader sees (owner's ruling 2026-12-15).

    :class:`threetears.epoch.EpochGenerationReader` and ``EpochGenerationSource`` are.
    """

    async def newest_data_epochs(self, tables: Sequence[str]) -> tuple[ChangeLogState | None, dict[str, int]]:
        """the log's state, then each table's newest data record's sequence (``0`` for none).

        :param tables: the tables
        :ptype tables: Sequence[str]
        :return: the state (``None`` when the broker holds no log) and each table's newest data record
        :rtype: tuple[ChangeLogState | None, dict[str, int]]
        :raises GenerationUnavailableError: when the log cannot be read
        """
        ...


@runtime_checkable
class EpochLogExtent(Protocol):
    """what a change log can say about its own reach: the lost log a restore continues, and quiet stretches."""

    async def continues(self, incarnation: str) -> tuple[str, int | None] | LogRestoring | None:
        """the lost log's incarnation the log ``incarnation`` continues, and the sequence its notes cover it from.

        A follower whose mark under the lost incarnation is at or past that sequence missed nothing the
        restored log does not hold: it walks every record of the restored log. One whose mark is older is
        behind.

        :param incarnation: the log's incarnation, as a generation read names it
        :ptype incarnation: str
        :return: ``(lost incarnation, covered from)``, the second ``None`` when the notes cover none of the
            lost log; :class:`LogRestoring` while ``incarnation`` is still being restored (declared, not labelled
            yet: a reader of the lost log waits); ``None`` when the log continues none, or is not ``incarnation``
            (any more)
        :rtype: tuple[str, int | None] | LogRestoring | None
        :raises GenerationUnavailableError: when the log cannot be read
        """
        ...

    async def quiet_after(self, table_name: str, mark: str) -> EpochQuiet:
        """what the log can vouch for of ``table_name`` after ``mark``.

        :param table_name: the table
        :ptype table_name: str
        :param mark: the follower's mark
        :ptype mark: str
        :return: how far the mark may move, and whether the log has aged past it
        :rtype: EpochQuiet
        :raises GenerationUnavailableError: when the log cannot be read
        """
        ...


@runtime_checkable
class _EpochChangeWriter(Protocol):
    """a generation source that records each advance's change as it makes it."""

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        tenant: str | None = None,
    ) -> str | None:
        """advance the table's generation once and store what the advance covered.

        :param table_name: the table
        :ptype table_name: str
        :param rows: the rows the committed write changed; ``None`` when it changed the whole table
        :ptype rows: Sequence[ChangedRow] | None
        :param keys_unknown: the writer named no rows and did not change the whole table; the record
            says so and a follower that missed it is behind for that epoch. Requires ``rows=None``
        :ptype keys_unknown: bool
        :param tenant: the write's tenant, from a writer that knows it: a rowless record's key, and that of
            any row naming none; ``None`` for ``_all``
        :ptype tenant: str | None
        :return: the generation token the advance wrote, as :meth:`GenerationSource.advance`
        :rtype: str | None
        :raises GenerationUnavailableError: when the generation could not be advanced, or its
            change could not be stored, after a committed write
        :raises ValueError: when ``keys_unknown`` is set with rows, before anything is advanced
        """
        ...


def check_change_form(rows: Sequence[ChangedRow] | None, *, keys_unknown: bool) -> None:
    """refuse ``keys_unknown`` together with rows: a change is its rows, the whole table, or keys unknown.

    :param rows: the rows named, or ``None``
    :ptype rows: Sequence[ChangedRow] | None
    :param keys_unknown: whether the writer's keys are unknown
    :ptype keys_unknown: bool
    :return: nothing
    :rtype: None
    :raises ValueError: when both are given
    """
    if keys_unknown and rows is not None:
        raise ValueError("keys_unknown=True names no rows: pass rows=None")


def records_changes(source: object) -> bool:
    """whether ``source`` stores each advance's change itself (an epoch source that keeps the change log).

    A pod's source does not: its broker advances for it and names the change.

    :param source: a generation source
    :ptype source: object
    :return: whether it records changes
    :rtype: bool
    """
    return isinstance(source, _EpochChangeWriter)


async def advance_recording(
    source: GenerationSource,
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
    repair: bool = True,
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
) -> str | None:
    """advance ``table_name``'s generation through ``source``, storing the change when the source records changes.

    Every advance goes through here, so a source that keeps the epoch change log is never handed an
    advance without its change. A source that keeps none (a pod's, whose broker advances for it)
    advances as it always has.

    **An advance that does not land is never dropped.** One that fails (or is cancelled) after its write committed is
    handed, as it is, to the process's writer ledger (:meth:`~threetears.core.utils.write_ledger.WriteLedger
    .lost_advance`) before the failure is raised: the process's backstop makes it again until it lands, and the ledger's
    watermark, which the backstop publishes, is held at its start meanwhile, so a writer that dies first is announced
    by recovery (:class:`~threetears.core.collections.lost_writes.WriteBackstop`). Not handed over: a commit that did
    not land (:class:`~threetears.core.exceptions.GenerationNotCommittedError`), a change refused before anything
    was advanced (``ValueError``), and any failure on a pod's :class:`~threetears.core.backends.broker_generation
    .BrokerGenerationSource`: the pod makes no advance, so it has none to make again (below).

    :param source: the registry's generation source
    :ptype source: GenerationSource
    :param table_name: the table
    :ptype table_name: str
    :param rows: the rows the committed write changed; ``None`` when its reach is the whole table
    :ptype rows: Sequence[ChangedRow] | None
    :param keys_unknown: the writer named no rows and did not change the whole table; requires ``rows=None``
    :ptype keys_unknown: bool
    :param tenant: the write's tenant, from a writer that knows it (the schema it wrote in): a rowless
        record's key, and that of any row naming none; ``None`` for ``_all``
    :ptype tenant: str | None
    :param partition: a whole-table change's partition (:attr:`EpochChange.partition`), for a source that records it
        (``advance_with_change(partition=)``); one that does not records the whole table, which the partition narrows
    :ptype partition: Mapping[str, str] | None
    :param noted_between: a keys-unknown change's notes bracket (:attr:`EpochChange.noted_between`), for a source that
        records it; one that does not records keys unknown, which the bracket would resolve
    :ptype noted_between: tuple[datetime, datetime] | None
    :param prefixes: a whole-table change's key prefixes (:attr:`EpochChange.prefixes`), for a source that records
        them; exactly one is also named as :attr:`EpochChange.partition`, for a follower that knows only that
    :ptype prefixes: Sequence[Mapping[str, str]] | None
    :param reason: a whole-table change's reason (:data:`RESET_REASON`), for a source that records it
    :ptype reason: str | None
    :param delta_file: the commit's delta file of the table (:attr:`EpochChange.delta_file`), for a source that
        records it; one that does not records the change without it
    :ptype delta_file: str | None
    :param scopes: a keys-unknown change's scopes (:attr:`EpochChange.scopes`), for a source that records them;
        ignored on any other change
    :ptype scopes: Sequence[str] | None
    :param repair: hand a failed advance to the process's ledger for retry; ``False`` for the retry itself
    :ptype repair: bool
    :param unconfirmed_delta_file: a whole-table change's unconfirmed file, a failed load request's
        (:attr:`EpochChange.delta_file_unconfirmed`), for a source that records it; one that does not records the
        change naming no file, never naming it as ``delta_file``
    :ptype unconfirmed_delta_file: str | None
    :param unconfirmed_writer: beside ``unconfirmed_delta_file`` on a load's intent record, the loading writer's beat
        key (:attr:`EpochChange.unconfirmed_writer`), for a source that records it
    :ptype unconfirmed_writer: str | None
    :param s_min: the commit's lowest row epoch (:attr:`EpochChange.s_min`), for a source that records it
    :ptype s_min: int | None
    :param s_max: the commit's highest row epoch (:attr:`EpochChange.s_max`), for a source that records it; a source
        built before it records the change without it
    :ptype s_max: int | None
    :param cleanup_floor: the write was quiet-time cleanup's own delete, worked out against this floor
        (:attr:`EpochChange.cleanup_floor`), for a source that records it: the broker passes the floor its request
        named (``CLEANUP_FLOOR_FIELD``); ``None`` takes the one of the :func:`~threetears.core.backends
        .broker_generation.cleanup_deleting` block this advance runs in (a direct pool's cleanup), none outside one
    :ptype cleanup_floor: int | None
    :param keys_delta_file: a keys-only file naming the change's keys (:attr:`EpochChange.delta_file_keys_only`),
        for a source that records it; one built before it records the change naming no file, as before
    :ptype keys_delta_file: str | None
    :param owed_delta_file: a file the table's owning writer owes (:attr:`EpochChange.delta_file_owed`, module
        docstring), with ``owed_kind``, for a source that records it; one built before it records the change naming no
        file, as before. Never beside another file
    :ptype owed_delta_file: str | None
    :param owed_kind: what the owed file holds, one of :data:`_OWED_KINDS`
    :ptype owed_kind: OwedKind | None
    :param copy_prefixes: a whole-table change's key prefixes dropped from the copy only
        (:attr:`EpochChange.copy_prefixes`), beside its ``prefixes`` and ``delta_file``. Handed to every source that
        records changes, never dropped: a source that cannot take them fails the advance rather than record a change
        whose copies keep rows it let go
    :ptype copy_prefixes: Sequence[Mapping[str, str]] | None
    :param unconfirmed_outcome: beside ``unconfirmed_delta_file`` on a stopped load's record, exactly what of the
        request landed (:attr:`EpochChange.unconfirmed_outcome`), for a source that records it; one that does not
        records the file unconfirmed as before, which its writer confirms from L3 by key
    :ptype unconfirmed_outcome: Mapping[str, Any] | None
    :param run_deleted_at: for a whole-table change of a run deleted, each prefix's delete epoch
        (:attr:`EpochChange.run_deleted_at`), for a source that records it; one that does not records the prefixes as
        before
    :ptype run_deleted_at: Sequence[int] | None
    :param keep: the table has a durable list of delta files: the source appends its records kept until the list
        holds them (``EpochGenerationSource.advance_with_change``'s ``keep``; plan 2 T7b). A source built before it is
        handed none, and appends as before
    :ptype keep: bool
    :return: the token the advance wrote, as :meth:`GenerationSource.advance`
    :rtype: str | None
    :raises CommittedEpochHeldError: when the advance, or the record of its change, failed with a
        :class:`~threetears.core.exceptions.GenerationUnavailableError` and was handed to the process's ledger, on a
        source that makes the advance itself; it carries the ledger's entry, and ``__cause__`` the failure. On a pod's
        broker source, when the broker reported the write committed and its advance failed: the hub's ledger holds it,
        and ``entry`` is ``None``
    :raises GenerationUnavailableError: when the advance, or the record of its change, failed and was not handed
        over (``repair=False``, or a commit that did not land), or a pod's broker source named no token for the table
    :raises ValueError: when ``keys_unknown`` is set with rows, or copy prefixes are named where a record cannot carry
        them, before anything is advanced
    """
    check_change_form(rows, keys_unknown=keys_unknown)
    _check_keys_file(keys_delta_file, delta_file, unconfirmed_delta_file)
    _check_owed_alone(
        owed_delta_file,
        owed_kind,
        others=(delta_file, unconfirmed_delta_file, keys_delta_file),
        rows=bool(rows),
        reason=reason,
        prefixes=prefixes,
        s_min=s_min,
        s_max=s_max,
    )
    _check_s_min(s_min)
    _check_s_max(s_max, s_min)
    _check_delta_file(delta_file)
    copied = [dict(prefix) for prefix in copy_prefixes] if copy_prefixes else None
    _check_copy_prefixes(copied, prefixes if rows is None and not keys_unknown else None, delta_file=delta_file)
    named_scopes = list(scopes) if scopes and keys_unknown else None
    _check_scopes(named_scopes, keys_unknown=keys_unknown)
    if unconfirmed_delta_file is not None:
        _check_unconfirmed(
            unconfirmed_delta_file, delta_file, whole_table=rows is None and not keys_unknown, prefixes=prefixes
        )
    _check_unconfirmed_writer(unconfirmed_writer, unconfirmed_delta_file)
    _check_unconfirmed_outcome(unconfirmed_outcome, unconfirmed_delta_file)
    outcome = dict(unconfirmed_outcome) if unconfirmed_outcome is not None else None
    deleted_at = list(run_deleted_at) if run_deleted_at is not None else None
    _check_run_deleted_at(deleted_at, prefixes, reason, delta_file or unconfirmed_delta_file or keys_delta_file)
    # read here, in the writer's context: a retry from the ledger runs outside it and names the same floor
    cleaning = cleanup_floor if cleanup_floor is not None else cleanup_delete_floor()
    _check_cleanup_floor(cleaning)
    # a pod's source makes no advance: it hands out the token the broker's hub wrote, read from the reply in the
    # writer's own context. Its failure is the hub's report (the hub's own ledger holds that advance and lands it) or
    # that no token is here for the table; a retry from the pod's ledger runs outside the writer's context, finds no
    # reply there and fails the same way for ever, and a pod runs no backstop (WriteBackstop needs a direct L3 pool),
    # so the entry was never even retried: held, logged and counted per failed write, for the life of the pod
    if not repair or isinstance(source, BrokerGenerationSource):
        return await _advance_recording_once(
            source,
            table_name,
            rows,
            keys_unknown=keys_unknown,
            tenant=tenant,
            partition=partition,
            noted_between=noted_between,
            prefixes=prefixes,
            reason=reason,
            delta_file=delta_file,
            scopes=named_scopes,
            unconfirmed_delta_file=unconfirmed_delta_file,
            unconfirmed_writer=unconfirmed_writer,
            unconfirmed_outcome=outcome,
            s_min=s_min,
            cleanup_floor=cleaning,
            s_max=s_max,
            keys_delta_file=keys_delta_file,
            owed_delta_file=owed_delta_file,
            owed_kind=owed_kind,
            copy_prefixes=copied,
            run_deleted_at=deleted_at,
            keep=keep,
        )
    kept_rows = None if rows is None else list(rows)

    async def again() -> str | None:
        return await _advance_recording_once(
            source,
            table_name,
            kept_rows,
            keys_unknown=keys_unknown,
            tenant=tenant,
            partition=partition,
            noted_between=noted_between,
            prefixes=prefixes,
            reason=reason,
            delta_file=delta_file,
            scopes=named_scopes,
            unconfirmed_delta_file=unconfirmed_delta_file,
            unconfirmed_writer=unconfirmed_writer,
            unconfirmed_outcome=outcome,
            s_min=s_min,
            cleanup_floor=cleaning,
            s_max=s_max,
            keys_delta_file=keys_delta_file,
            owed_delta_file=owed_delta_file,
            owed_kind=owed_kind,
            copy_prefixes=copied,
            run_deleted_at=deleted_at,
            keep=keep,
        )

    try:
        return await again()
    except GenerationNotCommittedError, ValueError:
        # nothing committed, or a change refused before anything was advanced: nothing to make again
        raise
    except (Exception, asyncio.CancelledError) as exc:
        held = process_write_ledger().lost_advance(table_name, again, error=f"{type(exc).__name__}: {exc}")
        if isinstance(exc, GenerationUnavailableError):
            # the write committed and this advance is now the ledger's: said by the type and carried, so the caller
            # need not guess from the ledger, where an older entry of the table says nothing about this write. Any
            # other failure (a cancel, a transport error) goes on as it is, for the handlers written for it
            raise CommittedEpochHeldError(
                f"{exc} (the write committed; its epoch advance of {table_name!r} is held for retry)",
                table=table_name,
                entry=held,
            ) from exc
        raise


async def _advance_recording_once(
    source: GenerationSource,
    table_name: str,
    rows: Sequence[ChangedRow] | None,
    *,
    keys_unknown: bool,
    tenant: str | None,
    partition: Mapping[str, str] | None,
    noted_between: tuple[datetime, datetime] | None,
    prefixes: Sequence[Mapping[str, str]] | None,
    reason: str | None,
    delta_file: str | None,
    scopes: list[str] | None,
    unconfirmed_delta_file: str | None = None,
    unconfirmed_writer: str | None = None,
    unconfirmed_outcome: dict[str, Any] | None = None,
    s_min: int | None = None,
    cleanup_floor: int | None = None,
    s_max: int | None = None,
    keys_delta_file: str | None = None,
    owed_delta_file: str | None = None,
    owed_kind: OwedKind | None = None,
    copy_prefixes: list[dict[str, str]] | None = None,
    run_deleted_at: list[int] | None = None,
    keep: bool = False,
) -> str | None:
    """one try of :func:`advance_recording`, its change already checked.

    :param source: the registry's generation source
    :ptype source: GenerationSource
    :param table_name: the table
    :ptype table_name: str
    :param rows: the rows, ``None`` for a rowless change
    :ptype rows: Sequence[ChangedRow] | None
    :param keys_unknown: the change names no keys
    :ptype keys_unknown: bool
    :param tenant: a rowless record's tenant
    :ptype tenant: str | None
    :param partition: a whole-table change's partition
    :ptype partition: Mapping[str, str] | None
    :param noted_between: a keys-unknown change's notes bracket
    :ptype noted_between: tuple[datetime, datetime] | None
    :param prefixes: a whole-table change's key prefixes
    :ptype prefixes: Sequence[Mapping[str, str]] | None
    :param reason: a whole-table change's reason
    :ptype reason: str | None
    :param delta_file: the commit's delta file of the table
    :ptype delta_file: str | None
    :param scopes: a keys-unknown change's scopes
    :ptype scopes: list[str] | None
    :param unconfirmed_delta_file: a failed load request's file, unconfirmed
    :ptype unconfirmed_delta_file: str | None
    :param unconfirmed_writer: the loading writer's beat key beside it, on a load's intent record
    :ptype unconfirmed_writer: str | None
    :param unconfirmed_outcome: beside it, a stopped load's outcome
    :ptype unconfirmed_outcome: dict[str, Any] | None
    :param s_min: the commit's lowest row epoch
    :ptype s_min: int | None
    :param cleanup_floor: the floor of quiet-time cleanup's delete the write was, or None
    :ptype cleanup_floor: int | None
    :param s_max: the commit's highest row epoch
    :ptype s_max: int | None
    :param keys_delta_file: a keys-only file naming the change's keys
    :ptype keys_delta_file: str | None
    :param owed_delta_file: a file the table's owner owes
    :ptype owed_delta_file: str | None
    :param owed_kind: what it holds
    :ptype owed_kind: OwedKind | None
    :param copy_prefixes: a whole-table change's key prefixes dropped from the copy only
    :ptype copy_prefixes: list[dict[str, str]] | None
    :param run_deleted_at: a run deleted's delete epoch a prefix
    :ptype run_deleted_at: list[int] | None
    :param keep: the table's records are appended kept until its durable list holds them
    :ptype keep: bool
    :return: the token the advance wrote
    :rtype: str | None
    :raises GenerationUnavailableError: when the advance, or the record of its change, failed
    """
    if isinstance(source, _EpochChangeWriter):
        extra: dict[str, Any] = {}
        if tenant is not None:
            extra["tenant"] = tenant
        whole = rows is None and not keys_unknown
        check_whole_reach(prefixes, reason, whole_table=whole)
        if prefixes and len(prefixes) == 1 and not partition:
            partition = prefixes[0]
        if partition and whole and _takes(source, "partition"):
            extra["partition"] = dict(partition)
        if prefixes and _takes(source, "prefixes"):
            extra["prefixes"] = [dict(prefix) for prefix in prefixes]
            if run_deleted_at is not None and _takes(source, "run_deleted_at"):
                # a source built before it records the prefixes as before: a copy of an opted-in table reloads
                extra["run_deleted_at"] = list(run_deleted_at)
        if reason is not None and _takes(source, "reason"):
            extra["reason"] = reason
        if noted_between is not None and keys_unknown and _takes(source, "noted_between"):
            extra["noted_between"] = noted_between
        if delta_file is not None and _takes(source, "delta_file"):
            extra["delta_file"] = delta_file
        if scopes and keys_unknown and _takes(source, "scopes"):
            extra["scopes"] = scopes
        if unconfirmed_delta_file is not None and _takes(source, "unconfirmed_delta_file"):
            # a source built before the field records the load naming no file: never the file as confirmed
            extra["unconfirmed_delta_file"] = unconfirmed_delta_file
            if unconfirmed_writer is not None and _takes(source, "unconfirmed_writer"):
                # a source built before it records the intent as a stopped load's record: the writer then confirms it
                # when asked, as decision 43 does, which the loading hub's own later record supersedes
                extra["unconfirmed_writer"] = unconfirmed_writer
            if unconfirmed_outcome is not None and _takes(source, "unconfirmed_outcome"):
                # a source built before it records the file unconfirmed as before: its writer confirms it from L3
                extra["unconfirmed_outcome"] = unconfirmed_outcome
        if s_min is not None and _takes(source, "s_min"):
            extra["s_min"] = s_min
        if s_max is not None and _takes(source, "s_max"):
            # a source built before it records the commit's s_min alone: its list entry names no bracket (s_max null)
            extra["s_max"] = s_max
        if keys_delta_file is not None and _takes(source, "keys_delta_file"):
            # a source built before it records the change naming no file: read as before, never a file's null rows
            extra["keys_delta_file"] = keys_delta_file
        if owed_delta_file is not None and _takes(source, "owed_delta_file") and _takes(source, "owed_kind"):
            # a source built before it records the change naming no file: read as before, never a file not yet written
            extra["owed_delta_file"] = owed_delta_file
            extra["owed_kind"] = owed_kind
        if cleanup_floor is not None and _takes(source, "cleanup_floor"):
            # a source built before it records cleanup's delete as any write's: a change-log gate then hears it
            extra["cleanup_floor"] = cleanup_floor
        if keep and _takes(source, "keep"):
            # a source built before it appends the records as before: they age out with the log (plan 2 T7b)
            extra["keep"] = True
        if copy_prefixes:
            # handed whatever the source takes: one that cannot record them fails here, never a record that lets every
            # copy keep the rows the commit let go
            extra["copy_prefixes"] = copy_prefixes
        return await source.advance_with_change(table_name, rows, keys_unknown=keys_unknown, **extra)
    return await source.advance(table_name)


def _takes(source: object, field: str) -> bool:
    """whether ``source``'s ``advance_with_change`` takes ``field``: a source built before it is handed none.

    :param source: a source that records changes
    :ptype source: object
    :param field: the keyword (``partition``, ``noted_between``)
    :ptype field: str
    :return: whether it takes it
    :rtype: bool
    """
    method = getattr(source, "advance_with_change", None)
    return method is not None and field in inspect.signature(method).parameters


def changed_row_runs(table_name: str, rows: Sequence[ChangedRow]) -> list[list[ChangedRow]]:
    """split a commit's rows into consecutive runs whose records each fit the record bound.

    A commit of more rows than one record holds is recorded as one epoch per run, in order, so a
    follower that missed it applies every row by key; nothing becomes a whole-table change for its size.

    :param table_name: the table, for the error
    :ptype table_name: str
    :param rows: the rows the commit changed, at least one
    :ptype rows: Sequence[ChangedRow]
    :return: the runs, in order; one run when every row fits in one record
    :rtype: list[list[ChangedRow]]
    :raises ChangeRecordTooLargeError: when one row alone is past the bound, so no record can name it; counted
    """
    budget = _EPOCH_CHANGE_MAX_RECORD_BYTES - _RECORD_OVERHEAD_BYTES
    runs: list[list[ChangedRow]] = []
    run: list[ChangedRow] = []
    used = 0
    for row in rows:
        # measured as the fullest form any record stores it in, so every record of the run fits
        size = len(row.model_dump_json()) + 1
        if size > budget:
            raise record_too_large(
                f"a changed row of {table_name!r} is {size} bytes, past the {budget}-byte record bound: no epoch "
                f"record can name it",
                table_name,
                size,
                budget,
            )
        if run and used + size > budget:
            runs.append(run)
            run, used = [], 0
        run.append(row)
        used += size
    if run:
        runs.append(run)
    return runs


@dataclass(frozen=True, slots=True)
class PrefixRun:
    """one record's share of a whole-table change's key prefixes (:func:`changed_prefix_runs`).

    :ivar prefixes: its prefixes, in the change's order
    :ivar deleted_at: each prefix's delete epoch (:attr:`EpochChange.run_deleted_at`), in the same order; empty when the
        change names none
    :ivar size: the bytes its prefixes and delete epochs take in the record, at most (escaped as JSON; a prefix named
        alone counted twice, since the record names it also as the older ``partition``), the record's own fields aside
    """

    prefixes: tuple[Mapping[str, str], ...]
    deleted_at: tuple[int, ...]
    size: int


def changed_prefix_runs(
    table_name: str, prefixes: Sequence[Mapping[str, str]], deleted_at: Sequence[int] = ()
) -> list[PrefixRun]:
    """split a whole-table change's key prefixes into consecutive runs whose records each fit the record bound.

    The prefixes' counterpart of :func:`changed_row_runs`: a change naming more prefixes than one record holds is
    recorded as one whole-table record per run, in order, each naming its own prefixes (and their delete epochs), so a
    follower drops exactly every prefix; nothing becomes a plain whole-table change for its size. Why (2026-12-05): a
    restore names each table's runs deleted since its floor in one record (``table_restore.run_marker_changes``), and
    after a whole load (3,734 runs) the record of ``lsf_county_projections`` was 392,639 bytes, past the 262,144-byte
    bound: the restore raised on every pass, was never labelled, and every follower stayed behind until it restarted.

    :param table_name: the table, for the error
    :ptype table_name: str
    :param prefixes: the change's key prefixes, at least one
    :ptype prefixes: Sequence[Mapping[str, str]]
    :param deleted_at: each prefix's delete epoch, one a prefix in its order; empty for none
    :ptype deleted_at: Sequence[int]
    :return: the runs, in order; one run when every prefix fits in one record
    :rtype: list[PrefixRun]
    :raises ValueError: when ``deleted_at`` names some epochs but not one a prefix
    :raises ChangeRecordTooLargeError: when one prefix alone is past the bound, so no record can name it; counted
    """
    if deleted_at and len(deleted_at) != len(prefixes):
        raise ValueError(f"a run's delete epochs are one a prefix: {len(deleted_at)} for {len(prefixes)} prefixes")
    budget = _EPOCH_CHANGE_MAX_RECORD_BYTES - _RECORD_OVERHEAD_BYTES
    runs: list[PrefixRun] = []
    # function-local: the run being filled
    run: list[Mapping[str, str]] = []
    epochs: list[int] = []
    first = 0
    used = 0
    for index, prefix in enumerate(prefixes):
        # measured escaped to ASCII, never less than the record's own UTF-8 form, plus its separator
        named = len(json.dumps(dict(prefix), separators=(",", ":"))) + 1
        size = named + (len(str(deleted_at[index])) + 1 if deleted_at else 0)
        # alone in its run, a prefix is named twice (also as the older partition)
        if size + named > budget:
            raise record_too_large(
                f"a key prefix of {table_name!r} takes {size + named} bytes, past the {budget}-byte record bound: no "
                f"epoch record can name it",
                table_name,
                size + named,
                budget,
            )
        if run and used + size > budget:
            runs.append(PrefixRun(tuple(run), tuple(epochs), used + first if len(run) == 1 else used))
            run, epochs, used = [], [], 0
        if not run:
            first = named
        run.append(prefix)
        if deleted_at:
            epochs.append(deleted_at[index])
        used += size
    if run:
        runs.append(PrefixRun(tuple(run), tuple(epochs), used + first if len(run) == 1 else used))
    return runs


def record_too_large(message: str, table_name: str, size: int, limit: int | None) -> ChangeRecordTooLargeError:
    """the refusal of a record for its size, counted as it is made (:data:`_RECORDS_REFUSED`).

    Every size refusal of a change record is made here: a row or a prefix alone past the split budget
    (:func:`changed_row_runs`, :func:`changed_prefix_runs`), a built record past the bound (:func:`_within_bound`),
    and a record the log itself refused for its size at the append (the writer's ``_append``: an L2-first record,
    stored whole, is not held to the bound). The caller raises it; nothing of the record is appended.

    :param message: what was refused, naming its size and the limit
    :ptype message: str
    :param table_name: the table
    :ptype table_name: str
    :param size: the bytes it would take
    :ptype size: int
    :param limit: the bytes it may take; ``None`` when the log refused it without saying its limit
    :ptype limit: int | None
    :return: the error to raise
    :rtype: ChangeRecordTooLargeError
    """
    _RECORDS_REFUSED.labels(table=table_name).inc()
    return ChangeRecordTooLargeError(message, table=table_name, size=size, limit=limit)


def _within_bound(stored: bytes, table_name: str) -> bytes:
    """``stored``, refused when it is past the record bound.

    :param stored: a record as stored
    :ptype stored: bytes
    :param table_name: the table, for the error
    :ptype table_name: str
    :return: ``stored``
    :rtype: bytes
    :raises ChangeRecordTooLargeError: when it is past the bound, counted; the caller splits with
        :func:`changed_row_runs` (or a whole-table change's prefixes with :func:`changed_prefix_runs`)
    """
    if len(stored) > _EPOCH_CHANGE_MAX_RECORD_BYTES:
        raise record_too_large(
            f"an epoch record of {table_name!r} is {len(stored)} bytes, past the {_EPOCH_CHANGE_MAX_RECORD_BYTES}-byte "
            f"bound: split its rows with changed_row_runs (its prefixes with changed_prefix_runs)",
            table_name,
            len(stored),
            _EPOCH_CHANGE_MAX_RECORD_BYTES,
        )
    return stored


def epoch_change_record(
    table_name: str,
    token: str,
    rows: Sequence[ChangedRow] | None,
    *,
    keys_unknown: bool = False,
    reach: WholeReach | None = None,
) -> bytes:
    """the stored form of the change one advance made.

    A record past :data:`_EPOCH_CHANGE_MAX_RECORD_BYTES` is refused: the caller records a large
    commit as one advance per run of :func:`changed_row_runs`.

    :param table_name: the table
    :ptype table_name: str
    :param token: the generation the advance wrote
    :ptype token: str
    :param rows: the rows it covered; ``None`` when its reach is the whole table, or its keys unknown
    :ptype rows: Sequence[ChangedRow] | None
    :param keys_unknown: the writer named no rows and did not change the whole table; requires ``rows=None``
    :ptype keys_unknown: bool
    :param reach: a whole-table change's key prefixes or reason (:attr:`EpochChange.prefixes`,
        :attr:`EpochChange.reason`)
    :ptype reach: WholeReach | None
    :return: the record, as stored
    :rtype: bytes
    :raises ValueError: when ``keys_unknown`` is set with rows, or a reach on a change that is not whole-table
    :raises ChangeRecordTooLargeError: when the record is past the bound; counted
    """
    check_change_form(rows, keys_unknown=keys_unknown)
    prefixes = [dict(prefix) for prefix in reach.prefixes] if reach is not None and reach.prefixes else None
    copied = [dict(prefix) for prefix in reach.copy_prefixes] if reach is not None and reach.copy_prefixes else None
    record = EpochChange(
        table=table_name,
        token=token,
        whole_table=rows is None and not keys_unknown,
        keys_unknown=keys_unknown,
        rows=list(rows) if rows is not None else [],
        partition=prefixes[0] if prefixes is not None and len(prefixes) == 1 else None,
        prefixes=prefixes,
        reason=reach.reason if reach is not None else None,
        # the record names the commit's delta file of the table (named_delta_files): a copy prefix is that file's clear
        delta_file=named_delta_files().get(table_name) if copied else None,
        copy_prefixes=copied,
    )
    return _within_bound(record.model_dump_json().encode("utf-8"), table_name)


def read_epoch_change(raw: bytes, table_name: str, token: str) -> EpochChange:
    """the change record stored as ``raw``, checked to be the one of ``table_name`` at ``token``.

    :param raw: the stored record
    :ptype raw: bytes
    :param table_name: the table it must be of
    :ptype table_name: str
    :param token: the generation it must be of
    :ptype token: str
    :return: the record
    :rtype: EpochChange
    :raises GenerationUnavailableError: when it is malformed, or is another epoch's
    """
    try:
        record = EpochChange.model_validate_json(raw)
    except ValidationError as exc:
        raise GenerationUnavailableError(
            f"the change record of {table_name!r} at {token!r} is malformed: {exc}"
        ) from exc
    if record.table != table_name or record.token != token:
        raise GenerationUnavailableError(
            f"the change record stored for {table_name!r} at {token!r} is of {record.table!r} at {record.token!r}"
        )
    return record


class _EpochBody(BaseModel):
    """an epoch's change as a change log stores it: the stream's sequence numbers it, so it names no token."""

    model_config = ConfigDict(ser_json_bytes="base64", val_json_bytes="base64")

    table: str
    whole_table: bool = False
    keys_unknown: bool = False
    rows: list[ChangedRow] = []
    partition: dict[str, str] | None = None
    prefixes: list[dict[str, str]] | None = None
    reason: str | None = None
    noted_between: tuple[datetime, datetime] | None = None
    database: str | None = None
    delta_file: str | None = None
    #: named only on a keys-unknown record
    scopes: list[str] | None = None
    #: a failed load request's file (module docstring): named only on a whole-table record, never beside delta_file;
    #: a reader built before it ignores it, and reads the record as a load naming no file
    unconfirmed_delta_file: str | None = None
    #: the loading writer's beat key, beside unconfirmed_delta_file on a load's intent record; a reader built before
    #: it ignores it
    unconfirmed_writer: str | None = None
    #: the commit's lowest row epoch, on every record of it; last, so a keyed record's form (cut from a record naming
    #: none) is unchanged, and a reader built before it ignores it
    s_min: int | None = None
    #: on a record of quiet-time cleanup's own delete, the floor it was worked out against; after s_min, so a keyed
    #: record's form (cut from a record naming none) is unchanged, and a reader built before it ignores it
    cleanup_floor: int | None = None
    #: on a record naming a delta file, its place among its commit's records naming it (:attr:`EpochChange.part`);
    #: after cleanup_floor, so a keyed record's form (cut from a record naming no file) is unchanged, and a reader
    #: built before it ignores it
    part: tuple[int, int] | None = None
    #: the commit's highest row epoch, on every record of it beside s_min (:attr:`EpochChange.s_max`); after part, so a
    #: keyed record's form (cut from a record naming none) is unchanged, before part_from, which stays last; a reader
    #: built before it ignores it
    s_max: int | None = None
    #: a keys-only file (module docstring), never beside delta_file or unconfirmed_delta_file; before part_from, which
    #: stays last; a reader built before it ignores it and reads the record as naming no file
    keys_delta_file: str | None = None
    #: a file the table's owning writer owes (module docstring), alone, beside its kind; before part_from, which stays
    #: last; a reader built before them ignores both and reads the record as naming no file
    owed_delta_file: str | None = None
    owed_kind: OwedKind | None = None
    #: key prefixes the commit dropped from the copy only (:attr:`EpochChange.copy_prefixes`), on a whole-table record
    #: naming its delta file; before part_from, which stays last
    copy_prefixes: list[dict[str, str]] | None = None
    #: beside unconfirmed_delta_file on a stopped load's record, what of it landed (module docstring); before
    #: part_from, which stays last; a reader built before it ignores it, and read as stored (Any): one that does not
    #: read whole is read as none, never as a malformed record
    unconfirmed_outcome: Any = None
    #: on a whole-table record of a run deleted, each prefix's delete epoch (module docstring); before part_from,
    #: which stays last; a reader built before it ignores it, and read as stored (Any): one that does not read whole
    #: is read as none, never as a malformed record
    run_deleted_at: Any = None
    #: on a restored log's record, True (module docstring); stored only when True, before part_from, which stays last,
    #: so every other record's body is unchanged; a reader built before it ignores it, and read as stored (Any):
    #: anything but True on the restore's own form is read as not restored, never as a malformed record
    restored: Any = None
    #: a later part's first record's sequence (:attr:`EpochChange.part_from`), added to a body already made once that
    #: record is appended (:func:`epoch_body_from`)
    part_from: int | None = None
    #: on a record of quiet-time cleanup's own delete, the sequence of its key's newest record that is not cleanup's
    #: (:func:`epoch_body_naming_data`), added as the record is appended, just before prev; a reader built before it
    #: ignores it, and reads the record as data
    newest_data: int | None = None
    #: last of all: the sequence of the key's previous record (:func:`epoch_body_naming_prev`), added as the record is
    #: appended; a reader built before it ignores it (plan 2 T7b, option B)
    prev: int | None = None


def epoch_change_body(
    table_name: str,
    rows: Sequence[ChangedRow] | None,
    *,
    keys_unknown: bool = False,
    partition: Mapping[str, str] | None = None,
    noted_between: tuple[datetime, datetime] | None = None,
    prefixes: Sequence[Mapping[str, str]] | None = None,
    reason: str | None = None,
    database: str | None = None,
    delta_file: str | None = None,
    scopes: Sequence[str] | None = None,
    unconfirmed_delta_file: str | None = None,
    unconfirmed_writer: str | None = None,
    s_min: int | None = None,
    cleanup_floor: int | None = None,
    part: tuple[int, int] | None = None,
    s_max: int | None = None,
    keys_delta_file: str | None = None,
    owed_delta_file: str | None = None,
    owed_kind: OwedKind | None = None,
    copy_prefixes: Sequence[Mapping[str, str]] | None = None,
    unconfirmed_outcome: Mapping[str, Any] | None = None,
    run_deleted_at: Sequence[int] | None = None,
    restored: bool = False,
) -> bytes:
    """the stored form of a change for a log whose sequence is the epoch, so the record carries no token.

    A record past the record bound is refused, as :func:`epoch_change_record` refuses it: the caller
    splits a large commit's rows with :func:`changed_row_runs`. A record whose rows carry their values is
    the commit itself, so it is stored whole, and the log refuses it if it is past the log's own limit.

    :param table_name: the table
    :ptype table_name: str
    :param rows: the rows changed; ``None`` for the whole table, or with ``keys_unknown``
    :ptype rows: Sequence[ChangedRow] | None
    :param keys_unknown: the writer named no rows; requires ``rows=None``
    :ptype keys_unknown: bool
    :param partition: for a whole-table change that is a load from files, the columns its rows hold and their values
        (:attr:`EpochChange.partition`); requires ``rows=None`` and not ``keys_unknown``
    :ptype partition: Mapping[str, str] | None
    :param noted_between: for a keys-unknown change, its notes bracket (:attr:`EpochChange.noted_between`)
    :ptype noted_between: tuple[datetime, datetime] | None
    :param prefixes: for a whole-table change of a load or a clear, its key prefixes (:attr:`EpochChange.prefixes`)
    :ptype prefixes: Sequence[Mapping[str, str]] | None
    :param reason: for a whole-table change, its reason (:attr:`EpochChange.reason`)
    :ptype reason: str | None
    :param database: the database the change was written in (:attr:`EpochChange.database`); ``None`` names none
    :ptype database: str | None
    :param delta_file: the commit's delta file of the table (:attr:`EpochChange.delta_file`); ``None`` names none
    :ptype delta_file: str | None
    :param scopes: for a keys-unknown change, the scopes its commit touched (:attr:`EpochChange.scopes`); ``None``
        names none
    :ptype scopes: Sequence[str] | None
    :param unconfirmed_delta_file: for a whole-table change of key prefixes, a failed load request's file, stored under
        its own field (:attr:`EpochChange.delta_file_unconfirmed`); ``None`` names none
    :ptype unconfirmed_delta_file: str | None
    :param unconfirmed_writer: beside ``unconfirmed_delta_file`` on a load's intent record, the loading writer's beat
        key (:attr:`EpochChange.unconfirmed_writer`); ``None`` names none
    :ptype unconfirmed_writer: str | None
    :param s_min: the commit's lowest row epoch (:attr:`EpochChange.s_min`); ``None`` names none
    :ptype s_min: int | None
    :param cleanup_floor: for a record of quiet-time cleanup's own delete, its floor (:attr:`EpochChange
        .cleanup_floor`); ``None`` for any other write
    :ptype cleanup_floor: int | None
    :param part: on a record naming a delta file, ``(index, count)`` among its commit's records naming it
        (:attr:`EpochChange.part`); a later part's ``part_from`` is added once the first is appended
        (:func:`epoch_body_from`). ``None`` names none
    :ptype part: tuple[int, int] | None
    :param s_max: the commit's highest row epoch (:attr:`EpochChange.s_max`); ``None`` names none
    :ptype s_max: int | None
    :param keys_delta_file: a keys-only file naming the change's keys (:attr:`EpochChange.delta_file_keys_only`),
        stored under its own field; never beside ``delta_file`` or ``unconfirmed_delta_file``. ``None`` names none
    :ptype keys_delta_file: str | None
    :param owed_delta_file: a file the table's owner owes (:attr:`EpochChange.delta_file_owed`), stored under its own
        field beside ``owed_kind``; never beside another file. ``None`` names none
    :ptype owed_delta_file: str | None
    :param owed_kind: what the owed file holds, one of :data:`_OWED_KINDS`
    :ptype owed_kind: OwedKind | None
    :param copy_prefixes: key prefixes the commit dropped from the copy only (:attr:`EpochChange.copy_prefixes`);
        only beside ``prefixes`` and ``delta_file``. ``None`` names none
    :ptype copy_prefixes: Sequence[Mapping[str, str]] | None
    :param unconfirmed_outcome: beside ``unconfirmed_delta_file`` on a stopped load's record, what of it landed
        (:attr:`EpochChange.unconfirmed_outcome`); ``None`` names none
    :ptype unconfirmed_outcome: Mapping[str, Any] | None
    :param run_deleted_at: on a whole-table change of a run deleted, each prefix's delete epoch
        (:attr:`EpochChange.run_deleted_at`); ``None`` names none
    :ptype run_deleted_at: Sequence[int] | None
    :param restored: the record is a restored change log's (:attr:`EpochChange.restored`): keys unknown with a bracket,
        no file, no scopes
    :ptype restored: bool
    :return: the stored body
    :rtype: bytes
    :raises ValueError: when ``keys_unknown`` is set with rows, a partition with either, a delta file name that is
        not one (:func:`_check_delta_file`), or ``restored`` on any other form than a restore's
    :raises ChangeRecordTooLargeError: when a record naming rows without their values is past the bound; counted
    """
    check_change_form(rows, keys_unknown=keys_unknown)
    _check_delta_file(delta_file)
    if partition is not None and (rows is not None or keys_unknown):
        raise ValueError("a partition narrows a whole-table change: pass rows=None without keys_unknown")
    _check_noted_between(noted_between, keys_unknown=keys_unknown)
    _check_scopes(scopes, keys_unknown=keys_unknown)
    check_whole_reach(prefixes, reason, whole_table=rows is None and not keys_unknown)
    copied = [dict(prefix) for prefix in copy_prefixes] if copy_prefixes is not None else None
    _check_copy_prefixes(copied, prefixes, delta_file=delta_file)
    if unconfirmed_delta_file is not None:
        _check_unconfirmed(
            unconfirmed_delta_file, delta_file, whole_table=rows is None and not keys_unknown, prefixes=prefixes
        )
    _check_unconfirmed_writer(unconfirmed_writer, unconfirmed_delta_file)
    _check_unconfirmed_outcome(unconfirmed_outcome, unconfirmed_delta_file)
    _check_s_min(s_min)
    _check_s_max(s_max, s_min)
    _check_cleanup_floor(cleanup_floor)
    _check_keys_file(keys_delta_file, delta_file, unconfirmed_delta_file)
    _check_owed_alone(
        owed_delta_file,
        owed_kind,
        others=(delta_file, unconfirmed_delta_file, keys_delta_file),
        rows=bool(rows),
        reason=reason,
        prefixes=prefixes,
        s_min=s_min,
        s_max=s_max,
    )
    _check_part(
        part,
        None,
        named_file=delta_file is not None
        or unconfirmed_delta_file is not None
        or keys_delta_file is not None
        or owed_delta_file is not None,
    )
    _check_run_deleted_at(run_deleted_at, prefixes, reason, delta_file or unconfirmed_delta_file or keys_delta_file)
    if restored and not _restored_form(
        keys_unknown=keys_unknown,
        noted_between=noted_between,
        delta_file=delta_file or unconfirmed_delta_file or keys_delta_file or owed_delta_file,
        scopes=scopes,
    ):
        raise ValueError(_RESTORED_FORM)
    body = _EpochBody(
        table=table_name,
        whole_table=rows is None and not keys_unknown,
        keys_unknown=keys_unknown,
        rows=list(rows) if rows is not None else [],
        partition=dict(partition) if partition else None,
        prefixes=[dict(prefix) for prefix in prefixes] if prefixes else None,
        reason=reason,
        noted_between=noted_between,
        database=database,
        delta_file=delta_file,
        scopes=list(scopes) if scopes is not None else None,
        unconfirmed_delta_file=unconfirmed_delta_file,
        unconfirmed_writer=unconfirmed_writer,
        s_min=s_min,
        cleanup_floor=cleanup_floor,
        part=part,
        s_max=s_max,
        keys_delta_file=keys_delta_file,
        owed_delta_file=owed_delta_file,
        owed_kind=owed_kind,
        copy_prefixes=copied,
        unconfirmed_outcome=dict(unconfirmed_outcome) if unconfirmed_outcome is not None else None,
        run_deleted_at=list(run_deleted_at) if run_deleted_at is not None else None,
        restored=True if restored else None,
    )
    stored = body.model_dump_json(exclude_none=True).encode("utf-8")
    carries_values = rows is not None and any(row.value is not None for row in rows)
    return stored if carries_values else _within_bound(stored, table_name)


#: the stored body's last field, a later part's first record's sequence (:attr:`EpochChange.part_from`)
_PART_FROM_FIELD: Final = b',"part_from":'


def epoch_body_from(body: bytes, first: int) -> bytes:
    """``body`` (:func:`epoch_change_body`'s, a later part of its commit) naming the sequence its commit's first record
    was appended at (:attr:`EpochChange.part_from`): known only once that record is appended, after every body was
    made and checked, so added as the body's last field (:class:`_EpochBody` orders it last), not by making the body
    again. The few bytes it adds are within the record overhead every row run keeps free (:func:`changed_row_runs`).

    :param body: a stored body naming a later part (``part`` with index above 0) and no ``part_from``
    :ptype body: bytes
    :param first: the first record's log sequence
    :ptype first: int
    :return: the body naming it
    :rtype: bytes
    :raises ValueError: when ``first`` is no sequence, or ``body`` is not a JSON object or names one already
    """
    if first < 1:
        raise ValueError(f"a record's part_from is a log sequence, at least 1: got {first}")
    if not body.endswith(b"}") or _PART_FROM_FIELD in body:
        raise ValueError("a later part's body is a stored record naming no part_from yet")
    return body[:-1] + _PART_FROM_FIELD + str(first).encode() + b"}"


#: the stored body's last field once appended: the sequence of its key's previous record (:func:`epoch_body_naming_prev`)
_PREV_FIELD: Final = b',"prev":'
#: the most bytes the field and its value take at the body's end: the field, a sequence of up to 19 digits, the brace
_PREV_TAIL_BYTES: Final = len(_PREV_FIELD) + 19 + 1


def epoch_body_naming_prev(body: bytes, prev: int) -> bytes:
    """``body`` naming the sequence of its key's previous record, the record a reader must have met just before it
    (plan 2 T7b, option B: the owner's ruling). Added at the append, after every other field (``part_from``
    included), since only the append knows it: the writer names the key's last record it appends after, and the log
    refuses the append if that is not the key's last record (``Nats-Expected-Last-Subject-Sequence``). ``0`` names
    none. The few bytes it adds are within the record overhead every row run keeps free (:func:`changed_row_runs`).

    :param body: a stored body naming no previous record yet
    :ptype body: bytes
    :param prev: the previous record's sequence, ``0`` for none
    :ptype prev: int
    :return: the body naming it
    :rtype: bytes
    :raises ValueError: when ``prev`` is negative, or ``body`` is not a JSON object or names one already
    """
    if prev < 0:
        raise ValueError(f"a record's previous record is a log sequence, or 0 for none: got {prev}")
    if not body.endswith(b"}") or stored_prev(body) is not None:
        raise ValueError("a body names its key's previous record once, as it is appended")
    return body[:-1] + _PREV_FIELD + str(prev).encode() + b"}"


def stored_prev(raw: bytes) -> int | None:
    """the sequence of its key's previous record a stored body names (:func:`epoch_body_naming_prev`), read off its
    last bytes without parsing the body again; ``None`` when it names none (a writer built before it).

    Why the tail: the field is only ever added last, so a reader walking a night of records does not parse each body
    twice. A body that names none ends with another field: a JSON string's quote inside a value is escaped, and a
    nested object's own close is followed by the body's, so no other bytes end as ``,"prev":<digits>}``.

    :param raw: the stored body
    :ptype raw: bytes
    :return: the sequence, or ``None``
    :rtype: int | None
    """
    tail = raw[-_PREV_TAIL_BYTES:]
    at = tail.rfind(_PREV_FIELD)
    if at < 0 or not tail.endswith(b"}"):
        return None
    digits = tail[at + len(_PREV_FIELD) : -1]
    return int(digits) if digits.isdigit() else None


#: on a record of quiet-time cleanup's own delete, the field just before ``prev``: the sequence of its key's newest
#: record that is not cleanup's (:func:`epoch_body_naming_data`)
_NEWEST_DATA_FIELD: Final = b',"newest_data":'
#: the stored tail a cleanup record ends with once appended: its newest data record, then its previous record
_NEWEST_DATA_TAIL: Final = re.compile(rb',"newest_data":(\d{1,19}),"prev":\d{1,19}\}$')
#: the most bytes both fields take at the body's end
_NEWEST_DATA_TAIL_BYTES: Final = len(_NEWEST_DATA_FIELD) + 19 + _PREV_TAIL_BYTES


def epoch_body_naming_data(body: bytes, newest_data: int) -> bytes:
    """a cleanup record's ``body`` naming the sequence of its key's newest record that is not quiet-time cleanup's
    (``0`` for none), added at the append just before ``prev`` (:func:`epoch_body_naming_prev`), since only the
    append knows it: the writer knows the key's last record, and that record's own newest data record.

    WHY (owner's ruling 2026-12-15, run 27 of ``diagnosis-rebuilt-cuts-token-drift``): a cleanup record changes nothing
    a reader sees, so it is never where a table's data stands. A copy's start and the writer's quiet pass read the
    table's newest record by key (``ChangeLog.last``), and with cleanup running that record was cleanup's 96% of the
    time: two copies of identical rows started 86 s apart held 952022 and 962963. With this field, that same keyed read
    says where the data stands, and no read is added. A record from a writer built before it names none, and is read
    as data (as every record was).

    :param body: a stored body of cleanup's own delete, naming no previous record yet
    :ptype body: bytes
    :param newest_data: the key's newest record before it that is not cleanup's, ``0`` for none
    :ptype newest_data: int
    :return: the body naming it
    :rtype: bytes
    :raises ValueError: when ``newest_data`` is negative, or ``body`` is not a JSON object or names a previous record
    """
    if newest_data < 0:
        raise ValueError(f"a record's newest data record is a log sequence, or 0 for none: got {newest_data}")
    if not body.endswith(b"}") or stored_prev(body) is not None:
        raise ValueError("a body names its newest data record before its previous record, as it is appended")
    return body[:-1] + _NEWEST_DATA_FIELD + str(newest_data).encode() + b"}"


def _stored_newest_data(raw: bytes) -> int | None:
    """the sequence of its key's newest data record a stored cleanup record names (:func:`epoch_body_naming_data`),
    read off its last bytes as :func:`stored_prev` is; ``None`` for a record naming none: every record that is not
    cleanup's (it is its own key's newest data), and a cleanup record of a writer built before the field.

    :param raw: the stored body
    :ptype raw: bytes
    :return: the sequence, or ``None``
    :rtype: int | None
    """
    found = _NEWEST_DATA_TAIL.search(raw[-_NEWEST_DATA_TAIL_BYTES:])
    return None if found is None else int(found.group(1))


def entry_newest_data(seq: int, raw: bytes) -> int:
    """the sequence of the newest record that is not quiet-time cleanup's, at or before a key's record stored as
    ``raw`` at ``seq``: the one it names when it is cleanup's (:func:`_stored_newest_data`), else itself.

    :param seq: the record's log sequence
    :ptype seq: int
    :param raw: its stored body
    :ptype raw: bytes
    :return: the sequence, ``0`` for none
    :rtype: int
    """
    named = _stored_newest_data(raw)
    return seq if named is None else named


def read_epoch_change_body(raw: bytes, table_name: str, token: str) -> EpochChange:
    """the change a log stored as ``raw`` at the epoch ``token``, checked to be ``table_name``'s.

    :param raw: the stored body
    :ptype raw: bytes
    :param table_name: the table it must be of
    :ptype table_name: str
    :param token: the epoch the log numbered it
    :ptype token: str
    :return: the record
    :rtype: EpochChange
    :raises GenerationUnavailableError: when it is malformed, or another table's
    """
    try:
        body = _EpochBody.model_validate_json(raw)
        record = EpochChange(
            table=body.table,
            token=token,
            whole_table=body.whole_table,
            keys_unknown=body.keys_unknown,
            rows=body.rows,
            partition=body.partition,
            prefixes=body.prefixes,
            reason=body.reason,
            noted_between=body.noted_between,
            database=body.database,
            # an unconfirmed file is read under the one name every reader of a record's file takes, marked so: each
            # that applies a file checks the mark (module docstring)
            delta_file=body.owed_delta_file
            if body.owed_delta_file is not None
            else body.keys_delta_file
            if body.keys_delta_file is not None
            else body.delta_file
            if body.unconfirmed_delta_file is None
            else body.unconfirmed_delta_file,
            scopes=body.scopes,
            # an owed file is read as unconfirmed, so every reader that waits on one waits on it (module docstring)
            delta_file_unconfirmed=body.unconfirmed_delta_file is not None or body.owed_delta_file is not None,
            unconfirmed_writer=body.unconfirmed_writer,
            # kept only as a mapping beside an unconfirmed file: anything else is read as none (today's reading), never
            # as a malformed record
            unconfirmed_outcome=(
                dict(body.unconfirmed_outcome)
                if body.unconfirmed_delta_file is not None and isinstance(body.unconfirmed_outcome, Mapping)
                else None
            ),
            s_min=body.s_min,
            cleanup_floor=body.cleanup_floor,
            part=body.part,
            part_from=body.part_from,
            s_max=body.s_max,
            delta_file_keys_only=body.keys_delta_file is not None or body.owed_kind == OWED_KEYS,
            delta_file_owed=body.owed_kind if body.owed_delta_file is not None else None,
            copy_prefixes=body.copy_prefixes,
            # kept only whole, one a prefix of a record naming no reason and no file but an owed one (a load's own
            # file and a keys-only file are judged here too): anything else is read as none (today's reading), never
            # as a malformed record
            run_deleted_at=(
                _read_run_deleted_at(body.run_deleted_at, body.prefixes)
                if body.reason is None
                and body.delta_file is None
                and body.unconfirmed_delta_file is None
                and body.keys_delta_file is None
                else None
            ),
            # True only on the restore's own form, judged against every file the record names, owed and keys-only
            # included: anything else is read as not restored (today's reading, a bracket paged), never as a
            # malformed record
            restored=body.restored is True
            and _restored_form(
                keys_unknown=body.keys_unknown,
                noted_between=body.noted_between,
                delta_file=body.delta_file
                or body.unconfirmed_delta_file
                or body.keys_delta_file
                or body.owed_delta_file,
                scopes=body.scopes,
            ),
        )
        if body.unconfirmed_delta_file is not None and body.delta_file is not None:
            raise ValueError("a record names a delta file confirmed or unconfirmed, never both")
        if body.keys_delta_file is not None and (
            body.delta_file is not None or body.unconfirmed_delta_file is not None
        ):
            raise ValueError("a record names a keys-only file alone, never beside another file")
        if (body.owed_delta_file is None) != (body.owed_kind is None) or (
            body.owed_delta_file is not None
            and any(f is not None for f in (body.delta_file, body.unconfirmed_delta_file, body.keys_delta_file))
        ):
            raise ValueError("a record names an owed file with its kind, alone")
    except (ValidationError, ValueError) as exc:
        raise GenerationUnavailableError(
            f"the change record of {table_name!r} at {token!r} is malformed: {exc}"
        ) from exc
    if record.table != table_name:
        raise GenerationUnavailableError(f"the change record at {token!r} is of {record.table!r}, not {table_name!r}")
    return record


def read_logged_epoch_change(raw: bytes, token: str) -> EpochChange:
    """the change a log stored as ``raw`` at the epoch ``token``, of whichever table it names.

    For a reader that walks the log by sequence rather than by table: the change-note scrub.

    :param raw: the stored body
    :ptype raw: bytes
    :param token: the epoch the log numbered it
    :ptype token: str
    :return: the record
    :rtype: EpochChange
    :raises GenerationUnavailableError: when it is malformed
    """
    try:
        body = _EpochBody.model_validate_json(raw)
    except ValidationError as exc:
        raise GenerationUnavailableError(f"the change record at {token!r} is malformed: {exc}") from exc
    return read_epoch_change_body(raw, body.table, token)
