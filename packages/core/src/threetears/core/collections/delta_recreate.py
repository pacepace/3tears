"""the writer recreates a missing or unreadable delta file, once, from L3 by key; copies wait and ask it over NATS.

**Why.** A copy of a table that opts in to delta files applies every change from the file its epoch's record names
(:mod:`~threetears.core.collections.delta_files`). Until now a copy that found that file missing read the change's
keys from L3 itself, so a lost or damaged file sent every pod to L3 at once: the load that failed election night. Now
the copy reads nothing from L3, holds the table and asks the writer; the writer reads that one change's rows from L3 by
key, once, and writes the file back under the same name (``docs/design-pod-delta-files.md``, decision 29, which amends 3).

**The request** rides 3tears' owner-routed forward (:func:`threetears.nats.forward.forward` /
:func:`~threetears.nats.forward.serve_owner`) in the ``delta-files`` family
(:data:`~threetears.nats.DELTA_FILES_FORWARD_FAMILY`, the one spelling the NATS grant names too), keyed by the
deployment's own key (the write lease's): ``{ns}.forward.{sha256(delta-files)}.{sha256(key)}``. Its body is JSON
``{"table": ..., "file": ..., "epoch": ...}`` (:class:`_Request`); the reply is one word
(:class:`RecreateOutcome`). Only the lease holder serves the subject (:func:`serving_recreates`, entered under the
lease beside :class:`~threetears.core.collections.delta_fold.DeltaFolds`), so a replica that is not the writer never
answers; with no writer, the copy hears ``no_writer`` and asks again later (:class:`DeltaRecreateRequester`).

**The recreation** (:class:`DeltaRecreator`). The file's name and keys come from the epoch's own record in the NATS
epoch log, never from the request: a record that does not name the file asked for is refused, so a request cannot
write anywhere else. The record's keys are read from L3 by key (:func:`~threetears.core.keyed.read_keyed_arrow`), its
key prefixes (a load's or a clear's) a page at a time by the prefix (:func:`~threetears.core.keyset.keyset_arrow_pages`);
a key L3 no longer holds becomes a delete marker. The rows are written as every column set (the row as L3 holds it now,
so it may be newer than the original; later changes apply over it, newest per key), the prefixes cleared first, through
:func:`~threetears.core.collections.delta_files.write_delta_file`: a temporary name, flushed, renamed over the name, the
directory flushed, so a reader sees the old file or the whole new one. A file that reads whole when asked is answered
``present`` and left alone. Requests for one file while it is being recreated wait for that one recreation.

**Exactly the commit's keys** (plan T8, 2026-12-02). A commit too large for one record is several consecutive records
of the table naming one file (``changed_row_runs``), appended one by one, so another commit's record of the table may
sit between them. Each names its place among them (``EpochChange.part``, and where the first went). Whichever is asked
for, the writer reads the rest from the log by the table's key (:meth:`DeltaRecreator._run_of`: between the first and
the asked record, then windows after it until every part is held), checks the file against every record's keys and
rebuilds it from all of them, once. So a rebuilt file names exactly the keys and prefixes its commit's records name,
whichever record a reader asked for, in whatever order readers ask, and whatever was appended between them.

**What a rebuilt file guarantees, and what not.** Its metadata carries the rebuild's time
(:data:`~threetears.core.collections.delta_files._RECREATED_METADATA`, read as
:attr:`~threetears.core.collections.delta_files.DeltaKeyRows.recreated`); an original never does. Kept as information,
never a verdict. Guaranteed: its KEY SET and prefixes are the commit's. Not guaranteed: (a) its delete flags are L3's at
the rebuild, not the commit's (a key written then deleted since is a delete marker, and the reverse a row); (b) its row
values are L3's at the rebuild, so they may be newer than the commit; (c) a delete marker of a table keyed without its
state (decision 27's ``delta_scope``) carries no state, since no record names a delete's state (the writer's half,
plan T8 item 2, is not built): the keys-only read reports each such marker as state unknown
(:attr:`~threetears.core.collections.delta_files.DeltaKeyRows.state_unknown`), never a null taken for a state. A copy
applies it as before (newest per key, later records over it). A reader taking only the changed KEYS from delta files
(the reports' browser delta), which decides upsert or delete by whether its own copy holds the key, takes them from a
rebuilt file as from the original (:func:`~threetears.core.collections.epoch_change.delta_range_keys`), and sends a
delete of unknown state to every state's cut. Where the writer could not hold every part of the commit (the log's front
passed one, its last ones are not appended yet, the log was put back between them, or the records come from a writer
built before parts, whose run cannot be known whole), the file is rebuilt from the records the log holds and marked
partial (:attr:`~threetears.core.collections.delta_files.DeltaKeyRows.recreated_partial`): its keys may be
fewer than the commit's, and that reader treats the table's keys as unknown. A failed load's file confirmed from L3
(below) is not marked: its keys are the request's own, read from the file.

**A reader's named ask** (:meth:`DeltaRecreateRequester.named_file`). A reader that is not a copy (one taking the
changed keys from delta files) that finds a file missing or unreadable asks for it by table, file and epoch, over the
same forward (``{"table": ..., "want": "file", "file": ..., "token": ...}``), and is answered as a copy is, but never
by a recovery of the whole table: an epoch whose record the log no longer holds is rebuilt from the durable list
("Past the log", below) or answered why not, a commit that lists no keys ``keys_not_listed``. A writer older than the
ask finds no ``epoch`` in it and refuses it, so it too starts no recovery for it.

**Past the log** (plan T9, 2026-12-02). The log keeps records 24 hours; the files, and the durable list of them
(:mod:`~threetears.core.collections.delta_list`), are kept as long as the files. A reader's named ask whose record the
log no longer holds is answered from the list's entry alone, never the log and never by age: the entry names the file,
its flags, and the commit's bracket ``[s_min, s_max]`` (``EpochChange.s_min`` / ``s_max``: every row the commit wrote
is stamped in it). The writer reads every key L3 holds stamped in the bracket through the restore index's range read
(:func:`_bracket_keys`: a versioned table's ``(scope, epoch, key...)`` index a scope at a time, a stamped table's
``(epoch_bucket, epoch)`` index a bucket at a time; the rows touched are the bracket's, never the table's), reads those
keys' rows by key as any rebuild does (a key L3 no longer holds live is a delete marker: the commit's deletes come back
as its gone markers in the bracket, read with the live versions), and writes the file under its name. A keys-unknown
commit is rebuilt the same way: the bracket names its keys, which its record never did.

**Marked partial, always**, and why it cannot be exact. What L3 holds in the bracket is the commit's keys only until
something moves them out of it. Quiet-time cleanup (:mod:`~threetears.core.collections.quiet_cleanup`) removes, below
its floor (the log window's, so exactly the commits past the log), every superseded version and every gone marker with
its key's older versions; a stamped table's later write raises a key's epoch past ``s_max`` in place (``GREATEST(epoch
+ 1, stamp)``, which may also lift the commit's own row above its ``s_max``), and its gone rows below the floor are
cleared. So the bracket may hold keys of other commits stamped in the same span (harmless: read again, as a
keys-unknown bracket's are) and may lack a key the commit wrote; a delete whose marker cleanup removed cannot come back
from L3 at all. The file says partial (:attr:`~threetears.core.collections.delta_files.DeltaKeyRows.recreated_partial`),
and a keys reader treats the table's keys as unknown, never as the commit's. Typed answers where the list cannot give
it: ``record_not_in_log`` (no list, before it, a gap, thinned, not listed yet, or no record at the token),
``keys_not_listed`` (a whole-table or unconfirmed entry: the list keeps no prefix), ``no_bracket`` (an entry from a
writer built before ``s_max``, no range reader wired, or a table that carries no row epoch). None starts a recovery of
the table. A copy's ask past the log keeps decision 28's recovery: a copy applies a file as complete, and a partial file
would leave it holding a deleted key. Unless the current full covers the file by its name (decision 54, a fold that
deletes took it): that ask is answered ``covered`` and the copy reads the change from that full, with no recovery.

**A commit too big to list its rows** (a keys-unknown record, decision 21) had its keys only in the file, so it cannot
be recreated by key: the table is handed to decision 28's recovery (:class:`LostDeltaRecovery`), which reads the keys
the leftover files name from L3 and publishes a full; the copy waits for that full (``recovering``).

**A failed load request's file, named unconfirmed** (``EpochChange.delta_file_unconfirmed``, ruling C of 2026-11-23).
A load commits a transaction per 50k rows, so a request that fails part way leaves a leading part of its rows in L3,
and its record names its file unconfirmed: the file holds every row the request sent, some perhaps never taken. Copies
wait and ask, as for a lost file. The writer reads that request's keys and clears from the file itself (Arrow, on a
thread; the record lists none). Each prefix the file clears is kept, and the rows L3 holds under it are read by the
prefix (2026-12-05: a load that replaced a prefix and failed part way had its clear committed, and a confirmed file
saying none left every copy holding the prefix's old rows); the file's other keys' rows are read from L3 by key, once
(:func:`~threetears.core.keyed.read_keyed_arrow`), a key L3 does not hold becoming a delete marker. It writes the file
again under its name holding exactly that, marked
confirmed (:attr:`~threetears.core.collections.delta_files.DeltaKeys.confirmed`); the copies then apply it, and the
writer's fold is told it (:class:`_ConfirmedFolds`), so the fold holds the rows that did commit. A file already confirmed
is answered ``present``. One lost or unreadable before it was confirmed (its keys were only in it) is rebuilt from the
part of the table its record names (owner's ruling of 2026-12-05): each of the load's prefixes cleared, then the rows L3
holds under it, read by the prefix, written under its name marked confirmed, the fold told, answered ``recreated``: no
recovery of the table, no full. Only a record naming no prefix (one no check lets through) goes to decision 28's
recovery.

**A stopped load known to have landed nothing** (``EpochChange.load_outcome``, the hub's outcome beside the unconfirmed
file; 2026-12-03). When the record says no row committed and no COMMIT was in doubt, there is
nothing to read: the writer writes the file again under its name empty, marked confirmed, reading nothing from L3 and
not even the file (one lost or unreadable is no recovery either), and answers ``recreated``; a copy built before the
rule then applies it, which changes nothing. A copy of 0.96.6 applies such a record as no change and sends one ask it
never waits on (``CopyFollower``: the rolling upgrade's migrate step, so a 0.96.5 writer holding the file waiting to
be confirmed hears of it). The fold is not told: the file holds nothing to fold, and the writer's fold never waits for
such a file (``DeltaFolds``). The file is handed to the fold's deletes instead
(``OWN_DELTA_SAVES.wrote_landed_nothing``): deleted, whatever the fold's retention (``"keep"`` too: ``DeltaFolds._doom``), only once every copy's position is past
the record's epoch (decision 54), never by the orphan sweep, which took it with no regard for a copy built before the
rule still waiting to read it. Why (2026-12-03): told to the fold, the file raced the sweep of
the request's own file, and a round that took a swept file would fail every retry. Before it every stopped load's
file, 0 rows committed included, was confirmed by reading every key of the request from L3 by key (cobalt prod
2026-12-03). Any other outcome (rows committed, a COMMIT in doubt) or none (a hub or record before the field) is
confirmed from L3 as above: the file is sorted by key across the request's files, so which of its rows are the stopped
file's is not known from it.

Many copies ask for the same such file (one ask each): asks that meet share one flight, and a writer whose registry
heard the record (``OWN_DELTA_SAVES.records_landed_nothing``) answers from that without reading the epoch log. Each
ask then costs one read of the file's footer and keys (empty once written), on a thread; the first writes the empty
file once. Never L3.

**A load's intent record** (``EpochChange.unconfirmed_writer``, Pace's ruling of 2026-11-23). The hub names a load's
file unconfirmed BEFORE its first commit, beside its own writer beat's key, so a crash after a commit leaves a record
naming the rows. While the hub may still be loading, the file is never confirmed over it: a later record of the table
naming the same file supersedes the intent (the hub's confirmed record on success, its unconfirmed record naming no
writer on a failure it answered), and the copy is answered ``superseded`` and applies that record alone, once; else,
while the named beat is kept (:class:`~threetears.core.collections.lost_writes.WriterBeats`), the copy is answered
``pending`` and asks again; once the beat is gone (the hub stopped, or the platform's recovery declared it dead and
deleted it) the file is confirmed from L3 as above. Never by elapsed time. A writer given no beats to read never
confirms an intent the hub has not superseded (logged).

**No full at all** (Pace's ruling of 2026-11-24: the mechanism that recovers bad files also detects missing ones). A
copy starting from the volume whose current full lacks a table (none published: a new or emptied volume)
asks the writer for that table's full through the same request, ``{"table": ..., "want": "full"}``
(:meth:`DeltaRecreateRequester.full`). The writer answers through its fold (:class:`_MissingFulls`,
:meth:`~threetears.core.collections.delta_fold.DeltaFolds.full_owed`): ``present`` when the full holds it, else
``recovering`` once the fold is set to rebuild it from L3 (decision 14's cold start, its one whole read) and publish
it, with no write begun; the copy reads nothing from L3 and waits for that full. A writer given no fold for it refuses
(the copy asks again). An older writer refuses the request too (it names no file): the copy asks again, and the newer
writer answers it.

**Some states now** (0.96.1). A copy past its held cap waits for the full of only the states the changes it forgot
touched, at or past the newest change it heard (``CopyFollower._held_past_cap``), and asks the writer for them through
the same request, ``{"table": ..., "want": "full", "states": [...], "at": ...}``
(:meth:`DeltaRecreateRequester.full_of_states`). The writer's fold folds those states in its next round whatever their
share of their parts, and marks their parts current to the table's version
(:meth:`~threetears.core.collections.delta_fold.DeltaFolds.fold_states`); answered ``recovering``. Never L3. A writer
older than 0.96.1 reads it as an ask for the table's full and answers ``present``; the copy asks again. Why: the fold
folds a state only once its changes reach half its part, so the full such a copy waited for never came (cobalt prod,
2026-12-01: lsf_county_projections past the cap at 539,090 held changes, the reports site held from 03:54 on).

**An owed file** (``EpochChange.delta_file_owed``; study of resets the hub makes itself, 2026-12-02, option (c)). A
record written by a process that cannot write the table's file (the platform's own reset, lost-write recovery, a
restore of the log) names the file the owner owes and its kind. The owner writes it (:meth:`DeltaRecreator.confirm_owed`),
marked confirmed, from the record alone and by key, never a whole read: ``cleared``, the clear alone (the one empty
prefix), reading nothing; ``keys``, a keys-only file of the keys every record of the change lists (no read), or of
every key L3 holds stamped in its bracket ``[s_min, s_max]`` (the restore index's range read, :func:`_bracket_keys`, as
the rebuild past the log reads it), after the clears of its prefixes (the empty prefix for a reset). Asked by a copy,
a reader's named ask, or the owner's own fold as it walks its tables' records (at its start, and as its durable list
follows them). Idempotent: a file that already reads confirmed is answered ``present`` and left as it is. Two writers
racing (a lease handed over mid-write) each write a complete file under the name through
:func:`~threetears.core.collections.delta_files.write_table_file`'s temporary name and atomic rename, so a reader sees
none or one whole file, and either is a correct one; within one writer, one flight a file (:meth:`_recreate_flown`). A
change whose records are not all appended yet is answered ``pending`` (written once every part is held, never partial).

**Its hold's owner told** (``owed_written``, Pace 2026-12-03). A bracket's ``keys`` file (``s_min`` and ``s_max`` both
set) holds its table's quiet cleanup until the owner reports it written
(:mod:`~threetears.core.collections.owed_holds`). Every write of one passes through :meth:`DeltaRecreator._confirm_owed`,
whether the owner's fold handed it over or a copy's ask reached it first, so the hook that tells the owner fires there,
once a write, with the hold's key (:class:`~threetears.core.collections.owed_holds.OwedHold`) and the record's epoch:
the fold's own notice (``keys_confirmed``) carries no ``s_min``, and the fold never hears a copy's write. A file that
already reads confirmed is not written and fires nothing: an owner that restarted between its write and the hub's
answer is reminded by quiet cleanup's read of the hold (``QuietCleanup``'s ``owed_reminder``), and checks the file with
:func:`owed_file_confirmed` (its metadata alone, read on a thread).

**What a bracket can still say, and what not.** Keys listed by the record are exact, however late the owner comes. A
bracket read is exact only while quiet-time cleanup has removed nothing in it: cleanup removes, below its floor F (the
oldest record the epoch log holds), superseded versions and every gone marker with its key's older versions, so a key
DELETED in the bracket whose gone marker cleanup removed is no longer stamped there and comes back from no read: a
reader holding it would keep it, unreported. That key can exist exactly when F has passed the bracket's ``s_min`` before
the owner reads it: the record left the log unconfirmed (no owner up for the log's retention), or the bracket predates
the log's oldest record. So the owner reads F (:func:`~threetears.core.collections.quiet_cleanup.log_window_floor`)
before the bracket: at or below ``s_min``, nothing in the bracket was cleaned and the file is exact; above it, or not
readable, the file is written marked partial (:attr:`~threetears.core.collections.delta_files.DeltaKeyRows
.recreated_partial`) and a keys reader treats the table's keys as unknown, never as the change's. What would close it
for good: cleanup's floor held below the oldest unconfirmed owed bracket (the floor's owner, the hub's keeper, reading
the owed records it holds), not built here. Other keys of the bracket (another commit's stamped in the same span, or a
stamped table's key a later write lifted past ``s_max``) are harmless: a reader decides upsert or delete from each key's
current row, and a later write's own record names the lifted key.

**One state's part cut by run** (0.96.6, ``docs/design-pod-delta-files.md`` decision 57). A copy whose start's back fill
met a swept state whose current part is not cut by run asks for that part to be cut, through the same request,
``{"table": ..., "want": "full", "range": "<scope>"}`` (:meth:`DeltaRecreateRequester.ranged_part`). The writer's fold
answers (:meth:`~threetears.core.collections.delta_fold.DeltaFolds.range_part`): ``ranged`` (cut already), ``ranging``
(its next round rewrites the part, one rewrite however many copies ask) or ``unranged`` (it cannot be cut; the copy
loads it whole). Never L3. **Why the body rides ``want: full``:** a writer older than 0.96.6 ignores ``range`` and
answers as for the table's full, ``present``, which a 0.96.6 writer never answers to this ask: the copy reads it as
"not supported", asks that writer nothing more, and loads that one state's part whole, as before.

Counted (``delta_file_recreations_total`` by outcome, ``delta_file_recreate_keys_read_total``,
``delta_full_requests_total``) and logged at WARNING.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Protocol, runtime_checkable

from threetears.nats import DELTA_FILES_FORWARD_FAMILY
from threetears.nats.errors import RequestError
from threetears.nats.forward import ForwardedHandlerError, NoOwnerError, forward, serve_owner
from threetears.observe import get_logger
from threetears.observe.metrics import counter

from threetears.core.collections.complete_copy import DEFAULT_PAGE_SIZE
from threetears.core.collections.copy_follower import FollowedTable, typed_text
from threetears.core.collections.delta_files import (
    OWN_DELTA_SAVES,
    DeltaFileUnreadableError,
    DeltaKeys,
    TableDelta,
    _first_written,
    _under_texts,
    delta_file_reads_confirmed,
    delta_files_root,
    joined_key_texts,
    key_text_table,
    keys_lacking,
    read_delta_file_keys,
    read_delta_table,
    write_delta_file,
    write_keys_file,
    write_table_file,
)
from threetears.core.collections.delta_fold import _typed_texts
from threetears.core.collections.delta_list import DeltaListEntry, delta_list_entry_at
from threetears.core.collections.epoch_change import OWED_CLEARED, RESET_REASON, EpochChange, names_file_after
from threetears.core.collections.generation import split_generation_token
from threetears.core.collections.quiet_cleanup import ChangeLogStateReading, log_window_floor
from threetears.core.collections.recreate_answers import ANSWER_SEPARATOR, RecreateOutcome
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.collections.epoch_reads import epoch_range
from threetears.core.collections.noted_keys import NotedKeysPage, NotedKeysReader, noted_key_pages
from threetears.core.collections.owed_holds import OwedHold
from threetears.core.collections.schema_backed import rail_arrow_types, rail_instant_columns, sql_cast
from threetears.core.collections.volume_fulls import current_full_manifest
from threetears.core.ddl.row_epoch import EPOCH_COLUMN, epoch_wall_ms
from threetears.core.ddl.run_markers import RUN_MARKERS_TABLE, TABLE_RESET_SCOPE
from threetears.core.keyed import AnyOf, Fragment, KeyBatch, Sort, keyset_page, read_keyed_arrow
from threetears.core.keyset import keyset_arrow_pages
from threetears.core.sql_fragments import quote_identifier
from threetears.interfaces.keyed.keys import VersionedTable, versioned_table

import pyarrow as pa
import pyarrow.compute as pc

if TYPE_CHECKING:
    from threetears.nats.capabilities import RawRequester

    from threetears.core.collections.generation import GenerationSource
    from threetears.core.process_workers import ProcessWorkers
    from threetears.nats.forward import ForwardTransport

    from threetears.core.collections.epoch_change import ChangedRow, EpochChangeReader

__all__ = [
    "DeltaRecreateRequester",
    "DeltaRecreator",
    "LostDeltaRecovery",
    "owed_file_confirmed",
    "serving_recreates",
]

log = get_logger(__name__)

#: how long a copy waits for the writer's answer: a recreation reads one change's rows from L3 and writes them, seconds
#: for the largest listed change. A copy that times out hears ``no_writer`` and asks again at its next look, which the
#: writer answers ``present`` once the first recreation is done
_TIMEOUT: Final = timedelta(seconds=60)

#: the first window of the log's sequences read after an asked record for the rest of its commit's records (and, for a
#: record naming no place among them, before it) (:meth:`DeltaRecreator._run_of`), each next window twice the last: a
#: commit's records are appended one after another, so the first window holds them unless other appends fell between
_RUN_WINDOW: Final = 64


#: what a run marker's ``prefix`` joins its values with, chr(31), as its write does (``threetears.core.ddl.run_markers``)
_MARKER_SEPARATOR: Final = "\x1f"


#: :meth:`DeltaRecreator._commit_reach`'s word for a record naming neither its keys nor a bracket
_NO_BRACKET: Final = "no_bracket"


@dataclass(frozen=True, slots=True)
class _CommitReach:
    """what a commit's file is rebuilt from, by its record alone (:meth:`DeltaRecreator._commit_reach`).

    :ivar prefixes: the prefixes it cleared, a reset's empty one first
    :ivar keys: its keys, text key columns named as the key's
    :ivar bracket: the keys were read from L3 by the commit's bracket, not named by its records
    :ivar partial: the bracket may lack a key the commit wrote (quiet-time cleanup's floor above its ``s_min``)
    """

    prefixes: tuple[dict[str, str], ...]
    keys: Any
    bracket: bool
    partial: bool


def _reach_prefixes(record: EpochChange) -> tuple[dict[str, str], ...]:
    """the prefixes a record's file cleared: those it names, a reset's whole-table clear (the empty prefix) first.

    :param record: the record
    :ptype record: EpochChange
    :return: the prefixes
    :rtype: tuple[dict[str, str], ...]
    """
    prefixes = [dict(prefix) for prefix in record.prefixes or ()]
    if record.whole_table and record.reason == RESET_REASON and {} not in prefixes:
        prefixes.insert(0, {})
    return tuple(prefixes)


@dataclass(frozen=True, slots=True)
class _Run:
    """every record of one commit naming one file, oldest first (:meth:`DeltaRecreator._run_of`).

    :ivar tokens: the records' epochs
    :ivar rows: every key the records name, in the order named
    :ivar prefixes: every key prefix they name, each once
    :ivar copy_prefixes: every key prefix they name dropped from the copy only (``EpochChange.copy_prefixes``), each
        once: cleared, never read
    :ivar keys_unknown: a record of the run lists no keys (a commit too big to list): its keys are only in the file
    :ivar bounded: every record of the commit is held (each part, :meth:`DeltaRecreator._run_of`); False when it may
        lack one
    """

    tokens: tuple[str, ...]
    rows: tuple[ChangedRow, ...]
    prefixes: tuple[dict[str, str], ...]
    keys_unknown: bool
    bounded: bool
    copy_prefixes: tuple[dict[str, str], ...] = ()

    @classmethod
    def of(cls, records: Sequence[EpochChange], *, bounded: bool) -> _Run:
        """the run of ``records``.

        :param records: the records, oldest first
        :ptype records: Sequence[EpochChange]
        :param bounded: whether the log showed the run's ends
        :ptype bounded: bool
        :return: the run
        :rtype: _Run
        """
        prefixes: list[dict[str, str]] = []
        copied: list[dict[str, str]] = []
        for record in records:
            prefixes.extend(dict(prefix) for prefix in record.prefixes or () if dict(prefix) not in prefixes)
            copied.extend(dict(prefix) for prefix in record.copy_prefixes or () if dict(prefix) not in copied)
        return cls(
            tokens=tuple(record.token for record in records),
            rows=tuple(row for record in records for row in record.rows),
            prefixes=tuple(prefixes),
            keys_unknown=any(record.keys_unknown for record in records),
            bounded=bounded,
            copy_prefixes=tuple(copied),
        )


def _take_parts(changes: Sequence[EpochChange], file: str, total: int, found: dict[int, EpochChange]) -> None:
    """add to ``found`` each record of ``changes`` that is a part of ``file``'s commit of ``total`` records, by its
    index; the first of an index is kept (a retried append writes the same rows again). A record naming another file,
    or none, is another commit's, whatever it sits between (:meth:`DeltaRecreator._run_of`).

    :param changes: the table's records, oldest first
    :ptype changes: Sequence[EpochChange]
    :param file: the commit's file
    :ptype file: str
    :param total: how many records the commit has
    :ptype total: int
    :param found: the parts held, by index, added to
    :ptype found: dict[int, EpochChange]
    :return: nothing
    :rtype: None
    """
    for change in changes:
        if change.delta_file == file and change.part is not None and change.part[1] == total:
            found.setdefault(change.part[0], change)


@runtime_checkable
class _Heads(Protocol):
    """reads a table's newest epoch: the writer's generations, or a log that reads them itself."""

    async def current(self, table_name: str) -> str:
        """the table's newest epoch, ``{incarnation}:{N}``.

        :param table_name: the table
        :ptype table_name: str
        :return: the epoch
        :rtype: str
        """
        ...


#: recreations by the writer, by table and outcome (``recreated``, ``present``, ``recovering``, ``refused``, ``failed``)
_RECREATIONS = counter(
    "delta_file_recreations_total",
    description="the writer's answers to copies' requests to recreate a missing or unreadable delta file, by table "
    "and outcome",
    label_names=("table", "outcome"),
)

#: the keys the writer read from L3 to recreate files, by table: each a key one change's record names, read by key
_KEYS_READ = counter(
    "delta_file_recreate_keys_read_total",
    description="keys the writer read from L3 by key to recreate a delta file, by table; the only L3 read a lost "
    "file costs, once, never by every copy",
    label_names=("table",),
)


#: the files the writer recreated marked partial (a keys reader treats the table's keys as unknown, never as the
#: commit's), by table and why: ``unbounded`` (the log could not show where the commit's records start or end),
#: ``past_log`` (a reader's named ask past the log, rebuilt from the durable list's bracket: always partial) or
#: ``owed_bracket`` (an owed file of a bracket the cleanup floor may have passed). Each is also one ``recreated`` of
#: :data:`_RECREATIONS`
_RECREATED_PARTIAL = counter(
    "delta_file_recreated_partial_total",
    description="delta files the writer recreated marked partial, by table and why (unbounded: the commit's records' "
    "ends unknown; past_log: rebuilt from the durable list's bracket; owed_bracket: an owed file whose bracket the "
    "cleanup floor may have passed); a keys reader treats the table's keys as unknown",
    label_names=("table", "why"),
)


#: copies' asks for a table's full the current one lacks, answered by the writer, by table and outcome: ``present``
#: (the full holds it), ``recovering`` (its fold rebuilds it from L3 and publishes it), ``refused`` (a table it does not
#: fold, or no fold wired)
_FULL_ASKS = counter(
    "delta_full_requests_total",
    description="the writer's answers to copies' asks for a table's full the volume's current full lacks, by table and "
    "outcome; recovering: its fold rebuilds the full from L3 once, with no write begun",
    label_names=("table", "outcome"),
)

#: between a reply's outcome word and the writer's progress after it (a rebuild's step: ``DeltaRecreator.full``)
_PROGRESS_SEPARATOR: Final = "\n"

#: the body's ``want`` naming a request for a table's full, not a file
_WANT_FULL: Final = "full"

#: the body's ``want`` naming a reader's ask for one named file (:meth:`DeltaRecreateRequester.named_file`), its epoch
#: under ``token``: a writer older than this ask finds no ``epoch`` in it and refuses it (the reader hears ``failed``),
#: so an older writer never answers it with a whole-table recovery
_WANT_FILE: Final = "file"


class _RefusedError(ValueError):
    """a recreate request the writer refuses: a table that does not opt in, a record that does not name the file asked
    for, no delta files' directory on the writer. Framed back to the copy, which counts it ``failed`` and asks again.
    """


@dataclass(frozen=True, slots=True)
class _Request:
    """a copy's request that the writer recreate one epoch's delta file, or (``full``) publish a table's full.

    :ivar table: the table
    :ivar file: the file's name under the delta files' directory, as the epoch's record names it; empty for a full
    :ivar epoch: the epoch whose record names it; empty for a full
    :ivar full: whether the copy asks for the table's full (module docstring, "No full at all")
    :ivar states: for a full, the states the copy asks to be folded now (module docstring, "Some states now"); empty
        for the table's full as before. A writer older than 0.96.1 ignores it and answers for the table's full
    :ivar at: beside ``states``, the generation the copy needs their parts current to (for the log)
    :ivar named: a reader's ask for the named file (:data:`_WANT_FILE`), not a copy's: it is answered
        ``record_not_in_log`` or ``keys_not_listed`` where a copy's starts decision 28's recovery of the table
    """

    table: str
    file: str
    epoch: str
    full: bool = False
    states: tuple[str, ...] = ()
    at: str = ""
    named: bool = False
    #: with ``full``, the one state whose part the copy asks to be cut by run (decision 57); empty for any other ask
    ranged: str = ""

    def encode(self) -> bytes:
        """the request's body: JSON.

        :return: the bytes
        :rtype: bytes
        """
        if self.full and self.ranged:
            # under want: full, so a writer older than 0.96.6 answers it as an ask for the table's full (present)
            return json.dumps({"table": self.table, "want": _WANT_FULL, "range": self.ranged}).encode()
        if self.full and self.states:
            body = {"table": self.table, "want": _WANT_FULL, "states": list(self.states), "at": self.at}
            return json.dumps(body).encode()
        if self.full:
            return json.dumps({"table": self.table, "want": _WANT_FULL}).encode()
        if self.named:
            return json.dumps(
                {"table": self.table, "want": _WANT_FILE, "file": self.file, "token": self.epoch}
            ).encode()
        return json.dumps({"table": self.table, "file": self.file, "epoch": self.epoch}).encode()

    @classmethod
    def decode(cls, payload: bytes) -> _Request:
        """a request's body read back.

        :param payload: the body
        :ptype payload: bytes
        :return: the request
        :rtype: _Request
        :raises ValueError: when the body is not a request: not JSON, or a field missing or not text
        """
        try:
            body = json.loads(payload)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"a recreate request is not JSON: {exc}") from exc
        if isinstance(body, dict) and body.get("want") == _WANT_FULL:
            table = body.get("table")
            if not isinstance(table, str) or not table:
                raise ValueError(f"a request for a full names a table, as text: got {body!r}")
            states, at = body.get("states", []), body.get("at", "")
            if (
                not isinstance(states, list)
                or not all(isinstance(s, str) and s for s in states)
                or not isinstance(at, str)
            ):
                raise ValueError(f"a request for a full's states names them, and the generation, as text: got {body!r}")
            ranged = body.get("range", "")
            if not isinstance(ranged, str):
                raise ValueError(f"a request to cut a part by run names its state as text: got {body!r}")
            return cls(
                table=table, file="", epoch="", full=True, states=tuple(sorted(set(states))), at=at, ranged=ranged
            )
        if isinstance(body, dict) and body.get("want") == _WANT_FILE:
            named = [body.get(name) for name in ("table", "file", "token")]
            if not all(isinstance(value, str) and value for value in named):
                raise ValueError(f"an ask for a named file names a table, a file and a token, as text: got {body!r}")
            return cls(table=str(named[0]), file=str(named[1]), epoch=str(named[2]), named=True)
        fields = [body.get(name) if isinstance(body, dict) else None for name in ("table", "file", "epoch")]
        if not all(isinstance(value, str) and value for value in fields):
            raise ValueError(f"a recreate request names a table, a file and an epoch, as text: got {body!r}")
        table, file, epoch = fields
        return cls(table=str(table), file=str(file), epoch=str(epoch))


class LostDeltaRecovery(Protocol):
    """decision 28's recovery, for one table whose delta file cannot be recreated by key.

    The writer hands it a table when a commit too big to list its rows (its record lists none) lost its file: the keys
    were only in the file. The recovery reads, from L3 by key, every key the table's leftover delta files name, writes
    them as one recovery delta, folds it and publishes a full holding the table current to at least ``epoch`` in every
    part (a copy waiting for the file reloads the table from a full whose floor for it is at or past ``epoch``:
    :class:`~threetears.core.collections.copy_follower.CopyFollower`), and deletes the leftover files. It must coalesce:
    copies' requests for several such files of one table may each hand the table over. It runs only under the write
    lease, as the fold does. :meth:`~threetears.core.collections.delta_fold.DeltaFolds.recover_table` is the one the
    writing load hands over.
    """

    async def recover_table(self, table: str, *, epoch: str, file: str) -> None:
        """start (or join) the table's recovery; return once it is started, not when it is published.

        :param table: the table
        :ptype table: str
        :param epoch: the epoch whose file was lost
        :ptype epoch: str
        :param file: the lost file's name
        :ptype file: str
        :return: nothing
        :rtype: None
        """
        ...


class _MissingFulls(Protocol):
    """the writer's fold, asked for a table's full a copy found the volume's current full lacking (module docstring,
    "No full at all"). :meth:`~threetears.core.collections.delta_fold.DeltaFolds.full_owed` is the fold's own; a writer
    whose fold starts only with a write wraps it to start the fold first (the reports pod's store).
    """

    async def full_owed(self, table: str) -> bool:
        """whether the current full lacks ``table``; when it does, the fold is set to rebuild it from L3 and publish
        it, and this returns without waiting for that.

        :param table: the table
        :ptype table: str
        :return: True when a full is owed (the copy waits for it), False when the current full holds the table
        :rtype: bool
        """
        ...


@runtime_checkable
class _RebuildProgress(Protocol):
    """a writer's fold that says what its rebuild of a missing full is doing now
    (:attr:`~threetears.core.collections.delta_fold.DeltaFolds.rebuilding`): sent to the copy with ``recovering``, so a
    copy waiting minutes for a cold rebuild says which table is being read, never a silent wait.
    """

    @property
    def rebuilding(self) -> str | None:
        """``rebuilding from L3: n of m tables read`` or ``publishing ...`` while a rebuild runs; None while none does.

        :return: the step, or None
        :rtype: str | None
        """
        ...


@runtime_checkable
class _ConfirmedFolds(Protocol):
    """the writer's fold, told each failed load request's file the writer confirmed from L3: the rows that committed
    are folded as any commit's. :class:`~threetears.core.collections.delta_fold.DeltaFolds` is the one the writing load
    hands over (it is also the recovery, so a recreator given it as ``recovery`` tells it without more wiring).
    """

    def confirmed(self, table: str, *, file: str, epoch: str) -> None:
        """note a confirmed file, at its record's epoch; never waits, never raises for a fold.

        :param table: the table
        :ptype table: str
        :param file: the file, under the root
        :ptype file: str
        :param epoch: the epoch whose record names it
        :ptype epoch: str
        :return: nothing
        :rtype: None
        """
        ...


@runtime_checkable
class _KeysConfirmedFolds(Protocol):
    """the writer's fold, told an owed keys-only file its owner wrote: its keys' rows are read from L3 by key
    (:meth:`~threetears.core.collections.delta_fold.DeltaFolds.keys_confirmed`), never the file's null columns."""

    def keys_confirmed(self, table: str, *, file: str, epoch: str) -> None:
        """note an owed keys-only file written, at its record's epoch; never waits, never raises for a fold.

        :param table: the table
        :ptype table: str
        :param file: the file, under the root
        :ptype file: str
        :param epoch: the epoch whose record names it
        :ptype epoch: str
        :return: nothing
        :rtype: None
        """
        ...


@runtime_checkable
class _StatesFolds(Protocol):
    """the writer's fold, asked to fold some states of a table now (0.96.1, module docstring "Some states now"):
    :meth:`~threetears.core.collections.delta_fold.DeltaFolds.fold_states` is the fold's own.
    """

    def fold_states(self, table: str, states: frozenset[str], *, at: str = "") -> bool:
        """set the next round to fold the states and mark their parts current; never waits. A round leaves out a
        state the full it reads already holds at or past ``at`` (0.96.6).

        :param table: the table
        :ptype table: str
        :param states: the states, as scopes
        :ptype states: frozenset[str]
        :param at: the generation the copy needs their parts current to; empty folds them whatever the full holds
        :ptype at: str
        :return: whether a round folds them
        :rtype: bool
        """
        ...


@runtime_checkable
class _RangedFolds(Protocol):
    """the writer's fold, asked to cut one state's part by run (decision 57):
    :meth:`~threetears.core.collections.delta_fold.DeltaFolds.range_part` is the fold's own.
    """

    async def range_part(self, table: str, scope: str) -> str:
        """``ranged``, ``ranging`` or ``unranged``; never waits for the rewrite.

        :param table: the table
        :ptype table: str
        :param scope: the state, as a scope
        :ptype scope: str
        :return: the answer
        :rtype: str
        """
        ...


@runtime_checkable
class _WriterLiveness(Protocol):
    """whether a loading writer is gone, by its beat's key: :class:`~threetears.core.collections.lost_writes
    .WriterBeats` is the one the platform keeps.
    """

    async def gone(self, key: str) -> bool:
        """whether the writer whose beat is kept under ``key`` is gone.

        :param key: the beat's key
        :ptype key: str
        :return: whether it is gone
        :rtype: bool
        """
        ...


class DeltaRecreator:
    """the writer's side: recreates one epoch's delta file from L3 by key, once however many copies ask.

    :param tables: the tables that opt in to delta files, each with every column its files hold
        (:meth:`~threetears.core.collections.copy_follower.FollowedTable.of` its schema)
    :ptype tables: Sequence[FollowedTable]
    :param l3: L3, the rail's proxy or anything with an asyncpg-shaped ``fetch``
    :ptype l3: Any
    :param changes: the epoch change log, which names each change's keys and file
    :ptype changes: EpochChangeReader
    :param recovery: decision 28's recovery, for a commit too big to list; None answers such a request ``failed``,
        logged
    :ptype recovery: LostDeltaRecovery | None
    :param folds: the writer's fold, told each failed load request's file once confirmed; None takes ``recovery`` when
        it is one (:class:`_ConfirmedFolds`), else tells none
    :ptype folds: _ConfirmedFolds | None
    :param page_size: keys a statement names, and rows a page of a prefix's read holds
    :ptype page_size: int
    :param root: the delta files' directory; None takes :func:`~threetears.core.collections.delta_files.delta_files_root`
        at each request
    :ptype root: Path | None
    :param writers: the loading writers' liveness, for a load's intent record (module docstring); None confirms no
        intent the hub has not superseded
    :ptype writers: _WriterLiveness | None
    :param generations: the tables' current generations, to walk the log past an intent record for the record that
        supersedes it; None reads no such record
    :ptype generations: GenerationSource | None
    :param fulls: the writer's fold, asked for a table's full a copy found lacking (:class:`_MissingFulls`); None
        refuses such an ask (the copy asks again)
    :ptype fulls: _MissingFulls | None
    :param workers: the worker processes the durable list of delta files is read in, for a reader's named ask whose
        record has left the log (module docstring, "Past the log"); None reads no list (such an ask is answered
        ``record_not_in_log``, as before)
    :ptype workers: ProcessWorkers | None
    :param notes: what reads a table's rows stamped in an epoch range, the restore index's range read (the pod's
        broker door ``l3.noted_keys``, or :class:`~threetears.core.collections.change_notes.PoolNotedKeysReader` on a
        direct pool); None takes ``l3`` when it is one (the rail's proxy), else such an ask is answered ``no_bracket``
    :ptype notes: NotedKeysReader | None
    :param owed_written: the tables' owner, told each owed bracket's ``keys`` file just written (module docstring,
        "Its hold's owner told"): the hold's key and the record's epoch. Called on the event loop inside the write's
        flight, which every copy asking for the file waits on, so it must never wait and never raise: it schedules its
        own report to the hub and owns its errors. One that raises anyway is a bug in it, and the raise is not caught
        here: the flight fails and the copies asking hear it. None tells no one
    :ptype owed_written: Callable[[OwedHold, str], None] | None
    """

    def __init__(
        self,
        tables: Sequence[FollowedTable],
        l3: Any,
        changes: EpochChangeReader,
        *,
        recovery: LostDeltaRecovery | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
        root: Path | None = None,
        folds: _ConfirmedFolds | None = None,
        writers: _WriterLiveness | None = None,
        generations: GenerationSource | None = None,
        fulls: _MissingFulls | None = None,
        workers: ProcessWorkers | None = None,
        notes: NotedKeysReader | None = None,
        owed_written: Callable[[OwedHold, str], None] | None = None,
    ) -> None:
        self._owed_written = owed_written
        self._workers = workers
        self._notes = notes if notes is not None else l3 if isinstance(l3, NotedKeysReader) else None
        self._fulls = fulls
        self._writers = writers
        self._generations = generations
        self._tables = {table.name: table for table in tables}
        self._l3 = l3
        self._changes = changes
        self._recovery = recovery
        self._folds = folds if folds is not None else recovery if isinstance(recovery, _ConfirmedFolds) else None
        self._page_size = page_size
        self._root = root
        #: each file being recreated, onto its one recreation: a request for it meanwhile waits for that one. A
        #: read-only snapshot replaced whole on the loop: a request adds its file's flight, and the flight removes
        #: itself as it ends (:meth:`_recreate_once`), so each entry has one holder
        self._flight: Mapping[str, asyncio.Task[RecreateOutcome]] = MappingProxyType({})

    async def answer(self, payload: bytes) -> bytes:
        """the forward handler: a request's body in, the outcome's word out.

        :param payload: the request's body
        :ptype payload: bytes
        :return: the outcome
        :rtype: bytes
        :raises ValueError: when the request does not decode, or is refused (framed back to the copy, which asks again)
        :raises Exception: what the recreation raised (framed back likewise)
        """
        request = _Request.decode(payload)
        if request.full and request.ranged:
            return (await self.ranged_part(request.table, request.ranged)).encode()
        if request.full and request.states:
            return (await self.full_of_states(request.table, frozenset(request.states), at=request.at)).encode()
        if request.full:
            return (await self.full(request.table)).encode()
        if request.named:
            return (await self.recreate_named(request.table, request.file, request.epoch)).encode()
        return (await self.recreate(request.table, request.file, request.epoch)).encode()

    async def full(self, table: str) -> str:
        """a copy's ask for ``table``'s full (module docstring, "No full at all"): the fold says whether the current full
        holds it, and when not is set to rebuild it from L3 and publish it; never waits for that publish.

        :param table: the table
        :ptype table: str
        :return: ``present`` (the full holds it) or ``recovering`` (the fold publishes it; the copy waits for it)
        :rtype: str
        :raises ValueError: when the ask is refused: a table that does not opt in, or no fold wired to rebuild it
        """
        if table not in self._tables or self._fulls is None:
            _FULL_ASKS.labels(table=table, outcome="refused").inc()
            raise _RefusedError(
                f"{table}: not a table whose full this writer publishes"
                if table not in self._tables
                else f"{table}: no fold is wired to rebuild a missing full"
            )
        owed = await self._fulls.full_owed(table)
        outcome = RecreateOutcome.RECOVERING if owed else RecreateOutcome.PRESENT
        _FULL_ASKS.labels(table=table, outcome=outcome.value).inc()
        progress = self._fulls.rebuilding if owed and isinstance(self._fulls, _RebuildProgress) else None
        if owed:
            log.warning(
                "a copy found no full of a table on the volume: the writer's fold rebuilds it from L3 and publishes it, "
                "with no write begun",
                extra={"extra_data": {"table": table, "progress": progress}},
            )
        # the outcome word, then the rebuild's step on a line of its own (_PROGRESS_SEPARATOR): the copy says it in its
        # waiting status (DeltaRecreateRequester._asked)
        return outcome.value if progress is None else f"{outcome.value}{_PROGRESS_SEPARATOR}{progress}"

    async def full_of_states(self, table: str, states: frozenset[str], *, at: str = "") -> str:
        """a copy's ask for some states of ``table`` (module docstring, "Some states now"): the fold is set to fold them
        now and mark their parts current; never waits for that publish, never reads L3. A fold that cannot is answered
        as a full of the whole table is (:meth:`full`).

        :param table: the table
        :ptype table: str
        :param states: the states, as scopes
        :ptype states: frozenset[str]
        :param at: the generation the copy needs them current to: handed to the fold, which leaves out an ask the
            full it reads already answers (0.96.6; before, only logged, and an ask posted while a round folded the same
            states had the next round rewrite them again: run 15, 2026-12-07, 473 s of lsf_projections for no one)
        :ptype at: str
        :return: ``recovering`` (the fold folds them; the copy waits for them), or :meth:`full`'s answer
        :rtype: str
        :raises ValueError: when the ask is refused (:meth:`full`)
        """
        folds = self._folds if isinstance(self._folds, _StatesFolds) else self._recovery
        if (
            table not in self._tables
            or not isinstance(folds, _StatesFolds)
            or not folds.fold_states(table, states, at=at)
        ):
            return await self.full(table)
        _FULL_ASKS.labels(table=table, outcome=RecreateOutcome.RECOVERING.value).inc()
        log.warning(
            "a copy past its held cap asked for some states of a table: the writer's fold folds them now and marks "
            "their parts current, with no L3 read",
            extra={"extra_data": {"table": table, "states": len(states), "at": at}},
        )
        return RecreateOutcome.RECOVERING.value

    async def ranged_part(self, table: str, scope: str) -> str:
        """a copy's ask that one state's part be cut by run (module docstring, "One state's part cut by run"): the fold
        answers; a writer given no fold that can cut answers ``unranged`` (the copy loads the part whole). Never
        ``present``: a copy reads that answer as a writer older than this ask.

        :param table: the table
        :ptype table: str
        :param scope: the state, as a scope
        :ptype scope: str
        :return: ``ranged``, ``ranging`` or ``unranged``
        :rtype: str
        :raises OSError: when the volume fails the fold's read of the current manifest (framed back: the copy asks again
            after its wait)
        """
        folds = self._folds if isinstance(self._folds, _RangedFolds) else self._recovery
        if table not in self._tables or not isinstance(folds, _RangedFolds):
            return RecreateOutcome.UNRANGED.value
        return RecreateOutcome(await folds.range_part(table, scope)).value

    async def recreate(self, table: str, file: str, epoch: str) -> str:
        """recreate one epoch's file once: a request for it while it is being recreated waits for that recreation.

        :param table: the table
        :ptype table: str
        :param file: the file's name, as the copy read it in the epoch's record
        :ptype file: str
        :param epoch: the epoch
        :ptype epoch: str
        :return: ``recreated``, ``present``, ``covered`` or ``recovering``
        :rtype: str
        :raises ValueError: when the request is refused: a table that does not opt in, or a record that does
            not name the file
        :raises LookupError: when the epoch log holds no record of the epoch, or a commit too big to list has no
            recovery wired
        """
        return await self._recreate_flown(_Request(table=table, file=file, epoch=epoch))

    async def recreate_named(self, table: str, file: str, token: str) -> str:
        """a reader's ask for one named file (:meth:`DeltaRecreateRequester.named_file`): rebuilt exactly as a copy's
        ask rebuilds it, and once however many ask; but where a copy's ask would start a recovery of the whole table
        (the log no longer holds the epoch's record, or its commit lists no keys), this answers why and starts none.

        :param table: the table
        :ptype table: str
        :param file: the file's name, as the epoch's record names it
        :ptype file: str
        :param token: the epoch whose record names it
        :ptype token: str
        :return: ``recreated``, ``present``, ``covered``, ``pending``, ``superseded``, ``record_not_in_log`` or
            ``keys_not_listed``
        :rtype: str
        :raises ValueError: as :meth:`recreate`
        """
        return await self._recreate_flown(_Request(table=table, file=file, epoch=token, named=True))

    async def confirm_owed(self, table: str, record: EpochChange) -> str:
        """write an owed file (module docstring, "An owed file") its owner found by walking its own tables' records:
        the fold at its start and as its durable list follows them. Flown with any copy's ask for the same file, so it
        is written once.

        :param table: the table
        :ptype table: str
        :param record: a record naming an owed file (``EpochChange.delta_file_owed``)
        :ptype record: EpochChange
        :return: ``recreated`` (written now), ``present`` (it already read confirmed), ``pending`` (a part of the
            change is not appended yet) or ``no_bracket``
        :rtype: str
        :raises ValueError: when the record names no owed file, or the table is not one this writer writes
        """
        if record.delta_file_owed is None or record.delta_file is None:
            raise _RefusedError(f"{table}: the record of {record.token} names no owed file")
        return await self._recreate_flown(_Request(table=table, file=record.delta_file, epoch=record.token))

    async def _recreate_flown(self, request: _Request) -> str:
        """``request`` recreated once: an ask of the same kind for the file while one is being made waits for it.

        :param request: the ask
        :ptype request: _Request
        :return: the outcome
        :rtype: str
        """
        # a reader's named ask and a copy's are flown apart: they answer a lost record differently
        flown = f"{request.file}#named" if request.named else request.file
        flight = self._flight.get(flown)
        if flight is None or flight.done():
            flight = asyncio.get_running_loop().create_task(
                self._recreate_once(request, flown), name=f"recreate delta file {request.file}"
            )
            # WHY (2026-11-24): a copy whose wait timed out leaves the shielded flight with no waiter, and its failure
            # went unretrieved ("Task exception was never retrieved", a local replay's writer log); the flight's own
            # callback retrieves and logs it whether or not anyone still waits
            flight.add_done_callback(_flight_ended)
            self._flight = MappingProxyType({**self._flight, flown: flight})
        # shielded: a copy whose request is cancelled (its timeout) does not cancel the recreation the others wait for
        return (await asyncio.shield(flight)).value

    async def _recreate_once(self, request: _Request, flown: str) -> RecreateOutcome:
        try:
            outcome = await self._recreate(request)
        except _RefusedError:
            _RECREATIONS.labels(table=request.table, outcome="refused").inc()
            raise
        except Exception:
            # counted, and raised on to every copy waiting for it (framed back by serve_owner, logged there)
            _RECREATIONS.labels(table=request.table, outcome="failed").inc()
            raise
        finally:
            # the flight lets its own entry go as it ends: a request after it starts a recreation of its own
            if self._flight.get(flown) is asyncio.current_task():
                self._flight = MappingProxyType(
                    {file: flight for file, flight in self._flight.items() if file != flown}
                )
        _RECREATIONS.labels(table=request.table, outcome=outcome.value).inc()
        return outcome

    async def _recreate(self, request: _Request) -> RecreateOutcome:
        table = self._tables.get(request.table)
        if table is None:
            raise _RefusedError(f"{request.table}: not a table whose delta files this writer recreates")
        root = self._root if self._root is not None else delta_files_root()
        if root is None:
            raise _RefusedError("no delta files' directory is mounted on the writer")
        if (
            request.file.split("/", 1)[0] == table.name
            and (request.file, request.epoch) in OWN_DELTA_SAVES.records_landed_nothing
        ):
            # this process's registry heard this very record say nothing of the load landed (module docstring): many
            # copies ask for it once each, answered from that, never the epoch log read again for each
            return await self._confirm_empty(table, request, root)
        record = await self._changes.change(table.name, request.epoch)
        if record is None:
            if request.named:
                # the log no longer holds it: the durable list does, whatever its age (module docstring, "Past the
                # log"); never a recovery of the table for a reader's ask
                return await self._from_list(table, request, root)
            if await asyncio.to_thread(_covered_by_full, root, table.name, request.file):
                # WHY (2026-12-05): a file whose record has left the log is most often one a fold that deletes took once
                # its full held the change (decision 54), and the copy reads that change from the current full. Handing
                # the table to the recovery here rebuilt the whole table from L3 for a change the full already holds;
                # the only whole rebuild kept is a true cold start. Coverage is by the file's name alone (its write's
                # version below the full's folded_below), so no record is needed to answer it, and the one read is the
                # current full's manifest
                log.warning(
                    "a copy asked for a delta file whose record has left the epoch log, and the current full covers it: "
                    "answered covered, nothing read from L3 and no recovery started",
                    extra={"extra_data": {"table": table.name, "epoch": request.epoch, "file": request.file}},
                )
                return RecreateOutcome.COVERED
            # no record names the epoch's file, or its keys: a copy waiting on it is never read around (decision 29),
            # so the table is recovered from L3 once and published as a full (decision 28), which the copies wait for
            return await self._recover(table, request, "record_missing")
        if record.delta_file != request.file:
            # the file's name and keys come from the record alone: a request never names where the writer writes
            raise _RefusedError(
                f"{table.name}: the record of {request.epoch} names {record.delta_file!r}, not {request.file!r}"
            )
        if record.delta_file_owed is not None:
            # written by its table's owner from the record alone, never from L3's rows (module docstring, "An owed file")
            return await self._confirm_owed(table, record, root)
        if record.delta_file_unconfirmed:
            if record.unconfirmed_writer is not None:
                held = await self._intent_held(table, request, record.unconfirmed_writer)
                if held is not None:
                    return held
            outcome = record.load_outcome
            if outcome is not None and outcome.nothing_landed:
                return await self._confirm_empty(table, request, root)
            return await self._confirm(table, request, root, record)
        # every record of the commit naming this file (a commit split over several, changed_row_runs), whichever was
        # asked: checked and rebuilt from all of their keys, once (module docstring, "Exactly the commit's keys")
        run = await self._run_of(table.name, record)
        path = root / request.file
        try:
            lacking = await asyncio.to_thread(_keys_lacking, path, table, run.rows)
        except FileNotFoundError:
            if await asyncio.to_thread(_covered_by_full, root, table.name, request.file):
                # deleted by a fold that deletes once its full covered it (decision 54): the full holds the change, so
                # nothing is read from L3 and nothing written; the copy takes it from the full
                log.warning(
                    "a copy asked for a delta file the current full covers: answered covered, nothing read from L3",
                    extra={"extra_data": {"table": table.name, "epoch": request.epoch, "file": request.file}},
                )
                return RecreateOutcome.COVERED
            why = "file_missing"  # NOSILENT: recreated below, logged at WARNING
        except DeltaFileUnreadableError as exc:
            why = f"file_unreadable: {exc}"
        else:
            if not lacking:
                return RecreateOutcome.PRESENT
            # it reads, and holds no change of a key its record names: a copy cannot apply that key from it
            why = f"key_not_in_file: {lacking} of the record's keys"
        if record.whole_table and record.reason == RESET_REASON:
            # its clear and its rows are named by no record: rebuilt from the reset's bracket (_reset_lost)
            return await self._reset_lost(table, request, root, record, why)
        if run.keys_unknown:
            return await self._recover(table, request, why)
        delta, keys = await self._delta_from_l3(
            table,
            run.rows,
            run.prefixes,
            run.copy_prefixes,
            bracket=record,
            load=_load_request_stamp(record) if len(run.tokens) == 1 else None,
        )
        write_id = Path(request.file).stem
        # marked recreated (module docstring): a reader knows its delete flags are L3's at the rebuild; marked partial
        # too when the log could not show where the commit's records start or end
        written = await asyncio.to_thread(
            write_delta_file,
            root,
            delta,
            write_id,
            recreated_at=datetime.now(UTC),
            recreated_partial=not run.bounded,
        )
        if written != request.file:
            raise ValueError(f"{table.name}: the recreated file was named {written!r}, not {request.file!r}")
        if not run.bounded:
            _RECREATED_PARTIAL.labels(table=table.name, why="unbounded").inc()
        log.warning(
            "the writer recreated a delta file from L3 by key: a reader found it missing or unreadable",
            extra={
                "extra_data": {
                    "table": table.name,
                    "epoch": request.epoch,
                    "file": request.file,
                    "why": why,
                    "records": len(run.tokens),
                    "bounded": run.bounded,
                    "keys": keys,
                    "prefixes": len(delta.prefixes),
                    "entries": delta.entries,
                }
            },
        )
        return RecreateOutcome.RECREATED

    async def _from_list(self, table: FollowedTable, request: _Request, root: Path) -> RecreateOutcome:
        """a reader's named ask whose record the log no longer holds: rebuilt from the durable list's entry alone, its
        rows read back from L3 by the commit's epoch bracket (module docstring, "Past the log"); else why not, typed.

        :param table: the table
        :ptype table: FollowedTable
        :param request: the reader's named ask
        :ptype request: _Request
        :param root: the delta files' directory
        :ptype root: Path
        :return: ``recreated`` (marked partial), ``present``, ``covered``, ``record_not_in_log``, ``keys_not_listed``
            or ``no_bracket``
        :rtype: RecreateOutcome
        :raises ValueError: when the list's entry names another file than the one asked for (refused)
        """
        if self._workers is None:
            return self._not_rebuilt(
                table, request, RecreateOutcome.RECORD_NOT_IN_LOG, "no workers wired to read the list"
            )
        entry: DeltaListEntry | str = await delta_list_entry_at(root, table.name, request.epoch, workers=self._workers)
        if isinstance(entry, str):
            # no_list, before_list, thinned, list_gap, not_listed_yet, no_record: the list cannot name the record
            return self._not_rebuilt(table, request, RecreateOutcome.RECORD_NOT_IN_LOG, f"list: {entry}")
        if entry.file != request.file:
            # the file's name comes from the list's entry alone, as from a record: a request never names where to write
            raise _RefusedError(
                f"{table.name}: the list's entry of {request.epoch} names {entry.file!r}, not {request.file!r}"
            )
        if entry.owed is not None:
            owed = _owed_of_entry(table.name, entry)
            if owed is None:
                return self._not_rebuilt(
                    table,
                    request,
                    RecreateOutcome.KEYS_NOT_LISTED,
                    "an owed entry of listed keys or prefixes: the list keeps none",
                )
            return await self._confirm_owed(table, owed, root)
        if entry.whole_table or entry.unconfirmed or entry.intent:
            # its reach is key prefixes (a load's, a clear's) or a failed load's unconfirmed file: the list keeps no
            # prefix, and a bracket read finds rows, never the prefixes a file clears
            return self._not_rebuilt(
                table, request, RecreateOutcome.KEYS_NOT_LISTED, "a whole-table or unconfirmed entry"
            )
        if entry.s_min is None or entry.s_max is None:
            # a writer built before s_max (or a write that joined no transaction): no bracket names the commit's rows
            return self._not_rebuilt(table, request, RecreateOutcome.NO_BRACKET, "the entry names no s_max")
        why = await self._file_state(root, table, request)
        if isinstance(why, RecreateOutcome):
            return why
        if self._notes is None:
            return self._not_rebuilt(table, request, RecreateOutcome.NO_BRACKET, "no epoch-range reader wired")
        keys = await _bracket_keys(self._notes, table, entry.s_min, entry.s_max)
        if isinstance(keys, str):
            # notes_unavailable: the table carries no row epoch, so no range read can name its rows
            return self._not_rebuilt(table, request, RecreateOutcome.NO_BRACKET, f"range read: {keys}")
        delta = _rebuilt_delta(table)
        read = await self._keys_from_l3(table, delta, keys)
        # always partial (module docstring, "Past the log"): what L3 still holds in the bracket may lack a key the
        # commit wrote, so a keys reader treats the table's keys as unknown, never as the commit's
        written = await asyncio.to_thread(
            write_delta_file,
            root,
            delta,
            Path(request.file).stem,
            recreated_at=datetime.now(UTC),
            recreated_partial=True,
        )
        if written != request.file:
            raise ValueError(f"{table.name}: the recreated file was named {written!r}, not {request.file!r}")
        _RECREATED_PARTIAL.labels(table=table.name, why="past_log").inc()
        log.warning(
            "the writer rebuilt a delta file past the epoch log from the durable list's bracket, by an epoch range of "
            "L3, marked partial",
            extra={
                "extra_data": {
                    "table": table.name,
                    "epoch": request.epoch,
                    "file": request.file,
                    "why": why,
                    "position": entry.position,
                    "s_min": entry.s_min,
                    "s_max": entry.s_max,
                    "keys_unknown": entry.keys_unknown,
                    "keys": read,
                    "entries": delta.entries,
                }
            },
        )
        return RecreateOutcome.RECREATED

    async def _file_state(self, root: Path, table: FollowedTable, request: _Request) -> RecreateOutcome | str:
        """whether the asked file must be rebuilt (why, as text) or is answered as it is: ``present`` when it reads
        whole (no record's keys to check it against: its checksum and every array are verified), ``covered`` when it
        is gone and the current full covers it by its name (decision 54).

        :param root: the delta files' directory
        :ptype root: Path
        :param table: the table
        :ptype table: FollowedTable
        :param request: the ask
        :ptype request: _Request
        :return: the answer, or why the file is rebuilt
        :rtype: RecreateOutcome | str
        """
        try:
            await asyncio.to_thread(read_delta_table, root / request.file, table=table.name)
        except FileNotFoundError:
            if await asyncio.to_thread(_covered_by_full, root, table.name, request.file):
                return RecreateOutcome.COVERED
            return "file_missing"  # NOSILENT: rebuilt by the caller, logged at WARNING
        except DeltaFileUnreadableError as exc:
            return f"file_unreadable: {exc}"
        return RecreateOutcome.PRESENT

    def _not_rebuilt(
        self, table: FollowedTable, request: _Request, outcome: RecreateOutcome, why: str
    ) -> RecreateOutcome:
        """log why a named ask past the log is not rebuilt, and answer it; no recovery of the table is started.

        :param table: the table
        :ptype table: FollowedTable
        :param request: the ask
        :ptype request: _Request
        :param outcome: the answer
        :ptype outcome: RecreateOutcome
        :param why: what decided it
        :ptype why: str
        :return: ``outcome``
        :rtype: RecreateOutcome
        """
        log.warning(
            "a reader asked for a delta file whose record has left the epoch log, and it cannot be rebuilt from the "
            "durable list; answered why, and no recovery started",
            extra={
                "extra_data": {
                    "table": table.name,
                    "epoch": request.epoch,
                    "file": request.file,
                    "why": why,
                    "outcome": outcome.value,
                }
            },
        )
        return outcome

    async def _run_of(self, table: str, record: EpochChange) -> _Run:
        """every record of ``record``'s commit that names its file (a commit too large for one record is several
        naming one file, :func:`~threetears.core.collections.epoch_change.changed_row_runs`), read by the table's key
        from the epoch log (:meth:`~threetears.core.collections.epoch_change.EpochChangeReader.changes_after`); never a
        scan of the log, never L3.

        Why: the rebuilt file is the commit's, so it must hold every record's keys whichever record a reader asked
        for; rebuilt from the asked record alone, a later ask for the next record renamed the file over with only
        that record's keys, and a reader of the first lost them.

        **Found by its parts, whatever sits between.** The commit's records are appended one by one with no lock on
        the table (:meth:`threetears.epoch.generation.EpochGenerationSource.advance_with_change`), so another commit's
        record of the table (another writer's, or a load's intent) may land between two of them. Each record names
        its place among them (:attr:`~threetears.core.collections.epoch_change.EpochChange.part`, ``(index,
        count)``), and each later one where the first went (``part_from``): the earlier parts are read between
        ``part_from`` and the asked record, the later ones a window at a time after it, each window twice the last,
        until every index is held or the table's newest epoch is reached. The run is whole (``bounded``) exactly when
        every index is held; otherwise (the log no longer holds a part, the commit's last records are not appended
        yet, or the log was put back between them) the rebuild holds the parts found and says it is partial.

        **A record from a writer built before parts** names no place: its run is gathered as before, the
        neighbouring records of the table naming its file until one names another (:meth:`_run_before`,
        :meth:`_run_after`), and is never known whole, since a concurrent commit's record may have stopped the walk
        short: the rebuild says it is partial.

        :param table: the table
        :ptype table: str
        :param record: the asked record
        :ptype record: EpochChange
        :return: the run, oldest first (by part, for a record naming its place)
        :rtype: _Run
        """
        file = record.delta_file
        split = split_generation_token(record.token)
        if file is None or split is None:
            return _Run.of((record,), bounded=False)
        incarnation, seq = split
        if record.part is None:
            before, _ = await self._run_before(table, file, incarnation, seq)
            after, _ = await self._run_after(table, file, incarnation, seq)
            return _Run.of((*before, record, *after), bounded=False)
        index, total = record.part
        found: dict[int, EpochChange] = {index: record}
        first = record.part_from
        if index > 0 and first is not None and first < seq:
            walk = await self._changes.changes_after(table, f"{incarnation}:{first - 1}", f"{incarnation}:{seq - 1}")
            _take_parts(walk.changes, file, total, found)
        if len(found) < total:
            await self._parts_after(table, file, total, incarnation, seq, found)
        return _Run.of(tuple(found[part] for part in sorted(found)), bounded=len(found) == total)

    async def _parts_after(
        self, table: str, file: str, total: int, incarnation: str, seq: int, found: dict[int, EpochChange]
    ) -> None:
        """add to ``found`` the parts of ``file``'s commit after ``seq``, a window of the table's records at a time,
        each twice the last, until every one of ``total`` is held or the table's newest epoch is reached
        (:meth:`_run_of`).

        :param table: the table
        :ptype table: str
        :param file: the commit's file
        :ptype file: str
        :param total: how many records the commit has
        :ptype total: int
        :param incarnation: the log's incarnation
        :ptype incarnation: str
        :param seq: the asked record's sequence
        :ptype seq: int
        :param found: the parts held, by index, added to
        :ptype found: dict[int, EpochChange]
        :return: nothing
        :rtype: None
        """
        heads = self._generations if self._generations is not None else self._changes
        if not isinstance(heads, _Heads):
            return
        head_at = split_generation_token(await heads.current(table))
        if head_at is None or head_at[0] != incarnation:
            # another incarnation's head (the log was put back since): the rest cannot be read in this one
            return
        low, head, width = seq, head_at[1], _RUN_WINDOW
        while low < head and len(found) < total:
            high = min(head, low + width)
            walk = await self._changes.changes_after(table, f"{incarnation}:{low}", f"{incarnation}:{high}")
            _take_parts(walk.changes, file, total, found)
            low, width = high, width * 2

    async def _run_before(
        self, table: str, file: str, incarnation: str, seq: int
    ) -> tuple[tuple[EpochChange, ...], bool]:
        """the records of the table just before ``seq`` naming ``file``, oldest first, and whether a record naming
        another file (or the incarnation's start) was reached: for a record naming no place among its commit's
        (:meth:`_run_of`).

        :param table: the table
        :ptype table: str
        :param file: the file
        :ptype file: str
        :param incarnation: the log's incarnation
        :ptype incarnation: str
        :param seq: the asked record's sequence
        :ptype seq: int
        :return: the records, and whether the start was found
        :rtype: tuple[tuple[EpochChange, ...], bool]
        """
        found: list[EpochChange] = []
        high, width = seq - 1, _RUN_WINDOW
        while high >= 1:
            low = max(0, high - width)
            walk = await self._changes.changes_after(table, f"{incarnation}:{low}", f"{incarnation}:{high}")
            for change in reversed(walk.changes):
                if change.delta_file != file:
                    return tuple(reversed(found)), True
                found.append(change)
            if not walk.complete and walk.reason == "aged_out":
                # the log's front is past the window's start: a record of the run may have been there
                return tuple(reversed(found)), False
            high, width = low, width * 2
        # the incarnation's start: nothing of the table before it
        return tuple(reversed(found)), True

    async def _run_after(
        self, table: str, file: str, incarnation: str, seq: int
    ) -> tuple[tuple[EpochChange, ...], bool]:
        """the records of the table just after ``seq`` naming ``file``, oldest first, and whether a record naming
        another file (or the table's newest epoch) was reached: for a record naming no place among its commit's
        (:meth:`_run_of`). Up to the table's newest epoch, read from the generations (or the log itself).

        :param table: the table
        :ptype table: str
        :param file: the file
        :ptype file: str
        :param incarnation: the log's incarnation
        :ptype incarnation: str
        :param seq: the asked record's sequence
        :ptype seq: int
        :return: the records, and whether the end was found
        :rtype: tuple[tuple[EpochChange, ...], bool]
        """
        heads = self._generations if self._generations is not None else self._changes
        if not isinstance(heads, _Heads):
            return (), False
        head_at = split_generation_token(await heads.current(table))
        if head_at is None or head_at[0] != incarnation:
            # another incarnation's head (the log was put back since): the run's end cannot be read in this one
            return (), False
        found: list[EpochChange] = []
        low, head, width = seq, head_at[1], _RUN_WINDOW
        while low < head:
            high = min(head, low + width)
            walk = await self._changes.changes_after(table, f"{incarnation}:{low}", f"{incarnation}:{high}")
            for change in walk.changes:
                if change.delta_file != file:
                    return tuple(found), True
                found.append(change)
            low, width = high, width * 2
        return tuple(found), True

    async def _intent_held(self, table: FollowedTable, request: _Request, writer: str) -> RecreateOutcome | None:
        """a load's intent record: ``superseded`` once a later record of the table names its file, ``pending`` while its
        loading writer's beat is kept, ``None`` (confirm it) once that beat is gone (module docstring).

        :param table: the table
        :ptype table: FollowedTable
        :param request: the copy's request, its epoch the intent's
        :ptype request: _Request
        :param writer: the loading writer's beat key, as the record names it
        :ptype writer: str
        :return: the answer, or None to confirm the file now
        :rtype: RecreateOutcome | None
        """
        if await self._superseded(table.name, request):
            log.info(
                "a load's intent record is superseded by a later record naming its file: that record alone applies it",
                extra={"extra_data": {"table": table.name, "epoch": request.epoch, "file": request.file}},
            )
            return RecreateOutcome.SUPERSEDED
        if self._writers is None:
            log.warning(
                "a load's intent record names its loading writer, and this writer reads no beats: it is never "
                "confirmed until a later record supersedes it",
                extra={"extra_data": {"table": table.name, "epoch": request.epoch, "writer": writer}},
            )
            return RecreateOutcome.PENDING
        if not await self._writers.gone(writer):
            return RecreateOutcome.PENDING
        # gone: no record of its own comes now. Looked for once more, so a record written just before it went is the
        # one applied, never the file confirmed over it as well
        if await self._superseded(table.name, request):
            return RecreateOutcome.SUPERSEDED
        log.warning(
            "a load's loading writer is gone and no record superseded its intent: the file is confirmed from L3",
            extra={"extra_data": {"table": table.name, "epoch": request.epoch, "writer": writer}},
        )
        return None

    async def _superseded(self, table: str, request: _Request) -> bool:
        """whether a record of ``table`` after the request's epoch names the request's file (the epoch log, NATS: never
        L3).

        :param table: the table
        :ptype table: str
        :param request: the request
        :ptype request: _Request
        :return: whether one does
        :rtype: bool
        """
        if self._generations is None:
            return False
        now = await self._generations.current(table)
        if now == request.epoch:
            return False
        walk = await self._changes.changes_after(table, request.epoch, now)
        return names_file_after(walk.changes, request.file, request.epoch)

    async def _confirm(
        self, table: FollowedTable, request: _Request, root: Path, record: EpochChange
    ) -> RecreateOutcome:
        """write a failed load request's file again from L3 (module docstring): each prefix it clears, then the rows L3
        holds under it, read by the prefix; its other keys, read from the file, read from L3 by key once
        (:meth:`_confirmed_delta`); written under its name marked confirmed; the fold told. A file missing or unreadable
        is rebuilt from the load's prefixes instead (:meth:`_confirm_lost`).

        :param table: the table
        :ptype table: FollowedTable
        :param request: the copy's request, its file the one the record names unconfirmed
        :ptype request: _Request
        :param root: the delta files' directory
        :ptype root: Path
        :param record: the record naming the file unconfirmed
        :ptype record: EpochChange
        :return: ``recreated`` once confirmed, ``present`` when it was already, ``recovering`` when the file is lost
            and its record names no prefix (the last resort)
        :rtype: RecreateOutcome
        """
        try:
            held = await asyncio.to_thread(read_delta_file_keys, root / request.file, table=table.name)
        except FileNotFoundError:
            return await self._confirm_lost(table, request, root, record, "unconfirmed_file_missing")
        except DeltaFileUnreadableError as exc:
            return await self._confirm_lost(table, request, root, record, f"unconfirmed_file_unreadable: {exc}")
        if held.confirmed:
            return RecreateOutcome.PRESENT
        delta, keys = await self._confirmed_delta(table, held, record)
        write_id = Path(request.file).stem
        written = await asyncio.to_thread(write_delta_file, root, delta, write_id, confirmed=True)
        if written != request.file:
            raise ValueError(f"{table.name}: the confirmed file was named {written!r}, not {request.file!r}")
        log.warning(
            "the writer confirmed a failed load request's delta file from L3 by key: the rows that committed, as L3 "
            "holds them, the rest delete markers",
            extra={
                "extra_data": {
                    "table": table.name,
                    "epoch": request.epoch,
                    "file": request.file,
                    "keys": keys,
                    "entries": delta.entries,
                }
            },
        )
        if self._folds is not None:
            self._folds.confirmed(table.name, file=request.file, epoch=request.epoch)
        return RecreateOutcome.RECREATED

    async def _confirmed_delta(
        self, table: FollowedTable, held: DeltaKeys, record: EpochChange
    ) -> tuple[TableDelta, int]:
        """what a failed load request's readable file is confirmed as: each prefix the file clears, then the rows L3
        holds under it, read by the prefix (:meth:`_delta_from_l3`); its copy-only clears as the record names them; then
        every key of the file under none of those, read from L3 by key, a key L3 does not hold a delete marker.

        WHY (2026-12-05, a possible stale-rows case seen beside the lost file's rebuild, then shown by a copy-level
        test): the confirm wrote only the file's keys, read by key, and no clear. A load that replaced a prefix (cleared
        IL, then wrote its rows) and failed part way had its clear committed in L3; the confirmed file said none, and a
        copy applies a file's own clears alone (the registry's ``_apply_file_prefixes`` tells a copy ``reach.prefixes``,
        the file's, never the record's), so every copy kept the old IL rows L3 had deleted, with nothing that would ever
        take them out. The file's clears are kept now, and what L3 holds under each is read by the prefix, as a lost
        file's rebuild reads its load's prefixes (:meth:`_confirm_lost`): the key's leading columns, a range of the key's
        index, a page at a time; rows read are the prefix's rows. The file's own clears rather than the record's
        prefixes: they are what the load did to L3, and never wider, so a load that only upserted (it clears nothing) is
        still confirmed by its keys alone, as before. A file key under a cleared prefix needs no read of its own (the
        prefix's read answers it, and the clear removes it from a copy where L3 has none); a key under a copy-only clear
        is not read (L3 keeps it, no copy holds it after the commit). Every other key is read by key, as before.

        WHY the file's own copy-only clears are left out (2026-12-05, seen in the writer-gaps diagnosis): the load's
        last request writes its drops into its file (``DeltaKeys.copy_only``), and its record, failed, names none. This
        took them for ordinary clears: each read from L3 by its prefix (a needless read, one a drop a confirm; the
        file's own clear above it had read those rows already) and written as a clear. A failed request's drops never
        apply (``SchemaBackedCollection.load_files``), so they are neither cleared nor read under here, and a file key
        under one alone is read by key as any other key the request sent.

        :param table: the table
        :ptype table: FollowedTable
        :param held: the file's reach, as read from it
        :ptype held: DeltaKeys
        :param record: the record naming the file unconfirmed
        :ptype record: EpochChange
        :return: the delta, and the keys read by key
        :rtype: tuple[TableDelta, int]
        """
        # function-local: the file's few prefixes and the record's few copy prefixes, as text
        dropped = [dict(prefix) for prefix in record.copy_prefixes or ()]
        cleared = [
            dict(prefix)
            for at, prefix in enumerate(held.prefixes)
            if at not in held.copy_only and dict(prefix) not in dropped
        ]
        delta, _ = await self._delta_from_l3(table, (), cleared, dropped, bracket=record)
        # the file's keys less those under a clear or a drop, on a thread: CPU that grows with the file's keys
        keys = await asyncio.to_thread(_keys_not_under, held.keys, [*cleared, *dropped], table)
        return delta, await self._keys_from_l3(table, delta, keys)

    async def _confirm_lost(
        self, table: FollowedTable, request: _Request, root: Path, record: EpochChange, why: str
    ) -> RecreateOutcome:
        """a failed load request's file lost (missing or unreadable) before it was confirmed: rebuilt from the part of
        the table its record names, read from L3 by that part, written under its name marked confirmed, the fold told.

        WHY (2026-12-05, owner's ruling "a failed load's missing file is rebuilt by its own part, not the whole table"):
        the request's keys were only in its file, so this went to the whole-table recovery, which read every state of
        the table from L3 (a load's record carries no scopes and no notes bracket) and published a full every waiting
        copy reloaded: the whole table for one load's prefix, beside the commonest wait there is. The record names the
        load's prefixes, so the file is rebuilt as a lost listed load's file is (:meth:`_delta_from_l3`): each prefix
        cleared, then the rows L3 holds under it, read a page at a time by the prefix (the key's leading columns, a
        range of the key's index). A load that failed part way may have cleared its prefix with only some rows landed;
        what L3 holds under the prefix is then exactly what committed, and the clear makes a copy drop what L3 no longer
        has. Answered ``recreated``, as a confirmed file: a waiting copy applies it as any load's, no full and no whole
        reload. Not marked recreated: like the confirm from the file's keys, it is the request's reach as L3 holds it.

        :param table: the table
        :ptype table: FollowedTable
        :param request: the copy's request
        :ptype request: _Request
        :param root: the delta files' directory
        :ptype root: Path
        :param record: the record naming the file unconfirmed
        :ptype record: EpochChange
        :param why: how the file was lost, for the log
        :ptype why: str
        :return: ``recreated``, or ``recovering`` for a record naming no prefix
        :rtype: RecreateOutcome
        """
        if not record.prefixes:
            # WHY (2026-12-05): the last resort, kept for exactly this case: a record naming no prefix leaves nothing to
            # rebuild the file by, its keys having been only in the file. No checked record reaches here (an
            # unconfirmed file is named only on a whole-table record of a load's prefixes, epoch_change's
            # _check_unconfirmed; an owed one goes to _confirm_owed), so it guards an unchecked record alone
            return await self._recover(table, request, why)
        delta, _ = await self._delta_from_l3(
            table,
            (),
            record.prefixes or (),
            record.copy_prefixes or (),
            bracket=record,
            # an unconfirmed file is named only on a load's record (epoch_change._check_unconfirmed), so the record is
            # a load request's by its form alone: no marker read is needed to tell it from a run delete's
            load=_load_request_stamp(record),
            load_proven=True,
        )
        written = await asyncio.to_thread(write_delta_file, root, delta, Path(request.file).stem, confirmed=True)
        if written != request.file:
            raise ValueError(f"{table.name}: the confirmed file was named {written!r}, not {request.file!r}")
        log.warning(
            "a failed load request's unconfirmed delta file was lost before it was confirmed: the writer rebuilt it "
            "from L3 by the load's prefixes alone, marked confirmed; no recovery of the table and no full",
            extra={
                "extra_data": {
                    "table": table.name,
                    "epoch": request.epoch,
                    "file": request.file,
                    "why": why,
                    "prefixes": len(delta.prefixes),
                    "entries": delta.entries,
                }
            },
        )
        if self._folds is not None:
            self._folds.confirmed(table.name, file=request.file, epoch=request.epoch)
        return RecreateOutcome.RECREATED

    async def _confirm_owed(self, table: FollowedTable, record: EpochChange, root: Path) -> RecreateOutcome:
        """write an owed file from its record alone (module docstring, "An owed file"), marked confirmed; the fold
        told it.

        :param table: the table
        :ptype table: FollowedTable
        :param record: the record naming it owed
        :ptype record: EpochChange
        :param root: the delta files' directory
        :ptype root: Path
        :return: ``recreated``, ``present``, ``pending`` or ``no_bracket``
        :rtype: RecreateOutcome
        """
        assert record.delta_file is not None and record.delta_file_owed is not None  # noqa: S101 -- the caller's
        file = record.delta_file
        try:
            held = await asyncio.to_thread(read_delta_file_keys, root / file, table=table.name)
        except FileNotFoundError:
            held = None  # NOSILENT: owed, not yet written: written below
        except DeltaFileUnreadableError as exc:
            # a write cut short is never renamed into place (write_table_file), so this is damage: written again
            log.warning(
                "an owed delta file is on the volume and unreadable: the owner writes it again",
                extra={"extra_data": {"table": table.name, "file": file, "error": str(exc)}},
            )
            held = None
        if held is not None and held.confirmed:
            return RecreateOutcome.PRESENT
        key_types = {column: rail_arrow_types(table.columns)[column] for column in table.key}
        partial = False
        read = 0
        if record.delta_file_owed == OWED_CLEARED:
            # the table was emptied and this change wrote nothing: the clear alone, nothing read
            keys = pa.table({column: pa.array([], pa.string()) for column in table.key})
            prefixes: list[dict[str, str]] = [{}]
        else:
            reach = await self._commit_reach(table, record)
            if isinstance(reach, RecreateOutcome):
                return reach  # pending: a part of the change not appended yet
            if isinstance(reach, str):
                if reach != _NO_BRACKET:
                    return self._not_rebuilt(
                        table,
                        _Request(table=table.name, file=file, epoch=record.token),
                        RecreateOutcome.NO_BRACKET,
                        reach,
                    )
                # a record naming neither its keys nor a bracket: its prefixes' clears alone, as before
                reach = _CommitReach(
                    prefixes=_reach_prefixes(record),
                    keys=pa.table({column: pa.array([], pa.string()) for column in table.key}),
                    bracket=False,
                    partial=False,
                )
            prefixes, keys, partial = list(reach.prefixes), reach.keys, reach.partial
            if reach.bracket:
                read = int(keys.num_rows)
                _KEYS_READ.labels(table=table.name).inc(read)
        written = (
            await asyncio.to_thread(
                write_keys_file,
                root,
                table.name,
                key_types,
                keys,
                prefixes,
                Path(file).stem,
                confirmed=True,
                partial=partial,
                racing=True,
            )
            if record.delta_file_owed != OWED_CLEARED
            else await asyncio.to_thread(_write_cleared, root, table, Path(file).stem)
        )
        if written != file:
            raise ValueError(f"{table.name}: the owed file was written as {written!r}, not {file!r}")
        if partial:
            _RECREATED_PARTIAL.labels(table=table.name, why="owed_bracket").inc()
        log.warning(
            "the owner wrote an owed delta file from its record, by key",
            extra={
                "extra_data": {
                    "table": table.name,
                    "epoch": record.token,
                    "file": file,
                    "kind": record.delta_file_owed,
                    "keys": int(keys.num_rows),
                    "keys_read": read,
                    "prefixes": len(prefixes),
                    "partial": partial,
                }
            },
        )
        if record.delta_file_owed == OWED_CLEARED:
            if self._folds is not None:
                self._folds.confirmed(table.name, file=file, epoch=record.token)
        elif isinstance(self._folds, _KeysConfirmedFolds):
            self._folds.keys_confirmed(table.name, file=file, epoch=record.token)
        if (
            self._owed_written is not None
            and record.delta_file_owed != OWED_CLEARED
            and record.s_min is not None
            and record.s_max is not None
        ):
            # exactly the files the hub holds cleanup for (lost_writes holds a bracket's keys file, never a clear or a
            # file with no bracket): the owner reports this one written, and the hub removes its hold
            self._owed_written(OwedHold(table=table.name, s_min=record.s_min, file=file), record.token)
        return RecreateOutcome.RECREATED

    async def _commit_reach(self, table: FollowedTable, record: EpochChange) -> _CommitReach | RecreateOutcome | str:
        """what a commit's file is rebuilt from, by its record alone: the prefixes it cleared (a reset's whole-table
        clear first), and its keys, exact from its records or read back from L3 by its bracket ``[s_min, s_max]``. The
        one reading shared by an owed file (:meth:`_confirm_owed`) and a reset's lost plain file (:meth:`_reset_lost`).

        WHY (2026-12-05, owner's ruling "a reset's lost file is rebuilt as the clear plus its commit's own rows"): a
        reset's record names the whole table and no rows, yet its file carries the rows its transaction wrote after the
        clear, which exist nowhere else but L3. The owed path already read them by the bracket; the plain path rebuilt
        the file with neither the clear nor the rows, and a copy applying it kept every row from before the reset. One
        reading for both, so the two never drift apart.

        **The read's key**: the bracket read (:func:`_bracket_keys`) is the restore index's range read, ``(scope,
        epoch, key...)`` one range a scope touched since ``s_min``; never the table. For a reset that wrote 5 rows into
        a large table it touches those 5 versions, any other commit's rows of the table stamped in the same
        milliseconds, and one scope epochs row a scope touched since ``s_min``.

        **A later run delete in the same transaction** (a prefix the original file names beside the empty one, kept
        only with its own newer stamp, ``TableDelta.clears``) is not named by the record (a reset names no prefix,
        ``check_whole_reach``) and is not rebuilt. Its effect is in the rows: every version the run hid lies in the
        bracket (the run's stamp is inside it), so its key comes back as a delete marker, which carries no stamp, and
        the rebuilt file then claims none (:meth:`_reset_lost`). The owed path does the same.

        **The clear's stamp** (2026-12-05, owner's rulings "a rebuilt reset's stamp is read from its marker row" and
        "files rebuilt from L3 are written with their stamps"): the reset marker's own, read by key
        (:meth:`_marker_stamps`), never the record's ``s_min``, which is the whole transaction's lowest stamp and below
        the reset's when the transaction wrote another table first: a clear stamped there would keep held rows the
        reset hid.

        :param table: the table
        :ptype table: FollowedTable
        :param record: the commit's record naming its file
        :ptype record: EpochChange
        :return: the reach; ``pending`` while a part of the change is not appended yet; :data:`_NO_BRACKET` when the
            record names neither keys nor a bracket; else why the bracket could not be read
        :rtype: _CommitReach | RecreateOutcome | str
        """
        prefixes = _reach_prefixes(record)
        if record.rows:
            # every record of the change naming the file (a change too large for one is several): its keys, exact
            run = await self._run_of(table.name, record)
            if not run.bounded:
                log.info(
                    "a change rebuilt from its record has records not appended yet: it is written once every part is "
                    "held",
                    extra={"extra_data": {"table": table.name, "epoch": record.token, "file": record.delta_file}},
                )
                return RecreateOutcome.PENDING
            return _CommitReach(prefixes=prefixes, keys=_record_keys(run.rows, table.key), bracket=False, partial=False)
        if record.s_min is None or record.s_max is None:
            return _NO_BRACKET
        if self._notes is None:
            return "no epoch-range reader wired for the record's bracket"
        partial = not await self._bracket_whole(record.s_min)
        found = await _bracket_keys(self._notes, table, record.s_min, record.s_max)
        if isinstance(found, str):
            return f"range read: {found}"
        return _CommitReach(prefixes=prefixes, keys=found, bracket=True, partial=partial)

    async def _reset_lost(
        self, table: FollowedTable, request: _Request, root: Path, record: EpochChange, why: str
    ) -> RecreateOutcome:
        """a reset's plain file lost (missing, unreadable): rebuilt as the whole table's clear, then the rows its own
        commit wrote, read from L3 by the commit's bracket (:meth:`_commit_reach`), marked recreated (and partial when
        quiet-time cleanup may have taken a version in the bracket).

        WHY (2026-12-05, owner's ruling "a reset's lost file is rebuilt as the clear plus its commit's own rows"): see
        :meth:`_commit_reach`. A record naming no bracket (a broker built before ``s_max``) is never rebuilt as the clear
        alone, which would drop the commit's rows from every copy: a copy's ask hands the table to decision 28's
        recovery, a reader's named ask is answered ``no_bracket``.

        :param table: the table
        :ptype table: FollowedTable
        :param request: the ask
        :ptype request: _Request
        :param root: the delta files' directory
        :ptype root: Path
        :param record: the reset's record naming the file
        :ptype record: EpochChange
        :param why: how the file was lost, for the log
        :ptype why: str
        :return: ``recreated``, ``pending``, ``recovering``, or ``no_bracket`` for a named ask
        :rtype: RecreateOutcome
        """
        reach = await self._commit_reach(table, record)
        if isinstance(reach, RecreateOutcome):
            return reach
        if isinstance(reach, str):
            said = "the record names no bracket" if reach == _NO_BRACKET else reach
            if request.named:
                return self._not_rebuilt(table, request, RecreateOutcome.NO_BRACKET, f"a reset: {said}")
            return await self._recover(table, request, f"{why}; a reset: {said}")
        delta = _rebuilt_delta(table)
        # the whole table's clear first, as the original file named it (a reset names no other prefix), stamped with
        # the reset marker's epoch when its one row is read (None leaves the file unstamped: the readers' fallback)
        stamps = await self._marker_stamps(table, record, ({},)) if delta.stamps else None
        delta.clears_table(epoch=stamps[0] if stamps else None)
        read = await self._keys_from_l3(table, delta, reach.keys)
        written = await asyncio.to_thread(
            write_delta_file,
            root,
            delta,
            Path(request.file).stem,
            recreated_at=datetime.now(UTC),
            recreated_partial=reach.partial,
        )
        if written != request.file:
            raise ValueError(f"{table.name}: the recreated file was named {written!r}, not {request.file!r}")
        if reach.partial:
            _RECREATED_PARTIAL.labels(table=table.name, why="reset_bracket").inc()
        log.warning(
            "the writer rebuilt a reset's lost delta file as the whole table's clear and its commit's own rows, read "
            "from L3 by the commit's bracket",
            extra={
                "extra_data": {
                    "table": table.name,
                    "epoch": request.epoch,
                    "file": request.file,
                    "why": why,
                    "s_min": record.s_min,
                    "s_max": record.s_max,
                    "keys": read,
                    "entries": delta.entries,
                    "partial": reach.partial,
                    "stamped": delta.stamped,
                }
            },
        )
        return RecreateOutcome.RECREATED

    async def _marker_stamps(
        self, table: FollowedTable, record: EpochChange, prefixes: Sequence[Mapping[str, str]]
    ) -> tuple[int, ...] | None:
        """the stamp of each clear a rebuilt file names, in ``prefixes``' order: its own marker's epoch in L3, read by
        the run-marker table's key, or None for the whole file when any one cannot be told exactly. The one rule for
        every rebuilt clear: a reset's (the empty prefix, its reset marker) and a load's or a run delete's (a prefix,
        its run marker).

        WHY (2026-12-05, owner's rulings "a rebuilt reset's stamp is read from its marker row, not carried in the
        record" and "a rebuilt load file reads its load's marker row for the clear's stamp"): the original file's
        clear carries exactly the epoch its marker row was written at (``reset_table``'s reset marker;
        ``delete_prefixes``' run markers, one a prefix, every one at the delete's one epoch,
        ``SchemaBackedCollection.delete_prefixes`` and ``SqlL3Backend._run_marker_statements``). That row is in L3
        already, so no record field and no message crossing to the hub is needed. The record's ``s_min`` is not it:
        that is the transaction's lowest stamp, below the marker's when the transaction wrote another table first.

        **The read's key**: ``(table_name, scope, prefix, epoch)``, the first three bound and ``epoch`` the range
        ``[s_min, s_max]``, the commit's own stamps, which hold its markers' (each is drawn in the transaction). A
        reset: the reset scope chr(30) and the empty prefix. A prefix: its scope column's value and its values in key
        order joined by chr(31), as the marker's write spells them; the record's text is Python's spelling of the
        value, the marker's the database's cast, which agree for the text and integer columns a run is keyed by. A
        prefix spelt otherwise (a timestamp, a numeric) finds no row and the file stays unstamped, never wrongly
        stamped. One statement a scope, its prefixes bound as one set, asking one row more than it names prefixes;
        rows touched: the markers of the named prefixes inside the commit's span, one each. A load of one state's
        prefix is one statement answering one row.

        **None, the whole file unstamped, with a warning** when any prefix answers no marker (quiet-time cleanup
        removed it once the commit's record is older than the change log holds; or the prefix is a reach the commit
        never cleared: a load request's own file clears nothing, the delete of what it replaces is a transaction of
        its own, below its bracket) or more than one (another transaction's marker of the prefix stamped inside the
        commit's span, or a prefix cleared twice in one transaction): which is the clear's cannot be told, and a
        guessed stamp is worse than none. Also None, with no read, for a record naming no bracket, a table that is
        not versioned, or a prefix no marker can name (one not leading the key, or not naming its scope).

        :param table: the table
        :ptype table: FollowedTable
        :param record: the commit's record, its bracket ``[s_min, s_max]``
        :ptype record: EpochChange
        :param prefixes: the clears, as the rebuilt file names them (text); the empty prefix a reset's
        :ptype prefixes: Sequence[Mapping[str, str]]
        :return: each clear's stamp, or None
        :rtype: tuple[int, ...] | None
        """
        versioned = versioned_table(table.name, l3=True)
        if versioned is None or record.s_min is None or record.s_max is None:
            return self._unstamped(table, record, len(prefixes), "no_bracket")
        # function-local: each clear's marker as (marker table, scope, prefix text), in the clears' order
        spelled = [_marker_of(versioned, prefix) for prefix in prefixes]
        named = [marker for marker in spelled if marker is not None]
        if len(named) != len(spelled):
            return self._unstamped(table, record, len(prefixes), "no_marker_names_it")
        groups: dict[tuple[str, str], list[str]] = {}
        for marker in named:
            texts = groups.setdefault(marker[:2], [])
            if marker[2] not in texts:
                texts.append(marker[2])
        # the marker table beside the followed one: its schema's, or the search path's when the name is bare; two
        # calls so each names its table as written (keyed by table_name, scope, prefix; epoch bracketed; one row each)
        owner = table.name.rpartition(".")[0]
        found: dict[tuple[str, str, str], int] = {}
        for (markers, scope), texts in groups.items():
            one = len(texts) == 1
            if owner:
                page = await keyset_page(
                    self._l3,
                    f"{owner}.{RUN_MARKERS_TABLE}",
                    columns=("prefix", EPOCH_COLUMN),
                    by={"table_name": versioned.name, "scope": scope, "prefix": AnyOf(texts)},
                    order=[Sort("prefix"), Sort("epoch", cast="bigint")],
                    limit=len(texts),
                    where=[
                        Fragment(f't."{EPOCH_COLUMN}" >= $1', (record.s_min,)),
                        Fragment(f't."{EPOCH_COLUMN}" <= $1', (record.s_max,)),
                    ],
                )
            else:
                page = await keyset_page(
                    self._l3,
                    RUN_MARKERS_TABLE,
                    columns=("prefix", EPOCH_COLUMN),
                    by={"table_name": versioned.name, "scope": scope, "prefix": AnyOf(texts)},
                    order=[Sort("prefix"), Sort("epoch", cast="bigint")],
                    limit=len(texts),
                    where=[
                        Fragment(f't."{EPOCH_COLUMN}" >= $1', (record.s_min,)),
                        Fragment(f't."{EPOCH_COLUMN}" <= $1', (record.s_max,)),
                    ],
                )
            answered = [texts[0] if one else str(row["prefix"]) for row in page.rows]
            if page.next_cursor is not None or sorted(answered) != sorted(texts):
                return self._unstamped(
                    table,
                    record,
                    len(prefixes),
                    "not_one_marker_each",
                    markers=len(page.rows) + (page.next_cursor is not None),
                )
            for text, row in zip(answered, page.rows, strict=True):
                found[(markers, scope, text)] = int(row[EPOCH_COLUMN])
        return tuple(found[marker] for marker in named)

    @staticmethod
    def _unstamped(
        table: FollowedTable, record: EpochChange, clears: int, why: str, *, markers: int | None = None
    ) -> None:
        """log why a rebuilt file's clears are written unstamped (:meth:`_marker_stamps`), and answer None.

        :param table: the table
        :ptype table: FollowedTable
        :param record: the commit's record
        :ptype record: EpochChange
        :param clears: the clears the file names
        :ptype clears: int
        :param why: why no stamp is given
        :ptype why: str
        :param markers: the marker rows answered, where read
        :ptype markers: int | None
        :return: None
        :rtype: None
        """
        log.warning(
            "a rebuilt delta file is written unstamped: a clear's marker could not be told by key in the commit's "
            "bracket",
            extra={
                "extra_data": {
                    "table": table.name,
                    "epoch": record.token,
                    "clears": clears,
                    "why": why,
                    "markers": markers,
                }
            },
        )

    async def _load_stamps(
        self,
        table: FollowedTable,
        record: EpochChange,
        prefixes: Sequence[Mapping[str, str]],
        stamp: int,
        *,
        proven: bool,
    ) -> tuple[int, ...] | None:
        """the stamp of each reach clear a load request's rebuilt file names: the load's own newest stamp ``stamp``
        (:func:`_load_request_stamp`), the same for every prefix; or None for the whole file, with a warning, when the
        record may be a run delete's instead.

        WHY (2026-12-05, owner's ruling "a rebuilt load rows file's clear is stamped with the load's newest stamp", on
        the condition of the late-apply tests in ``test_delta_recreate_load_stamp_orders``): a load request's own file is
        rows only, and its rebuild clears each reach prefix and re-lands every row L3 holds live under it now, so the
        clear had no marker and the file went unstamped; a copy applying it late (the readers' fallback, file order)
        removed held rows newer than the load that L3 still holds and the file did not carry. Stamped with the load's
        stamp, the clear removes only held rows below it (``HeldDeltaRows``: a clear at C removes rows strictly below
        C), and every one of those L3 still holds live under the prefix is in the file. The load's own commit removed
        nothing (a load inserts only; what it replaces is a transaction of its own, with its own file and markers), so
        no row the clear keeps is one the commit took away.

        **Telling a load request's record from a run delete's.** A record of a released writer's transaction (before
        ``s_max``, every 0.96 release) has the same form: whole table, prefixes, ``s_min`` and no ``s_max``. Its clear's
        true stamp is its run marker's, at or above its ``s_min``, and a clear stamped lower would keep rows the delete
        hid. So, unless the record's form proves it a load's (``proven``: an unconfirmed file is named only on a
        load's record), the run markers of the prefixes are read by the run-marker table's key
        ``(table_name, scope, prefix, epoch)``, epoch at or above ``stamp``, one row asked a scope: any marker there
        leaves the file unstamped. Quiet-time cleanup removes a marker only once its commit's record is older than the
        change log holds (:meth:`_marker_stamps`), so a run delete whose record is in the log still has its marker.
        A later commit's clear of the prefix (a second load's replace, a run delete) also leaves the file unstamped:
        safe, not exact. Rows touched: the markers of the prefixes from ``stamp`` on, at most one a scope.

        :param table: the table
        :ptype table: FollowedTable
        :param record: the load request's record
        :ptype record: EpochChange
        :param prefixes: the reach clears, as the rebuilt file names them (text)
        :ptype prefixes: Sequence[Mapping[str, str]]
        :param stamp: the load's own newest stamp
        :ptype stamp: int
        :param proven: the record is a load request's by its form alone
        :ptype proven: bool
        :return: each clear's stamp, or None
        :rtype: tuple[int, ...] | None
        """
        if not proven:
            versioned = versioned_table(table.name, l3=True)
            if versioned is None:
                return self._unstamped(table, record, len(prefixes), "no_bracket")
            # function-local: each clear's marker as (marker table, scope, prefix text), in the clears' order
            spelled = [_marker_of(versioned, prefix) for prefix in prefixes]
            named = [marker for marker in spelled if marker is not None]
            if len(named) != len(spelled):
                return self._unstamped(table, record, len(prefixes), "no_marker_names_it")
            groups: dict[tuple[str, str], list[str]] = {}
            for marker in named:
                texts = groups.setdefault(marker[:2], [])
                if marker[2] not in texts:
                    texts.append(marker[2])
            # the marker table beside the followed one, named as written in each call (as in _marker_stamps)
            owner = table.name.rpartition(".")[0]
            for (_markers, scope), texts in groups.items():
                if owner:
                    page = await keyset_page(
                        self._l3,
                        f"{owner}.{RUN_MARKERS_TABLE}",
                        columns=("prefix", EPOCH_COLUMN),
                        by={"table_name": versioned.name, "scope": scope, "prefix": AnyOf(texts)},
                        order=[Sort("prefix"), Sort("epoch", cast="bigint")],
                        limit=1,
                        where=[Fragment(f't."{EPOCH_COLUMN}" >= $1', (stamp,))],
                    )
                else:
                    page = await keyset_page(
                        self._l3,
                        RUN_MARKERS_TABLE,
                        columns=("prefix", EPOCH_COLUMN),
                        by={"table_name": versioned.name, "scope": scope, "prefix": AnyOf(texts)},
                        order=[Sort("prefix"), Sort("epoch", cast="bigint")],
                        limit=1,
                        where=[Fragment(f't."{EPOCH_COLUMN}" >= $1', (stamp,))],
                    )
                if page.rows:
                    return self._unstamped(table, record, len(prefixes), "a_marker_at_or_after_the_load", markers=1)
        return tuple(stamp for _ in prefixes)

    async def _bracket_whole(self, s_min: int) -> bool:
        """whether quiet-time cleanup can have removed nothing stamped at or above ``s_min``: its floor F (the oldest
        record the epoch log holds, :func:`~threetears.core.collections.quiet_cleanup.log_window_floor`) is at or below
        it, or no floor is published (cleanup then removes nothing). False when the log's state cannot be read.

        :param s_min: the bracket's lowest stamp
        :ptype s_min: int
        :return: whether a bracket read from ``s_min`` holds every key stamped there
        :rtype: bool
        """
        if not isinstance(self._changes, ChangeLogStateReading):
            return False
        try:
            floor = await log_window_floor(self._changes)
        except GenerationUnavailableError as exc:
            log.warning(
                "the epoch log's cleanup floor could not be read: an owed file's bracket is written marked partial",
                extra={"extra_data": {"error": str(exc)}},
            )
            return False
        return floor is None or floor <= s_min

    async def _confirm_empty(self, table: FollowedTable, request: _Request, root: Path) -> RecreateOutcome:
        """confirm a stopped load's file whose record says nothing of it landed (module docstring): written again under
        its name empty, marked confirmed, reading nothing from L3; handed to the fold's deletes at the record's epoch
        (decision 54), never to its folding and never to the orphan sweep. A file already confirmed is answered
        ``present`` and left alone (one read of its keys).

        :param table: the table
        :ptype table: FollowedTable
        :param request: the copy's request, its file the one the record names unconfirmed
        :ptype request: _Request
        :param root: the delta files' directory
        :ptype root: Path
        :return: ``recreated`` once confirmed empty, ``present`` when it was confirmed already
        :rtype: RecreateOutcome
        """
        try:
            held = await asyncio.to_thread(read_delta_file_keys, root / request.file, table=table.name)
        except FileNotFoundError:
            held = None  # NOSILENT: nothing landed, so nothing is lost: written empty below, logged at WARNING
        except DeltaFileUnreadableError:
            held = None  # NOSILENT: as a lost one: written empty below, logged at WARNING
        if held is not None and held.confirmed:
            return RecreateOutcome.PRESENT
        delta = TableDelta(name=table.name, types=rail_arrow_types(table.columns), key=tuple(table.key), from_l3=True)
        write_id = Path(request.file).stem
        written = await asyncio.to_thread(write_delta_file, root, delta, write_id, confirmed=True)
        if written != request.file:
            raise ValueError(f"{table.name}: the confirmed file was named {written!r}, not {request.file!r}")
        log.warning(
            "the writer confirmed a stopped load request's delta file as empty: its record says no row of it landed, "
            "so nothing was read from L3",
            extra={
                "extra_data": {
                    "table": table.name,
                    "epoch": request.epoch,
                    "file": request.file,
                    "file_found": held is not None,
                }
            },
        )
        # holds nothing: never folded (module docstring). Deleted only once every copy is past the record's epoch, never
        # by the orphan sweep: a copy older than 0.96.6 asked for it and reads it after this answer, and one that found
        # it swept first never asked again and held the load's states until it restarted
        OWN_DELTA_SAVES.wrote_landed_nothing(request.file, epoch=request.epoch)
        return RecreateOutcome.RECREATED

    async def _recover(self, table: FollowedTable, request: _Request, why: str) -> RecreateOutcome:
        if request.named:
            # a reader's named ask never starts a recovery of the table (module docstring, "A reader's named ask")
            outcome = RecreateOutcome.RECORD_NOT_IN_LOG if why == "record_missing" else RecreateOutcome.KEYS_NOT_LISTED
            log.warning(
                "a reader asked for a delta file that cannot be rebuilt by key; answered why, and no recovery started",
                extra={
                    "extra_data": {
                        "table": table.name,
                        "epoch": request.epoch,
                        "file": request.file,
                        "why": why,
                        "outcome": outcome.value,
                    }
                },
            )
            return outcome
        log.warning(
            "a commit too big to list lost its delta file (its keys were only in the file), or the log lost an epoch's "
            "record: the table goes to the recovery delta (decision 28), whose full the copies wait for",
            extra={"extra_data": {"table": table.name, "epoch": request.epoch, "file": request.file, "why": why}},
        )
        if self._recovery is None:
            raise LookupError(
                f"{table.name}: {request.file} lists no keys and no recovery is wired to recover the table"
            )
        await self._recovery.recover_table(table.name, epoch=request.epoch, file=request.file)
        return RecreateOutcome.RECOVERING

    async def _delta_from_l3(
        self,
        table: FollowedTable,
        rows: Sequence[ChangedRow],
        prefixes: Sequence[Mapping[str, str]],
        copy_prefixes: Sequence[Mapping[str, str]] = (),
        *,
        bracket: EpochChange | None = None,
        load: int | None = None,
        load_proven: bool = False,
    ) -> tuple[TableDelta, int]:
        """the change's rows as L3 holds them now: its prefixes' rows a page at a time, then its keys by key; a key L3
        no longer holds a delete marker.

        The prefixes its commit dropped from the copy only (``copy_prefixes``) are cleared as the original file cleared
        them, after its rows (``TableDelta.copy_clears``), and nothing under them is read: L3 keeps every row under
        them, so a read would put back into every copy the rows the commit let go (the owner's ruling of 2026-12-03 on
        the rows the copy's settle lets go). A prefix of the reach that one of them holds whole (the same prefix, or a
        longer one under it: a commit that wrote the run it drops) is not read at all; a key of the record's under one
        is not read either. A reach prefix wider than a drop (a load naming its state, dropping one run of it) is read
        as any reach is, and its rows under the drop are left out where the file is read, by the drop's clear after
        the rows.

        :param table: the table
        :ptype table: FollowedTable
        :param rows: the keys the commit's records name (every record of its run, :meth:`_run_of`)
        :ptype rows: Sequence[ChangedRow]
        :param prefixes: the key prefixes they name, each once
        :ptype prefixes: Sequence[Mapping[str, str]]
        :param copy_prefixes: the key prefixes they name dropped from the copy only, each once
        :ptype copy_prefixes: Sequence[Mapping[str, str]]
        :param bracket: the commit's record, whose ``[s_min, s_max]`` the clears' marker rows are read in
            (:meth:`_marker_stamps`) and whose ``s_max`` stamps the copy-only clears; None leaves every clear unstamped
        :ptype bracket: EpochChange | None
        :param load: for a load request's record (:func:`_load_request_stamp`), the load's own newest stamp, which its
            reach clears take (:meth:`_load_stamps`); None for any other record
        :ptype load: int | None
        :param load_proven: the record's form alone proves it a load request's (an unconfirmed file's), so no marker
            is read to tell it from a run delete's
        :ptype load_proven: bool
        :return: the delta, and the keys read by key
        :rtype: tuple[TableDelta, int]
        """
        types = rail_arrow_types(table.columns)
        every = [column.name for column in table.columns]
        delta = _rebuilt_delta(table)
        prefixes = [dict(prefix) for prefix in prefixes]
        dropped = [dict(prefix) for prefix in copy_prefixes]
        if prefixes:
            # cleared before its rows, as the original file cleared them (decision 23). Each stamped (2026-12-05, owner's
            # ruling "a rebuilt load file reads its load's marker row for the clear's stamp") with its own run marker's
            # epoch, read by key in the commit's bracket, the epoch the original's clear carries; when any one cannot
            # be told (none in the bracket, as for a reach prefix the commit never cleared, or two), every clear goes
            # unstamped and the file claims no stamps (the readers' fallback, file order), never a guess. A load
            # request's reach clears (a clear its original never had) take the load's own newest stamp instead
            # (owner's ruling of 2026-12-05, :meth:`_load_stamps`)
            if load is not None and bracket is not None and delta.stamps:
                stamps = await self._load_stamps(table, bracket, prefixes, load, proven=load_proven)
            else:
                stamps = (
                    await self._marker_stamps(table, bracket, prefixes)
                    if delta.stamps and bracket is not None
                    else None
                )
            if stamps is None:
                delta.clears(prefixes)
            else:
                for prefix, stamp in zip(prefixes, stamps, strict=True):
                    delta.clears([prefix], epoch=stamp)
        if dropped:
            # the copy's own drops, after its rows, as the original file named them, stamped as its writer stamped
            # them: the commit's s_max (save_delta_files, owner's ruling of 2026-12-05 on the copy-only stamp)
            delta.copy_clears(dropped)
            if delta.stamps and bracket is not None and bracket.s_max is not None:
                delta.stamp_copy_clears(bracket.s_max)
        selected = ", ".join(quote_identifier(name) for name in types)
        for prefix in prefixes:
            if any(all(prefix.get(column) == value for column, value in drop.items()) for drop in dropped):
                # every row under it is under a drop: L3 keeps them, and no copy holds them after this commit
                continue
            # the rows L3 holds under the prefix, a page at a time by the key: an index of the key reads it, a range
            columns = [column for column in table.key if column in prefix]
            last = columns[-1]
            pages = keyset_arrow_pages(
                self._l3,
                f"SELECT {selected} FROM {quote_identifier(table.name)}",  # noqa: S608 - trusted identifiers
                table.key,
                types=types,
                where={column: typed_text(table.kind(column), prefix[column]) for column in columns[:-1]} or None,
                where_any={last: (f"{sql_cast(table.kind(last))}[]", [typed_text(table.kind(last), prefix[last])])},
                page_size=self._page_size,
                table=table.name,
            )
            async for page in pages:
                delta.arrow(page, every)
        # the record's keys (their text, ``key_text``'s spelling) as Arrow key columns, each once in the order named;
        # what L3 answers is matched against them in Arrow, never a key held as a Python object. Built on a thread: its
        # texts, uniques and drop filter are CPU that grows with the change's keys (the loop held 0.255 s, v0.100.0)
        keys = await asyncio.to_thread(_named_keys, rows, table, dropped) if rows else None
        if keys is None or not keys.num_rows:
            return delta, 0
        return delta, await self._keys_from_l3(table, delta, keys)

    async def _keys_from_l3(self, table: FollowedTable, delta: TableDelta, keys: Any) -> int:
        """add to ``delta`` each key's row as L3 holds it now, read by key a page at a time, every column set; a key L3
        no longer holds a delete marker.

        :param table: the table
        :ptype table: FollowedTable
        :param delta: the file being made
        :ptype delta: TableDelta
        :param keys: the keys, text key columns named as the key's, each once
        :ptype keys: pyarrow.Table
        :return: the keys read by key
        :rtype: int
        """
        if not keys.num_rows:
            return 0
        types = rail_arrow_types(table.columns)
        every = [column.name for column in table.columns]
        casts = tuple(table.key_cast(column) for column in table.key)
        found: list[Any] = []
        for start in range(0, keys.num_rows, self._page_size):
            chunk = keys.slice(start, self._page_size)
            columns = [chunk.column(column) for column in table.key]
            keyed = await read_keyed_arrow(
                self._l3, table.name, keys=KeyBatch(tuple(table.key), columns, casts), types=types, batch=chunk.num_rows
            )
            _KEYS_READ.labels(table=table.name).inc(chunk.num_rows)
            for page in keyed:
                if page.num_rows:
                    delta.arrow(page, every)
                    # the rail's ``...Z`` of an instant key matched in the record's canonical text, never as given
                    found.append(joined_key_texts(key_text_table(page, table.key, table.instant_keys), table.key))
        # the keys L3 no longer holds, matched on a thread: CPU that grows with the change's keys
        gone = await asyncio.to_thread(_gone_keys, keys, found, table, types)
        if gone is not None:
            # a key L3 no longer holds: a delete marker, its values typed as the column binds them. With no epoch
            # (2026-12-05): the keyed read answers each key's newest LIVE version, so the version that hid it (a gone
            # marker, a run marker, a reset) and its stamp are never read, and a marker given a guessed stamp is worse
            # than none; the file then claims no stamps (TableDelta.stamped), the readers' fallback
            delta.deletes(gone)
        return int(keys.num_rows)


def _named_keys(rows: Any, table: FollowedTable, dropped: Any) -> Any:
    """the record's keys as text key columns, each once in the order first named, less any under a drop: the CPU half
    of :meth:`DeltaRecreator._delta_from_l3`, run on a thread.

    :param rows: the record's rows
    :ptype rows: Any
    :param table: the table
    :ptype table: FollowedTable
    :param dropped: the drops the keys are judged against
    :ptype dropped: Any
    :return: the keys
    :rtype: pyarrow.Table
    """
    keys = _first_written(key_text_table(_record_keys(rows, table.key), table.key, table.instant_keys), table.key)
    # a key under a drop is never read: its rows stay out of every copy (the drop's clear after the rows)
    return _keys_not_under(keys, dropped, table)


def _keys_not_under(keys: Any, prefixes: Sequence[Mapping[str, Any]], table: FollowedTable) -> Any:
    """``keys`` less those under any of ``prefixes``: the one filter of a key under a clear or a drop, for a record's
    keys and a file's alike. Pure Arrow CPU, for a thread.

    :param keys: text key columns
    :ptype keys: pyarrow.Table
    :param prefixes: the clears and drops, as text
    :ptype prefixes: Sequence[Mapping[str, Any]]
    :param table: the table
    :ptype table: FollowedTable
    :return: the keys under none of them
    :rtype: pyarrow.Table
    """
    if not keys.num_rows or not prefixes:
        return keys
    under = _under_texts(
        {column: keys.column(column) for column in table.key}, keys.num_rows, prefixes, table.instant_keys
    )
    return keys.filter(pa.array(~under)) if under.any() else keys


def _gone_keys(keys: Any, found: list[Any], table: FollowedTable, types: Any) -> Any:
    """the keys L3 answered no row for, typed as their columns bind them, or None when L3 held every one: the CPU half
    of :meth:`DeltaRecreator._keys_from_l3`, run on a thread.

    :param keys: the keys asked, text key columns
    :ptype keys: pyarrow.Table
    :param found: the joined key texts of the rows L3 answered, a page each
    :ptype found: list[pyarrow.Array]
    :param table: the table
    :ptype table: FollowedTable
    :param types: each column's Arrow type as the rail answers it
    :ptype types: Any
    :return: the gone keys' columns, or None
    :rtype: pyarrow.Table | None
    """
    held = pa.concat_arrays(found) if found else pa.array([], pa.string())
    gone = keys.filter(pc.invert(pc.is_in(joined_key_texts(keys, table.key), value_set=held)))
    if not gone.num_rows:
        return None
    return pa.table(
        {column: _typed_texts(gone.column(column), table.kind(column), types[column]) for column in table.key}
    )


def _unique_noted(found: list[Any], table: FollowedTable) -> Any:
    """the noted keys' pages as one table, each key once in its canonical text: :func:`_bracket_keys`' CPU half.

    :param found: the pages' key batches, named by the table's key
    :ptype found: list[pyarrow.Table]
    :param table: the table
    :ptype table: FollowedTable
    :return: the keys
    :rtype: pyarrow.Table
    """
    return _first_written(key_text_table(pa.concat_tables(found), table.key, table.instant_keys), table.key)


def _load_request_stamp(record: EpochChange) -> int | None:
    """the load's own newest stamp when ``record`` has a load request's form, else None.

    A load stamps every row it loads with one epoch, its row constant (``SchemaBackedCollection.load_files``:
    ``constants[EPOCH_COLUMN] = next_epoch()``), sends it as the request's stamp (``SqlL3Backend.load_files``,
    ``stamping_write``), and its broker names that as the record's ``s_min``, with no ``s_max`` (the hub's
    ``l3.load_files`` records, success, stop and intent alike). So the record's ``s_min`` is the load's only stamp, and
    its newest. A load request's record: whole table, key prefixes (its reach), no rows, no reason, ``s_min`` named,
    ``s_max`` not. A record naming no ``s_min`` (a direct pool's load notes no stamp) gives None: the file stays
    unstamped. The same form is a released writer's transaction record (:meth:`DeltaRecreator._load_stamps` tells
    them apart).

    :param record: the record
    :ptype record: EpochChange
    :return: the stamp, or None
    :rtype: int | None
    """
    if not record.whole_table or not record.prefixes or record.rows or record.reason is not None:
        return None
    if record.s_max is not None:
        return None
    return record.s_min


def _rebuilt_delta(table: FollowedTable) -> TableDelta:
    """an empty delta for a file rebuilt from L3, stamping (:attr:`TableDelta.stamps`) exactly when the table's own
    writer does: a versioned table (``row_versions``), whose writer draws every write's epoch.

    WHY (2026-12-05, owner's ruling "files rebuilt from L3 are written with their stamps"): a rebuilt file that claimed
    no stamps sent every reader to the file-order fallback, under which a late rebuilt clear removed held rows newer
    than it. Each row read back from a versioned table carries its own epoch; a clear or a delete is given its stamp
    only where the rebuild reads it exactly (its marker row, :meth:`DeltaRecreator._marker_stamps`), and any left
    without one keeps the whole file unstamped (:attr:`TableDelta.stamped`), so no file claims a stamp it guessed. A
    copy that holds no ``epoch`` column gets an unstamped file, as an original's would be.

    Marked made from L3 (:attr:`TableDelta.from_l3`): its rows are L3's at the rebuild, never a finished write's own,
    so a copy applies it by the older rule, once its states are not pending (``delta_files._ORIGIN_METADATA``).

    :param table: the table
    :ptype table: FollowedTable
    :return: the delta
    :rtype: TableDelta
    """
    return TableDelta(
        name=table.name,
        types=rail_arrow_types(table.columns),
        key=tuple(table.key),
        stamps=versioned_table(table.name, l3=True) is not None,
        from_l3=True,
        # L3's rows answer an instant ``...Z``: the file holds the one spelling a write's file does
        instants=rail_instant_columns(table.columns),
    )


def _marker_of(versioned: VersionedTable, prefix: Mapping[str, str]) -> tuple[str, str, str] | None:
    """where a rebuilt clear's marker row is found in L3 (:meth:`DeltaRecreator._marker_stamps`): its marker table,
    its ``scope`` and its ``prefix`` as the marker's write spells them (``threetears.core.ddl.run_markers``); None for a
    clear no marker can name.

    :param versioned: the table's versioned declaration
    :ptype versioned: VersionedTable
    :param prefix: the clear, its key columns' text; the empty prefix a reset's
    :ptype prefix: Mapping[str, str]
    :return: (marker table, scope, prefix text), or None
    :rtype: tuple[str, str, str] | None
    """
    if not prefix:
        return None if versioned.resets is None else (versioned.resets, TABLE_RESET_SCOPE, "")
    columns = versioned.key[: len(prefix)]
    if versioned.markers is None or set(prefix) != set(columns) or len(prefix) <= versioned.scope_at:
        return None
    return (
        versioned.markers,
        prefix[versioned.key[versioned.scope_at]],
        _MARKER_SEPARATOR.join(prefix[column] for column in columns),
    )


async def _bracket_keys(notes: NotedKeysReader, table: FollowedTable, s_min: int, s_max: int) -> Any:
    """every key of ``table`` L3 holds stamped in a commit's bracket ``[s_min, s_max]``, gone markers (and gone stamped
    rows) included, each once in the order read: the restore index's range read, a page at a time
    (:func:`~threetears.core.collections.noted_keys.noted_key_pages` over the epoch-range reader). Never the table.

    **The key it reads by**: a versioned table's ``<table>_scope_epoch`` index ``(scope, epoch, key...)``, one range a
    scope (``scope = $1 AND epoch >= floor AND epoch <= ceiling``), the scopes from the scope epochs table's
    ``last_epoch`` index; a stamped table's ``(epoch_bucket, epoch)`` index, one range a bucket of 16
    (:mod:`~threetears.core.collections.epoch_reads`). Rows touched: those stamped in the bracket (the commit's, and any
    other commit's stamped in the same span), plus one scope epochs row a scope touched since ``s_min``. On PostgreSQL
    each range is a B-tree range scan of that index; on YugabyteDB the scope (or bucket) is the index's hashed lead, so
    each range is one tablet's ordered seek on ``epoch``.

    The reader takes a clock bracket and widens it to whole milliseconds (:func:`~threetears.core.collections
    .epoch_reads.epoch_range`): from the first stamp of ``s_min``'s millisecond to the last of ``s_max``'s, at most
    32,767 stamps either side, so never fewer rows than the commit's.

    :param notes: the epoch-range reader
    :ptype notes: NotedKeysReader
    :param table: the table
    :ptype table: FollowedTable
    :param s_min: the commit's lowest row epoch
    :ptype s_min: int
    :param s_max: the commit's highest row epoch
    :ptype s_max: int
    :return: the keys, text key columns named as the key's, each once; or the reader's word for why it cannot read
        them (``notes_unavailable``: the table carries no row epoch)
    :rtype: pyarrow.Table | str
    :raises ValueError: when the clock bracket would not hold ``[s_min, s_max]`` (never: checked, not assumed)
    """
    start = datetime(1970, 1, 1, tzinfo=UTC)
    since = start + timedelta(milliseconds=epoch_wall_ms(s_min))
    until = start + timedelta(milliseconds=epoch_wall_ms(s_max))
    floor, ceiling = epoch_range((since, until))
    if floor > s_min or ceiling < s_max:
        raise ValueError(f"{table.name}: the bracket [{floor}, {ceiling}] would not hold [{s_min}, {s_max}]")
    found: list[Any] = []
    async with aclosing(noted_key_pages(notes, table.name, (since, until))) as pages:
        async for page in pages:
            if not isinstance(page, NotedKeysPage):
                return page
            if page.keys:
                # the page as its Arrow key batch (a text column a key column), off the loop as the fold's lost-file
                # recovery takes it (DeltaFolds._noted_keys), named by the table's key
                batch = await asyncio.to_thread(page.key_batch)
                found.append(batch.rename_columns(list(table.key)))
    if not found:
        return pa.table({column: pa.array([], pa.string()) for column in table.key})
    # each key once, in its one canonical text (an instant's with ``instant``), as the log path's keys are; on a
    # thread, CPU that grows with the bracket's keys
    return await asyncio.to_thread(_unique_noted, found, table)


def _covered_by_full(root: Path, table: str, file: str) -> bool:
    """whether the current full on the volume covers ``file`` of ``table`` by its name (decision 53); blocking.

    :param root: the delta files' root
    :ptype root: Path
    :param table: the table
    :ptype table: str
    :param file: the delta file, under the root
    :ptype file: str
    :return: whether it is covered
    :rtype: bool
    """
    current = current_full_manifest(root)
    entry = current.tables.get(table) if current is not None else None
    return entry is not None and entry.covers(file)


async def owed_file_confirmed(root: Path, table: str, file: str) -> bool:
    """whether the owed file ``file`` of ``table`` reads confirmed on the volume under ``root``: written by its owner
    and marked so. False when it is missing, unreadable, or not marked confirmed. Opened by its name, never listed. The
    owner's check before it reports a held file written again (module docstring, "Its hold's owner told").

    Its schema's metadata alone is read (:func:`~threetears.core.collections.delta_files.delta_file_reads_confirmed`:
    the trailer's mark and the IPC footer), on a thread here: IO only, so a serving process awaits it with no thread hop
    of its own. Why not the fold's test of the files it hands over (its ``_not_confirmed``, the full keys read): that
    hashes the whole file and decodes and validates every key column, CPU sized to the file (337,000 keys in one commit
    of the 2026-11-23 audit) that the reports pod's serving process would spend each cleanup pass, once a held table.
    The checksum is left to the file's readers, which verify it before any row is used (the function's docstring says
    who, and what they do with a damaged file).

    :param root: the delta files' root
    :ptype root: Path
    :param table: the table whose file it is
    :ptype table: str
    :param file: the file, relative to the root, as the record and the hold name it
    :ptype file: str
    :return: whether it reads confirmed
    :rtype: bool
    """
    try:
        return await asyncio.to_thread(delta_file_reads_confirmed, root / file, table=table)
    except FileNotFoundError, DeltaFileUnreadableError:
        return False  # NOSILENT: answered not confirmed: the owner does not report it, and the hold is offered again


def _flight_ended(flight: asyncio.Task[RecreateOutcome]) -> None:
    """retrieve a recreation's failure and log it, so none goes unretrieved when every copy waiting on it gave up.

    :param flight: the recreation, done
    :ptype flight: asyncio.Task[RecreateOutcome]
    :return: None
    :rtype: None
    """
    if flight.cancelled():
        return
    failure = flight.exception()
    if failure is not None:
        log.warning(
            "a delta file's recreation failed; a copy asking again starts another",
            extra={"extra_data": {"task": flight.get_name(), "error": repr(failure)}},
        )


def _owed_of_entry(table: str, entry: DeltaListEntry) -> EpochChange | None:
    """the record an owed list entry stands for, when the entry alone says what the file holds: a ``cleared`` reset,
    or a ``keys`` change known by its bracket (a reset's among them: its clear is the empty prefix, whatever prefixes it
    named). None for one of listed keys or of a load's or a clear's prefixes, which the list does not keep.

    :param table: the table
    :ptype table: str
    :param entry: the durable list's entry
    :ptype entry: DeltaListEntry
    :return: the record, or None
    :rtype: EpochChange | None
    """
    if entry.file is None:
        return None
    if entry.owed == OWED_CLEARED:
        return EpochChange(
            table=table,
            token=entry.token,
            whole_table=True,
            reason=RESET_REASON,
            delta_file=entry.file,
            delta_file_unconfirmed=True,
            delta_file_owed="cleared",
        )
    if entry.s_min is None or entry.s_max is None or (entry.whole_table and not entry.reset):
        return None
    return EpochChange(
        table=table,
        token=entry.token,
        whole_table=entry.reset,
        keys_unknown=not entry.reset,
        reason=RESET_REASON if entry.reset else None,
        delta_file=entry.file,
        delta_file_unconfirmed=True,
        delta_file_owed="keys",
        delta_file_keys_only=True,
        s_min=entry.s_min,
        s_max=entry.s_max,
    )


def _cleared(table: FollowedTable) -> TableDelta:
    """a change that clears the table and writes nothing: the clear alone, the one empty prefix.

    :param table: the table
    :ptype table: FollowedTable
    :return: the delta
    :rtype: TableDelta
    """
    delta = TableDelta(name=table.name, types=rail_arrow_types(table.columns), key=tuple(table.key))
    delta.clears_table()
    return delta


def _write_cleared(root: Path, table: FollowedTable, write_id: str) -> str:
    """save an owed ``cleared`` file: the clear alone, marked confirmed, under a temporary name of this write's own
    (two writers may race to confirm it). Blocking.

    :param root: the delta files' directory
    :ptype root: Path
    :param table: the table
    :ptype table: FollowedTable
    :param write_id: the file's write id, its owed name's
    :ptype write_id: str
    :return: the file's name under ``root``
    :rtype: str
    """
    delta = _cleared(table)
    return write_table_file(root, delta.name, write_id, delta.table(write_id, confirmed=True), racing=True)


def _record_keys(rows: Sequence[ChangedRow], key: Sequence[str]) -> Any:
    """the keys records name, as text key columns: one row a key, in the order named (a record holds each key's text
    already, ``key_text``'s spelling).

    :param rows: the records' rows
    :ptype rows: Sequence[ChangedRow]
    :param key: the key columns, in key order
    :ptype key: Sequence[str]
    :return: the keys
    :rtype: pyarrow.Table
    """
    return pa.table(
        {column: pa.array([row.ids[index] for row in rows], pa.string()) for index, column in enumerate(key)}
    )


def _keys_lacking(path: Path, table: FollowedTable, rows: Sequence[ChangedRow]) -> int:
    """how many of the keys a commit's records name its file holds no change of, nor clears a prefix of: the file's checksum
    verified and every array validated in full (:func:`~threetears.core.collections.delta_files.read_delta_table`),
    then its keys matched against the record's in Arrow, never a row of the file decoded to Python. Blocking: run it on
    a thread.

    Why: a copy that finds a key its record named missing from the file waits and asks (decision 29); a file that only
    reads whole would be answered ``present`` and the copy would ask for ever. Why Arrow: the old check built every
    key of the file as Python text (``to_pylist``), a per-row loop on the writer's serving process for a large file.

    :param path: the file
    :ptype path: Path
    :param table: the table
    :ptype table: FollowedTable
    :param rows: the keys every record of the commit names (:meth:`DeltaRecreator._run_of`)
    :ptype rows: Sequence[ChangedRow]
    :return: how many keys it lacks; 0 for records that list none
    :rtype: int
    :raises FileNotFoundError: when it is not there
    :raises DeltaFileUnreadableError: when it is there and is not the table's delta file
    """
    delta = read_delta_table(path, table=table.name)
    if not rows:
        return 0
    instants = table.instant_keys
    # every side in key_text's one canonical spelling (an instant's with ``instant``): a file's ``...Z`` and the
    # record's ``...+00:00`` of one instant are one key; matched as given, every such key read as lacking
    held = key_text_table(delta.rows, table.key, instants)
    named = key_text_table(_record_keys(rows, table.key), table.key, instants)
    return keys_lacking(named, held, delta.prefixes, table.key, instants)


@asynccontextmanager
async def serving_recreates(nats: ForwardTransport, key: str, recreator: DeltaRecreator) -> AsyncIterator[None]:
    """answer copies' recreate requests while this context is active: enter it once the write lease is held (beside
    :class:`~threetears.core.collections.delta_fold.DeltaFolds`), and leave it the moment the lease is lost, so only
    the lease holder ever answers. A replica that is not the writer never subscribes, so a request never reaches it.

    :param nats: a connected client, or any :class:`~threetears.nats.forward.ForwardTransport`
    :ptype nats: ForwardTransport
    :param key: the deployment's key, the same on every replica (the write lease's): copies ask under it
    :ptype key: str
    :param recreator: the writer's recreations
    :ptype recreator: DeltaRecreator
    :return: a context serving while active
    :rtype: AsyncIterator[None]
    :raises SubscribeError: when the subscription is refused (the pod's grant lacks the family)
    """
    # sender-posture: trigger-only -- the body only names which epoch's record to read; the file's name and keys are
    # taken from that record in the epoch log, never from the body, so a request can at most recreate a real file
    async with serve_owner(nats, key, recreator.answer, family=DELTA_FILES_FORWARD_FAMILY):
        yield


class DeltaRecreateRequester:
    """the copy's side: asks whichever replica holds the write lease to recreate a delta file
    (:class:`~threetears.core.collections.copy_follower.FileRecreate`).

    :param nats: a connected client, or any :class:`~threetears.nats.capabilities.RawRequester`
    :ptype nats: RawRequester
    :param key: the deployment's key the writer serves under (:func:`serving_recreates`)
    :ptype key: str
    :param timeout: how long to wait for the writer's answer
    :ptype timeout: timedelta
    """

    def __init__(self, nats: RawRequester, key: str, *, timeout: timedelta = _TIMEOUT) -> None:
        self._nats = nats
        self._key = key
        self._timeout = timeout

    async def __call__(self, table: str, file: str, epoch: str) -> str:
        """ask once.

        :param table: the table
        :ptype table: str
        :param file: the file's name, as the epoch's record names it
        :ptype file: str
        :param epoch: the epoch
        :ptype epoch: str
        :return: the writer's :class:`RecreateOutcome`, ``no_writer`` when none answered, ``failed`` when its
            recreation raised or the request did not cross
        :rtype: str
        """
        return await self._asked(_Request(table=table, file=file, epoch=epoch))

    async def named_file(self, table: str, file: str, token: str) -> str:
        """ask once that the writer rebuild one named delta file, for a reader that is not a copy (module docstring,
        "A reader's named ask"): one that takes the changed keys from delta files and found the file missing or
        unreadable. The writer rebuilds it from L3 by key as for a copy, and never starts a recovery of the table for
        it.

        :param table: the table
        :ptype table: str
        :param file: the file's name, as the epoch's record names it
        :ptype file: str
        :param token: the epoch whose record names it
        :ptype token: str
        :return: ``recreated`` (rebuilt: read it again), ``present`` (it reads whole: nothing written), ``covered``
            (deleted once the current full covered it: never rebuilt), ``pending`` or ``superseded`` (a load's intent
            record: ask again, or take the later record naming the file), ``record_not_in_log`` (the log no longer
            holds the epoch's record), ``keys_not_listed`` (its commit lists no keys: its keys were only in the file),
            ``no_writer`` (none answered: ask again) or ``failed`` (refused, its rebuild raised, the request did not
            cross, or a writer older than this ask: ask again)
        :rtype: str
        """
        return await self._asked(_Request(table=table, file=file, epoch=token, named=True))

    async def full(self, table: str) -> str:
        """ask once for ``table``'s full, which the volume's current full lacks (module docstring, "No full at all").

        :param table: the table
        :ptype table: str
        :return: ``present``, ``recovering`` (``recovering: <the rebuild's step>`` when the writer says it, as
            ``rebuilding from L3: n of m tables read``), ``no_writer`` when none answered, ``failed`` when the writer refused or
            the request did not cross
        :rtype: str
        """
        return await self._asked(_Request(table=table, file="", epoch="", full=True))

    async def full_of_states(self, table: str, states: frozenset[str], at: str) -> str:
        """ask once that the writer fold some states of ``table`` now and mark their parts current (module docstring,
        "Some states now"); a writer older than 0.96.1 answers as for the table's full.

        :param table: the table
        :ptype table: str
        :param states: the states, as scopes
        :ptype states: frozenset[str]
        :param at: the generation the copy needs their parts current to
        :ptype at: str
        :return: ``recovering``, ``present``, ``no_writer`` or ``failed``
        :rtype: str
        """
        return await self._asked(
            _Request(table=table, file="", epoch="", full=True, states=tuple(sorted(states)), at=at)
        )

    async def ranged_part(self, table: str, scope: str) -> str:
        """ask once that the writer cut one state's part by run (module docstring, "One state's part cut by run").

        :param table: the table
        :ptype table: str
        :param scope: the state, as a scope
        :ptype scope: str
        :return: ``ranged``, ``ranging``, ``unranged``, ``no_writer`` or ``failed``; ``present`` (or any other word a
            full's ask is answered with) from a writer older than this ask
        :rtype: str
        """
        return await self._asked(_Request(table=table, file="", epoch="", full=True, ranged=scope))

    async def _asked(self, request: _Request) -> str:
        """send one request and read the writer's answer.

        :param request: the request
        :ptype request: _Request
        :return: the writer's :class:`RecreateOutcome`, ``no_writer`` or ``failed``
        :rtype: str
        """
        table, file, epoch = request.table, request.file, request.epoch
        payload = request.encode()
        try:
            reply = await forward(
                self._nats, self._key, payload, timeout=self._timeout, family=DELTA_FILES_FORWARD_FAMILY
            )
        except NoOwnerError:
            return RecreateOutcome.NO_WRITER.value  # NOSILENT: the copy counts and logs the answer, and asks again
        except (ForwardedHandlerError, RequestError) as exc:
            log.warning(
                "the writer could not recreate a delta file a copy asked for; it asks again",
                extra={"extra_data": {"table": table, "file": file, "epoch": epoch, "error": str(exc)}},
            )
            return RecreateOutcome.FAILED.value
        try:
            word, _, progress = reply.decode().partition(_PROGRESS_SEPARATOR)
            outcome = RecreateOutcome(word).value
            if outcome == RecreateOutcome.UNRECOGNISED:
                # the reader's own word, never a writer's: read as any word this version does not know
                raise ValueError(f"{word!r} is no writer's answer")
            return outcome if not progress else f"{outcome}{ANSWER_SEPARATOR}{progress}"
        except (UnicodeDecodeError, ValueError) as exc:
            log.warning(
                "the writer answered a recreate request with no outcome this copy knows; it asks again",
                extra={"extra_data": {"table": table, "file": file, "reply": repr(reply[:64]), "error": str(exc)}},
            )
            return RecreateOutcome.FAILED.value
