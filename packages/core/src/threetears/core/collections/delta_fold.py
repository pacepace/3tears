"""the writer's fold: each state's new part of a full, from its old part and the delta files since.

**Why.** A table that opts in to delta files (:attr:`~threetears.core.collections.schema_backed.TableSchema.delta_files`)
saves every commit's rows as a file a pod copy applies (:mod:`~threetears.core.collections.delta_files`), and a copy
starts from the full on the same volume (:mod:`~threetears.core.collections.volume_fulls`). Nothing expires on a timer,
so without a fold a restarted copy would apply every delta since the full was first written, and the volume would hold
every one. The writing load folds them: a change is kept until a newer full covers it (``docs/design-pod-delta-files.md``,
decisions 2, 8, 9, 10, 13, 15, 16, 19 and "How it works", the writer's step 3).

**When a state folds** (decision 10). :meth:`DeltaFolds.committed` is told each commit's delta files after the commit.
A delta file holds every state its commit wrote (decision 6), so each file's bytes are shared among its states by their
rows. Once a state's bytes since its last fold reach half its part's size on the volume, the state folds; a state with
no part yet folds at its first delta.

**A share folds only once its write committed the state** (a fold made ``commit_gated``; the owner's ruling of
2026-12-13, design A of ``design-dead-write-rows-stay-out``: "a row counts for a state only once that state has
committed at the row's own write, and every reader obeys it"). A writer tells :meth:`DeltaFolds.committed` each data
transaction's file as it lands, while its write is still open, so the file may hold rows of a write that never commits
its state: one that dies part way, a write begun withheld whose state stays withheld, or a commit that withholds a
failed state (``ScopeEpochs``' "A commit may withhold scopes"). A state's share of a file written by version ``v``
(the version in its name, :func:`~threetears.core.collections.delta_files.delta_file_version`) folds only once the
state's committed epoch is at least ``v``; the state's later shares wait behind it, in commit order, since a part
folds its shares in order. A share waiting is unfolded, so every full lists its file ``open`` and never claims it
(decision 53). The epochs come from the writer: :meth:`DeltaFolds.settled` after each commit (the scopes it moved and
its commit epoch; an abandon tells nothing, so a dead write's shares wait), and, at :meth:`DeltaFolds.start`, its record
of the scopes held pending, read by key (``ScopeEpochs.held``): every scope no write holds was committed by every write
below the start's version, and a held scope's bound is the newest write that finished it
(:func:`~threetears.core.collections.complete_copy.committed_bounds`). A file of the older, unversioned name, and a
table with no scope, fold as before. Each table the fold publishes says whether every part was built so
(:attr:`~threetears.core.collections.volume_fulls.FullTable.commit_gated`): a table's parts an ungated writer built count
once the start's read found none of its scopes held, or once each held one was settled since; a table rebuilt or
recovered from L3 under the rule (below) counts once no write still open when it read holds one of its scopes.
WHY (reports' dev, 2026-12-13): an LSF update died part way, its state stayed withheld, and the fold had already folded
its part-way rows into the state's part; a copy started from the volume served them, labelled with the state's last
committed epoch. Rests on one lane writing a scope at a time (reports moved each family of scopes to one lane, the
owner's ruling of 2026-12-11): another lane's commit of the same scope while a write runs would move its epoch past
the running write's version.

**The reads from L3 obey the rule too** (the same ruling: "every reader obeys it"). L3 holds a dead write's rows as
each key's newest version, so a rebuild or a recovery that read each key's newest version put them back into a part.
A commit-gated fold reads, of a scoped table holding the write version column (``version_column``, reports'
``source_version``), each key's newest version that counts: written by no versioned write, or by a version at most its
scope's committed bound (the bounds the fold judges shares by), or by a write still open when the read began (its rows
are applied again over the read, as any commit landing during a read is; its scopes stay unvouched until a commit
told moves them). The rule is one predicate (:class:`~threetears.interfaces.keyed.keys.CountCut`), judged inside each
key's ``DISTINCT ON`` and on each run marker, riding the reads' own keys (:func:`~threetears.interfaces.keyed.keys.
counting`): a recovery of five changed keys still reads those five keys' versions, never a state's part. A key only a
dead write wrote reads as absent, so the recovery writes it a delete marker; a dead write's share is covered by the
rows read under the rule, so it is dropped as the rebuild or recovery covers any told before its generation, never
folded later.

**A gated start re-reads the parts it cannot trust** (owner's ruling, 2026-12-13: "a file that cannot be trusted is
reloaded from its source by key, or the failure is loud"). A gated writer that starts on a full an ungated writer
published (no ``commit_gated``) while scopes are withheld cannot count those scopes' parts: the ungated fold may have
folded a dead write's part-way rows into them. Waiting for a commit to move them is a standoff when the only write that
would is waiting for a copy, and a copy refuses that full (reports' dev, 2026-12-13,
``diagnosis-new-writer-copy-standoff``). So the start owes each such table (not flagged, holding the version column)
the recovery by key with those withheld states alone (why ``unvouched``, :meth:`DeltaFolds._owe_rereads`): each
state's every row read from L3 by state under the count cut (the "by its states, read from L3 by state" read a lost
file's states use, :func:`_state_rows`) and its part replaced whole, one state a pass so one state's rows are held at a
time. A state not withheld is neither read nor rewritten; a table flagged is not read at all, so once every table is
flagged a start reads nothing more. It needs no copy and no record of the epoch log: the state is the key.
Why the result holds no dead write's row, and is what a gated writer would have written:

- *Dead rows.* A withheld state's bound is the newest write that finished it (``committed_bounds``: its lane's last
  commit of it, and below the withholding write's version), and every write that died before the start is below the
  start's version, so under the cut its rows are neither at most the bound nor at least ``open_from``: each key reads
  its newest version that counts, a key only a dead write wrote reads as absent, and a dead write's run marker hides
  nothing (:class:`~threetears.interfaces.keyed.keys.CountCut`). That holds for a late landing of a dead write's load too.
- *Writes open during the read.* The cut counts rows of a write at or past ``open_from`` (this writer's, begun since the
  start), which may still die. A state is counted only when, after its table's last re-read, the writer's record read
  again by key still holds it withheld by exactly the rows the start found (:meth:`DeltaFolds._unmoved`): a write
  touches a state in the transaction that writes its rows, so no such row was read. Otherwise it stays unvouched, as
  ``_cut_vouched`` leaves an open write's scope, until a commit told moves it or the next start reads it again.
- *A gated writer's part.* A gated fold folds a state's share of a write ``v`` only when ``v`` is at most the state's
  bound, in commit order over the part; L3 merged the same writes in the same order, so each key's newest version that
  counts under the same bound is that part's row, and a reset or run marker counts by the same rule. Rows with no write
  version count, as the cut counts them (an older writer's; reports stamps every LSF row with its write).

A withheld state no write ever finished (no bound) or a table without the version column is never re-read: it stays
unvouched, so a copy refuses the table, loudly.

**A clear no write version names** (owner's rulings of 2026-12-13: a row counts for a state only once that state
committed at the row's write; untrusted content is reloaded by key or the failure is loud; missing is as bad as wrong).
A writer before the run markers' expand step wrote its run markers and table resets with no write version, and the cut
counts such a marker for every state. A marker's ``epoch`` is its writing process's row stamp, not its write's version,
and nothing keyed maps one to the other, so a dead write's unstamped clear cannot be judged as a stamped one is: read
under the cut, it hides the committed rows of the runs it cleared, and the state's part would be published short or
empty as counted (reports' dev, 2026-12-13: a dead forecast update of the older build had cleared its runs). So before
a withheld state's part is read under the cut (the gated start's re-read, a recovery carrying it) or counted after a
rebuild read it, the state is judged by :meth:`~threetears.interfaces.keyed.keys.CountCut.doubts`: doubted when its
newest unstamped marker (its run markers' and the table's resets') is newer than every row of it a committed write
stamped, or when its epoch moved past its bound and any such marker applies. A doubted state is never re-read: its part
is left exactly as it was, it stays unvouched, the table stays unflagged, a copy refuses it, and the writer logs the
states with the way out (the loader's rescue rewrites them and its commit moves them, or an operator resets the
table), counted as ``outcome="unstamped_clear"``. An operator's reset (stamped
:data:`~threetears.interfaces.keyed.keys.OPERATOR_RESET_VERSION`: a ``TRUNCATE``, a table the hub created or recreated)
is never such a clear, and no unstamped clear older than the table's newest one is judged: the reset counts for every
state, so the rows such a clear hid are hidden by the reset anyway. A rebuild's doubted states stay unvouched the same way. Every other withheld state is
re-read and counted as before. Cost: a keyed read of the state's own markers, and, only where an unstamped one is found,
the state's versions as stored from its stamp up, a page at a time, stopping at the first a committed write stamped. Cost (``test_delta_fold_gated_start_rereads.py``): the rows of the
withheld states alone, never another state's; one recovery pass a withheld state, each a listing of the table's delta
folder (names only) and one manifest; one read of the record's pending rows a table.

**How a state folds** (decisions 9 and 19). The old part's rows, then each delta's rows of the state in commit order,
merged as L3 merged them (:func:`~threetears.core.testing.delta_files.apply_delta_row`: a column the write left out
keeps its value, ``date_created`` keeps the held row's, a delete marker deletes), the newest per key. A delta that
clears key prefixes (a load that replaced them, a key-prefix delete; decision 23) first takes every row of the state
under each out, then its own rows apply: a state a prefix names by its scope column shares the file, and every state
of the table does for a prefix that names none. A history table
(AP snapshots, LSF runs) has a key unique to each run or upload, so the same rule appends its rows. Then the table's
keep rule (decision 13, :class:`~threetears.core.collections.delta_keep.DeltaKeepRule`), the one its copy keeps by: a
table that declares none keeps every row.

**A delta as the part** (decision 16). When the last delta holds only the state and, after the keep rule, the folded
rows are exactly its own (a race's newest run replacing the last), the manifest names that delta file as the part and
no row is copied. Files never change once written, and :func:`~threetears.core.collections.volume_fulls.
deletable_full_files` never lists a delta a manifest in use names; the fold keeps such a delta in its list until none
does, then deletes it (when it deletes at all: ``retention``, below).

**Published by term** (decision 15). The new parts, then a manifest naming them and every part kept, at the writer's
term, through :func:`~threetears.core.collections.volume_fulls.publish_full_manifest`. The term is the version of the
writer's own write (:meth:`~threetears.core.collections.scope_epochs.ScopeEpochs.begin`): the fencing version taken
under the write lease, durable in L3 and only ever higher for a later writer, never the NATS KV's revision, which a
memory-only bucket resets. A writing load takes its lease and then begins, so it is the first ``begin`` after the
lease; a writer that lost its lease publishes an older term than the next writer's, which no reader takes, or is
refused (:class:`~threetears.core.collections.volume_fulls.StaleTermError`) and changes nothing.

**Each full says exactly which delta files it covers** (decision 53). A delta file's name carries its write's version
(:func:`~threetears.core.collections.delta_files.versioned_write_id`: the version ``ScopeEpochs.begin`` gave the write,
which every data write of it holds before it saves its file). Each publish records per table
(:attr:`~threetears.core.collections.volume_fulls.FullTable.folded_below` and ``open``): every file below version V
whose commit landed is folded, but the files it lists open. V is the writer's term, or the oldest write it has a commit
in flight of when lower (:meth:`DeltaFolds.committed`'s ``in_flight_from``, required): every commit of an older write
has ended, told to the fold (held unfolded, so listed open, until folded) or never landed. Open: the files queued, in
the round, in shares not folded yet, a failed load request's file waiting to be confirmed, and this process's saves
whose commit has not ended. Versions, never times: no clock is compared. A file of the older, unversioned name is
never covered (read as before; decision 53's expand step).

**Kept or deleted after the publish: the fold's ``retention``** (:data:`~threetears.core.collections.delta_files.
DeltaRetention`, required, no default; ``docs/design-pod-delta-files.md`` decision 51). Always deleted: the fulls' own old
files, every part and manifest no current or previous manifest names (a reader holds one of those two; a part is
written only for the next manifest of the one writer of the term) and a temporary file a write that died left, and the
rebuild's and recovery's work files beside the fulls. With ``"keep"`` (the reports pod's) nothing else: no delta file
is deleted by the fold, its rebuild or its recovery, so a copy that lags its writer always finds the file its next
epoch names, and the files stay as history. One exception (Pace's ruling, 2026-12-03): the file of a failed load
whose record says nothing of it landed is deleted under ``"keep"`` too, by decision 54's rule as delete mode deletes
(:meth:`DeltaFolds._doom`'s ``landed_nothing``). With ``"delete"``, also each delta the new full covers (every state it
held is folded past it) and every orphan delta file this process saved for a commit that did not land (:data:`~threetears.core.collections.delta_files.OWN_DELTA_SAVES`,
:func:`~threetears.core.collections.delta_files.sweep_orphan_delta_files`), opened by its name: no directory is listed
and no file's time compared with the writer's clock, so a file of work in flight, this writer's or another's, is never
taken. A file of a process that died before its commit is left (a rebuild or a recovery of its table drops it). Kept,
an orphan's temporary file alone is swept.

**Never on the commit path.** :meth:`DeltaFolds.committed` only notes the files and starts a round in the background,
off the commit; each round runs in a worker process (:class:`~threetears.core.process_workers.ProcessWorkers`), since
reading, merging and writing parts is CPU, and hands back only names, versions and counts. A round that fails is
logged and counted (``delta_fold_rounds_total{outcome="failed"}``) and its files are kept for the same round, tried
again after a doubling wait that commits told meanwhile join, never end; the write it followed has committed already
and never fails for it. A failed rebuild or recovery waits a doubling wait of its own, never tried again at a commit's
poke; the two waits are apart: rounds run during a failed rebuild's or recovery's wait, leaving out the tables owed
one, and a rebuild or recovery runs during a failed round's wait.

**The rebuild from L3** (decisions 12, 14 and 15). A table the current full does not hold is never folded: a full made
from deltas alone would lack every row written before them. The writer rebuilds it instead, once: :meth:`DeltaFolds.
start`, called at the writer's start under its write lease, finds each folded table the current full lacks (no full
at all: a lost volume, or a new environment; or a full without the table: one newly opted in) and reads it from L3
whole, the one whole read a writer makes, declared a cold start; :meth:`DeltaFolds.start_fresh` marks a table reset or
recreated by a migration (its files no longer valid) for the same, read declared as its situation. The table's
generation is read first, then its rows: a commit landing during the read is in the rows and its delta is applied
again over them by every copy, which ends where L3 does (decision 19's merge, applied in order, leaves a row as its
last write left it). Every table's generation is read before any table's rows, and the tables are read several at
once (:class:`RebuildConcurrency`: up to 4 tables, 6 reads in all), a table past one page split by its key's lead (its
states) into ranges of it (an ordered lead) or sets of its values (YugabyteDB's hashed lead), each read writing its own
file. The rows are written beside the full as they are read (I/O, the serving process's), then a
worker process splits them by state, applies the keep rule, writes the parts and publishes the manifest at the
writer's term, before any fold of the table: :meth:`DeltaFolds.committed`'s rounds run a rebuild owed first, and a
table owed one is not folded meanwhile. Then its old parts go once the previous manifest no longer names them, and,
deleting, every delta of the table that neither manifest in use names and its full covers by name (decision 53; an unversioned file is never dropped
here). A table with no generation yet (never written) is rebuilt before the round
its first commit starts. A writer whose term is no longer the highest reads nothing and publishes nothing; one whose
lease is taken during its read is refused at the publish, deletes only its own new files, and changes nothing a
reader sees. A copy never reads L3 whole: it waits for the manifest (:class:`~threetears.core.collections.
volume_fulls.VolumeFulls`).

**No full, and no write begun** (Pace's ruling of 2026-11-24: the mechanism that recovers bad files also detects no
files). A writer whose load has nothing new to write never begins, so a fold started only at a write's begin never
rebuilt a full the volume lacks, and every copy waited for it for ever (a pod started on an empty volume while L3 held
the data: local burst replay, 2026-11-24). Now :meth:`DeltaFolds.lacking` names the tables the current full lacks (one
manifest read: a volume holding its fulls costs nothing more), and :meth:`DeltaFolds.full_owed` answers a copy's ask
for a table's full (``delta_recreate``): a fold already started looks again before its next round, and its rebuild
(the same cold start, the one whole read) publishes the full with no commit told. A fold not started yet is started by
its writer at the term its lease holds (the consumer's: the reports pod's store starts it when it takes the lease and
the full lacks a table), never per load.

**A restarted writer re-learns its unfolded deltas** (decisions 22 and 24). The fold's memory of each state's deltas
since its last fold dies with its process. :meth:`DeltaFolds.start` learns it again from the NATS epoch log, never
from a listing of the volume and never from L3: the current full says which version each part is current to, and
every commit since has a record in the log naming its delta file. Each table's records after its oldest part's version
are walked (``changes_after``), each file named is noted as a commit is, and a round drops each state's share a part
is already current to (folded before the restart); a file left with no share is deleted with the round's covered
files when the fold deletes. So folding resumes where it stopped, at the same half-size point.

**A lost log is recovered with one recovery delta, never a whole read** (decision 28). A table whose generation is of
a new incarnation (its store replaced: the memory-only log lost), or whose walk misses a record, has parts current to
versions no record orders, so the writer cannot tell the order of the delta files left on the volume nor whether each
one's commit landed. The full is still right up to its version, so it is kept: the writer lists the table's own delta
folder (here, and only here, the volume is listed; names only), skips every file the kept full covers by its name
(decision 53: below its claim and not open, so never opened: the kept history costs no read and a damaged old file
never fails the recovery), gathers every key the files left name and every key prefix they clear, and reads those keys' current rows from L3 by key (:func:`~threetears.core.keyed.read_keyed_arrow`), and
each prefix's rows by a key-led read of the prefix: a read the size of the changes, never of the table. A key L3 no
longer holds becomes a delete marker (carrying its state, decision 27); a file whose commit never landed simply reads
back as L3 has it. The rows are written as one recovery delta file (the prefixes cleared first, then the rows, every
column set, then the markers), folded in a worker process into every state it reaches, the other parts kept as they
are, every part current to the generation read before the keys; published at the writer's term, and the leftover
files deleted when the fold deletes (kept, the listing holds every file the table ever saved: decision 51). Logged at WARNING and counted (``delta_fold_recoveries_total``). The same for a round that finds a
commit of another incarnation than the table's full. A whole read stays only for no full at all (decision 14).

**A write naming no file holds the full where it is** (owner, 2026-12-14). The recovery above vouches for a span from
the delta files alone, so a record of the span naming no file that no restore wrote (a hub load stopped past its
prefix bound writes one keys unknown) would be passed with its rows never read, and copies that refused the record would
load the old values. The writer's start (:meth:`DeltaFolds._relearn`) and a running writer's list walk
(:meth:`DeltaFolds._advance_list`) hold such a table instead: counted (``delta_fold_unread_writes_held_total``), said
at ERROR once a holding, nothing folded, moved or recovered past the record, zero L3 reads. Late until the record is
gone (a reset of the table past it), never wrong. A log restore's own record and quiet-time cleanup's own delete are
none (:func:`_unread_writes`).

**A quiet table's full moves with the log** (Pace, 2026-11-28). A full's versions are where a copy loading it walks
the epoch log from, and the log keeps 24 h: a table nothing writes kept the version it was published at, so a copy
started a day later was judged ``aged_out`` and waited for a recovered full for ever. The writer's quiet pass
(:meth:`DeltaFolds._advance_quiet`) reads the log's state, then each folded table's newest epoch (NATS, by key), and
moves to the log's head every table the log holds no epoch of after its oldest version and that has no change open here
(a file queued, in a share not folded, waiting to be confirmed, or saved by a write not yet committed, of any lane): the
manifest alone, published again at the writer's term, every part file as it was. A write not yet in the log lands past
that head and is walked as usual. A table whose floor the log already aged past is recovered by key instead (decision
28), published at a position the log vouches for. The pass runs once each burst of rounds ends (after the writer's start
and after each fold round) and every quiet pass interval (``epoch_change.quiet_pass_interval``, the follower's: a
quarter of the log's retention), so a writer whose loads write nothing keeps its fulls inside the retention too. Never
L3; a manifest only when a version moves.

**A lost file of a commit too big to list is recovered from the notes, else by its states** (decision 31, with 21, 28
and 29). Such a commit's record lists no rows, so its keys were only in the file the copies could not read
(:meth:`DeltaFolds.recover_table`). Its recovery adds, beside the leftover files' keys: (a) the keys the change notes
name in the record's bracket (``noted_between``), read a page at a time while the ring still covers it (the notes
reader, keyed), and then only those keys' rows from L3 by key; else (b) every row of the states the record names
(``EpochChange.scopes``), read from L3 a keyset page at a time led by the state, which replace those states' parts
whole (a key L3 no longer holds simply is not there). The record's states are trusted only when it marks them complete
(:func:`~threetears.core.collections.epoch_change.complete_scopes`, decision 54 (c)): before the mark a record named
the states its writer touched, which nothing tied to the rows written, so one naming a strict subset left the full
with the old rows of a state it missed. A record of a scoped table without the mark is recovered by every state
instead: those the full holds and those L3 holds, read and replaced the same way (``every_state``). Counted
(``delta_fold_lost_file_recoveries_total``, why ``notes``, ``states``, ``every_state``, or ``unnamed`` when the record
names neither) and logged at WARNING. Never a copy: only the writer reads L3.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections import Counter
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Collection, Iterator, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass, replace
from functools import partial
from importlib import import_module
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal, NamedTuple, Protocol

from threetears.observe import contain, get_logger
from threetears.observe.metrics import counter, gauge, histogram

from threetears.core.collections.delta_files import (
    _DELETED_COLUMN,
    _DELTA_FORMAT,
    _FORMAT_METADATA,
    _PREFIXES_METADATA,
    _WRITTEN_COLUMN,
    _WRITTEN_METADATA,
    _applied_rows,
    _copy_only_positions,
    _decoding,
    _key_texts,
    _text_column,
    _under_prefix_table,
    _under_texts,
    read_volume_file,
    DeltaFileUnreadableError,
    DeltaTable,
    DELTA_RETENTIONS,
    OWN_DELTA_SAVES,
    DeltaRetention,
    build_file_table,
    delta_file_version,
    file_prefix_epochs,
    file_prefixes,
    versioned_write_id,
    fold_delta_tables,
    joined_key_texts,
    key_text_table,
    read_delta_file_keys,
    checked_volume_body,
    is_keys_only,
    refuse_keys_only,
    sweep_orphan_delta_files,
    write_table_file,
)
from threetears.core.collections.complete_copy import DEFAULT_PAGE_SIZE, Unsettled, committed_bounds
from threetears.core.collections.delta_copy_beats import CopyPositionsReader
from threetears.core.collections.copy_follower import typed_text
from threetears.core.collections.retry_waits import RETRY_WAITS
from threetears.core.collections.run_markers import newest_unstamped_clear
from threetears.core.collections.volume_lookup import directory_on_volume, file_on_volume, files_on_volume
from threetears.core.collections.copy_parts import PartRule
from threetears.core.collections.shared_copy import AppliedTables, ColumnHooks, computed_reach
from threetears.core.ddl.row_epoch import EPOCH_COLUMN, GONE_COLUMN
from threetears.core.collections.delta_keep import (
    DeltaKeepRule,
    KeepNewestUnits,
    Removed,
    has_per_change_form,
    has_records,
)
from threetears.core.collections.keep_units import check_rule, held_units_of, units_let_go
from threetears.core.collections.delta_list import (
    DeltaListMismatchError,
    DeltaListPast,
    _reach_job,
    _record_reach_job,
    _trusted_reach,
    append_delta_list_job,
    begin_delta_list_job,
    delta_list_entries,
    delta_list_gap,
    delta_list_head_job,
    delta_list_past,
    thin_delta_list_job,
)
from threetears.core.collections.keep_record import (
    EVERY_STATE_COVER,
    KeepRecord,
    KeptRecordMissingError,
    read_cover,
    read_decisions,
)
from threetears.core.collections.epoch_change import (
    EVERY_STATE,
    OWED_CLEARED,
    RECORD_DROPPED,
    RESET_REASON,
    EpochChange,
    EpochChangeReader,
    EpochLogNewest,
    EpochLogNewestData,
    EpochWalk,
    complete_scopes,
    quiet_pass_interval,
)
from threetears.core.frozen_state import EMPTY, frozen, with_entries, with_entry, without_entry
from threetears.core.collections.noted_keys import NotedKeysPage, NotedKeysReader, noted_key_pages
from threetears.core.collections.generation import GenerationSource, split_generation_token, vouched_generation
from threetears.core.collections.scope_epochs import EpochSnapshot, _held_scope
from threetears.core.collections.schema_backed import (
    DATETIMETZ_TYPE,
    TableSchema,
    rail_arrow_types,
    rail_instant_columns,
    sql_cast,
)
from threetears.core.declared import whole_read
from threetears.core.exceptions import FilelessResetError, GenerationUnavailableError
from threetears.core.keyed import KeyBatch, read_keyed_arrow
from threetears.core.keyed.prefix_pages import read_prefix_pages_arrow
from threetears.core.keyset import keyset_arrow_pages, keyset_scope_pages, keyset_scope_values
from threetears.core.backends.dialect import known_on_yugabyte
from threetears.core.backends.protocol import ArrowL3Reader
from threetears.core.sql_fragments import quote_identifier
from threetears.interfaces.keyed.keys import (
    CountCut,
    counting,
    versioned_table,
)
from threetears.interfaces.keyed.rows import DeclaredScope
from threetears.core.collections.volume_fulls import (
    PIECES_2_LAYOUT,
    FullManifest,
    FullPart,
    FullPiece,
    FullTable,
    StaleTermError,
    acurrent_full_manifest,
    claim_holding,
    claimed_holding,
    current_full_manifest,
    deletable_full_files,
    other_columns_parts,
    pieces_of,
    publish_full_manifest,
    rows_fingerprint,
    write_full_part,
    write_state_pieces,
)
from threetears.core.collections import full_pieces
from threetears.core.collections.full_newest import PIECES_SCHEMA, renew_newest
from threetears.core.process_workers import ProcessWorkers

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as pa_ipc

from threetears.core.arrow_keys import (
    PREFIX_WIDTH,
    distinct_rows,
    instant_seconds,
    instants_respelled,
    key_codes,
    prefix_widths,
    rows_not_named,
)


if TYPE_CHECKING:
    from threetears.nats.change_log import ChangeLogState

__all__ = ["DeltaFolds", "FoldedTable", "RebuildConcurrency"]

log = get_logger(__name__)


class _OwedConfirmer(Protocol):
    """what writes an owed delta file (``EpochChange.delta_file_owed``) from its record, as its table's owner:
    :meth:`~threetears.core.collections.delta_recreate.DeltaRecreator.confirm_owed`."""

    async def confirm_owed(self, table: str, record: EpochChange) -> str:
        """write the file the record names owed, marked confirmed; idempotent.

        :param table: the table
        :ptype table: str
        :param record: the record naming it
        :ptype record: EpochChange
        :return: the answer (``recreated``, ``present``, ``pending``, ``no_bracket``)
        :rtype: str
        """
        ...


#: what asks the hub to remove a table's records its durable list holds from the epoch change log (the pod wires
#: ``threetears.nats.listed_record_requests.ask_remove_listed_records`` with its identity): called with the table, the
#: log's incarnation and the sequence the list holds every record of the table through. Raises when the ask did not
#: complete; the fold asks again on its next list round
_ListedRecordsRemover = Callable[[str, str, int], Awaitable[None]]

#: the fold's asks that the hub remove listed records from the change log, by outcome: ``asked`` (the hub answered),
#: ``failed`` (no answer or a refusal: asked again next round)
_LISTED_REMOVALS = counter(
    "delta_list_removal_asks_total",
    description="the writer's asks that the hub remove change-log records its durable delta lists hold, by outcome",
    label_names=("outcome",),
)


#: a round's outcome: ``folded`` (a full published), ``nothing_due`` (no state reached half its part), ``no_full`` (no
#: full on the volume holds the table yet: the writer's rebuild publishes one), ``stale`` (a later writer's term is
#: current: this writer's lease was taken), ``failed`` (an error; the round's files are kept for the next), and
#: ``no_generation`` (a commit's file came with no generation to version it by: it is not folded)
_ROUNDS = counter(
    "delta_fold_rounds_total",
    description="writer fold rounds over tables that opt in to delta files, by outcome; failed rounds keep their files "
    "and are tried again after a doubling wait, however many commits come meanwhile",
    label_names=("outcome",),
)

#: states folded, by table and how: ``written`` (a new part file) or ``reused`` (a delta file named as the part)
_STATES = counter(
    "delta_fold_states_total",
    description="states folded into a new part of a full, by table and how (written: a new part file; reused: the "
    "delta file named as the part, no row copied; ranged: a part rewritten cut by run at a copy's ask, its rows as they "
    "were)",
    label_names=("table", "how"),
)

#: copies' asks that the writer cut one state's part by run (:meth:`DeltaFolds.range_part`, decision 57), by table and
#: outcome: ``rewrite`` (a round rewrote it, counted as the round ends), ``shared`` (it joined a rewrite set or running,
#: or found the part already cut: N copies cost one rewrite), ``unranged`` (this writer cannot cut it; the copy loads
#: it whole), ``skipped`` (the round that took it did not rewrite it: its table owed a rebuild, or no such table or
#: part, or a round that published nothing; said at INFO with why)
_RANGE_ASKS = counter(
    "delta_part_range_requests_total",
    description="copies' asks that the writer cut one state's part of a full by run, by table and outcome (rewrite, "
    "shared, unranged, skipped); one rewrite however many copies ask",
    label_names=("table", "outcome"),
)

#: rebuilds of a table's full from L3, by table, why (``cold_start``: no full holds it; ``reset``; ``schema_change``)
#: and outcome: ``rebuilt`` (published), ``stale`` (a later writer's term is current: nothing read or published),
#: ``no_generation`` (the table has none yet: rebuilt before its first commit's round), ``failed`` (retried after
#: the recheck's own doubling wait), ``refused`` (a table read by its kept-rows record found a state with rows whose
#: record cannot be trusted, :class:`~threetears.core.collections.keep_record.KeptRecordMissingError`: never read
#: whole instead; retried after the same wait, so it goes on by itself once the fill has run)
_REBUILDS = counter(
    "delta_fold_rebuilds_total",
    description="writer rebuilds of a table's full from L3 (its one whole read), by table, why and outcome",
    label_names=("table", "why", "outcome"),
)

#: lookups a rebuild made after its publish that the volume failed (rebuild_round)
_REBUILD_VOLUME_ERRORS = counter(
    "delta_fold_rebuild_volume_errors_total",
    description="lookups after a rebuild's publish (the old delta files it covers, its parts' sizes) the volume "
    "failed: the rebuild stands, no old delta file is handed back that round, and a later rebuild lists them again",
)

#: covered delta files deleted once every copy was past them (decision 54), by table
_DELETED = counter(
    "delta_fold_deltas_deleted_total",
    description="covered delta files the fold deleted (retention delete; under keep only failed loads' files whose "
    "records say nothing landed), by table: each covered by the current and the previous full, and every live copy "
    "past it, its beats read right before",
    label_names=("table",),
)

#: covered delta files kept at a delete's look, by table and why: ``behind`` (a copy lags it: that file kept),
#: ``starting``, ``unreadable``, ``read_failed``, ``missing_table``, ``other_incarnation``, ``volume_error`` (every file
#: kept that round)
_FULL_DELETES_KEPT = counter(
    "delta_fold_full_deletes_kept_total",
    description="rounds that deleted no file of the fulls because the copies' beats (their pins on fulls being read) "
    "could not be read: when in doubt, keep; the next round reads again",
)
_DELETES_KEPT = counter(
    "delta_fold_deltas_kept_total",
    description="covered delta files the fold kept at a delete's look, by table and why: behind keeps the file; "
    "starting, unreadable, read_failed, missing_table, other_incarnation, volume_error keep every file that round",
    label_names=("table", "why"),
)

#: files of failed loads whose records say nothing of them landed, deleted once every copy was past the record
#: (decision 54's rule), by table and the fold's retention: under ``"keep"`` the only delta files it deletes
_LANDED_NOTHING_DELETED = counter(
    "delta_fold_landed_nothing_deleted_total",
    description="files of failed loads whose records say nothing of them landed, deleted by the fold once both fulls "
    "covered them and every live copy was past the record, by table and retention (under keep, the only delta files "
    "deleted)",
    label_names=("table", "retention"),
)

#: delta files a restarted writer re-learned from the epoch log (:meth:`DeltaFolds.start`), by table
_RELEARNED = counter(
    "delta_fold_relearned_files_total",
    description="delta files a restarted writer re-learned from the NATS epoch log at its start, to fold, by table",
    label_names=("table",),
)

#: whole-table reset records naming no file met by a writer, at its start or by a running writer's list walk, by table:
#: each raises :class:`~threetears.core.exceptions.FilelessResetError` to whoever awaits the fold, nothing rebuilt or
#: read from L3 (owner, 2026-12-03)
_FILELESS_RESETS = counter(
    "delta_fold_fileless_resets_total",
    description="whole-table reset records naming no file (neither a change file nor an owed one) a writer met, at "
    "its start or while running, by table: each fails whoever awaits the fold, nothing folded past it and nothing "
    "read from L3",
    label_names=("table",),
)

#: recoveries of a table's full from the keys its leftover delta files name, read from L3 by key (decision 28), by
#: table, why (``log_lost``: a record of the epoch log is missing; ``new_incarnation``: the log was replaced, its
#: generation of a new incarnation; ``part_lost``: the current full names a part whose file is gone, its states read
#: from L3 by state, :meth:`DeltaFolds._parts_lost`; ``unvouched``: a gated start's re-read of withheld states' parts,
#: :meth:`DeltaFolds._owe_rereads`, with outcome ``moved`` when a write touched one since the start, so it stays
#: unvouched) and outcome: ``recovered`` (published), ``stale`` (a later
#: writer's term is current), ``no_generation`` (none to version it by yet: tried again before the next round), ``failed`` (tried again
#: after the recheck's own doubling wait)
_RECOVERIES = counter(
    "delta_fold_recoveries_total",
    description="writer recoveries of a table's full after its epoch log was lost: the keys its leftover delta files "
    "name read from L3 by key, folded as one recovery delta; by table, why and outcome",
    label_names=("table", "why", "outcome"),
)

#: lost files of commits too big to list recovered (decision 31), by table and why: ``notes`` (the record's notes
#: bracket still covered: its keys read from the notes, their rows from L3 by key), ``states`` (past the notes: the
#: states the record names read from L3 by state), ``every_state`` (past the notes, its record not marking its states
#: complete: every state the table holds read from L3 by state, decision 54 (c)), ``unnamed`` (the record names
#: neither, or is gone: only what the leftover files name is recovered)
_LOST_FILE_RECOVERIES = counter(
    "delta_fold_lost_file_recoveries_total",
    description="writer recoveries of a lost delta file of a commit too big to list its rows, by table and why: "
    "notes (keys from the change notes), states (the record's states read from L3), every_state (its states not "
    "marked complete: every state read from L3), unnamed (neither)",
    label_names=("table", "why"),
)

#: how a lost file's commit was recovered (decision 31)
_LostWhy = Literal["notes", "states", "every_state", "unnamed"]

#: delta files a fold round found on the volume but unreadable (:class:`_RoundFileUnreadableError`), by table: each
#: handed to a recovery by key as a lost file (:meth:`DeltaFolds._hand_lost_to_recovery`), once
_UNREADABLE_FILES = counter(
    "delta_fold_unreadable_files_total",
    description="delta files a writer fold round found on the volume but unreadable (damaged bytes, a checksum that "
    "does not hold, another format), by table: each handed to a recovery by key as a lost file, once",
    label_names=("table",),
)

#: rounds cut short (:meth:`DeltaFolds.close` past its bound, or :meth:`DeltaFolds.start` of a newer term finding
#: this process's round of an older one): ``stop`` or ``new_term``. A cut round's files go back to the queue (the next
#: writer re-learns them from the epoch log), its half-written rebuild file is deleted, and its worker terminated
_CUTS = counter(
    "delta_fold_rounds_cut_total",
    description="writer fold rounds cut short, by why: stop (close past its bound) or new_term (a newer holding's "
    "start found this process's round of an older term); their files are kept for the next round",
    label_names=("why",),
)

#: the writer's quiet passes over its fulls (:meth:`DeltaFolds._advance_quiet`), by outcome: ``advanced`` (a manifest
#: published moving a quiet table's version to the log's head), ``quiet`` (nothing to move), ``stale`` (a later
#: writer's full is current), ``no_full``, ``unreadable`` (the log could not be read) or ``failed``
#: the writer's rounds adding to its tables' durable lists of records (:mod:`~threetears.core.collections.delta_list`),
#: by outcome: ``written``, ``current`` (nothing new), ``gap`` (records left the log before any round heard them:
#: retention took them, or the log dropped one for good), ``unreadable`` (the log or the generation could not be read,
#: or the log moved under the walk; the next round walks again) and ``failed``
_LIST_ROUNDS = counter(
    "delta_list_rounds_total",
    description="the writer's rounds adding a table's epoch records to its durable delta list, by outcome",
    label_names=("outcome",),
)

#: the entries the writer added to its tables' durable lists, by table
_LIST_ENTRIES = counter(
    "delta_list_entries_total",
    description="entries the writer added to a table's durable delta list",
    label_names=("table",),
)

#: the bytes the writer wrote to its tables' durable lists (the open block replaced whole), by table
_LIST_BYTES = counter(
    "delta_list_bytes_total",
    description="bytes the writer wrote to a table's durable delta list",
    label_names=("table",),
)

_QUIET_ROUNDS = counter(
    "delta_fold_quiet_rounds_total",
    description="the writer's passes moving a quiet table's full to the epoch log's head (NATS and the manifest only, "
    "never L3), by outcome",
    label_names=("outcome",),
)

#: tables whose full a quiet pass moved to the log's head, by table: a copy loading it stays inside the log's retention
_QUIET_REFOLDS = counter(
    "delta_fold_quiet_refolds_total",
    description="times the writer's quiet pass folded a table's states whose parts were in the older half of the "
    "epoch log's window (written below decision 10's half, so never folded), before the log's retention passed them",
    label_names=("table",),
)
_QUIET_MOVED = counter(
    "delta_fold_quiet_fulls_moved_total",
    description="times the writer moved a quiet table's full version to the epoch log's head (no epoch of the table "
    "since its version, no write of it open), so a copy loading the full is never judged aged_out",
    label_names=("table",),
)

#: quiet passes that found a restored record past a table's full beside a record naming no delta file that no restore
#: wrote (:meth:`DeltaFolds._restored_past`): the full is not recovered past them, by table. Any count is a write of a
#: delta-file table that reached no delta file, which the restore's vouching relies on never happening
_RESTORED_HELD = counter(
    "delta_fold_restored_held_total",
    description="quiet passes that did not recover a table's full past a restored record because a record naming no "
    "delta file that no restore wrote is beside it, by table: a write of a delta-file table no delta file holds",
    label_names=("table",),
)

#: tables a writer held at a write naming no delta file that no restore wrote (:func:`_unread_writes`), met at its
#: start (:meth:`DeltaFolds._relearn`) or by a running writer's list walk (:meth:`DeltaFolds._advance_list`), by table:
#: once a table a holding. The full stays where it is (late, never wrong) until the record is gone from the walk (a
#: reset of the table past it, or the producer no longer writing one); any count is a write the delta files may not hold
_UNREAD_HELD = counter(
    "delta_fold_unread_writes_held_total",
    description="tables a writer held at a write naming no delta file that no restore wrote and it has not read: its "
    "full not moved past the record, nothing folded or recovered past it, by table",
    label_names=("table",),
)

#: the commits queued for the next round, every table: grows only while rounds fail (one entry a commit, a name and a
#: token, never a row), and falls once a round retried folds them
_QUEUED = gauge(
    "delta_fold_queued_files",
    description="commits' delta files queued for the writer's next fold round, every table together",
)

#: what the writer holds unfolded, by table, from the fold's own bookkeeping (gap 3): the delta files told and not yet
#: in a published full, and the bytes of their shares a round has measured (a file told counts in the files at once,
#: in the bytes once the round its commit starts has measured it). Zero while every delta is folded; a value that keeps
#: growing is a fold falling behind, or a state never due, before any copy's start grows slow
_UNFOLDED_FILES = gauge(
    "delta_fold_unfolded_files",
    description="delta files the writer's fold holds unfolded (told, not yet in a published full), by table; zero "
    "while every delta is folded",
    label_names=("table",),
)
#: the shares a commit-gated fold holds back because their write has not committed their state (:meth:`DeltaFolds.
#: settled`, "A share folds only once its write committed the state"), by table: a write in progress, or a dead one whose
#: scopes stay withheld. Zero once every write told committed what it wrote; one that stays up names a withhold no write
#: released (a metric, never an alert: alerting is the dashboards')
_WAITING_SHARES = gauge(
    "delta_fold_shares_waiting_for_commit",
    description="(delta file, state) shares a commit-gated writer fold holds unfolded because their write has not "
    "committed the state (in progress, or dead and withheld), by table",
    label_names=("table",),
)
_UNFOLDED_BYTES = gauge(
    "delta_fold_unfolded_bytes",
    description="bytes of the delta files the writer's fold holds unfolded, as its rounds measured each state's share, "
    "by table; zero while every delta is folded",
    label_names=("table",),
)

#: each fold round's seconds, the worker's whole round (note the commits' files, fold each state due, publish, delete),
#: as the writer waits for it, by outcome (:data:`_ROUNDS`, ``failed`` for one that raised): observed as the round
#: ends, a histogram observe on the loop and nothing more
_ROUND_SECONDS = histogram(
    "delta_fold_round_seconds",
    description="seconds of each writer fold round in its worker process, by outcome (folded, nothing_due, no_full, "
    "stale, no_generation, failed)",
    label_names=("outcome",),
)

#: the bytes the delta files' volume holds per table: its current full's parts plus the bytes of the delta files the
#: fold holds unfolded (:data:`_UNFOLDED_BYTES`). The full's bytes are the sizes the worker already had of the parts it
#: read, wrote or published (a round's, a rebuild's, a recovery's): never a walk or a stat of the directory on the loop.
#: Set once the writer's first round, rebuild or recovery has measured the table's full
_VOLUME_BYTES = gauge(
    "delta_files_volume_bytes",
    description="bytes on the delta files' volume per table: the current full's parts plus the delta files the "
    "writer's fold holds unfolded, from the sizes its worker measured (no directory walk)",
    label_names=("table",),
)

#: why a table starts fresh: it was reset, or recreated by a migration (:meth:`DeltaFolds.start_fresh`)
_FreshWhy = Literal["reset", "schema_change"]

#: why a table is recovered (decision 28): a record of its epoch log missing, or its log replaced (a new incarnation)
#: why a table is recovered by key: its log lost (a record missing, or the log replaced), or a commit too big to list
#: its rows lost its delta file (decision 29: its keys were only in the file), or a record names a keys-only file
#: (lost-write recovery's, a log restore's: its keys without their rows, read from L3 by key, never folded as rows), or
#: the current full names a part whose file is gone (``part_lost``: that state's rows read from L3 by state), or a
#: gated start found a part an ungated writer built of a scope withheld (``unvouched``: that state's rows read from L3
#: by state under the count cut; module docstring, "A gated start re-reads the parts it cannot trust")
_RecoveryWhy = Literal["log_lost", "new_incarnation", "file_lost", "keys_only_file", "part_lost", "unvouched"]


@dataclass(frozen=True, slots=True)
class _OwedRecovery:
    """one table's owed recovery by key: why, and for one a restored record owed, where that pass's walk began.

    One value, so every site that clears the recovery clears its walk start with it: a start left behind would make a
    later, unrelated recovery of the table walk the log from it and be dropped over records it never owed.

    :ivar why: why it is recovered
    :ivar restored_from: where the walk that found the restored record began; the recovery walks again from there to
        the generation it reads (``DeltaFolds._held_past``). None for any other recovery
    :ivar parts_lost: the states whose part file the current full names and the volume no longer has
        (``DeltaFolds._parts_lost``): each read from L3 by state and its part replaced whole, never read from the volume
    :ivar unvouched: the withheld states whose parts an ungated writer built, which a gated start re-reads
        (``DeltaFolds._owe_rereads``): each read from L3 by state under the count cut and its part replaced whole, one
        state a pass
    """

    why: _RecoveryWhy
    restored_from: str | None = None
    parts_lost: frozenset[str] = frozenset()
    unvouched: frozenset[str] = frozenset()


#: the wait before a failed fold round is tried again, the same round from the volume with its files kept: doubled
#: each failure in a row from the first, up to the second (seconds). The copy follower's own pass retry
#: (:data:`~threetears.core.collections.retry_waits.RETRY_WAITS`, 1 s to 60 s): a fault that clears is folded within
#: a second, and one that lasts costs a volume-only round a minute, no L3 read. A commit told meanwhile only joins
#: the round tried after the wait, never ends it: every commit pokes the rounds, so under a steady flow of commits a
#: failing round was tried again at once, commit after commit, each a worker round and an ERROR with its traceback,
#: and the doubling did nothing (the copy follower's pass waits the same way, poked or not). Why no cap: three failed
#: rounds used to hand every queued table to a recovery by key (decision 28), an L3 read of every change since the
#: full, for a fault of the volume or the worker that the same round answers once it clears. Only a file the volume no
#: longer has, or has unreadable, is handed to a recovery (:meth:`DeltaFolds._hand_lost_to_recovery`)
_ROUND_RETRY_WAITS: Final = RETRY_WAITS

#: the write id a recovery delta's file is named by, after its term and before its unique part:
#: ``<table>/v<term>-recovery-<hex>.arrow`` (decision 53)
_RECOVERY_WRITE: Final = "recovery"

#: how many groups a rebuilt table's states are gathered in for its parts (:func:`_by_state`): the rows a group's
#: gather holds, about this share of the table's, against the passes over its chunks a table whose states are spread
#: over every page costs, about one a group. Measured 2026-12-08 on the table :func:`_by_state` names: read by state,
#: 4 groups 1.24 s and 506 MB, 8 groups 1.30 s and 305 MB, 16 groups 1.35 s and 262 MB; spread, 3.3 s, 3.3 s, 6.0 s
_STATE_GROUPS: Final = 8

#: where a rebuild's rows are written as they are read, under the fulls' directory: one file a stream of a table's read,
#: removed once its parts are published (or the rebuild fails)
_REBUILD_DIR: Final = ".fulls/rebuild"

#: the full manifests' directory under the root (``volume_fulls``' ``.fulls/manifests``): a quiet pass deletes only the
#: old manifests it lists there, never a part
_FULLS_MANIFESTS: Final = ".fulls/manifests"


#: about how many rows a part of a split table's states reads past its first parts (:class:`RebuildConcurrency`
#: ``.part_rows``, :func:`_carved`). Why: cut into a fixed 48 parts (8 a stream), every table its state leads cost 48
#: reads however few rows it held: the 2.0M-row speed test (17 tables, 50 states) read in ~1,000 statements and
#: ~1,000 files against one stream's ~45, and its 6 streams read 0.91-1.18x one stream's rows a second on Postgres and
#: YugabyteDB (2026-12-07 to 12-20; 2.72x before, at 6 parts a table). Sized by rows, a small table (400 rows a state)
#: is a few parts, and a big one's states are grouped into parts of about this many rows. Why this many: under two of
#: production's biggest states (lsf_projections, ~246k rows a state, about two or three of the broker's cap-sized
#: pages), so a part there is still one state, as run 18's fix made it, and no part runs alone at the end for longer
#: than one such state's read; at the speed test's row width (~30 bytes) it is under one cap-sized page (~330k rows)
_PART_ROWS: Final = 200_000


@dataclass(frozen=True, slots=True)
class RebuildConcurrency:
    """how much of L3 the writer's rebuild of missing fulls reads at once (:meth:`DeltaFolds._fresh_fulls`).

    Why: read one table after another, one statement at a time, a cold rebuild waited out every page's round trip
    through the L3 broker: 17 tables, ~20.1M rows at ~37k rows/s, 532 s before a pod restarted on an empty volume
    served (local stack, 2026-11-24; three LSF tables ~86% of the rows). Now up to ``tables`` tables are read at once,
    and a table of more than one page is split by its key's lead (a state) into reads of a set of lead values each;
    at most ``streams`` reads are in flight in all, each writing its pages to a file of its own as they come, so the
    rows held in memory are about ``streams`` pages, never a table.

    The rebuild's pages are bulk reads: each statement is one page under the broker's reply cap, sent with the
    backend's own deadline (``timeout_ms``) like any read, and the hub runs each in one of its read workers' connections
    (aibots hub ``read_worker.ReadWorkers``: 2 workers x 4 connections a hub by default, FIFO). The hub has no
    priority lane, so the rebuild is held under that room instead: ``streams`` 6 leaves at least 2 of a single hub's 8
    to serving reads at every moment (a quarter of the 24 of dev's and prod's 3 hubs), and a serving read waits at
    most one page behind a rebuild's.

    :param tables: the most tables read at once; at least one
    :ptype tables: int
    :param streams: the most reads (statements in flight, files written) at once across every table; at least one
    :ptype streams: int
    :param part_rows: about how many rows a part of a split table's states reads, once its first parts have said its
        rows a state (:data:`_PART_ROWS`, :func:`_carved`); at least one
    :ptype part_rows: int
    :raises ValueError: when any is under one
    """

    tables: int = 4
    streams: int = 6
    part_rows: int = _PART_ROWS

    def __post_init__(self) -> None:
        if self.tables < 1 or self.streams < 1 or self.part_rows < 1:
            raise ValueError(f"a rebuild reads at least one table, one stream and one row a part at once, not {self}")


#: the rebuild's concurrency a fold is made with when its writer names none
_REBUILD_CONCURRENCY: Final = RebuildConcurrency()

#: one table and one statement at a time: a rebuild over an L3 that answers dict rows (:meth:`DeltaFolds._read_tables`)
_ONE_AT_A_TIME: Final = RebuildConcurrency(tables=1, streams=1)

#: a state folds once the bytes of its deltas since its last fold reach this share of its part's size (decision 10:
#: half), as a numerator over :data:`_DUE_OF`, so the test is whole numbers: ``bytes * _DUE_OF >= part * _DUE_AT``
_DUE_AT: Final = 1
_DUE_OF: Final = 2

#: the state a quiet fold (:meth:`DeltaFolds.fold_open`) asks for in :attr:`_FoldNow.states`: every state of the table,
#: whatever its share of its part. No product scope (``state:``, ``race:``) begins with a NUL
_EVERY_STATE: Final = EVERY_STATE

#: the start of every file the fulls write themselves (``volume_fulls``): a part named outside it is a delta file
_FULLS_PREFIX: Final = ".fulls/"

#: one (delta file, state) share a round carries: table, scope, file, generation token, the share's bytes
_Share = tuple[str, str | None, str, str, int]


# --- what callers post to the fold's owner (decision 37) ---------------------------------------------------------------
#
# The fold's bookkeeping (the queue, the shares not folded, the tables owed a rebuild or a recovery, the asks, the lost
# files) has one owner: the round task, of which only one runs at a time. A caller (a commit told, the writer's start, a
# reset, a copy's lost file) only posts one of these, frozen as it hands it, and starts the round if none runs; the
# round applies every posted command in order before each step of its work (:meth:`DeltaFolds._drain`), and between
# two of its awaits nothing else changes what it reads. So a rebuild that read a table's generation judges, once it
# publishes, every ask that came after that read; and a restarted writer's walk of its log sees the queue as it was
# when the walk began, with a commit told meanwhile applied after it, never twice and never ahead of the older deltas.


@dataclass(frozen=True, slots=True)
class _Told:
    """a commit told (:meth:`DeltaFolds.committed`): its files and generations, copied when told."""

    files: Mapping[str, str]
    generations: Mapping[str, str]
    version: int
    in_flight_from: int | None


@dataclass(frozen=True, slots=True)
class _Started:
    """the writer's start (:meth:`DeltaFolds.start`): how L3 and the log are read, its term, and the answer it awaits:
    the tables published before the rounds it started end. ``held``: the writer's record of the scopes held pending,
    read at the start by key, for a commit-gated fold (None for one not gated); ``scopes``: where it was read, read again
    by key once a re-read of a withheld state's part ends (``DeltaFolds._unmoved``)."""

    reader: _Reader
    changes: EpochChangeReader
    notes: NotedKeysReader | None
    version: int
    answer: asyncio.Future[tuple[str, ...]]
    holding: int | None = None
    held: EpochSnapshot | None = None
    scopes: _HeldScopes | None = None


@dataclass(frozen=True, slots=True)
class _Settled:
    """a commit's moved scopes and their commit epoch (:meth:`DeltaFolds.settled`), copied when told."""

    epochs: Mapping[str, int]


class _HeldScopes(Protocol):
    """the writer's record of the scopes held pending, read by key (``ScopeEpochs.held``)."""

    async def held(self) -> EpochSnapshot:
        """the held scopes' snapshot, read by key: every pending scope, its holders and its lane's commit epochs.

        :return: the snapshot, naming the held scopes alone
        :rtype: EpochSnapshot
        """
        ...


@dataclass(frozen=True, slots=True)
class _Fresh:
    """a table reset or recreated by a migration (:meth:`DeltaFolds.start_fresh`).

    :ivar at: for a reset this writer committed, the reset's own generation: the table holds nothing older, so its full
        is published empty at it, L3 never read (:meth:`DeltaFolds._fresh_fulls`); None to rebuild it from L3
    """

    table: str
    why: _FreshWhy
    at: str | None = None


@dataclass(frozen=True, slots=True)
class _LostFile:
    """a copy's lost file of a commit too big to list (:meth:`DeltaFolds.recover_table`, decision 29)."""

    table: str
    epoch: str
    file: str


@dataclass(frozen=True, slots=True)
class _Confirmed:
    """a failed load request's file the writer confirmed from L3 (:meth:`DeltaFolds.confirmed`, ruling C); or an
    owed keys-only file its owner wrote (:meth:`DeltaFolds.keys_confirmed`, ``keys_only``)."""

    table: str
    file: str
    epoch: str
    keys_only: bool = False


@dataclass(frozen=True, slots=True)
class _Recheck:
    """a copy asked for a table's full the current one lacks (:meth:`DeltaFolds.full_owed`): the round looks for every
    table the full lacks before its next fold, and rebuilds them."""


@dataclass(frozen=True, slots=True)
class _Quiet:
    """the quiet pass's interval passed (:meth:`DeltaFolds._quiet_passes`), or a copy asked for a table's full
    (:meth:`DeltaFolds.full_owed`): the round moves each quiet table's full to the log's head
    (:meth:`DeltaFolds._advance_quiet`) though no commit was told. ``table`` is the asked table, None for the interval."""

    table: str | None = None


@dataclass(frozen=True, slots=True)
class _FoldNow:
    """a copy past its held cap asked for some states of a table (:meth:`DeltaFolds.fold_states`): the next round folds
    them whatever their share of their parts, and marks their parts current; unless the full a round reads already
    holds them at or past ``at`` (:func:`_unmet_asks`).

    :ivar at: the generation the copy needs their parts current to; empty for an ask that folds whatever the full
        holds (the quiet fold's, the quiet pass's, a copy older than 0.96.6's)
    """

    table: str
    states: frozenset[str]
    at: str = ""


@dataclass(frozen=True, slots=True)
class _RangeNow:
    """a copy's back fill met a swept state whose current part is not cut by run (:meth:`DeltaFolds.range_part`,
    decision 57): the next round rewrites that one part cut by run, its rows and version as they are."""

    table: str
    scope: str


#: how a round answers a part a copy asked to be cut by run (:func:`fold_round`'s ``ranging``): rewritten cut, or not
#: cut (never published)
_RANGED: Final = "ranged"
_UNRANGED: Final = "unranged"
#: how a round answers an ask it did not rewrite and could not refuse: the part was cut by run already (written cut,
#: or cut by a rewrite another copy asked for), or the ask was skipped, with why: the table is owed a rebuild or a
#: recovery (its rebuild writes it cut), it is no table this fold folds, the current full holds no such table, or no
#: part of the state. Never published, never a fold of a state; the owner counts and says each (``_answered_ranging``)
_CUT_ALREADY: Final = "cut"
_SKIPPED_REBUILD_OWED: Final = "skipped_rebuild_owed"
_SKIPPED_NOT_FOLDED: Final = "skipped_not_folded"
_SKIPPED_NO_TABLE: Final = "skipped_no_table"
_SKIPPED_NO_PART: Final = "skipped_no_part"
_SKIPPED: Final = frozenset({_SKIPPED_REBUILD_OWED, _SKIPPED_NOT_FOLDED, _SKIPPED_NO_TABLE, _SKIPPED_NO_PART})
#: every answer of an ask that is no fold of a state (kept out of ``delta_fold_states_total``)
_ASK_ANSWERS: Final = frozenset({_UNRANGED, _CUT_ALREADY, *_SKIPPED})

_Command = _Told | _Started | _Settled | _Fresh | _LostFile | _Confirmed | _Recheck | _Quiet | _FoldNow | _RangeNow


def _with_asks(
    forced: Mapping[str, Mapping[str, str]], table: str, asks: Mapping[str, str]
) -> Mapping[str, Mapping[str, str]]:
    """``forced`` (the owner's :attr:`DeltaFolds._forced`) with ``asks``, each asked state of ``table`` and its bar,
    joined: a new read-only snapshot, the table's own map replaced whole. Each state keeps the stricter bar of the two
    (:func:`_stricter_ask`).

    :param forced: each table's asked states and their bars
    :ptype forced: Mapping[str, Mapping[str, str]]
    :param table: the table
    :ptype table: str
    :param asks: each state asked and its bar (empty: folded whatever the full holds)
    :ptype asks: Mapping[str, str]
    :return: the new snapshot
    :rtype: Mapping[str, Mapping[str, str]]
    """
    held = forced.get(table, MappingProxyType({}))
    joined = dict(held)  # function-local: built, then frozen below
    for scope, at in asks.items():
        joined[scope] = _stricter_ask(held[scope], at) if scope in held else at
    return with_entry(forced, table, MappingProxyType(joined))


def _stricter_ask(held: str, new: str) -> str:
    """the stricter of two bars asked of one state: the newer generation; empty (fold whatever the full holds) over
    any bar, and over two bars no count orders (unparsed, or of two incarnations), so a join never lets a round leave
    out a state either ask needed folded.

    :param held: the bar held
    :ptype held: str
    :param new: the bar asked now
    :ptype new: str
    :return: the bar kept
    :rtype: str
    """
    if not held or not new:
        return ""
    first, second = split_generation_token(held), split_generation_token(new)
    if first is None or second is None or first[0] != second[0]:
        return ""
    return new if second[1] > first[1] else held


class _Unconfirmed(NamedTuple):
    """a failed load request's file a restarted writer's walk left out, not yet confirmed from L3
    (:attr:`DeltaFolds._unconfirmed`).

    :ivar table: the file's table
    :ivar file: the file, under the root
    :ivar held_at: the epoch of the file's newest record the walk read: only a record past it lets the file go
        (:meth:`DeltaFolds._let_go_landed_nothing`)
    """

    table: str
    file: str
    held_at: str


@dataclass(frozen=True, slots=True)
class _KeptRead:
    """a table's rows a rebuild read whole from L3 whose publish was never reached (another table's read failed): its
    files kept beside the full, so the next try publishes them instead of reading the table again.

    Why: a failed rebuild cleared every file of its directory, so one table's failed read threw away every other
    table's finished one and the next try read them all again. Good only while what judged it holds: the
    writer's term, the why it was owed for, and no ask of the table since its generation was read.

    :ivar term: the writer's term it was read under
    :ivar why: why the table was owed its rebuild
    :ivar files: its rows' files, under the root
    :ivar token: the generation read before its rows
    :ivar rows: its rows
    :ivar known: its delta files told before the generation was read (covered by the rows)
    :ivar asked: the table's asks applied before the generation was read
    :ivar cut: the count cut it was read under (:meth:`DeltaFolds._count_cuts`), or None
    """

    term: int
    why: str
    files: tuple[str, ...]
    token: str
    rows: int
    known: frozenset[str]
    asked: int
    cut: CountCut | None = None


@dataclass(frozen=True, slots=True)
class FoldedTable:
    """one table the writer folds, as its schema declares it.

    :ivar name: the table
    :ivar key: its key columns, in key order
    :ivar columns: its columns, in the order its delta files and parts hold them
    :ivar scope: the scope each row belongs to, ``(column, prefix)`` as the writer's seqlock names it (a row's state is
        ``prefix + str(row[column])``); one part a state. The column is a key column, or the row column every delete
        marker of the table carries its state in (:attr:`delta_scope`), so each marker names its state. None: one part
        for the whole table
    :ivar delta_scope: the row column a delete marker carries its state in, for a table keyed without its state (AP
        results, keyed by the race, the state in ``join_state_code``;
        :attr:`~threetears.core.collections.schema_backed.TableSchema.delta_scope`, decision 27); None when the key
        names it
    :ivar keep: the rows a part keeps (:attr:`~threetears.core.collections.schema_backed.TableSchema.delta_keep`); None
        keeps every row
    :ivar keep_units: the same rule declared as data
        (:attr:`~threetears.core.collections.schema_backed.TableSchema.delta_keep_units`), applied where a code rule
        is (:meth:`kept`); never with :attr:`keep`. None for none
    :ivar kinds: each column's type tag, ``(column, column_type)`` in :attr:`columns`' order: how the writer's rebuild
        reads the table from L3 (:meth:`DeltaFolds.start`); empty for a table never rebuilt
    """

    name: str
    key: tuple[str, ...]
    columns: tuple[str, ...]
    scope: Annotated[tuple[str, str] | None, DeclaredScope] = None
    keep: type[DeltaKeepRule] | None = None
    kinds: tuple[tuple[str, str], ...] = ()
    delta_scope: str | None = None
    #: a per-run table's runs as its copy follows them (``FollowedTable.runs``: run column, time column, then any newest
    #: by): each state's part is also written cut into files by run range, as the copy's store holds its tiers, each
    #: flagged when it holds a group's newest run (``volume_fulls.write_full_part``); None for none
    runs: tuple[str, ...] | None = None
    #: the table's columns as the consumer's copy holds them (its ``SharedCopyBackend`` schema for the table): each
    #: state's part is then also written in exactly this schema, as the store's own part files (``volume_fulls.
    #: PIECES_LAYOUT``): its columns selected in its order and cast (NUMERIC text to decimal, say) whole columns at a
    #: time, the L3 bookkeeping columns it does not hold left out, a computed column computed (:attr:`computed`). A
    #: cast that does not fit fails that write. None: the part is written in the fold's own columns, as before
    store: pa.Schema | None = None
    #: the copy's own computed columns, by name: ``"package.module:ATTRIBUTE"``, a module-level
    #: ``shared_copy.ColumnHooks`` object, the very one the copy is handed (``SharedCopyBackend(columns=...)``). Run by
    #: the writer's fold worker over each state's whole rows (``AppliedTables.whole``) so a part carries them as the
    #: copy would compute them. By name, never the object: the fold's worker is handed plain data alone
    #: (``process_workers.require_plain``; an object would pickle as its whole graph), and imports the module and takes
    #: the attribute itself, as a class crosses as its name (the keep rule's). Only for columns a state's rows decide
    #: alone (row-local, or within the state): the copy computes the same columns over every state at once at a whole
    #: load, so a column across states would differ. None: none
    computed: str | None = None
    keep_units: KeepNewestUnits | None = None

    def __post_init__(self) -> None:
        if self.computed is not None:
            column_hooks(self.computed)  # refused here, at the declaration, never first in the fold's worker
        if self.keep_units is not None:
            if self.keep is not None:
                raise ValueError(f"{self.name}: a table keeps by one rule: a code rule or one as data, not both")
            # refused here, at the declaration, never first in the fold's worker: its unit, columns and scope, and its
            # computed columns evaluated over no rows of the table's columns as its delta files type them
            self.keep_units.checked_against(
                self.key, frozenset(self.columns), None if self.scope is None else self.scope[0]
            )
            if self.kinds:
                check_rule(
                    self.keep_units,
                    # by the type tags alone (``_Kind``), never a ``Column`` built from one: a ``NUMERIC`` is
                    # refused without its precision and scale, which refused the writer's start for a table
                    # holding one under a rule (2026-12-03)
                    pa.schema(_kinds_types(self.kinds).items()),
                )
        if self.store is not None and (self.scope is None or self.scope[0] not in self.key):
            raise ValueError(f"{self.name}: a store schema is written a state's part at a time: a scope in the key")
        if self.store is not None:
            absent = [column for column in self.key if column not in self.store.names]
            if absent:
                raise ValueError(f"{self.name}: its store schema must hold every key column; {absent} it does not")
        if self.computed is not None and self.store is None:
            raise ValueError(f"{self.name}: computed columns are written into a store schema; none is given")
        if self.runs is not None and (
            len(self.runs) < 2
            or self.runs[0] not in self.key
            or self.scope is None
            or any(column not in self.columns for column in self.runs[1:])
        ):
            raise ValueError(
                f"{self.name}: runs is a scoped table's run column (a key column), its time column, then any newest by"
                f" (its columns all); not {self.runs!r}"
            )
        if self.computed is not None and self.runs is not None:
            # decision 59: a per-run state is folded by its pieces, and each written piece's store rows are computed
            # from that piece's rows alone (``_fold_pieces``). A computed value over a partition that spans pieces
            # (one without the run column) would see part of its rows and come out wrong, so such a table is refused
            # here, at its declaration. A table not cut by run (reports' AP snapshots: no run column, computed across
            # uploads) is never folded by pieces and keeps its whole part (the build plan's corrections, order 9a)
            reach = computed_reach(column_hooks(self.computed), self.name, self.runs[0])
            if not reach.per_piece:
                raise ValueError(
                    f"{self.name}: its computed columns are computed over {list(reach.partition)}, which does not hold"
                    f" its run column {self.runs[0]!r}: a per-run state is folded a piece at a time, so they must be"
                    " row-local or computed within a run"
                )
        if self.runs is not None and self.store is not None and not has_per_change_form(self.keep):
            # decision 59: a per-run state of a store schema is folded a change at a time, by the pieces its change
            # reaches, and its keep rule decides from the change and the state's keep index (``_fold_pieces``). A rule
            # with only its whole-state form would need every row of the state each fold (33-45 s per million rows on
            # run 15), so such a table is refused here, at its declaration, never folded whole
            raise ValueError(
                f"{self.name}: its keep rule {getattr(self.keep, '__qualname__', self.keep)} has no per-change form:"
                " a per-run table is folded a change at a time, so its rule must override index() and settle() as"
                " well as keep() (DeltaKeepRule)"
            )
        missing = [column for column in self.key if column not in self.columns]
        if missing:
            raise ValueError(f"{self.name}: key columns {missing} are not among its columns")
        if self.scope is not None and self.scope[0] not in self.key and self.scope[0] != self.delta_scope:
            # a delete marker carries the key, and the state only in the table's delta_scope: a scope from any other
            # column leaves a delete's state unknown, so no one state's part could be folded past it
            raise ValueError(
                f"{self.name}: its scope column {self.scope[0]!r} must be a key column, so each delete marker names "
                f"its state, or the row column the table's markers carry the state in (TableSchema.delta_scope)"
            )

    @classmethod
    def of(
        cls,
        schema: TableSchema,
        *,
        scope: tuple[str, str] | None = None,
        runs: tuple[str, ...] | None = None,
        store: pa.Schema | None = None,
        computed: str | None = None,
    ) -> FoldedTable:
        """a table as its schema declares it: its key, its columns as its delta files type them, its keep rule.

        :param schema: the table's schema; it must opt in to delta files
        :ptype schema: TableSchema
        :param scope: the scope each row belongs to, ``(column, prefix)``, as its copy follows it
            (:attr:`~threetears.core.collections.copy_follower.FollowedTable.scope`); None folds the table whole
        :ptype scope: tuple[str, str] | None
        :param runs: a per-run table's runs, as its copy follows them (``FollowedTable.runs``); None for none
        :ptype runs: tuple[str, ...] | None
        :param store: the table's columns as its copy holds them (:attr:`store`); None writes the fold's columns
        :ptype store: pyarrow.Schema | None
        :param computed: the copy's computed columns by name, ``"package.module:ATTRIBUTE"`` (:attr:`computed`); None
            for none
        :ptype computed: str | None
        :return: the table
        :rtype: FoldedTable
        :raises ValueError: when the table does not opt in to delta files
        """
        if not schema.delta_files:
            raise ValueError(f"{schema.name}: only a table that opts in to delta files (delta_files=True) is folded")
        return cls(
            name=schema.name,
            key=tuple(schema.pk_columns),
            columns=tuple(rail_arrow_types(schema.columns)),
            scope=scope,
            keep=schema.delta_keep,
            keep_units=schema.delta_keep_units,
            kinds=tuple((column.name, column.column_type) for column in schema.columns),
            delta_scope=schema.delta_scope,
            runs=runs,
            store=store,
            computed=computed,
        )

    @property
    def instant_keys(self) -> frozenset[str]:
        """the key columns of a ``timestamptz`` column (:func:`instant_key_columns`).

        :return: the columns
        :rtype: frozenset[str]
        """
        return instant_key_columns(self.key, self.kinds)

    def plain(self) -> tuple[Any, ...]:
        """the table as a worker process is handed it: plain data, and its keep rule's class by name.

        :return: ``(name, key, columns, scope column, scope prefix, keep, instant keys, runs, store, computed, keep
            units)``; the newer items last, so an older caller's seven (or eight) still read (:meth:`Folding.of`); the
            rule as data as its plain tuple (``KeepNewestUnits.plain``)
        :rtype: tuple
        """
        column, prefix = self.scope if self.scope is not None else (None, None)
        return (
            self.name,
            self.key,
            self.columns,
            column,
            prefix,
            self.keep,
            tuple(sorted(self.instant_keys)),
            self.runs,
            # the schema as Arrow IPC bytes, as a delta save hands its worker a schema (delta_save)
            None if self.store is None else bytes(self.store.serialize().to_pybytes()),
            self.computed,
            None if self.keep_units is None else self.keep_units.plain(),
        )

    def kept(self, rows: Any) -> Any:
        """the rows a part of the table keeps of ``rows``: its keep rule, a code rule or one as data, exactly as the
        fold's worker applies it to each state's folded rows. Blocking, CPU: a test's, or a worker's.

        :param rows: some of the table's rows, its columns
        :ptype rows: pyarrow.Table
        :return: the rows kept, in ``rows``' order
        :rtype: pyarrow.Table
        """
        return _kept(Folding.of(self.plain()), rows)

    def as_stored(self, rows: Any) -> Any:
        """one state's rows (its columns, in key order) as the writer writes them for the copy's store: its store
        schema's columns, cast, computed columns computed (what the fold's worker writes as the state's pieces).
        Blocking, CPU: a test's, or a worker's.

        :param rows: the state's rows
        :ptype rows: pyarrow.Table
        :return: the rows in :attr:`store`
        :rtype: pyarrow.Table
        :raises ValueError: with no store schema; as the fold's write raises (a row marked gone, a value that does
            not cast, a column neither held nor computed)
        """
        folding = Folding.of(self.plain())
        if folding.store is None:
            raise ValueError(f"{self.name}: no store schema to write its rows as")
        return _as_stored(folding, rows)


def instant_key_columns(key: Sequence[str], kinds: Sequence[tuple[str, str]]) -> frozenset[str]:
    """the key columns of a ``timestamptz`` column (``DATETIMETZ_TYPE``), as
    :attr:`~threetears.core.collections.copy_follower.FollowedTable.instant_keys` names a copy's: each key text of one
    is its instant's one canonical text (``key_text(..., instant=True)``). Why: the rail and a delta file spell an
    instant ``...Z``, an epoch record and a change note ``....000000+00:00``; the fold and its recovery matched them
    as plain text, so a recovery of ``result_snapshots_by_id`` failed every round (2026-11-24 replay: 270 failures in
    20 minutes, pending files 8 -> 37 a round, fold rounds 197 -> 55 a 10 minutes).

    :param key: the key columns
    :ptype key: Sequence[str]
    :param kinds: each column's type tag, :attr:`FoldedTable.kinds`
    :ptype kinds: Sequence[tuple[str, str]]
    :return: the columns
    :rtype: frozenset[str]
    """
    return frozenset(name for name, kind in kinds if name in key and kind == DATETIMETZ_TYPE)


def _before_reset(token: str, at: str) -> bool:
    """whether a commit at ``token`` is before the reset at ``at``, so the table published empty at the reset covers
    it: an older incarnation's, or one of the same incarnation counted earlier. A token that does not parse is judged
    before (the reset covers it).

    The reset's own commit is not covered: from 0.97 its delta file is the clear and the rows its transaction wrote
    after it (study of unknown keys, 2026-12-02, cause 2), folded over the empty full like any commit after it. Judged
    "at or before" (0.96), those rows were covered by an empty full and lost from it."""
    mine, reset = split_generation_token(token), split_generation_token(at)
    if mine is None or reset is None or mine[0] != reset[0]:
        return True
    return mine[1] < reset[1]


def _through_reset(token: str, at: str) -> bool:
    """whether a commit at ``token`` is folded with the reset at ``at`` while a recovery waits its turn behind it
    (:meth:`DeltaFolds._reset_ahead`): the reset's own commit, or one of its incarnation counted before it. One of
    another incarnation, or a token that does not parse, may be past the reset: it waits for the recovery.

    :param token: the commit's generation
    :ptype token: str
    :param at: the reset's own generation
    :ptype at: str
    :return: whether the round folds it with the reset
    :rtype: bool
    """
    mine, reset = split_generation_token(token), split_generation_token(at)
    return mine is not None and reset is not None and mine[0] == reset[0] and mine[1] <= reset[1]


def _waits_behind(behind: Mapping[str, str], table: str, token: str) -> bool:
    """whether ``table``'s commit at ``token`` waits for the recovery that waits behind the table's reset (``behind``,
    :meth:`DeltaFolds._behind_resets`): past the reset, so never folded by the round that folds the reset.

    :param behind: each table waiting behind its reset, and the reset's token
    :ptype behind: Mapping[str, str]
    :param table: the commit's table
    :ptype table: str
    :param token: the commit's generation
    :ptype token: str
    :return: whether it waits
    :rtype: bool
    """
    at = behind.get(table)
    return at is not None and not _through_reset(token, at)


async def _no_pages() -> AsyncIterator[Any]:
    """no page: the rows of a table published empty."""
    return
    yield  # pragma: no cover - makes this an async generator of no pages


class _RoundFileUnreadableError(DeltaFileUnreadableError):
    """a delta file a fold round reads (a commit's or a share's, :func:`_read_round_delta`) is on the volume and its
    bytes are not a delta file this reader applies: the round's failure names it, so the writer hands exactly that
    file to a recovery by key (:meth:`DeltaFolds._hand_lost_to_recovery`) and folds the rest.

    Why a class of its own: the round reads parts too, and a part's damage is not a delta file's; and the error crosses
    the worker process, so the file travels in its args, never parsed from a message.

    :param file: the delta file, under the root
    :ptype file: str
    :param detail: what the read found
    :ptype detail: str
    """

    def __init__(self, file: str, detail: str) -> None:
        super().__init__(file, detail)
        self.file = file
        self.detail = detail

    def __str__(self) -> str:
        return f"{self.file}: {self.detail}"


class DeltaFolds:
    """the writing load's fold of the tables that opt in to delta files: call :meth:`committed` after each commit.

    One a writer, made once and kept: it remembers each state's deltas since its last fold. Only the writer holding
    the write lease makes commits, so only it folds; no other lock. That memory has one owner, the round running
    (decision 37): :meth:`committed`, :meth:`start`, :meth:`start_fresh` and :meth:`recover_table` only post a command
    and start the round if none runs; the round applies the commands in order before each step (:meth:`_drain`).

    :param root: the delta files' root (``delta_files_root()``), the shared volume's mount
    :ptype root: Path
    :param tables: the tables the writer folds
    :ptype tables: Sequence[FoldedTable]
    :param retention: what becomes of a delta file once a full covers it (:data:`~threetears.core.collections.
        delta_files.DeltaRetention`), required: ``"keep"``, nothing deletes a delta file (decision 51), only the fold's
        own scratch goes; ``"delete"``, deleted as the module docstring says
    :ptype retention: DeltaRetention
    :param workers: the worker processes the rounds run in; None makes one worker of its own, shut by :meth:`close`
    :ptype workers: ProcessWorkers | None
    :param copies: the copies' positions (:class:`~threetears.core.collections.delta_copy_beats.CopyBeats`), required
        with ``retention="delete"``: a covered delta file is deleted only once every live copy is past it (decision 54)
    :ptype copies: CopyPositionsReader | None
    :param rebuild: how much of L3 a rebuild of missing fulls reads at once (:class:`RebuildConcurrency`)
    :ptype rebuild: RebuildConcurrency
    :param retry_waits: after a failed fold round, rebuild or recovery, the first wait before it is tried again and the
        longest it doubles to (seconds), a round's wait and a rebuild's or recovery's each its own; a commit told
        during a round's wait joins the round tried after it
    :ptype retry_waits: tuple[float, float]
    :param retry_sleep: how a failed round's, rebuild's or recovery's wait is slept (``asyncio.sleep``); a test hands
        in a clock it ends
    :ptype retry_sleep: Callable[[float], Awaitable[None]]
    :param kept_record: where the product keeps its keep decisions (:class:`~threetears.core.collections.keep_record.
        KeepRecord`): a table whose keep rule keeps a record (:func:`~threetears.core.collections.delta_keep.
        has_records`) is then rebuilt from only its kept runs' rows, read by key, and a state with rows whose record
        cannot be trusted refuses the rebuild, naming the fill. None: every table is read as before
    :ptype kept_record: KeepRecord | None
    :param commit_gated: fold a state's share of a write only once that write committed the state (module docstring,
        "A share folds only once its write committed the state"): the writer then tells :meth:`settled` after each
        commit and hands :meth:`start` its record of the held scopes (``scopes=``). False folds every share told, as
        before, and publishes no table gated
    :ptype commit_gated: bool
    :param version_column: the column holding each row's write version (reports' ``source_version``): a commit-gated
        fold's rebuild and recovery from L3 read, of a scoped table holding it, each key's newest version that counts
        (module docstring, "The reads from L3 obey the rule too"); a table without it is read as before
    :ptype version_column: str
    :raises ValueError: when ``retention`` is neither, ``"delete"`` comes with no ``copies``, or a table read by its
        record has no state scope to read it by
    """

    def __init__(
        self,
        root: Path,
        tables: Sequence[FoldedTable],
        *,
        retention: DeltaRetention,
        workers: ProcessWorkers | None = None,
        copies: CopyPositionsReader | None = None,
        rebuild: RebuildConcurrency = _REBUILD_CONCURRENCY,
        retry_waits: tuple[float, float] = _ROUND_RETRY_WAITS,
        retry_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        kept_record: KeepRecord | None = None,
        commit_gated: bool = False,
        version_column: str = "source_version",
    ) -> None:
        if retention not in DELTA_RETENTIONS:
            raise ValueError(f"a fold's retention is one of {DELTA_RETENTIONS}, not {retention!r}")
        if retention == "delete" and copies is None:
            # decision 54: a fold that deletes must know where every copy is, or it deletes files a lagging copy needs
            raise ValueError(
                "a fold that deletes its delta files (retention='delete') needs the copies' positions: pass "
                "copies=CopyBeats(lease) (threetears.core.collections.delta_copy_beats) over the pod's lease factory, "
                "and have each copy register and beat (CopyBeats.register/beat); or run retention='keep'"
            )
        if kept_record is not None:
            unscoped = [table.name for table in tables if has_records(table.keep) and table.scope is None]
            if unscoped:
                # the kept read is by state (its decisions, then its kept runs' rows): a table with no state has no key
                # to read its record by
                raise ValueError(f"{unscoped}: a table read by its kept-rows record is scoped by its state (scope=...)")
        #: where every copy of the tables is (decision 54): read immediately before each delete; None when keeping
        self._copies = copies
        #: where the keep decisions are, for a rebuild of a table whose rule keeps them (:meth:`_kept_states`); None:
        #: every table read as before
        self._kept_record: Final = kept_record
        self.root = root
        #: how much of L3 a rebuild reads at once
        self.rebuild: Final = rebuild
        #: what becomes of a delta file once a full covers it: every round, rebuild and recovery is handed it
        self.retention: Final[DeltaRetention] = retention
        self.tables: Final = MappingProxyType({table.name: table for table in tables})
        self._plain_tables = tuple(table.plain() for table in tables)
        self._owns_workers = workers is None
        self._workers = workers if workers is not None else ProcessWorkers(workers=1, name="delta folds")
        #: (table, file, token) of each commit not yet handed to a round that finished, in commit order
        self._queued: tuple[tuple[str, str, str], ...] = ()
        #: the commits the round running now took off the queue: still unfolded, for the gauges
        self._taken: tuple[tuple[str, str, str], ...] = ()
        #: the oldest write version the writer had a commit in flight of, as the newest commit told said (None: none
        #: was): a full claims no file at or above it folded (decision 53), since such a file's commit may land later
        self._in_flight_from: int | None = None
        #: each (table, file, epoch of its newest record) a restarted writer's walk left out as a failed load
        #: request's file not yet confirmed from L3: never folded until confirmed, so every full lists it open (decision
        #: 53), and a recovery reads it; let go once a newer record says nothing of its load landed
        #: (:meth:`_let_go_landed_nothing`)
        self._unconfirmed: tuple[_Unconfirmed, ...] = ()
        #: what writes the owed files its tables' records name (:meth:`confirm_owed_by`); None sets them aside
        self._owed: _OwedConfirmer | None = None
        self._term: int | None = None
        #: this writer's holding of the write lease (decision 61, :meth:`start`), handed to every round so its publish
        #: and clean-up are refused once a later holding claimed the volume; None until a start names one (the expand
        #: step: fenced by term alone, as before)
        self._holding: int | None = None
        #: each (delta file, state) share not folded yet, the deltas named as parts, the covered deltas not deleted
        self._pending: tuple[_Share, ...] = ()
        self._reused: tuple[str, ...] = ()
        self._doomed: tuple[str, ...] = ()
        #: each doomed file's epoch, where the fold heard it (a commit told): what every copy must be past before it goes
        #: (decision 54). A read-only snapshot replaced whole, of the doomed files alone
        self._doomed_epochs: Mapping[str, str] = MappingProxyType({})
        #: each file of a failed load whose record says nothing of it landed, doomed (:meth:`_doom`'s
        #: ``landed_nothing``), and that record's epoch: deleted by decision 54's rule whatever the retention, the only
        #: delta files deleted under ``"keep"``. Held apart from the doomed files, which a keeping round answers empty.
        #: A read-only snapshot replaced whole
        self._doomed_landed_nothing: Mapping[str, str] = MappingProxyType({})
        #: each owed file (``owed-<uuid7 hex>``, no write version, so never covered by its name) placed by its record:
        #: the token at or past that record (its own, or the floor of a full whose list walk does not name it). Deleted
        #: once both fulls' floors of its table are at or past it and every copy is too (:meth:`_delete_covered`).
        #: A read-only snapshot replaced whole
        self._owed_at: Mapping[str, str] = MappingProxyType({})
        #: each table whose owed files on the volume the quiet pass looked at this holding (:meth:`_place_owed_left`):
        #: None when none was left unplaced (never looked at again this holding), else the floor, as a token, the
        #: leftovers were judged at (their list read again only once the floor moved). A read-only snapshot
        self._owed_looked: Mapping[str, str | None] = MappingProxyType({})
        #: each table whose list showed a record that is not cleanup's past its full's floor, onto that floor: the quiet
        #: pass reads its list again only once the floor moved (:meth:`_listed_quiet`). A read-only snapshot
        self._listed_written: Mapping[str, str] = MappingProxyType({})
        self._round: asyncio.Task[None] | None = None
        #: fold rounds failed in a row: each is tried again after a wait doubling with it (``retry_waits``)
        self._failed_rounds = 0
        #: rebuilds or recoveries (the recheck before a round) failed in a row: tried again after a wait doubling with
        #: it, its own and never a round's (:meth:`_recheck_later`); a recheck that fails nothing sets it back to none
        self._failed_rechecks = 0
        #: each table's recoveries failed in a row, said on each try's one ERROR line (one a wait, never one a commit);
        #: a recovery that ends sets it back. A read-only snapshot replaced whole
        self._recovery_failures: Mapping[str, int] = MappingProxyType({})
        #: the wait that tries a failed rebuild or recovery again (:meth:`_recheck_after`); None while none failed last
        self._recheck_task: asyncio.Task[None] | None = None
        #: whether a failed rebuild's or recovery's wait is running: no rebuild or recovery is tried until it ends,
        #: however often a commit pokes the rounds. Fold rounds still run, leaving out the tables owed one. Why its own:
        #: under the round's gate one table's lasting failure (an L3 read error, a schema change's rebuild raising)
        #: stopped every table's rounds and the quiet passes, and a failed round's wait held a reset's rebuild back.
        #: The owner's, set by :meth:`_recheck_later`
        self._recheck_waiting = False
        self._retry_waits = retry_waits
        self._retry_sleep = retry_sleep
        #: the wait that tries a failed round again (:meth:`_retry_after`); None while no round failed last
        self._retry_task: asyncio.Task[None] | None = None
        #: whether a failed round's wait is running: no fold round is tried until it ends, however often a commit or an
        #: ask pokes the rounds (a rebuild, a recovery or a start's walk still runs). The owner's, set by :meth:`_retry`
        self._backing_off = False
        #: the term the running round folds at: a start of a newer term never waits on it (:meth:`start`)
        self._round_term: int | None = None
        self._unfolded_warned: frozenset[str] = frozenset()
        #: how the writer reads L3 for a rebuild, from :meth:`start`: None until the writer's start calls it
        self._reader: _Reader | None = None
        #: tables reset or recreated (:meth:`start_fresh`), by why: rebuilt before any round folds them
        self._fresh: Mapping[str, _FreshWhy] = MappingProxyType({})
        #: each table owed fresh by this writer's own reset, at the reset's generation: its full is published empty at
        #: it, L3 never read (:meth:`_fresh_fulls`). WHY: a reset leaves every older version in L3, hidden by its
        #: marker; reading the table to rebuild it read every hidden version (replay of 2026-11-03, run 2026-11-27: no
        #: full of 14 reset tables in 20 minutes, pages of 4.5 s on YugabyteDB) to answer the empty table it is
        self._empty_at: Mapping[str, str] = MappingProxyType({})
        #: beside :attr:`_empty_at`, the table's asks (:attr:`_asked`) as its reset was applied: a reset folded from its
        #: own file ends the recovery owed of it only when nothing was asked of the table since (:meth:`_held_whole`)
        self._reset_asked: Mapping[str, int] = MappingProxyType({})
        #: each table's newest reset by this writer that the fold applies from its own file (:meth:`_fresh_fulls`), as
        #: (its token, its file): while the file is told and not folded, a recovery of the table waits its turn behind
        #: it (:meth:`_reset_ahead`); once folded, no recovery reads the file (its rows are in the full, and its clear of
        #: the whole table is no prefix to read from L3). One a table, replaced by the table's next reset
        self._resets: Mapping[str, tuple[str, str]] = MappingProxyType({})
        #: each table whose recovery :meth:`_recoveries` left waiting behind its reset, and the reset's token: until the
        #: reset is folded, a round folds the table's commits through the reset alone (:meth:`_behind_resets`). A
        #: read-only snapshot replaced whole by the owner
        self._behind: Mapping[str, str] = MappingProxyType({})
        #: whether a recovery was left waiting behind a reset since the last round began: the round runs now to fold
        #: it, the recovery right after it (:meth:`_owned_rounds`). Set by :meth:`_recoveries`, cleared when a round is
        #: taken, so a round that cannot fold the reset (a later writer's full) is never run again for it alone
        self._reset_round = False
        #: tables whose epoch log was lost, by why: recovered by key (decision 28) before any round folds them
        self._recover: Mapping[str, _OwedRecovery] = MappingProxyType({})
        #: each (table, file) of a table with no scope whose full names a gone part (:meth:`_parts_lost`): logged and
        #: counted once a process, never recovered by key
        self._unscoped_lost: frozenset[tuple[str, str]] = frozenset()
        #: each table's delta files lost (missing or unreadable) that decision 29 handed to a recovery, onto the epoch
        #: whose record named each: never read for the recovery's keys, deleted once it is published; the record's
        #: notes bracket or states name the keys instead (decision 31)
        self._lost: Mapping[str, Mapping[str, str]] = MappingProxyType({})
        #: the epoch log and the change notes, from :meth:`start`: what a lost file's record and keys are read from
        self._changes: EpochChangeReader | None = None
        self._notes: NotedKeysReader | None = None
        #: each table's recovery asks (:meth:`recover_table`): one asked while a recovery of the table runs is owed
        #: again once it ends, since the generation that recovery read may be older than the lost file's epoch
        self._asked: Mapping[str, int] = MappingProxyType({})
        #: each table's current full's bytes, as the last round, rebuild or recovery measured its parts: a read-only
        #: snapshot replaced whole, the full's half of :data:`_VOLUME_BYTES`
        self._full_bytes: Mapping[str, int] = MappingProxyType({})
        #: whether a rebuild may be owed: the next round looks before it folds
        self._recheck = False
        #: whether a table was marked fresh since the last rebuild began
        self._marked = False
        #: how many rebuilds and recoveries published: a count, never a list growing with each
        self.published = 0
        #: the tables a rebuild or a recovery published during the :meth:`start` running, in order; None outside one
        self._starting: tuple[str, ...] | None = None
        #: what a rebuild from L3 is reading now, ``rebuilding from L3: n of m tables read`` or ``publishing ...``, for a copy's
        #: ask (:attr:`rebuilding`); None while none runs. A str replaced whole by the round, its one writer
        self._rebuilding: str | None = None
        #: each table a failed rebuild read whole before it failed, kept for the next try (:class:`_KeptRead`): a
        #: read-only snapshot replaced whole by the round, its one writer
        self._kept_reads: Mapping[str, _KeptRead] = MappingProxyType({})
        #: the commands callers posted that the round has not applied yet, in order: the one thing a caller adds to
        self._inbox: tuple[_Command, ...] = ()
        #: the starts applied whose walk of the epoch log the round runs next (:meth:`_relearn`)
        self._relearning: tuple[_Started, ...] = ()
        #: the tables whose log holds a whole-table reset naming no file (:class:`FilelessResetError`): no commit of
        #: one is queued or folded past it in this holding. Ended by the next holding's start (:meth:`_apply_started`),
        #: whose walk judges the log again from the full (:meth:`_relearn`) and marks again each table whose reset
        #: naming no file is past it.
        #: WHY (dev, 2026-12-09): the mark was never cleared, so one meeting held a table unfolded (commits, confirmed
        #: files and quiet passes skipped) by that process for every later holding until it restarted
        self._fileless: frozenset[str] = frozenset()
        #: the tables held because their log holds a write naming no delta file that no restore wrote and the writer has
        #: not read (:func:`_unread_writes`), each with the first such record's token: also in :attr:`_fileless`, so
        #: held the same way (no commit queued or folded past it, no quiet move), and no recovery by key runs for one
        #: (:meth:`_recoveries`), as each would vouch past the record without reading its rows. Ended, as the fileless
        #: marks are, by the next holding's start, whose walk judges the log again from the full. Read-only, replaced
        #: whole, the owner's
        self._unread: Mapping[str, str] = MappingProxyType({})
        #: each table's position a rebuild from L3 or a new log's first recovery published at in this holding: the
        #: list walk judges writes naming no file past it, before :attr:`_judged_floors` (:meth:`_unread_past_full`).
        #: Kept apart so a reset naming no file is judged as before. Replaced whole; reset by each start
        self._vouched_floors: Mapping[str, tuple[str, int]] = MappingProxyType({})
        #: each table's position the full held every record through when this holding's start judged the log from it
        #: (:meth:`FullTable.floor` of the manifest :meth:`_relearn` read): a whole-table reset naming no file at or below
        #: it is history to the list's walk (:meth:`_fileless_past_full`). Replaced whole; reset by each start
        self._judged_floors: Mapping[str, tuple[str, int]] = MappingProxyType({})
        #: the errors a running writer met (:meth:`_advance_list`) not yet raised by :meth:`wait`, in order: each is
        #: raised once, to whoever waits for the fold next
        self._fileless_heard: tuple[FilelessResetError, ...] = ()
        #: the starts applied not yet answered: each is answered with the tables published once its walk of the log and
        #: its recheck ran (:meth:`_answer_starts`), before any fold round
        self._answers: tuple[asyncio.Future[tuple[str, ...]], ...] = ()
        #: whether the round moves each quiet table's full to the log's head before it ends (:meth:`_advance_quiet`):
        #: after a writer's start, after each fold round, and each quiet pass interval (:meth:`_quiet_passes`)
        self._quiet_due = False
        #: the tables copies asked for since the last quiet pass (:meth:`full_owed`): that pass walks each one's records
        #: past its full's floor for a restored record (:meth:`_restored_past`). Read-only, replaced whole, the owner's
        self._quiet_asked: frozenset[str] = frozenset()
        #: the quiet pass's interval, from the writer's start over a log that reads its newest epochs; None until then
        self._quiet_task: asyncio.Task[None] | None = None
        #: each table's states copies asked to be folded now (:meth:`fold_states`), for the next round, each with the
        #: newest generation asked of it (empty: folded whatever the full holds, :func:`_with_asks`): a read-only
        #: snapshot replaced whole by the owner, each table's own map too
        self._forced: Mapping[str, Mapping[str, str]] = MappingProxyType({})
        #: whether the round that just ended folded only asked states (:meth:`_owned_rounds`, 0.96.6) and left shares
        #: unfolded: the ordinary round of the due states runs next, before any other asked round. Replaced whole by
        #: the owner
        self._due_left = False
        #: the tables the quiet pass asked a fold of their stale states for (:meth:`_advance_quiet`) since the last
        #: commit told or quiet pass interval: never asked again before then, so a fold that could not move a part (a
        #: file outside the round) never loops the round. A frozenset replaced whole by the owner
        self._refolded: frozenset[str] = frozenset()
        #: each table's durable list (:mod:`~threetears.core.collections.delta_list`) as this writer last wrote it:
        #: (incarnation, newest position, the token the list holds every record through). Learned from the volume by
        #: name at the first round of each holding (dropped by :meth:`start`, and for a table whose list refused this
        #: writer's entry: another holding added to it); a read-only snapshot replaced whole by the owner
        self._lists: Mapping[str, tuple[str, int, str]] = MappingProxyType({})
        #: each table's point as the volume holds it (``delta_list``, "How far the walk reached"): the token its list
        #: holds every record through, by its newest entry or by the reach recorded beside it. A list round records a
        #: reach only where :attr:`_lists`' token is past it. A read-only snapshot replaced whole by the owner
        self._reached: Mapping[str, str] = MappingProxyType({})
        #: each table's newest record its list is past by an entry (listed, or inside a gap entry's span), as this writer
        #: wrote it or found it at the list's head: what an ask to remove listed records may reach (plan 2 T7b). A
        #: read-only snapshot replaced whole
        self._listed_newest: Mapping[str, str] = MappingProxyType({})
        #: each table's records the hub was asked to remove from the log, through this token, the ask answered: never
        #: asked again for the same records. A read-only snapshot replaced whole
        self._removal_asked: Mapping[str, str] = MappingProxyType({})
        #: what asks the hub to remove listed records (:meth:`remove_listed_by`); None asks nothing, as before
        self._remover: _ListedRecordsRemover | None = None
        #: the (table, scope) parts copies asked to be cut by run (:meth:`range_part`), for the next round; then those
        #: the running round rewrites; then those a round could not cut (answered ``unranged`` for the writer's life, so
        #: a copy's ask never loops a rewrite). Each a frozenset replaced whole by the owner
        self._ranging: frozenset[tuple[str, str]] = frozenset()
        self._ranging_taken: frozenset[tuple[str, str]] = frozenset()
        self._unrangeable: frozenset[tuple[str, str]] = frozenset()
        #: whether a share folds only once its write committed its state (module docstring, "A share folds only once
        #: its write committed the state")
        self._commit_gated: Final = commit_gated
        #: the column a row's write version is in (:class:`~threetears.interfaces.keyed.keys.CountCut`)
        self._version_column: Final = version_column
        #: the scopes a write still open held pending at the start (its record's pending scopes, not withheld), less
        #: those a commit told has moved since: a read from L3 counts an open write's rows (it is applied again over the
        #: read), so a table read so is vouched only once none of these is its scope (:meth:`_cut_vouched`). A
        #: read-only snapshot replaced whole by the owner
        self._open_scopes: frozenset[str] = frozenset()
        #: each scope's committed bound as the writer last told it (:meth:`settled`) or its start's read of the held
        #: scopes found it: a share of the scope written by a version at or below it folds. One entry a scope held at
        #: the start or moved since, never a row: a read-only snapshot replaced whole by the owner
        self._settled: Mapping[str, int] = MappingProxyType({})
        #: the bound of a scope :attr:`_settled` does not name: every write below the start's version committed each
        #: scope its read found no write holding (0 before a start: nothing counts until told)
        self._settled_floor = 0
        #: each scoped table's scopes the start's read found held and no commit told has moved since: its parts, which
        #: an ungated writer may have built, count under the rule once it is empty. None: not known (no start yet, or
        #: rebuilt or recovered from L3 since, whose reads do not apply the rule): never gated until a start finds it
        #: clear. A read-only snapshot replaced whole by the owner
        self._unvouched: Mapping[str, frozenset[str] | None] = MappingProxyType(dict.fromkeys(self.tables))
        #: whether a commit told settled a scope a share waits on since the last round began: the next round runs for
        #: it, so a share released folds without waiting for the next commit
        self._released = False
        #: the writer's record of the held scopes as the last start read it, and where it reads it (a gated fold's;
        #: None before a start): a re-read of a withheld state's part counts only if the record still holds that state
        #: as it did then (:meth:`_unmoved`). One row a pending mark (372 on reports' dev, 2026-12-13), never a scope
        #: no write holds
        self._held_at_start: EpochSnapshot | None = None
        self._scopes: _HeldScopes | None = None
        #: the scopes the last start found held that no write ever finished (``committed_bounds`` answers no bound): a
        #: read under the cut would count none of their committed rows, so their parts are never re-read
        self._unbounded: frozenset[str] = frozenset()
        #: each table's withheld states a gated start's re-read has replaced from L3 so far, not yet counted: counted
        #: once every one is read and the writer's record still holds each as the start found it (:meth:`_unmoved`).
        #: One entry a table, a few states each; a read-only snapshot replaced whole by the owner
        self._reread: Mapping[str, frozenset[str]] = MappingProxyType({})

    @property
    def unfolded(self) -> frozenset[str]:
        """the delta files told (or re-learned) and not folded yet, for a status line and the tests.

        :return: the files, under the root
        :rtype: frozenset[str]
        """
        posted = frozenset(
            file
            for command in self._inbox
            if isinstance(command, _Told)
            for table, file in command.files.items()
            if table in self.tables
        )
        return self._told() | posted

    def _told(self) -> frozenset[str]:
        """the delta files the owner holds unfolded: queued, in the round running, or in shares not folded yet.

        :return: the files, under the root
        :rtype: frozenset[str]
        """
        return frozenset(file for _, file, _ in (*self._queued, *self._taken)) | frozenset(
            share[2] for share in self._pending
        )

    def _folded_below(self) -> int | None:
        """the write version below which a full this fold publishes now claims every delta file folded, but those it
        lists open (decision 53): the oldest write the writer still had open (begun, not committed) or a commit in
        flight of, as the newest commit told said; past the writer's term (the newest write told) when none was. Every
        commit of an older write has ended: told (so held unfolded, and listed open, until folded), or never landed (an
        orphan, no change to hold). A write begun since the newest told is past the term: never claimed. A writer's
        start holds its own write open until a commit told says otherwise. None before a start or a commit: nothing is
        claimed.

        :return: the version, or None
        :rtype: int | None
        """
        if self._term is None:
            return None
        return self._term + 1 if self._in_flight_from is None else min(self._term + 1, self._in_flight_from)

    def _open_files(self, table: str, *, covered: frozenset[str] = frozenset()) -> tuple[str, ...]:
        """the delta files of ``table`` a full published now does not hold (decision 53's ``open``): queued, in the
        round running, in shares not folded yet, waiting for the writer to confirm them, or saved by this process for a
        commit not yet ended; but ``covered``, which the publish holds (a rebuild's or a recovery's, told before its
        generation was read).

        :param table: the table
        :ptype table: str
        :param covered: the files the publish holds
        :ptype covered: frozenset[str]
        :return: the files, sorted
        :rtype: tuple[str, ...]
        """
        held = {file for name, file, _ in (*self._queued, *self._taken) if name == table}
        held |= {share[2] for share in self._pending if share[0] == table}
        held |= self._outside_round(table)
        return tuple(sorted(held - covered))

    def _outside_round(self, table: str) -> set[str]:
        """the delta files of ``table`` a full does not hold that no round carries: waiting for the writer to confirm
        them, or saved by this process for a commit not yet ended.

        :param table: the table
        :ptype table: str
        :return: the files
        :rtype: set[str]
        """
        held = {item.file for item in self._unconfirmed if item.table == table}
        held |= {file for file in OWN_DELTA_SAVES.in_flight if file.startswith(f"{table}/")}
        return held

    def _measure(self) -> None:
        """set the unfolded gauges of every folded table from the fold's bookkeeping: the files queued, in the round
        running and held in shares not folded yet, and the bytes of those shares. Called wherever that bookkeeping
        changes; a dict walk of what the fold already holds, no file read.

        :return: nothing
        :rtype: None
        """
        files: dict[str, set[str]] = {name: set() for name in self.tables}
        sizes: dict[str, int] = dict.fromkeys(self.tables, 0)
        for table, file, _ in (*self._queued, *self._taken):
            files.setdefault(table, set()).add(file)
        for table, _, file, _, size in self._pending:
            files.setdefault(table, set()).add(file)
            sizes[table] = sizes.get(table, 0) + size
        gate = self._gate()
        waiting: Counter[str] = Counter()
        if gate is not None:
            waiting.update(share[0] for share in _waiting_shares(self._pending, gate[0], dict(gate[1])))
        for table in self.tables:
            if gate is not None:
                _WAITING_SHARES.labels(table=table).set(waiting[table])
            _UNFOLDED_FILES.labels(table=table).set(len(files[table]))
            _UNFOLDED_BYTES.labels(table=table).set(sizes[table])
            full = self._full_bytes.get(table)
            if full is not None:
                _VOLUME_BYTES.labels(table=table).set(full + sizes[table])
        _QUEUED.set(len(self._queued))

    def _measured_fulls(self, full_bytes: Sequence[tuple[str, int]]) -> None:
        """keep the full's bytes per table a worker answered, and set the volume gauge from them.

        :param full_bytes: each table's ``(table, bytes of its current full's parts)``, from the worker
        :ptype full_bytes: Sequence[tuple[str, int]]
        :return: nothing
        :rtype: None
        """
        if full_bytes:
            self._full_bytes = MappingProxyType({**self._full_bytes, **dict(full_bytes)})
        self._measure()

    def committed(
        self,
        files: Mapping[str, str],
        generations: Mapping[str, str],
        *,
        version: int,
        in_flight_from: int | None,
    ) -> None:
        """note a commit's delta files and start a round of folds in the background; never waits, never raises for
        a fold. Call it after the commit, on the event loop.

        :param files: table -> its delta file, as the commit's transaction names them
            (:attr:`~threetears.core.collections.caller_transaction.CallerTransaction.delta_files`)
        :ptype files: Mapping[str, str]
        :param generations: table -> the generation token the commit's advance wrote: the version a part folded past
            the file is current to
        :ptype generations: Mapping[str, str]
        :param version: the write's version (:meth:`~threetears.core.collections.scope_epochs.ScopeEpochs.begin`),
            taken under the write lease: the writer's term (module docstring). A writer of lanes (``ScopeEpochs``'
            "Lanes") passes the commit epoch :meth:`~threetears.core.collections.scope_epochs.ScopeEpochs.commit`
            answers: its own version unless another lane began since, and only ever higher commit after commit, so a
            lane committing after a later-begun one never publishes an older term
        :ptype version: int
        :param in_flight_from: the oldest write version the writer may still save a delta file for: a write still open
            (begun with ``ScopeEpochs.begin``, not yet committed; this commit's own while its write goes on) or a
            commit in flight; None when no write is open. With lanes, the oldest of any lane:
            :attr:`~threetears.core.collections.scope_epochs.ScopeEpochs.in_flight_from`, so one lane's open write is
            never claimed by a full the other lane's commit publishes. A full the fold publishes claims every delta file below it
            (or past ``version`` when None) folded but those it lists open (decision 53), so a file a write may still
            save is never claimed: a recovery reads it, a fold that deletes never takes it. A version, never a time: no clock is compared (the volume's is not the writer's).
            Required, no default: a writer that left it out would have a file of a commit still in flight claimed
            covered, so a consumer must say it at the call
        :ptype in_flight_from: int | None
        :return: nothing
        :rtype: None
        """
        self._post(
            _Told(
                files=MappingProxyType(dict(files)),
                generations=MappingProxyType(dict(generations)),
                version=version,
                in_flight_from=in_flight_from,
            )
        )

    def _apply_told(self, told: _Told) -> None:
        """the owner's part of :meth:`committed`: queue the commit's files, each once (a restarted writer's walk of the
        log may have queued it already, in its place among the older ones), and take its term.

        :param told: the commit
        :ptype told: _Told
        :return: nothing
        :rtype: None
        """
        held = self._told()
        for table, file in told.files.items():
            if table not in self.tables:
                if table not in self._unfolded_warned:
                    self._unfolded_warned = self._unfolded_warned | {table}
                    log.warning(
                        "a commit named a delta file of a table the writer does not fold; its files are never folded "
                        "or deleted",
                        extra={"extra_data": {"table": table, "file": file}},
                    )
                continue
            if table in self._fileless:
                if table not in self._unread:  # a hold at an unread write was said once, at ERROR (_hold_unread)
                    log.error(
                        "a commit of a table whose epoch log holds a reset naming no file is not folded: nothing is "
                        "folded past that reset",
                        extra={"extra_data": {"table": table, "file": file}},
                    )
                continue
            token = told.generations.get(table)
            if token is None or split_generation_token(token) is None:
                _ROUNDS.labels(outcome="no_generation").inc()
                log.error(
                    "a commit's delta file came with no generation to version a part by; it is not folded",
                    extra={"extra_data": {"table": table, "file": file, "generation": token}},
                )
                continue
            if file in held:
                continue  # re-learned from the epoch log first, in commit order
            self._queued = (*self._queued, (table, file, token))
        self._term = told.version if self._term is None else max(self._term, told.version)
        self._in_flight_from = told.in_flight_from

    def settled(self, epochs: Mapping[str, int]) -> None:
        """note a commit's moved scopes and their commit epoch: a commit-gated fold then folds each share of those
        scopes written at or below it (module docstring, "A share folds only once its write committed the state").
        Never waits, never raises; call it on the event loop after each ``ScopeEpochs.commit`` returns, every lane's,
        with the scopes that commit moved (never those it withheld). An abandon tells nothing: a dead write's shares
        wait until a later write's commit moves their state. A fold not gated ignores it.

        :param epochs: each scope the commit moved -> the commit epoch ``ScopeEpochs.commit`` answered
        :ptype epochs: Mapping[str, int]
        :return: nothing
        :rtype: None
        """
        if self._commit_gated and epochs:
            self._post(_Settled(epochs=MappingProxyType(dict(epochs))))

    def _apply_settled(self, settled: _Settled) -> None:
        """the owner's part of :meth:`settled`: raise each moved scope's bound, count it toward its tables' parts
        (:attr:`_unvouched`), and run a round when a share waits on one of them.

        :param settled: the commit's moved scopes
        :ptype settled: _Settled
        :return: nothing
        :rtype: None
        """
        floor = self._settled_floor
        self._settled = with_entries(
            self._settled,
            {scope: max(self._settled.get(scope, floor), epoch) for scope, epoch in settled.epochs.items()},
        )
        moved = frozenset(settled.epochs)
        self._open_scopes = self._open_scopes - moved
        self._unvouched = MappingProxyType(
            {table: None if held is None else held - moved for table, held in self._unvouched.items()}
        )
        if any(share[1] in moved for share in self._pending):
            self._released = True

    def _gate(self) -> tuple[int, tuple[tuple[str, int], ...], tuple[str, ...]] | None:
        """what a round judges shares by (:func:`_waiting_shares`) and which tables it may call gated, as plain data
        for the worker: the floor, each scope's bound, the tables whose parts count; None for a fold not gated.

        :return: the gate, or None
        :rtype: tuple | None
        """
        if not self._commit_gated:
            return None
        vouched = tuple(sorted(table for table, held in self._unvouched.items() if held is not None and not held))
        return self._settled_floor, tuple(sorted(self._settled.items())), vouched

    def _count_cuts(self, names: Collection[str]) -> Mapping[str, CountCut]:
        """the count cut each of ``names`` is read from L3 under (module docstring, "The reads from L3 obey the rule
        too"): a commit-gated fold's, of a scoped table holding :attr:`_version_column`, once a start learned the held
        scopes. Each scope's bound as :attr:`_settled` names it, else the floor; the writes still open (from
        :meth:`_folded_below`) count. Empty for a fold not gated. Plain data: one entry a held or settled scope of the
        table (372 on reports' dev, 2026-12-13).

        :param names: the tables about to be read
        :ptype names: Collection[str]
        :return: each table read under a cut -> its cut
        :rtype: Mapping[str, CountCut]
        """
        if not self._commit_gated or self._term is None:
            return MappingProxyType({})
        cuts: dict[str, CountCut] = {}
        for name in names:
            table = self.tables[name]
            if table.scope is None or self._version_column not in dict(table.kinds):
                continue
            column, prefix = table.scope
            cuts[name] = CountCut(
                column=column,
                version=self._version_column,
                floor=self._settled_floor,
                bounds=tuple(
                    sorted(
                        (scope.removeprefix(prefix), bound)
                        for scope, bound in self._settled.items()
                        if scope.startswith(prefix)
                    )
                ),
                open_from=self._folded_below(),
            )
        return MappingProxyType(cuts)

    def _cut_vouched(self, name: str, cut: CountCut | None) -> frozenset[str] | None:
        """the scopes of ``name`` a read from L3 under ``cut`` may hold rows of a write that has not committed them:
        the writes still open when it read (:attr:`_open_scopes` of the start's, and each share told of a version at or
        past ``cut.open_from`` that its scope's bound has not reached). None when it cannot say: no cut, or a file of an
        open write is told and not yet shared among its states. Empty: every part it built holds only committed rows.

        WHY the open writes' rows count at all: a commit landing during a read is in the rows read and applied again
        over them (module docstring, "The rebuild from L3"); leaving them out, the files told before the generation
        would be claimed by the rebuilt full without their rows. Their scopes stay unvouched until a commit told moves
        them, as a start's held scopes do.

        Not seen: a data transaction of a write this fold was never told of that lands during the read and is told
        after the publish (the writer tells each one as it commits, so the window is that one tell).

        :param name: the table read
        :ptype name: str
        :param cut: its cut, or None
        :ptype cut: CountCut | None
        :return: the scopes, or None
        :rtype: frozenset[str] | None
        """
        if cut is None or cut.open_from is None:
            return None
        table = self.tables[name]
        assert table.scope is not None  # noqa: S101 -- a cut is made only for a scoped table
        prefix = table.scope[1]
        if any(
            table_name == name and ((version := delta_file_version(file)) is None or version >= cut.open_from)
            for table_name, file, _ in (*self._queued, *self._taken)
        ):
            return None
        open_shares = {
            share[1]
            for share in self._pending
            if share[0] == name
            and share[1] is not None
            and (version := delta_file_version(share[2])) is not None
            and version >= cut.open_from
            and version > self._settled.get(share[1], self._settled_floor)
        }
        return frozenset(scope for scope in self._open_scopes | open_shares if scope.startswith(prefix))

    async def start(
        self,
        l3: Any,
        generations: GenerationSource,
        *,
        changes: EpochChangeReader,
        version: int,
        page_size: int = DEFAULT_PAGE_SIZE,
        notes: NotedKeysReader | None = None,
        holding: int | None = None,
        scopes: _HeldScopes | None = None,
    ) -> tuple[str, ...]:
        """the writer's start: re-learn from the epoch log the delta files not yet folded (module docstring, "A
        restarted writer re-learns"), then rebuild from L3, once, each folded table the current full on the volume
        lacks (no full at all: a lost volume or a new environment; or one without the table), and recover by key each
        whose log was lost (module docstring, "A lost log"), publishing them at ``version``. Answered as soon as that
        part is done: the states already due, a copy's asked states and the quiet pass fold after it returns, in the
        rounds that run behind every commit, never with the start's caller waiting on them.
        Call it after taking the write lease and beginning the first write, before that write's commit is told to
        :meth:`committed`. Kept for the rebuilds a later round owes (:meth:`start_fresh`, a table with no generation
        yet).

        :param l3: the writer's L3, read whole once for each table rebuilt (the rail's proxy, or a pool)
        :ptype l3: Any
        :param generations: the writer's generation source: each table's generation is read before its rows, the
            version its parts are current to
        :ptype generations: GenerationSource
        :param changes: the NATS epoch log, as a copy reads it: each table's records since its full's parts name the
            delta files not folded yet (decision 24); never L3, never a listing of the volume
        :ptype changes: EpochChangeReader
        :param version: the write's version (:meth:`~threetears.core.collections.scope_epochs.ScopeEpochs.begin`),
            taken under the write lease: the writer's term
        :ptype version: int
        :param page_size: rows a page of the read holds
        :ptype page_size: int
        :param notes: the change notes' reader, which names a lost file's keys while its bracket is covered (decision
            31); None takes ``l3`` when it reads notes (the rail's proxy: the broker's ``l3.noted_keys``)
        :ptype notes: NotedKeysReader | None
        :param holding: this holding of the write lease, a number every later holding's is above (``HeldLease.holding``,
            ``CoalescedRun.holding``; decision 61): claimed on the volume before any round of it, and handed to every
            round, so a round of an older holding still running (in this process or another pod) at the same term
            publishes nothing and deletes nothing. None fences by term alone, as before (the expand step)
        :ptype holding: int | None
        :param scopes: the writer's epochs (``ScopeEpochs``), required by a commit-gated fold: its record of the scopes
            held pending is read here, by key (``ScopeEpochs.held``: the pending rows and each held scope's own row,
            never a scope no write holds), and each held scope's shares wait above the newest write that finished it
            (module docstring, "A share folds only once its write committed the state"); ignored by a fold not gated
        :ptype scopes: _HeldScopes | None
        :return: the tables rebuilt or recovered and published, in order; empty when the full held every one and every
            log was whole (or this writer's term is no longer the highest, or a read failed: logged and counted,
            retried after the recheck's own doubling wait)
        :rtype: tuple[str, ...]
        :raises ValueError: when ``page_size`` is under one, or a table names no column types (``FoldedTable.of``)
        :raises GenerationUnavailableError: when the epoch log cannot be read: a fold without the deltas it would
            not know of would publish parts lacking their rows, so the writer's start fails and is tried again
        :raises OSError: when the volume fails the holding's claim: an unclaimed holding cannot fence an older one's
            rounds, so the start fails and is tried again
        :raises ValueError: also when a commit-gated fold is started with no ``scopes``: it could not tell which
            re-learned shares a dead write left
        """
        if page_size < 1:
            raise ValueError("page_size must be at least one")
        if self._commit_gated and scopes is None:
            raise ValueError(
                "a commit-gated fold's start needs the writer's epochs (scopes=ScopeEpochs): without its record of the "
                "held scopes it cannot tell a dead write's shares from a committed one's"
            )
        if holding is not None:
            # before anything of this holding is posted: from here on a round of an older holding at this term is
            # refused its publish and its clean-up. Why (decision 61): in a cobalt dev replay two pods' rounds at term
            # 5557 each published over the other's full and each one's clean-up deleted the other's unpublished parts
            await asyncio.to_thread(claim_holding, self.root, term=version, holding=holding)
        for table in self.tables.values():
            _table_types(table)  # refuses a table it could not read
        running = self._round is not None and not self._round.done()
        if running and self._round_term is not None and self._round_term < version:
            # this process's own round of an older holding: a newer writer wrote since, so it is stale (its publish
            # is refused or never read); a session's start never waits on it. Its files go back to the queue
            await self._cut("new_term")
        # read before the start is posted, so the round's walk of the log judges every re-learned share by it. IO, by
        # key: the pending rows and each held scope's own row (dev 2026-12-13: 372 withheld marks among every state's)
        held = await scopes.held() if self._commit_gated and scopes is not None else None
        answer: asyncio.Future[tuple[str, ...]] = asyncio.get_running_loop().create_future()
        self._post(
            _Started(
                reader=_Reader(l3=l3, generations=generations, page_size=page_size),
                changes=changes,
                notes=notes if notes is not None else l3 if isinstance(l3, NotedKeysReader) else None,
                version=version,
                answer=answer,
                holding=holding,
                held=held,
                scopes=scopes if held is not None else None,
            )
        )
        return await answer

    def _apply_started(self, started: _Started) -> None:
        """the owner's part of :meth:`start`: how L3 and the log are read, the term, a rebuild looked for, and the walk
        of the log owed before the round's next fold.

        :param started: the start
        :ptype started: _Started
        :return: nothing
        :rtype: None
        """
        self._reader = started.reader
        self._changes = started.changes
        self._notes = started.notes
        self._term = started.version if self._term is None else max(self._term, started.version)
        if started.holding is not None:
            self._holding = started.holding if self._holding is None else max(self._holding, started.holding)
        # a holding's fileless marks end with it, and the floors the list judges resets naming no file by are this
        # start's own: its walk judges the log again from the full (_relearn). Within the existing begin, no timer
        self._fileless = frozenset()
        self._unread = MappingProxyType({})
        self._vouched_floors = MappingProxyType({})
        self._judged_floors = MappingProxyType({})
        # every table's owed files on the volume are looked at again by the quiet pass the rounds run right after this
        # start (_place_owed_left): another holding may have left some since
        self._owed_looked = MappingProxyType({})
        # each table's list as this writer last wrote it, and its point, end with the holding too: another holding
        # (another pod on the volume) may have added to the list since, so each table's head is read again from the
        # volume by name at its first list round of this holding (_advance_list). Cost: one head read (and one reach
        # read) by name per table per holding, none on any other round. WHY (dev, two pods on one volume): a pod kept
        # its position 207 across holdings while the other pod's holding listed 208, then a reset rolled the table's
        # older records out of the log; the pod's walk from 207 found the reset alone and numbered it 208, the list
        # refused it, and the same refusal came back 21 rounds on 3 tables, their lists never growing, until restart
        self._lists = MappingProxyType({})
        self._reached = MappingProxyType({})
        # the start is called within the write it began: that write is open until a commit told says otherwise
        self._in_flight_from = (
            started.version if self._in_flight_from is None else min(self._in_flight_from, started.version)
        )
        if started.held is not None:
            self._learn_held(started.held, started.version)
            self._scopes = started.scopes
        self._recheck = True
        if self._starting is None:
            self._starting = ()
        self._relearning = (*self._relearning, started)
        self._answers = (*self._answers, started.answer)
        self._quiet_due = True
        if isinstance(started.changes, EpochLogNewest) and (self._quiet_task is None or self._quiet_task.done()):
            self._quiet_task = asyncio.get_running_loop().create_task(
                self._quiet_passes(started.changes), name="delta folds quiet passes"
            )

    def _learn_held(self, held: EpochSnapshot, version: int) -> None:
        """a start's read of the held scopes, as the bounds the rounds judge shares by: every write below ``version``
        committed each scope no write holds (the floor), and each held scope's bound is the newest write that finished
        it (:func:`~threetears.core.collections.complete_copy.committed_bounds`, the copy's own rule under a write in
        progress; a scope it cannot bound waits for a commit told). Each scoped table's held scopes are what its parts
        wait on to count under the rule (:attr:`_unvouched`). Replaces what an earlier start of this process learned.

        :param held: the writer's record of the held scopes (``ScopeEpochs.held``)
        :ptype held: EpochSnapshot
        :param version: the start's version: the write it began
        :ptype version: int
        :return: nothing
        :rtype: None
        """
        stamp = Unsettled(
            reason="a writer's fold start",
            epochs=held.epochs,
            pending=held.pending,
            version=held.version,
            holders=held.holders,
            lane_epochs=held.lane_epochs,
            writes=held.writes,
            laned=bool(held.lanes),
            withheld=held.withheld,
        )
        bounds = committed_bounds(stamp)
        self._held_at_start = held
        self._reread = MappingProxyType({})
        self._unbounded = frozenset(
            str(scope)
            for scope, bound in zip(bounds.column("scope").to_pylist(), bounds.column("bound").to_pylist(), strict=True)
            if bound is None
        )
        # one entry a held scope (372 on dev, 2026-12-13), as the read-only map the rounds are handed
        self._settled = MappingProxyType(
            {
                str(scope): 0 if bound is None else int(bound)
                for scope, bound in zip(
                    bounds.column("scope").to_pylist(), bounds.column("bound").to_pylist(), strict=True
                )
            }
        )
        self._settled_floor = version - 1
        # the start's own write, and any other write in progress, holds its scopes pending, not withheld: rows of those
        # a read from L3 counts (CountCut.open_from)
        self._open_scopes = frozenset(held.pending - held.withheld)
        self._unvouched = MappingProxyType(
            {
                name: None
                if table.scope is None
                else frozenset(scope for scope in held.pending if scope.startswith(table.scope[1]))
                for name, table in self.tables.items()
            }
        )
        if held.pending:
            log.info(
                "a commit-gated fold started with scopes held: their shares above the newest write that finished each "
                "wait for a commit to move them",
                extra={
                    "extra_data": {
                        "version": version,
                        "held": len(held.pending),
                        "withheld": len(held.withheld),
                        "first": sorted(held.pending)[:10],
                    }
                },
            )

    async def _relearn(self, generations: GenerationSource, changes: EpochChangeReader) -> None:
        """queue, as commits told, each delta file the epoch log names since each table's oldest part (module
        docstring, "A restarted writer re-learns"); a table whose log was lost is owed a recovery instead.

        :param generations: the writer's generation source: how far each table's log reaches
        :ptype generations: GenerationSource
        :param changes: the epoch log
        :ptype changes: EpochChangeReader
        :return: nothing
        :rtype: None
        :raises GenerationUnavailableError: when the log cannot be read
        """
        current = await acurrent_full_manifest(self.root)
        if current is None or self._term is None or current.term > self._term:
            return  # no full to continue (the rebuild publishes one), or a later writer's
        # the owner's own queue, which nothing else changes across the walk's awaits: a commit told meanwhile waits
        # in the inbox and is applied after the walk, once (:meth:`_apply_told`)
        told = self._told()
        for name in sorted(self.tables):
            entry = current.tables.get(name)
            if entry is None or name in self._fresh or name in self._recover:
                continue  # rebuilt or recovered before any round: its parts are then current to L3, no delta owed
            other = other_columns_parts(entry, self.tables[name].kinds)
            if other:
                # a newer table list changed the table's columns in place (the hub adds a column with no recreate and
                # no reset record): its parts hold the old columns, so it starts fresh, never folded onto them
                self._owe_fresh(
                    name,
                    "schema_change",
                    detail=f"{len(other)} parts over other columns than the schema ({other[0].fingerprint})",
                )
                continue
            try:
                now = await generations.current(name)
            except (
                GenerationUnavailableError
            ):  # NOSILENT: never written since its store was made; the round of its first commit looks
                continue
            held, at = entry.floor(), split_generation_token(now)
            if held is None or at is None:
                continue
            if held[0] != at[0]:
                self._owe_recovery(
                    name, "new_incarnation", detail=f"the full is of incarnation {held[0]}, the log of {at[0]}"
                )
                continue
            low = held[1]
            # the floor this start judges the log from: every record at or below it the full already holds
            self._judged_floors = with_entry(self._judged_floors, name, held)
            if at[1] <= low:
                # nothing to re-learn; a full whose floor the log's retention passed is recovered by the quiet pass the
                # rounds run right after the start is answered (_advance_quiet), never left for a copy to wait on
                continue
            walk = await changes.changes_after(name, f"{held[0]}:{low}", now)
            fileless = _fileless_reset(walk.changes)
            if fileless is not None:
                # a reset naming neither its change file nor an owed one: every reset names its file since this release,
                # so this one cannot be folded. Its old answer, a rebuild from L3, is deleted (owner, 2026-12-03): the
                # start fails, nothing folded past the record, nothing read. A reset naming its file (the clear, then
                # its rows; or the hub's owed clear) is re-learned below as any commit's and folded over the old parts
                raise self._met_fileless(name, fileless)
            # a write naming no file that no restore wrote (_unread_writes; quiet-time cleanup's own delete is none, as
            # the copies' catch-up reads it): the delta files may not hold its rows, and the recovery by key reads only
            # what they name, so it would publish past the record holding the old values (owner, 2026-12-14). The full
            # stays where it is, said and counted, the table late until the record is gone, never wrong. Judged before
            # an incomplete walk, whose recovery would vouch past it the same way
            unread = _unread_writes(walk.changes)
            if unread:
                self._hold_unread(name, unread, by="the writer's start")
                continue
            # a log restore's own record names no file by design (EpochChange.restored): its window is vouched for by
            # the recovery owed here. THE RULE THIS RELIES ON (as _recover_table's): the recovery vouches past it, from
            # the delta files the full does not cover alone, ONLY because every committed row of a delta-file table has
            # its delta file saved before its commit (decision 11), or arrived by a reset (owed a fresh start above).
            # Pinned by test_delta_fold.py::test_a_lost_log_is_recovered_from_the_leftover_files_keys_read_from_l3_by_key
            restored = [change.token for change in walk.changes if change.restored]
            listed = ""
            if not walk.complete and not restored:
                # the log no longer holds the span past the floor (its retention passed it, or listed records left it):
                # the durable list from the floor says what is there (delta_list_past). Every record past the floor
                # quiet-time cleanup's own: nothing to re-learn and nothing lost, so no recovery; the quiet pass the
                # rounds run right after the start moves the full to the log's head (_advance_quiet). WHY (2026-12-16
                # cobalt dev: lsf_projections' floor :942421 stuck, 38,180 cleanup entries past it, the log aged past
                # it): the lost-log recovery owed here refused the hub's owed reset file below the floor every try, 7
                # refusals in 3 minutes. A list that cannot cover the span, or names a write, owes the recovery below
                past = await self._list_past(changes, name, f"{held[0]}:{low}", now)
                if past.complete and past.written is None:
                    log.info(
                        "a restarted writer found only quiet-time cleanup's records past a table's full in its delta "
                        "list, past where the epoch log reaches: nothing to re-learn, no recovery owed",
                        extra={
                            "extra_data": {
                                "table": name,
                                "since": f"{held[0]}:{low}",
                                "upto": now,
                                "first_missing": walk.first_missing,
                                "blocks_read": past.blocks_read,
                            }
                        },
                    )
                    continue
                listed = f", the list: {past.reason}" if not past.complete else f", the list: a write at {past.written}"
            if not walk.complete or restored:
                self._owe_recovery(
                    name,
                    "log_lost",
                    detail=f"first missing {walk.first_missing}, restored records {restored[:5]}{listed}",
                )
                continue
            # an owed file (written by its owner, this writer): written now when a confirmer is set, before the walk is
            # judged, so the start applies it as any file; else set aside below until it is written (no rebuild owed)
            try:
                await self._confirm_owed(name, walk.changes)
            except Exception as error:  # prawduct:allow prawduct/broad-except -- an owed file not written now stays set aside; the list's walk writes it next round
                contain(error, log=log, what="the writer's start could not write an owed delta file; set aside")
            owed = [
                change.delta_file
                for change in walk.changes
                if change.delta_file_owed is not None and change.delta_file is not None
            ]
            # each placed by its record, deleted once the fulls' floors and every copy are past it (_delete_covered)
            self._place_owed(
                {
                    change.delta_file: change.token
                    for change in walk.changes
                    if change.delta_file_owed is not None and change.delta_file is not None
                }
            )
            owed_waiting = set(await asyncio.to_thread(_not_confirmed, self.root, name, owed)) if owed else set()
            keys_only = [
                change.token
                for change in walk.changes
                if change.delta_file_keys_only and change.delta_file not in owed_waiting
            ]
            if keys_only:
                # a keys-only file (lost-write recovery's, a log restore's) names keys without their rows: never folded
                # as rows (its columns but the key are null). The recovery by key reads the keys it names (and every
                # other file the full does not cover) and their current rows from L3 by key, a read the size of the
                # change, then folds them (decision 28's path, the same keyed read: read_keyed_arrow)
                self._owe_recovery(name, "keys_only_file", detail=f"records naming a keys-only file {keys_only[:5]}")
                continue
            files: dict[str, str] = {}
            newest: dict[str, EpochChange] = {}
            reset_at = _last_reset(walk.changes)
            for index, change in enumerate(walk.changes):
                if change.cleanup:
                    # quiet-time cleanup's own delete: it names no file and moves no row the full holds, so nothing of
                    # it is re-learned (EpochChange.cleanup)
                    continue
                if change.delta_file is None and index < reset_at:
                    # a write naming no file before a reset of the table: the reset cleared every row it wrote, and
                    # the reset names its file (a fileless one fails the start above), so nothing of it is re-learned
                    continue
                assert change.delta_file is not None  # noqa: S101 -- refused above
                files[change.delta_file] = change.token  # a commit of several records: its newest
                newest[change.delta_file] = change
            # a failed load request's file, named unconfirmed, is folded only once the writer has confirmed it from L3
            # (ruling C): one not confirmed yet is left out here, and told to the fold when a copy's ask confirms it.
            # Judged by the file's newest record: a load's intent record that the hub's confirmed record superseded is
            # folded at that record, as any whole load's
            unconfirmed = [file for file, change in newest.items() if change.delta_file_unconfirmed]
            if unconfirmed:
                waiting = await asyncio.to_thread(_not_confirmed, self.root, name, unconfirmed)
                # a stopped load whose newest record says nothing of it landed (none committed, no COMMIT in doubt;
                # 2026-12-03) changed no row: never folded (its file holds rows L3 never
                # took) and never waited for, so no full lists it open, no state is held back for it and no recovery
                # reads it. Confirmed empty already (the writer's answer to an ask), it is folded below as any
                # confirmed file, holding nothing; confirmed after this, it is never folded, only doomed at its
                # record's epoch (_doom_landed_nothing; delta_recreate's "A stopped load known to have landed nothing")
                # or whose record saying so this process heard already, past the generation the walk read (a writer
                # restarted while the load still ran; its registry heard the hub's record of the stop meanwhile).
                # Doomed at that record's epoch, as a file heard so in steady state is: deleted, whatever the retention
                # (the ruling in _doom), only once every copy is past the record (decision 54). Why: left out and never doomed, no path ever
                # deleted it (the orphan sweep is ruled out, as _doom_landed_nothing says), so each writer restart
                # during a stopped load left its file on the volume for ever
                heard = OWN_DELTA_SAVES.records_landed_nothing
                stopped: dict[str, str] = {}
                for file in waiting:
                    said = _heard_landed_nothing_at(heard, file, newest[file].token)
                    if said is None and _landed_nothing(newest[file]):
                        said = newest[file].token
                    if said is not None:
                        stopped[file] = said
                landed_nothing = [file for file in waiting if file in stopped]
                if landed_nothing:
                    self._doom(tuple(sorted(landed_nothing)), stopped, landed_nothing=True)
                    log.warning(
                        "a restarted writer left out stopped load requests' files whose records say nothing of them "
                        "landed: nothing of them is folded and nothing waits for them; each is deleted once every "
                        "copy is past its record",
                        extra={
                            "extra_data": {
                                "table": name,
                                "files": landed_nothing[:20],
                                "count": len(landed_nothing),
                                "retention": self.retention,
                            }
                        },
                    )
                    files = {file: token for file, token in files.items() if file not in landed_nothing}
                    waiting = [file for file in waiting if file not in landed_nothing]
                if waiting:
                    log.warning(
                        "a restarted writer left out failed load requests' files not yet confirmed from L3: each is "
                        "folded once a copy's ask confirms it",
                        extra={"extra_data": {"table": name, "files": waiting[:20], "count": len(waiting)}},
                    )
                files = {file: token for file, token in files.items() if file not in waiting}
                # listed open by every full until confirmed (decision 53): never folded, so never claimed covered
                held_waiting = {(item.table, item.file) for item in self._unconfirmed}
                self._unconfirmed = (
                    *self._unconfirmed,
                    *(
                        _Unconfirmed(table=name, file=file, held_at=newest[file].token)
                        for file in waiting
                        if (name, file) not in held_waiting
                    ),
                )
            present = await asyncio.to_thread(files_on_volume, self.root, list(files))
            # a file gone was covered by a published full and deleted by a fold that deletes (nothing else deletes a
            # committed delta)
            learned = [(name, file, files[file]) for file in present if file not in told]
            self._queued = (*self._queued, *learned)
            self._measure()
            _RELEARNED.labels(table=name).inc(len(learned))
            log.info(
                "a restarted writer re-learned its unfolded delta files from the epoch log",
                extra={
                    "extra_data": {
                        "table": name,
                        "since": f"{held[0]}:{low}",
                        "upto": now,
                        "records": len(walk.changes),
                        "files": len(learned),
                        "gone": len(files) - len(present),
                    }
                },
            )
        # after the walk, so the files it queued are the recovery's known ones (covered by its read, never folded
        # after it), and a recovery the walk owed carries the re-read with it
        self._owe_rereads(current)

    def _owe_rereads(self, current: FullManifest) -> None:
        """owe each table a gated start cannot trust the re-read of its withheld states' parts (module docstring, "A
        gated start re-reads the parts it cannot trust"): a table of ``current`` not flagged ``commit_gated``, holding
        the write version column, with scopes the start found withheld and no commit told has moved since. Those
        states alone, each read from L3 by state under the count cut and its part replaced whole by the recovery by key
        (``unvouched``), one state a pass. A table flagged, owed a rebuild, or with no state withheld is left as it is
        and read not at all. A withheld state the start could not bound (:attr:`_unbounded`), or a table without the
        version column (no cut to read it under), is never re-read: it stays unvouched, so a copy refuses the table,
        loudly, until a commit moves the state.

        :param current: the full the start found
        :ptype current: FullManifest
        :return: nothing
        :rtype: None
        """
        if not self._commit_gated or self._held_at_start is None:
            return
        withheld = self._held_at_start.withheld
        for name, table in sorted(self.tables.items()):
            entry = current.tables.get(name)
            held = self._unvouched.get(name)
            if entry is None or entry.commit_gated or held is None or name in self._fresh or table.scope is None:
                continue
            states = held & withheld
            if not states:
                continue
            readable = self._version_column in dict(table.kinds)
            unbounded = states & self._unbounded if readable else states
            if unbounded:
                log.warning(
                    "a gated start leaves withheld states' parts an ungated writer built unvouched: they cannot be "
                    "re-read under the committed-only rule, so a copy refuses the table until a commit moves them",
                    extra={
                        "extra_data": {
                            "table": name,
                            "why": "no bound: no write finished them" if readable else "no write version column",
                            "states": sorted(unbounded)[:20],
                            "count": len(unbounded),
                        }
                    },
                )
            reread = states - unbounded
            if reread:
                self._owe_recovery(
                    name,
                    "unvouched",
                    detail=f"{len(reread)} withheld states' parts built by an ungated writer",
                    unvouched=reread,
                )

    def _met_fileless(self, name: str, position: str) -> FilelessResetError:
        """a whole-table reset record naming no file met in ``name``'s log at ``position``: counted, the table held
        fileless (no commit of it queued or folded past it in this process) and its queued files let go. The start
        raises the error answered (:meth:`_relearn`); a running writer hands it on (:meth:`_hand_on_fileless`).

        :param name: the table
        :ptype name: str
        :param position: the record's generation token
        :ptype position: str
        :return: the error to raise or hand on
        :rtype: FilelessResetError
        """
        _FILELESS_RESETS.labels(table=name).inc()
        self._fileless = self._fileless | {name}
        self._queued = tuple(entry for entry in self._queued if entry[0] != name)
        return FilelessResetError(
            f"table {name!r}: the epoch log's whole-table reset record at {position} names no file; every "
            "reset names its file (a change file or an owed one) since this release, so the writer folds "
            "nothing past it and rebuilds nothing from L3",
            table=name,
            position=position,
        )

    def _hold_unread(self, name: str, unread: Sequence[str], *, by: str) -> None:
        """hold ``name`` at the writes naming no delta file that no restore wrote (:func:`_unread_writes`) met in its
        log: counted, said at ERROR once a holding (a held table is not judged again), and held as a whole-table reset
        naming no file is (:attr:`_fileless`: no commit of it queued or folded, no quiet move), its queued files let go
        (the next holding's start re-learns them from the log) and no recovery by key run (:meth:`_recoveries`). The
        start is not failed and the other tables fold on: the table is late, never wrong (owner, 2026-12-14). Nothing
        read from L3.

        :param name: the table
        :ptype name: str
        :param unread: the records' tokens, oldest first
        :ptype unread: Sequence[str]
        :param by: who met them, for the log line
        :ptype by: str
        :return: nothing
        :rtype: None
        """
        _UNREAD_HELD.labels(table=name).inc()
        self._fileless = self._fileless | {name}
        self._unread = with_entry(self._unread, name, unread[0])
        self._queued = tuple(entry for entry in self._queued if entry[0] != name)
        log.error(
            "a table's epoch log holds a write naming no delta file that the writer has not read: its full is held "
            "where it is, nothing folded or recovered past the record, so copies waiting on it stay late until the "
            "record is cleared (a reset of the table, or the writer that wrote it fixed)",
            extra={"extra_data": {"table": name, "record": unread[0], "records": list(unread[:5]), "by": by}},
        )

    def _hand_on_fileless(self, error: FilelessResetError) -> None:
        """a running writer's part of a reset naming no file (:meth:`_advance_list`): handed on as the start's is
        (:meth:`_relearned`), to each start waiting, which raises it; and kept for :meth:`wait`, which raises it once to
        whoever waits for the fold next (:meth:`fold_open`). The rounds go on: other tables keep folding.

        :param error: the error :meth:`_met_fileless` answered
        :ptype error: FilelessResetError
        :return: nothing
        :rtype: None
        """
        log.error(
            "a running writer met a whole-table reset record naming no file: nothing of the table is folded past it",
            extra={"extra_data": {"table": error.table, "position": error.position}},
        )
        answers, self._answers = self._answers, ()
        if answers:
            self._starting = None
        for answer in answers:
            if not answer.done():
                answer.set_exception(error)
        self._fileless_heard = (*self._fileless_heard, error)

    def start_fresh(self, table: str, *, why: _FreshWhy, at: str | None = None) -> None:
        """start ``table`` fresh: it was reset (``SchemaBackedCollection.reset``) or dropped and recreated by a
        migration, so its delta files and parts no longer hold it. Rebuilt from L3 under the writer's term before any
        round folds it again, its old files dropped (decision 12). Call it once the reset or the migration has
        committed; never waits.

        With ``at``, this writer's own reset: published empty at it, never read from L3; and when the reset's own delta
        file (from 0.97: the clear, then its rows) was told at ``at``, or is folded already, nothing is rebuilt or
        published: the fold applies the reset from its file (:meth:`_reset_from_its_file`).

        :param table: the table
        :ptype table: str
        :param why: ``"reset"`` or ``"schema_change"``
        :ptype why: str
        :return: nothing
        :rtype: None
        :raises KeyError: when the writer does not fold the table
        :raises ValueError: for another why
        """
        if table not in self.tables:
            raise KeyError(table)
        if why not in ("reset", "schema_change"):
            raise ValueError(f"a table starts fresh after a reset or a schema change, not {why!r}")
        if at is not None and (why != "reset" or split_generation_token(at) is None):
            raise ValueError(f"a table starts fresh empty at its own reset's generation token, not {why!r} at {at!r}")
        self._post(_Fresh(table=table, why=why, at=at))

    def _owe_fresh(self, table: str, why: _FreshWhy, *, detail: str = "") -> None:
        """mark ``table`` owed a rebuild from L3 before any round folds it again, its old files dropped.

        :param table: the table
        :ptype table: str
        :param why: why it starts fresh
        :ptype why: str
        :param detail: what was found, for the log line
        :ptype detail: str
        :return: nothing
        :rtype: None
        """
        log.warning(
            "a folded table starts fresh: it is rebuilt from L3 and its old files dropped",
            extra={"extra_data": {"table": table, "why": why, "detail": detail}},
        )
        self._fresh = with_entry(self._fresh, table, why)
        self._recheck = True
        self._marked = True

    def _owe_recovery(
        self,
        table: str,
        why: _RecoveryWhy,
        *,
        detail: str,
        restored_from: str | None = None,
        parts_lost: frozenset[str] = frozenset(),
        unvouched: frozenset[str] = frozenset(),
    ) -> None:
        """mark ``table`` owed a recovery by key (decision 28) before any round folds it again: its epoch log was lost,
        so the order of its delta files left on the volume, and whether each one's commit landed, is unknown; or some
        of its states' parts are gone (``parts_lost``) or cannot be trusted (``unvouched``), each read from L3 by state.

        :param table: the table
        :ptype table: str
        :param why: ``"log_lost"`` (a record missing) or ``"new_incarnation"`` (the log replaced)
        :ptype why: str
        :param detail: what was found, for the log line
        :ptype detail: str
        :param parts_lost: states whose part file is gone (:meth:`_parts_lost`), joined to any already owed; a recovery
            already owed for another why keeps its why (and its restored record's walk), the gone states added to it
        :ptype parts_lost: frozenset[str]
        :param unvouched: withheld states whose parts an ungated writer built (:meth:`_owe_rereads`), joined the same way
        :ptype unvouched: frozenset[str]
        :return: nothing
        :rtype: None
        """
        log.warning(
            "a gated start re-reads withheld states' parts an ungated writer built, from L3 by state under the "
            "committed-only rule"
            if why == "unvouched"
            else "a folded table's epoch log was lost: its full is kept and recovered from the keys its leftover delta "
            "files name, read from L3 by key",
            extra={"extra_data": {"table": table, "why": why, "detail": detail}},
        )
        held = self._recover.get(table)
        # a recovery already owed for a restored record keeps its walk start: the recovery still vouches past that
        # record
        start = restored_from if restored_from is not None or held is None else held.restored_from
        gone = parts_lost | (held.parts_lost if held is not None else frozenset())
        doubted = unvouched | (held.unvouched if held is not None else frozenset())
        kept_why = held.why if held is not None and (parts_lost or unvouched) else why
        self._recover = with_entry(self._recover, table, _OwedRecovery(kept_why, start, gone, doubted))
        self._recheck = True
        self._marked = True

    async def recover_table(self, table: str, *, epoch: str, file: str) -> None:
        """decision 29's hand-off (:class:`~threetears.core.collections.delta_recreate.LostDeltaRecovery`): a commit
        too big to list its rows lost its delta file, so its keys were only in the file; the table is recovered by key
        (decision 28) and a full published whose every part is current to a generation read after the request, so at
        or past ``epoch``, which a copy waiting for the file reloads from. Coalesced: asks for one table while its
        recovery is owed join it, and one asked while it runs is owed again after it. Returns once owed, never waits
        for the publish. Only the writer holding the write lease calls it (the recreator is served under it).

        The lost file is never read for the recovery's keys (it is gone, or its bytes are damaged), and is deleted once
        the recovery is published. What it alone named is recovered from its epoch's record (decision 31, module
        docstring): the keys the change notes name in its bracket while the ring covers it, else every row of the
        states it names, read from L3 by state.

        :param table: the table
        :ptype table: str
        :param epoch: the epoch whose file was lost
        :ptype epoch: str
        :param file: the lost file, under the root
        :ptype file: str
        :return: nothing
        :rtype: None
        :raises KeyError: when the writer does not fold the table
        """
        if table not in self.tables:
            raise KeyError(table)
        self._post(_LostFile(table=table, epoch=epoch, file=file))

    def _apply_lost(self, lost: _LostFile) -> None:
        """the owner's part of :meth:`recover_table`: the lost file noted, the ask counted, the recovery owed.

        :param lost: the ask
        :ptype lost: _LostFile
        :return: nothing
        :rtype: None
        """
        table, epoch, file = lost.table, lost.epoch, lost.file
        self._lost = with_entry(self._lost, table, with_entry(self._lost.get(table, MappingProxyType({})), file, epoch))
        self._asked = with_entry(self._asked, table, self._asked.get(table, 0) + 1)
        if self._recover.get(table) is not None:
            # owed already (perhaps failed on this very file): tried again now, without reading it, unless the
            # recheck's own wait runs: then when it ends
            self._recheck = True
            self._marked = True
            return
        self._owe_recovery(
            table,
            "file_lost",
            detail=f"{file} of epoch {epoch}: a commit too big to list lost its file; what only it named is recovered "
            "from its record's notes, else its states",
        )

    @property
    def rebuilding(self) -> str | None:
        """what a rebuild of a missing full is doing now, for a copy waiting for it: ``rebuilding from L3: n of m
        tables read`` while it reads the tables from L3, ``publishing the rebuilt full (m tables)`` while its worker
        writes the parts; None while no rebuild runs.

        Why: a cold rebuild of ~20M rows read for 532 s with no line between its start and its publish (local stack,
        2026-11-24), and a copy waiting on it could not tell slow from stalled.

        :return: the step, or None
        :rtype: str | None
        """
        return self._rebuilding

    @property
    def started(self) -> bool:
        """whether a writer's :meth:`start` has run or been posted: only then does the fold know how to read L3 and at
        what term to publish, so only then can it rebuild a full on its own.

        :return: True once started
        :rtype: bool
        """
        return self._reader is not None or any(isinstance(command, _Started) for command in self._inbox)

    async def lacking(self) -> tuple[str, ...]:
        """the folded tables the current full on the volume does not hold (none published: every one), or holds over
        other columns than their schema's (decision 12's schema change, found here as :meth:`_relearn` finds it): the
        ones a rebuild from L3 is owed for. One read of the current manifest, on a thread; no part is opened.

        :return: the tables, sorted; empty when the full holds every one
        :rtype: tuple[str, ...]
        :raises ValueError: when the current manifest does not read back
        """
        current = await acurrent_full_manifest(self.root)
        return _lacking(current, self.tables)

    async def full_owed(self, table: str) -> bool:
        """a copy's ask for ``table``'s full (:class:`~threetears.core.collections.delta_recreate._MissingFulls`): when
        the current full lacks it, a fold already started looks again before its next round, so its rebuild (the cold
        start, decision 14) publishes the full with no commit told; never waits for that. A fold not started cannot
        (it knows neither L3 nor its term): said, and left to the writer's start, which rebuilds every table lacking.

        :param table: the table
        :ptype table: str
        :return: whether a full of the table is owed (False: the current full holds it)
        :rtype: bool
        :raises KeyError: when the writer does not fold the table
        :raises ValueError: when the current manifest does not read back
        """
        if table not in self.tables:
            raise KeyError(table)
        lacking = await self.lacking()
        if table not in lacking:
            if self.started:
                # the full holds the table, but a copy asks for it only while it waits: a copy whose mark the log
                # aged past (CopyFollower._ask_for_recovery) waits for a recovered full. The quiet pass runs now, not
                # at its interval, and owes a recovery of a table whose floor the log's retention passed. Why (dev
                # 2026-12-02): that copy waited for the interval's pass (a quarter of the retention), ~19 min. Cost:
                # one pass a copy's ask, never per change: the log's state and newest epochs (NATS, by key), no L3
                self._post(_Quiet(table))
            return False
        if self.started:
            self._post(_Recheck())
        else:
            log.warning(
                "a copy asked for a table's full before the writer's fold started: the writer's start rebuilds it",
                extra={"extra_data": {"table": table, "lacking": list(lacking)}},
            )
        return True

    def fold_states(self, table: str, states: frozenset[str], *, at: str = "") -> bool:
        """a copy's ask for some states of ``table`` (0.96.1): its next round folds their changes whatever their share
        of their parts (decision 10's half is waived for them) and marks their parts current to the table's version
        once nothing of them is left unfolded and no file of the table is outside the round (:func:`_current_parts`).
        Never waits, never reads L3: the copy looks for the full and asks again until it holds them.

        An ask the full already answers is not folded again (0.96.6, :func:`_unmet_asks`): each asked state keeps the
        newest ``at`` asked of it, and a round leaves out a state whose published part is past ``at``, or at it with no
        newer change of its table told. Why: the copy asks at every look until it has reloaded, so an ask posted
        while a round folded the same states joined the next round and rewrote them again for no one. Run 15
        (2026-12-07): lsf_projections' 51 asked states took round 1 (521 s); the copy's wait ended with its full, but
        its last ask, posted 0.1 s before round 2 began, had round 2 rewrite all 51 again (473 s of its 686 s), and
        every other table's states waited for them. Nothing is lost: a dropped ask is one a published full answers,
        and a copy whose wait it does not end asks again.

        Why: a copy past its held cap forgets what it held and waits for these states' parts at or past the newest
        change it heard (``CopyFollower._held_past_cap``). The fold folds a state only once its changes reach half its
        part, and moves only the parts it folds, so that full never came: cobalt prod, 2026-12-01, lsf_county_projections
        from 03:54 on, every scope of the reports site held.

        :param table: the table
        :ptype table: str
        :param states: the states, as scopes
        :ptype states: frozenset[str]
        :param at: the generation the copy needs their parts current to (its wait's bar); empty folds them whatever
            the full holds
        :ptype at: str
        :return: whether a round folds them (False: the fold has no commit told yet; the writer's start rebuilds)
        :rtype: bool
        :raises KeyError: when the writer does not fold the table
        """
        if table not in self.tables:
            raise KeyError(table)
        if not states:
            return False
        self._post(_FoldNow(table=table, states=frozenset(states), at=at))
        return self._term is not None or any(isinstance(command, _Told) for command in self._inbox)

    async def range_part(self, table: str, scope: str) -> str:
        """a copy's ask that one state's part be cut by run (decision 57): ``ranged`` when the current full's part of it
        is cut in run-range pieces already (a rewrite just finished included), ``ranging`` when the next round rewrites
        it (an ask that finds it set or in the running round joins it), ``unranged`` when this writer cannot cut it (no
        runs or scope declared, no such part, or a round refused it). Never waits for the round, never reads L3: one
        read of the current manifest on a thread, and only when no rewrite of it is set.

        Why: a copy's back fill that met a swept state took that state's missing runs from the current full's part, and
        a part not cut by run (an older writer's, and no fold rewrites a state with no open deltas) loaded whole. One
        rewrite here, shared by every copy that asks, lets each read only the runs it lacks.

        :param table: the table
        :ptype table: str
        :param scope: the state, as a scope
        :ptype scope: str
        :return: ``ranged``, ``ranging`` or ``unranged`` (also for a fold not started: no round of it could publish)
        :rtype: str
        :raises OSError: when the volume fails the manifest's read (the copy hears ``failed`` and asks after its wait)
        """
        held = self.tables.get(table)
        asked = (table, scope)
        # a fold neither started nor told a commit has no term, so no round of it could publish the cut: answered
        # unranged (the copy loads the part whole, as before), never left asking for a rewrite no round runs
        if (
            held is None
            or held.runs is None
            or held.scope is None
            or asked in self._unrangeable
            or (self._term is None and not any(isinstance(command, _Told | _Started) for command in self._inbox))
        ):
            _RANGE_ASKS.labels(table=table, outcome="unranged").inc()
            return "unranged"
        if self._range_set(asked):
            _RANGE_ASKS.labels(table=table, outcome="shared").inc()
            return "ranging"
        current = await acurrent_full_manifest(self.root)
        entry = None if current is None else current.tables.get(table)
        part = None if entry is None else next((held for held in entry.parts if held.scope == scope), None)
        if part is None:
            _RANGE_ASKS.labels(table=table, outcome="unranged").inc()
            return "unranged"
        if part.cut_by_run:
            # a rewrite another copy asked for has published, or the part was written cut: its result is shared
            _RANGE_ASKS.labels(table=table, outcome="shared").inc()
            return "ranged"
        if self._range_set(asked):
            # set by an ask that met this one across the manifest's read
            _RANGE_ASKS.labels(table=table, outcome="shared").inc()
            return "ranging"
        # counted by what the round does with it (_answered_ranging): rewritten, or skipped and said
        self._post(_RangeNow(table=table, scope=scope))
        log.info(
            "a copy asked the writer to cut one state's part by run: the next fold round rewrites it, its rows as they "
            "are",
            extra={"extra_data": {"table": table, "scope": scope, "rows": part.rows}},
        )
        return "ranging"

    def _range_set(self, asked: tuple[str, str]) -> bool:
        """whether a rewrite of the part is posted, set for the next round, or in the running round.

        :param asked: the (table, scope)
        :ptype asked: tuple[str, str]
        :return: whether it is
        :rtype: bool
        """
        return (
            asked in self._ranging
            or asked in self._ranging_taken
            or any(
                isinstance(command, _RangeNow) and (command.table, command.scope) == asked for command in self._inbox
            )
        )

    async def fold_open(self, *, within: float | None = None) -> bool:
        """the quiet fold (0.96.2): fold every state's open deltas now, whatever their share of their parts, and mark
        every part of each table current to the newest change of it told, then wait for that round. Called by the
        writer at its last commit before it lets go of the write lease (the end of a load's holding, after which data
        updates stay frozen until a load takes it again), so the next copy's start loads a full current to the head
        and applies no deltas. Not by :meth:`close`: a stop inside its grace period cuts the round, and the next
        writer re-learns what was open from the epoch log (decision 24).

        Why: decision 10 folds a state only once its deltas reach half its part, so a writer that stopped writing left
        its full with every state's tail open. Cobalt prod 2026-12-01: data updates frozen at 04:56, lsf_projections'
        parts current to versions 10520-11106 against the head 11304, 21 deltas open; a reports pod started at 08:28
        walked and staged 2,229,178 keys (before_stage 343 s, stage 168 s) before its copy was current. Nothing is
        read from L3: the round folds the files told, as any round does, in the worker process.

        A table with a file no round carries (a commit not yet ended, a failed load's file waiting to be confirmed)
        keeps that state open (:func:`_current_parts`); a writer that never told a commit folds nothing.

        :param within: the most seconds to wait for the round; None waits for it to end. Past it the round goes on in
            the background (:meth:`close` cuts it)
        :ptype within: float | None
        :return: whether the round ended within the bound, folded. False too when no commit was told (nothing to fold),
            and when a failed round's wait (:data:`_ROUND_RETRY_WAITS`) runs once the rounds end: the asks are queued,
            not folded, and join the round tried once the wait ends. Why: the rounds end at once during that wait, so
            the answer was True with nothing folded, and a caller logged its full current to the head
        :rtype: bool
        :raises FilelessResetError: when the running writer met a whole-table reset record naming no file (:meth:`wait`)
        """
        if self._term is None and not any(isinstance(command, _Told) for command in self._inbox):
            return False
        for table in sorted(self.tables):
            self._post(_FoldNow(table=table, states=frozenset({_EVERY_STATE})))
        log.info(
            "the writer folds every state's open deltas before it lets go: the next start loads a full current to "
            "the head",
            extra={"extra_data": {"tables": len(self.tables), "unfolded": len(self.unfolded), "term": self._term}},
        )
        if within is None:
            await self.wait()
            return not self._backing_off
        try:
            await asyncio.wait_for(asyncio.shield(self.wait()), timeout=max(within, 0.0))
        except TimeoutError:
            return False
        return not self._backing_off

    def confirmed(self, table: str, *, file: str, epoch: str) -> None:
        """a failed load request's file, its record naming it unconfirmed, written again by the writer from L3 and
        marked confirmed (``delta_recreate.DeltaRecreator`` tells it, ruling C of
        2026-11-23): the rows of the request that committed are folded as any commit's, at its record's epoch. Never
        waits, never raises for a fold; a table the writer does not fold is skipped, said.

        Why: the load hands its caller only the requests that landed whole (:meth:`committed`), so the fold never heard
        the rows a failed request committed; they would be missing from every full published after.

        :param table: the table
        :ptype table: str
        :param file: the confirmed file, under the root
        :ptype file: str
        :param epoch: the epoch whose record names it
        :ptype epoch: str
        :return: nothing
        :rtype: None
        """
        self._post(_Confirmed(table=table, file=file, epoch=epoch))

    def keys_confirmed(self, table: str, *, file: str, epoch: str) -> None:
        """an owed keys-only file (``EpochChange.delta_file_owed``, kind ``keys``) its owner wrote, marked confirmed
        (``delta_recreate.DeltaRecreator.confirm_owed`` tells it): never folded as rows (its columns but the key are
        null); the table is owed a recovery by key, which reads the keys it names and their current rows from L3 by
        key, as for any keys-only file the start re-learns. Never waits, never raises for a fold.

        :param table: the table
        :ptype table: str
        :param file: the file, under the root
        :ptype file: str
        :param epoch: the epoch whose record names it
        :ptype epoch: str
        :return: nothing
        :rtype: None
        """
        self._post(_Confirmed(table=table, file=file, epoch=epoch, keys_only=True))

    def listed_tables(self) -> frozenset[str]:
        """the tables this writer keeps a durable list of delta files for (:mod:`~threetears.core.collections.
        delta_list`): every table it folds. Named on each commit and load the writer sends
        (``NatsProxyL3Backend.tell_listed_tables``), so the broker keeps those tables' records in the change log until
        the list holds them (plan 2 T7b; the owner's ruling).

        WHY every folded table and not the lists already begun: a list begins at the first list round, and a table
        whose round failed so far is still one the fold lists; its records are kept from its first commit.

        :return: the table names
        :rtype: frozenset[str]
        """
        return frozenset(self.tables)

    def remove_listed_by(self, remover: _ListedRecordsRemover | None) -> None:
        """name what asks the hub to remove the change log's records a table's list holds (plan 2 T7b;
        the owner's ruling: the pod asks, the hub removes). After each list round, for each table whose list holds a
        record the log has aged past (``ChangeLogState.aged_out_through``) and not yet asked for, the fold asks once.
        Unset, nothing is asked, as before.

        :param remover: what asks; None stops asking
        :ptype remover: _ListedRecordsRemover | None
        :return: nothing
        :rtype: None
        """
        self._remover = remover

    def confirm_owed_by(self, confirmer: _OwedConfirmer) -> None:
        """name what writes the owed files this fold's tables' records name (``delta_recreate.DeltaRecreator``, built
        after the fold, which it tells): the fold hands it each owed record its start walk and its durable list's walk
        meet, so the owner writes them without any reader asking. Unset, owed records are set aside until confirmed
        (a copy's ask reaches the recreator).

        :param confirmer: what writes them
        :ptype confirmer: _OwedConfirmer
        :return: nothing
        :rtype: None
        """
        self._owed = confirmer

    async def _confirm_owed(self, name: str, changes: Sequence[EpochChange]) -> None:
        """hand each owed record of ``changes`` (``EpochChange.delta_file_owed``) not yet confirmed to the confirmer;
        each file once, by its newest record. Nothing when none is set.

        :param name: the table
        :ptype name: str
        :param changes: the table's records, as a walk read them by key
        :ptype changes: Sequence[EpochChange]
        :return: nothing
        :rtype: None
        :raises Exception: what the confirmer raised: the caller's walk is read again from the same place
        """
        if self._owed is None:
            return
        owed: dict[str, EpochChange] = {}  # function-local: each owed file's newest record
        for change in changes:
            if change.delta_file_owed is not None and change.delta_file is not None:
                owed[change.delta_file] = change
        if not owed:
            return
        waiting = await asyncio.to_thread(_not_confirmed, self.root, name, list(owed))
        for file in waiting:
            answer = await self._owed.confirm_owed(name, owed[file])
            log.info(
                "the owner found an owed delta file in its tables' records and wrote it",
                extra={"extra_data": {"table": name, "file": file, "epoch": owed[file].token, "answer": answer}},
            )

    def _apply_confirmed(self, confirmed: _Confirmed) -> None:
        """the owner's part of :meth:`confirmed`: the file queued once, at its record's epoch.

        :param confirmed: the confirmed file
        :ptype confirmed: _Confirmed
        :return: nothing
        :rtype: None
        """
        table, file, token = confirmed.table, confirmed.file, confirmed.epoch
        # confirmed from L3: queued below (or learned by the start), so no longer waiting (decision 53's open)
        self._unconfirmed = tuple(item for item in self._unconfirmed if (item.table, item.file) != (table, file))
        if confirmed.keys_only and table in self.tables:
            # an owed keys-only file: its keys' rows are read from L3 by key (the recovery), never folded as rows
            self._owe_recovery(table, "keys_only_file", detail=f"an owed keys-only file written: {file} at {token}")
            return
        if table not in self.tables:
            log.warning(
                "a confirmed load request's file is of a table the writer does not fold; it is never folded",
                extra={"extra_data": {"table": table, "file": file}},
            )
            return
        if table in self._fileless:
            if table not in self._unread:  # a hold at an unread write was said once, at ERROR (_hold_unread)
                log.error(
                    "a confirmed file of a table whose epoch log holds a reset naming no file is not folded: nothing "
                    "is folded past that reset",
                    extra={"extra_data": {"table": table, "file": file}},
                )
            return
        if split_generation_token(token) is None:
            _ROUNDS.labels(outcome="no_generation").inc()
            log.error(
                "a confirmed load request's file came with no generation to version a part by; it is not folded",
                extra={"extra_data": {"table": table, "file": file, "generation": token}},
            )
            return
        if file in self._told():
            return  # re-learned from the epoch log first (a restarted writer's walk), or told twice
        if self._term is None:
            # no write of this holding told yet: the writer's start walks the log and learns the file, confirmed on the
            # volume by then (decision 24); a round never runs without a term
            log.warning(
                "a confirmed load request's file was told before the writer's first write: its start learns it",
                extra={"extra_data": {"table": table, "file": file}},
            )
            return
        # a confirmation is no new write: the writer's term and its oldest open transaction are left as they are
        self._queued = (*self._queued, (table, file, token))

    def _post(self, command: _Command) -> None:
        """post a command to the owner and start the round if none runs: all a caller does (decision 37).

        :param command: the command
        :ptype command: _Command
        :return: nothing
        :rtype: None
        """
        self._inbox = (*self._inbox, command)
        self._run_rounds()

    def _drain(self) -> None:
        """the owner applies every command posted since it last looked, in order. Never awaits, so nothing is posted
        between two of its lines; the round calls it before each step of its work and before it ends.

        :return: nothing
        :rtype: None
        """
        self._let_go_landed_nothing()
        commands, self._inbox = self._inbox, ()
        for command in commands:
            if isinstance(command, _Told):
                self._refolded = frozenset()
                self._apply_told(command)
            elif isinstance(command, _Started):
                self._apply_started(command)
            elif isinstance(command, _Settled):
                self._apply_settled(command)
            elif isinstance(command, _Confirmed):
                self._apply_confirmed(command)
            elif isinstance(command, _Fresh):
                # an ask of the table: a rebuild that read its generation before it is owed again (:meth:`_fresh_fulls`)
                self._asked = with_entry(self._asked, command.table, self._asked.get(command.table, 0) + 1)
                self._owe_fresh(command.table, command.why)
                # a reset this writer committed, its generation known: published empty at it, never read from L3; any
                # other ask of the table (a migration, a reset read from another writer's record) reads it from L3
                self._empty_at = (
                    with_entry(self._empty_at, command.table, command.at)
                    if command.at is not None
                    else without_entry(self._empty_at, command.table)
                )
                self._reset_asked = (
                    with_entry(self._reset_asked, command.table, self._asked[command.table])
                    if command.at is not None
                    else without_entry(self._reset_asked, command.table)
                )
            elif isinstance(command, _Recheck):
                # _fresh_fulls reads the manifest and rebuilds each table it lacks: no table named, none to forget
                self._recheck = True
            elif isinstance(command, _Quiet):
                self._quiet_due = True
                self._refolded = frozenset()
                if command.table is not None:
                    self._quiet_asked = self._quiet_asked | {command.table}
            elif isinstance(command, _FoldNow):
                self._forced = _with_asks(self._forced, command.table, dict.fromkeys(command.states, command.at))
            elif isinstance(command, _RangeNow):
                self._ranging = self._ranging | {(command.table, command.scope)}
            else:
                self._apply_lost(command)
        if commands:
            self._measure()

    def _let_go_landed_nothing(self) -> None:
        """let go of each file waiting to be confirmed (:attr:`_unconfirmed`) that a newer record, heard by this
        process's registry, says nothing of its load landed (none committed, no COMMIT in doubt): no longer listed
        open, so no full holds the table's states back for it and the quiet pass moves the table again. Never folded:
        its file holds rows L3 never took. The owner's, at each drain.

        Why (2026-12-03): a writer restarted while a hub load still ran read the load's intent record as the file's
        newest at its walk and left the file waiting to be confirmed. The load then stopped with nothing landed, and
        since no copy asked for such a record the writer's confirm never came: every full listed the file open for ever,
        held the table's states back, and the log's retention then passed them, which ends in a recovery. Only a record
        newer than the one the walk held it at counts, of the same incarnation: a later attempt naming the same file
        is never let go by an older stop.

        :return: nothing
        :rtype: None
        """
        if not self._unconfirmed:
            return
        heard = OWN_DELTA_SAVES.records_landed_nothing
        said = {item: _heard_landed_nothing_at(heard, item.file, item.held_at) for item in self._unconfirmed}
        gone = {item.file: at for item, at in said.items() if at is not None}
        if not gone:
            return
        self._unconfirmed = tuple(item for item in self._unconfirmed if item.file not in gone)
        # doomed at the record that says so, as at the start's walk: deleted, whatever the retention (the ruling in
        # _doom), once every copy is past it, never left on the volume for ever
        self._doom(tuple(sorted(gone)), gone, landed_nothing=True)
        log.warning(
            "a writer let go of failed load requests' files it held waiting to be confirmed: a newer record says "
            "nothing of each landed; each is deleted once every copy is past that record",
            extra={
                "extra_data": {"files": sorted(gone)[:20], "count": len(gone), "retention": self.retention},
            },
        )

    def _doom_landed_nothing(self) -> None:
        """take each file of a load that landed nothing this process kept for its record or wrote empty as the
        writer's confirm (:meth:`~threetears.core.collections.delta_files._OwnDeltaSaves.take_landed_nothing`), of the
        tables this fold folds, and doom it at its record's epoch (:meth:`_doom`): deleted, whatever the retention
        (``"keep"`` too: the ruling in :meth:`_doom`), only by decision 54's rule as it stands (both fulls cover it by
        its name, nothing in use names it, it is not in flight, and every copy's beat, read right before, is past the
        epoch). The owner's, at the end of each round.

        Why not the orphan sweep (0.96.6 rolling upgrade): the sweep deletes with no regard for copies. A copy older
        than 0.96.6 ignores the record's outcome, waits for the file and asks the writer, which writes it empty and
        answers ``recreated``; a round that swept the file before that copy read it left the copy seeing it missing,
        never asking again (it was answered), and holding the load's states until it restarted. The epoch is the
        record's, so every copy waiting on the file holds it until it has read it.

        :return: nothing
        :rtype: None
        """
        taken = OWN_DELTA_SAVES.take_landed_nothing(self.tables)
        if not taken:
            return
        self._doom(
            tuple(sorted({file for file, _ in taken})), {file: epoch for file, epoch in taken}, landed_nothing=True
        )
        log.info(
            "files of loads that landed nothing are deleted only once every copy is past their records",
            extra={
                "extra_data": {
                    "files": [file for file, _ in taken[:20]],
                    "count": len(taken),
                    "retention": self.retention,
                }
            },
        )

    def _run_rounds(self) -> None:
        """start the background rounds unless they are running.

        :return: nothing
        :rtype: None
        """
        if self._round is None or self._round.done():
            self._round = asyncio.get_running_loop().create_task(self._rounds(), name="delta folds")

    def _kept_files(self, *, covered: frozenset[str]) -> tuple[str, ...]:
        """the delta files a rebuild never drops, whatever their time on the volume (whose clock is not the
        writer's): each this process saved whose commit has not ended, and each commit's file queued or held unfolded
        but those the rebuild covers (told before its generation was read), which a commit newer than the rebuild's
        generation is folded from after it.

        :param covered: the files told before the rebuild's generations were read
        :ptype covered: frozenset[str]
        :return: their names under the root
        :rtype: tuple[str, ...]
        """
        told = {file for _, file, _ in self._queued} | {share[2] for share in self._pending}
        return tuple(sorted(OWN_DELTA_SAVES.in_flight | (told - covered)))

    def _held_whole(self, table: str) -> None:
        """``table`` is held whole by what the fold publishes or applies next (a rebuild's rows, or its reset's own
        file) with nothing asked of it since: neither a rebuild nor a recovery is owed of it after, and a restored
        record's walk start goes with the recovery (:class:`_OwedRecovery`).

        :param table: the table
        :ptype table: str
        :return: nothing
        :rtype: None
        """
        self._fresh = without_entry(self._fresh, table)
        self._empty_at = without_entry(self._empty_at, table)
        self._reset_asked = without_entry(self._reset_asked, table)
        self._recover = without_entry(self._recover, table)
        self._lost = without_entry(self._lost, table)

    def _reset_from_its_file(self, table: str, at: str, current: FullManifest | None) -> bool:
        """whether this writer's own reset of ``table`` at ``at`` is held by the reset's own delta file: told to the fold
        at exactly the reset's generation (queued or a share not folded), or already folded (the current full's
        version of the table at or past it). From 0.97 a reset's commit owes its file, the clear (the one empty prefix)
        then the rows its transaction wrote (study of unknown keys, 2026-12-02, cause 2), and nothing else commits the
        table at the reset's generation; a reset naming no file (an older writer's) has none there.

        :param table: the table reset
        :ptype table: str
        :param at: the reset's own generation (:meth:`start_fresh`'s ``at``)
        :ptype at: str
        :param current: the current full, as the rebuild read it
        :ptype current: FullManifest | None
        :return: True when the reset is the fold's to apply from its file, nothing rebuilt or published empty
        :rtype: bool
        """
        if any(name == table and token == at for name, _, token in (*self._queued, *self._taken)):
            return True
        if any(share[0] == table and share[3] == at for share in self._pending):
            return True
        held = current.tables.get(table) if current is not None else None
        return held is not None and not _before_reset(held.version, at)

    def _reset_file_told(self, table: str, at: str) -> str | None:
        """the delta file this writer's own reset of ``table`` at ``at`` was told with, while it is not folded: queued,
        in the round running, or a share not folded.

        :param table: the table reset
        :ptype table: str
        :param at: the reset's own generation
        :ptype at: str
        :return: the file, under the root; None when none is told at ``at``
        :rtype: str | None
        """
        for name, file, token in (*self._queued, *self._taken):
            if name == table and token == at:
                return file
        return next((share[2] for share in self._pending if share[0] == table and share[3] == at), None)

    def _reset_ahead(self, table: str) -> str | None:
        """the token of this writer's own reset of ``table`` whose file is told and not folded yet (:attr:`_resets`): a
        recovery of the table waits its turn behind it.

        THE OWNER'S RULING (2026-12-09): a recovery that would meet a reset whose file is told but not yet applied does
        not run until the reset has been applied from its file (the one route that applies a reset: the fold round),
        then recovers from there. It never reads under the clear, never reads the table whole from L3, and never
        applies the reset itself. Ordering, not a timer: the recovery stays owed, and the rounds loop that folds the
        reset runs it right after (:meth:`_owned_rounds`). WHY: a recovery reads every delta file the full does not
        cover, and the reset's file is one; its clear of the whole table read as an empty prefix of L3 failed every try
        (``ValueError: a key batch names at least one key column``), when a lost file was asked after the reset, or the
        log was lost before the reset was folded.

        :param table: the table
        :ptype table: str
        :return: the reset's token, or None when no reset of the table waits to be folded
        :rtype: str | None
        """
        held = self._resets.get(table)
        if held is None:
            return None
        at, file = held
        return at if self._reset_file_told(table, at) == file else None

    def _behind_resets(self) -> Mapping[str, str]:
        """each table whose owed recovery waits behind its reset still told and not folded (:attr:`_behind`,
        :meth:`_reset_ahead`), and the reset's token: the round folds its commits through the reset alone
        (:func:`_through_reset`), the rest kept for the recovery. A table no longer waiting is let go here.

        :return: table -> the reset's token
        :rtype: Mapping[str, str]
        """
        self._behind = MappingProxyType(
            {
                name: at
                for name, at in self._behind.items()
                if name in self._recover and name not in self._fresh and self._reset_ahead(name) == at
            }
        )
        return self._behind

    def _published_one(self, table: str, vouched: frozenset[str] | None = None) -> None:
        """count a rebuild's or a recovery's publish, and name it to the :meth:`start` running.

        :param table: the table published
        :ptype table: str
        :param vouched: the scopes its parts may still hold an uncommitted write's rows of (:meth:`_cut_vouched`):
            its parts count under the rule once a commit told moved each; None when the read applied no count cut, so
            they count only once a start finds none of the table's scopes held
        :ptype vouched: frozenset[str] | None
        :return: nothing
        :rtype: None
        """
        self.published += 1
        if self._starting is not None:
            self._starting = (*self._starting, table)
        if table in self._unvouched:
            # read from L3 under the count cut, its parts hold no row of a write that ended without committing its
            # state: only an open write's rows are left to settle (module docstring, "The reads from L3 obey the rule
            # too"). Read with none, L3 holds a dead write's rows, so not before the next start finds it clear
            self._unvouched = with_entry(self._unvouched, table, vouched)

    async def wait(self) -> None:
        """wait for the round in progress, and any it starts, to end; then raise the first reset naming no file a
        running writer met since the last wait (:meth:`_hand_on_fileless`), once.

        :return: nothing
        :rtype: None
        :raises FilelessResetError: when a running writer met a whole-table reset record naming no file
        """
        await self._rounds_ended()
        if self._fileless_heard:
            error, self._fileless_heard = self._fileless_heard[0], self._fileless_heard[1:]
            raise error

    async def _rounds_ended(self) -> None:
        """wait for the round in progress, and any it starts, to end.

        :return: nothing
        :rtype: None
        """
        while self._round is not None and not self._round.done():
            await asyncio.shield(self._round)

    async def close(self, *, within: float | None = None) -> None:
        """end the fold: wait for the round in progress, then shut the worker this fold made.

        ``within`` bounds the wait (a serving process stopping inside its grace period): past it the round is cut
        (:meth:`_cut`): its files go back to the queue, so nothing is lost (the next writer re-learns them from the
        epoch log), its half-written rebuild file is deleted, and the worker running it is terminated, never waited
        for.

        :param within: the most seconds to wait for the round; None waits for it to end
        :ptype within: float | None
        :return: nothing
        :rtype: None
        """
        # the quiet passes, a failed round's retry and a failed recheck's first: none starts a round once the fold is
        # ending
        quiet, self._quiet_task = self._quiet_task, None
        retry, self._retry_task = self._retry_task, None
        recheck, self._recheck_task = self._recheck_task, None
        for task in (quiet, retry, recheck):
            if task is not None:
                task.cancel()
                await asyncio.wait({task})
        cut = False
        if within is None:
            await self._rounds_ended()
        else:
            try:
                await asyncio.wait_for(self._rounds_ended(), timeout=max(within, 0.0))
            except TimeoutError:
                cut = await self._cut("stop", within=within)
        if self._owns_workers:
            await self._workers.close(wait=not cut)

    async def _cut(self, why: Literal["stop", "new_term"], *, within: float | None = None) -> bool:
        """cut the round running short: the task cancelled (its own handling puts its files back in the queue and
        deletes a rebuild's half-written rows), and the worker this fold made terminated, never waited for (a worker
        handed in is its owner's: its job runs on). Counted and logged.

        :param why: ``stop`` (:meth:`close` past its bound) or ``new_term`` (:meth:`start` of a newer holding)
        :ptype why: str
        :param within: the bound that passed, for the log line
        :ptype within: float | None
        :return: whether a round was cut
        :rtype: bool
        """
        running = self._round
        if running is None or running.done():
            return False
        running.cancel()
        if self._owns_workers:
            await self._workers.close(wait=False)
        # its cancel handling: the queue restored, a rebuild's rows file unlinked (a thread's one unlink each)
        await asyncio.wait({running})
        _CUTS.labels(why=why).inc()
        log.warning(
            "a delta fold round was cut short: its files are kept for the next round, its worker terminated",
            extra={
                "extra_data": {
                    "why": why,
                    "within": within,
                    "term": self._round_term,
                    "queued": len(self._queued),
                    "worker_terminated": self._owns_workers,
                }
            },
        )
        return True

    async def _rounds(self) -> None:
        """the owner's turn (decision 37): run rounds while there is work, each start answered once its own part is
        done (:meth:`_answer_starts`), any left answered as the rounds end. Cancelled
        (:meth:`_cut`), it applies what was posted and cancels the starts' answers, as their wait was cut; ended by
        an error, it hands the starts that error and raises it.

        :return: nothing
        :rtype: None
        """
        try:
            await self._owned_rounds()
        except BaseException as error:
            self._drain()
            self._relearning = ()
            answers, self._answers = self._answers, ()
            for answer in answers:
                if answer.done():
                    continue
                if isinstance(error, asyncio.CancelledError):
                    answer.cancel()
                else:
                    answer.set_exception(error)  # a start waiting raises what ended the rounds
            self._starting = None
            raise
        self._answer_starts()

    def _answer_starts(self) -> None:
        """answer each start applied whose walk of the log ran, with the tables rebuilt or recovered and published
        since it was applied. Called by the round once the start's walk and recheck are done (:meth:`_owned_rounds`),
        and as the rounds end; a start applied later is answered at its own turn.

        :return: nothing
        :rtype: None
        """
        answers, self._answers = self._answers, ()
        if answers:
            published, self._starting = self._starting or (), None
            for answer in answers:
                if not answer.done():
                    answer.set_result(published)

    async def _owned_rounds(self) -> None:
        """run rounds while commits are queued, each after the commands posted are applied, the walk of the log a start
        owes, and any rebuild or recovery owed; a failed round keeps its files and is tried again, the same round, after
        a doubling wait (:data:`_ROUND_RETRY_WAITS`); a commit or an ask told during the wait joins that round. Between
        its last look at the inbox and its return nothing awaits, so a command posted is never left for no one.

        :return: nothing
        :rtype: None
        :raises GenerationUnavailableError: never: a start's walk that fails answers that start with it, and the
            rounds end
        """
        while True:
            self._drain()
            if self._relearning:
                if not await self._relearned():
                    self._drain()
                    if not self._relearning:
                        return
                continue
            self._round_term = self._term
            # a failed rebuild or recovery waits a doubling wait of its own (_recheck_later), never the round's. Why a
            # wait: it was tried again at every commit's poke, each try an ERROR with its traceback, and a rebuild's
            # each a whole read of its tables from L3. Why its own: see _recheck_waiting
            if self._reader is not None and self._recheck and not self._recheck_waiting:
                self._recheck = False
                self._marked = False
                rebuild_failed = await self._fresh_fulls(self._reader)
                recovery_failed = await self._recoveries(self._reader)
                await self._delete_covered()
                self._rechecked(failed=rebuild_failed or recovery_failed)
                self._drain()
                if self._relearning:
                    continue
            # each start is answered here, once its own part is done: its holding claimed (in start, before it posted),
            # its log re-learned (_relearned, above) and every full the volume lacked rebuilt or recovered (the recheck,
            # above). Never after the due round, an asked round or the quiet pass: those run behind every commit, and the
            # start's caller needs none of them. A commit told from here on joins the next round, once (_apply_told).
            # WHY (dev replay, two pods, 2026-12-11): answered only when the rounds ended, a start waited for whatever
            # was posted while it ran. One took 28.3 s, against 1.0 to 2.3 s usually, because the pod's own let-go
            # round of 142 states (26.8 s) was posted 0.9 s after it began, and the next holding's load then waited
            # 19.5 s on it; another took 40.2 s behind its own due round (250 states, 501 files deleted)
            self._answer_starts()
            # a table whose recovery waits its turn behind its reset (owner's ruling 2026-12-09, _reset_ahead): this
            # round folds its commits through the reset alone; its commits after the reset, and copies' asks of it, wait
            # for the recovery the loop's next recheck runs. Only what may fold starts a round, so held work never
            # loops it; the recovery left waiting starts one (_reset_round), once
            behind = self._behind_resets()
            ready = (
                self._reset_round
                or self._released
                or any(not _waits_behind(behind, name, token) for name, _, token in self._queued)
            )
            asked_now = any(name not in behind for name in self._forced) or any(
                name not in behind for name, _ in self._ranging
            )
            if not ready and not self._due_left and not (asked_now and self._term is not None):
                if self._marked and self._reader is not None and not self._recheck_waiting:
                    continue  # a table marked fresh during that rebuild is rebuilt now, not at the next commit
                if self._quiet_due and self._reader is not None:
                    # once a burst of rounds ends, never between two of them: one manifest for the burst
                    self._quiet_due = False
                    await self._advance_lists()
                    await self._advance_quiet()
                    continue
                return
            if self._backing_off:
                # a failed round's wait runs: what was told meanwhile joins the round tried once it ends
                # (:data:`_ROUND_RETRY_WAITS` says why a poke never ends it)
                return
            # asked states first, in a round of their own (0.96.6): when copies asked, the round folds only the
            # asked states, with their shares, and publishes; the ordinary round of the due states (and the parts asked
            # to be cut by run) runs right after it, before any other asked round, so asks never starve it. Split by
            # what was asked, never by time, and a running round is never cut short. Why: an ask joined the next
            # ordinary round and was published only at its end, whatever else it folded. Run 15 (2026-12-07):
            # lsf_feed_why_sources asked at 03:11:34; its 45 states were folded by 03:19:58, but the round also
            # rewrote lsf_projections' 51 states, 473 s (an ask the full already answered, now left out:
            # _unmet_asks), and published at 03:28:22. Asks posted during an asked round join the ordinary round after
            # it (it starts first, and its publish is the sooner of the two)
            self._reset_round = False
            self._released = False
            held_asks = MappingProxyType({name: asks for name, asks in self._forced.items() if name in behind})
            held_ranging = frozenset(item for item in self._ranging if item[0] in behind)
            asked_round = any(name not in behind for name in self._forced) and not self._due_left
            taken = tuple(item for item in self._queued if not _waits_behind(behind, item[0], item[2]))
            self._queued = tuple(item for item in self._queued if _waits_behind(behind, item[0], item[2]))
            forced = MappingProxyType({name: asks for name, asks in self._forced.items() if name not in behind})
            self._forced = held_asks
            ranging, self._ranging = (
                (frozenset(), self._ranging) if asked_round else (self._ranging - held_ranging, held_ranging)
            )
            self._ranging_taken = ranging
            self._taken = tuple(taken)
            pending = self._pending
            # the shares a table waiting behind its reset holds past it stay unfolded, listed open, as its queued
            # commits past it do (decision 53: no full claims a file it does not hold)
            held_shares = tuple(share for share in pending if _waits_behind(behind, share[0], share[3]))
            waiting: dict[str, set[str]] = {}
            for name, file, _ in self._queued:
                waiting.setdefault(name, set()).add(file)
            for share in held_shares:
                waiting.setdefault(share[0], set()).add(share[2])
            term = self._term
            assert term is not None  # noqa: S101 -- set by the commit that queued the files
            self._round_term = term
            began = time.monotonic()
            try:
                answer = await self._workers.run(
                    fold_round,
                    str(self.root),
                    term,
                    self._plain_tables,
                    tuple(taken),
                    tuple(share for share in pending if not _waits_behind(behind, share[0], share[3])),
                    self._reused,
                    self._doomed,
                    OWN_DELTA_SAVES.orphans,
                    # a table waiting behind its reset is folded through it (its commits past it held above)
                    tuple(sorted((set(self._fresh) | set(self._recover)) - set(behind))),
                    self.retention,
                    self._folded_below(),
                    tuple(
                        (name, tuple(sorted(self._outside_round(name) | waiting.get(name, set()))))
                        for name in sorted(self.tables)
                    ),
                    tuple((name, tuple(sorted(asks))) for name, asks in sorted(forced.items())),
                    # read before the round publishes: a copy that pins after this read judges its manifest itself
                    # (CopyFollower._taken_full), so no round sweeps a part a pinned read still needs
                    await self._pinned_fulls(),
                    _by_table(ranging),
                    # each asked state's bar: a round leaves out an ask the full it reads already answers (_unmet_asks)
                    tuple(
                        (name, tuple(sorted((scope, at) for scope, at in asks.items() if at)))
                        for name, asks in sorted(forced.items())
                    ),
                    # positional: a worker job takes its arguments by position
                    asked_round,
                    self._holding,
                    self._gate(),
                )
            except BaseException as error:  # prawduct:allow prawduct/broad-except -- a fold never fails a write: logged, counted, retried after its wait
                self._queued = (*taken, *self._queued)
                self._taken = ()
                # a copy's ask to cut a part is kept for the round tried after the wait; the copy asks again only after
                # its own wait, and its ask joins this one (range_part)
                self._ranging, self._ranging_taken = self._ranging | ranging, frozenset()
                # a copy's ask is kept with the files: the copy asks again too, and the asks join
                for name, asks in forced.items():
                    self._forced = _with_asks(self._forced, name, asks)
                if isinstance(error, asyncio.CancelledError):
                    raise
                _ROUNDS.labels(outcome="failed").inc()
                _ROUND_SECONDS.labels(outcome="failed").observe(time.monotonic() - began)
                self._failed_rounds += 1
                wait = self._wait_after(self._failed_rounds)
                gone = await self._hand_lost_to_recovery(
                    taken, pending, unreadable=error.file if isinstance(error, _RoundFileUnreadableError) else None
                )
                # a file handed to a recovery was what the round could not get past: the rest is tried at once
                self._retry(None if gone else wait)
                log.error(
                    "a delta fold round failed; its files are kept and the same round is tried again after a wait",
                    extra={
                        "extra_data": {
                            "files": len(taken),
                            "failed_in_a_row": self._failed_rounds,
                            "retry_seconds": None if gone else wait,
                            "handed_to_recovery": len(gone),
                            "error": repr(error),
                        }
                    },
                    exc_info=error,
                )
                self._drain()
                self._measure()
                if self._relearning or gone:
                    # a start posted meanwhile walks its log and folds now, as it always did; a table whose file is
                    # gone is recovered now (unless the recheck's own wait runs: then when it ends), and the round of
                    # the rest tried at once
                    continue
                if self._reader is not None and self._recheck and not self._recheck_waiting:
                    # a rebuild or recovery owed whose own wait is not running (it may have ended while this round
                    # ran, its poke then a no-op) runs now, never after this round's wait or the next commit. It
                    # cannot spin: the recheck clears _recheck or starts its own wait, _marked continues at most once
                    # more, and the round's files are queued again, so the loop returns at the _backing_off gate
                    continue
                return
            self._failed_rounds = 0
            self._ranging_taken = frozenset()
            self._retry(None)
            _ROUND_SECONDS.labels(outcome=answer[3]).observe(time.monotonic() - began)
            self._answered_ranging(ranging, answer[3], answer[4])
            self._took(answer, asked_round=asked_round)
            # after an asked round, the ordinary round of what it left; after an ordinary round, asks come first again.
            # A round that published nothing (stale, no full) leaves nothing to fold after it. Shares held behind a
            # reset are no round's to fold: they wait for the recovery
            if asked_round:
                self._due_left = answer[3] in {"folded", "nothing_due"} and bool(self._pending)
            else:
                self._due_left = False
            self._pending = (*self._pending, *held_shares)
            self._quiet_due = True
            # each folded file's epoch, as told: what every copy must be past before it goes (decision 54)
            self._doom((), {file: token for _, file, token in taken} | {share[2]: share[3] for share in pending})
            # after the round's answer replaced the doomed files (_took), so none taken here is lost with it
            self._doom_landed_nothing()
            await self._delete_covered()

    async def _quiet_passes(self, changes: EpochLogNewest) -> None:
        """post a quiet pass (:class:`_Quiet`) every :func:`~threetears.core.collections.epoch_change.
        quiet_pass_interval` of the log's own retention, until :meth:`close` cancels it: the follower's quiet pass
        interval (``threetears.epoch.generation_tick``), so a writer whose loads write nothing still keeps each quiet
        table's full inside the log's retention while other tables' writes move the log on.

        :param changes: the epoch log
        :ptype changes: EpochLogNewest
        :return: nothing; it ends only when cancelled
        :rtype: None
        """
        while True:
            try:
                state, _ = await changes.newest_epochs(())
                interval = quiet_pass_interval(state)
            except GenerationUnavailableError as error:
                # NOSILENT: logged; the retention a source declares by default sets this interval, and the pass reads again
                log.warning(
                    "the writer's quiet pass could not read the epoch log's retention",
                    extra={"extra_data": {"error": str(error)}},
                )
                interval = quiet_pass_interval(None)
            await asyncio.sleep(interval.total_seconds())
            self._post(_Quiet())

    def _unfolded_or_in_flight(self, table: str) -> bool:
        """whether ``table`` has a change the full does not hold yet that this writer knows of: a commit's file queued,
        in the round, or in a share not folded; a file waiting to be confirmed; or a save of this process whose commit
        has not ended (an open write of the table, of any lane). Such a table's full is never moved past it.

        :param table: the table
        :ptype table: str
        :return: whether it has one
        :rtype: bool
        """
        return (
            any(name == table for name, _, _ in (*self._queued, *self._taken))
            or any(share[0] == table for share in self._pending)
            or bool(self._outside_round(table))
        )

    async def _advance_quiet(self) -> None:
        """move each quiet table's full to the epoch log's head, and owe a recovery for each whose full the log's
        retention passed or is of another incarnation than the log's (decision 28's, by key). Never raises but on cancellation: a failure is logged and counted,
        and the next round or quiet pass tries again.

        WHY (Pace, 2026-11-28, option A): a full's version is where a copy loading it walks the log from. A table
        nothing writes keeps the version it was published at, and once the log's retention passes it every copy that
        loads the full is judged ``aged_out`` and waits for a recovered full (the registry's ``BEHIND_REASONS``): a
        static table rebuilt at a writer's start hung the copy started a day later. A full whose table the log holds
        no epoch of after its oldest version, and with no change of it open here, holds every change up to the log's
        head, so its versions move there: the manifest alone, published again at the writer's term, every part file
        and its fingerprint as they were (``recovery_round`` carries an unreached part the same way). A write of the
        table not yet in the log lands past the head read here, and is walked as usual.

        Cost a pass: one read of the log's state and one of each folded table's newest epoch (NATS, by key), then in
        the worker one manifest read and, only when a version moves, one manifest written; no L3 read, no rows. Run
        once a burst of rounds ends (after a writer's start and after each fold round) and every quiet pass interval.

        :return: nothing
        :rtype: None
        """
        changes, term = self._changes, self._term
        if term is None or not isinstance(changes, EpochLogNewest):
            return
        # a table held fileless is never moved past its reset (the full would claim to hold it)
        judged = tuple(
            sorted(
                name
                for name in self.tables
                if name not in self._fresh and name not in self._recover and name not in self._fileless
            )
        )
        if not judged:
            return
        # the tables' owed files on the volume, listed BEFORE the log's head is read below: an owed file is written by
        # its owner only after it read the record naming it, so every file listed here has its record at or before
        # that head, and the walk up to it would name it were the record past the full's floor (_place_owed_left)
        owed_left = await self._owed_on_volume(judged)
        try:
            # each table judged by its newest record that is not quiet-time cleanup's, where the log says it (the same
            # keyed reads): a cleanup record changes nothing a reader sees, so it never makes a table written. WHY
            # (owner's ruling 2026-12-15, run 27): a table under cleanup always had a cleanup record past its full, so
            # its full never moved, and each new writer holding asked a refold of its states (_refold_stale) for nothing
            state, newest = await (
                changes.newest_data_epochs(judged)
                if isinstance(changes, EpochLogNewestData)
                else changes.newest_epochs(judged)
            )
        except GenerationUnavailableError as error:
            # NOSILENT: logged and counted; the next round or quiet pass reads the log again
            _QUIET_ROUNDS.labels(outcome="unreadable").inc()
            log.warning(
                "the writer's quiet pass could not read the epoch log; it reads again at the next round or pass",
                extra={"extra_data": {"error": str(error)}},
            )
            return
        if state is None:
            return
        # every command posted while the log was read applied first: a table owed meanwhile is left to its rebuild or
        # recovery, and a commit told meanwhile makes its table open
        self._drain()
        judged = tuple(
            name
            for name in judged
            if name not in self._fresh and name not in self._recover and name not in self._fileless
        )
        busy = tuple(name for name in judged if self._unfolded_or_in_flight(name))
        # placed at the floor this pass judges from, before the pass moves it: the previous full keeps that floor, so
        # both fulls hold the file as soon as the pass publishes
        await self._place_owed_left(owed_left, judged, f"{state.incarnation}:{state.last_seq}")
        listed = await self._listed_quiet(state, newest, judged, busy)
        asked, self._quiet_asked = self._quiet_asked, frozenset()
        try:
            answer: QuietRound = await self._workers.run(
                quiet_round,
                str(self.root),
                term,
                # judged by how far the log has aged out, never by a kept record holding its front (plan 2 T7b)
                (state.incarnation, state.held_from, state.last_seq),
                tuple((name, newest.get(name, 0)) for name in judged),
                busy,
                tuple(name for name in judged if name not in self._refolded),
                await self._pinned_fulls(),
                tuple(
                    (self.tables[name].plain(), tuple(sorted(files)))
                    for name in judged
                    if name not in self._refolded and (files := self._outside_round(name))
                ),
                tuple(sorted(asked.intersection(judged))),
                self._holding,
                listed,
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:  # prawduct:allow prawduct/broad-except -- a quiet pass never fails a write: contained, counted, tried again at the next round or pass
            _QUIET_ROUNDS.labels(outcome="failed").inc()
            contain(
                error,
                log=log,
                what="the writer's quiet pass over its fulls failed; tried again at the next round or pass",
            )
            return
        _QUIET_ROUNDS.labels(outcome=answer.outcome).inc()
        for name in answer.moved:
            _QUIET_MOVED.labels(table=name).inc()
        for name in answer.aged:
            self._owe_recovery(
                name, "log_lost", detail="the log's retention passed the full's floor: aged out, so recovered by key"
            )
        for name in answer.renewed:
            # owed here, run by the same rounds loop right after this pass (_owe_recovery sets the recheck): by key
            # from the table's unfolded delta files, as the writer's start recovers it (_relearn), never read whole
            self._owe_recovery(
                name,
                "new_incarnation",
                detail=f"a quiet table's full is of another incarnation than the log's ({state.incarnation})",
            )
        self._refold_stale(answer.stale)
        await self._restored_past(changes, state.incarnation, newest, answer.past)
        if answer.moved:
            log.info(
                "quiet tables' fulls moved to the epoch log's head: the manifest alone, no row read or written",
                extra={
                    "extra_data": {
                        "manifest": answer.manifest,
                        "tables": list(answer.moved),
                        "head": f"{state.incarnation}:{state.last_seq}",
                        "open": list(busy),
                        "quiet_by_list": [name for name, _ in listed if name in answer.moved],
                    }
                },
            )
        elif answer.outcome == "stale":
            log.warning(
                "a later writer's full is current: this writer's quiet pass publishes nothing",
                extra={"extra_data": {"term": term, "manifest": answer.manifest}},
            )

    async def _listed_quiet(
        self,
        state: ChangeLogState,
        newest: Mapping[str, int],
        judged: Sequence[str],
        busy: Sequence[str],
    ) -> tuple[tuple[str, str], ...]:
        """the judged tables the log alone would not move whose durable list says every record past the full's floor, up
        to the log's head, is quiet-time cleanup's own delete: each with that floor, for :func:`quiet_round` to move to
        the head (the manifest alone) when its floor is still the one judged here.

        Asked of a table not open whose floor the log's retention passed (else ``aged_out``: a recovery), or whose
        newest record that is not cleanup's, as the log names it, is past the floor. WHY (2026-12-16 cobalt dev:
        lsf_projections' floor :942421 stuck for a day under 38,180 cleanup entries, then 7 refused recoveries in 3
        minutes): cleanup records written before the hub named ``newest_data`` count as data in the log's read, and each
        later cleanup record of their key copies that value forward, so the log put data past the floor for ever; and
        once its retention passed the floor it could not say at all. The list's entries each say whether they are
        cleanup's (:func:`~threetears.core.collections.delta_list.delta_list_past`).

        Cost, by key: for each such table, the floor's list place, the list's blocks from it (``ceil(R / 128) + 1`` for R
        entries past the floor, in a worker) and the log's walk of the table's own records past where the list ends.
        A table whose list showed a write past its floor is not read again until its floor moves
        (:attr:`_listed_written`): a written table's next fold moves the floor, so a hot table pays one read a floor,
        never one a pass. A list that cannot cover the span answers nothing here: the table is judged as before (a
        recovery when aged out, loud), never moved on a guess.

        :param state: the log's state, as the pass read it
        :ptype state: ChangeLogState
        :param newest: each judged table's newest record that is not cleanup's, as the pass read it
        :ptype newest: Mapping[str, int]
        :param judged: the tables the pass judges
        :ptype judged: Sequence[str]
        :param busy: those with a change open here: never moved, so never read
        :ptype busy: Sequence[str]
        :return: each quiet table and the floor judged, as a token
        :rtype: tuple[tuple[str, str], ...]
        """
        changes = self._changes
        current = await acurrent_full_manifest(self.root) if changes is not None else None
        if changes is None or current is None:
            return ()
        head = f"{state.incarnation}:{state.last_seq}"
        quiet: list[tuple[str, str]] = []
        for name in judged:
            entry = current.tables.get(name)
            floor = entry.floor() if entry is not None else None
            if name in busy or floor is None or floor[0] != state.incarnation or state.last_seq <= floor[1]:
                continue
            if state.held_from <= floor[1] + 1 and newest.get(name, 0) <= floor[1]:
                continue  # the log alone moves it (quiet_round)
            at = f"{floor[0]}:{floor[1]}"
            if self._listed_written.get(name) == at:
                continue
            try:
                past = await self._list_past(changes, name, at, head)
            except GenerationUnavailableError as error:
                # NOSILENT: logged; the table is judged as before this pass, and the next pass reads again
                log.warning(
                    "the writer's quiet pass could not walk the log past a table's delta list; judged as before",
                    extra={"extra_data": {"table": name, "floor": at, "error": str(error)}},
                )
                continue
            if not past.complete:
                continue
            if past.written is not None:
                self._listed_written = with_entry(self._listed_written, name, at)
                continue
            quiet.append((name, at))
        return tuple(quiet)

    async def _restored_past(
        self, changes: EpochChangeReader, incarnation: str, newest: Mapping[str, int], past: Sequence[tuple[str, str]]
    ) -> None:
        """walk each table's records past its full (:func:`_walk_from`), that table only, one keyed read of the log: a
        restored record (:attr:`~threetears.core.collections.epoch_change.EpochChange.restored`) owes the table a
        recovery by key from its unfolded delta files, which publishes every part at the table's newest epoch, so at or
        past that record; a reset owes it a fresh start, as the writer's start does (:meth:`_relearn`). A record naming
        no file that is neither, nor quiet-time cleanup's own delete (a lost write's, a broker's:
        ``EpochChange.fileless_write``), keeps today's reading: the full is never moved past it, and no recovery is
        owed for a restored record beside it (the guard below).

        WHY: a copy hearing a restored record reads nothing from L3, so no pod pays bracket-sized L3 reads for one
        fault; it waits for the writer's full at or past it, and asks for it once (:meth:`full_owed`, which runs this
        pass). The writer never hears the log's records while it runs: this walk is how the record reaches it. It may
        vouch for the restored window from its delta files alone ONLY because every committed row of a delta-file table
        has its delta file saved before its commit (decision 11), or arrived by a reset; :meth:`_recover_table` says so
        too.

        :param changes: the epoch log
        :ptype changes: EpochChangeReader
        :param incarnation: the log's incarnation, as the pass read it
        :ptype incarnation: str
        :param newest: each judged table's newest epoch's sequence, as the pass read it
        :ptype newest: Mapping[str, int]
        :param past: each table to walk and the token to walk it from (:func:`quiet_round`'s)
        :ptype past: Sequence[tuple[str, str]]
        :return: nothing
        :rtype: None
        """
        for name, start in past:
            if name in self._fresh or name in self._recover:
                continue
            try:
                walk = await changes.changes_after(name, start, f"{incarnation}:{newest.get(name, 0)}")
            except GenerationUnavailableError as error:
                # NOSILENT: logged; the next pass (a round's end, a copy's ask, the interval) walks again
                log.warning(
                    "the writer's quiet pass could not walk a table's records past its full; it walks at the next pass",
                    extra={"extra_data": {"table": name, "from": start, "error": str(error)}},
                )
                return
            resets = [change.token for change in walk.changes if change.whole_table and change.reason == RESET_REASON]
            if resets:
                self._owe_fresh(name, "reset", detail=f"reset records {resets[:5]} past the full's {start}")
                continue
            restored = [change.token for change in walk.changes if change.restored]
            if not restored:
                continue
            # the guard: a record naming no file that no restore wrote is a write the delta files may not hold, so the
            # full is never vouched past it; copies waiting on the restored record stay stale, never missing
            if _held_back(name, walk, {"from": start, "restored": restored[:5]}):
                continue
            self._owe_recovery(
                name,
                "log_lost",
                detail=f"restored records {restored[:5]} past the full's {start}: recovered by key, its parts past them",
                restored_from=start,
            )

    async def _advance_lists(self) -> None:
        """add to each folded table's durable list every record the epoch log holds after the list's last token
        (:mod:`~threetears.core.collections.delta_list`): one walk of the log by key per table, then one write in the
        worker of each block the new entries reach (the open block replaced whole). Never raises but on cancellation:
        a failure is logged and counted, and the next round walks again from the same token, so a commit whose entry a
        crash or a failure kept out is written then, exactly.

        WHY here (owner, 2026-12-02, option E): the fold is the one writer under the write lease, and a walk of the log
        hears every record of the table (a commit split over several records, a load's intent and the hub's
        confirmation, cleanup), which the commits told to the fold do not carry. Run once a burst of rounds ends and
        every quiet pass interval, beside the quiet pass. A walk the log can no longer complete because its records aged
        out before any round heard them is written as a gap entry, never skipped.

        Then, where the log's head moved past what a table's list holds by its entries and its recorded reach, how far
        the walk reached is recorded (``delta_list``, "How far the walk reached"; owner, 2026-12-04, option A): one
        small file a table, all in one worker job (:meth:`_record_reaches`). A round whose head did not move reads no
        table's newest record for it and writes nothing.

        :return: nothing
        :rtype: None
        """
        changes, reader = self._changes, self._reader
        if changes is None or reader is None:
            return
        front: str | None = None
        heard: Mapping[str, _Heard] = {}
        state: ChangeLogState | None = None
        if isinstance(changes, EpochLogNewest):
            try:
                state, _ = await changes.newest_epochs(())
                if state is not None:
                    # a list begun now starts where the log holds every record, past what it aged out (a kept record
                    # holding the front says nothing of the unkept ones beside it: ChangeLogState.held_from)
                    front = f"{state.incarnation}:{max(state.held_from - 1, 0)}"
                    heard = await self._heard(changes, state.incarnation, state.last_seq)
            except GenerationUnavailableError as error:
                # NOSILENT: logged and counted; the next round reads the log again
                _LIST_ROUNDS.labels(outcome="unreadable").inc()
                log.warning(
                    "the writer could not read the epoch log's front for its delta lists; the next round reads again",
                    extra={"extra_data": {"error": str(error)}},
                )
                return
        for name in sorted(self.tables):
            try:
                await self._advance_list(name, reader.generations, changes, front, heard.get(name))
            except asyncio.CancelledError:
                raise
            except GenerationUnavailableError as error:
                # NOSILENT: logged and counted; the next round walks again from the same token
                _LIST_ROUNDS.labels(outcome="unreadable").inc()
                log.warning(
                    "the writer could not walk the epoch log for a table's delta list; the next round walks again",
                    extra={"extra_data": {"table": name, "error": str(error)}},
                )
            except DeltaListMismatchError as error:
                # NOSILENT: logged and counted. The list on the volume holds another entry where this writer numbered
                # one: another holding listed past where this writer last wrote (the writer's memory is behind the
                # volume). The table's held list is dropped, so the next round reads its head again by name (one read,
                # this table only) and walks the log from there; walked again from the same memory it met the same
                # refusal every round (dev, two pods on one volume: 21 rounds on 3 tables, until restart)
                _LIST_ROUNDS.labels(outcome="failed").inc()
                self._lists = without_entry(self._lists, name)
                self._reached = without_entry(self._reached, name)
                log.warning(
                    "a table's delta list holds another entry where the writer numbered one: another holding added to "
                    "it; the next round reads the list's head again and walks the log from there",
                    extra={"extra_data": {"table": name, "error": str(error)}},
                )
            except Exception as error:  # prawduct:allow prawduct/broad-except -- a list round never fails a write: contained, counted, walked again next round
                _LIST_ROUNDS.labels(outcome="failed").inc()
                contain(
                    error,
                    log=log,
                    what="the writer's round adding to a table's delta list failed; walked again next round",
                )
        await self._record_reaches()
        if state is not None:
            await self._ask_removals(state)

    async def _ask_removals(self, state: ChangeLogState) -> None:
        """ask the hub, once per table and point, to remove the change log's records the table's list holds and the
        log has aged past (plan 2 T7b): through the older of the list's newest listed record and how far the log aged
        out (``ChangeLogState.aged_out_through``). Nothing on a log that keeps no records, publishes no aged-out number,
        or with no remover named. Never raises but on cancellation: a failed ask is logged and counted, and asked again
        next round.

        Cost: no read (the round's own state read, and what the round listed). One request a table whose newest listed
        record the log aged past since its last ask: a table that listed nothing new asks nothing, so the asks follow
        the changes, never the tables or the rounds.

        :param state: the log, as this round read it
        :ptype state: ChangeLogState
        :return: nothing
        :rtype: None
        """
        remover = self._remover
        aged = state.aged_out_through
        if remover is None or not state.keeps_records or aged is None:
            return
        for name, newest in sorted(self._listed_newest.items()):
            parsed = split_generation_token(newest)
            if parsed is None or parsed[0] != state.incarnation:
                continue
            through = min(parsed[1], aged)
            asked = split_generation_token(self._removal_asked.get(name, ""))
            if through < state.first_seq or (asked is not None and asked[0] == parsed[0] and asked[1] >= through):
                # nothing of the list's at or below what the log aged out is still held, or it was asked already
                continue
            try:
                await remover(name, state.incarnation, through)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # prawduct:allow prawduct/broad-except -- an ask never fails a write: contained, counted, asked again next round
                _LISTED_REMOVALS.labels(outcome="failed").inc()
                contain(
                    error,
                    log=log,
                    what="asking the hub to remove a table's listed records from the change log failed; asked again "
                    "next round",
                )
                continue
            _LISTED_REMOVALS.labels(outcome="asked").inc()
            self._removal_asked = with_entry(self._removal_asked, name, f"{state.incarnation}:{through}")

    async def _heard(self, changes: EpochLogNewest, incarnation: str, head: int) -> Mapping[str, _Heard]:
        """what the list round must read of the log to say how far each table's walk reaches (``delta_list``, "How far
        the walk reached"): only for the tables whose list this writer does not already hold through the log's head
        ``head``; none, and no read, when the head did not move (a quiet database). In this order, for :func:`_vouched`:
        the log's state, then each such table's newest record (one ``newest_epochs`` call: state first, so a record at
        or before its head is seen), then, only if one of them holds none, the log's state again for its front.

        Cost: nothing on a round whose head did not move; else one state read and one by-key read of each table's
        newest record (NATS, the table's subject), and one more state read when a table has none in the log.

        :param changes: the epoch log
        :ptype changes: EpochLogNewest
        :param incarnation: the log's incarnation, as the round read it
        :ptype incarnation: str
        :param head: the log's newest sequence, as the round read it
        :ptype head: int
        :return: each table asked, onto what was heard of it; empty when none was asked or the log changed incarnation
        :rtype: Mapping[str, _Heard]
        :raises GenerationUnavailableError: when the log cannot be read
        """
        asked = tuple(
            name for name in sorted(self.tables) if not _holds_through(self._lists.get(name), incarnation, head)
        )
        if not asked:
            return {}
        state, newest = await changes.newest_epochs(asked)
        if state is None or state.incarnation != incarnation:
            return {}
        front_after: int | None = None
        if any(newest.get(name, 0) == 0 for name in asked):
            later, _ = await changes.newest_epochs(())
            if later is not None and later.incarnation == incarnation:
                front_after = later.held_from
        return {
            name: _Heard(
                incarnation=incarnation, head=state.last_seq, newest=newest.get(name, 0), front_after=front_after
            )
            for name in asked
        }

    async def _record_reaches(self) -> None:
        """record how far each table's walk reached (``delta_list``, "How far the walk reached") where this writer's
        list holds it past what the volume says: one worker job for every such table, one small file each, after the
        round's entries are written. None on a round where no table's point moved (a quiet database writes nothing).
        Never raises but on cancellation: a failure is logged and counted, and the next list round writes it again.

        WHY (owner, 2026-12-04, option A): a reader past a quiet table's list walked the log from its old last entry,
        which the log's retention let go, and was answered ``list_behind_log``: a whole recovered file because of age.

        :return: nothing
        :rtype: None
        """
        due = tuple(
            (name, held[0], held[2], held[1])
            for name, held in sorted(self._lists.items())
            if name in self.tables and _past(held[2], self._reached.get(name))
        )
        if not due:
            return
        try:
            written = await self._workers.run(_record_reach_job, str(self.root), due)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # prawduct:allow prawduct/broad-except -- a list round never fails a write: contained, counted, recorded again next round
            _LIST_ROUNDS.labels(outcome="failed").inc()
            contain(error, log=log, what="recording how far the writer's walk of the log reached failed; next round")
            return
        for name, size in written:
            _LIST_BYTES.labels(table=name).inc(size)
        _LIST_ROUNDS.labels(outcome="reached").inc()
        reached = dict(self._reached)  # function-local: replaced whole below
        reached.update((name, token) for name, _, token, _ in due)
        self._reached = MappingProxyType(reached)

    async def _advance_list(
        self,
        name: str,
        generations: GenerationSource,
        changes: EpochChangeReader,
        front: str | None,
        heard: _Heard | None = None,
    ) -> None:
        """one table's part of :meth:`_advance_lists`.

        :param name: the table
        :ptype name: str
        :param generations: the writer's generation source: the table's newest record
        :ptype generations: GenerationSource
        :param changes: the epoch log
        :ptype changes: EpochChangeReader
        :param front: the token before the oldest record the log holds, where a list started now starts; None when the
            log cannot say (the list then starts at the table's generation)
        :ptype front: str | None
        :param heard: what the round read of the log for the table's point (:meth:`_heard`); None when it read none
            (the list already holds the log's head, or the log cannot say): the point then stays where it is
        :ptype heard: _Heard | None
        :return: nothing
        :rtype: None
        :raises GenerationUnavailableError: when the generation or the log cannot be read
        """
        now = await generations.current(name)
        parsed = split_generation_token(now)
        if parsed is None:
            return
        incarnation, newest = parsed
        held = self._lists.get(name)
        started = held is not None and held[0] == incarnation
        starts_after = now
        begun = False
        if held is None or held[0] != incarnation:
            # key: (table, incarnation); the list's newest block by name, then (a list there) its recorded reach, one
            # small file by name. Once per table, incarnation and holding (and after the list refused an entry), never
            # a round
            head = await self._workers.run(delta_list_head_job, str(self.root), name, incarnation)
            reach = None if head is None else await self._workers.run(_reach_job, str(self.root), name, incarnation)
            if head is None:
                same = front is not None and front.rpartition(":")[0] == incarnation
                starts_after = front if same and front is not None else now
                held = (incarnation, 0, starts_after)
                begun = True
                self._reached = without_entry(self._reached, name)
            else:
                # the list holds every record through its newest entry, or through its recorded reach when that names
                # the same newest entry (a reach naming a later one is not trusted: delta_list._trusted_reach)
                trusted = _trusted_reach(reach, head[0])
                through = trusted if trusted is not None and _past(trusted, head[1]) else head[1]
                held = (incarnation, head[0], through)
                # the newest record the list names: what a first ask to remove listed records may reach after a start
                self._listed_newest = with_entry(self._listed_newest, name, head[1])
                self._reached = with_entry(self._reached, name, through)
        _, position, through = held
        entries: list[tuple[Any, ...]] = []
        # the newest record this round's entries carry the list past (listed, or inside a gap entry's span)
        passed: str | None = None
        if split_generation_token(through) is not None and newest > int(through.rpartition(":")[2]):
            # judged by each key's chain (plan 2 T7b, option B): a list past the log's age lists the kept records it
            # still holds where each names the one before it back to the list's last, and writes the gap entry below
            # where a link does not meet (a record left the log) or none can say (a record a writer built before the
            # chain appended, or the span after a key's last record), never a skip
            walk = await changes.changes_after(name, through, now)
            fileless = self._fileless_past_full(name, walk) if name not in self._fileless else None
            if fileless is not None:
                # met by a running writer as by a start (:meth:`_relearn`): counted, nothing of the table folded past
                # it, the error handed to whoever awaits the fold. The record is still listed below: the list follows
                # the log, and a reader reaching it is told what the log holds
                self._hand_on_fileless(self._met_fileless(name, fileless))
            elif name not in self._fileless:
                # a running writer folds the commits told to it and marks asked parts current to the newest one told
                # (_current_parts), never reading the log between: a write naming no file appended meanwhile would be
                # passed unread. This walk is where the running writer hears it, so it holds the table here as its
                # start does (_relearn). Bound: a commit folded in the burst before this walk may already have moved
                # a part past the record; the hold stops every fold after it
                unread = self._unread_past_full(name, walk)
                if unread:
                    self._hold_unread(name, unread, by="a running writer's list walk")
            if walk.complete:
                # the owner hears an owed file as its list follows its tables' records by key (no other read): written
                # before the list moves past it, so a failed write is met again by the next round's walk
                await self._confirm_owed(name, walk.changes)
                # each owed file placed by its record as the list hears it, so it is deleted once the fulls' floors and
                # every copy are past it (2026-12-16 cobalt dev: an owed reset file of lsf_projections, never covered by
                # its name, sat on the volume for every later recovery to meet)
                self._place_owed(
                    {
                        change.delta_file: change.token
                        for change in walk.changes
                        if change.delta_file_owed is not None and change.delta_file is not None
                    }
                )
                entries = list(await delta_list_entries(position + 1, walk.changes))
                passed = walk.changes[-1].token if walk.changes else None
            elif walk.reason in ("aged_out", RECORD_DROPPED):
                # WHY (owner's ruling 2026-12-04): a record the log dropped is gone for good, as one retention took: a
                # record is never "not yet" on this walk. Walked again, it met the same drop every round, and the
                # table's list never moved again; it is the same gap
                entries = [delta_list_gap(position + 1, through, now)]
                # the list is past every record of the span, kept ones included: they may leave the log once it aged
                # past them, or a kept record the list will never read would hold the log's room for ever
                passed = now
                _LIST_ROUNDS.labels(outcome="gap").inc()
                log.warning(
                    "records of a table left the epoch log before the writer listed them: its delta list names the "
                    "span as a gap, and a reader reaching it is told so",
                    extra={"extra_data": {"table": name, "after": through, "upto": now, "reason": walk.reason}},
                )
            else:
                # the log moved under the walk (record_missing: another incarnation, or gone mid-walk): the next round
                # reads the table's generation again and walks the log as it then is
                _LIST_ROUNDS.labels(outcome="unreadable").inc()
                log.warning(
                    "the epoch log moved under the walk for a table's delta list; the next round walks the log as it "
                    "then is",
                    extra={"extra_data": {"table": name, "after": through, "upto": now, "reason": walk.reason}},
                )
                return
            through = now
        listed = through  # the list's end by its entries once this round's are written
        # how far the walk vouches the list holds every record: past its end to the log's head, where it can say so
        # (delta_list, "How far the walk reached"); recorded by _record_reaches after this round's entries are written
        through = _vouched(through, heard)
        if entries or not started:
            files, size = await self._workers.run(
                append_delta_list_job, str(self.root), name, incarnation, starts_after, tuple(entries)
            )
            if entries:
                position = int(entries[-1][0])
                _LIST_ENTRIES.labels(table=name).inc(len(entries))
                if passed is not None:
                    self._listed_newest = with_entry(self._listed_newest, name, passed)
            _LIST_BYTES.labels(table=name).inc(size)
            _LIST_ROUNDS.labels(outcome="written" if files else "current").inc()
            if entries or begun:
                # the volume now holds the list through these entries (or, begun now, through where it starts)
                self._reached = with_entry(self._reached, name, listed)
        else:
            _LIST_ROUNDS.labels(outcome="current").inc()
        self._lists = with_entry(self._lists, name, (incarnation, position, through))

    def _fileless_past_full(self, name: str, walk: EpochWalk) -> str | None:
        """the first whole-table reset record naming no file in ``walk`` (:func:`_fileless_reset`) past the floor this
        holding's start judged the table's log from (:attr:`_judged_floors`): the full held every record at or below
        it. With no such floor (the table had no full at the start: rebuilt or recovered then), every such record is
        judged as before. A complete walk only.

        WHY (dev, 2026-12-09): a list begun at the log's front (``delta_list``, owner 2026-12-04) walks every record
        the log still holds, older than the full. Its first walk on dev met resets naming no file that an older line
        wrote, which the full already covered (the writer's own start walks from the floor and met none); each was
        judged a fault, so 14 tables were held fileless by one replica and its first load failed. Such a record is
        history: listed, never marked, nothing handed on. One above the floor stays the fault it is.

        Why the start's floor and not the manifest now: a round folds a commit told before the list's walk after it
        meets the reset, so the full may already sit past a reset no one judged (pinned by test_delta_list.py::
        test_a_fileless_reset_above_the_full_is_met_past_an_older_one_the_full_covers).

        Cost: nothing read; the floor is the manifest the start already read.

        :param name: the table
        :ptype name: str
        :param walk: the list's walk of the table's records
        :ptype walk: EpochWalk
        :return: its generation token, or None when every such record is history (or none was met)
        :rtype: str | None
        """
        floor = self._judged_floors.get(name)
        found = None
        if walk.complete:
            found = _fileless_reset(
                [change for change in walk.changes if floor is None or not _counted_by(change.token, floor)]
            )
            if found is None and _fileless_reset(walk.changes) is not None:
                log.info(
                    "a delta list walked past a whole-table reset naming no file that the full already holds: "
                    "listed as history, the table folds on",
                    extra={"extra_data": {"table": name, "floor": None if floor is None else f"{floor[0]}:{floor[1]}"}},
                )
        return found

    def _unread_past_full(self, name: str, walk: EpochWalk) -> list[str]:
        """the writes naming no delta file that no restore wrote (:func:`_unread_writes`) in ``walk`` past the floor
        this holding's start judged the table's log from (:attr:`_judged_floors`), as :meth:`_fileless_past_full` judges
        resets: one at or below it the full already holds (the start judged the span), so it is history. With no such
        floor every one is judged. A rebuild from L3 or a new log's first recovery in this holding moves the floor to
        where it published (:attr:`_vouched_floors`).

        Cost: nothing read; the walk is the list's own.

        :param name: the table
        :ptype name: str
        :param walk: the list's walk of the table's records
        :ptype walk: EpochWalk
        :return: their tokens, oldest first; empty when none is past the floor
        :rtype: list[str]
        """
        floor = self._vouched_floors.get(name) or self._judged_floors.get(name)
        if floor is None:
            return _unread_writes(walk.changes)
        # a record of another incarnation than the floor's is the new log's after a lost log: the table is owed the
        # recovery by key that renews its full (the quiet pass's renewed), whose floor this walk judges from after it;
        # a restore writes its own records there naming no file by design, so held here it was never renewed
        return _unread_writes(
            [
                change
                for change in walk.changes
                if (parsed := split_generation_token(change.token)) is not None
                and parsed[0] == floor[0]
                and parsed[1] > floor[1]
            ]
        )

    async def _thin_lists(self, gone: Collection[str]) -> None:
        """in the delete step that deleted ``gone``, remove each table's list blocks whose every file is gone
        (:func:`~threetears.core.collections.delta_list.thin_delta_list_job`): the list kept exactly as long as the
        files. Never raises but on cancellation.

        :param gone: the delta files just deleted
        :ptype gone: Collection[str]
        :return: nothing
        :rtype: None
        """
        for name in sorted({file.split("/", 1)[0] for file in gone}):
            held = self._lists.get(name)
            if held is None:
                continue
            try:
                await self._workers.run(thin_delta_list_job, str(self.root), name, held[0])
            except asyncio.CancelledError:
                raise
            except Exception as error:  # prawduct:allow prawduct/broad-except -- thinning never fails a write: contained, tried at the next delete
                contain(error, log=log, what="thinning a table's delta list after its files were deleted failed")

    async def _owed_resets_past(
        self, name: str, token: str, files: Sequence[str]
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """among a recovery's leftover ``files``, the owed files (``owed-<uuid7 hex>``, which carry no write version)
        the log's walk from the full's floor to the generation the recovery read places: the ``cleared`` ones it names
        as resets past every record the full holds, and those it names not at all, which the full already holds. Both
        empty when no file is of the unversioned name (no read of the log), or the walk is not complete or not of the
        full's incarnation.

        WHY past (cobalt dev 2026-12-12): an owed file is named ``owed-<uuid7 hex>`` by whoever records it (the hub's
        lost write or log restore), with no write version, so the recovery cannot place it among the versioned files by
        name and refused its clear every try (seven lsf tables after a report set's reset, 390 ERROR lines in 15
        minutes, never ending). The log places it: a record past the full's floor is a change the full does not hold,
        so the reset came after every row the full holds, and every row L3 holds now was written by the reset or a
        write after it, each with its file saved first (decision 11), uncovered, so a leftover here.

        WHY held (cobalt dev 2026-12-12, reversing the earlier rule that refused the recovery over an owed file the walk
        past the floor does not name, as one it could not place): a cold start after a hub
        reset publishes the full AT the reset record (11:14:06.708Z, lsf_projections at ``:702921``, 0 rows; again
        12:21:52.945Z at ``:711043``), and the list walk, which starts at the log's front below the full, writes the
        owed clear for that same record 0.9 s later (11:14:07.623Z, 12:21:53.797Z). The name never reads as covered
        and an unversioned file is never dropped, so every later recovery of the table met it, and the walk past the
        floor, exclusive, never named it: refused once a minute, ``failed_in_a_row`` 20 and rising, through a pod roll
        and the next reset. An owed file is only ever written from its record, so when the walk past the floor is
        complete and of the full's incarnation, a record past the floor naming it would be in it: one it does not name
        is at or below the floor, held by the full. Its clear is not applied and nothing is read for it, so it wipes
        nothing either way; an incomplete walk or another incarnation's places nothing, and the clear is refused as
        before (:func:`recovery_reach_job`).

        Cost: one keyed read of the log for the records past the full, only for a recovery with a leftover file of the
        unversioned name; none otherwise.

        :param name: the table
        :ptype name: str
        :param token: the generation the recovery read
        :ptype token: str
        :param files: the leftover files the recovery reads
        :ptype files: Sequence[str]
        :return: the owed reset clears among ``files`` the log places past the full, and the owed files among ``files``
            the full holds
        :rtype: tuple[tuple[str, ...], tuple[str, ...]]
        :raises GenerationUnavailableError: when the log cannot be read; the caller logs, counts and retries it
        """
        unversioned = frozenset(file for file in files if delta_file_version(file) is None)
        changes = self._changes
        found: tuple[str, ...] = ()
        held: tuple[str, ...] = ()
        current = await acurrent_full_manifest(self.root) if unversioned and changes is not None else None
        entry = current.tables.get(name) if current is not None else None
        floor = entry.floor() if entry is not None else None
        read_at = split_generation_token(token)
        if changes is not None and floor is not None and read_at is not None and read_at[0] == floor[0]:
            at = f"{floor[0]}:{floor[1]}"
            walk = await changes.changes_after(name, at, token)
            # each owed file named past the floor as a reset's clear, with its record's token: function-local
            cleared: dict[str, str] = {}
            named: frozenset[str] | None = None
            if walk.complete:
                cleared = {
                    change.delta_file: change.token
                    for change in walk.changes
                    if change.delta_file_owed == OWED_CLEARED
                    and change.delta_file is not None
                    and change.delta_file in unversioned
                }
                named = frozenset(change.delta_file for change in walk.changes if change.delta_file is not None)
            else:
                # WHY (2026-12-16 cobalt dev: lsf_projections, the log aged past its floor :942421, the hub's owed reset
                # listed at :941718 below it, refused every try, 7 refusals in 3 minutes): the log no longer places the
                # file, the durable list does, from the floor, by key (delta_list_past: the floor's place, then its
                # blocks, then the log's tail after the list). The same rule as the walk's: named past the floor as a
                # clear, a reset past every row the full holds; not named, its record is at or below the floor, the full
                # holds it. A list that cannot cover the span places nothing, and the clear is refused as before
                past = await self._list_past(changes, name, at, token, files=sorted(unversioned))
                if past.complete:
                    cleared = dict(past.cleared)
                    named = past.named
            if named is not None:
                found = tuple(sorted(cleared))
                held = tuple(sorted(file for file in unversioned if _is_owed_name(file) and file not in named))
                # each placed by its record: held ones at or below the floor, cleared ones at their own record. Deleted
                # once both fulls' floors are past it and every copy is (_delete_covered), so no later recovery meets
                # it again (an owed file carries no version, so no full ever covers it by its name)
                self._place_owed({**dict.fromkeys(held, at), **{file: cleared[file] for file in found}})
        return found, held

    async def _list_past(
        self, changes: EpochChangeReader, name: str, floor: str, upto: str, *, files: Sequence[str] = ()
    ) -> DeltaListPast:
        """what ``name``'s records past its full's ``floor`` up to ``upto`` are, from its durable list and the log's tail
        after it (:func:`~threetears.core.collections.delta_list.delta_list_past`, read by key from the floor's place).
        A list that disagrees with itself or cannot be read is answered not complete, said at WARNING: the caller then
        keeps its loud answer (a recovery owed, an owed clear refused), never a guess.

        :param changes: the epoch log
        :ptype changes: EpochChangeReader
        :param name: the table
        :ptype name: str
        :param floor: the full's floor, a token
        :ptype floor: str
        :param upto: where the span ends, a token
        :ptype upto: str
        :param files: files whose naming past the floor is asked
        :ptype files: Sequence[str]
        :return: the answer
        :rtype: DeltaListPast
        :raises GenerationUnavailableError: when the log cannot be read; the caller's own handling of an unreadable log
        """
        try:
            return await delta_list_past(changes, self.root, name, floor, upto, files=files, workers=self._workers)
        except asyncio.CancelledError, GenerationUnavailableError:
            raise
        except Exception as error:  # prawduct:allow prawduct/broad-except -- a list that cannot say is answered not complete: the caller keeps its loud answer
            contain(
                error,
                log=log,
                what="a table's delta list could not be read past its full's floor: the writer judges it as before",
                extra={"table": name, "floor": floor, "upto": upto},
            )
            return DeltaListPast(complete=False, reason="list_unreadable")

    def _place_owed(self, placed: Mapping[str, str]) -> None:
        """remember each owed file (``owed-<uuid7 hex>``) of ``placed`` with a token at or past its record, so the delete
        step lets it go once both fulls' floors of its table and every copy are past it (:meth:`_delete_covered`).
        Remembered only when the fold deletes (``retention="delete"``): a fold that keeps its files keeps these too
        (decision 51). A file placed already keeps the lower token.

        :param placed: each owed file onto the token
        :ptype placed: Mapping[str, str]
        :return: nothing
        :rtype: None
        """
        if self.retention != "delete":
            return
        known = dict(self._owed_at)  # function-local: replaced whole below
        for file, token in placed.items():
            if not _is_owed_name(file):
                continue
            held = known.get(file)
            if held is None or not _past(token, held):
                known[file] = token
        if known != self._owed_at:
            self._owed_at = MappingProxyType(known)

    async def _owed_on_volume(self, judged: Sequence[str]) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """the owed files (``owed-<uuid7 hex>``) on the volume of each of ``judged`` whose owed files the quiet pass
        looks at (:meth:`_place_owed_left`): not looked at yet this holding, or with leftovers not placed. Nothing when
        the fold keeps its files (decision 51: an owed file is kept like any delta file).

        Read: one listing of each such table's own directory, by name (``<table>/owed-*.arrow``), off the event loop;
        no file opened, no row read. Under ``retention="delete"`` that directory holds only the delta files no full
        covers yet and these, a handful; a table placed in full is not listed again this holding.

        :param judged: the tables the quiet pass judges
        :ptype judged: Sequence[str]
        :return: each looked-at table with its owed files (none for a table with none)
        :rtype: tuple[tuple[str, tuple[str, ...]], ...]
        :raises OSError: never: a volume that fails the listing is logged, and those tables are looked at next pass
        """
        if self.retention != "delete":
            return ()
        looked = self._owed_looked
        look = tuple(name for name in judged if name not in looked or looked[name] is not None)
        if not look:
            return ()
        try:
            return await asyncio.to_thread(_owed_files_of, self.root, look)
        except OSError as error:
            # NOSILENT: logged; nothing placed, so nothing deleted, and the next quiet pass lists again
            log.warning(
                "the writer's quiet pass could not list tables' owed files on the volume; it lists again next pass",
                extra={"extra_data": {"tables": list(look[:20]), "error": repr(error)}},
            )
            return ()

    async def _place_owed_left(
        self, owed_left: Sequence[tuple[str, tuple[str, ...]]], judged: Sequence[str], head: str
    ) -> None:
        """place each owed file on the volume (``owed_left``, :meth:`_owed_on_volume`) that no record walk of this
        holding placed, by the rule a recovery places its own (:meth:`_owed_resets_past`): one the log's walk, or the
        durable list, from the full's floor up to ``head`` does not name is held by the full, placed at the floor; one
        it names as a reset's clear is placed at its record. :meth:`_delete_covered` then deletes it once both fulls'
        floors and every copy are past it. A span the walk and the list cannot cover places nothing: the file is kept
        (never deleted on a guess), its table read again only once its floor moves.

        WHY (2026-12-16 cobalt dev: ``lsf_projections/owed-01a2771256627783991d9eb66a3becd9.arrow``, its record
        ``:941718``, the full's floor ``:942421``): only a record walk placed an owed file (the start's, the list round's,
        a recovery's), and none walks below the floor. Once the quiet pass moved a full whose log had aged past its
        floor, no recovery ran, so an owed file listed below it was never placed and never deleted; it sat on the volume
        (an owed file carries no write version, so no full covers it by its name). Prod's older release likely left the
        same.

        Reads, by key, only for a table with an owed file on the volume not placed: the table's walk past its floor to
        ``head`` (the log's records of that table, or the list's blocks from the floor's place, ``ceil(R / 128) + 1`` for
        R entries, in a worker), never below the floor. ``head`` is read after the files were listed, so each file's
        record is at or before it (an owed file is written only after its record was read).

        :param owed_left: each looked-at table and its owed files on the volume
        :ptype owed_left: Sequence[tuple[str, tuple[str, ...]]]
        :param judged: the tables the pass still judges (none owed a rebuild or a recovery: those place their own)
        :ptype judged: Sequence[str]
        :param head: the log's head the pass read, after the listing
        :ptype head: str
        :return: nothing
        :rtype: None
        """
        if not owed_left:
            return
        current = await acurrent_full_manifest(self.root)
        if current is None:
            return
        still = frozenset(judged)  # function-local: read-only
        for name, files in owed_left:
            if name not in still:
                continue
            left = tuple(file for file in files if file not in self._owed_at)
            if not left:
                self._owed_looked = with_entry(self._owed_looked, name, None)
                continue
            entry = current.tables.get(name)
            floor = entry.floor() if entry is not None else None
            if floor is None:
                continue
            at = f"{floor[0]}:{floor[1]}"
            if self._owed_looked.get(name) == at:
                continue  # judged at this floor already: read again once it moves
            try:
                await self._owed_resets_past(name, head, left)
            except GenerationUnavailableError as error:
                # NOSILENT: logged; nothing placed, so the files are kept, and the next quiet pass reads again
                log.warning(
                    "the writer's quiet pass could not walk the log past a table's floor to place its owed files; kept",
                    extra={"extra_data": {"table": name, "floor": at, "files": list(left[:20]), "error": str(error)}},
                )
                continue
            unplaced = tuple(file for file in left if file not in self._owed_at)
            self._owed_looked = with_entry(self._owed_looked, name, at if unplaced else None)
            log.info(
                "owed delta files left on the volume placed by the full's floor: each is deleted once both fulls and "
                "every copy are past it; any left unplaced are kept",
                extra={
                    "extra_data": {
                        "table": name,
                        "floor": at,
                        "upto": head,
                        "placed": [file for file in left if file not in unplaced][:20],
                        "kept": list(unplaced[:20]),
                    }
                },
            )

    async def _held_past(self, *, changes: EpochChangeReader | None, name: str, start: str, token: str) -> bool:
        """walk ``name``'s records from ``start`` to ``token`` once more, after a restored record's recovery read its
        generation: whether a record naming no file that no restore wrote is now inside the span it would vouch for
        (:meth:`_restored_past`'s guard, for a record appended after that pass's walk). Said and counted as there.

        Cost: one keyed read of the log for each recovery a restored record owed, its records from the pass's start to
        the generation read; none for any other recovery.

        :param changes: the epoch log
        :ptype changes: EpochChangeReader | None
        :param name: the table
        :ptype name: str
        :param start: where the pass's walk began
        :ptype start: str
        :param token: the generation the recovery read
        :ptype token: str
        :return: whether the recovery is held back
        :rtype: bool
        :raises GenerationUnavailableError: when the log cannot be read; the caller logs, counts and retries it
        """
        if changes is None:
            return False
        walk = await changes.changes_after(name, start, token)
        return _held_back(name, walk, {"from": start, "generation": token})

    def _refold_stale(self, stale: Sequence[tuple[str, tuple[str, ...]]]) -> None:
        """ask the next round to fold each stale state (:func:`_stale_scopes`) whatever its share of its part, as a
        copy's ask does (:meth:`fold_states`): the round folds its open deltas from the volume files in the worker and
        marks its part current (:func:`_current_parts`), and the quiet pass after that round moves the table's full to
        the log's head when nothing of it was written since. Asked once per table until the next commit told or quiet
        pass interval (:attr:`_refolded`). A table with a file outside the round is asked only the states that file
        does not reach (:func:`quiet_round` leaves the rest out), whose parts can be marked current past it.

        WHY (Pace, 2026-12-02, option A, fold side): decision 10 folds a state only once its deltas reach half its
        part, and :func:`_quiet_entry` moves a full only when nothing of its table was written after its floor. A state
        written a row at a time never reached half while its table was always written after the floor, so its part kept
        a version the log's retention passed, and every copy starting from that full was judged ``aged_out`` (dev
        2026-12-02, calls 19 minutes after a pod start). Cost: no L3 read or write; volume reads of the stale states'
        parts and open deltas alone, once per half a log window at most.

        :param stale: each table's stale states, as scopes
        :ptype stale: Sequence[tuple[str, tuple[str, ...]]]
        :return: nothing
        :rtype: None
        """
        # a table with a file no round carries (a commit not ended, a file waiting to be confirmed) is asked only the
        # states it does not reach (quiet_round): _current_parts marks those, and never one it reaches
        asked = tuple(
            (name, frozenset(scopes))
            for name, scopes in stale
            if scopes and name not in self._refolded and name not in self._fresh and name not in self._recover
        )
        if not asked:
            return
        for name, scopes in asked:
            self._forced = _with_asks(self._forced, name, dict.fromkeys(scopes, ""))
            _QUIET_REFOLDS.labels(table=name).inc()
        self._refolded = self._refolded | {name for name, _ in asked}
        log.info(
            "states whose parts are in the older half of the epoch log's window fold now, whatever their share: their "
            "full stays inside the log's retention",
            extra={"extra_data": {"tables": {name: sorted(scopes) for name, scopes in asked}}},
        )

    async def _relearned(self) -> bool:
        """walk the epoch log for each start applied (:meth:`_relearn`). A walk that fails answers every start waiting
        with its error, and the rounds end: a fold without the deltas it would not know of would publish parts lacking
        their rows, so the writer's start fails and is tried again.

        Before any walk, every folded table's durable list is begun (:func:`~threetears.core.collections.delta_list.
        begin_delta_list_job`): the start rebuilds and recovers after this, so no full of a table is published, nor
        moved onto a new log, ahead of its begun list, and a reader holding a token of it before the writer's first
        list round waits (``list_not_started``) rather than being told no writer lists it (``no_list``, final). This
        also mends a volume a writer left with a full and no begun list (one built before this, or one that died
        between its publish and its first list round). A list that cannot be begun fails the start the same way, so
        nothing is published without it.

        :return: whether every walk was read and every list begun
        :rtype: bool
        """
        starts, self._relearning = self._relearning, ()
        try:
            begun = await asyncio.to_thread(begin_delta_list_job, str(self.root), tuple(sorted(self.tables)))
            if begun:
                log.info(
                    "the writer began its tables' delta lists before publishing anything of them",
                    extra={"extra_data": {"tables": list(begun)}},
                )
            for started in starts:
                await self._relearn(started.reader.generations, started.changes)
        except (GenerationUnavailableError, OSError, FilelessResetError) as error:
            # the log could not be read, or a list could not be begun on the volume: handed to the starts waiting,
            # which raise it, and the writer's start is tried again. A reset naming no file is handed on the same way:
            # its start fails, and nothing is folded or rebuilt
            answers, self._answers = self._answers, ()
            self._starting = None
            for answer in answers:
                if not answer.done():
                    answer.set_exception(error)
            return False
        return True

    async def _hand_lost_to_recovery(
        self, taken: Sequence[tuple[str, str, str]], pending: Sequence[_Share], *, unreadable: str | None
    ) -> tuple[str, ...]:
        """after a failed round, the faults the same round can never get past: a file it folds that the volume no
        longer has, and the file it found on the volume but unreadable (``unreadable``, its failure's
        :class:`_RoundFileUnreadableError`). Each such file is handed to a recovery by key as a lost file
        (:meth:`recover_table`'s, decisions 28 and 29: its change read from L3 by its record's keys or states, never
        from the file), and its queue entries and shares let go, so the round of every other file, every other table's
        too, is tried again without it. Only that file: never the queue, never a whole-table read.

        Which faults count as which. Gone: the existence check below finds no file under the name. Unreadable: the
        round's read raised :class:`~threetears.core.collections.delta_files.DeltaFileUnreadableError` for it, which
        the volume reader raises only for the file's own bytes (:func:`_read_round_delta`: a checksum that does not
        hold, no checksum trailer, Arrow refusing bytes whose checksum holds, an errno-less ``OSError`` from the
        decoder): files are renamed to their name only once written whole, so a retry reads the same bytes and can
        only fail again. Any other failure keeps every file for the
        same round (:data:`_ROUND_RETRY_WAITS`): an ``OSError`` carrying an errno is the volume's answer (EIO, ESTALE,
        a mount gone), which may pass, as may a part the round could not write. One existence check a file of the
        round, in a thread, each looked up by its name, never a listing; a volume error there
        (:func:`~threetears.core.collections.volume_lookup.files_on_volume`) hands
        nothing on and the round takes its wait.

        :param taken: the commits the failed round took, put back in the queue
        :ptype taken: Sequence[tuple[str, str, str]]
        :param pending: the shares the failed round carried, still held
        :ptype pending: Sequence[_Share]
        :param unreadable: the delta file the round's failure named unreadable; None when it named none
        :ptype unreadable: str | None
        :return: the files handed to a recovery
        :rtype: tuple[str, ...]
        """
        epochs = {(table, file): token for table, file, token in taken} | {
            (share[0], share[2]): share[3] for share in pending
        }
        files = sorted({file for _, file in epochs})
        try:
            present = set(await asyncio.to_thread(files_on_volume, self.root, files))
        except OSError as error:
            # the volume's error, not its answer: no file is known gone or known damaged, so none is handed on and the
            # round keeps every file for its wait (an L3 read by key for a file still there costs every row it named)
            contain(
                error,
                log=log,
                what="a failed delta fold round's files could not be looked up on the volume: none is taken for gone, "
                "and the round is tried again after its wait",
                extra={"files": len(files)},
            )
            return ()
        gone = tuple(file for file in files if file not in present)
        damaged = tuple(file for file in files if file == unreadable and file in present)
        if not gone and not damaged:
            return ()
        lost = frozenset(gone) | frozenset(damaged)
        for (table, file), token in sorted(epochs.items()):
            if file not in lost or table not in self.tables:
                continue
            if file in damaged:
                _UNREADABLE_FILES.labels(table=table).inc()
            if table in self._fresh:
                continue  # a table owed a rebuild reads L3 whole: it holds the lost file's change
            self._apply_lost(_LostFile(table=table, epoch=token, file=file))
        self._queued = tuple(item for item in self._queued if item[1] not in lost)
        self._pending = tuple(share for share in self._pending if share[2] not in lost)
        if gone:
            log.warning(
                "a failed delta fold round's files are gone from the volume: each is recovered by key as a lost file, "
                "and the round of the rest is tried again without it",
                extra={"extra_data": {"files": list(gone[:20]), "count": len(gone)}},
            )
        if damaged:
            log.warning(
                "a failed delta fold round's file is on the volume but unreadable: it is recovered by key as a lost "
                "file, never read again, and the round of the rest is tried again without it",
                extra={"extra_data": {"files": list(damaged), "count": len(damaged)}},
            )
        return tuple(sorted(lost))

    def _wait_after(self, failures: int) -> float:
        """the wait before a step failed ``failures`` times in a row is tried again: ``retry_waits``' first, doubled each
        failure after it, up to its longest.

        :param failures: the failures in a row, at least one
        :ptype failures: int
        :return: the seconds
        :rtype: float
        """
        first, longest = self._retry_waits
        return float(min(longest, first * 2 ** min(failures - 1, 32)))

    def _rechecked(self, *, failed: bool) -> None:
        """after the recheck's rebuilds and recoveries: one that failed (each logged and counted where it failed) owes
        the recheck's own wait, doubled each recheck failed in a row (:meth:`_recheck_later`); none failed sets the
        count back.

        :param failed: whether a rebuild or a recovery failed
        :ptype failed: bool
        :return: nothing
        :rtype: None
        """
        if not failed:
            self._failed_rechecks = 0
            return
        self._failed_rechecks += 1
        wait = self._wait_after(self._failed_rechecks)
        self._recheck_later(wait)
        log.warning(
            "a rebuild or recovery failed: it is tried again after a wait, however many commits come meanwhile",
            extra={"extra_data": {"failed_in_a_row": self._failed_rechecks, "retry_seconds": wait}},
        )

    def _recheck_later(self, wait: float) -> None:
        """try the failed rebuilds and recoveries again after ``wait`` seconds (:meth:`_recheck_after`), none tried
        before it ends; fold rounds run meanwhile, gated only by their own wait (:meth:`_retry`). A wait owed before is
        replaced.

        :param wait: the seconds
        :ptype wait: float
        :return: nothing
        :rtype: None
        """
        owed, self._recheck_task = self._recheck_task, None
        if owed is not None:
            owed.cancel()
        self._recheck_waiting = True
        self._recheck_task = asyncio.get_running_loop().create_task(
            self._recheck_after(wait), name="delta folds recheck retry"
        )

    async def _recheck_after(self, wait: float) -> None:
        """start the rounds after ``wait`` seconds: the rebuild or recovery still owed runs first. A round running then
        (a commit's) runs it at its next turn.

        :param wait: the seconds
        :ptype wait: float
        :return: nothing
        :rtype: None
        """
        await self._retry_sleep(wait)
        self._recheck_waiting = False
        self._run_rounds()

    def _retry(self, wait: float | None) -> None:
        """try a failed round again after ``wait`` seconds (:meth:`_retry_after`), no fold round tried before it ends
        (a rebuild or recovery still runs); or, with None, drop the wait owed: a round folded, or what failed it was
        handed to a recovery. A wait owed before is replaced.

        :param wait: the seconds, or None
        :ptype wait: float | None
        :return: nothing
        :rtype: None
        """
        owed, self._retry_task = self._retry_task, None
        if owed is not None:
            owed.cancel()
        self._backing_off = wait is not None
        if wait is not None:
            self._retry_task = asyncio.get_running_loop().create_task(self._retry_after(wait), name="delta folds retry")

    async def _retry_after(self, wait: float) -> None:
        """start the rounds after ``wait`` seconds: the files a failed round kept queued are folded by the same round,
        from the volume. A round running then (a commit's) carries them already.

        :param wait: the seconds
        :ptype wait: float
        :return: nothing
        :rtype: None
        """
        await self._retry_sleep(wait)
        self._backing_off = False
        self._run_rounds()

    def _took(self, answer: tuple[Any, ...], *, asked_round: bool = False) -> None:
        """keep what a round answered, and count and log it.

        :param answer: :func:`fold_round`'s answer
        :ptype answer: tuple
        :param asked_round: whether the round folded only asked states (:meth:`_owned_rounds`), for the log
        :ptype asked_round: bool
        :return: nothing
        :rtype: None
        """
        pending, reused, doomed, outcome, folded, deleted, swept, manifest, pid, renewed, full_bytes, lost, missing = (
            answer
        )
        self._pending, self._reused, self._doomed = pending, reused, doomed
        OWN_DELTA_SAVES.swept(swept)
        self._taken = ()
        self._measured_fulls(full_bytes)
        _ROUNDS.labels(outcome=outcome).inc()
        for table in renewed:
            # a commit of another incarnation than the table's full: never folded across, recovered by key instead
            if table not in self._fresh and table not in self._recover:
                self._owe_recovery(table, "new_incarnation", detail="a commit's generation is of another incarnation")
        self._parts_lost(lost)
        if outcome == "no_full":
            # no full on the volume (lost since the writer's start): rebuilt before the next round
            self._recheck = True
        for table, scope, how, _rows in folded:
            if how == _UNRANGED:
                # a part the round could not cut by run: answered unranged from now on, never asked of a round again
                self._unrangeable = self._unrangeable | {(table, scope)}
                continue
            if how in _ASK_ANSWERS:
                continue  # an ask answered, no fold of a state (_answered_ranging)
            _STATES.labels(table=table, how=how).inc()
        folded = tuple(entry for entry in folded if entry[2] not in _ASK_ANSWERS)
        if outcome == "stale":
            log.warning(
                "a later writer's full is current: this writer's lease was taken, so its folds publish nothing",
                extra={"extra_data": {"term": self._term, "manifest": manifest, **_named_missing(missing)}},
            )
        elif folded:
            log.info(
                "delta files folded into a new full",
                extra={
                    "extra_data": {
                        "manifest": manifest,
                        "states": len(folded),
                        "reused": sum(1 for _, _, how, _ in folded if how == "reused"),
                        "ranged": sum(1 for _, _, how, _ in folded if how == _RANGED),
                        "deleted": deleted,
                        "swept": len(swept),
                        "pending": len(pending),
                        "asked_round": asked_round,
                        "worker": pid,
                    }
                },
            )

    def _parts_lost(self, lost: Sequence[tuple[str, str | None, str]]) -> None:
        """owe each table whose current full names a part the volume no longer has (:func:`_part_bytes`, a round's
        answer) the recovery by key (decision 28, why ``part_lost``): the gone states' rows read from L3 by a state-led
        read and their parts replaced whole (``recovery_round``'s replaced states, decision 31's), every other state
        folded or kept as the recovery always does. The round that met it left the table out and kept its shares, so
        every other table's fold went on; until the recovery publishes, the table's full stays the one it was.

        WHY (owner's ruling, 2026-12-11): "when the stored copy names a missing file, that one table is rebuilt by key
        from the database through the existing recovery, instead of the whole merge retrying". Measured on cobalt dev
        the same day: a part deleted by another holding's cleanup failed every round for every table, six tries with
        waits of 1 to 32 s, the waiting files growing 1, 8, 14, and no retry could ever pass it.

        A table with no scope holds its rows in one part, the table itself: no read by key rebuilds it, and the one whole
        read of a table is the cold start's (decision 14), so it is left out of the rounds, never folded onto the gone
        part, logged at ERROR and counted (outcome ``unscoped``) once a process, for the owner's call.

        :param lost: each gone part as ``(table, scope, file)``
        :ptype lost: Sequence[tuple[str, str | None, str]]
        :return: nothing
        :rtype: None
        """
        by_table: dict[str, dict[str | None, str]] = {}
        for table, scope, file in lost:
            if table in self.tables and table not in self._fresh:
                # a table owed a rebuild reads L3 whole: it holds every state, the gone one too
                by_table.setdefault(table, {})[scope] = file
        for table, parts in sorted(by_table.items()):
            scopes = frozenset(scope for scope in parts if scope is not None)
            files = sorted(parts.values())
            if self.tables[table].scope is None or len(scopes) < len(parts):
                if (table, files[0]) not in self._unscoped_lost:
                    self._unscoped_lost = self._unscoped_lost | {(table, files[0])}
                    _RECOVERIES.labels(table=table, why="part_lost", outcome="unscoped").inc()
                    log.error(
                        "a full names a part whose file is gone, of a table with no scope: no read by key rebuilds it, so "
                        "the table is left out of the fold rounds and its full kept as it is",
                        extra={"extra_data": {"table": table, "files": files}},
                    )
                continue
            held = self._recover.get(table)
            if held is not None and scopes <= held.parts_lost:
                continue  # already owed: one log line a loss, not one a round
            log.warning(
                "a full names a part whose file is gone: that table alone is left out of the fold round and recovered "
                "by key, the gone states read from L3 by state; every other table folds",
                extra={"extra_data": {"table": table, "states": sorted(scopes), "files": files}},
            )
            self._owe_recovery(table, "part_lost", detail=f"gone part files {files[:5]}", parts_lost=scopes)

    @staticmethod
    def _answered_ranging(ranging: frozenset[tuple[str, str]], outcome: str, folded: Sequence[Any]) -> None:
        """count each copy's ask to cut a part by run that a round took (:meth:`range_part`) by what the round did with
        it (:data:`_RANGE_ASKS`): ``rewrite`` (rewritten cut), ``shared`` (cut already), ``unranged``, or ``skipped``,
        each skip said once at INFO with why. An ask the round answered nothing for (it published nothing: ``stale``,
        ``no_full``) is skipped with the round's outcome as why. Why here, not at the ask: an ask counted ``rewrite``
        when it was posted was counted again at each ask after a round skipped it, while nothing was rewritten.

        :param ranging: the asks the round took, by (table, scope)
        :ptype ranging: frozenset[tuple[str, str]]
        :param outcome: the round's outcome
        :ptype outcome: str
        :param folded: the round's states, ``(table, scope, how, rows)`` (:func:`fold_round`)
        :ptype folded: Sequence
        :return: nothing
        :rtype: None
        """
        how_of = {(table, scope): how for table, scope, how, _ in folded}  # function-local: one an answered state
        for table, scope in sorted(ranging):
            how = how_of.get((table, scope), outcome)
            counted = (
                "rewrite"
                if how == _RANGED
                else "shared"
                if how == _CUT_ALREADY
                else "unranged"
                if how == _UNRANGED
                else "skipped"
            )
            _RANGE_ASKS.labels(table=table, outcome=counted).inc()
            if counted == "skipped":
                log.info(
                    "a fold round skipped a copy's ask to cut a part by run; the copy asks again after its wait, and "
                    "gives up on the cut and loads the part whole at its hold's bound",
                    extra={"extra_data": {"table": table, "scope": scope, "why": how.removeprefix("skipped_")}},
                )

    async def _fresh_fulls(self, reader: _Reader) -> bool:
        """rebuild each table owed one (no full holds it, or :meth:`start_fresh` marked it), then drop what the
        rebuild covers from the folds' queue. Never raises but on cancellation: a failure is logged, counted and
        retried after the recheck's own wait (:meth:`_rechecked`).

        :param reader: how L3 is read
        :ptype reader: _Reader
        :return: whether the rebuild failed
        :rtype: bool
        """
        term = self._term
        assert term is not None  # noqa: S101 -- set by start() before any round looks
        current = await acurrent_full_manifest(self.root)
        owed: dict[str, str] = {
            name: "cold_start" for name in self.tables if current is None or name not in current.tables
        }
        owed.update(self._fresh)
        if not owed:
            return False
        if current is not None and current.term > term:
            # only this writer's own kept rows go: the rest of .fulls/rebuild may be the later writer's live work (its
            # staged reads, a recovery's work files), which a clear of the whole directory deleted under it
            own = tuple(file for read in self._kept_reads.values() for file in read.files)
            self._kept_reads = MappingProxyType({})
            await asyncio.to_thread(_unlink_all, self.root, own)
            for name, why in owed.items():
                _REBUILDS.labels(table=name, why=why, outcome="stale").inc()
            log.warning(
                "a later writer's full is current: this writer's lease was taken, so it rebuilds nothing",
                extra={"extra_data": {"term": term, "manifest": current.name, "tables": sorted(owed)}},
            )
            return False
        staged: tuple[tuple[str, tuple[str, ...], str, int], ...] = ()
        #: each table's files told before its generation was read: covered by its rebuild whatever their incarnation
        known: dict[str, frozenset[str]] = {}
        #: each table's asks (a reset, a lost file) applied before its generation was read: one after is owed again
        asked: dict[str, int] = {}
        # a table an earlier try read whole before another's read failed is kept while still good (_KeptRead); every
        # other file there is a rebuild's rows left by a failed try or a writer that died mid-read: only the writer
        # holding the lease writes there, so the whole directory is cleared only while the volume says this writer
        # holds it (_rebuilds_cleared); a fenced one removes its own dropped reads alone
        mine = frozenset(file for read in self._kept_reads.values() for file in read.files)
        self._kept_reads = MappingProxyType(
            {
                name: read
                for name, read in self._kept_reads.items()
                if read.term == term and owed.get(name) == read.why and self._asked.get(name, 0) == read.asked
            }
        )
        await asyncio.to_thread(
            _rebuilds_cleared,
            self.root,
            term=term,
            holding=self._holding,
            keep=frozenset(file for read in self._kept_reads.values() for file in read.files),
            own=mine,
        )
        #: each table an earlier try read and kept, published with this try's reads, never read again
        reused: list[tuple[str, tuple[str, ...], str, int]] = []
        #: whether the worker was handed the staged files: it unlinks them whatever its outcome, so none is kept after
        handed = False
        log.info(
            "rebuilding fulls from L3: each table read whole once, several at once, then one full published",
            extra={
                "extra_data": {
                    "tables": sorted(owed),
                    "count": len(owed),
                    "term": term,
                    "tables_at_once": self.rebuild.tables,
                    "streams": self.rebuild.streams,
                }
            },
        )
        #: each table this writer reset itself, published empty at its reset's generation, never read from L3
        empties: list[tuple[str, tuple[str, ...], str, int]] = []
        #: the count cut each table was read under (module docstring, "The reads from L3 obey the rule too"); a table
        #: missing was read with none
        cut_of: dict[str, CountCut] = {}
        try:
            #: each table read, with its generation: every generation read before any table's rows
            reads: list[tuple[str, str, FoldedTable, str]] = []
            for name, why in sorted(owed.items()):
                # what was posted before the generation is read is judged covered by it; what comes after, not
                self._drain()
                at = self._empty_at.get(name) if why == "reset" else None
                if at is not None and self._reset_from_its_file(name, at, current):
                    # the reset's own file (its clear, then its rows) is told or already folded: it is the reset, and
                    # the fold applies it as any commit, its clear replacing every part by name (_fold_state). An empty
                    # full at the reset would claim the reset's generation without the rows its transaction wrote
                    if self._asked.get(name, 0) == self._reset_asked.get(name):
                        # nothing asked of the table since its reset: the file holds every change asked of it, so a
                        # recovery owed before it (a restored record's, its walk start with it) ends here, as a rebuild
                        # ends it; one left owed would walk from that stale start past the reset
                        self._held_whole(name)
                    else:
                        # a lost file asked after the reset may be past it: its recovery stays owed
                        self._fresh = without_entry(self._fresh, name)
                        self._empty_at = without_entry(self._empty_at, name)
                        self._reset_asked = without_entry(self._reset_asked, name)
                    # a recovery owed now or later waits its turn behind the reset's file until a round folds it, and
                    # then never reads it (owner's ruling 2026-12-09, _reset_ahead). Already folded, its file is not
                    # known here: one kept from an earlier reset of the table is never read either, its rows held too
                    if (told := self._reset_file_told(name, at)) is not None:
                        self._resets = with_entry(self._resets, name, (at, told))
                    _REBUILDS.labels(table=name, why=why, outcome="from_file").inc()
                    log.info(
                        "a table this writer reset is folded from the reset's own delta file: nothing rebuilt",
                        extra={"extra_data": {"table": name, "at": at}},
                    )
                    continue
                if at is not None:
                    # the table holds nothing older than its reset: a file of no rows at the reset's generation, and
                    # only the files before it covered (the reset's own file, its clear and rows, and a commit after it
                    # stay open, folded over it)
                    known[name] = frozenset(
                        file
                        for table_name, file, token in self._queued
                        if table_name == name and _before_reset(token, at)
                    ) | {share[2] for share in self._pending if share[0] == name and _before_reset(share[3], at)}
                    asked[name] = self._asked.get(name, 0)
                    file, rows = await self._written_beside(self.tables[name], _no_pages())
                    empties.append((name, (file,), at, rows))
                    log.info(
                        "a table this writer reset is published empty at its reset, never read from L3",
                        extra={"extra_data": {"table": name, "at": at}},
                    )
                    continue
                kept = self._kept_reads.get(name)
                if kept is not None and kept.why == why and self._asked.get(name, 0) == kept.asked:
                    # read whole by an earlier try, nothing asked of it since: its rows, generation and covered files
                    # as that try judged them, a commit told since open over them as for any read
                    known[name] = kept.known
                    asked[name] = kept.asked
                    if kept.cut is not None:
                        cut_of[name] = kept.cut
                    reused.append((name, kept.files, kept.token, kept.rows))
                    log.info(
                        "a table an earlier rebuild try read is kept: published, never read from L3 again",
                        extra={"extra_data": {"table": name, "why": why, "rows": kept.rows, "generation": kept.token}},
                    )
                    continue
                known[name] = frozenset(file for table_name, file, _ in self._queued if table_name == name) | {
                    share[2] for share in self._pending if share[0] == name
                }
                asked[name] = self._asked.get(name, 0)
                try:
                    # the generation before the rows: a commit during the read is in the rows and applied again over
                    # them (module docstring), never missed. All read first, so the tables' rows can be read at once.
                    # A position the log vouches for, never the compare-only ``:0`` of a table whose epochs aged out:
                    # a full stamped there left every copy loading it aged_out for ever (vouched_generation's why)
                    token = await vouched_generation(reader.generations, name)
                except GenerationUnavailableError as error:
                    # never written: its first commit makes one, and the round that commit starts looks again
                    self._recheck = True
                    _REBUILDS.labels(table=name, why=why, outcome="no_generation").inc()
                    log.warning(
                        "a table to rebuild has no generation yet: rebuilt before the round its first commit starts",
                        extra={"extra_data": {"table": name, "why": why, "error": str(error)}},
                    )
                    continue
                reads.append((name, why, self.tables[name], token))
            if reads:
                # each key's newest version that counts, judged in every read of the rebuild (module docstring, "The
                # reads from L3 obey the rule too"): the cut rides the reads' own keys, no read is added
                cuts = self._count_cuts([name for name, _, _, _ in reads])
                cut_of.update(cuts)
                with counting(cuts):
                    staged = await self._read_tables(
                        reader, tuple(reads), term=term, known=known, asked=asked, cuts=cuts
                    )
            staged = (*empties, *sorted((*reused, *staged)))
            if not staged:
                self._rebuilding = None
                return False
            self._rebuilding = f"publishing the rebuilt full ({len(staged)} tables)"
            # every ask posted while the rows were read applied first: a file told meanwhile is open, never claimed
            self._drain()
            # each table's scopes its parts may hold an uncommitted write's rows of: none, and it is published gated. A
            # table reset here and published empty holds no row at all
            empty_names = {name for name, _, _, _ in empties}
            vouched = {
                name: frozenset()
                if name in empty_names and name in self._count_cuts([name])
                else self._cut_vouched(name, cut_of.get(name))
                for name, _, _, _ in staged
            }
            for name, _, _, _ in staged:
                # a withheld state whose part was read on a guess (module docstring, "A clear no write version names")
                # stays unvouched: the table is published unflagged and a copy refuses it, loudly
                risky, cut = vouched[name], cut_of.get(name)
                if risky is None or cut is None or name in empty_names:
                    continue
                doubted = await self._unstamped_doubted(
                    reader, name, cut, self._unvouched.get(name) or frozenset(), reading="rebuild", why=owed[name]
                )
                vouched[name] = risky | doubted
            handed = True
            answer = await self._workers.run(
                rebuild_round,
                str(self.root),
                term,
                tuple(self.tables[name].plain() for name, _, _, _ in staged),
                tuple(staged),
                self._folded_below(),
                tuple((name, self._open_files(name, covered=known[name])) for name, _, _, _ in staged),
                tuple((name, tuple(sorted(known[name]))) for name, _, _, _ in staged),
                self._kept_files(covered=frozenset().union(*known.values())),
                self.retention,
                await self._pinned_fulls(),
                self._holding,
                tuple(sorted(name for name, held in vouched.items() if held is not None and not held)),
            )
        except BaseException as error:  # prawduct:allow prawduct/broad-except -- a rebuild never fails a write: logged, counted, retried after the recheck's wait
            self._rebuilding = None
            self._recheck = True
            if handed or isinstance(error, asyncio.CancelledError):
                # the worker unlinks the staged files whatever its outcome (rebuild_round), and a cut round's writer is
                # stopping or replaced: nothing is kept
                self._kept_reads = MappingProxyType({})
            # every stream's file of a table cut mid-read: the rebuild's directory is this writer's while the volume
            # says it holds it (_rebuilds_cleared). Fenced, it removes only what it knows it wrote; a cut stream's
            # sibling files it was never told the names of are the holder's to clear at its next rebuild, as a dead
            # writer's are. A table read whole before the failure keeps its files for the next try (_KeptRead's why)
            await asyncio.to_thread(
                _rebuilds_cleared,
                self.root,
                term=term,
                holding=self._holding,
                keep=frozenset(file for read in self._kept_reads.values() for file in read.files),
                own=frozenset(file for read in self._kept_reads.values() for file in read.files)
                | (
                    frozenset()
                    if handed
                    else frozenset(file for _, files, _, _ in (*empties, *staged) for file in files)
                ),
            )
            if isinstance(error, asyncio.CancelledError):
                raise
            refusals = _refusals(error)
            refused = frozenset(refusal.table for refusal in refusals)
            for refusal in refusals:
                # never a whole read instead: the operator runs the fill, and the next try after the wait reads on
                log.error(
                    "a rebuild refused: a state holds rows in L3 but its kept-rows record cannot be trusted; run the fill",
                    extra={
                        "extra_data": {
                            "table": refusal.table,
                            "state": refusal.state,
                            "why": refusal.why,
                            "command": refusal.command,
                        }
                    },
                )
            for name, why in owed.items():
                _REBUILDS.labels(table=name, why=why, outcome="refused" if name in refused else "failed").inc()
            log.error(
                "a rebuild of the full from L3 failed; it is tried again after a wait",
                extra={"extra_data": {"tables": sorted(owed), "error": repr(error)}},
                exc_info=error,
            )
            return True
        self._rebuilding = None
        # the worker unlinked every staged file, kept ones too: published, or stale under a later writer
        self._kept_reads = MappingProxyType({})
        outcome, manifest, rebuilt, deleted, full_bytes, covered, volume_errors, missing = answer
        if volume_errors:
            _REBUILD_VOLUME_ERRORS.inc(volume_errors)
        self._measured_fulls(full_bytes)
        self._doom(covered, {})
        # every ask posted while the rebuild read and published, judged against the generation each table's read began at
        self._drain()
        for name, token, rows in rebuilt:
            why = owed[name]
            _REBUILDS.labels(table=name, why=why, outcome=outcome).inc()
            if outcome != "rebuilt":
                continue
            if self._asked.get(name, 0) == asked[name]:
                # nothing asked of the table since its generation was read: the rows hold every change asked of it, its
                # leftover and lost files' too, so neither a rebuild nor a recovery is owed after it
                self._held_whole(name)
            else:
                # a reset, or a lost file whose epoch may be past the generation read, asked while the rebuild read:
                # owed again, never dropped by a rebuild that could not hold it
                self._recheck = True
                self._marked = True
            self._published_one(name, vouched.get(name))
            self._drop_covered(name, token, known[name])
            read_at = split_generation_token(token)
            if read_at is not None:
                # the rows were read whole at the generation: every record at or below it is held, a write naming no
                # file too, so the list walk judges only past it (_unread_past_full). Without it a table rebuilt at the
                # start has no floor, and its list's first walk from the log's front held it at records the rebuild read
                self._vouched_floors = with_entry(self._vouched_floors, name, read_at)
            log.info(
                "a table's full rebuilt from L3 and published",
                extra={"extra_data": {"table": name, "why": why, "rows": rows, "generation": token}},
            )
        if outcome == "rebuilt":
            log.info(
                "rebuilt full published", extra={"extra_data": {"manifest": manifest, "deleted": deleted, "term": term}}
            )
        else:
            log.warning(
                "a later writer's full is current: this writer's rebuild publishes nothing",
                extra={"extra_data": {"term": term, "manifest": manifest, **_named_missing(missing)}},
            )
        return False

    async def _read_tables(
        self,
        reader: _Reader,
        reads: tuple[tuple[str, str, FoldedTable, str], ...],
        *,
        term: int,
        known: Mapping[str, frozenset[str]],
        asked: Mapping[str, int],
        cuts: Mapping[str, CountCut] = MappingProxyType({}),
    ) -> tuple[tuple[str, tuple[str, ...], str, int], ...]:
        """read each table's rows from L3 beside the full, up to :attr:`rebuild` ``.tables`` tables and ``.streams``
        reads at once (:class:`RebuildConcurrency`), saying each table's read as it ends, and keeping it
        (:class:`_KeptRead`) so a failure of another table's read never costs it a second read.

        The reads are dealt by this one coroutine (:func:`_next_read` says the order): a free stream takes a table's
        first read while a table may start, else a further part, spread over the tables. A table holds one of the
        ``tables`` only while a read of it is in flight, never while its parts wait for a stream. Each read's task
        hands its result back whole; only this coroutine keeps the tallies.

        Why (run 18, 2026-12-08, 19 tables, 48.6M rows, 1,560 s): tables started in name order, each held its table
        slot while it waited for a stream, and a big table was cut into just ``streams`` parts. So
        result_snapshots_geography (6,853 rows, ~3 s of reading) logged 370 s, ~367 of them queued behind the LSF
        tables' parts, and lsf_projections (12.57M rows) read alone for the last 254 s as its six parts ended one by
        one, the other streams idle. Now the small tables are read whole in their first read, in the first seconds; a
        table that cannot be split starts first (no other stream can share it later); the big tables share the streams
        by rows read; and a big table's parts are pulled one at a time, so streams stay busy until the last part, each
        cut as it is pulled by the rows a state its parts read so far (:func:`_carved`, :data:`_PART_ROWS`): about a
        state at production's size, a few parts for a small table. No row count is known before the read (no full is on
        the volume; L3's planner estimate is zero on YugabyteDB until an ANALYZE, and costs a catalog statement a
        table), so what the order knows of size is whether a table can be split, whether its first page ended it, and
        the rows read so far. Rows in memory are as before: at most one page a stream, never a table; tables at once are
        at most ``tables``, as before. Proof: ``tests/unit/collections/test_delta_fold_rebuild_schedule.py``.

        **A table read by its kept-rows record** (a rule that keeps one, and :class:`DeltaFolds` handed the record):
        its first read names its states and reads its cover (``kept_states``), refusing before any row is read when a
        state is not covered at the rule's version; its states are then dealt in parts as a split table's are
        (``kept``), each part reading its states' decisions by key, then only the kept runs' rows by key. Why (run 18,
        2026-12-08): a cold start read 48.6M rows to keep about 16.0M; the six feed tables' record is at most about
        1.1M decision rows. Never read whole instead (:class:`~threetears.core.collections.keep_record.
        KeptRecordMissingError`). Proof: ``tests/unit/collections/test_delta_fold_kept_read.py``.

        :param reader: how L3 is read
        :ptype reader: _Reader
        :param reads: each table's ``(table, why, its FoldedTable, generation)``, the generation read before its rows
        :ptype reads: tuple
        :param term: the writer's term
        :ptype term: int
        :param known: each table's delta files told before its generation was read (read-only here)
        :ptype known: Mapping[str, frozenset[str]]
        :param asked: each table's asks applied before its generation was read (read-only here)
        :ptype asked: Mapping[str, int]
        :return: each table's ``(table, files of its rows, generation, rows)``, in the tables' order
        :rtype: tuple
        """
        # an L3 that answers dict rows (a plain pool: each row decoded and made Arrow under the interpreter lock) is
        # read one statement at a time, as before: read at once its reads only contend for the lock (Postgres 16, 1M
        # rows: 1.8 s one at a time, 4.8 s six at once, 2026-11-25); the rail's proxy parses its replies off it
        concurrency = self.rebuild if isinstance(reader.l3, ArrowL3Reader) else _ONE_AT_A_TIME
        began = time.monotonic()
        tokens = {name: token for name, _, _, token in reads}
        whys = {name: why for name, why, _, _ in reads}
        folded = {name: table for name, _, table, _ in reads}
        #: the tables read by their kept-rows record: split by their states, never read whole
        kept = frozenset(name for name in folded if self._kept_record is not None and has_records(folded[name].keep))
        # a table its state leads is split past its first page; one it does not lead is read whole by one stream, so it
        # starts first: no other stream can take a share of it later. Python's sort is stable: name order within each
        order = sorted(
            (name for name, _, _, _ in reads),
            key=lambda name: name in kept or _splits(folded[name], concurrency.streams),
        )
        # the dealer's own state, this coroutine's alone: each read's task hands its result back whole
        waiting: list[_TableRead] = [
            _TableRead(name, _first_read(folded[name], concurrency.streams, kept=name in kept)) for name in order
        ]
        rank = {name: index for index, name in enumerate(order)}
        tallies = {name: _Tally() for name in order}
        running: dict[asyncio.Task[_ReadDone], tuple[_TableRead, float]] = {}
        read: list[tuple[str, tuple[str, ...], str, int]] = []
        self._rebuilding = f"rebuilding from L3: 0 of {len(reads)} tables read"
        async with asyncio.TaskGroup() as group:
            while True:
                while len(running) < concurrency.streams:
                    chosen = _next_read(
                        waiting,
                        Counter(each.table for each, _ in running.values()),
                        concurrency.tables,
                        rank,
                        {name: tally.rows for name, tally in tallies.items()},
                    )
                    if chosen is None:
                        break
                    tally = tallies[chosen.table]
                    place = waiting.index(chosen)
                    if chosen.step.kind == "rest":
                        # a part cut off the states left, sized by the rows a state its table's parts said so far;
                        # what is left keeps its place, pulled again by the next free stream
                        part, left = _carved(chosen.step, tally.dealt_rows, tally.dealt_states, concurrency.part_rows)
                        if left is None:
                            del waiting[place]
                        else:
                            waiting[place] = _TableRead(chosen.table, left)
                        chosen = _TableRead(chosen.table, part)
                    else:
                        del waiting[place]
                    now = time.monotonic()
                    if tally.first is None:
                        tally.first = now
                    task = group.create_task(self._one_read(reader, folded[chosen.table], whys[chosen.table], chosen))
                    running[task] = (chosen, now)
                if not running:
                    break
                done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                failed = False
                for task in sorted(done, key=lambda each: rank[running[each][0].table]):
                    chosen, started = running.pop(task)
                    if task.cancelled() or task.exception() is not None:
                        failed = True
                        continue
                    answer = task.result()
                    tally = tallies[chosen.table]
                    ended = time.monotonic()
                    tally.stream_seconds += ended - started
                    tally.ended = ended
                    if answer.file is not None:
                        tally.files = (*tally.files, answer.file)
                        tally.rows += answer.rows
                        if chosen.step.kind == "part" and chosen.step.after is None:
                            # whole states (the first part began mid-state, past the first page): its rows a state
                            tally.dealt_rows += answer.rows
                            tally.dealt_states += len(chosen.step.states)
                    tally.decisions += answer.decisions
                    tally.states += answer.states
                    tally.prefixes += answer.prefixes
                    waiting.extend(_TableRead(chosen.table, step) for step in answer.follows)
                    if any(each.table == chosen.table for each in waiting) or any(
                        each.table == chosen.table for each, _ in running.values()
                    ):
                        continue
                    name = chosen.table
                    index = len(read) + 1
                    files = tally.files
                    seconds = tally.ended - (tally.first or tally.ended)
                    # the round's own status, its one writer: each table said as its read ends, so a stall is told
                    # from slow (2026-11-24: 532 s, silent between its start and its publish)
                    self._rebuilding = f"rebuilding from L3: {index} of {len(reads)} tables read"
                    log.info(
                        "a table read from L3 for its full's rebuild",
                        extra={
                            "extra_data": {
                                "table": name,
                                "why": whys[name],
                                "rows": tally.rows,
                                # from its first read's start to its last read's end: its parts may wait for a
                                # stream between, which stream_seconds leaves out
                                "seconds": round(seconds, 3),
                                # from the rebuild's read's start to its first read: waiting for a stream or a table
                                "queued_seconds": round((tally.first or began) - began, 3),
                                # its reads' own seconds added up, stream by stream
                                "stream_seconds": round(tally.stream_seconds, 3),
                                "rows_per_second": round(tally.rows / seconds) if seconds > 0 else None,
                                # the reads (one file each) its rows came in
                                "streams": len(files),
                                "of": f"{index} of {len(reads)}",
                                # read by its kept-rows record: its decisions, its states, and the key prefixes of
                                # its kept runs whose rows were read (none of the three for a table read as before)
                                "kept_read": name in kept,
                                "decisions_read": tally.decisions,
                                "states_read": tally.states,
                                "prefixes_read": tally.prefixes,
                            }
                        },
                    )
                    read.append((name, files, tokens[name], tally.rows))
                    self._kept_reads = with_entry(
                        self._kept_reads,
                        name,
                        _KeptRead(
                            term=term,
                            why=whys[name],
                            files=files,
                            token=tokens[name],
                            rows=tally.rows,
                            known=known[name],
                            asked=asked[name],
                            cut=cuts.get(name),
                        ),
                    )
                if failed:
                    # no read starts after one failed: the task group cancels the rest and raises it as the read's
                    # failure, the tables read whole before it kept (_KeptRead)
                    break
        seconds = time.monotonic() - began
        rows = sum(count for _, _, _, count in read)
        decisions = sum(tally.decisions for tally in tallies.values())
        log.info(
            "every table of the rebuild read from L3",
            extra={
                "extra_data": {
                    "tables": len(read),
                    "tables_at_once": concurrency.tables,
                    "streams": concurrency.streams,
                    "rows": rows,
                    "decisions_read": decisions,
                    "seconds": round(seconds, 3),
                    "rows_per_second": round(rows / seconds) if seconds > 0 else None,
                }
            },
        )
        return tuple(sorted(read))

    async def _one_read(self, reader: _Reader, table: FoldedTable, why: str, chosen: _TableRead) -> _ReadDone:
        """one read of a table's rebuild, on one stream, its result handed back whole: the table's first page by its
        plain keyset read (``probe``), its whole read by one stream (``whole``), the states past its first page
        (``states``), or the rows of a part of them (``part``); for a table read by its kept-rows record, its states and
        cover (``kept_states``), or a part of its states' kept rows (``kept``).

        :param reader: how L3 is read
        :ptype reader: _Reader
        :param table: the table
        :ptype table: FoldedTable
        :param why: why it is rebuilt (``cold_start``, ``reset``, ``schema_change``)
        :ptype why: str
        :param chosen: the read
        :ptype chosen: _TableRead
        :return: its file and rows, if it read rows, and the reads it leaves to follow
        :rtype: _ReadDone
        """
        step = chosen.step
        if step.kind == "kept_states":
            return await self._kept_states(reader, table, step)
        if step.kind == "kept":
            return await self._kept_part(reader, table, step)
        if step.kind == "whole":
            file, rows = await self._written_beside(table, _declared_pages(reader, table, why))
            return _ReadDone(file, rows, ())
        if step.kind == "probe":
            file, rows, after = await self._probed_beside(table, _declared_pages(reader, table, why), reader.page_size)
            return _ReadDone(file, rows, () if after is None else (replace(step, kind="states", after=after),))
        if step.kind == "states":
            assert table.scope is not None and step.after is not None  # noqa: S101 -- probed only when its state leads
            states = await keyset_scope_values(
                reader.l3,
                table.name,
                scope_column=table.scope[0],
                scope_type=_table_types(table)[table.scope[0]],
                page_size=reader.page_size,
                after=step.after[0],
            )
            # an ordered lead (Postgres) is split into runs of its states, each one index range read in key order;
            # a hashed one (YugabyteDB) into sets of them dealt in turn, each walked state by state (keyset's "A
            # hashed lead a set filter pins"). Measured on Postgres 16, a 766k-row table in six: runs 0.16 s, sets
            # 0.32 s (2026-11-25)
            ranged = not await known_on_yugabyte(reader.l3)
            # the first part holds the state the first page ended in, read past its last key; the rest are cut off
            # the states left as streams pull them, sized by the rows a state the parts before said (_carved)
            first = _ReadStep("part", step.after, tuple(states[:1]), ranged)
            rest = (_ReadStep("rest", states=tuple(states[1:]), ranged=ranged),) if len(states) > 1 else ()
            return _ReadDone(None, 0, (first, *rest) if states else ())
        # a failed or cut stream's file goes with it; the others' with the rebuild's directory (_fresh_fulls)
        file, rows = await self._written_beside(
            table, _state_part_pages(reader, table, step.states, step.after, ranged=step.ranged)
        )
        return _ReadDone(file, rows, ())

    async def _kept_states(self, reader: _Reader, table: FoldedTable, step: _ReadStep) -> _ReadDone:
        """a table read by its kept-rows record, its first read: its states, then its cover, each state judged
        covered before any row is read; the states dealt to the streams in parts (``kept``).

        :param reader: how L3 is read
        :ptype reader: _Reader
        :param table: the table, scoped, its rule keeping a record
        :ptype table: FoldedTable
        :param step: the read (``kept_states``), its most parts
        :ptype step: _ReadStep
        :return: no rows, and its parts to follow; a table of no rows its empty file
        :rtype: _ReadDone
        :raises KeptRecordMissingError: when a state with rows is not covered at the rule's version
        """
        record, rule = self._kept_record, table.keep
        assert record is not None and rule is not None and table.scope is not None  # noqa: S101 -- _first_read's kept
        column = table.scope[0]
        # by the table's declared state: the distinct states it holds, a row a state (YugabyteDB answers it from the
        # bucket heads), never its rows; the same read as a split table's states (one statement a page of states)
        states = await keyset_scope_values(
            reader.l3,
            table.name,
            scope_column=column,
            scope_type=_table_types(table)[column],
            page_size=reader.page_size,
        )
        if not states:
            file, rows = await self._written_beside(table, _no_pages())
            return _ReadDone(file, rows, ())
        # by the cover's key prefix (tbl): the table's cover rows, at most 52 (51 states and ``*``), every version
        cover = await read_cover(reader.l3, record, table.name)
        _refuse_uncovered(table.name, states, cover, rule.version, record)
        return _ReadDone(
            None, 0, tuple(_ReadStep("kept", states=part) for part in _spread(states, step.parts, contiguous=False))
        )

    async def _kept_part(self, reader: _Reader, table: FoldedTable, step: _ReadStep) -> _ReadDone:
        """a part of a table read by its kept-rows record: each state's decisions, refused when a state keeps no run
        at the rule's version (before any row of the part is read), then the kept runs' rows of each state by key,
        written beside the full as any part's.

        :param reader: how L3 is read
        :ptype reader: _Reader
        :param table: the table, scoped, its rule keeping a record
        :ptype table: FoldedTable
        :param step: the read (``kept``), its states
        :ptype step: _ReadStep
        :return: its file and rows, and the decisions, states and key prefixes it read
        :rtype: _ReadDone
        :raises KeptRecordMissingError: when a state holds no kept decision at the rule's version: every state with
            rows keeps at least its newest run, so the record was lost
        """
        record, rule = self._kept_record, table.keep
        assert record is not None and rule is not None  # noqa: S101 -- dealt only by _kept_states
        decisions = 0
        #: each state of the part with its kept runs' key prefixes, function-local: a few hundred rows a state
        prefixed: list[tuple[Any, Any]] = []
        for state in step.states:
            # by the decisions' key prefix (state, tbl): that state's decisions of the table, every version once; at
            # most about 1.1M rows for the six feeds' states together (run 18: 538,566 at rest), read only at a rebuild
            read = await read_decisions(reader.l3, record, table.name, str(state))
            decisions += read.num_rows
            current = read.filter(
                pc.and_(pc.equal(read.column("kept"), True), pc.equal(read.column("rule_version"), rule.version))
            )
            if current.num_rows == 0:
                raise KeptRecordMissingError(
                    table.name,
                    str(state),
                    "no kept run",
                    record.fill_command.format(table=table.name, state=str(state)),
                )
            # pure Arrow over one state's kept decisions (about 150 rows a state and table at run 18's 45,231 kept): a
            # worker's round trip would cost more than the call
            prefixed.append((state, rule.kept_prefixes(current)))
        prefixes = sum(held.num_rows for _, held in prefixed)
        file, rows = await self._written_beside(table, _kept_pages(reader, table, prefixed))
        return _ReadDone(file, rows, (), decisions=decisions, states=len(step.states), prefixes=prefixes)

    async def _probed_beside(
        self, table: FoldedTable, pages: AsyncGenerator[Any, None], page_size: int
    ) -> tuple[str, int, tuple[Any, ...] | None]:
        """a table's first page written beside the full, as :meth:`_written_beside` writes them, which ends its plain
        read there when it is full: more may follow, read split by the lead. After a short one the plain read is asked
        once more: a table it ended is read whole in one statement; a second page (the broker cut the first by its
        bytes, or a walk of YugabyteDB's hashed lead read one lead's rows) ends it there instead.

        Why the first page alone: the second is sized to the broker's reply cap (keyset's "How many rows a page asks
        for"), a fifth of a 766k-row table read by one stream before the split (2026-11-25: six streams' read 2.0x one
        stream's with it).

        :param table: the table
        :ptype table: FoldedTable
        :param pages: its plain keyset read
        :ptype pages: AsyncGenerator[pyarrow.Table, None]
        :param page_size: the rows its first page asks for
        :ptype page_size: int
        :return: the file, its rows, and the last key written when more may follow (None: the table is read whole)
        :rtype: tuple[str, int, tuple | None]
        """
        types = _table_types(table)
        file = f"{_REBUILD_DIR}/{table.name}/{uuid.uuid7().hex}.arrow"
        sink = await asyncio.to_thread(
            _RowsFile, self.root / file, pa.schema(list(types.items())), _kinds_instants(table.kinds)
        )
        after: tuple[Any, ...] | None = None
        taken = 0
        try:
            async with aclosing(pages) as held:
                async for page in held:
                    await asyncio.to_thread(sink.write, page)
                    taken += 1
                    if page.num_rows and (page.num_rows >= page_size or taken == 2):
                        # more may follow: the rest is read split by the lead, from past this page's last key
                        after = _last_key(page, table.key)
                        break
        except BaseException:
            await asyncio.to_thread(_closed_and_unlinked, sink)
            raise
        await asyncio.to_thread(sink.close)
        return file, sink.rows, after

    async def _written_beside(self, table: FoldedTable, pages: AsyncIterator[Any]) -> tuple[str, int]:
        """write a table's rows beside the full as its read from L3 hands them, a page at a time on a thread (Arrow
        writes with the interpreter lock released), for the worker process to split.

        :param table: the table
        :ptype table: FoldedTable
        :param pages: its pages, read whole
        :ptype pages: AsyncIterator[pyarrow.Table]
        :return: the file the rows were written to, under the root, and how many
        :rtype: tuple[str, int]
        """
        types = _table_types(table)
        file = f"{_REBUILD_DIR}/{table.name}/{uuid.uuid7().hex}.arrow"
        sink = await asyncio.to_thread(
            _RowsFile, self.root / file, pa.schema(list(types.items())), _kinds_instants(table.kinds)
        )
        try:
            async for page in pages:
                await asyncio.to_thread(sink.write, page)
        except BaseException:
            # a read that failed or was cut (:meth:`close` past its bound): its half-written rows go with it, never
            # left for the next writer's start to clear
            await asyncio.to_thread(_closed_and_unlinked, sink)
            raise
        await asyncio.to_thread(sink.close)
        return file, sink.rows

    async def _recoveries(self, reader: _Reader) -> bool:
        """recover each table owed one (its epoch log lost, decision 28) from the keys its leftover delta files name,
        read from L3 by key; a table the current full lacks is the rebuild's, read whole (decision 14). Never raises but
        on cancellation: a failure is logged, counted and retried after the recheck's own wait (:meth:`_rechecked`).

        :param reader: how L3 is read
        :ptype reader: _Reader
        :return: whether a table's recovery failed
        :rtype: bool
        """
        failed = False
        if not self._recover:
            return failed
        term = self._term
        assert term is not None  # noqa: S101 -- set by start() before any round looks
        for name, owed in sorted(self._recover.items()):
            why = owed.why
            if name in self._fresh:
                continue  # owed a rebuild from L3 (a reset): it holds every change, and drops the recovery
            if name in self._unread:
                # held at a write naming no file the writer has not read (_hold_unread): a recovery by key reads only
                # what the delta files name and publishes at the generation it reads, past the record, so it is dropped
                # unrun, the full kept. Owed again, if still due, by the next holding's start once the record is gone
                self._recover = without_entry(self._recover, name)
                continue
            current = await acurrent_full_manifest(self.root)
            if current is None or name not in current.tables:
                # no full holds the table: the rebuild reads it whole, the one cold start, before the next round
                self._recover = without_entry(self._recover, name)
                self._recheck = True
                continue
            if current.term > term:
                _RECOVERIES.labels(table=name, why=why, outcome="stale").inc()
                log.warning(
                    "a later writer's full is current: this writer's lease was taken, so it recovers nothing",
                    extra={"extra_data": {"term": term, "manifest": current.name, "table": name}},
                )
                return failed
            at = self._reset_ahead(name)
            if at is not None and _one_incarnation(current.tables[name].version, at):
                # the owner's ruling (2026-12-09, _reset_ahead): the recovery waits its turn behind the reset told and
                # not folded. It stays owed and the recheck with it; the round runs now and folds the table's commits
                # through the reset alone (_owned_rounds), and the loop's next recheck recovers from there. Only a reset
                # of the full's incarnation: a round never folds across incarnations, so one of another would wait for
                # ever (left as before: the recovery reads its file and fails, retried after its wait)
                self._recheck = True
                self._reset_round = True
                self._behind = with_entry(self._behind, name, at)
                log.info(
                    "a recovery waits its turn behind the table's reset, told and not folded: the round folds the "
                    "reset from its file first",
                    extra={"extra_data": {"table": name, "why": why, "reset": at}},
                )
                continue
            try:
                await self._recover_table(reader, name, owed, term)
            except BaseException as error:  # prawduct:allow prawduct/broad-except -- a recovery never fails a write: logged, counted, retried after the recheck's wait
                self._recheck = True
                if isinstance(error, asyncio.CancelledError):
                    raise
                failed = True
                _RECOVERIES.labels(table=name, why=why, outcome="failed").inc()
                in_a_row = self._recovery_failures.get(name, 0) + 1
                self._recovery_failures = with_entry(self._recovery_failures, name, in_a_row)
                # one line a try, so one a wait (test_a_failed_recovery_waits_its_backoff_..._logs_once_a_wait), with
                # how many in a row: a stuck table reads as stuck (cobalt dev 2026-12-12: 10 in a row at the 60 s cap)
                log.error(
                    "a recovery of a table's full by key failed; it is tried again after a wait",
                    extra={
                        "extra_data": {"table": name, "why": why, "failed_in_a_row": in_a_row, "error": repr(error)}
                    },
                    exc_info=error,
                )
                continue
            self._recovery_failures = without_entry(self._recovery_failures, name)
        return failed

    async def _recover_table(self, reader: _Reader, name: str, owed: _OwedRecovery, term: int) -> None:
        """one table's recovery (decision 28): its generation read first, then the keys and prefixes its leftover delta
        files name (its own delta folder listed, the one listing of the volume), their rows read from L3 by key, written
        as one recovery delta, folded into the kept full and published in a worker process; the leftover files saved
        before it began deleted.

        A commit landing during the reads is in the rows and its delta is folded again over them later, which ends
        where L3 does (decision 19's merge), as for the rebuild.

        THE RULE IT RELIES ON: it vouches for every change up to the generation it reads, a restored log's window
        included (:meth:`_restored_past`), from the delta files the full does not cover alone, needing no record. That
        holds ONLY because every committed row of a delta-file table has its delta file saved before its commit
        (decision 11), or arrived by a reset (the table then starts fresh). A write of such a table that reaches no delta
        file breaks it: the writer's start and its list walk hold a table at a record naming no file that no restore
        wrote (:meth:`_hold_unread`), and no recovery of a held table runs (:meth:`_recoveries`); :meth:`_restored_past`
        refuses to owe a recovery past one, and counts it (``delta_fold_restored_held_total``); a recovery it owed walks
        again after its generation read (:meth:`_held_past`), so a record appended after the pass's walk holds it back
        too. A recovery with a lost file also owed proceeds, as before. The file-before-commit half is pinned by
        ``test_delta_fold.py::test_a_lost_log_is_recovered_from_the_leftover_files_keys_read_from_l3_by_key`` (files
        of commits the fold was never told, read back by key).

        :param reader: how L3 is read
        :ptype reader: _Reader
        :param name: the table
        :ptype name: str
        :param owed: why it is recovered, and a restored record's walk start
        :ptype owed: _OwedRecovery
        :param term: the writer's term
        :ptype term: int
        :return: nothing
        :rtype: None
        :raises Exception: any failure of a read or a write; the caller logs, counts and retries it
        """
        table = self.tables[name]
        why = owed.why
        # what was posted before the generation is read is judged covered by it; what comes after, not
        self._drain()
        asked = self._asked.get(name, 0)
        lost = MappingProxyType(dict(self._lost.get(name, {})))
        known = frozenset(file for table_name, file, _ in self._queued if table_name == name) | {
            share[2] for share in self._pending if share[0] == name
        }
        # this process's saves not ended when the recovery began: never dropped, whatever their name
        saving = OWN_DELTA_SAVES.in_flight
        try:
            # the generation before the keys' rows: every part is current to it once the recovery is folded. A position
            # the log vouches for, as the rebuild's (vouched_generation's why)
            token = await vouched_generation(reader.generations, name)
        except GenerationUnavailableError as error:
            self._recheck = True
            _RECOVERIES.labels(table=name, why=why, outcome="no_generation").inc()
            log.warning(
                "a table to recover has no generation yet: recovered before the round its first commit starts",
                extra={"extra_data": {"table": name, "why": why, "error": str(error)}},
            )
            return
        start = owed.restored_from
        # the owed recovery, its walk start with it, stays until the walk below has answered and the recovery acted on
        # it: a walk that raises leaves both, so the retry after the recheck's wait walks again
        if (
            start is not None
            and why == "log_lost"
            and not lost
            and await self._held_past(changes=self._changes, name=name, start=start, token=token)
        ):
            # never vouched past a write the delta files may not hold: the recovery is dropped, the full kept; a
            # re-read of withheld states it carried is owed on its own, read by state (it vouches past nothing)
            self._recover = without_entry(self._recover, name)
            if owed.unvouched:
                self._recover = with_entry(self._recover, name, _OwedRecovery("unvouched", unvouched=owed.unvouched))
                self._recheck = True
                self._marked = True
            return
        # each key's newest version that counts (module docstring, "The reads from L3 obey the rule too"): the cut rides
        # the recovery's keyed reads, by the leftover files' keys and prefixes and a lost part's state, no read added
        cut = self._count_cuts([name]).get(name)
        # a gated start's re-read of a withheld state's part alone (_owe_rereads, nothing else owed): its state's rows
        # read by state, its part replaced, every other part and the table's claims kept as they are, so no leftover
        # file is listed or read and no told file is claimed (a round drops a state's share its part is current to:
        # _folded_in). One state a pass, so the recovery holds one state's rows at a time
        states_only = why == "unvouched" and not owed.parts_lost and start is None and not lost
        if states_only and cut is None:
            # no cut to read it under (no write version column, or no start yet): never read, so never counted
            self._recover = without_entry(self._recover, name)
            log.warning(
                "a re-read of withheld states' parts was dropped: the table is read under no count cut, so it stays "
                "unvouched until a commit moves them",
                extra={"extra_data": {"table": name, "states": sorted(owed.unvouched)[:20]}},
            )
            return
        if cut is not None and owed.unvouched and name not in self._reread:
            # the re-read's first pass: a state a clear no write version names may have emptied is never read, its
            # part left as it was and unvouched (module docstring, "A clear no write version names")
            doubted = await self._unstamped_doubted(reader, name, cut, owed.unvouched, reading="reread", why=why)
            if doubted:
                owed = replace(owed, unvouched=owed.unvouched - doubted)
                if states_only and not owed.unvouched:
                    self._recover = without_entry(self._recover, name)
                    return
                self._recover = with_entry(self._recover, name, owed)
        if states_only:
            leftovers: list[str] = []
            skipped = 0
        else:
            leftovers, skipped = await asyncio.to_thread(_leftover_delta_files, self.root, name, known)
        # the table's reset applied from its own file is never read (owner's ruling 2026-12-09, _reset_ahead): the
        # recovery waited for the round to fold it, so its rows are in the full, and its clear of the whole table is no
        # prefix to read from L3. Left on the volume uncovered while its write is open, it is a leftover still. One still
        # told (a reset of another incarnation than the full's, which no round folds) is read as before, and fails loudly
        reset = self._resets.get(name) if self._reset_ahead(name) is None else None
        read = [left for left in leftovers if left not in lost and (reset is None or left != reset[1])]
        # the recovery's own files beside the fulls: the keys reached, the notes' keys, the rows read; never held whole
        work = f"{_REBUILD_DIR}/{name}/{uuid.uuid7().hex}"
        resets_past, owed_held = await self._owed_resets_past(name, token, read)
        if owed_held:
            # owed files whose records the full holds (_owed_resets_past's WHY held): never read, their clear not applied
            read = [left for left in read if left not in owed_held]
            log.warning(
                "a recovery left out owed delta files the full already holds: the log's complete walk past the full's "
                "floor names none of them, so each one's record is at or below it",
                extra={"extra_data": {"table": name, "files": list(owed_held[:20]), "count": len(owed_held)}},
            )
        # a gated start's re-read of withheld states' parts (_owe_rereads): one state a pass, so the recovery holds one
        # state's rows at a time; only under a cut (none: never read, never counted)
        reread = frozenset(sorted(owed.unvouched)[:1]) if cut is not None else frozenset()
        try:
            with counting({name: cut} if cut is not None else {}):
                file, rows, markers, named, replaced, keyed = await self._recovery_delta(
                    reader, table, work, read, lost, term, owed.parts_lost | reread, resets_past
                )
        finally:
            await asyncio.to_thread(_unlink_work, self.root, work)
        # every ask posted while the recovery read applied first: a file told meanwhile is open, never claimed
        self._drain()
        # the parts it reaches are read under the cut, so only an open write's scopes are left unvouched; the parts it
        # keeps stay as they were, counted by the table's flag or the start's read of the held scopes
        risky = self._cut_vouched(name, cut)
        before = self._unvouched.get(name)
        # the withheld states re-read so far count once the last is read and the writer's record still holds each as the
        # start found it (_unmoved: no write touched it since, so no open write's row of it was read); before that, or
        # for one moved, they stay unvouched as the start found them
        unread = owed.unvouched - reread
        if reread:
            self._reread = with_entry(self._reread, name, self._reread.get(name, frozenset()) | reread)
        doubted = self._reread.get(name, frozenset()) & (before or frozenset())
        counted = await self._unmoved(name, doubted) if doubted and not unread and risky is not None else frozenset()
        if before is not None:
            before = before - counted
        vouched = None if risky is None or before is None else before | risky
        below = self._folded_below()
        # dropped when the fold deletes: a leftover the recovery's full covers by its name (below its claim, not told
        # since the generation was read, no save of this process in flight; decision 53), or a lost file. A file of the
        # older, unversioned name is never dropped here: no name says its commit ended, and no clock is compared
        told = self._told()
        doomable = tuple(
            sorted(
                {
                    left
                    for left in leftovers
                    if left != file
                    and left not in saving
                    and left not in OWN_DELTA_SAVES.in_flight
                    and (
                        # told before the generation was read: its commit landed, so the rows read hold it
                        left in known
                        or (
                            left not in told
                            and (version := delta_file_version(left)) is not None
                            and below is not None
                            and version < below
                        )
                    )
                }
                | {left for left in leftovers if left in lost}
            )
        )
        try:
            answer = await self._workers.run(
                partial(recovery_round, claims_kept=states_only),
                str(self.root),
                term,
                table.plain(),
                file,
                token,
                doomable,
                replaced,
                self.retention,
                below,
                self._open_files(name, covered=known | {file}),
                await self._pinned_fulls(),
                self._holding,
                # gated when the parts it reaches hold no open write's rows and the ones it keeps count already
                (risky is not None and not risky, before is not None and not before),
            )
        except BaseException:
            await asyncio.to_thread(_unlink_all, self.root, [file])
            raise
        outcome, manifest, states, deleted, full_bytes, covered, missing = answer
        self._measured_fulls(full_bytes)
        self._doom(covered, {})
        # every ask posted while the recovery read and published, judged against the generation it read
        self._drain()
        _RECOVERIES.labels(table=name, why=why, outcome=outcome).inc()
        if outcome != "recovered":
            await asyncio.to_thread(_unlink_all, self.root, [file])
            if outcome == "no_full":
                self._recover = without_entry(self._recover, name)
                self._recheck = True
            else:
                log.warning(
                    "a later writer's full is current: this writer's recovery publishes nothing",
                    extra={
                        "extra_data": {"term": term, "manifest": manifest, "table": name, **_named_missing(missing)}
                    },
                )
            return
        floor = self._vouched_floors.get(name) or self._judged_floors.get(name)
        read_at = split_generation_token(token)
        if read_at is not None and (floor is None or floor[0] != read_at[0]):
            # the first full of this log's incarnation (a lost log's new one, or no floor judged at the start): the list
            # walk judges records past the generation it read (_unread_past_full). Records of the new log it walked
            # before this were left to this recovery (a restore's own records name no file, by design)
            self._vouched_floors = with_entry(self._vouched_floors, name, read_at)
        if self._asked.get(name, 0) == asked:
            self._recover = without_entry(self._recover, name)
        else:
            # asked again while it ran (decision 29): that file's epoch may be past the generation read; owed again,
            # its restored record already vouched past by this recovery
            if (held := self._recover.get(name)) is not None:
                # its gone parts replaced by this recovery: only one found gone since is read by state again
                self._recover = with_entry(
                    self._recover,
                    name,
                    replace(
                        held,
                        restored_from=None,
                        parts_lost=held.parts_lost - owed.parts_lost,
                        unvouched=held.unvouched - reread,
                    ),
                )
            self._recheck = True
            self._marked = True
        if unread:
            # the next withheld state's part, in a pass of its own: one state's rows held at a time
            owed_now = self._recover.get(name)
            self._recover = with_entry(
                self._recover,
                name,
                _OwedRecovery("unvouched", unvouched=unread)
                if owed_now is None
                else replace(owed_now, unvouched=owed_now.unvouched | unread),
            )
            self._recheck = True
            self._marked = True
        elif name in self._reread:
            self._reread = without_entry(self._reread, name)
        if lost:
            left = {held: epoch for held, epoch in self._lost.get(name, {}).items() if held not in lost}
            if left:
                self._lost = with_entry(self._lost, name, MappingProxyType(left))
            else:
                self._lost = without_entry(self._lost, name)
        for lost_reach in named:
            _LOST_FILE_RECOVERIES.labels(table=name, why=lost_reach.why).inc()
            log.warning(
                "a lost delta file of a commit too big to list was recovered "
                + {
                    "notes": "from the keys its change notes name, read from L3 by key",
                    "states": "by its states, read from L3 by state: the notes no longer cover it",
                    "every_state": "by every state of the table, read from L3 by state: the notes no longer cover it "
                    "and its record does not mark its states complete",
                    "unnamed": "only as far as the leftover files name: its record names no notes bracket the ring "
                    "covers and no states",
                }[lost_reach.why],
                extra={
                    "extra_data": {
                        "table": name,
                        "epoch": lost_reach.epoch,
                        "why": lost_reach.why,
                        "keys": lost_reach.noted,
                        "states": list(lost_reach.scopes),
                        "detail": lost_reach.detail,
                    }
                },
            )
        self._published_one(name, vouched)
        if not states_only:
            # a re-read of states alone claims no told file covered: each state's share its part is current to is
            # dropped by the round (_folded_in), every other one folded there
            self._drop_covered(name, token, known)
        log.warning(
            "a folded table's full recovered from its leftover delta files' keys, read from L3 by key, and published",
            extra={
                "extra_data": {
                    "table": name,
                    "why": why,
                    "generation": token,
                    "manifest": manifest,
                    "leftover_files": len(leftovers),
                    "covered_files_skipped": skipped,
                    "keys": keyed[0],
                    "prefixes": keyed[1],
                    "states_replaced": len(replaced),
                    "withheld_reread": sorted(reread),
                    "withheld_left": len(unread),
                    "withheld_counted": len(counted),
                    "rows": rows,
                    "delete_markers": markers,
                    "states": states,
                    "deleted": deleted,
                }
            },
        )

    async def _unstamped_doubted(
        self,
        reader: _Reader,
        name: str,
        cut: CountCut,
        states: Collection[str],
        *,
        reading: Literal["reread", "rebuild"],
        why: str,
    ) -> frozenset[str]:
        """of ``states``, ``name``'s states withheld at the start whose parts a read under ``cut`` would build on a
        guess (:func:`_unstamped_doubts`; module docstring, "A clear no write version names"): logged and counted,
        loudly, with the operator's way out. A state not withheld at the start is never judged: its every write
        committed it or is open (and an open write's scope stays unvouched anyway).

        :param reader: how L3 is read
        :ptype reader: _Reader
        :param name: the table
        :ptype name: str
        :param cut: its count cut
        :ptype cut: CountCut
        :param states: its states about to be read
        :ptype states: Collection[str]
        :param reading: the read they are judged for
        :ptype reading: Literal["reread", "rebuild"]
        :param why: why the table is read (the counter's ``why``)
        :ptype why: str
        :return: the states doubted
        :rtype: frozenset[str]
        """
        held = self._held_at_start
        if held is None:
            return frozenset()
        judged = frozenset(states) & held.withheld
        doubted = await _unstamped_doubts(reader, self.tables[name], cut, judged, held.epochs)
        if doubted:
            counted = _RECOVERIES if reading == "reread" else _REBUILDS
            counted.labels(table=name, why=why, outcome="unstamped_clear").inc(len(doubted))
            log.error(
                f"withheld states left unvouched, never counted: {_UNSTAMPED_EXIT}",
                extra={
                    "extra_data": {
                        "table": name,
                        "read": reading,
                        "states": sorted(doubted)[:20],
                        "count": len(doubted),
                    }
                },
            )
        return doubted

    async def _unmoved(self, name: str, states: frozenset[str]) -> frozenset[str]:
        """of ``states``, the withheld states of ``name`` whose re-read parts count: the writer's record, read again by
        key now that every read of them ended (``ScopeEpochs.held``: the pending rows and the held scopes' own), still
        holds each withheld by exactly the rows that held it at the start. Then no write touched it since (a write
        touches a state in the transaction that writes its rows, so a row of it the reads saw is a touch this read
        sees), and the parts hold no row of a write still open, or of one that died after the start: every row read
        counts under the start's bound. A state moved since stays unvouched: a commit told counts it (:meth:`settled`),
        else the next start re-reads it. One read a table, at its last state's pass; the rows read are the pending
        rows (372 on reports' dev, 2026-12-13), never a scope no write holds.

        :param name: the table
        :ptype name: str
        :param states: its withheld states re-read
        :ptype states: frozenset[str]
        :return: the states that count
        :rtype: frozenset[str]
        :raises Exception: a failed read; the recovery is logged, counted and tried again (its parts re-read then)
        """
        was = self._held_at_start
        if self._scopes is None or was is None:
            return frozenset()
        now = await self._scopes.held()

        def holding(snapshot: EpochSnapshot, scope: str) -> dict[str, int]:
            # function-local: the rows holding one scope, a handful
            return {key: pending for key, pending in snapshot.holders.items() if _held_scope(key) == scope}

        counted = frozenset(
            scope
            for scope in states
            if scope in now.withheld and holding(now, scope) == holding(was, scope) and holding(was, scope)
        )
        if states - counted:
            _RECOVERIES.labels(table=name, why="unvouched", outcome="moved").inc()
            log.warning(
                "withheld states re-read from L3 stay unvouched: a write touched them since the start, so the re-read "
                "may hold its rows; a commit of theirs counts them, else the next start re-reads them",
                extra={"extra_data": {"table": name, "states": sorted(states - counted)[:20]}},
            )
        return counted

    async def _recovery_delta(
        self,
        reader: _Reader,
        table: FoldedTable,
        work: str,
        files: Sequence[str],
        lost: Mapping[str, str],
        term: int,
        parts_lost: frozenset[str] = frozenset(),
        resets_past: tuple[str, ...] = (),
    ) -> tuple[str, int, int, list[_LostReach], tuple[str, ...], tuple[int, int]]:
        """the recovery delta (decision 28) of ``table``: the keys and prefixes its leftover ``files`` name and the keys
        the lost files' notes name, gathered in a worker process into a file of Arrow (:func:`recovery_reach_job`);
        their rows read from L3 by key a page of keys at a time, each page written beside the fulls as it comes
        (:class:`_RowsFile`), never held whole; then the delta built, compressed and saved in the worker
        (:func:`recovery_delta_job`). Plain paths in, a file name and counts out.

        :param reader: how L3 is read
        :ptype reader: _Reader
        :param table: the table
        :ptype table: FoldedTable
        :param work: the recovery's own files' stem, under the root
        :ptype work: str
        :param files: the leftover delta files to read the keys of
        :ptype files: Sequence[str]
        :param lost: each lost file onto its epoch: its keys come from its record (decision 31)
        :ptype lost: Mapping[str, str]
        :param term: the writer's term: the recovery delta's file is named by it (decision 53), so a later full that
            claims past it covers it by its name
        :ptype term: int
        :param parts_lost: the states whose part file the current full names and the volume no longer has
            (:meth:`_parts_lost`), or a gated start's withheld state re-read (:meth:`_owe_rereads`): each read from L3
            by state (:func:`_state_rows`) and its part replaced whole, as a lost file's states are (decision 31). The read's key is the state: rows touched are that state's rows, the
            part's own size, never another state's or another table's
        :ptype parts_lost: frozenset[str]
        :param resets_past: the owed reset clears among ``files`` the log places past the full
            (:meth:`_owed_resets_past`)
        :ptype resets_past: tuple[str, ...]
        :return: the recovery delta's file, its rows and markers, each lost file's reach, the states replaced whole, and
            the keys and prefixes read by key
        :rtype: tuple
        """
        types = _table_types(table)
        kinds = dict(table.kinds)
        # what only the lost files named, from their records (decision 31): keys from the notes, else whole states
        named: list[_LostReach] = []
        noted_files: list[str] = []
        # each noted file's lost file: placed among the leftovers by its name, so a leftover's copy-only drop after it
        # drops its keys and one before it does not (recovery_reach_job)
        noted_from: list[str] = []
        for index, (lost_file, epoch) in enumerate(lost.items()):
            noted_file = f"{work}.noted{index}.arrow"
            lost_reach = await self._lost_commit_reach(table, epoch, noted_file)
            named.append(lost_reach)
            if lost_reach.why == "notes":
                noted_files.append(noted_file)
                noted_from.append(lost_file)
        reach_file = f"{work}.reach.arrow"
        keys_file = f"{work}.keys.arrow"
        prefixes, count = await self._workers.run(
            recovery_reach_job,
            str(self.root),
            table.plain(),
            table.kinds,
            table.delta_scope,
            tuple(files),
            tuple(noted_files),
            reach_file,
            keys_file,
            reader.page_size,
            tuple(noted_from),
            resets_past,
        )
        # a reset's clear, the empty prefix, is cleared in the recovery delta and never read (recovery_reach_job's WHY)
        held = [dict(prefix) for prefix in prefixes if prefix]
        pages_file = f"{work}.pages.arrow"
        pages = await asyncio.to_thread(_RowsFile, self.root / pages_file, pa.schema(list(types.items())))
        try:
            casts = tuple(sql_cast(kinds[column]) for column in table.key)
            # one page of keys at a time, picked in the worker (recovery_reach_job), its Arrow key columns bound as they
            # are (KeyBatch's Arrow mode)
            async with aclosing(_reach_pages(self.root / keys_file)) as chunks:
                async for chunk in chunks:
                    columns = [chunk.column(column) for column in table.key]
                    for page in await read_keyed_arrow(
                        reader.l3, table.name, keys=KeyBatch(table.key, columns, casts), types=types
                    ):
                        await asyncio.to_thread(pages.write, page)
            for width, values in _prefixes_by_width(table.key, held).items():
                # every row under a prefix a leftover file cleared, by a key-led read of the prefix: the load's own size
                for page in await read_keyed_arrow(
                    reader.l3,
                    table.name,
                    keys=KeyBatch(
                        table.key[:width], values, tuple(sql_cast(kinds[column]) for column in table.key[:width])
                    ),
                    types=types,
                ):
                    await asyncio.to_thread(pages.write, page)
        finally:
            await asyncio.to_thread(pages.close)
        noting = [lost_reach for lost_reach in named if lost_reach.why == "notes"]
        unstated = False
        if table.delta_scope is not None and noting:
            unstated = await self._workers.run(
                recovery_unstated_job, str(self.root), table.key, table.kinds, reach_file, pages_file
            )
            if unstated and all(lost_reach.fallback or lost_reach.fallback_every for lost_reach in noting):
                named = [
                    replace(
                        lost_reach,
                        why="every_state" if lost_reach.fallback_every else "states",
                        scopes=lost_reach.fallback,
                        detail="a key its notes name is gone from L3 and no file names its state",
                    )
                    if lost_reach.why == "notes"
                    else lost_reach
                    for lost_reach in named
                ]
            else:
                # none gone of an unknown state; or one commit names no states, and its marker is refused (retried)
                unstated = False
        # a gone part's states replaced whole beside a lost file's: the gone file is never read, its rows L3's
        replaced = tuple(sorted({scope for lost_reach in named for scope in lost_reach.scopes} | parts_lost))
        if any(lost_reach.why == "every_state" for lost_reach in named):
            # a record not marking its states complete (decision 54 (c)): every state the table holds, replaced whole
            replaced = tuple(sorted({*replaced, *await self._every_state(reader, table)}))
        state_files: tuple[str, ...] = ()
        if replaced:
            states_file = f"{work}.states.arrow"
            states = await asyncio.to_thread(_RowsFile, self.root / states_file, pa.schema(list(types.items())))
            try:
                async for page in _state_rows(reader, table, types, replaced):
                    await asyncio.to_thread(states.write, page)
            finally:
                await asyncio.to_thread(states.close)
            state_files = (states_file,)
        file, rows, markers = await self._workers.run(
            recovery_delta_job,
            str(self.root),
            table.plain(),
            table.kinds,
            table.delta_scope,
            reach_file,
            (pages_file, *state_files),
            prefixes,
            replaced,
            unstated,
            term,
        )
        return file, rows, markers, named, replaced, (count, len(held))

    async def _lost_commit_reach(self, table: FoldedTable, epoch: str, noted_file: str) -> _LostReach:
        """what a lost file's commit reached, from its epoch's record (decision 31): the keys the change notes name in
        its bracket while the ring covers it (written to ``noted_file`` a page at a time, kept only when every page
        was read); else the states it names; else nothing.

        :param table: the table
        :ptype table: FoldedTable
        :param epoch: the epoch whose file was lost
        :ptype epoch: str
        :param noted_file: where its noted keys are written, under the root: a text column a key column
        :ptype noted_file: str
        :return: how many keys the notes named, or the states, and why
        :rtype: _LostReach
        :raises GenerationUnavailableError: when the epoch log cannot be read (the recovery is tried again)
        """
        record = await self._changes.change(table.name, epoch) if self._changes is not None else None
        if record is None:
            return _LostReach(epoch=epoch, why="unnamed", detail="the epoch log holds no record of it")
        sink = await asyncio.to_thread(
            _RowsFile, self.root / noted_file, pa.schema([(column, pa.string()) for column in table.key])
        )
        try:
            noted = await self._noted_keys(table, record, sink)
        finally:
            await asyncio.to_thread(sink.close)
        if not isinstance(noted, int):
            # the notes could not name every key: none of the pages read stands for the commit's reach
            await asyncio.to_thread(_unlink_all, self.root, [noted_file])
        scopes = _table_scopes(table, record)
        if isinstance(noted, int):
            return _LostReach(
                epoch=epoch, why="notes", noted=noted, fallback=scopes or (), fallback_every=scopes is None
            )
        if scopes is None:
            # the record does not mark its states complete: they may be a strict subset of what the commit wrote
            return _LostReach(
                epoch=epoch, why="every_state", detail=f"{noted}; its record does not mark its states complete"
            )
        if scopes:
            return _LostReach(epoch=epoch, why="states", scopes=scopes, detail=noted)
        return _LostReach(epoch=epoch, why="unnamed", detail=f"{noted}; the record names none of the table's states")

    async def _every_state(self, reader: _Reader, table: FoldedTable) -> tuple[str, ...]:
        """every state ``table`` holds, as its scopes name them, for a lost file whose record does not mark its states
        complete (decision 54 (c)): the states the current full has parts of (one L3 no longer holds then has no part),
        and the distinct states L3 holds (one the full lacks: a state new since it), read a page of states at a time.

        :param reader: how L3 is read
        :ptype reader: _Reader
        :param table: the table, which has a scope
        :ptype table: FoldedTable
        :return: the states
        :rtype: tuple[str, ...]
        """
        assert table.scope is not None  # noqa: S101 -- _table_scopes answers None only for a scoped table
        column, prefix = table.scope
        current = await acurrent_full_manifest(self.root)
        entry = current.tables.get(table.name) if current is not None else None
        held = {part.scope for part in entry.parts if part.scope is not None} if entry is not None else set()
        values = await keyset_scope_values(
            reader.l3,
            table.name,
            scope_column=column,
            scope_type=_table_types(table)[column],
            page_size=reader.page_size,
        )
        return tuple(sorted(held | {f"{prefix}{value}" for value in values if value is not None}))

    async def _noted_keys(self, table: FoldedTable, record: EpochChange, sink: _RowsFile) -> int | str:
        """write every key the change notes name in ``record``'s bracket to ``sink``, a page at a time as Arrow; how
        many, or why they cannot (the caller then drops what was written).

        :param table: the table
        :ptype table: FoldedTable
        :param record: the lost file's record
        :ptype record: EpochChange
        :param sink: the noted keys' file
        :ptype sink: _RowsFile
        :return: the keys written; or why not (``no_bracket``, ``no_notes_reader``, ``whole_table``, or the reader's
            word: ``not_covered`` once the ring no longer holds the bracket)
        :rtype: int | str
        """
        if record.noted_between is None:
            return "no_bracket"
        if self._notes is None:
            return "no_notes_reader"
        count = 0
        async with aclosing(noted_key_pages(self._notes, table.name, record.noted_between)) as pages:
            async for page in pages:
                if not isinstance(page, NotedKeysPage):
                    return page
                if page.whole_table:
                    # another commit's load or truncate in the bracket: the keys are not the reach
                    return "whole_table"
                if page.keys:
                    # the reader's page as its Arrow key batch (a text column a key column, off the loop), named by
                    # the table's key: the page's own size, never a tuple a key here
                    batch = await asyncio.to_thread(page.key_batch)
                    keys = batch.rename_columns(list(table.key))
                    await asyncio.to_thread(sink.write, keys)
                    count += keys.num_rows
        return count

    def _doom(self, files: Sequence[str], tokens: Mapping[str, str], *, landed_nothing: bool = False) -> None:
        """remember ``files`` as covered delta files to delete once every copy is past them (decision 54), and each
        doomed or reused file's epoch where ``tokens`` names it. Kept (``retention="keep"``), nothing is remembered,
        but the files of ``landed_nothing``.

        **The one exception to "keep"** (Pace's ruling, 2026-12-03; ``docs/design-pod-delta-files.md`` decision 51).
        With ``landed_nothing`` each of ``files`` is a failed load's file whose record (its epoch in ``tokens``) says
        nothing of it landed: none committed, no COMMIT in doubt. It is remembered whatever the retention and deleted
        by the same rule as any covered file (:meth:`_delete_covered`: both fulls cover it by name, nothing in use
        names it, not in flight, every copy's beat past the record's epoch), so a copy older than 0.96.6 still waiting
        to read it keeps it. Why "keep" lets it go: "keep" keeps a delta file so a lagging copy finds the file its next
        epoch names and as the history of what landed. Such a file holds no row that reached L3, so it is no history,
        and once every copy is past its record no copy needs it; kept, each failed load's file stayed on the volume for
        ever, as large as every row its request sent. Every other file under "keep" stays: a file whose rows landed is
        history, and an orphan whose commit's reply was lost may have landed (``sweep_orphan_delta_files``).

        :param files: the files newly covered
        :ptype files: Sequence[str]
        :param tokens: file -> the epoch its commit was told at, where known (with ``landed_nothing``, its record's)
        :ptype tokens: Mapping[str, str]
        :param landed_nothing: whether ``files`` are failed loads' files whose records say nothing of them landed
        :ptype landed_nothing: bool
        :return: nothing
        :rtype: None
        """
        if landed_nothing and files:
            held = dict(self._doomed_landed_nothing)
            held.update({file: tokens[file] for file in files if file in tokens})
            self._doomed_landed_nothing = MappingProxyType(held)
        if self.retention != "delete":
            return
        if files:
            self._doomed = tuple(sorted(set(self._doomed) | set(files)))
        held_files = set(self._doomed) | set(self._reused)
        epochs = {file: epoch for file, epoch in self._doomed_epochs.items() if file in held_files}
        epochs.update({file: tokens[file] for file in held_files if file not in epochs and file in tokens})
        self._doomed_epochs = MappingProxyType(epochs)

    async def _pinned_fulls(self) -> tuple[str, ...] | None:
        """the full manifests live copies read now, from their beats (``CopyPositions.pinned_fulls``), handed to the
        next round so it deletes no file one names; None when the beats could not be read (the round deletes no file of
        the fulls); empty with no beats to read (a fold given none, as before 0.96.4). One read of the beats a round
        (a listing and a get a copy, of the memory ``leases`` bucket), never L3 and never a read a change.

        :return: the manifests, or None
        :rtype: tuple[str, ...] | None
        """
        if self._copies is None:
            return ()
        pinned = (await self._copies.positions()).pinned_fulls()
        if pinned is None:
            _FULL_DELETES_KEPT.inc()
        return pinned

    async def _delete_covered(self) -> None:
        """delete each covered delta file no copy can still need (decision 54; its first rule: when in doubt, keep).
        A file goes only when the current and the previous full both cover it by its name (decision 53), no manifest in
        use names it, it is not in flight (told and unfolded, waiting to be confirmed, or a save of this process not
        ended), and every live copy's beat, read again immediately before this delete, is at or past its epoch in the
        same incarnation (its told epoch; else the previous full's version of the table, which is at or past it). A copy
        behind keeps that file; a copy starting, a beat unreadable, lacking the table or of another incarnation, or a
        read that fails keeps every file this round. Idempotent (a file gone already is no error) and logged per file
        with the beats that allowed it. A delete the volume fails (any error but "not there") keeps that file and every
        file this round: never read as gone, it is tried again at the next round's delete.

        Kept (``retention="keep"``), only the failed loads' files whose records say nothing of them landed
        (:meth:`_doom`'s ``landed_nothing``, the ruling that lets them go) are candidates, by the same rule; with no
        copies' positions (a fold given none) nothing is deleted.

        :return: nothing
        :rtype: None
        """
        if self._copies is None:
            return
        doomed = set(self._doomed) | set(self._reused) if self.retention == "delete" else set()
        # owed files placed by their records (_place_owed), remembered only when the fold deletes
        owed = self._owed_at
        candidates = tuple(sorted(doomed | set(self._doomed_landed_nothing) | set(owed)))
        if not candidates:
            return
        current, previous = await asyncio.to_thread(_current_and_previous, self.root)
        if current is None or previous is None:
            return
        named = current.files() | previous.files()
        busy = self._told() | OWN_DELTA_SAVES.in_flight | {item.file for item in self._unconfirmed}
        gone: set[str] = set()
        for file in candidates:
            table = file.split("/", 1)[0]
            now, before = current.tables.get(table), previous.tables.get(table)
            placed = owed.get(file)
            # an owed file carries no write version, so no full covers it by its name: it is held once both fulls'
            # floors are at or past its record (each full holds every record of its table through its floor)
            held = (
                placed is not None
                and now is not None
                and before is not None
                and _floor_holds(now, placed)
                and _floor_holds(before, placed)
            )
            if (
                file in named
                or file in busy
                or now is None
                or before is None
                or not ((now.covers(file) and before.covers(file)) or held)
            ):
                continue
            epoch = self._doomed_landed_nothing.get(file) or self._doomed_epochs.get(file) or placed or before.version
            # read again right before each delete, never once a round: a copy that started meanwhile keeps it
            positions = await self._copies.positions()
            verdict = positions.judge(table, epoch)
            if verdict == "behind":
                _DELETES_KEPT.labels(table=table, why=verdict).inc()
                continue
            if verdict != "delete":
                _DELETES_KEPT.labels(table=table, why=verdict).inc()
                log.info(
                    "the fold deletes no delta file this round: a copy's position is not known",
                    extra={
                        "extra_data": {"table": table, "file": file, "why": verdict, "beats": positions.said(table)}
                    },
                )
                break
            try:
                # unlink's "not there" alone is gone (volume_lookup's rule); any other error is the volume's
                await asyncio.to_thread(_unlink_all, self.root, [file])
            except OSError as error:
                _DELETES_KEPT.labels(table=table, why="volume_error").inc()
                log.warning(
                    "the volume failed a delta file's delete: it is kept, and the fold deletes no more this round",
                    extra={"extra_data": {"table": table, "file": file, "error": repr(error)}},
                )
                break
            gone.add(file)
            _DELETED.labels(table=table).inc()
            if file in self._doomed_landed_nothing:
                _LANDED_NOTHING_DELETED.labels(table=table, retention=self.retention).inc()
            log.info(
                "a covered delta file deleted: every copy is past it",
                extra={"extra_data": {"table": table, "file": file, "epoch": epoch, "beats": positions.said(table)}},
            )
        if gone:
            await self._thin_lists(gone)
            self._doomed = tuple(file for file in self._doomed if file not in gone)
            self._reused = tuple(file for file in self._reused if file not in gone)
            self._doomed_epochs = MappingProxyType(
                {file: epoch for file, epoch in self._doomed_epochs.items() if file not in gone}
            )
            self._doomed_landed_nothing = MappingProxyType(
                {file: epoch for file, epoch in self._doomed_landed_nothing.items() if file not in gone}
            )
            self._owed_at = MappingProxyType({file: token for file, token in self._owed_at.items() if file not in gone})

    def _drop_covered(self, table: str, token: str, known: frozenset[str]) -> None:
        """drop from the folds' queue each of ``table``'s commits its rebuild at ``token`` holds (of that incarnation,
        at or below its count; of another, one told before the generation was read: a commit of the lost log): a copy
        applies only the deltas newer than a part, and a fold of an older one would undo a later write. Their files
        are deleted with the next round's when the fold deletes (``retention``), else kept.

        :param table: the table rebuilt
        :ptype table: str
        :param token: the generation its parts are current to
        :ptype token: str
        :param known: the table's files told before that generation was read
        :ptype known: frozenset[str]
        :return: nothing
        :rtype: None
        """
        held = split_generation_token(token)

        def covered(name: str, file: str, share_token: str) -> bool:
            if name != table or held is None:
                return False
            parsed = split_generation_token(share_token)
            if parsed is not None and parsed[0] != held[0]:
                return file in known
            return parsed is not None and parsed[1] <= held[1]

        dropped = {file for name, file, share_token in self._queued if covered(name, file, share_token)}
        dropped |= {share[2] for share in self._pending if covered(share[0], share[2], share[3])}
        # each dropped file's epoch, as told, before the queue lets it go
        told_tokens = {file: share_token for name, file, share_token in self._queued if file in dropped}
        told_tokens.update({share[2]: share[3] for share in self._pending if share[2] in dropped})
        self._queued = tuple(item for item in self._queued if not covered(*item))
        self._pending = tuple(share for share in self._pending if not covered(share[0], share[2], share[3]))
        left = {item[1] for item in self._queued} | {share[2] for share in self._pending}
        # kept (decision 51): nothing is remembered to delete (_doom keeps nothing)
        self._doom(tuple(sorted(dropped - left)), told_tokens)
        self._measure()


@dataclass(frozen=True, slots=True)
class _LostReach:
    """what a lost file's commit reached, from its record (decision 31).

    :ivar epoch: the epoch whose file was lost
    :ivar why: ``notes``, ``states`` or ``unnamed``
    :ivar noted: for ``notes``, how many keys its notes name (written to the recovery's noted keys' file)
    :ivar scopes: for ``states``, the table's states the record names, as its scopes name them (``state:CA``)
    :ivar detail: why the notes could not name the keys, for the log line
    :ivar fallback: for ``notes``, the states the record names: read instead when a key the notes name is gone from L3
        and no file names its state (a table keyed without its state), so no marker of it could be filed
    :ivar fallback_every: for ``notes``, the record does not mark its states complete: every state is read instead
    """

    epoch: str
    why: _LostWhy
    noted: int = 0
    scopes: tuple[str, ...] = ()
    detail: str = ""
    fallback: tuple[str, ...] = ()
    fallback_every: bool = False


def _last_reset(changes: Sequence[EpochChange]) -> int:
    """the index in ``changes`` of the last whole-table reset record naming its file, ``-1`` for none: every write
    before it was cleared by it, so none of them is a change the full still owes.

    :param changes: a table's records, as a walk of the log read them by key
    :ptype changes: Sequence[EpochChange]
    :return: its index, or ``-1``
    :rtype: int
    """
    found = -1
    for index, change in enumerate(changes):
        if change.whole_table and change.reason == RESET_REASON and change.delta_file is not None:
            found = index
    return found


def _unread_writes(changes: Sequence[EpochChange]) -> list[str]:
    """the tokens of the writes in ``changes`` naming no delta file that no restore wrote
    (``EpochChange.fileless_write`` and not ``EpochChange.restored``), after the last reset naming its file
    (:func:`_last_reset`): the records the writer never moves a full past.

    WHY (owner, 2026-12-14): such a record's rows may be in no delta file (a hub load stopped past its prefix bound
    writes one keys unknown), and every recovery by key reads only what the delta files name, so a full moved past it
    holds the old values, which copies then load in place of the hole they had refused. A log restore's own record names
    no file by design and its window is vouched for (:meth:`DeltaFolds._restored_past`); quiet-time cleanup's own delete
    moves no row a reader sees (``EpochChange.cleanup``); a reset clears every row written before it. The one list the
    writer's start, its list walk and the restored record's guard (:func:`_held_back`) all judge by.

    :param changes: a table's records, as a walk of the log read them by key
    :ptype changes: Sequence[EpochChange]
    :return: their tokens, oldest first
    :rtype: list[str]
    """
    after = _last_reset(changes) + 1
    return [change.token for change in changes[after:] if change.fileless_write and not change.restored]


def _fileless_reset(changes: Sequence[EpochChange]) -> str | None:
    """the position of the first whole-table reset record of ``changes`` naming no file (neither a change file nor an
    owed one): :class:`~threetears.core.exceptions.FilelessResetError`'s.

    :param changes: a table's records, as a walk of the log read them by key
    :ptype changes: Sequence[EpochChange]
    :return: its generation token, or None when every reset names its file
    :rtype: str | None
    """
    return next(
        (
            change.token
            for change in changes
            if change.whole_table and change.reason == RESET_REASON and change.delta_file is None
        ),
        None,
    )


@dataclass(frozen=True, slots=True)
class _Heard:
    """what a list round read of the epoch log for one table's point (:meth:`DeltaFolds._heard`), in this order: the
    log's state, then the table's newest record, then (only when the log held none of the table) its state again.

    :ivar incarnation: the log's incarnation
    :ivar head: the log's newest sequence, read before the table's newest record
    :ivar newest: the sequence of the table's newest record the log holds; 0 when it holds none
    :ivar front_after: the log's oldest sequence, read after :attr:`newest`; None when not read (the log held a record
        of the table) or the log changed incarnation meanwhile
    """

    incarnation: str
    head: int
    newest: int
    front_after: int | None


def _past(token: str | None, than: str | None) -> bool:
    """whether ``token`` is strictly past ``than``, both of one incarnation; False when either is None or not a token,
    or they are of two incarnations (never compared by count across them)."""
    if token is None or than is None:
        return False
    mine, theirs = split_generation_token(token), split_generation_token(than)
    return mine is not None and theirs is not None and mine[0] == theirs[0] and mine[1] > theirs[1]


def _holds_through(held: tuple[str, int, str] | None, incarnation: str, head: int) -> bool:
    """whether this writer's list of a table (:attr:`DeltaFolds._lists`) holds every record through ``head`` of the
    log ``incarnation``: then a list round reads nothing more of the log for its point."""
    if held is None or held[0] != incarnation:
        return False
    parsed = split_generation_token(held[2])
    return parsed is not None and parsed[0] == incarnation and parsed[1] >= head


def _vouched(through: str, heard: _Heard | None) -> str:
    """how far a table's list holds every record, given that it holds every record through ``through`` (its walk
    complete to there) and what the round read of the log (``delta_list``, "How far the walk reached"): the log's head
    when the walk can vouch for the span up to it, else ``through`` as it is. Never a guess, never a clock:

    - the log holds a record of the table: the list must hold it (``through`` at or past it). Nothing of the table lies
      after it up to the head, read before it: a record at or before the head is seen as the newest or before it;
    - the log holds none of the table: the log's front, read after that, must not have passed ``through``, so no record
      after ``through`` can have left the log unheard (a writer down past the log's retention may have missed one: it
      records nothing, and its reader is answered as before).

    :param through: the token the list holds every record of the table through
    :ptype through: str
    :param heard: what the round read of the log; None when it read none
    :ptype heard: _Heard | None
    :return: the token the list holds every record through
    :rtype: str
    """
    parsed = split_generation_token(through)
    if heard is None or parsed is None or parsed[0] != heard.incarnation or heard.head <= parsed[1]:
        return through
    known = parsed[1]
    if heard.newest > 0:
        if known < heard.newest:
            return through  # the walk did not reach the table's newest record: nothing vouched past it
    elif heard.front_after is None or heard.front_after > known + 1:
        return through  # the log let go of records after the list's end: one of the table's may have gone unheard
    return f"{heard.incarnation}:{heard.head}"


def _lacking(current: FullManifest | None, tables: Mapping[str, FoldedTable]) -> tuple[str, ...]:
    """the tables ``current`` does not hold, or holds over other columns than their schema's (:meth:`DeltaFolds.
    lacking`).

    :param current: the current manifest; None when none is published
    :ptype current: FullManifest | None
    :param tables: the folded tables, by name
    :ptype tables: Mapping[str, FoldedTable]
    :return: their names, sorted
    :rtype: tuple[str, ...]
    """
    if current is None:
        return tuple(sorted(tables))
    return tuple(
        sorted(
            name
            for name, table in tables.items()
            if name not in current.tables or other_columns_parts(current.tables[name], table.kinds)
        )
    )


def _table_scopes(table: FoldedTable, record: EpochChange) -> tuple[str, ...] | None:
    """the states of ``table`` a record names, when it marks them complete
    (:func:`~threetears.core.collections.epoch_change.complete_scopes`): its scopes under the table's scope prefix (a
    scope of another prefix is another table's, since each row's scope is its prefix and its scope column's value).

    Why only marked (decision 54 (c)): a record without the mark names the states its writer touched, which nothing
    ties to the rows its commit wrote; recovering only those would keep the old rows of a state it missed.

    :param table: the table
    :ptype table: FoldedTable
    :param record: the record
    :ptype record: EpochChange
    :return: the states, as the table's scopes name them; None for a scoped table whose record does not mark its states
        complete (every state is recovered); empty for a table with no scope
    :rtype: tuple[str, ...] | None
    """
    if table.scope is None:
        return ()
    complete = complete_scopes(record.scopes)
    if not complete:
        # the mark naming no state (complete_scopes: empty) is recovered as every state, as before it read as unknown:
        # a lost file's recovery here also reads other commits' keys in the notes bracket, and an empty fallback
        # refuses a key gone of no known state instead of reading every state (_recover's unstated)
        return None
    return tuple(scope for scope in complete if scope.startswith(table.scope[1]))


async def _state_rows(
    reader: _Reader, table: FoldedTable, types: Mapping[str, Any], scopes: Sequence[str]
) -> AsyncIterator[Any]:
    """every row L3 holds of the states ``scopes`` name (decision 31): one keyset read led by the state column, the
    states a set filter on it, so each page seeks the states' index range (the key when it leads with the state, the
    table's state index otherwise), never the table.

    :param reader: how L3 is read
    :ptype reader: _Reader
    :param table: the table, which has a scope
    :ptype table: FoldedTable
    :param types: its columns' Arrow types, in order
    :ptype types: Mapping[str, Any]
    :param scopes: the states, as its scopes name them
    :ptype scopes: Sequence[str]
    :return: the pages, as read (the caller writes each beside the fulls)
    :rtype: AsyncIterator[pyarrow.Table]
    """
    assert table.scope is not None  # noqa: S101 -- _table_scopes names states only of a scoped table
    kind = dict(table.kinds)[table.scope[0]]
    async for page in keyset_scope_pages(
        reader.l3,
        table.name,
        table.key,
        types=types,
        scope_column=table.scope[0],
        scope_values=[typed_text(kind, scope.removeprefix(table.scope[1])) for scope in scopes],
        scope_array=f"{sql_cast(kind)}[]",
        page_size=reader.page_size,
    ):
        yield page


#: what a doubted state's refusal tells the operator (module docstring, "A clear no write version names")
_UNSTAMPED_EXIT: Final = (
    "an older writer's clear with no write version at these states, newer than every row a committed write left them "
    "and than the table's newest operator reset, so no reader can tell it from a dead write's clear: their parts are "
    "left as they were, unvouched, and a copy refuses the table. Fix: a write that rewrites these states and commits "
    "them (its commit moves them and the table is flagged); or an operator's reset of the table (a TRUNCATE through "
    "the hub), after which the writer's next start counts these states as holding only what was written after it"
)


async def _committed_since(
    reader: _Reader, table: FoldedTable, cut: CountCut, scope: str, unstamped: int
) -> int | None:
    """the epoch of a row of the state ``scope`` stamped at or past ``unstamped`` whose write version is at most the
    state's bound (NULL and open writes never: neither says a commit came first), or None: the state's rows read by
    state under ``cut`` (the read the re-read itself makes, :func:`_state_rows`, its key, stamp and version columns
    alone), the newest version of each key that counts, judged as Arrow a page at a time. Under the cut a row the
    clear hid is older than it and so no answer anyway; a key a later counted write changed answers that write's row,
    which is newer still. So the answer is never a row the read does not hold, and a doubt it misses is no doubt."""
    assert table.scope is not None  # noqa: S101 -- a cut is made only for a scoped table
    every = _table_types(table)
    types = {
        **{key: every[key] for key in table.key},
        EPOCH_COLUMN: pa.int64(),
        cut.version: pa.int64(),
    }
    bound = cut.committed_bound(scope.removeprefix(table.scope[1]))
    with counting({table.name: cut}):
        async for page in _state_rows(reader, table, types, (scope,)):
            stamps = page.column(EPOCH_COLUMN)
            versions = page.column(cut.version)
            counted = pc.and_(
                pc.greater_equal(stamps, unstamped),
                pc.and_(pc.is_valid(versions), pc.less_equal(versions, bound)),
            )
            found = pc.filter(stamps, pc.fill_null(counted, False))
            if len(found):
                return int(pc.min(found).as_py())
    return None


async def _unstamped_doubts(
    reader: _Reader, table: FoldedTable, cut: CountCut, scopes: Collection[str], epochs: Mapping[str, int]
) -> frozenset[str]:
    """of ``scopes`` (a table's withheld states, as the writer's record names them), those whose parts a read under
    ``cut`` would build on a guess: a clear no write version names may have hidden their committed rows for a write
    that never committed them (:meth:`~threetears.interfaces.keyed.keys.CountCut.doubts`). Each state: one keyed read
    of its markers (:func:`~threetears.core.collections.run_markers.newest_unstamped_clear`) and, only when one no
    version names is found, the state's versions from it up (:func:`_committed_since`). A state with no such marker
    costs one read of its own markers.

    :param reader: how L3 is read
    :ptype reader: _Reader
    :param table: the table, which has a scope
    :ptype table: FoldedTable
    :param cut: the count cut its parts are read under
    :ptype cut: CountCut
    :param scopes: the states, as its scopes name them
    :ptype scopes: Collection[str]
    :param epochs: each state's epoch as the writer's record held it at the start (``EpochSnapshot.epochs``)
    :ptype epochs: Mapping[str, int]
    :return: the states doubted
    :rtype: frozenset[str]
    """
    assert table.scope is not None  # noqa: S101 -- a cut is made only for a scoped table
    declared = versioned_table(table.name, l3=True)
    if declared is None or (declared.markers is None and declared.resets is None):
        return frozenset()
    schema = table.name.rsplit(".", 1)[0] if "." in table.name else None
    prefix = table.scope[1]
    doubted: set[str] = set()
    for scope in sorted(scopes):
        text = scope.removeprefix(prefix)
        unstamped = await newest_unstamped_clear(reader.l3, declared.name, schema, text)
        since = None if unstamped is None else await _committed_since(reader, table, cut, scope, unstamped)
        if cut.doubts(unstamped, since, moved_past=epochs.get(scope, 0) > cut.committed_bound(text)):
            doubted.add(scope)
    return frozenset(doubted)


@dataclass(frozen=True, slots=True)
class _Reader:
    """how the writer reads L3 for a rebuild (:meth:`DeltaFolds.start`)."""

    l3: Any
    generations: GenerationSource
    page_size: int


@dataclass(frozen=True, slots=True)
class _Kind:
    """a column's name and type tag: all :func:`~threetears.core.collections.schema_backed.rail_arrow_types` reads of
    a column. Never a :class:`~threetears.core.collections.schema_backed.Column` built from the tag alone: that is
    refused for a column whose declaration needs more (a ``NUMERIC`` its precision and scale, an enum its values, a
    vector its size), which refused the writer's start and its rebuild of a full for every such table (2026-11-23)."""

    name: str
    column_type: str


def _kinds_types(kinds: Sequence[tuple[str, str]]) -> dict[str, Any]:
    """columns' Arrow types as the L3 rail answers them, in order, from their ``(column, column_type)`` tags.

    :param kinds: each column's type tag, :attr:`FoldedTable.kinds`
    :ptype kinds: Sequence[tuple[str, str]]
    :return: column -> its Arrow type
    :rtype: dict[str, Any]
    """
    return rail_arrow_types([_Kind(name, kind) for name, kind in kinds])


def _kinds_instants(kinds: Sequence[tuple[str, str]]) -> frozenset[str]:
    """the ``timestamptz`` columns the rail answers as text, from their ``(column, column_type)`` tags: those a file the
    writer makes of L3's rows holds in one spelling (``schema_backed.rail_instant_columns``).

    :param kinds: each column's type tag, :attr:`FoldedTable.kinds`
    :ptype kinds: Sequence[tuple[str, str]]
    :return: the columns
    :rtype: frozenset[str]
    """
    return rail_instant_columns([_Kind(name, kind) for name, kind in kinds])


def _table_types(table: FoldedTable) -> dict[str, Any]:
    """a table's columns' Arrow types as the L3 rail answers them, in order.

    :param table: the table
    :ptype table: FoldedTable
    :return: column -> its Arrow type
    :rtype: dict[str, Any]
    :raises ValueError: when the table names no column types (``FoldedTable.kinds``)
    """
    if not table.kinds:
        raise ValueError(f"{table.name}: a rebuild reads the table by its column types; make it FoldedTable.of")
    return _kinds_types(table.kinds)


def _lead_array(table: FoldedTable) -> str:
    """the SQL array cast of a table's lead key column, for its keyset read (a declared lead is hashed on YugabyteDB).

    :param table: the table
    :ptype table: FoldedTable
    :return: the cast
    :rtype: str
    """
    return f"{sql_cast(dict(table.kinds)[table.key[0]])}[]"


def _declared_pages(
    reader: _Reader,
    table: FoldedTable,
    why: str,
) -> AsyncGenerator[Any, None]:
    """a table's whole read for its rebuild, declared as its situation (each read function holds its own declaration,
    and its call says it again): its first page, the rest read by its states when it has more
    (:meth:`DeltaFolds._one_read`).

    :param reader: how L3 is read
    :ptype reader: _Reader
    :param table: the table
    :ptype table: FoldedTable
    :param why: why it is rebuilt: ``schema_change``, else a cold start (``cold_start``, ``reset``)
    :ptype why: str
    :return: its keyset pages
    :rtype: AsyncGenerator[pyarrow.Table, None]
    """
    if why == "schema_change":
        return whole_read(
            _schema_change_pages(reader, table),
            kind="schema_change",
            reason="a folded table was dropped or recreated by a migration: the writer reads that table alone once and publishes its "
            "full",
            ruling="Pace 2026-11-12: reset, schema change, rolling upgrade; Pace 2026-11-23: a schema change starts the table fresh, "
            "one read of it from L3 (docs/design-pod-delta-files.md decision 12)",
            proof="packages/core/tests/unit/collections/test_delta_fold.py::test_the_writer_reads_l3_whole_only_for_a_table_owed_a_rebuild",
            speed="packages/core/tests/integration/test_delta_fold_rebuild_streams_live.py::test_rebuild_streams_speed_at_real_size",
        )
    return whole_read(
        _cold_start_pages(reader, table),
        kind="cold_start",
        reason="no full on the delta-files volume holds the table (a lost volume, a new environment), or it was reset: the writer "
        "reads it once and publishes its full; copies wait for that, never reading L3 whole",
        ruling="Pace 2026-11-12: the one full load is a true no-data cold start; Pace 2026-11-23: with only L3 left the writer "
        "rebuilds the full, once (docs/design-pod-delta-files.md decisions 12 and 14); Pace 2026-11-25: several tables and states read at once",
        proof="packages/core/tests/unit/collections/test_delta_fold.py::test_the_writer_reads_l3_whole_only_for_a_table_owed_a_rebuild",
        speed="packages/core/tests/integration/test_delta_fold_rebuild_streams_live.py::test_rebuild_streams_speed_at_real_size",
    )


#: how many parts per stream a table read by its kept-rows record is cut into (at most; one state at least a part).
#: Why: cut into just ``streams`` parts, a big table's parts ended one by one and the last ran alone: in run 18
#: (2026-12-08) lsf_projections, 12.57M rows in 6 parts of ~8 states each, read alone for the last 254 s with streams
#: idle. A kept part reads each of its states' decisions by key whatever its size, so its parts stay a count; a split
#: table's plain parts are sized by rows instead (:data:`_PART_ROWS`)
_PARTS_PER_STREAM: Final = 8


@dataclass(frozen=True, slots=True)
class _ReadStep:
    """one read of a table's rebuild (:meth:`DeltaFolds._one_read`).

    :ivar kind: ``whole`` (read whole by one stream), ``probe`` (its first page), ``states`` (the states past its
        first page), ``rest`` (those of them not yet dealt to a part, a part cut off them at each pull,
        :func:`_carved`), ``part`` (the rows of a part of them); for a table read by its kept-rows record
        (:meth:`DeltaFolds._kept_states`), ``kept_states`` (its states and cover, cut into parts) and ``kept`` (the
        kept runs' rows of a part of them)
    :ivar after: the key the read starts past (``states``, the first ``part``)
    :ivar states: the part's states (``part``, ``kept``), or those left to deal (``rest``)
    :ivar ranged: the part's states read as one range (an ordered lead), not a set (``part``, ``rest``)
    :ivar parts: the most parts its states are cut into (``kept_states``)
    """

    kind: Literal["whole", "probe", "states", "rest", "part", "kept_states", "kept"]
    after: tuple[Any, ...] | None = None
    states: tuple[Any, ...] = ()
    ranged: bool = False
    parts: int = 1


@dataclass(frozen=True, slots=True)
class _TableRead:
    """a read of a table waiting for a stream, or in flight.

    :ivar table: the table
    :ivar step: the read
    """

    table: str
    step: _ReadStep


class _ReadDone(NamedTuple):
    """what a read hands back, whole: the file it wrote and its rows (None, 0 when it read none), the reads it
    leaves to follow, and, for a kept read, the decisions, states and key prefixes it read."""

    file: str | None
    rows: int
    follows: tuple[_ReadStep, ...]
    decisions: int = 0
    states: int = 0
    prefixes: int = 0


@dataclass(slots=True)
class _Tally:
    """a table's read so far, kept by :meth:`DeltaFolds._read_tables` alone (never reached by a read's task).

    :ivar first: when its first read began
    :ivar ended: when its last read so far ended
    :ivar stream_seconds: its reads' seconds added up
    :ivar rows: its rows read so far
    :ivar files: its reads' files so far
    :ivar dealt_rows: the rows of its parts read so far that began at a state's start (each but its first part)
    :ivar dealt_states: the states of those parts: with ``dealt_rows``, its rows a state (:func:`_carved`)
    :ivar decisions: its keep decisions read so far (a kept read)
    :ivar states: its states read by their kept rows so far (a kept read)
    :ivar prefixes: its kept runs' key prefixes read so far (a kept read)
    """

    first: float | None = None
    ended: float = 0.0
    stream_seconds: float = 0.0
    rows: int = 0
    files: tuple[str, ...] = ()
    dealt_rows: int = 0
    dealt_states: int = 0
    decisions: int = 0
    states: int = 0
    prefixes: int = 0


def _splits(table: FoldedTable, streams: int) -> bool:
    """whether a table's read is split by its states past its first page: more than one stream, and its state leads
    its key.

    :param table: the table
    :ptype table: FoldedTable
    :param streams: the reads at once
    :ptype streams: int
    :return: whether it is split
    :rtype: bool
    """
    return streams > 1 and table.scope is not None and table.key[0] == table.scope[0]


def _first_read(table: FoldedTable, streams: int, *, kept: bool = False) -> _ReadStep:
    """a table's first read: its states and cover when it is read by its kept-rows record (never whole, never a probe
    page: every row it reads is a kept run's), its first page when it is split past it, else the whole of it by one
    stream.

    :param table: the table
    :ptype table: FoldedTable
    :param streams: the reads at once
    :ptype streams: int
    :param kept: the table is read by its kept-rows record
    :ptype kept: bool
    :return: the read
    :rtype: _ReadStep
    """
    if kept:
        return _ReadStep("kept_states", parts=max(streams, 1) * _PARTS_PER_STREAM)
    if _splits(table, streams):
        return _ReadStep("probe")
    return _ReadStep("whole")


def _next_read(
    waiting: Sequence[_TableRead],
    running: Mapping[str, int],
    tables: int,
    rank: Mapping[str, int],
    served: Mapping[str, int],
) -> _TableRead | None:
    """the read a free stream takes next, or None when none may start now. A table holds one of ``tables`` only while
    a read of it is in flight.

    1. A table's first read, while a table may start: the small tables are read whole in it, so none waits behind a
       big table's parts (run 18: 6,853 rows queued ~367 s). One table is left for a further part when parts wait and
       no table in flight has one, so a stream is not left idle for want of a table.
    2. A further read of a table, the one with the fewest reads in flight first, then the fewest rows read so far: of a
       table not in flight only while a table may start. So the streams are spread over up to ``tables`` tables.

    While a read waits for a table and two or more tables in flight have parts waiting, the one of those with the most
    rows read so far takes no more: it ends the reads it has in flight and gives its table to the read waiting, and
    the streams it frees go to the others' parts. So big tables in flight never keep a small one out, and every big
    table is read beside the others, sharing the streams by rows, instead of the last in order (run 18:
    lsf_projections, the biggest) waiting for a table and then reading alone at the end.

    :param waiting: the reads waiting, first reads in the tables' order first (read-only here)
    :ptype waiting: Sequence[_TableRead]
    :param running: each table in flight's reads in flight (read-only here)
    :ptype running: Mapping[str, int]
    :param tables: the most tables at once
    :ptype tables: int
    :param rank: each table's place in the order its reads start in (read-only here)
    :ptype rank: Mapping[str, int]
    :param served: each table's rows read so far (read-only here)
    :ptype served: Mapping[str, int]
    :return: the read, or None
    :rtype: _TableRead | None
    """
    held = sum(1 for count in running.values() if count > 0)
    first = next((each for each in waiting if each.step.kind in ("whole", "probe", "kept_states")), None)
    further = [each for each in waiting if each.step.kind in ("states", "rest", "part", "kept")]
    in_flight = [each for each in further if running.get(each.table, 0) > 0]
    outside = [each for each in further if running.get(each.table, 0) == 0]
    starts = tables - 1 if further and not in_flight and tables > 1 else tables
    if first is not None and held < starts:
        return first
    going = {each.table for each in in_flight}
    if (first is not None or outside) and held >= tables and len(going) > 1:
        # the table that gives way: the most rows read so far, the last in order of those
        giving = max(going, key=lambda name: (served[name], rank[name]))
        in_flight = [each for each in in_flight if each.table != giving]
    open_to = [*in_flight, *outside] if held < tables else in_flight
    if not open_to:
        return None
    return min(open_to, key=lambda each: (running.get(each.table, 0), served[each.table], rank[each.table]))


def _carved(step: _ReadStep, rows: int, states: int, part_rows: int) -> tuple[_ReadStep, _ReadStep | None]:
    """a part cut off a split table's states left to deal (``rest``), and what is left of them (None: none). One state
    while none of its parts that began at a state's start has ended (its rows a state unknown: no row count is known
    before the read), then as many states as hold about ``part_rows`` rows at the rows a state those parts read, one
    at least, and never more than twice the states those parts read. In the states' order, so an ordered lead's part is one range.

    Why: a fixed count of parts cost a small table as many reads as a big one (:data:`_PART_ROWS`); one state at a time
    until its size is known keeps a big table's parts about a state, as run 18's fix made them
    (:data:`_PARTS_PER_STREAM`). The cap because the first part to end is the smallest in flight, so its rows a
    state run low: lsf_projections' 51 states average ~246k rows but differ by race and county, and one 2k-row state
    ending first sized the next part at 100 states, the whole tail on one stream (run 18's 254 s tail, worse; boundary
    review 2026-12-20). Doubling grows a table of small states' parts as its sizes are confirmed (a part a stream's
    share of the states left cost the speed model 1.95x against its 2.0x bar, a long run of tiny last parts). Pure over the state values handed in (a few dozen a table), never its
    rows.

    :param step: the states left (``rest``)
    :ptype step: _ReadStep
    :param rows: the rows of the table's parts read so far that began at a state's start
    :ptype rows: int
    :param states: the states of those parts
    :ptype states: int
    :param part_rows: about how many rows a part reads (:class:`RebuildConcurrency` ``.part_rows``)
    :ptype part_rows: int
    :return: the part (``part``), and the states left after it (``rest``), or None when it took them all
    :rtype: tuple[_ReadStep, _ReadStep | None]
    """
    if states == 0:
        count = 1
    else:
        wanted = len(step.states) if rows == 0 else part_rows * states // rows
        count = max(1, min(wanted, 2 * states))
    taken, left = step.states[:count], step.states[count:]
    return _ReadStep("part", states=taken, ranged=step.ranged), (replace(step, states=left) if left else None)


def _spread(values: Sequence[Any], streams: int, *, contiguous: bool) -> tuple[tuple[Any, ...], ...]:
    """``values`` split into at most ``streams`` parts, the first holding the first value: runs of them in order
    (``contiguous``, each read as a range), or dealt one to each part in turn, so the big states (their sizes unknown
    before the read) fall in different parts.

    :param values: the lead values, in the database's order
    :ptype values: Sequence[Any]
    :param streams: the most parts
    :ptype streams: int
    :param contiguous: runs in order, not dealt
    :ptype contiguous: bool
    :return: the parts, none empty
    :rtype: tuple[tuple[Any, ...], ...]
    """
    count = min(len(values), streams)
    if contiguous:
        return tuple(
            tuple(values[index * len(values) // count : (index + 1) * len(values) // count]) for index in range(count)
        )
    return tuple(tuple(values[index::count]) for index in range(count))


def _refuse_uncovered(table: str, states: Sequence[Any], cover: Any, version: int, record: KeepRecord) -> None:
    """refuse a table's kept read when a state it holds rows of is not covered at the rule's version: a cover row for
    it, or for ``*``, carrying ``version``. Judged before any row is read; never a whole read instead.

    :param table: the table
    :ptype table: str
    :param states: the states it holds rows of (:func:`~threetears.core.keyset.keyset_scope_values`: a value a state)
    :ptype states: Sequence[Any]
    :param cover: its cover rows (:func:`~threetears.core.collections.keep_record.read_cover`)
    :ptype cover: pyarrow.Table
    :param version: its keep rule's version
    :ptype version: int
    :param record: the record, for its fill command
    :ptype record: KeepRecord
    :raises KeptRecordMissingError: for the first state not covered: ``no cover``, or ``rule version N, rule is M``
    """
    current = cover.filter(pc.equal(cover.column("rule_version"), version)).column("state").combine_chunks()
    if pc.any(pc.equal(current, EVERY_STATE_COVER)).as_py():
        return
    held = pa.array(states).cast(pa.string())
    missing = held.filter(pc.invert(pc.is_in(held, value_set=current)))
    if len(missing) == 0:
        return
    state = str(missing[0].as_py())
    named = cover.filter(pc.is_in(cover.column("state"), value_set=pa.array([state, EVERY_STATE_COVER], pa.string())))
    if named.num_rows == 0:
        why = "no cover"
    else:
        # the state's own row first, else the fill's every-state row: the version the record was filled at
        own = named.filter(pc.equal(named.column("state"), state))
        why = f"rule version {(own if own.num_rows else named).column('rule_version')[0].as_py()}, rule is {version}"
    raise KeptRecordMissingError(table, state, why, record.fill_command.format(table=table, state=state))


def _refusals(error: BaseException) -> tuple[KeptRecordMissingError, ...]:
    """the kept-read refusals a rebuild's failure holds: itself, or those of the task group it came in.

    :param error: the failure
    :ptype error: BaseException
    :return: the refusals, none when it holds none
    :rtype: tuple[KeptRecordMissingError, ...]
    """
    if isinstance(error, KeptRecordMissingError):
        return (error,)
    if isinstance(error, BaseExceptionGroup):
        return tuple(refusal for each in error.exceptions for refusal in _refusals(each))
    return ()


def _prefix_reads(prefixes: Any) -> list[tuple[dict[str, Any], Any]]:
    """a state's kept runs' key prefixes (a rule's :meth:`~threetears.core.collections.delta_keep.DeltaKeepRule.
    kept_prefixes`: ``run_id`` first, then key columns that follow it, null for every value) as keyed reads: one a
    distinct set of the columns past the run, each pinning those of them not null, and the set of runs it holds.

    The runs stay an Arrow array, handed to the shared prefix read
    (:func:`~threetears.core.keyed.prefix_pages.read_prefix_pages_arrow`), which binds them as one parameter: about 150 a state at run 18's 45,231 kept
    decisions over six tables and 51 states, never a Python object a run. The pins are Python values, one a column a
    set past the run, and those sets are few (reports: a whole run, or the needle's 15-minute window).

    :param prefixes: the prefixes, ``run_id`` (int64) first
    :ptype prefixes: pyarrow.Table
    :return: each read's pinned columns and its runs
    :rtype: list[tuple[dict[str, Any], pyarrow.Array]]
    """
    run, past = prefixes.column_names[0], prefixes.column_names[1:]
    if not past:
        return [({}, pc.unique(prefixes.column(run).combine_chunks()))]
    # the sets by Arrow's hash kernels and NumPy over the codes, never Acero's group_by
    # (:mod:`threetears.core.arrow_keys`)
    grouped, places = distinct_rows(prefixes, past)
    runs = prefixes.column(run).combine_chunks()
    reads: list[tuple[dict[str, Any], Any]] = []
    for index in range(grouped.num_rows):
        pins = {column: grouped.column(column)[index] for column in past}
        held = pc.unique(runs.take(pa.array(np.flatnonzero(places == index))))
        reads.append(({column: value.as_py() for column, value in pins.items() if value.is_valid}, held))
    return reads


async def _kept_pages(reader: _Reader, table: FoldedTable, prefixed: Sequence[tuple[Any, Any]]) -> AsyncIterator[Any]:
    """the kept runs' rows of each state, a keyset page at a time.

    By key: the state the key's lead (the prefix), the kept runs a set of the key's ``run_id`` handed on as Arrow,
    and any key column a prefix pins past the run, each key's newest live version
    (:func:`~threetears.core.keyed.prefix_pages.read_prefix_pages_arrow`). Rows touched: the kept runs' rows of the
    state, about a third of what the state holds at run 18 (16.0M of 48.6M), never the state whole.

    :param reader: how L3 is read
    :ptype reader: _Reader
    :param table: the table, scoped
    :ptype table: FoldedTable
    :param prefixed: each state with its kept runs' key prefixes (``run_id`` first)
    :ptype prefixed: Sequence[tuple[Any, pyarrow.Table]]
    :return: the pages, as read
    :rtype: AsyncIterator[pyarrow.Table]
    :raises ValueError: when the table's state is not its key's lead (the kept read pins the state as the key's prefix)
    """
    assert table.scope is not None  # noqa: S101 -- a kept read is of a scoped table (DeltaFolds' check)
    if table.key[0] != table.scope[0]:
        raise ValueError(f"{table.name}: a kept read pins the state as its key's lead; the key is {table.key}")
    types = _table_types(table)
    kinds = dict(table.kinds)
    lead_cast = (sql_cast(kinds[table.key[0]]),)
    for state, prefixes in prefixed:
        run = prefixes.column_names[0]
        for pins, runs in _prefix_reads(prefixes):
            async for page in read_prefix_pages_arrow(
                reader.l3,
                table.name,
                key=table.key,
                prefix=KeyBatch(table.key[:1], [pa.array([state], types[table.key[0]])], lead_cast),
                types=types,
                page_size=reader.page_size,
                among=KeyBatch((run,), [runs], (sql_cast(kinds[run]),)),
                pins=pins,
            ):
                yield page


def _last_key(page: Any, key: Sequence[str]) -> tuple[Any, ...]:
    """the key of a page's last row, read off the table (one row).

    :param page: a non-empty page
    :ptype page: pyarrow.Table
    :param key: the key columns
    :ptype key: Sequence[str]
    :return: its key
    :rtype: tuple[Any, ...]
    """
    last = page.slice(page.num_rows - 1, 1).select(list(key)).to_pylist()[0]
    return tuple(last[column] for column in key)


def _state_part_pages(
    reader: _Reader, table: FoldedTable, states: Sequence[Any], after: Sequence[Any] | None, *, ranged: bool
) -> AsyncGenerator[Any, None]:
    """one part of a table's read for its rebuild: the rows of a part of its states (its key's lead), past ``after``;
    the table's first page was its declared whole read (:func:`_declared_pages`).

    :param reader: how L3 is read
    :ptype reader: _Reader
    :param table: the table, scoped, its key led by its state column
    :ptype table: FoldedTable
    :param states: the states, in the database's order
    :ptype states: Sequence[Any]
    :param after: the key the read starts past; the first row when None
    :ptype after: Sequence[Any] | None
    :param ranged: read the states as the range from the first to the last (an ordered lead), not as a set
    :ptype ranged: bool
    :return: the pages
    :rtype: AsyncGenerator[pyarrow.Table, None]
    """
    assert table.scope is not None  # noqa: S101 -- only a table led by its state is read by its states
    return keyset_scope_pages(
        reader.l3,
        table.name,
        table.key,
        types=_table_types(table),
        scope_column=table.scope[0],
        scope_values=states,
        scope_array=_lead_array(table),
        page_size=reader.page_size,
        after=after,
        ranged=ranged,
    )


def _cold_start_pages(
    reader: _Reader,
    table: FoldedTable,
) -> AsyncGenerator[Any, None]:
    """a table's whole read for its rebuild: no full on the volume holds it (a
    lost volume, a new environment, a table newly opted in), or an operator reset it.

    :param reader: how L3 is read
    :ptype reader: _Reader
    :param table: the table
    :ptype table: FoldedTable
    :return: its keyset pages
    :rtype: AsyncGenerator[pyarrow.Table, None]
    """
    types = _table_types(table)
    selected = ", ".join(quote_identifier(column) for column in types)
    return whole_read(
        keyset_arrow_pages(
            reader.l3,
            f"SELECT {selected} FROM {quote_identifier(table.name)}",  # noqa: S608 - trusted identifiers
            table.key,
            types=types,
            page_size=reader.page_size,
            lead_array=_lead_array(table),
            table=table.name,
        ),
        kind="cold_start",
        reason="no full on the delta-files volume holds the table (a lost volume, a new environment), or it was reset: the writer "
        "reads it once and publishes its full; copies wait for that, never reading L3 whole",
        ruling="Pace 2026-11-12: the one full load is a true no-data cold start; Pace 2026-11-23: with only L3 left the writer "
        "rebuilds the full, once (docs/design-pod-delta-files.md decisions 12 and 14); Pace 2026-11-25: several tables and states read at once",
        proof="packages/core/tests/unit/collections/test_delta_fold.py::test_the_writer_reads_l3_whole_only_for_a_table_owed_a_rebuild",
        speed="packages/core/tests/integration/test_delta_fold_rebuild_streams_live.py::test_rebuild_streams_speed_at_real_size",
    )


def _schema_change_pages(
    reader: _Reader,
    table: FoldedTable,
) -> AsyncGenerator[Any, None]:
    """a table's whole read for its rebuild: a migration dropped or recreated it.

    :param reader: how L3 is read
    :ptype reader: _Reader
    :param table: the table
    :ptype table: FoldedTable
    :return: its keyset pages
    :rtype: AsyncGenerator[pyarrow.Table, None]
    """
    types = _table_types(table)
    selected = ", ".join(quote_identifier(column) for column in types)
    return whole_read(
        keyset_arrow_pages(
            reader.l3,
            f"SELECT {selected} FROM {quote_identifier(table.name)}",  # noqa: S608 - trusted identifiers
            table.key,
            types=types,
            page_size=reader.page_size,
            lead_array=_lead_array(table),
            table=table.name,
        ),
        kind="schema_change",
        reason="a folded table was dropped or recreated by a migration: the writer reads that table alone once and publishes its "
        "full",
        ruling="Pace 2026-11-12: reset, schema change, rolling upgrade; Pace 2026-11-23: a schema change starts the table fresh, "
        "one read of it from L3 (docs/design-pod-delta-files.md decision 12)",
        proof="packages/core/tests/unit/collections/test_delta_fold.py::test_the_writer_reads_l3_whole_only_for_a_table_owed_a_rebuild",
        speed="packages/core/tests/integration/test_delta_fold_rebuild_streams_live.py::test_rebuild_streams_speed_at_real_size",
    )


class _RowsFile:
    """an Arrow IPC file a rebuild's rows are written to as they are read; blocking, each call on a thread.

    :param path: the file
    :ptype path: Path
    :param schema: the rows' schema
    :ptype schema: pyarrow.Schema
    :param instants: the ``timestamptz`` columns held as text, each written in one spelling
        (``arrow_keys.instants_respelled``): a full rebuilt from L3's rows (``...Z``) holds the spelling a delta file's
        rows do. None for a file whose rows a delta file is made from, which spells them as it is built
    :ptype instants: Collection[str]
    """

    def __init__(self, path: Path, schema: Any, instants: Collection[str] = ()) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.schema = schema
        self.instants = frozenset(instants)
        self.rows = 0
        self._sink = pa.OSFile(str(path), "wb")
        self._writer = pa_ipc.new_file(self._sink, schema)

    def write(self, page: Any) -> None:
        """append ``page``, cast to the schema, its instants in one spelling, and count its rows. In the thread the
        page is cast and written in: the page's rows' cost, Arrow's kernels alone.

        :param page: rows to append
        :ptype page: pyarrow.Table
        """
        self._writer.write_table(instants_respelled(page.cast(self.schema), self.instants))
        self.rows += page.num_rows

    def close(self) -> None:
        """finish the IPC file and close it, the file even when the writer fails."""
        try:
            self._writer.close()
        finally:
            self._sink.close()


def _closed_and_unlinked(sink: _RowsFile) -> None:
    """close a rows file and remove it; blocking.

    :param sink: the rows file
    :ptype sink: _RowsFile
    :return: nothing
    :rtype: None
    """
    try:
        sink.close()
    finally:
        sink.path.unlink(missing_ok=True)


def _unlink_all(root: Path, files: Sequence[str]) -> None:
    """remove each of ``files`` under ``root``, those already gone included; blocking.

    :param root: the root
    :ptype root: Path
    :param files: the files, relative to it
    :ptype files: Sequence[str]
    :return: nothing
    :rtype: None
    """
    for file in files:
        (root / file).unlink(missing_ok=True)


def _landed_nothing(record: EpochChange) -> bool:
    """whether a record naming its file unconfirmed says, beyond doubt, that nothing of its load landed: the hub's
    outcome beside the file read whole (:attr:`~threetears.core.collections.epoch_change.EpochChange.load_outcome`),
    none committed and no COMMIT in doubt. An outcome absent or not read whole is not: any row may have landed.

    :param record: the file's newest record
    :ptype record: EpochChange
    :return: whether nothing landed
    :rtype: bool
    """
    outcome = record.load_outcome
    return outcome is not None and outcome.nothing_landed


def _heard_landed_nothing_at(heard: Sequence[tuple[str, str]], file: str, held_at: str) -> str | None:
    """the newest epoch at which ``heard`` (:attr:`~threetears.core.collections.delta_files._OwnDeltaSaves.
    records_landed_nothing`) holds a record of ``file`` saying nothing of its load landed, past ``held_at`` and of the
    same incarnation; None when it holds none. An epoch that does not read, or of another incarnation, is not one: the
    file stays waiting.

    :param heard: each (file, epoch) heard
    :ptype heard: Sequence[tuple[str, str]]
    :param file: the file
    :ptype file: str
    :param held_at: the epoch of the record the file is held waiting at
    :ptype held_at: str
    :return: the newest such record's epoch, or None
    :rtype: str | None
    """
    held = split_generation_token(held_at)
    if held is None:
        return None
    newest: tuple[int, str] | None = None
    for name, epoch in heard:
        if name != file:
            continue
        said = split_generation_token(epoch)
        if said is not None and said[0] == held[0] and said[1] > held[1] and (newest is None or said[1] > newest[0]):
            newest = (said[1], epoch)
    return None if newest is None else newest[1]


def _not_confirmed(root: Path, table: str, files: Sequence[str]) -> list[str]:
    """each of ``files`` (failed load requests' files, named unconfirmed) that does not read as confirmed from L3:
    missing, unreadable, or still the request's own; blocking. Each is opened by its name, never listed.

    :param root: the delta files' root
    :ptype root: Path
    :param table: the table whose files they are
    :ptype table: str
    :param files: the files, relative to it
    :ptype files: Sequence[str]
    :return: those not confirmed
    :rtype: list[str]
    """
    waiting: list[str] = []
    for file in files:
        try:
            confirmed = read_delta_file_keys(root / file, table=table).confirmed
        except FileNotFoundError, DeltaFileUnreadableError:
            confirmed = False  # NOSILENT: left out, said by the caller; the copies' ask recovers it (decision 28)
        if not confirmed:
            waiting.append(file)
    return waiting


def _current_and_previous(root: Path) -> tuple[FullManifest | None, FullManifest | None]:
    """the current full's manifest and the one it replaced, each a reader may hold; blocking.

    :param root: the delta files' root
    :ptype root: Path
    :return: both; either None when not on the volume
    :rtype: tuple[FullManifest | None, FullManifest | None]
    """
    current = current_full_manifest(root)
    if current is None or current.previous is None:
        return current, None
    path = root / ".fulls" / "manifests" / current.previous
    return current, FullManifest.decode(path.read_bytes()) if path.is_file() else None


def _cleared(directory: Path, *, keep: frozenset[str] = frozenset()) -> None:
    """remove every file under each table's directory of ``directory`` but those ``keep`` names; blocking.

    :param directory: the rebuilds' directory (:data:`_REBUILD_DIR` under the root)
    :ptype directory: Path
    :param keep: files kept, as :data:`_REBUILD_DIR` ``/<table>/<file>`` (a kept read's, :class:`_KeptRead`)
    :ptype keep: frozenset[str]
    :return: nothing
    :rtype: None
    """
    if not directory.is_dir():
        return
    for table in directory.iterdir():
        if table.is_dir():
            for path in table.iterdir():
                if f"{_REBUILD_DIR}/{table.name}/{path.name}" not in keep:
                    path.unlink(missing_ok=True)


def _rebuilds_cleared(root: Path, *, term: int, holding: int | None, keep: frozenset[str], own: frozenset[str]) -> None:
    """clear the rebuilds' directory (:data:`_REBUILD_DIR`) but ``keep`` while the volume says this writer holds it;
    else remove only ``own`` but ``keep``. Blocking.

    Why: a writer that lost its lease may still run a rebuild try (its round runs on after the next holder began), and
    a clear of the whole directory then deleted the next holder's live files there (its staged reads, a recovery's work
    files): the holder met them gone and failed its round. Held means no later writer's full is current
    (:func:`_fenced_by`, by term, or by holding at this term) and no later holding claimed the volume
    (:func:`claimed_holding`, one small file by name; a later holding claims before its first round, so before any
    file of it is written here). The one window is a claim landing between that read and the clear, as at a publish.
    A dead or fenced writer's leftovers are still cleared, by the holder's next try.

    :param root: the delta files' root
    :ptype root: Path
    :param term: the writer's term
    :ptype term: int
    :param holding: its holding of the write lease; None fences by term alone
    :ptype holding: int | None
    :param keep: files kept, as :data:`_REBUILD_DIR` ``/<table>/<file>`` (a kept read's, :class:`_KeptRead`)
    :ptype keep: frozenset[str]
    :param own: the files this writer knows it wrote there, under the root
    :ptype own: frozenset[str]
    :return: nothing
    :rtype: None
    :raises OSError: when the volume fails the claim's read
    """
    claimed = claimed_holding(root) if holding is not None else None
    outheld = claimed is not None and holding is not None and claimed > (term, holding)
    if outheld or _fenced_by(root, term, holding) is not None:
        _unlink_all(root, sorted(own - keep))
    else:
        _cleared(root / _REBUILD_DIR, keep=keep)


def rebuild_round(
    root: str,
    term: int,
    tables: tuple[tuple[Any, ...], ...],
    staged: tuple[tuple[str, tuple[str, ...], str, int], ...],
    below: int | None,
    opens: tuple[tuple[str, tuple[str, ...]], ...],
    told: tuple[tuple[str, tuple[str, ...]], ...],
    kept: tuple[str, ...],
    retention: DeltaRetention,
    pinned: tuple[str, ...] | None = (),
    holding: int | None = None,
    gated: tuple[str, ...] = (),
) -> tuple[Any, ...]:
    """a rebuild, in a worker process: each table's rows read from L3 split into its parts by state, the keep rule
    applied, the parts written and the manifest published at the writer's term; then the fulls' old files dropped, and
    the tables' old delta files too when ``retention`` is ``"delete"``.

    Plain data in and out (:mod:`~threetears.core.process_workers`): names, versions and counts, never rows.

    :param root: the delta files' root
    :ptype root: str
    :param term: the writer's term
    :ptype term: int
    :param tables: each rebuilt table, :meth:`FoldedTable.plain`
    :ptype tables: tuple
    :param staged: each table's ``(table, files of its rows, generation, rows)``: a file a stream of its read, the
        generation read before its rows
    :ptype staged: tuple
    :param below: the version below which each rebuilt table's full claims every delta file folded but its open ones
        (:meth:`DeltaFolds._folded_below`, decision 53); None claims nothing
    :ptype below: int | None
    :param opens: each rebuilt table's open files: told after its generation was read, waiting for the writer to
        confirm them, or saved for a commit not yet ended (:meth:`DeltaFolds._open_files`)
    :ptype opens: tuple
    :param told: each rebuilt table's files told before its generation was read: their commits landed, so the rows read
        hold them, whatever their name
    :ptype told: tuple
    :param kept: delta files never dropped (:meth:`DeltaFolds._kept_files`)
    :ptype kept: tuple[str, ...]
    :param retention: ``"keep"``: no delta file is dropped, the tables' directories never listed (decision 51);
        ``"delete"``: each of the tables' delta files the rebuilt full covers by its name (below ``below``, not open:
        decision 53), or told before its generation was read, that nothing in use names. Any other file of the older,
        unversioned name is never dropped here: no name says its commit ended, and no clock is compared (the volume's
        is not the writer's)
    :ptype retention: DeltaRetention
    :param pinned: the full manifests live copies read now (``CopyPositions.pinned_fulls``), read by the owner before
        this round: every file one names is kept; None (the beats could not be read) deletes no file of the fulls
    :ptype pinned: tuple[str, ...] | None
    :param holding: the writer's holding of the write lease (decision 61): its publish and clean-up are refused once a
        later holding claimed the volume; None fences by term alone, as before
    :ptype holding: int | None
    :param gated: the tables whose rows were read under the count cut and hold no uncommitted write's rows
        (:meth:`DeltaFolds._cut_vouched`): published ``commit_gated``; every other table is not
    :ptype gated: tuple[str, ...]
    :return: ``(outcome, manifest, rebuilt, deleted, full_bytes, covered, volume_errors, missing)``: ``"rebuilt"`` or
        ``"stale"``, the manifest published (or the current one), each table as ``(table, generation, rows)``, the
        fulls' files deleted, each rebuilt table's ``(table, bytes of its parts)`` (none when stale), deleting, the old
        delta files it covers, for the owner to delete once every copy is past them (decision 54), how many of the
        lookups after the publish (those files, the parts' sizes) the volume failed: each answered empty, the rebuild
        still ``"rebuilt"``; and the file a read found gone when that fenced it (:func:`_fenced_on_missing`), else ``""``
    :rtype: tuple
    """
    base = Path(root)
    config = {plain[0]: Folding.of(plain) for plain in tables}
    rebuilt = tuple((name, token, rows) for name, _, token, rows in staged)
    open_of = dict(opens)
    told_of = {name: frozenset(files) for name, files in told}
    written: list[str] = []
    try:
        current = current_full_manifest(base)
        if current is not None and current.term > term:
            return ("stale", current.name, rebuilt, 0, (), (), 0, "")
        # each rebuilt table's list begun before its full is published (delta_list, "Begun before the first full"): a
        # rebuild is what puts a table into a full first (a new volume, a table opted in, a table with no generation at
        # the start), so its manifest never names a table a reader would be told no writer lists. Before any part is
        # written: a failure here leaves nothing to remove
        begin_delta_list_job(root, tuple(config))
        tables_now = dict(current.tables) if current is not None else {}
        for name, files, token, _ in staged:
            # its streams' files as one table, mapped, never copied
            rows = pa.concat_tables([_read_rows_file(base / file) for file in files])
            parts = _parts_of_rows(base, config[name], rows, token)
            written.extend(file for part in parts for file in part.own_files())
            tables_now[name] = FullTable(version=token, parts=parts, commit_gated=name in gated).covered_as(
                folded_below=below, open_files=open_of.get(name, ())
            )
        try:
            published = publish_full_manifest(base, term=term, tables=tables_now, holding=holding)
        except StaleTermError:
            # a later writer published since this one looked: its parts are this writer's alone, named by none
            _unlink_all(base, written)
            stale = current_full_manifest(base)
            return ("stale", stale.name if stale is not None else "", rebuilt, 0, (), (), 0, "")
    except FileNotFoundError as error:
        # a rows file gone: the next holder's rebuild clears every file under .fulls/rebuild (_rebuilds_cleared) at
        # its start, a let-go writer's staged rows among them. Under a later writer's full that is the fenced round
        # (_fenced_on_missing), answered as the publish's fence answers it; else raised as before. Either way its parts
        # are this writer's alone, named by none
        _unlink_all(base, written)
        fenced = _fenced_on_missing(base, term, holding, error)
        if fenced is None:
            raise
        return ("stale", fenced[0], rebuilt, 0, (), (), 0, fenced[1])
    except BaseException:
        _unlink_all(base, written)
        raise
    finally:
        _unlink_all(base, [file for _, files, _, _ in staged for file in files])
    # after the publish, the new full current: a volume error from here on is logged and counted, never raised. Why:
    # a raise read as a failed rebuild, so the tables it rebuilt were read whole from L3 again (as
    # ``deletable_full_files``, which lists after its own publish)
    try:
        old = _old_delta_files(base, published, config if retention == "delete" else (), told_of, kept)
    except OSError as error:
        # NOSILENT: logged here, counted by the owner; no old delta file is handed back this round (when in doubt,
        # keep): they stay on the volume, and a later rebuild of the table lists them again
        log.warning(
            "the old delta files a rebuilt full covers could not be listed: the volume failed a lookup, so none is "
            "handed back to delete this round",
            extra={"extra_data": {"root": root, "manifest": published.name, "error": repr(error)}},
        )
        old, volume_errors = [], 1
    else:
        volume_errors = 0
    try:
        sizes = _full_bytes(base, published, config)
    except OSError as error:
        # NOSILENT: logged here, counted by the owner; the tables' size gauges keep their last value until a round
        # sizes them again
        log.warning(
            "the rebuilt full's parts could not be sized: the volume failed a lookup",
            extra={"extra_data": {"root": root, "manifest": published.name, "error": repr(error)}},
        )
        sizes, volume_errors = (), volume_errors + 1
    deleted = 0
    # the fulls' own files only: the old delta files are handed back, deleted by the owner once every copy is past them
    # (decision 54)
    for file in deletable_full_files(base, pinned=pinned, term=term, holding=holding):
        try:
            (base / file).unlink(missing_ok=True)
        except OSError as error:  # NOSILENT: logged; the file is listed again by the next round
            log.warning(
                "a file the rebuilt full no longer names could not be deleted",
                extra={"extra_data": {"file": file, "error": repr(error)}},
            )
            continue
        deleted += 1
    return ("rebuilt", published.name, rebuilt, deleted, sizes, tuple(sorted(old)), volume_errors, "")


def _old_delta_files(
    base: Path,
    published: FullManifest,
    tables: Collection[str],
    told_of: Mapping[str, frozenset[str]],
    kept: Collection[str],
) -> list[str]:
    """the old delta files of ``tables`` a rebuild's published full covers (by its name, decision 53, or told before
    its read) that neither it, its previous full nor ``kept`` names; blocking.

    :param base: the delta files' root
    :ptype base: Path
    :param published: the manifest the rebuild published
    :ptype published: FullManifest
    :param tables: the rebuilt tables whose directories are listed; none when the fold keeps its files (decision 51)
    :ptype tables: Collection[str]
    :param told_of: each table's files told before its generation was read
    :ptype told_of: Mapping[str, frozenset[str]]
    :param kept: delta files never dropped
    :ptype kept: Collection[str]
    :return: the files, relative to the root
    :rtype: list[str]
    :raises OSError: when the volume fails a lookup with anything but "not there"
    """
    named = published.files() | set(kept)
    # the previous full's manifest looked up by the volume's answer alone (volume_lookup): a volume error read as gone
    # left its files out of ``named``, so the old delta files it still names were handed back to be deleted
    if published.previous is not None and file_on_volume(base / ".fulls" / "manifests" / published.previous):
        named |= FullManifest.decode((base / ".fulls" / "manifests" / published.previous).read_bytes()).files()
    old: list[str] = []
    for name in tables:
        directory = base / name
        if not directory.is_dir():
            continue
        entry = published.tables[name]
        for path in directory.iterdir():
            file = f"{name}/{path.name}"
            # covered by its name (decision 53) or told before the read, never by its time on the volume
            if path.is_file() and file not in named and (entry.covers(file) or file in told_of.get(name, ())):
                old.append(file)
    return old


def _is_owed_name(file: str) -> bool:
    """whether ``file`` (under the root) carries an owed file's name (:func:`~threetears.core.collections.epoch_change.
    owed_delta_file_name`: write id ``owed-`` and a uuid7's hex), which holds no write version.

    :param file: the file, under the root
    :ptype file: str
    :return: whether it is an owed file's name
    :rtype: bool
    """
    return PurePosixPath(file).name.startswith("owed-") and delta_file_version(file) is None


def _owed_files_of(root: Path, tables: Sequence[str]) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """each of ``tables`` with its owed files (``<table>/owed-<uuid7 hex>.arrow``) on the volume; blocking.

    Read: one listing by name of each table's own directory, matching ``owed-*.arrow``; no file opened. A name starting
    with a dot (a file being written) never matches.

    :param root: the delta files' root
    :ptype root: Path
    :param tables: the tables
    :ptype tables: Sequence[str]
    :return: each table with its owed files, under the root (none for a table with none or no directory)
    :rtype: tuple[tuple[str, tuple[str, ...]], ...]
    :raises OSError: when the volume fails a lookup with anything but "not there"
    """
    found: list[tuple[str, tuple[str, ...]]] = []
    for table in tables:
        directory = root / table
        # by the volume's answer alone (volume_lookup): a volume error is raised, never read as no file
        if not directory_on_volume(directory):
            found.append((table, ()))
            continue
        files = (f"{table}/{path.name}" for path in directory.glob("owed-*.arrow"))
        found.append((table, tuple(sorted(file for file in files if _is_owed_name(file)))))
    return tuple(found)


def _leftover_delta_files(root: Path, table: str, told: Collection[str]) -> tuple[list[str], int]:
    """every delta file of ``table`` on the volume the current full does not cover (decision 53: its name's version at
    or above the full's claim, or listed open; or of the older, unversioned name, read as before for one release) and
    no full in use names; blocking. The one listing of a table's delta files a writer makes: only a recovery (decision
    28), when no epoch log names the files (the quiet pass lists only a table's owed files, :func:`_owed_files_of`).
    Only names are listed: a covered file is never opened, so the kept history (decision 51)
    costs no read, and a damaged old file never fails the recovery.

    :param root: the delta files' root
    :ptype root: Path
    :param table: the table
    :ptype table: str
    :param told: the table's files the fold holds unfolded (told, or re-learned): read whatever the full claims, as
        they are not folded into it
    :ptype told: Collection[str]
    :return: each file to read, under the root, and how many the full covers (never read)
    :rtype: tuple[list[str], int]
    """
    directory = root / table
    # by the volume's answer alone (volume_lookup): a volume error read as no directory recovered from no file at all
    if not directory_on_volume(directory):
        return [], 0
    current = current_full_manifest(root)
    named = current.files() if current is not None else set()
    if current is not None and current.previous is not None:
        previous = root / ".fulls" / "manifests" / current.previous
        if file_on_volume(previous):
            named |= FullManifest.decode(previous.read_bytes()).files()
    entry = current.tables.get(table) if current is not None else None
    found: list[str] = []
    covered = 0
    for path in sorted(directory.iterdir()):
        file = f"{table}/{path.name}"
        # a name starting with a dot is a file being written (``.partial``), never a delta a commit named. Looked up by
        # the volume's answer alone (volume_lookup): a volume error read as no file left its rows out of the recovery
        if path.suffix != ".arrow" or path.name.startswith(".") or file in named or not file_on_volume(path):
            continue
        if entry is not None and entry.covers(file) and file not in told:
            covered += 1
            continue
        found.append(file)
    return found, covered


#: the recovery's reach file's own columns beside the key's (:func:`recovery_reach_job`): each key's one text, its
#: state as a file carried it, whether a cleared prefix holds it, and whether the notes named it
_TEXT: Final = "_3tears_text"
_STATE: Final = "_3tears_state"
_UNDER: Final = "_3tears_under"
_NOTED: Final = "_3tears_noted"
#: the newest place, in the files' order (:func:`_files_order`), a file or a lost file's notes wrote the key; and whether
#: a copy-only clear of a file at or after that place drops it (:func:`recovery_reach_job`)
_RANK: Final = "_3tears_rank"
_DROPPED: Final = "_3tears_dropped"
#: the reach file's metadata: the prefixes the leftover files cleared that the recovery reads, and the prefixes they
#: dropped from the copy only, each with the newest place in the files' order a file named it
_READ_METADATA: Final = b"threetears.recovery.read_prefixes"
_DROPS_METADATA: Final = b"threetears.recovery.copy_only_prefixes"
#: a noted key whose lost file is not named: written after every leftover file, so no copy-only clear drops it
_LATEST: Final = np.iinfo(np.int64).max


def _typed_texts(column: Any, kind: str, arrow_type: Any) -> Any:
    """a key column given as text (a note's) as its column binds (:func:`~threetears.core.collections.copy_follower.
    typed_text`), each distinct text converted once, then taken a row at a time in Arrow. A column the rail answers as
    text (a ``timestamptz`` that is no ``date_`` column, a ``NUMERIC``, a UUID) stays text: an instant's in its one
    canonical text (:func:`~threetears.core.collections.delta_files._text_column` with ``instant``), anything else as
    given (``key_text``'s spelling already).

    :param column: the texts
    :ptype column: pyarrow.Array | pyarrow.ChunkedArray
    :param kind: the column's type tag
    :ptype kind: str
    :param arrow_type: the column's Arrow type
    :ptype arrow_type: pyarrow.DataType
    :return: the values
    :rtype: pyarrow.Array
    """
    if pa.types.is_string(arrow_type):
        # Why: typed_text made a datetime of a timestamptz key's text (a Decimal of a NUMERIC's) and Arrow refused it
        # as a text column (ArrowTypeError: Expected bytes, got a 'datetime.datetime'), so a recovery of a table keyed
        # by a timestamp (result_snapshots_by_id) failed every round (2026-11-24 replay)
        return _text_column(column, instant=kind == DATETIMETZ_TYPE)
    encoded = pc.dictionary_encode(column.combine_chunks() if isinstance(column, pa.ChunkedArray) else column)
    values = pa.array([typed_text(kind, text) for text in encoded.dictionary.to_pylist()], arrow_type)
    return values.take(encoded.indices)


def _under_prefixes(
    texts: Mapping[str, Any], count: int, prefixes: Sequence[Mapping[str, str]], instants: Collection[str]
) -> Any:
    """which rows lie under one of ``prefixes`` (:func:`~threetears.core.collections.delta_files.under_prefix`,
    compared as text), in Arrow.

    :param texts: each key column's values as text
    :ptype texts: Mapping[str, pyarrow.Array]
    :param count: the rows
    :ptype count: int
    :param prefixes: the prefixes, as a delta file names them
    :ptype prefixes: Sequence[Mapping[str, str]]
    :param instants: the key columns of a ``timestamptz`` column, ``texts`` holding each in its canonical text
    :ptype instants: Collection[str]
    :return: one flag a row
    :rtype: pyarrow.Array
    """
    return pa.array(_under_texts(texts, count, prefixes, instants))


def _files_order(names: Collection[str]) -> dict[str, int]:
    """each delta file's place in the order its writes began: by the write version its name carries (decision 53: taken
    under the write lease, so two writes of one table are ordered by it), then by name; a file of the older form (no
    version) first. The only order a recovery has: the lost log held the commits' order, and a leftover file is named
    by no record.

    :param names: the files, under the root
    :ptype names: Collection[str]
    :return: file -> its place, from 0
    :rtype: dict[str, int]
    """
    ordered = sorted(set(names), key=lambda name: (delta_file_version(name) or -1, name))
    return {name: place for place, name in enumerate(ordered)}


def _under_ranks(
    texts: Mapping[str, Any], count: int, ranked: Sequence[tuple[Mapping[str, str], int]], instants: Collection[str]
) -> Any:
    """for each of ``count`` keys (each key column's texts), the newest place among ``ranked`` (each a prefix and the
    place of the newest file naming it) of a prefix it lies under; -1 for none. One pass a prefix: a recovery's few.

    :param texts: each key column's values as text
    :ptype texts: Mapping[str, pyarrow.Array]
    :param count: the keys
    :ptype count: int
    :param ranked: each prefix, as a delta file names it, with its place
    :ptype ranked: Sequence[tuple[Mapping[str, str], int]]
    :param instants: the key columns of a ``timestamptz`` column
    :ptype instants: Collection[str]
    :return: one place a key
    :rtype: numpy.ndarray
    """
    newest = np.full(count, -1, dtype=np.int64)
    for prefix, place in ranked:
        under = _under_texts(texts, count, [prefix], instants)
        newest = np.where(under, np.maximum(newest, place), newest)
    return newest


def _ranked_prefixes(metadata: Mapping[bytes, bytes], name: bytes) -> list[tuple[dict[str, str], int]]:
    """the ranked prefixes the reach file's metadata holds under ``name`` (:data:`_READ_METADATA`,
    :data:`_DROPS_METADATA`), function-local: a recovery's few.

    :param metadata: the reach file's schema metadata
    :ptype metadata: Mapping[bytes, bytes]
    :param name: the key
    :ptype name: bytes
    :return: each prefix and its place
    :rtype: list[tuple[dict[str, str], int]]
    """
    return [(dict(prefix), int(place)) for prefix, place in json.loads(metadata.get(name, b"[]"))]


def _first_each(rows: Any, scope: str | None) -> Any:
    """each key of ``rows`` once, in the order first held, by its text (:data:`_TEXT`): its first row's values, the
    last state a row of it carried (``scope``), as the leftover files' reach was read in file order, and the newest
    place a row of it was written (:data:`_RANK`, when ``rows`` holds it).

    :param rows: rows holding :data:`_TEXT` and the key columns, and ``scope`` when given
    :ptype rows: pyarrow.Table
    :param scope: the state column a file's markers carry; None for none
    :ptype scope: str | None
    :return: the keys, each once
    :rtype: pyarrow.Table
    """
    if not rows.num_rows:
        return rows
    # by Arrow's hash kernels and NumPy over the codes, never Acero's group_by (:mod:`threetears.core.arrow_keys`)
    (codes,) = key_codes([rows], [_TEXT])
    _, at, each = np.unique(codes, return_index=True, return_inverse=True)
    order = np.argsort(at, kind="stable")
    first = rows.take(pa.array(at[order]))
    if _RANK in rows.column_names:
        newest = np.full(len(at), np.iinfo(np.int64).min, dtype=np.int64)
        np.maximum.at(newest, each, rows.column(_RANK).to_numpy())
        first = first.set_column(first.schema.get_field_index(_RANK), _RANK, pa.array(newest[order], pa.int64()))
    if scope is not None:
        # each key's last row carrying a state (a row of none carries no state; a key of none, none)
        carried = np.flatnonzero(rows.column(scope).is_valid().to_numpy(zero_copy_only=False))
        last = np.full(len(at), -1, dtype=np.int64)
        np.maximum.at(last, each[carried], carried)
        picked = last[order]
        states = pc.take(rows.column(scope), pa.array(picked, pa.int64(), mask=picked < 0))
        first = first.set_column(first.schema.get_field_index(scope), scope, states)
    return first


def recovery_reach_job(
    root: str,
    plain: tuple[Any, ...],
    kinds: tuple[tuple[str, str], ...],
    delta_scope: str | None,
    files: tuple[str, ...],
    noted_files: tuple[str, ...],
    reach_file: str,
    keys_file: str,
    page: int,
    noted_from: tuple[str, ...] = (),
    resets_past: tuple[str, ...] = (),
) -> tuple[tuple[tuple[tuple[str, str], ...], ...], int]:
    """what a recovery reaches (decision 28), in a worker process, as Arrow end to end: the keys and prefixes the
    leftover ``files`` name (their key columns, and the state a table keyed without it carries, read alone; each
    file's checksum verified first) and the keys the lost files' notes name, each key once by its text, written to
    ``reach_file`` (``page`` keys a batch): its key columns as typed, :data:`_TEXT`, :data:`_STATE`, :data:`_UNDER`
    (a cleared prefix that is read holds it: its rows come with the prefix's read), :data:`_NOTED`, :data:`_RANK` and
    :data:`_DROPPED`. The keys read from L3 by key (neither under a prefix read nor dropped) go to ``keys_file`` too,
    their key columns alone, ``page`` keys a batch: the loop reads them a batch at a time (:func:`_reach_pages`) and
    picks nothing out of them itself.

    **A prefix a file drops from the copy only** (its ``threetears.delta.copy_only_prefixes``, applied after the file's
    rows) is never read from L3: L3 keeps every row under it, so a read would put back into the fold's part the rows the
    commit let go, as ``DeltaRecreator`` rebuilding a lost file never reads under one (the owner's ruling of
    2026-12-03). The files are taken in the order their writes began (:func:`_files_order`); a key under a drop is
    dropped (:data:`_DROPPED`: neither read by key nor a delete marker) unless a file after the drop's wrote it or
    cleared a prefix over it that is read; the drop's own file's rows under it are dropped, as the clear applies after
    them. A cleared prefix a drop at or after its file holds whole is not read (the same prefix, or a longer one under
    it). The drops and the prefixes read go to the reach file's metadata (:data:`_DROPS_METADATA`,
    :data:`_READ_METADATA`), each with its place, for :func:`recovery_delta_job`. Nothing more is read for them: the
    files' own metadata, already read.

    :param root: the delta files' root
    :ptype root: str
    :param plain: the table, :meth:`FoldedTable.plain`
    :ptype plain: tuple
    :param kinds: its columns' type tags, :attr:`FoldedTable.kinds`
    :ptype kinds: tuple
    :param delta_scope: the state column its markers carry; None when its key names it
    :ptype delta_scope: str | None
    :param files: its leftover delta files, under the root
    :ptype files: tuple[str, ...]
    :param noted_files: the noted keys' files, under the root: a text column a key column
    :ptype noted_files: tuple[str, ...]
    :param reach_file: where the reach is written, under the root
    :ptype reach_file: str
    :param keys_file: where the keys read by key are written, under the root: the key columns alone
    :ptype keys_file: str
    :param page: keys a batch of the reach and keys files: one keyed read's worth
    :ptype page: int
    :param noted_from: beside ``noted_files``, the lost file each one's keys are of, placed among ``files`` by its
        name; empty: every noted key written after every leftover file
    :ptype noted_from: tuple[str, ...]
    :param resets_past: among ``files``, the owed ``cleared`` files (no version in their name) the log's complete walk
        past the full names as resets (:meth:`DeltaFolds._owed_resets_past`): each one's clear is placed before every
        file, so every key a file names is read by key; empty: every reset's clear in an unversioned file is refused
    :ptype resets_past: tuple[str, ...]
    :return: the prefixes the recovery delta clears (each its ``(column, text)`` pairs): a reset's clear first, the
        empty prefix, never read; then those read, in order first named; and how many keys are read by key
    :rtype: tuple
    :raises ValueError: when a file is not of the delta files' format, or holds a reset's clear under the older,
        unversioned name that ``resets_past`` does not name
    """
    base = Path(root)
    table = Folding.of(plain)
    types = _kinds_types(kinds)
    kind_of = dict(kinds)
    read = [*table.key, *((delta_scope,) if delta_scope is not None else ())]
    schema = pa.schema([(column, types[column]) for column in read])
    order = _files_order([*files, *noted_from])
    # function-local, a recovery's few: each prefix once, in the order first named, with the newest place naming it
    cleared: dict[str, tuple[dict[str, str], int]] = {}
    drops: dict[str, tuple[dict[str, str], int]] = {}
    held: list[Any] = []
    for file in files:
        # its checksum verified before a key is read: a damaged file raises, never names other keys
        rows = _reach_columns(base / file, read, delta_scope, types)
        rows.validate(full=True)
        metadata = rows.schema.metadata or {}
        if metadata.get(_FORMAT_METADATA) != _DELTA_FORMAT:
            raise ValueError(f"{file}: a delta file of format {metadata.get(_FORMAT_METADATA)!r}")
        named = json.loads(metadata[_PREFIXES_METADATA])
        copy_only = set(_copy_only_positions(metadata, len(named)))
        place = order[file]
        for at, prefix in enumerate(named):
            into = drops if at in copy_only else cleared
            # a reset's owed clear the log's walk past the full names (owed-<uuid7 hex>, no version: cobalt dev
            # 2026-12-12, seven lsf tables refused every try, 390 ERROR lines in 15 minutes) is placed before every
            # file: the walk says the reset came after every record the full holds, so no covered file follows it, and
            # every key a leftover file names is read by key (a key the reset removed reads as no row: gone)
            first = not prefix and into is cleared and file in resets_past
            if not prefix and into is cleared and delta_file_version(file) is None and not first:
                # a reset's clear in a file of the older, unversioned name no walk placed: nothing says which files
                # came after it, and a covered file after it would be cleared with no read to put its rows back (the
                # whole-clear WHY below). Refused loudly, as before, never a full emptied. An owed file a complete walk
                # of the full's incarnation places at or below the floor never comes here: the caller leaves it out
                # (DeltaFolds._owed_resets_past, "WHY held")
                raise ValueError(f"{file}: a reset's clear in a delta file of the older, unversioned name")
            here = -1 if first else place
            said = json.dumps(prefix, sort_keys=True)
            into[said] = (dict(prefix), max(here, into[said][1]) if said in into else here)
        held.append(
            rows.select(read)
            .replace_schema_metadata(None)
            .cast(schema)
            .append_column(_RANK, pa.array(np.full(rows.num_rows, place, dtype=np.int64)))
        )
    from_files = pa.concat_tables(held) if held else schema.append(pa.field(_RANK, pa.int64())).empty_table()
    # every key text in its one canonical spelling (key_text, an instant's with ``instant``): a file's ``...Z`` and a
    # note's ``...+00:00`` of one instant are one key, as the writer's records and the copy name it
    instants = table.instants
    file_texts = _key_texts(
        [_text_column(from_files.column(column), instant=column in instants) for column in table.key]
    )
    reach = _first_each(from_files.append_column(_TEXT, file_texts), delta_scope)
    if delta_scope is not None:
        reach = reach.rename_columns([_STATE if name == delta_scope else name for name in reach.column_names])
    else:
        reach = reach.append_column(_STATE, pa.nulls(reach.num_rows, pa.string()))
    noted_parts = [_read_rows_file(base / file) for file in noted_files]
    noted_texts = pa.concat_tables(noted_parts) if noted_parts else None
    if noted_texts is not None and noted_texts.num_rows:
        # each noted key written where its lost file's write began; a lost file not named, after every leftover file
        places = np.concatenate(
            [
                np.full(part.num_rows, order[noted_from[index]] if index < len(noted_from) else _LATEST, np.int64)
                for index, part in enumerate(noted_parts)
            ]
        )
        typed = pa.table(
            {column: _typed_texts(noted_texts.column(column), kind_of[column], types[column]) for column in table.key}
        )
        texts = _key_texts([_text_column(typed.column(column), instant=column in instants) for column in table.key])
        noted = _first_each(typed.append_column(_TEXT, texts).append_column(_RANK, pa.array(places)), None)
        named = pc.is_in(reach.column(_TEXT), value_set=noted.column(_TEXT))
        reach = reach.append_column(_NOTED, pc.fill_null(named, False))
        if reach.num_rows:
            # a key both a file and the notes name: the newer of the two places
            at = pc.index_in(reach.column(_TEXT), value_set=noted.column(_TEXT))
            noted_place = pc.fill_null(pc.take(noted.column(_RANK), at), -1)
            newer = pc.max_element_wise(reach.column(_RANK), noted_place)
            reach = reach.set_column(reach.schema.get_field_index(_RANK), _RANK, newer)
        extra = noted.filter(pc.invert(pc.is_in(noted.column(_TEXT), value_set=reach.column(_TEXT))))
        extra = extra.append_column(_STATE, pa.nulls(extra.num_rows, reach.schema.field(_STATE).type))
        extra = extra.append_column(_NOTED, pa.repeat(True, extra.num_rows))
        reach = pa.concat_tables([reach, extra.select(reach.column_names)])
    else:
        reach = reach.append_column(_NOTED, pa.repeat(False, reach.num_rows))
    # a cleared prefix a drop at or after its file holds whole is not read: every row under it is dropped from the
    # copy, and L3 still holds them (a key under it a later file wrote is read by key below)
    ranked_drops = list(drops.values())
    # a reset's clear (the one empty prefix, 3tears reset_table) is never read: under it lies the whole table, and no
    # keyed read names no key column. WHY it needs no read (cobalt dev 2026-12-11: twelve tables reset by a data reset,
    # met by a fresh process the reset was never told to, failed every try reading it as a prefix of L3): L3 hides
    # every row older than the reset's marker, so what it holds now was written by the reset's own transaction or a
    # write after it, and each of those saved its file first (decision 11) with a version at or past the reset's, which
    # is at or past the full's claim, so a leftover here (writes of a table are ordered by their version, taken under
    # the lease: _files_order). So the clear is said in the recovery delta first, the keys written at or after the
    # newest reset are read by key, and a key or prefix only a file before it named is held by the clear: neither read
    # nor marked. A reset told to this live writer waits for its round instead (_reset_ahead) and is not read here
    whole = cleared.pop(json.dumps({}), None)
    reset_at = -1 if whole is None else whole[1]
    reads = [
        (prefix, place)
        for prefix, place in cleared.values()
        if place >= reset_at
        and not any(
            dropped >= place and all(prefix.get(column) == value for column, value in drop.items())
            for drop, dropped in ranked_drops
        )
    ]
    key_texts = {column: _text_column(reach.column(column), instant=column in instants) for column in table.key}
    under = _under_prefixes(key_texts, reach.num_rows, [p for p, _ in reads], instants)
    if whole is not None:
        before_reset = pa.array(reach.column(_RANK).to_numpy(zero_copy_only=False) < reset_at, pa.bool_())
        under = pc.or_(under, before_reset)
    reach = reach.append_column(_UNDER, under)
    # dropped: under a drop at or after both the newest place the key was written and the newest read prefix over it
    dropped_at = _under_ranks(key_texts, reach.num_rows, ranked_drops, instants)
    read_at = _under_ranks(key_texts, reach.num_rows, reads, instants)
    written_at = reach.column(_RANK).to_numpy() if reach.num_rows else np.zeros(0, np.int64)
    dropped = (dropped_at >= 0) & (dropped_at >= np.maximum(written_at, read_at))
    reach = reach.append_column(_DROPPED, pa.array(dropped, pa.bool_()))
    reach = reach.replace_schema_metadata(
        {
            _READ_METADATA: json.dumps([[prefix, place] for prefix, place in reads]).encode(),
            _DROPS_METADATA: json.dumps([[prefix, place] for prefix, place in ranked_drops]).encode(),
        }
    )
    path = base / reach_file
    path.parent.mkdir(parents=True, exist_ok=True)
    with pa.OSFile(str(path), "wb") as sink, pa_ipc.new_file(sink, reach.schema) as writer:
        # one batch a page of keys: a keyed read's worth each (the reach's pieces joined first)
        for batch in reach.combine_chunks().to_batches(max_chunksize=max(page, 1)):
            writer.write_batch(batch)
    # Why here, not on the loop: the loop picked these keys out of each reach batch itself (a filter of _UNDER and
    # _DROPPED over the memory-mapped batch, three kernels a page, so three a 999 keys). 0.04 ms of CPU a page on
    # average, 0.56 ms the worst, on a laptop (200,000 keys, 201 pages), yet prod's watchdog saw the loop held 55, 56,
    # 62 and 212 ms inside those kernels (3tears 0.96.7, 2026-12-09, cause "not the collector"): wall time, not CPU.
    # Each kernel lets the interpreter lock go and must win it back on the loop, and reads the mapped file's pages
    # there; which of the two held prod's loop is not measured. Picked once here, where the reach is made, the loop
    # only reads whole batches of keys, in a thread, into memory
    by_key = reach.filter(pc.invert(pc.or_(reach.column(_UNDER), reach.column(_DROPPED)))).select(list(table.key))
    keys_path = base / keys_file
    with pa.OSFile(str(keys_path), "wb") as sink, pa_ipc.new_file(sink, by_key.schema) as writer:
        for batch in by_key.combine_chunks().to_batches(max_chunksize=max(page, 1)):
            writer.write_batch(batch)
    # the reset's clear first among the prefixes the recovery delta clears (never read: _recovery_delta skips it)
    clear: tuple[tuple[()], ...] = ((),) if whole is not None else ()
    return (*clear, *(tuple(prefix.items()) for prefix, _ in reads)), int(by_key.num_rows)


def _reach_columns(path: Path, read: Sequence[str], delta_scope: str | None, types: Mapping[str, Any]) -> Any:
    """the columns a recovery reads of one leftover file (its key, and the state a table keyed without it carries),
    its checksum verified first. A keys-only file (``delta_files.is_keys_only``) holds the key columns alone: its state
    column is read as null, a key of unknown state, which the recovery places as it places a recreated delete's
    (``recovery_unstated_job``). Blocking, in the recovery's worker.

    :param path: the file
    :ptype path: Path
    :param read: the columns wanted
    :ptype read: Sequence[str]
    :param delta_scope: the state column markers carry, or None
    :ptype delta_scope: str | None
    :param types: each column's Arrow type
    :ptype types: Mapping[str, Any]
    :return: the columns, with the file's metadata
    :rtype: pyarrow.Table
    """
    body = checked_volume_body(path)
    schema = pa_ipc.open_file(pa.BufferReader(body)).schema
    stateless = delta_scope is not None and schema.get_field_index(delta_scope) < 0 and is_keys_only(schema.metadata)
    present = [column for column in read if not (stateless and column == delta_scope)]
    # in the order asked (a projection reads in the file's order); a column missing from an ordinary file raises
    options = pa_ipc.IpcReadOptions(included_fields=[schema.get_field_index(column) for column in present])
    rows = pa_ipc.open_file(pa.BufferReader(body), options=options).read_all()
    if not stateless:
        return rows
    assert delta_scope is not None  # noqa: S101 -- stateless says so
    return rows.append_column(pa.field(delta_scope, types[delta_scope]), pa.nulls(rows.num_rows, types[delta_scope]))


def recovery_unstated_job(
    root: str, key: tuple[str, ...], kinds: tuple[tuple[str, str], ...], reach_file: str, pages_file: str
) -> bool:
    """whether a key the notes named is gone from L3 (no row of it among the rows read) and no leftover file names its
    state (decision 31: its delete marker could be filed under no state's part), in a worker process, in Arrow.

    :param root: the delta files' root
    :ptype root: str
    :param key: the table's key columns
    :ptype key: tuple[str, ...]
    :param kinds: its columns' type tags
    :ptype kinds: tuple
    :param reach_file: the reach (:func:`recovery_reach_job`), under the root
    :ptype reach_file: str
    :param pages_file: the rows read from L3 by key and prefix, under the root
    :ptype pages_file: str
    :return: whether one is
    :rtype: bool
    """
    base = Path(root)
    reach = _read_rows_file(base / reach_file)
    rows = _read_rows_file(base / pages_file)
    instants = instant_key_columns(key, kinds)
    found = _key_texts([_text_column(rows.column(column), instant=column in instants) for column in key])
    # a key a copy-only clear drops is never read (recovery_reach_job): not gone, only left out of the copy
    gone = pc.and_(pc.invert(pc.is_in(reach.column(_TEXT), value_set=found)), pc.invert(reach.column(_DROPPED)))
    unstated = pc.and_(pc.and_(reach.column(_NOTED), gone), pc.is_null(reach.column(_STATE)))
    return bool(pc.any(unstated).as_py())


def _prefixes_by_width(key: Sequence[str], prefixes: Sequence[Mapping[str, str]]) -> dict[int, list[list[str]]]:
    """prefixes grouped by how many of the key's leading columns they name (a delta file's prefixes lead the key,
    :meth:`~threetears.core.collections.delta_files.TableDelta.clears`), column by column as a
    :class:`~threetears.core.keyed.KeyBatch` takes them: one keyed read a width. A recovery's few cleared prefixes (a
    leftover file's clears), function-local.

    :param key: the table's key columns, in key order
    :ptype key: Sequence[str]
    :param prefixes: the prefixes, as text
    :ptype prefixes: Sequence[Mapping[str, str]]
    :return: width -> one list a leading key column, each prefix's value at the same place in each
    :rtype: dict[int, list[list[str]]]
    """
    grouped: dict[int, list[list[str]]] = {}
    for prefix in prefixes:
        width = len(prefix)
        columns = grouped.setdefault(width, [[] for _ in range(width)])
        for place, column in enumerate(key[:width]):
            columns[place].append(prefix[column])
    return grouped


def recovery_delta_job(
    root: str,
    plain: tuple[Any, ...],
    kinds: tuple[tuple[str, str], ...],
    delta_scope: str | None,
    reach_file: str,
    pages_files: tuple[str, ...],
    prefixes: tuple[tuple[tuple[str, str], ...], ...],
    replaced: tuple[str, ...],
    unstated: bool,
    term: int,
) -> tuple[str, int, int]:
    """save the recovery delta (decision 28), in a worker process, in Arrow: the prefixes the leftover files cleared,
    then every row L3 holds under them or of their keys (every column set, so a held row takes L3's whole), then a
    delete marker for each key reached (by key) that L3 no longer holds, carrying its state.

    **The leftover files' copy-only drops** (the reach file's :data:`_DROPS_METADATA`, :func:`recovery_reach_job`): a
    row read under a cleared prefix wider than a drop is left out when the drop is at or after both the newest place a
    file wrote its key and the newest read prefix over it, as the drop's file applied it after its rows; a row of a
    replaced state (decision 31) is kept as read, its state's part replaced whole. Each drop is cleared again: after the
    rows, as its file named it, when no row kept lies under it, so a later recovery reading this file still reads
    nothing under it; before the rows when one does (a key a later file wrote again), which no clear after the rows
    could keep.

    :param root: the delta files' root
    :ptype root: str
    :param plain: the table, :meth:`FoldedTable.plain`
    :ptype plain: tuple
    :param kinds: its columns' type tags
    :ptype kinds: tuple
    :param delta_scope: the state column its markers carry; None when its key names it
    :ptype delta_scope: str | None
    :param reach_file: the reach (:func:`recovery_reach_job`), under the root
    :ptype reach_file: str
    :param pages_files: the rows read from L3 (by key and prefix; the replaced states'), under the root
    :ptype pages_files: tuple[str, ...]
    :param prefixes: the prefixes the leftover files cleared
    :ptype prefixes: tuple
    :param replaced: the states whose every row the pages hold (decision 31): their parts are replaced whole, so a key
        of one L3 no longer holds needs no marker
    :ptype replaced: tuple[str, ...]
    :param unstated: a key gone of no known state is in a replaced state: no marker
    :ptype unstated: bool
    :param term: the writer's term, naming the file (:func:`~threetears.core.collections.delta_files.
        versioned_write_id`, decision 53)
    :ptype term: int
    :return: the file, under the root; the rows it holds; the delete markers
    :rtype: tuple[str, int, int]
    :raises ValueError: when a key L3 no longer holds carries no state, for a table keyed without its state: its
        delete marker could be filed under no state's part
    """
    base = Path(root)
    table = Folding.of(plain)
    types = _kinds_types(kinds)
    schema = pa.schema(list(types.items()))
    read = [_read_rows_file(base / file).select(list(types)).cast(schema) for file in pages_files]
    rows = pa.concat_tables(read) if read else schema.empty_table()
    reach = _read_rows_file(base / reach_file)
    texts = {column: _text_column(rows.column(column), instant=column in table.instants) for column in table.key}
    found = _key_texts([texts[column] for column in table.key])
    drops = _ranked_prefixes(reach.schema.metadata or {}, _DROPS_METADATA)
    dropped_at = _under_ranks(texts, rows.num_rows, drops, table.instants)
    if bool((dropped_at >= 0).any()):
        # a row L3 answered under a drop (a read prefix wider than it): kept only when written or read after the drop
        reads = _ranked_prefixes(reach.schema.metadata or {}, _READ_METADATA)
        read_at = _under_ranks(texts, rows.num_rows, reads, table.instants)
        at = pc.index_in(found, value_set=reach.column(_TEXT))
        written_at = pc.fill_null(pc.take(reach.column(_RANK), at), -1).to_numpy(zero_copy_only=False)
        keep = (dropped_at < 0) | (np.maximum(written_at, read_at) > dropped_at)
        if replaced and table.scope_column is not None:
            row_scopes = pc.binary_join_element_wise(
                pa.scalar(table.scope_prefix or ""), pc.cast(rows.column(table.scope_column), pa.string()), ""
            )
            whole = pc.fill_null(pc.is_in(row_scopes, value_set=pa.array(replaced)), False)
            keep |= np.asarray(whole.to_numpy(zero_copy_only=False), dtype=bool)
        rows = rows.filter(pa.array(keep))
        texts = {column: _text_column(rows.column(column), instant=column in table.instants) for column in table.key}
    # a key a drop holds is never read (recovery_reach_job): no marker, the drop's clear takes it out
    gone = pc.and_(
        pc.and_(pc.invert(reach.column(_UNDER)), pc.invert(reach.column(_DROPPED))),
        pc.invert(pc.is_in(reach.column(_TEXT), value_set=found)),
    )
    state = reach.column(_STATE)
    if replaced and table.scope_column is not None:
        known = state if delta_scope is not None else reach.column(table.scope_column)
        scope_text = pc.binary_join_element_wise(pa.scalar(table.scope_prefix or ""), pc.cast(known, pa.string()), "")
        # its state's part is replaced whole by L3's rows: gone from them already
        gone = pc.and_(gone, pc.invert(pc.fill_null(pc.is_in(scope_text, value_set=pa.array(replaced)), False)))
    if delta_scope is not None:
        stateless = pc.and_(gone, pc.is_null(state))
        if unstated:
            # a noted key of no known state: its commit's states are replaced whole, so it is gone with them
            gone = pc.and_(gone, pc.invert(stateless))
        elif pc.any(stateless).as_py():
            first = reach.filter(stateless).slice(0, 1).column(_TEXT)[0].as_py()
            raise ValueError(
                f"{table.name}: key {first!r} is gone from L3 and no leftover file names its state: its delete marker "
                f"could be filed under no state's part"
            )
    markers = reach.filter(gone)
    count = markers.num_rows
    columns = []
    for name, kind in types.items():
        if name in table.key:
            columns.append(markers.column(name).cast(kind))
        elif delta_scope is not None and name == delta_scope:
            columns.append(markers.column(_STATE).cast(kind))
        else:
            columns.append(pa.nulls(count, kind))
    marked = pa.Table.from_arrays(columns, schema=schema)
    segments: list[tuple[Any, ...]] = []
    if rows.num_rows:
        segments.append(("typed", rows, list(types)))
    segments.append(("deleted", marked))
    before = [dict(prefix) for prefix in prefixes]
    after: list[dict[str, str]] = []
    for drop, _ in drops:
        holds = bool(_under_texts(texts, rows.num_rows, [drop], table.instants).any())
        (before if holds else after).append(drop)
    write_id = versioned_write_id(term, f"{_RECOVERY_WRITE}-{uuid.uuid7().hex}")
    # these rows are read from L3, not saved by a write, so the file says so: under a running load they can hold that
    # load's half-written rows, and the copy must not take the file for a finished load's own
    built = build_file_table(
        table.name,
        types,
        table.key,
        {},
        before,
        segments,
        write_id,
        copy_prefixes=after,
        from_l3=True,
        instants=_kinds_instants(kinds),
    )
    file = write_table_file(base, table.name, write_id, built)
    return file, int(rows.num_rows), int(count)


async def _reach_pages(path: Path) -> AsyncGenerator[Any, None]:
    """the reach's keys no cleared prefix that is read holds and no copy-only clear drops (:data:`_DROPPED`: never read
    from L3), as :func:`recovery_reach_job` picked them into its keys file: a batch at a time, as Arrow key columns,
    each read into memory in a thread; one page of keys at a time, let go once read. The loop runs no Arrow kernel
    here and reads no byte of the file (the why at :func:`recovery_reach_job`'s keys file).

    :param path: the keys file
    :ptype path: Path
    :return: each page's keys, a column each
    :rtype: AsyncGenerator[pyarrow.RecordBatch, None]
    """
    source, reader = await asyncio.to_thread(_opened_ipc, path)
    try:
        for index in range(reader.num_record_batches):
            batch = await asyncio.to_thread(reader.get_batch, index)
            if batch.num_rows:
                yield batch
    finally:
        await asyncio.to_thread(source.close)


def _opened_ipc(path: Path) -> tuple[Any, Any]:
    """an Arrow IPC file opened as a plain file, not a memory map: each batch :meth:`get_batch` reads is read into
    memory by the thread that reads it, so no later use of its columns reads the file. Blocking.

    :param path: the file
    :ptype path: Path
    :return: the open file, to close, and its reader
    :rtype: tuple[pyarrow.OSFile, pyarrow.ipc.RecordBatchFileReader]
    """
    source = pa.OSFile(str(path), "rb")
    try:
        return source, pa_ipc.open_file(source)
    except BaseException:
        source.close()
        raise


def _unlink_work(root: Path, work: str) -> None:
    """remove a recovery's own files (its stem's): its reach, noted keys and rows read. Blocking.

    :param root: the delta files' root
    :ptype root: Path
    :param work: their stem, under the root
    :ptype work: str
    :return: nothing
    :rtype: None
    """
    directory = (root / work).parent
    stem = (root / work).name
    if not directory.is_dir():
        return
    for path in directory.glob(f"{stem}.*"):
        path.unlink(missing_ok=True)


def recovery_round(
    root: str,
    term: int,
    plain: tuple[Any, ...],
    file: str,
    token: str,
    doomable: tuple[str, ...],
    replaced: tuple[str, ...],
    retention: DeltaRetention,
    below: int | None,
    open_files: tuple[str, ...],
    pinned: tuple[str, ...] | None = (),
    holding: int | None = None,
    gated: tuple[bool, bool] = (False, False),
    *,
    share_step: Callable[[Path, Folding, str, str, Mapping[str | None, int] | None], list[_Share]] | None = None,
    claims_kept: bool = False,
) -> tuple[Any, ...]:
    """a recovery's fold, in a worker process (decision 28): the recovery delta folded into every state it reaches
    (its rows' and markers' states, and those its cleared prefixes reach), every other part kept as it is; every part
    current to ``token``, the generation read before the keys; the manifest published at the writer's term, then the
    fulls' old files deleted, and, when ``retention`` is ``"delete"``, the leftover files it replaces and the recovery
    delta itself (unless a manifest in use names one).

    The kept parts may be of an older incarnation of the table's generation (its log replaced): the full is right up
    to its version and the recovery holds every change since, so the whole table is current to ``token``.

    Plain data in and out (:mod:`~threetears.core.process_workers`): names, versions and counts, never rows.

    :param root: the delta files' root
    :ptype root: str
    :param term: the writer's term
    :ptype term: int
    :param plain: the table, :meth:`FoldedTable.plain`
    :ptype plain: tuple
    :param file: the recovery delta file, under the root
    :ptype file: str
    :param token: the generation every part is current to after it
    :ptype token: str
    :param doomable: the leftover files the recovery replaces, deleted once it is published (unless a manifest in use
        names one)
    :ptype doomable: tuple[str, ...]
    :param replaced: the states whose every row L3 holds the recovery delta holds (decision 31): each one's part is
        those rows alone, the held part dropped; a state L3 holds no row of has no part
    :ptype replaced: tuple[str, ...]
    :param retention: ``"keep"``: no delta file is deleted, the leftovers, a lost file and the recovery delta kept
        (decision 51); ``"delete"``: they go once the recovery is published
    :ptype retention: DeltaRetention
    :param below: the version below which the recovered full claims every delta file folded but ``open_files``
        (decision 53); None claims nothing
    :ptype below: int | None
    :param open_files: the table's files the recovery does not hold (told after its generation was read, waiting to
        be confirmed, saved for a commit not yet ended)
    :ptype open_files: tuple[str, ...]
    :param pinned: the full manifests live copies read now (``CopyPositions.pinned_fulls``), read by the owner before
        this round: every file one names is kept; None (the beats could not be read) deletes no file of the fulls
    :ptype pinned: tuple[str, ...] | None
    :param holding: the writer's holding of the write lease (decision 61): its publish and clean-up are refused once a
        later holding claimed the volume; None fences by term alone, as before
    :ptype holding: int | None
    :param gated: ``(clean, counted)``: whether the rows it reads were read under the count cut and hold no uncommitted
        write's rows (:meth:`DeltaFolds._cut_vouched`), and whether the parts it keeps count under the rule though the
        full is not flagged (the start's read found none of the table's scopes held). Published ``commit_gated`` when
        clean and its kept parts count (counted, or the full already flagged); otherwise not
    :ptype gated: tuple[bool, bool]
    :param share_step: shares the recovery delta among the states from each part's size (``root, table, file, token,
        sizes``); None, as every caller in this package passes, is the recovery's own sharing. It exists so a test can
        see the sizes the sharing receives without reaching a private: the recovery neither returns nor logs them
    :ptype share_step: Callable | None
    :param claims_kept: a re-read of states alone (``DeltaFolds._owe_rereads``): only the parts the recovery delta
        reaches are replaced, current to ``token``; every other part keeps its version, and the table its version and
        its claims (``folded_below``, ``open``), as no leftover file was read. ``below`` and ``open_files`` are not used
    :ptype claims_kept: bool
    :return: ``(outcome, manifest, states, deleted, full_bytes, covered, missing)``: ``"recovered"``, ``"stale"`` or
        ``"no_full"``; the manifest published (or the current one); the states folded; the fulls' files deleted; the
        table's ``(table, bytes of its parts)`` once recovered; deleting, the delta files it covers, for the owner
        to delete once every copy is past them (decision 54); and the file a read found gone when that fenced it
        (:func:`_fenced_on_missing`), else ``""``
    :rtype: tuple
    """
    base = Path(root)
    table = Folding.of(plain)
    current = current_full_manifest(base)
    if current is None or table.name not in current.tables:
        return ("no_full", current.name if current is not None else "", 0, 0, (), (), "")
    if current.term > term:
        return ("stale", current.name, 0, 0, (), (), "")
    # the table's list begun before its recovered full is published (delta_list, "Begun before the first full"): a
    # recovery moves a table's full onto a new log's incarnation (a restore), whose tokens a reader then holds. Before
    # any part is written: a failure here leaves nothing to remove
    begin_delta_list_job(root, (table.name,))
    entry = current.tables[table.name]
    # each part's fold bytes: a stat of an old-form part's whole file, a pieces-2 part's from its manifest (no stat). A
    # state replaced whole is never measured: its held part is dropped, and may be gone (DeltaFolds._parts_lost)
    by_scope: dict[str | None, list[_Share]] = {}
    sharing = _shares if share_step is None else share_step
    parts: list[FullPart] = []
    written: list[str] = []
    # the held parts are stat'ed and read between the term check above and the publish: a let-go writer's recovery can
    # meet one the next holder's fold replaced and deleted. The fenced round's rule (_fenced_on_missing), as a fold
    # round's: under a later writer's full, answered as the publish's fence answers it; else raised as before
    try:
        sizes = {part.scope: 0 if part.scope in replaced else part.fold_bytes(base) for part in entry.parts}
        for share in sharing(base, table, file, token, sizes):
            by_scope.setdefault(share[1], []).append(share)
        for scope, shares in sorted(by_scope.items(), key=lambda item: str(item[0])):
            held = None if scope in replaced else next((part for part in entry.parts if part.scope == scope), None)
            new_part, how = _fold_state(base, table, scope, held, shares, across=True)
            if how == "written":
                # only the files this fold wrote: a pieces-2 part names its untouched pieces' files as the held part
                # did, and a stale publish must never unlink what the current full still names
                kept = frozenset(held.own_files()) if held is not None else frozenset()
                written.extend(file for file in new_part.own_files() if file not in kept)
            parts.append(new_part)
    except FileNotFoundError as error:
        fenced = _fenced_on_missing(base, term, holding, error)
        if fenced is None:
            raise
        _unlink_all(base, written)
        return ("stale", fenced[0], 0, 0, (), (), fenced[1])
    # the parts the recovery does not reach hold no change since their version: current to the recovery's, their
    # rows and so their fingerprint as they were (decision 32: a copy still compares them)
    parts.extend(
        # its file and so its layout as they were: a copy still takes a part written as its store holds it as is
        part if claims_kept else replace(part, version=token)
        for part in entry.parts
        if part.scope not in by_scope and part.scope not in replaced
    )
    tables_now = dict(current.tables)
    flag = gated[0] and (gated[1] or entry.commit_gated)
    reread = replace(entry, parts=tuple(parts), commit_gated=flag)
    tables_now[table.name] = (
        # the states re-read alone: the table's version and claims as they were (no leftover file read); its data mark
        # kept only while the floor stands where it was said (a recovery's token is no record it can vouch for), and a
        # full recovered whole says none: its copies read where the data stands (GenerationMarks.adopt_full)
        replace(reread, data_mark=reread.kept_data_mark(table.name, ()))
        if claims_kept
        else FullTable(version=token, parts=tuple(parts), commit_gated=flag).covered_as(
            folded_below=below, open_files=open_files
        )
    )
    try:
        published = publish_full_manifest(base, term=term, tables=tables_now, holding=holding)
    except StaleTermError:
        _unlink_all(base, written)
        stale = current_full_manifest(base)
        return ("stale", stale.name if stale is not None else "", 0, 0, (), (), "")
    deleted = 0
    # the fulls' own files only: kept (decision 51) no delta file goes; deleting, the leftovers it covers and its own
    # delta are handed back, deleted by the owner once every copy is past them (decision 54)
    covered = tuple(sorted({*doomable, file})) if retention == "delete" else ()
    for doomed in deletable_full_files(base, pinned=pinned, term=term, holding=holding):
        try:
            (base / doomed).unlink(missing_ok=True)
        except OSError as error:  # NOSILENT: logged; a later round lists it again
            log.warning(
                "a file the recovered full replaces could not be deleted",
                extra={"extra_data": {"file": doomed, "error": repr(error)}},
            )
            continue
        deleted += 1
    return (
        "recovered",
        published.name,
        len(by_scope),
        deleted,
        _full_bytes(base, published, (table.name,)),
        covered,
        "",
    )


def _quiet_entry(
    entry: FullTable, incarnation: str, first_seq: int, last_seq: int, newest: int, listed: str | None = None
) -> FullTable | Literal["aged_out", "renewed"] | None:
    """a table's entry moved to the log's head when the log vouches nothing of it changed since its oldest version;
    ``"aged_out"`` when the log's retention passed that version (nobody can say); ``"renewed"`` when the full is of
    another incarnation than the log (the log was replaced: recovered by key, as the writer's start does); None when it
    stays as it is (an epoch of it after its floor, folded as usual; the head no further).

    :param entry: the table's entry in the current full
    :ptype entry: FullTable
    :param incarnation: the log's incarnation
    :ptype incarnation: str
    :param first_seq: the log's oldest sequence
    :ptype first_seq: int
    :param last_seq: the log's newest sequence, read before ``newest``
    :ptype last_seq: int
    :param newest: the sequence of the table's newest epoch that is not quiet-time cleanup's (``EpochLogNewestData``;
        a log that cannot say answers its newest), ``0`` for none: a cleanup record changes nothing a reader sees, so a
        table whose only records past its floor are cleanup's is quiet (owner's ruling 2026-12-15, run 27)
    :ptype newest: int
    :param listed: the floor the table's durable list vouched, up to ``last_seq``, holds only cleanup's records past
        it (:meth:`DeltaFolds._listed_quiet`), as a token; None when it was not read or said otherwise. Only that very
        floor moves the table, whatever the log's age or newest-data read says
    :ptype listed: str | None
    :return: the moved entry, ``"aged_out"``, ``"renewed"``, or None
    :rtype: FullTable | str | None
    """
    held = split_generation_token(entry.version)
    if held is not None and held[0] != incarnation:
        # WHY: a running writer recovered a full of another incarnation only at its start (_relearn) or at a commit
        # of the table (a round's renewed). A quiet table, no commit since the log was replaced, kept its old
        # incarnation's full while the writer ran, and a copy that could not walk the new log waited for it without
        # bound: its ask runs this pass (DeltaFolds.full_owed), which left the table as it was
        return "renewed"
    seqs: list[int] = []
    for version in (entry.version, *(part.version for part in entry.parts)):
        parsed = split_generation_token(version)
        if parsed is None or parsed[0] != incarnation:
            return None
        seqs.append(parsed[1])
    floor = min(seqs)
    if last_seq <= floor:
        return None
    # WHY (2026-12-16 cobalt dev: lsf_projections' floor :942421 stuck for a day under 38,180 cleanup entries, the log
    # aged past it, then 7 refused recoveries in 3 minutes): the durable list read from this very floor to the head
    # found only quiet-time cleanup's records, which the log's age or its newest-data read (pre-field cleanup records
    # count as data, and their keys' later records copy that forward) could not say. Nothing a reader sees changed
    quiet_by_list = listed is not None and listed == f"{incarnation}:{floor}"
    if first_seq > floor + 1 and not quiet_by_list:
        # the quiet_after rule a copy judges by: the epoch after the floor is gone
        return "aged_out"
    if newest > floor and not quiet_by_list:
        return None
    head = f"{incarnation}:{last_seq}"
    # the head is no record of the table: the manifest says beside it where the table's data stands, so a copy loading
    # the full never hands the head out as its data mark (cobalt dev 2026-12-16: a cold-started pod handed :1050283 out
    # until its catch-up read :945032; a set pass between recorded the head as the set's position, and 306 cuts were
    # refused). The newest data record the pass read, when it is at or below the floor (nothing a reader sees lies past
    # the floor, so it is the data's at the head too); else the mark the entry kept for this floor; else none said
    data = f"{incarnation}:{newest}" if 0 < newest <= floor else entry.data_at(f"{incarnation}:{floor}")
    return replace(
        entry,
        version=head,
        parts=tuple(replace(part, version=head) for part in entry.parts),
        data_mark=None if data is None else (head, data),
    )


def _walk_from(entry: FullTable, incarnation: str, newest: int, *, asked: bool) -> str | None:
    """where a table's records past its full are walked from (:meth:`DeltaFolds._restored_past`), or None when none
    are: the full's version for a table nothing asked for, as only a record the fold never folded is past it there
    (the version is the newest part's); its floor (oldest part) for a table a copy asked for, as a copy waits for the
    floor (``FullWait.short_of``) and a commit folded after a restored record moves the version past it, not the floor.

    Cost: nothing here; the owner's walk is one keyed read of the log for each table returned, its records past the
    start. A table nothing asked for is returned only once a record no commit of this writer folded is past its full.

    :param entry: the table's entry in the current full
    :ptype entry: FullTable
    :param incarnation: the log's incarnation
    :ptype incarnation: str
    :param newest: the sequence of the table's newest epoch, ``0`` for none
    :ptype newest: int
    :param asked: whether a copy asked for the table since the last pass
    :ptype asked: bool
    :return: the token to walk from, or None
    :rtype: str | None
    """
    held = split_generation_token(entry.version)
    if held is None or held[0] != incarnation:
        return None
    start = held[1]
    if asked:
        for part in entry.parts:
            parsed = split_generation_token(part.version)
            if parsed is None or parsed[0] != incarnation:
                return None
            start = min(start, parsed[1])
    return f"{incarnation}:{start}" if newest > start else None


def _stale_scopes(entry: FullTable, incarnation: str, first_seq: int, last_seq: int) -> tuple[str, ...]:
    """the states of a table's parts whose version is in the older half of the log's window (the oldest sequence to
    the newest): folded now (:meth:`DeltaFolds._refold_stale`), they move before the log's retention passes them. A
    table with no scope column has one part, scoped None: asked as every state. A part of another incarnation is the
    start's recovery's, never asked.

    Why half the window, by sequence: the log's retention is by age, and a part's version is a sequence, whose time the
    log does not say without a read per part; at a steady write rate the older half of the window is the older half
    of the retention. Quiet passes run every quarter of it (``quiet_pass_interval``), so a part entering the older half
    is folded at least one pass before it would age out.

    :param entry: the table's entry in the current full
    :ptype entry: FullTable
    :param incarnation: the log's incarnation
    :ptype incarnation: str
    :param first_seq: the log's oldest sequence
    :ptype first_seq: int
    :param last_seq: the log's newest sequence
    :ptype last_seq: int
    :return: the stale parts' states, sorted
    :rtype: tuple[str, ...]
    """
    scopes: set[str] = set()
    for part in entry.parts:
        parsed = split_generation_token(part.version)
        if parsed is None or parsed[0] != incarnation or parsed[1] >= last_seq:
            continue
        if (parsed[1] - first_seq) * 2 < last_seq - first_seq:
            scopes.add(part.scope if part.scope is not None else _EVERY_STATE)
    return tuple(sorted(scopes))


def _held_back(table: str, walk: EpochWalk, where: Mapping[str, Any]) -> bool:
    """whether a restored record's recovery of ``table`` is held back: ``walk`` holds a record naming no delta file that
    no restore wrote and that is not quiet-time cleanup's own delete (``EpochChange.fileless_write``), a write the
    delta files may not hold, so the full is never vouched past it. Said at WARNING and counted
    (``delta_fold_restored_held_total``) when it is; the one place both guards judge and say it.

    :param table: the table
    :ptype table: str
    :param walk: the table's records the recovery would vouch for
    :ptype walk: EpochWalk
    :param where: what the log line adds: the walk's span, the restored records
    :ptype where: Mapping[str, Any]
    :return: whether it is held back
    :rtype: bool
    """
    # the writer's start and its list walk judge by the same list (_unread_writes)
    unmarked = _unread_writes(walk.changes)
    if not unmarked:
        return False
    _RESTORED_HELD.labels(table=table).inc()
    log.warning(
        "a restored record's table also has records naming no delta file that no restore wrote: its full is not "
        "recovered past them, so copies waiting on the restored record keep serving stale rows",
        extra={"extra_data": {"table": table, **where, "unmarked": unmarked[:5]}},
    )
    return True


class QuietRound(NamedTuple):
    """what :func:`quiet_round` answers: plain data, so it crosses the worker boundary as a tuple does.

    :ivar outcome: ``"advanced"``, ``"quiet"``, ``"refold"``, ``"stale"`` or ``"no_full"``
    :ivar manifest: the manifest published, or the current one
    :ivar moved: the tables moved to the log's head
    :ivar aged: the tables whose full the log aged past
    :ivar stale: each table not moved whose parts are in the older half of the log's window, with those parts' states
        (:func:`_stale_scopes`)
    :ivar renewed: the tables whose full is of another incarnation than the log's (owed a recovery by key)
    :ivar past: each table not open with records past its full, and the token its walk starts at (:func:`_walk_from`)
    """

    outcome: str
    manifest: str
    moved: tuple[str, ...] = ()
    aged: tuple[str, ...] = ()
    stale: tuple[tuple[str, tuple[str, ...]], ...] = ()
    renewed: tuple[str, ...] = ()
    past: tuple[tuple[str, str], ...] = ()


def quiet_round(
    root: str,
    term: int,
    log_state: tuple[str, int, int],
    newest: tuple[tuple[str, int], ...],
    busy: tuple[str, ...],
    askable: tuple[str, ...] = (),
    pinned: tuple[str, ...] | None = (),
    outside: tuple[tuple[tuple[Any, ...], tuple[str, ...]], ...] = (),
    asked: tuple[str, ...] = (),
    holding: int | None = None,
    listed: tuple[tuple[str, str], ...] = (),
) -> QuietRound:
    """the writer's quiet pass over the current full, in a worker process (:meth:`DeltaFolds._advance_quiet`): each
    judged table the log vouches unchanged since its oldest version, and not open, moved to the log's head; one
    manifest published at the writer's term when any moved, every part file as it was; the manifests older than the
    previous deleted, never a part (a copy loading an older full keeps its parts until a fold's publish lets them go).

    Plain data in and out (:mod:`~threetears.core.process_workers`): names and versions, never rows.

    :param root: the delta files' root
    :ptype root: str
    :param term: the writer's term
    :ptype term: int
    :param log_state: the log's ``(incarnation, first_seq, last_seq)``, read before the newest epochs
    :ptype log_state: tuple[str, int, int]
    :param newest: each judged table's ``(table, its newest epoch's sequence)``, the newest that is not quiet-time
        cleanup's where the log says it (:func:`_quiet_entry`); a table not named is not judged
    :ptype newest: tuple[tuple[str, int], ...]
    :param busy: the judged tables with a change open (:meth:`DeltaFolds._unfolded_or_in_flight`): never moved, still
        judged aged out
    :ptype busy: tuple[str, ...]
    :param askable: the judged tables the pass may ask a fold of their stale states for
        (:meth:`DeltaFolds._refold_stale`): not asked since the last commit or interval, no file outside the round. When
        one has a stale state the pass publishes nothing and answers ``"refold"``: the pass after that fold's round
        moves every table at once, one manifest for the burst
    :ptype askable: tuple[str, ...]
    :param pinned: the full manifests live copies read now (``CopyPositions.pinned_fulls``), read by the owner before
        this round: every file one names is kept; None (the beats could not be read) deletes no file of the fulls
    :ptype pinned: tuple[str, ...] | None
    :param outside: each askable table with files outside the round, ``(its FoldedTable.plain(), the files)``: a stale
        state those files reach is never asked (its part cannot be marked past them, :func:`_current_parts`), the
        others are; none asked when their states cannot be read
    :ptype outside: tuple
    :param asked: the judged tables a copy asked for since the last pass (:meth:`DeltaFolds.full_owed`): walked from
        their full's floor, not its version (:func:`_walk_from`)
    :ptype asked: tuple[str, ...]
    :param holding: the writer's holding of the write lease (decision 61): its publish and clean-up are refused once a
        later holding claimed the volume; None fences by term alone, as before
    :ptype holding: int | None
    :param listed: each judged table whose durable list holds only quiet-time cleanup's records past its floor up to
        ``last_seq``, with that floor (:meth:`DeltaFolds._listed_quiet`): moved when its floor is still that one
    :ptype listed: tuple[tuple[str, str], ...]
    :return: the pass's outcome and what it found
    :rtype: QuietRound
    """
    base = Path(root)
    current = current_full_manifest(base)
    if current is None:
        return QuietRound("no_full", "")
    if current.term > term:
        return QuietRound("stale", current.name)
    incarnation, first_seq, last_seq = log_state
    tables_now = dict(current.tables)
    moved: list[str] = []
    aged: list[str] = []
    renewed: list[str] = []
    past: list[tuple[str, str]] = []
    stale: list[tuple[str, tuple[str, ...]]] = []
    open_of = {plain[0]: (Folding.of(plain), files) for plain, files in outside}
    quiet_floors = dict(listed)  # function-local: read-only below
    for name, seq in newest:
        entry = current.tables.get(name)
        if entry is None:
            continue  # not in the full: the rebuild's
        judged = _quiet_entry(entry, incarnation, first_seq, last_seq, seq, quiet_floors.get(name))
        if judged == "aged_out":
            aged.append(name)
        elif judged == "renewed":
            renewed.append(name)
        elif judged is not None and name not in busy:
            tables_now[name] = judged
            moved.append(name)
        elif name in askable:
            scopes = _stale_scopes(entry, incarnation, first_seq, last_seq)
            if scopes and name in open_of:
                reached = _outside_reach(base, open_of[name][0], open_of[name][1], entry)
                scopes = () if reached is None else tuple(scope for scope in scopes if scope not in reached)
            if scopes:
                stale.append((name, scopes))
        if judged is None and name not in busy:
            start = _walk_from(entry, incarnation, seq, asked=name in asked)
            if start is not None:
                past.append((name, start))
    if stale:
        # one manifest for the burst: the pass after the fold's round moves every table, these included
        return QuietRound("refold", current.name, (), tuple(aged), tuple(stale), tuple(renewed), tuple(past))
    if not moved:
        return QuietRound("quiet", current.name, (), tuple(aged), (), tuple(renewed), tuple(past))
    try:
        published = publish_full_manifest(base, term=term, tables=tables_now, holding=holding)
    except StaleTermError:
        later = current_full_manifest(base)
        return QuietRound(
            "stale", later.name if later is not None else "", (), tuple(aged), (), tuple(renewed), tuple(past)
        )
    for doomed in deletable_full_files(base, pinned=pinned, term=term, holding=holding):
        if not doomed.startswith(f"{_FULLS_MANIFESTS}/"):
            continue  # a part stays until a fold, rebuild or recovery publishes past it
        try:
            (base / doomed).unlink(missing_ok=True)
        except OSError as error:  # NOSILENT: logged; a later publish lists it again
            log.warning(
                "an old full manifest could not be deleted",
                extra={"extra_data": {"file": doomed, "error": repr(error)}},
            )
    return QuietRound("advanced", published.name, tuple(moved), tuple(aged), (), tuple(renewed), tuple(past))


def _parts_of_rows(root: Path, table: Folding, rows: Any, token: str) -> tuple[FullPart, ...]:
    """a table's parts from its rows read whole: one a state (one for a table with no scope), each kept by the
    table's keep rule; a state the rule keeps no row of has no part.

    :param root: the delta files' root
    :ptype root: Path
    :param table: the table
    :ptype table: Folding
    :param rows: every row L3 held
    :ptype rows: pyarrow.Table
    :param token: the generation the rows are current to
    :ptype token: str
    :return: the parts, written
    :rtype: tuple[FullPart, ...]
    """
    rows = rows.select(list(table.columns)).replace_schema_metadata(None)
    parts: list[FullPart] = []
    for scope, held in _by_state(table, rows):
        kept = _kept(table, held)
        if kept.num_rows:
            # in key order, each key once, uncompressed: a copy loads it as it is (volume_fulls, 0.96.2)
            parts.append(
                write_full_part(
                    root,
                    table.name,
                    scope,
                    kept.select(list(table.columns)),
                    token,
                    key=table.key,
                    scope_column=table.scope_column,
                    runs=table.runs,
                    stored=table.stored,
                )
            )
        # a state's rows are a slice of its group's (``_by_state``): let them go before the next group is gathered
        del held, kept
    return tuple(parts)


def _by_state(table: Folding, rows: Any) -> Iterator[tuple[str | None, Any]]:
    """a table's rows split by state in one pass over the table, each state's rows in the order ``rows`` holds them,
    the states in their names' order, a few states' rows gathered at a time (the whole table for a table with no
    scope).

    Why one pass (run 18, 2026-12-08, a pod started with an empty folder: the whole rebuild's publish took 249 s in
    its worker, lsf_projections' ~126 s of it, the worker at 7.9 GiB): the split was one ``is_in`` and one whole-table
    ``filter`` a state, 51 passes over lsf_projections' 12.57M rows, and every state's rows were held at once before
    the first part was written, a copy of the whole table. Now each row's state is found once (``index_in`` of its
    value among the distinct values, each distinct value's state judged once), one stable sort of those state numbers
    gives every state's rows as a run of row numbers, and each state's rows are taken from that run when its part is
    written: the passes no longer grow with the states, and one state's rows are held, not the table's. Measured
    2026-12-08 on a 12.6M-row, 51-state table of lsf_projections' kinds of columns, mapped as the rebuild maps it:
    the split 3.3 s to 2.5 s, its Arrow memory over the table 798 MB (a copy of every row) to 315 MB (the row
    numbers, a state's rows). The parts are the same rows in the same order as the per-state filter gave
    (``test_full_rebuild_splits_by_state_once``).

    Why the states are gathered a group at a time, from only the chunks their rows lie in (run 19, 2026-12-08, the same
    start with the split above): the publish got slower, lsf_projections 125.6 s to 157.3 s, each of its 50
    part-to-part gaps about 0.85 s longer whatever the state's size (4.5k rows +0.43 s, 756k rows +0.50 s). Each
    state's rows were one ``rows.take`` over the whole table, and ``rows`` is the staged files mapped and joined: a
    chunk a page of the read, 999 rows a page, about 12,600 chunks for 12.57M rows. Arrow's ``take`` over a column of
    many chunks costs about 1.3 us a chunk whatever it takes (15 ms a column at 12,613 chunks), so each state paid a
    pass over every chunk of every column again. Now a group of states, about :data:`_STATE_GROUPS` th of the rows
    (or one state, when larger), is one ``take`` over a table of only the chunks its rows lie in, and each state is a
    slice of that, never copied. A table read state by state (a state's rows a run of its stream's pages) costs work
    in step with its rows; one whose states are spread over every page (a state column outside the key) costs a pass
    over the chunks a group, :data:`_STATE_GROUPS` or so, never one a state.

    Measured 2026-12-08 (an M4 under macOS, load ~5) on 12.57M rows of lsf_projections' kinds of columns, 51 states,
    12,613 chunks of 999 rows in 50 files mapped as the rebuild maps them (1,441 MB in memory), laid out as the
    rebuild reads them (each state a run of its stream's pages) and spread (every state in every page): the split's
    seconds read by state / spread, and the Arrow pool's peak over the mapped table.

    - the per-state filter (run 18): 3.6 s / 20.5 s, all before the first part; 1,461 / 2,034 MB.
    - a take a state (run 19): 9.5 s / 14.1 s, 0.17-0.20 s a state whatever its rows; 444 MB.
    - a take of only the chunks a state's rows lie in: 0.8 s / 12.0 s; 262 MB.
    - each chunk taken, or sliced when its rows are a run, a state: 0.5 s / 18.9 s; 242 MB.
    - one take of the whole table into state order, then slices: 0.9 s / 1.5 s; 1,752 MB.
    - a group of states an eighth of the rows, one take of its chunks, then slices (this): 1.2 s / 3.7 s, under 1 ms
      a state of under 50k rows; 305 / 482 MB.

    :param table: the table
    :ptype table: Folding
    :param rows: its rows
    :ptype rows: pyarrow.Table
    :return: each state and its rows
    :rtype: Iterator[tuple[str | None, pyarrow.Table]]
    """
    if table.scope_column is None:
        yield None, rows
        return
    values = rows.column(table.scope_column)
    distinct = pc.unique(values)
    # a distinct value each (a table's few states), never a row each: the state each value names, as a number in the
    # states' order
    named = [table.scope_of(value) for value in distinct.to_pylist()]
    states = sorted(set(named))
    number = {state: index for index, state in enumerate(states)}
    numbers = pa.array([number[state] for state in named], pa.int32())
    # each row's state number, then the row numbers in state order: a stable sort, so each state's rows stay in the
    # order the table holds them (as a filter keeps them); a null value is one of the distinct values, found as one
    of_row = pc.take(numbers, pc.index_in(values, value_set=distinct))
    order = pc.sort_indices(of_row)
    counts = pc.value_counts(of_row)
    del of_row
    held = dict(zip(counts.field("values").to_pylist(), counts.field("counts").to_pylist(), strict=True))
    sizes = [held.get(index, 0) for index in range(len(states))]
    # the row numbers as numpy over the same buffer (never copied: a row number is far below 2**63), and the row each
    # chunk of the table starts at, then its rows
    numbers_in_order = order.to_numpy(zero_copy_only=True).view(np.int64)
    batches = rows.to_batches()
    starts = np.cumsum([0, *(batch.num_rows for batch in batches)], dtype=np.int64)
    bound = -(-rows.num_rows // _STATE_GROUPS)
    first = start = 0
    while first < len(states):
        last, total = first, 0
        while last < len(states) and (last == first or total + sizes[last] <= bound):
            total += sizes[last]
            last += 1
        gathered = _gathered(rows.schema, batches, starts, numbers_in_order[start : start + total])
        at = 0
        for index in range(first, last):
            yield states[index], gathered.slice(at, sizes[index])
            at += sizes[index]
        # let the group go before the next is gathered: two held at once was 481 MB against 305 MB at 12.57M rows
        del gathered
        start += total
        first = last


def _gathered(schema: Any, batches: Sequence[Any], starts: Any, numbers: Any) -> Any:
    """a table's rows at ``numbers``, in that order, taken from only the chunks they lie in (:func:`_by_state` says
    why): the work grows with the rows and with the chunks they lie in, never with the rest of the table.

    :param schema: the table's schema
    :ptype schema: pyarrow.Schema
    :param batches: the table's chunks, in order
    :ptype batches: Sequence[pyarrow.RecordBatch]
    :param starts: the row each chunk starts at, then the table's rows
    :ptype starts: numpy.ndarray
    :param numbers: the rows taken, each once
    :ptype numbers: numpy.ndarray
    :return: the rows, one chunk a column
    :rtype: pyarrow.Table
    """
    chunk_of = np.searchsorted(starts, numbers, side="right") - 1
    touched = np.unique(chunk_of)
    lengths = starts[touched + 1] - starts[touched]
    # where each touched chunk starts once they are joined, and so each row's number in the joined chunks
    joined_at = np.cumsum(lengths) - lengths
    local = numbers - starts[chunk_of] + joined_at[np.searchsorted(touched, chunk_of)]
    return pa.Table.from_batches([batches[chunk] for chunk in touched], schema=schema).take(pa.array(local))


def column_hooks(name: str) -> ColumnHooks:
    """the module-level column hooks ``"package.module:ATTRIBUTE"`` names (:attr:`FoldedTable.computed`): its module
    imported (once a process: Python's own module table), the attribute taken.

    :param name: the name
    :ptype name: str
    :return: the hooks
    :rtype: ColumnHooks
    :raises ValueError: when the name is not ``module:attribute``, or names no column hooks
    """
    module, _, attribute = name.partition(":")
    if not module or not attribute:
        raise ValueError(f"column hooks are named 'package.module:ATTRIBUTE', not {name!r}")
    try:
        hooks = getattr(import_module(module), attribute)
    except (ImportError, AttributeError) as exc:
        raise ValueError(f"column hooks {name!r} name nothing importable: {exc}") from exc
    if not (hasattr(hooks, "computed") and callable(getattr(hooks, "compute", None))):
        raise ValueError(f"{name!r} names no column hooks (shared_copy.ColumnHooks: computed and compute)")
    found: ColumnHooks = hooks
    return found


def _as_stored(table: Folding, rows: Any) -> Any:
    """one state's rows (the fold's columns, in key order) as the consumer's copy holds them (:attr:`FoldedTable.store`):
    each store column taken from the rows and cast to its type, a whole column at a time (Arrow kernels), a computed one
    computed by the copy's own hook over the state's rows whole (:attr:`FoldedTable.computed`), the row epoch null (not
    known exact, 2026-12-05). In the fold's worker.

    **No row marked gone** reaches it, and none can: a full's rows are the fold's of the delta files and of the L3
    rebuild alone. A delta file's delete is a delete marker (``delta_files._DELETED_COLUMN``) the fold applies as a
    delete, never a row; every write of a stamped table's row stamps it live (``SchemaBackedCollection``'s stamped
    write sets ``gone`` false); the rebuild reads live rows only (``keyset_arrow_pages(table=...)``,
    ``keyset._live_conditions``). A row that says otherwise is refused here, never dropped: its absence from the store
    would hide a fold that kept a deleted row.

    :raises ValueError: for a row marked gone, a store column neither the rows hold nor the hook computes, a value its
        store type cannot hold (an overflow: the write fails, never converts by another way), or a hook giving back
        other rows
    """
    store = table.store
    assert store is not None  # noqa: S101 -- asked only of a table of a store schema
    if GONE_COLUMN in rows.column_names and pc.any(pc.fill_null(rows.column(GONE_COLUMN), False)).as_py():
        raise ValueError(f"{table.name}: a full's part holds a row marked {GONE_COLUMN}: a deleted row the fold kept")
    hooks = None if table.computed is None else column_hooks(table.computed)
    computed = frozenset(hooks.computed.get(table.name, ())) if hooks is not None else frozenset()
    columns: list[Any] = []
    for field in store:
        if field.name == EPOCH_COLUMN:
            # Why (2026-12-05): a copy holding the row epoch compares a file row with the held row by it (the owner's
            # ruling that the copy keeps it), and the fold's epoch is not known exact: it kept a key's first epoch
            # when a later file rewrote the row until 2026-12-05, and a part carries its rows forward. Written null,
            # "of an unknown version", until a part can say its epochs are exact; the copy takes the piece as it is
            # (shared_copy._store_part_file takes no store file holding an epoch). The fold's own file keeps its epochs
            columns.append(pa.nulls(rows.num_rows, field.type))
        elif field.name in rows.column_names:
            try:
                columns.append(pc.cast(rows.column(field.name), field.type))
            except (pa.ArrowInvalid, pa.ArrowNotImplementedError) as exc:
                raise ValueError(
                    f"{table.name}: column {field.name!r} does not cast to the store's {field.type}: {exc}"
                ) from exc
        elif field.name in computed:
            columns.append(pa.nulls(rows.num_rows, field.type))  # null until computed, as a copy's rows page is
        else:
            raise ValueError(f"{table.name}: the store's column {field.name!r} is neither held nor computed")
    held = pa.Table.from_arrays(columns, schema=store)
    if not computed:
        return held
    assert hooks is not None  # noqa: S101 -- computed names columns only with hooks
    key = list(table.key)
    scope_column = table.scope_column
    assert scope_column is not None  # noqa: S101 -- a store schema's table is scoped (FoldedTable)
    view = AppliedTables(
        root="",
        version=None,
        rows=frozen([(table.name, held)]),
        deleted=frozen([(table.name, held.select(key).slice(0, 0))]),
        parts=EMPTY,
        whole=frozenset([table.name]),
        touched=None,
        rules=frozen([(table.name, PartRule(table.name, tuple(key), scope_column=scope_column))]),
        schemas=frozen([(table.name, store)]),
    )
    made = hooks.compute(table.name, view)
    if made.held is not None and made.held.num_rows:
        raise ValueError(f"{table.name}: computed columns over a whole state gave back held rows: there are none")
    return made.rows.select(store.names).cast(store)


def fold_round(
    root: str,
    term: int,
    tables: tuple[tuple[Any, ...], ...],
    committed: tuple[tuple[str, str, str], ...],
    pending: tuple[_Share, ...],
    reused: tuple[str, ...],
    doomed: tuple[str, ...],
    orphans: tuple[str, ...],
    fresh: tuple[str, ...],
    retention: DeltaRetention,
    below: int | None,
    outside: tuple[tuple[str, tuple[str, ...]], ...],
    forced: tuple[tuple[str, tuple[str, ...]], ...] = (),
    pinned: tuple[str, ...] | None = (),
    ranging: tuple[tuple[str, tuple[str, ...]], ...] = (),
    asked_at: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (),
    only_asked: bool = False,
    holding: int | None = None,
    gate: tuple[int, tuple[tuple[str, int], ...], tuple[str, ...]] | None = None,
    *,
    fold_step: Callable[[Path, Folding, str | None, FullPart | None, Sequence[_Share]], tuple[FullPart, str]]
    | None = None,
) -> tuple[Any, ...]:
    """one round of folds, in a worker process: note the commits' files, fold each state due, publish, delete the
    fulls' old files, and the covered delta files when ``retention`` is ``"delete"``.

    A state a copy asked for (``forced``, :meth:`DeltaFolds.fold_states`) is folded whatever its share of its part, and
    its part is marked current to the table's version once nothing of it is left unfolded and no file of the table is
    outside the round (:func:`_current_parts`); unless the full the round reads already answers the ask at its bar
    (``asked_at``, :func:`_unmet_asks`): then it is left to decision 10 like any state. With ``only_asked`` (the
    owner's asked round, 0.96.6) only the asked states fold: a state due but not asked keeps its shares, unfolded and
    listed open, for the ordinary round right after.

    Plain data in and out (:mod:`~threetears.core.process_workers`): names, versions and counts, never rows.

    :param root: the delta files' root
    :ptype root: str
    :param term: the writer's term
    :ptype term: int
    :param tables: each folded table, :meth:`FoldedTable.plain`
    :ptype tables: tuple
    :param committed: each new commit's (table, delta file, generation token), in commit order
    :ptype committed: tuple
    :param pending: each (delta file, state) share not folded yet, from the round before
    :ptype pending: tuple
    :param reused: the delta files named as parts, kept until no manifest in use names them
    :ptype reused: tuple[str, ...]
    :param doomed: covered delta files a round before could not delete
    :ptype doomed: tuple[str, ...]
    :param orphans: the files the writer saved whose commit did not land (:data:`~threetears.core.collections.
        delta_files.OWN_DELTA_SAVES`): swept by name unless a record or a full names them, nothing else
    :ptype orphans: tuple[str, ...]
    :param fresh: tables owed a rebuild (reset or recreated): their files are kept, never folded onto the old parts
    :ptype fresh: tuple[str, ...]
    :param retention: ``"keep"``: no delta file is deleted (decision 51), so none is remembered as reused or doomed
        and an orphan's temporary file alone is swept; ``"delete"``: covered deltas go after the publish
    :ptype retention: DeltaRetention
    :param below: the version below which the full claims every delta file folded but those open
        (:meth:`DeltaFolds._folded_below`, decision 53); None claims nothing
    :ptype below: int | None
    :param outside: each table's open files no round carries (:meth:`DeltaFolds._outside_round`); the shares left
        unfolded after this round are open too
    :ptype outside: tuple
    :param forced: each table's states a copy asked to be folded now (:meth:`DeltaFolds.fold_states`), as scopes
    :ptype forced: tuple
    :param pinned: the full manifests live copies read now (``CopyPositions.pinned_fulls``), read by the owner before
        this round: every file one names is kept; None (the beats could not be read) deletes no file of the fulls
    :ptype pinned: tuple[str, ...] | None
    :param ranging: each table's states copies asked to be cut by run (:meth:`DeltaFolds.range_part`, decision 57), as
        scopes: a state not folded this round whose part is not cut by run is rewritten cut by run, its rows and
        version as they are (:func:`_ranged_part`); one that cannot be cut is answered back as folded ``unranged``,
        never published
    :ptype ranging: tuple
    :param asked_at: each table's asked states that carry a bar (a copy's wait's generation), and the bar; an asked
        state not named here is folded whatever the full holds
    :ptype asked_at: tuple
    :param only_asked: fold the asked states alone, whatever else is due
    :ptype only_asked: bool
    :param holding: the writer's holding of the write lease (decision 61): its publish and clean-up are refused once a
        later holding claimed the volume, at this term or past it; None fences by term alone, as before
    :ptype holding: int | None
    :param gate: a commit-gated fold's ``(floor, each scope's bound, the tables whose parts count)``
        (:meth:`DeltaFolds._gate`): a state's share above its scope's bound, and every later share of the state, is
        left unfolded and listed open (:func:`_waiting_shares`), and each table published says whether its parts were
        built under the rule (``FullTable.commit_gated``); None folds every share, as before, and publishes no table
        gated it folded
    :ptype gate: tuple | None
    :param fold_step: folds one due state into its new part (``root, table, scope, part, shares``) and says how
        (``"written"`` or ``"reused"``); None, as every caller in this package passes, is the round's own fold. It
        exists so a test can fold a state of a hand-built full whose files are not on the volume, and see what the
        round does with the part it gets back, without reaching a private
    :ptype fold_step: Callable | None
    :return: ``(pending, reused, doomed, outcome, folded, deleted, swept, manifest, pid, renewed, full_bytes,
        parts_lost, missing)``: the state for the next round, the round's outcome (:data:`_ROUNDS`), each state folded as
        ``(table, scope, how, rows)``, the files deleted, the orphans swept (by name), the manifest published (or the
        current one), this worker's process id, each table a commit of another incarnation than its full's was told of
        (its log lost: rebuilt, never folded), each committed or folded table's ``(table, bytes of its current full's
        parts)`` from the sizes the round already took (:data:`_VOLUME_BYTES`), and each part the current full names
        whose file is gone as ``(table, scope, file)`` (:func:`_part_bytes`): its table left out of the round, its
        shares kept, for the writer's recovery by key; and, for a round fenced through a file its read found gone
        (:func:`_fenced_on_missing`), that file, else ``""``
    :rtype: tuple
    """
    base = Path(root)
    config = {plain[0]: Folding.of(plain) for plain in tables}
    current = current_full_manifest(base)
    shares = list(pending)
    # each part the current full names whose file the volume no longer has, as (table, scope, file), met by the stats
    # this round takes anyway (_part_bytes): its table is left out of the round, its shares kept, and handed back to
    # the writer for the recovery by key (DeltaFolds._parts_lost). Why: one such part failed every round, for every
    # table, for ever (cobalt dev 2026-12-11)
    lost: list[tuple[str, str | None, str]] = []
    # each committed table's full's bytes, from the part sizes its shares are measured against: the volume gauge's
    full_bytes: dict[str, int] = {}
    renewed: tuple[str, ...] = ()

    def answer(
        outcome: str,
        manifest: str,
        *,
        folded: Sequence[Any] = (),
        deleted: int = 0,
        swept: Sequence[str] = (),
        missing: str = "",
    ) -> tuple[Any, ...]:
        return (
            tuple(shares),
            reused,
            doomed,
            outcome,
            tuple(folded),
            deleted,
            tuple(swept),
            manifest,
            os.getpid(),
            renewed,
            tuple(sorted(full_bytes.items())),
            # a stale writer's round recovers nothing: the later writer's rounds meet the part themselves
            () if outcome == "stale" else tuple(sorted(set(lost), key=str)),
            missing,
        )

    # a commit's delta file is read (its shares) before the term check below: a let-go writer's commit the next holder
    # already folded and deleted (its covered delta files, retention "delete") is met here gone. The fenced round's rule
    # (_fenced_on_missing) as for the folds' reads below: the shares read so far are kept, a file gone has none
    try:
        for table, file, token in committed:
            # a cleared prefix reaches the states the full holds of the table, each counted at its part's size
            held = current.tables.get(table) if current is not None else None
            # a part's fold bytes: a stat of an old-form part's whole file, a pieces-2 part's side bytes from its
            # manifest
            sizes = (
                {part.scope: _part_bytes(base, table, part, lost) for part in held.parts} if held is not None else {}
            )
            if held is not None:
                full_bytes[table] = sum(sizes.values()) + sum(_stored_beside(base, part) for part in held.parts)
            shares.extend(_shares(base, config[table], file, token, sizes))
    except FileNotFoundError as error:
        fenced = _fenced_on_missing(base, term, holding, error)
        if fenced is None:
            raise  # no later writer's full: a commit's file gone under the writer's own full fails the round as before
        return answer("stale", fenced[0], missing=fenced[1])
    if current is None:
        return answer("no_full", "")
    if current.term > term:
        return answer("stale", current.name)
    # a share a part is already current to was folded before the writer restarted (its files re-learned from the
    # epoch log, decision 24): dropped, and a file left with no share deleted with the round's covered files
    named = {share[2] for share in shares}
    shares = [share for share in shares if not _folded_in(current, share)]
    deletes = retention == "delete"
    # kept (decision 51): nothing is remembered to delete, so reused and doomed stay empty, never growing a round
    doomed = tuple(sorted(set(doomed) | (named - {share[2] for share in shares} - current.files()))) if deletes else ()
    renewed = tuple(
        sorted(
            {
                share[0]
                for share in shares
                if share[0] in current.tables
                and share[0] not in fresh
                and not _one_incarnation(current.tables[share[0]].version, share[3])
            }
        )
    )
    # a delta a full names as a part is kept until no manifest in use names it, then deleted: a writer that started
    # after the publish that named it learns it here, from the manifest
    reused = (
        tuple(sorted(set(reused) | {file for file in current.files() if not file.startswith(_FULLS_PREFIX)}))
        if deletes
        else ()
    )
    # a share whose write has not committed its state waits, and every later share of the state behind it (module
    # docstring, "A share folds only once its write committed the state"): unfolded, so listed open below
    waiting = _waiting_shares(shares, gate[0], dict(gate[1])) if gate is not None else frozenset()
    by_state: dict[tuple[str, str | None], list[_Share]] = {}
    for share in shares:
        if share[0] in current.tables and share[0] not in fresh and share[0] not in renewed and share not in waiting:
            by_state.setdefault((share[0], share[1]), []).append(share)
    # each state's part bytes (decision 10's measure), taken before any state folds, so a part gone leaves its whole
    # table out of the round (its shares kept, unfolded) before any of its states moved: never half a table folded
    held_of: dict[tuple[str, str | None], int] = {}
    for table, scope in by_state:
        part = next((p for p in current.tables[table].parts if p.scope == scope), None)
        held_of[(table, scope)] = _part_bytes(base, table, part, lost) if part is not None else 0
    gone = frozenset(table for table, _, _ in lost)
    by_state = {state: state_shares for state, state_shares in by_state.items() if state[0] not in gone}
    # the tables this round leaves as they are: owed a rebuild, a recovery, or (a part gone) a recovery handed back
    owed = frozenset({*fresh, *renewed, *gone})
    tables_now = dict(current.tables)
    outside_of = dict(outside)
    # an ask the full read above already answers is left out (0.96.6): asked again while a round folded the same
    # states, it would rewrite them a second time for no one (run 15: 473 s of a 686 s round, _unmet_asks)
    forced_of = _unmet_asks(current, forced, asked_at, shares)
    folded: list[tuple[str, str | None, str, int]] = []
    folded_shares: set[_Share] = set()
    named_parts: list[str] = []
    unranged: list[tuple[str, str | None, str, int]] = []
    # a file the round reads gone while it folds is a later writer's clean-up when a later writer's full is now
    # current: the fenced round, answered "stale" as the term check above and the publish below answer it, never a
    # failure (_fenced_by). WHY (dev replay, two pods, 2026-12-11): four ERRORs in 40 minutes, each a let-go writer's
    # round of term N that read the current full (its own) before the next holder's first publish of term N+1, then
    # opened a part that holder's fold had replaced and deleted ("deleted" 52 to 379 a round): FileNotFoundError,
    # counted failed, retried 1 s later only to meet the term check. The term is checked at the round's start and its
    # publish, never between, and no read in between is fenced (pinned fulls hold what copies read, not a let-go
    # writer's round). Judged only after the read failed: nothing more is read on the normal path
    try:
        for (table, scope), state_shares in by_state.items():
            entry = tables_now[table]
            part = next((p for p in entry.parts if p.scope == scope), None)
            # decision 10 against the part's fold bytes: an old-form part's whole file (a stat), a pieces-2 part's side
            # bytes from its manifest, the same number its whole file would have, nothing on the volume read (order 8d)
            held_bytes = held_of[(table, scope)]
            due = sum(share[4] for share in state_shares) * _DUE_OF >= held_bytes * _DUE_AT
            asked = forced_of.get(table, frozenset())
            was_asked = scope in asked or _EVERY_STATE in asked
            if not was_asked and (only_asked or not due):
                continue
            new_part, how = (_fold_state if fold_step is None else fold_step)(
                base, config[table], scope, part, state_shares
            )
            if how == "reused":
                named_parts.append(new_part.whole_file)
            tables_now[table] = FullTable(
                version=_newest(table, [entry.version, new_part.version]),
                parts=tuple(p for p in entry.parts if p.scope != scope) + (new_part,),
                # judged against the floor the round leaves, before the publish (FullTable.kept_data_mark)
                data_mark=entry.data_mark,
            )
            folded.append((table, scope, how, new_part.rows))
            folded_shares.update(state_shares)
        # each part a copy asked to be cut by run that is not cut by run after this round's folds: its rows rewritten
        # cut by run beside it, published with the round's manifest. Why here: the round is the one publisher, in the
        # worker process, under the writer's term. A state folded this round is judged by the part the fold left: one
        # written is cut already, but one reused (the delta file named as the part, _fold_state) has no pieces and is
        # cut here. Every ask is answered back (:data:`_ASK_ANSWERS`): cut, unranged, or skipped with why, so none is
        # dropped unsaid
        for table, scopes in ranging:
            skip = (
                _SKIPPED_NOT_FOLDED
                if table not in config
                else _SKIPPED_NO_TABLE
                if table not in tables_now
                else _SKIPPED_REBUILD_OWED
                if table in owed
                else None
            )
            for scope in scopes:
                if skip is not None:
                    unranged.append((table, scope, skip, 0))
                    continue
                entry = tables_now[table]
                part = next((p for p in entry.parts if p.scope == scope), None)
                if part is None:
                    unranged.append((table, scope, _SKIPPED_NO_PART, 0))
                    continue
                if part.cut_by_run:
                    unranged.append((table, scope, _CUT_ALREADY, part.rows))
                    continue
                cut = _ranged_part(base, config[table], part)
                if cut is None:
                    unranged.append((table, scope, _UNRANGED, part.rows))
                    continue
                tables_now[table] = replace(entry, parts=tuple(p if p.scope != scope else cut for p in entry.parts))
                folded.append((table, scope, _RANGED, cut.rows))
    except FileNotFoundError as error:
        fenced = _fenced_on_missing(base, term, holding, error)
        if fenced is None:
            raise  # no later writer's full: a file gone under the writer's own full is the failure it always was
        # the writer logs it as every stale round, the later full and the missing file named (DeltaFolds._took)
        return answer("stale", fenced[0], missing=fenced[1])
    unfolded = [share for share in shares if share not in folded_shares]
    reach = {
        table: _outside_reach(base, config[table], files, current.tables[table])
        for table, files in outside_of.items()
        if files and table in forced_of and table in config and table in current.tables
    }
    moved = _current_parts(tables_now, forced_of, shares, unfolded, reach, skip=owed)
    anchored = _anchor_partless(base, config, tables_now, unfolded, owed)
    if not folded and not moved and not anchored:
        # an orphan is no file a share, a part or the full names: swept by name, as after a publish
        unnamed = {share[2] for share in shares} | set(reused) | set(doomed) | current.files()
        return answer(
            "nothing_due",
            current.name,
            folded=unranged,
            swept=sweep_orphan_delta_files(base, orphans=orphans, named=unnamed, retention=retention),
        )
    # each table's coverage (decision 53): every file below ``below`` folded but the shares left and the files no round
    # carries. A table owed a rebuild or a recovery keeps the coverage it had: its files are not folded, and its
    # recovery reads by that coverage
    folded_tables = {table for table, _, _, _ in folded}
    # each table's commit records in the round (function-local): a floor that is one of them is a record of the table
    records: dict[str, set[str]] = {}
    for share in shares:
        records.setdefault(share[0], set()).add(share[3])
    for name, entry in list(tables_now.items()):
        if name in config and name not in owed:
            tables_now[name] = replace(
                entry.covered_as(
                    folded_below=below,
                    open_files={*outside_of.get(name, ()), *(share[2] for share in unfolded if share[0] == name)},
                ),
                commit_gated=_gated_entry(
                    current.tables[name].commit_gated if name in current.tables else False,
                    gated=gate is not None and config[name].scope_column is not None,
                    vouched=gate is not None and name in gate[2],
                    folded=name in folded_tables,
                ),
                data_mark=entry.kept_data_mark(name, records.get(name, set())),
            )
    try:
        published = publish_full_manifest(base, term=term, tables=tables_now, holding=holding)
    except StaleTermError:
        # another writer published a later term, or a later holding claimed the volume (its message says which),
        # since this round read the current full: its parts are orphans the current writer's next round deletes
        return answer("stale", current.name)
    shares = unfolded
    left = {share[2] for share in shares}
    covered = {share[2] for share in folded_shares} - left
    kept_reused = set(reused) | set(named_parts) if deletes else set()
    # only the fulls' own old manifests and parts go here: a delta file never (kept, decision 51; deleting, the owner
    # deletes each covered one once every copy is past it, reading the copies' beats right before, decision 54)
    listed = deletable_full_files(base, pinned=pinned, term=term, holding=holding)
    deleted: set[str] = set()
    for file in listed:
        try:
            (base / file).unlink(missing_ok=True)
        except OSError as error:  # NOSILENT: logged; the file is listed again by the next round
            log.warning(
                "a file the full no longer names could not be deleted",
                extra={"extra_data": {"file": file, "error": repr(error)}},
            )
            continue
        deleted.add(file)
    reused = tuple(sorted(kept_reused - deleted))
    doomed = tuple(sorted((covered | set(doomed)) - deleted - kept_reused)) if deletes else ()
    named = left | set(reused) | set(doomed) | published.files()
    swept = sweep_orphan_delta_files(base, orphans=orphans, named=named, retention=retention)
    # the folded tables' new fulls: the parts it wrote and kept, sized once each here in the worker
    full_bytes.update(_full_bytes(base, published, {table for table, _, _, _ in folded}))
    return answer("folded", published.name, folded=[*folded, *unranged], deleted=len(deleted), swept=swept)


def _anchor_partless(
    base: Path,
    config: Mapping[str, Folding],
    tables: dict[str, FullTable],
    unfolded: Sequence[_Share],
    owed: Collection[str],
) -> int:
    """give each state with no part an empty part just before its first share left unfolded, when the table's
    version (which a state with no part is read at: it holds no rows there) has reached that share; edits ``tables``
    in place (function-local to the round). A copy walks the log from the full's floor, its parts' oldest version, so
    a state read at the table's version would never be walked from before its unfolded share, and the next round would
    drop the share as folded (:func:`_folded_in`): its rows lost to every full and every copy started from one.

    WHY (2026-12-13, the commit gate): a state's first write still open, or dead, leaves its share waiting while other
    states fold past it and move the table's version (a new state's first update dying part way). The same held for a
    state with no part left unfolded by an asked round (``only_asked``).

    :param base: the delta files' root
    :ptype base: Path
    :param config: each folded table
    :ptype config: Mapping[str, Folding]
    :param tables: each table's entry, edited in place
    :ptype tables: dict[str, FullTable]
    :param unfolded: the shares left after the round, in commit order
    :ptype unfolded: Sequence[_Share]
    :param owed: tables owed a rebuild or a recovery: left as they are
    :ptype owed: Collection[str]
    :return: how many states were given an empty part
    :rtype: int
    """
    first: dict[tuple[str, str], _Share] = {}
    for share in unfolded:
        if share[1] is not None and share[0] in tables and share[0] in config and share[0] not in owed:
            first.setdefault((share[0], share[1]), share)
    anchored = 0
    for (table, scope), share in first.items():
        entry = tables[table]
        held, mine = split_generation_token(entry.version), split_generation_token(share[3])
        if any(part.scope == scope for part in entry.parts) or held is None or mine is None:
            continue
        if held[0] != mine[0] or held[1] < mine[1]:
            continue  # the state is read at a version before its share, or across a reset (the rebuild's)
        empty = _empty_part(base, config[table], scope, share[2], f"{mine[0]}:{mine[1] - 1}")
        tables[table] = replace(entry, parts=(*entry.parts, empty))
        anchored += 1
    return anchored


def _empty_part(root: Path, table: Folding, scope: str, file: str, version: str) -> FullPart:
    """a state's part holding no rows, current to ``version``, in the columns of ``file`` (a delta of the table) as a
    fold writes them (:func:`_fold_state`).

    :param root: the delta files' root
    :ptype root: Path
    :param table: the table
    :ptype table: Folding
    :param scope: the state
    :ptype scope: str
    :param file: a delta file of the table, whose columns' types the part takes
    :ptype file: str
    :param version: the generation the part is current to
    :ptype version: str
    :return: the part
    :rtype: FullPart
    """
    delta = _read_round_delta(root, file)
    schema = pa.schema([delta.schema.field(name).with_nullable(True) for name in table.columns])
    return write_full_part(
        root,
        table.name,
        scope,
        schema.empty_table(),
        version,
        key=table.key,
        scope_column=table.scope_column,
        runs=table.runs,
        stored=table.stored,
    )


def _waiting_shares(shares: Sequence[_Share], floor: int, bounds: Mapping[str, int]) -> frozenset[_Share]:
    """the shares a commit-gated fold leaves unfolded: a state's first share written by a version above its scope's
    bound (``bounds``, else ``floor``), and every later share of the state, in the order given (commit order), since a
    part folds its shares in order. A share of a table with no scope, or of a file of the older, unversioned name, never
    waits. Function-local sets; plain data in and out.

    :param shares: the shares, in commit order
    :ptype shares: Sequence[_Share]
    :param floor: the bound of a scope ``bounds`` does not name
    :ptype floor: int
    :param bounds: each scope's committed bound
    :ptype bounds: Mapping[str, int]
    :return: the shares that wait
    :rtype: frozenset[_Share]
    """
    blocked: set[tuple[str, str]] = set()
    waiting: set[_Share] = set()
    for share in shares:
        scope = share[1]
        if scope is None:
            continue
        if (share[0], scope) not in blocked:
            version = delta_file_version(share[2])
            if version is None or version <= bounds.get(scope, floor):
                continue
            blocked.add((share[0], scope))
        waiting.add(share)
    return frozenset(waiting)


def _gated_entry(was: bool, *, gated: bool, vouched: bool, folded: bool) -> bool:
    """whether a table a round publishes was built under the rule (``FullTable.commit_gated``): by a gated fold, when
    it already was or its parts count now (:attr:`DeltaFolds._unvouched` empty); by a fold not gated, only when it
    already was and this round folded nothing of it.

    :param was: the table's flag in the full the round read
    :ptype was: bool
    :param gated: whether the round's fold is gated and the table has a scope
    :ptype gated: bool
    :param vouched: whether the fold's start (and the commits told since) found none of its scopes held
    :ptype vouched: bool
    :param folded: whether the round folded a state of it
    :ptype folded: bool
    :return: the flag
    :rtype: bool
    """
    if gated:
        return was or vouched
    return was and not folded


def _fenced_by(base: Path, term: int, holding: int | None) -> FullManifest | None:
    """the later writer's full now current, when a fold round of ``(term, holding)`` is fenced by it: of a higher term,
    or of a later holding at this term (decision 61); None when the current full is this writer's own or older. Read
    only after one of the round's reads failed (:func:`fold_round`): the one read of the manifests the round's start
    takes, by name, never a listing of parts.

    :param base: the delta files' root
    :ptype base: Path
    :param term: the round's term
    :ptype term: int
    :param holding: the round's holding of the write lease; None fences by term alone
    :ptype holding: int | None
    :return: the later full, or None
    :rtype: FullManifest | None
    """
    current = current_full_manifest(base)
    later = current is not None and (
        current.term > term
        or (holding is not None and current.holding is not None and current.term == term and current.holding > holding)
    )
    return current if later else None


def _fenced_on_missing(base: Path, term: int, holding: int | None, error: FileNotFoundError) -> tuple[str, str] | None:
    """the fenced answer of a worker round (fold, rebuild, recovery) of ``(term, holding)`` whose read found a file
    gone: the later writer's full now current (:func:`_fenced_by`) and the file the read missed, for the round's stale
    warning; None when no later writer's full is current, and the round raises ``error`` as it always did.

    Why one rule for every round: each checks the term at its start and at its publish, never between, and a let-go
    writer's read between can meet a file the next holder replaced and deleted (a full's part, a commit's covered delta
    file) or cleared (a rebuild's rows under ``.fulls/rebuild``). Read only after the read failed: the normal path
    reads nothing more.

    :param base: the delta files' root
    :ptype base: Path
    :param term: the round's term
    :ptype term: int
    :param holding: the round's holding of the write lease; None fences by term alone
    :ptype holding: int | None
    :param error: the read's failure
    :ptype error: FileNotFoundError
    :return: ``(the later full's name, the missing file)``, or None
    :rtype: tuple[str, str] | None
    """
    later = _fenced_by(base, term, holding)
    # pyarrow's open of a gone file names it in its message alone; the os's names it as ``filename``
    missing = str(error.filename) if error.filename is not None else str(error)
    return (later.name, missing) if later is not None else None


def _named_missing(missing: str) -> dict[str, str]:
    """what a stale round's warning adds when the round was fenced through a file its read found gone
    (:func:`_fenced_on_missing`): that file; nothing for a round fenced at its term check or its publish.

    :param missing: the round's answered missing file, ``""`` for none
    :ptype missing: str
    :return: the warning's extra fields
    :rtype: dict[str, str]
    """
    return {"missing": missing} if missing else {}


def _outside_reach(base: Path, table: Folding, files: Sequence[str], entry: FullTable) -> frozenset[str] | None:
    """the states ``files``, a table's files outside the round (:meth:`DeltaFolds._outside_round`), reach, as a round
    would share them (:func:`_shares`: their rows' states, and each prefix they clear); None when that is not known: a
    file not on the volume (a save not yet renamed to its name) or unreadable, or a table with no scope. Read in the
    worker, only for a table a part of which is asked to be marked current.

    :param base: the delta files' root
    :ptype base: Path
    :param table: the table
    :ptype table: Folding
    :param files: the files, under the root
    :ptype files: Sequence[str]
    :param entry: the table's entry in the current full: the states a prefix with no scope column reaches
    :ptype entry: FullTable
    :return: the states, as scopes, or None
    :rtype: frozenset[str] | None
    """
    held = {part.scope: 1 for part in entry.parts}
    reached: set[str] = set()
    for file in files:
        try:
            shares = _shares(base, table, file, "", held)
        except Exception as error:  # prawduct:allow prawduct/broad-except -- a file whose states cannot be read reaches every state: no part is marked past it, the rule before (contained)
            contain(
                error,
                log=log,
                what="a delta file outside the fold's round could not be read for its states: no part of its table is "
                "marked current past it",
                extra={"table": table.name, "file": file},
            )
            return None
        for share in shares:
            if share[1] is None:
                return None
            reached.add(share[1])
    return frozenset(reached)


def _unmet_asks(
    current: FullManifest,
    forced: Sequence[tuple[str, Sequence[str]]],
    asked_at: Sequence[tuple[str, Sequence[tuple[str, str]]]],
    shares: Sequence[_Share],
) -> dict[str, frozenset[str]]:
    """each table's asked states the current full does not already answer (0.96.6, :meth:`DeltaFolds.fold_states`):
    a state asked with no bar always; one asked with a bar unless :func:`_ask_met`. Function-local to the round.

    :param current: the full the round read
    :ptype current: FullManifest
    :param forced: each table's asked states, as scopes
    :ptype forced: Sequence
    :param asked_at: each table's asked states with a bar, and the bar
    :ptype asked_at: Sequence
    :param shares: the shares the round carries, the full's own already left out: the changes told it does not hold
    :ptype shares: Sequence
    :return: each table's states the round folds whatever their share
    :rtype: dict[str, frozenset[str]]
    """
    bar_of = {(table, scope): at for table, held in asked_at for scope, at in held}
    unmet: dict[str, frozenset[str]] = {}
    for table, scopes in forced:
        entry = current.tables.get(table)
        # what a fold of the ask would mark its part current to (_current_parts): the table's version, or a newer
        # change of it told
        told = (entry.version, *(share[3] for share in shares if share[0] == table)) if entry is not None else ()
        kept = frozenset(
            scope
            for scope in scopes
            if entry is None or not _ask_met(entry, scope, bar_of.get((table, scope), ""), told)
        )
        if kept:
            unmet[table] = kept
    return unmet


def _ask_met(entry: FullTable, scope: str, at: str, told: Sequence[str]) -> bool:
    """whether the full's ``entry`` already answers an ask for ``scope`` at ``at``: its part (the table's version for
    a state with no part; every part and the table's for :data:`_EVERY_STATE`, the floor a copy judges the table's
    full by) is past ``at``, or at ``at`` with neither the table's version nor a change of it told past it.

    Why not "at or past" alone: a copy whose wait is not inclusive (a slice stage past its bound,
    ``CopyFollower._wait_for_reload`` with no token) needs a full past its bar, and the fold marks an asked part current
    to the table's version or its newest change told, whichever is newer (:func:`_current_parts`): with either past
    the bar, folding the ask moves the part past it, and leaving it out would leave that copy waiting. With neither, a
    fold would leave the part where it is, so leaving the ask out loses nothing. An empty bar, or one no count orders
    against the full's, is never met.

    :param entry: the table's entry in the current full
    :ptype entry: FullTable
    :param scope: the state asked, as a scope, or :data:`_EVERY_STATE`
    :ptype scope: str
    :param at: the ask's bar
    :ptype at: str
    :param told: the table's version in the full and the generations of its changes told and not yet in the full
    :ptype told: Sequence[str]
    :return: whether it is met
    :rtype: bool
    """
    asked = split_generation_token(at) if at else None
    if asked is None:
        return False
    if scope == _EVERY_STATE:
        versions = [entry.version, *(part.version for part in entry.parts)]
    else:
        part = next((p for p in entry.parts if p.scope == scope), None)
        versions = [part.version if part is not None else entry.version]
    for version in versions:
        held = split_generation_token(version)
        if held is None or held[0] != asked[0] or held[1] < asked[1]:
            return False
        if held[1] == asked[1] and any(not _counted_by(token, held) for token in told):
            return False
    return True


def _counted_by(token: str, held: tuple[str, int]) -> bool:
    """whether ``token`` is of ``held``'s incarnation and at or before its count (one that is not orders past it).

    :param token: a generation token
    :ptype token: str
    :param held: an (incarnation, count)
    :ptype held: tuple[str, int]
    :return: whether it is
    :rtype: bool
    """
    parsed = split_generation_token(token)
    return parsed is not None and parsed[0] == held[0] and parsed[1] <= held[1]


def _floor_holds(entry: FullTable, token: str) -> bool:
    """whether ``entry``'s floor (:meth:`~threetears.core.collections.volume_fulls.FullTable.floor`) is at or past
    ``token``, of one incarnation: the full holds every record of its table through it.

    :param entry: a table's entry in a full
    :ptype entry: FullTable
    :param token: a record's generation token
    :ptype token: str
    :return: whether it holds it
    :rtype: bool
    """
    floor = entry.floor()
    return floor is not None and _counted_by(token, floor)


def _current_parts(
    tables: dict[str, FullTable],
    forced: Mapping[str, frozenset[str]],
    shares: Sequence[_Share],
    unfolded: Sequence[_Share],
    outside: Mapping[str, frozenset[str] | None],
    *,
    skip: Collection[str],
) -> int:
    """mark each part a copy asked for (``forced``) current to the newest change of its table the fold was told, in
    ``tables`` (function-local to the round): a state with no share left unfolded holds every change of it told up to
    then, every other state's change told being of another state. Never a state a file outside the round reaches (a
    commit not yet ended, a file waiting to be confirmed, :func:`_outside_reach`), as for a share left unfolded; never
    any state of a table whose such file's states are not known. The copy asks again at its next look.

    WHY by state (2026-12-03): the whole table was left while any such file was open, so one long open file
    (a failed load's, waiting to be confirmed) kept every other state's part at its version, and the quiet pass's
    refold could not move them: the table's floor aged past the log's retention, and a recovery by key was owed.

    Why (0.96.1, cobalt prod 2026-12-01): a part keeps the version of its state's newest change folded, so a state no
    load wrote lately kept lsf_county_projections' oldest version below the bar of a copy past its held cap, and its
    wait for the full never ended (``CopyFollower._held_past_cap``).

    :param tables: each table's entry, edited in place
    :ptype tables: dict[str, FullTable]
    :param forced: each table's states asked for
    :ptype forced: Mapping[str, frozenset[str]]
    :param shares: every share the round carried, folded or not: the changes told
    :ptype shares: Sequence
    :param unfolded: the shares left after the round
    :ptype unfolded: Sequence
    :param outside: each table's files no round carries
    :ptype outside: Mapping[str, Sequence[str]]
    :param skip: tables owed a rebuild or a recovery: left as they are
    :ptype skip: Collection[str]
    :return: how many parts moved
    :rtype: int
    """
    moved = 0
    for table, states in forced.items():
        entry = tables.get(table)
        if entry is None or table in skip or (table in outside and outside[table] is None):
            continue
        left = {share[1] for share in unfolded if share[0] == table} | (outside.get(table) or frozenset())
        told = _newest(table, [entry.version, *(share[3] for share in shares if share[0] == table)])
        head = split_generation_token(told)
        parts: list[FullPart] = []
        for part in entry.parts:
            at = split_generation_token(part.version)
            if (
                (part.scope in states or _EVERY_STATE in states)
                and part.scope not in left
                and head is not None
                and at is not None
                and at[0] == head[0]
                and at[1] < head[1]
            ):
                parts.append(replace(part, version=told))
                moved += 1
            else:
                parts.append(part)
        tables[table] = replace(entry, parts=tuple(parts))
    return moved


def _full_bytes(base: Path, manifest: FullManifest, tables: Collection[str]) -> tuple[tuple[str, int], ...]:
    """each of ``tables``' bytes in ``manifest``: the sizes of the parts it names, in a worker process (never the loop):
    an old-form part's whole file (a stat), a pieces-2 part's side and store pieces from its manifest (no stat). A part
    already gone (a later round's delete) counts as nothing.

    :param base: the delta files' root
    :ptype base: Path
    :param manifest: the full
    :ptype manifest: FullManifest
    :param tables: the tables to size
    :ptype tables: Collection[str]
    :return: each table held as ``(table, bytes)``
    :rtype: tuple[tuple[str, int], ...]
    """
    sized: list[tuple[str, int]] = []
    for table in sorted(tables):
        entry = manifest.tables.get(table)
        if entry is None:
            continue
        total = 0
        for part in entry.parts:
            try:
                total += part.fold_bytes(base) + _stored_beside(base, part)
            except FileNotFoundError:  # NOSILENT: a part a later round deleted holds no bytes on the volume
                continue
        sized.append((table, total))
    return tuple(sized)


def _part_bytes(base: Path, table: str, part: FullPart, lost: list[tuple[str, str | None, str]]) -> int:
    """a part's fold bytes (:meth:`~threetears.core.collections.volume_fulls.FullPart.fold_bytes`), in a fold round's
    worker; a part whose file the volume no longer has counts nothing and is added to ``lost`` (function-local to the
    round) as ``(table, scope, file)``.

    Why: the stat a round already takes of each old-form part it measures is the detection, so finding a gone part
    costs no listing and no read. On cobalt dev (2026-12-11) two writers at one term each ran a round; the first to
    finish deleted a part the second had written and then published, and from then every round raised
    ``FileNotFoundError`` here, for every table, retried six times with waits of 1 to 32 s while the waiting files grew
    1, 8, 14. A pieces-2 part is measured from its manifest with no stat, so a gone piece of one is not met here.

    :param base: the delta files' root
    :ptype base: Path
    :param table: the part's table
    :ptype table: str
    :param part: the part
    :ptype part: FullPart
    :param lost: the round's gone parts, added to
    :ptype lost: list[tuple[str, str | None, str]]
    :return: the bytes, nothing for a gone part
    :rtype: int
    """
    size = 0
    try:
        size = part.fold_bytes(base)
    except FileNotFoundError:  # NOSILENT: handed back with the round's answer; the writer logs, counts and recovers it
        lost.append((table, part.scope, part.fold_files()[0]))
    return size


def _stored_beside(base: Path, part: FullPart) -> int:
    """the bytes a part holds on the volume beside its fold files, for the volume gauge: a pieces-2 part's store
    pieces, from its manifest (no stat); nothing for an old-form part, whose whole file alone the gauge has counted.

    A pieces-2 part's keep and newest index files are not counted: the manifest holds no bytes for them, and a stat
    of each would put back a stat per part (order 8d). They are small beside the pieces (GUESS, build plan section G:
    at most ~3 MB a state).

    :param base: the delta files' root
    :ptype base: Path
    :param part: the part
    :ptype part: FullPart
    :return: the bytes
    :rtype: int
    """
    if part.file is not None:
        return 0
    return part.store_bytes(base)


def _one_incarnation(token: str, other: str) -> bool:
    """whether two generation tokens are of one incarnation of the table's log, so their counts order them.

    :param token: one token
    :ptype token: str
    :param other: the other
    :ptype other: str
    :return: whether both parse and their incarnations match
    :rtype: bool
    """
    first, second = split_generation_token(token), split_generation_token(other)
    return first is not None and second is not None and first[0] == second[0]


def _folded_in(current: FullManifest, share: _Share) -> bool:
    """whether the current full already holds a share: its state's part (or, for a state with no part, the table,
    which then holds no row of the state) is current to the share's generation or a later one of its incarnation.

    :param current: the current full
    :ptype current: FullManifest
    :param share: the share
    :ptype share: _Share
    :return: whether it was folded before
    :rtype: bool
    """
    entry = current.tables.get(share[0])
    if entry is None:
        return False
    part = next((p for p in entry.parts if p.scope == share[1]), None)
    held = split_generation_token(part.version if part is not None else entry.version)
    mine = split_generation_token(share[3])
    return held is not None and mine is not None and held[0] == mine[0] and mine[1] <= held[1]


@dataclass(frozen=True, slots=True)
class Folding:
    """a folded table as a round reads it from :meth:`FoldedTable.plain`: the worker's half of that plain form, read by
    :meth:`of`, which an older writer's shorter tuple must still pass through (rolling upgrades)."""

    name: str
    key: tuple[str, ...]
    columns: tuple[str, ...]
    scope_column: str | None
    scope_prefix: str | None
    keep: type[DeltaKeepRule] | None
    instants: frozenset[str]
    runs: tuple[str, ...] | None = None
    store: pa.Schema | None = None
    computed: str | None = None
    units: KeepNewestUnits | None = None

    @classmethod
    def of(cls, plain: tuple[Any, ...]) -> Folding:
        """the folding from :meth:`FoldedTable.plain`'s tuple.

        :param plain: the tuple
        :ptype plain: tuple
        :return: the folding
        :rtype: Folding
        """
        # seven from an older caller (no runs), eight (no store): read as a table not cut by run, in its own columns
        name, key, columns, column, prefix, keep, instants, *rest = plain
        runs = tuple(rest[0]) if rest and rest[0] is not None else None
        held = rest[1] if len(rest) > 1 else None
        store = None if held is None else pa_ipc.read_schema(pa.py_buffer(held))
        computed = rest[2] if len(rest) > 2 else None
        units = KeepNewestUnits.of(rest[3]) if len(rest) > 3 and rest[3] is not None else None
        return cls(
            name, tuple(key), tuple(columns), column, prefix, keep, frozenset(instants), runs, store, computed, units
        )

    @property
    def stored(self) -> Any:
        """the function a part's rows are written as the store holds them by (``write_full_part``'s ``stored``);
        None for a table of no store schema."""
        return None if self.store is None else partial(_as_stored, self)

    def scope_of(self, value: Any) -> str:
        """a row's state from its scope column's value (a delete marker's included: the key's, or the state the
        table's markers carry), as the writer's seqlock names it."""
        return f"{self.scope_prefix}{value}"


def _kept(table: Folding, rows: Any) -> Any:
    """the rows a part keeps of ``rows`` by the table's keep rule: a code rule's ``keep``, or a rule as data's units
    (:func:`~threetears.core.collections.keep_units.units_let_go` over the rows' held units, nothing held beside them:
    the one decision a writer naming copy-only drops makes too), every row of a unit it lets go left out, the others
    in their order; every row for a table of no rule.

    :param table: the table
    :ptype table: Folding
    :param rows: the rows (a state's folded rows)
    :ptype rows: pyarrow.Table
    :return: the rows kept
    :rtype: pyarrow.Table
    """
    if table.keep is not None:
        return table.keep.keep(rows)
    if table.units is None or not rows.num_rows:
        return rows
    units = held_units_of(table.units, rows)
    gone = units_let_go(table.units, units.schema.empty_table(), units)
    if not gone.num_rows:
        return rows
    return rows.take(rows_not_named(rows, gone, table.units.unit))


def _read_ipc(path: Path) -> Any:
    """a volume file's table (a delta file, a part), read whole, its checksum verified first.

    :param path: the file
    :ptype path: Path
    :return: its table
    :rtype: pyarrow.Table
    :raises DeltaFileUnreadableError: when its bytes do not match its checksum
    """
    return read_volume_file(path)


def _read_round_delta(root: Path, file: str) -> Any:
    """a delta file a round folds, read whole (:func:`_read_ipc`); its damage named by the file
    (:class:`_RoundFileUnreadableError`), so the writer hands exactly it to a recovery. Damage is what the volume
    reader's decode rule says is the file's bytes (``delta_files._decoding``): a checksum that does not hold or no
    trailer, and Arrow refusing bytes whose checksum holds (``ArrowInvalid``, an errno-less ``OSError``). Not there
    (``FileNotFoundError``) and an ``OSError`` with an errno (the volume's answer) are raised as they are.

    :param root: the delta files' root
    :ptype root: Path
    :param file: the file, under the root
    :ptype file: str
    :return: its table
    :rtype: pyarrow.Table
    :raises _RoundFileUnreadableError: when its bytes are not a delta file this reader applies
    """
    try:
        with _decoding(root / file):
            return _read_ipc(root / file)
    except _RoundFileUnreadableError:
        raise
    except DeltaFileUnreadableError as error:
        raise _RoundFileUnreadableError(file, str(error)) from error


def _read_rows_file(path: Path) -> Any:
    """a rebuild's rows file (:class:`_RowsFile`), read whole: written moments before by this writer beside its
    rebuild, never named by a record or a manifest, so it carries no checksum (its rows are hashed as the parts they
    become).

    :param path: the file
    :ptype path: Path
    :return: its table
    :rtype: pyarrow.Table
    """
    with pa.memory_map(str(path)) as source:
        return pa_ipc.open_file(source).read_all()


def _shares(
    root: Path, table: Folding, file: str, token: str, sizes: Mapping[str | None, int] | None = None
) -> list[_Share]:
    """a delta file's bytes shared among the states its rows belong to, by rows, and every state a prefix it clears
    reaches (decision 23): the prefix's state when it names the scope column, else every state the full holds.

    A cleared state's share is its part's size: the clear may take every row of the part out in a file of a few
    hundred bytes, so the state folds at once (decision 10's half is reached) rather than keeping a part of rows L3
    no longer holds until other writes add up.

    :param root: the delta files' root
    :ptype root: Path
    :param table: the file's table
    :ptype table: Folding
    :param file: the file, under the root
    :ptype file: str
    :param token: the generation its commit wrote
    :ptype token: str
    :param sizes: each state the current full holds of the table, and its part's bytes
    :ptype sizes: Mapping[str | None, int] | None
    :return: one share a state
    :rtype: list
    """
    size = (root / file).stat().st_size
    if table.scope_column is None:
        return [(table.name, None, file, token, max(1, size))]
    rows = _read_round_delta(root, file)
    # a keys-only file never reaches a round (_relearn owes its table a recovery by key): refused loudly if it does
    refuse_keys_only(file, rows.schema.metadata)
    # each distinct value's rows (a delta's few states), counted in Arrow
    counts: Counter[str] = Counter()
    for counted in pc.value_counts(rows.column(table.scope_column)).to_pylist():
        counts[table.scope_of(counted["values"])] += counted["counts"]
    total = max(1, rows.num_rows)
    shared = {scope: max(1, size * count // total) for scope, count in counts.items()}
    held = dict(sizes or {})
    # each width's cleared prefixes (typed, a few a file): those naming the scope column reach their states alone
    for cleared in prefix_widths(file_prefixes(rows.schema)):
        if not cleared.num_rows:
            continue
        reached = (
            [table.scope_of(value) for value in pc.unique(cleared.column(table.scope_column)).to_pylist()]
            if table.scope_column in cleared.column_names
            else list(held)
        )
        for scope in reached:
            if scope is not None:
                shared[scope] = max(shared.get(scope, 1), held.get(scope, 1))
    return [(table.name, scope, file, token, share) for scope, share in shared.items()]


def _clears_table(prefixes: Any) -> bool:
    """whether a delta's cleared prefixes (typed, ``delta_files.file_prefixes``) hold the empty prefix: a reset's
    clear of the whole table.

    :param prefixes: the prefixes; None for none
    :ptype prefixes: pyarrow.Table | None
    :return: True when one is of width 0
    :rtype: bool
    """
    if prefixes is None or not prefixes.num_rows:
        return False
    return bool(pc.any(pc.equal(prefixes.column(PREFIX_WIDTH), 0)).as_py())


def _reset_is_newest(table: Folding, deltas: Sequence[DeltaTable], at: int) -> bool:
    """whether the fold may drop every delta before the reset at ``at`` and the part (``_fold_state``'s ``cleared_at``):
    always for a table whose rows hold no row epoch, or a reset that claims no stamps (the files' order, as before);
    else only when the reset's stamp is above every row epoch, delete marker's epoch and clear's stamp each delta
    before it holds. Strictly above: L3's reset marker hides only rows below it, so a row at exactly its stamp stays.

    Reads the deltas already in hand (one min-max of each one's ``epoch`` column), no file and no part: their rows
    are what this fold changes.

    :param table: the table
    :ptype table: Folding
    :param deltas: the deltas, in log order
    :ptype deltas: Sequence[DeltaTable]
    :param at: the reset's index among them
    :ptype at: int
    :return: whether the cut is sound
    :rtype: bool
    """
    reset = deltas[at]
    if EPOCH_COLUMN not in table.columns or not reset.stamped:
        return True
    widths = np.asarray(reset.prefixes.column(PREFIX_WIDTH).to_numpy(zero_copy_only=False))
    stamps = np.asarray(reset.prefix_epochs.to_numpy(zero_copy_only=False), dtype=np.int64)
    bar = int(stamps[widths == 0].max())
    for delta in deltas[:at]:
        epochs = delta.rows.column(EPOCH_COLUMN)
        if not delta.stamped:
            # a marker of an unstamped file holds no stamp it vouches for: its upserts' epochs alone
            epochs = epochs.filter(pc.invert(pc.fill_null(delta.deleted, False)))
        newest = pc.max(epochs).as_py()
        if newest is not None and newest >= bar:
            return False
        if delta.stamped and len(delta.prefix_epochs) and pc.max(delta.prefix_epochs).as_py() >= bar:
            return False
    return True


def _held_rows(path: Path, columns: Sequence[str]) -> Any:
    """a part's rows: its table's columns, a delta file named as the part read without its delete markers.

    :param path: the part's file
    :ptype path: Path
    :param columns: the table's columns
    :ptype columns: Sequence[str]
    :return: its rows
    :rtype: pyarrow.Table
    """
    rows = _read_ipc(path)
    if _DELETED_COLUMN in rows.column_names:
        rows = rows.filter(pc.invert(pc.fill_null(rows.column(_DELETED_COLUMN), False)))
    return rows.select(list(columns)).replace_schema_metadata(None)


def _fold_state(
    root: Path,
    table: Folding,
    scope: str | None,
    part: FullPart | None,
    shares: Sequence[_Share],
    *,
    across: bool = False,
) -> tuple[FullPart, str]:
    """one state's new part: the old part, each delta's rows of the state applied in order, then the keep rule;
    the last delta named as the part when it is exactly what the fold keeps (decision 16), else a new part file.

    :param root: the delta files' root
    :ptype root: Path
    :param table: the table
    :ptype table: Folding
    :param scope: the state; None for a table folded whole
    :ptype scope: str | None
    :param part: the state's part in the current full; None when it has none
    :ptype part: FullPart | None
    :param shares: the state's shares since its last fold, in commit order
    :ptype shares: Sequence
    :param across: a recovery's fold (:func:`recovery_round`): the delta may be of a newer incarnation than the part
        (the log replaced), which it brings current to L3
    :ptype across: bool
    :return: the new part, and ``"reused"`` or ``"written"``
    :rtype: tuple[FullPart, str]
    :raises ValueError: when a delta's generation is of another incarnation than the part's (a reset: the rebuild's)
    """
    schema: Any = None
    deltas: list[DeltaTable] = []
    last: Any = None
    last_only_state = False
    for index, (_, _, file, _, _) in enumerate(shares):
        delta = _read_round_delta(root, file)
        # never its null columns folded as rows (a keys-only file's keys are recovered by key, _relearn)
        refuse_keys_only(file, delta.schema.metadata)
        if schema is None:
            schema = pa.schema([delta.schema.field(name).with_nullable(True) for name in table.columns])
        mine = delta if scope is None else _of_state(table, scope, delta)
        if index == len(shares) - 1:
            # the file's bytes as they are: named as the part only when the fold keeps exactly them, so a file whose
            # rows a copy-only clear takes out (applied below) never is
            last_only_state = mine.num_rows == delta.num_rows
            last = mine.filter(pc.invert(pc.fill_null(mine.column(_DELETED_COLUMN), False)))
        # as applied: a row under a copy-only clear (after the file's rows) left out, so its clears apply first exactly
        mine, _left_out = _applied_rows(mine.replace_schema_metadata(delta.schema.metadata))
        prefixes = file_prefixes(delta.schema)
        deltas.append(
            DeltaTable(
                table=table.name,
                write=file,
                key=table.key,
                rows=mine.select(list(table.columns)),
                deleted=mine.column(_DELETED_COLUMN),
                written=mine.column(_WRITTEN_COLUMN),
                sets=tuple(frozenset(named) for named in json.loads(delta.schema.metadata[_WRITTEN_METADATA])),
                prefixes=prefixes,
                # each clear's stamp and which are copy-only, read off the metadata already decoded
                prefix_epochs=file_prefix_epochs(delta.schema),
                copy_only=tuple(_copy_only_positions(delta.schema.metadata, prefixes.num_rows)),
            )
        )
    # a delta clearing the whole table (a reset's file, the one empty prefix) leaves nothing of the part or of the deltas
    # before it: the part is replaced by name, never read, and only the deltas from the clear on are folded (study of
    # unknown keys, 2026-12-02, cause 2: the fold's work for a reset is its own rows, never the table's)
    cleared_at = next(
        (index for index in range(len(deltas) - 1, -1, -1) if _clears_table(deltas[index].prefixes)),
        None,
    )
    if cleared_at is not None and not _reset_is_newest(table, deltas, cleared_at):
        # Why (2026-12-05, build-order step 6): a reset's record can reach the log late, after a delta whose rows are
        # newer than its stamp; L3's reset marker hides only rows older than itself, so cutting that delta lost rows
        # L3 holds. Then nothing is cut: the part and every delta are folded, and the reset's stamped clear removes
        # what is older than it (HeldDeltaRows). Rare: only a reset appended out of order pays the part's read
        cleared_at = None
    part_read = part
    if cleared_at is not None:
        deltas = deltas[cleared_at:]
        part_read = None
    version = shares[-1][3]
    if part is not None and not across:
        # refused across a reset: the part and the delta must be of one incarnation
        _newest(table.name, [part.version, version])
    if part_read is not None and part_read.layout == PIECES_2_LAYOUT:
        # decision 59: a state written as pieces is folded by the pieces its change reaches, never whole (it has no
        # whole file). An old-form state keeps the whole-state fold below until its conversion (order 9d)
        return _fold_pieces(root, table, scope, part_read, deltas, schema, version), "written"
    # A reset's cut on a pieces state reaches here with part_read None: no piece is read, and write_full_part below
    # writes the state in the old layout until it is next converted to pieces. Accepted (owner, 2026-12-08, hunk 15
    # of the 0.96.6 fold): right after a reset the state holds only the reset's rows, so its whole folds stay cheap
    held = (
        schema.empty_table()
        if part_read is None
        else _held_rows(root / part_read.whole_file, table.columns).cast(schema)
    )
    folded = fold_delta_tables(
        table.key, held, deltas, {field.name: field.type for field in schema}, instants=table.instants
    )
    folded = _kept(table, folded)
    # never with a store schema: the delta is in fold columns, and a part named as it would carry no pieces, so the
    # copy would convert it rather than take it as is
    if table.store is None and last_only_state and last is not None and _same_rows(table, schema, folded, last):
        last_file = shares[-1][2]
        # the delta named as the part is fingerprinted as a written part is (decision 32): by its rows, here
        fingerprint = rows_fingerprint(folded.select(list(table.columns)))
        return FullPart(
            scope=scope, file=last_file, version=version, rows=last.num_rows, fingerprint=fingerprint
        ), "reused"
    # the fold leaves the rows it kept, then the keys it merged: written in key order (volume_fulls, 0.96.2)
    # written as a copy's store holds the state's part (volume_fulls.STORE_LAYOUT): a copy takes its bytes as is
    part = write_full_part(
        root,
        table.name,
        scope,
        folded.select(list(table.columns)),
        version,
        key=table.key,
        scope_column=table.scope_column,
        runs=table.runs,
        stored=table.stored,
    )
    return part, "written"


def _fold_pieces(
    root: Path,
    table: Folding,
    scope: str | None,
    part: FullPart,
    deltas: Sequence[DeltaTable],
    schema: Any,
    version: str,
) -> FullPart:
    """one state written as pieces (``volume_fulls.PIECES_2_LAYOUT``) folded by the pieces its change reaches
    (decision 59, a full is the previous full plus what was added; the stable cut, ``full_pieces``). In the round's
    worker process.

    **Why.** Run 15 (2026-12-07): an asked fold rewrote every whole state of ``lsf_projections``, 33-45 s per million
    rows, 8-11 minutes at 10-12 million rows, and nothing else was published meanwhile: the cost followed the state,
    not the change. Here it follows the change:

    1. the change's runs (its rows' and delete markers', and each run a cleared prefix names; a prefix naming no run
       reaches every piece, its own reach) are mapped to the state's pieces by each piece's run list, read from its
       side file's footer (``full_pieces.reach``, ``volume_fulls.pieces_of``): a run no list names is new, a piece
       of its own whatever its number;
    2. only the reached pieces' side files are read, and the deltas folded onto their rows (``fold_delta_tables``);
    3. the keep rule settles the change against the state's keep index (``DeltaKeepRule.settle``: the index renewed,
       and the rows the change lets go named). Its ``held`` reader answers from the folded rows and, for a run in a
       piece the change did not reach, from that piece's side file alone. The pieces holding let-go runs join the
       reached ones (read, the let-go rows taken out by ``DeltaKeepRule.kept``, rewritten); a piece only read for
       ``held`` is named as it was;
    4. each run's rows, store bytes and newest time after the change are planned (``full_pieces.plan``, its young
       horizon the rule's ``young_seconds``); a piece the plan's merge takes is read too (its side file only);
    5. the state's newest index is renewed from the change (``full_newest.renew_newest``: rows put in and taken out,
       the let-go ones among them, and a look only for a group whose newest was taken out);
    6. the written pieces' side and store files are written, with the renewed newest and keep indexes
       (``volume_fulls.write_state_pieces``, each piece's store rows computed from its own rows: computed columns are
       row-local or within a run, held at configuration), and every other piece is named as it was, its files
       untouched.

    Because the rule is monotone, settling from the previous full plus the change keeps exactly the rows its
    whole-state ``keep`` keeps over every row (``delta_keep``'s contract), without reading the state.

    One log line a state says what it cost: pieces and bytes read and written, the pieces read for ``held`` and for
    the let-go rows, and the seconds.

    A rule with no per-change form is refused at configuration (:class:`FoldedTable`) and again here, never folded
    whole; a part of a rule that lets rows go that names no keep index is refused too (its index is built at its
    conversion, order 9d, never by reading the state here). A state the change leaves no row of becomes an empty part,
    as an emptied state was before.

    :param root: the delta files' root
    :ptype root: Path
    :param table: the table
    :ptype table: Folding
    :param scope: the state
    :ptype scope: str | None
    :param part: the state's part, of layout ``pieces-2``
    :ptype part: FullPart
    :param deltas: the state's changes since its part, in commit order
    :ptype deltas: Sequence[DeltaTable]
    :param schema: the fold's columns and types
    :ptype schema: pyarrow.Schema
    :param version: the generation the state is current to after the change
    :ptype version: str
    :return: the new part
    :rtype: FullPart
    :raises ValueError: for a table not cut by run or of no store schema, a part naming no newest index, a keep rule
        with no per-change form, a part of a rule that lets rows go naming no keep index, a let-go naming no run, or a
        version that is not a generation token
    """
    started = time.monotonic()
    if table.runs is None or table.store is None or scope is None or part.part is None or part.newest_index is None:
        raise ValueError(
            f"{table.name} {scope}: a {PIECES_2_LAYOUT} part is folded only for a per-run table of a store schema, its "
            "part and newest index named"
        )
    rule = DeltaKeepRule if table.keep is None else table.keep
    if not has_per_change_form(rule):
        raise ValueError(
            f"{table.name} {scope}: a {PIECES_2_LAYOUT} part of a table whose keep rule has no per-change form is "
            "never folded whole"
        )
    if part.keep is None and not _keeps_every_row(table.keep):
        raise ValueError(
            f"{table.name} {scope}: a {PIECES_2_LAYOUT} part of a table whose keep rule lets rows go names no keep "
            "index; it is built when the state is converted, never by reading the state in a fold"
        )
    run, time_column = table.runs[0], table.runs[1]
    columns = list(table.columns)
    # lowest range first: one small object a piece, each with its run list read from its side file's footer
    pieces = pieces_of(part, root)
    # by run list (``design-copy-writes-only-what-changed.md`` section 4, order C11): a run no piece's list names is a
    # piece of its own whatever its number, so in a newest-first backfill a fold writes the older run's own piece and
    # never rewrites the held piece whose range it falls in (run 16, 2026-12-07: the covering piece, up to its cap, at
    # every fold). A state holding a piece written before the list routes by range, as before: such a piece holds
    # every run in its range, and the plan then keeps ranges apart
    by_runs = all(piece.runs is not None for piece in pieces)
    seq = _fold_seq(table, scope, version)
    sides = {piece.file: piece for piece in part.pieces}  # function-local, read-only: a store file onto its piece
    place = {piece.file: at for at, piece in enumerate(pieces)}  # function-local, read-only
    read: dict[int, Any] = {}  # function-local: each piece read (its place in ``pieces``), read once

    def side_rows(at: int) -> Any:
        if at not in read:
            read[at] = _side_rows(root, sides[str(pieces[at].file)], columns, schema)
        return read[at]

    changed = _change_runs(table, scope, deltas, pieces)
    reached = full_pieces.reach(pieces, changed, by_runs=by_runs)
    held_pieces = [side_rows(at) for at in reached.touched]
    held = pa.concat_tables(held_pieces) if held_pieces else schema.empty_table()
    folded = fold_delta_tables(
        table.key, held, deltas, {field.name: field.type for field in schema}, instants=table.instants
    )
    # the keep rule, per change: settled against the state's keep index, the state's rows read only through ``held``
    index = None if part.keep is None else _read_ipc(root / part.keep).replace_schema_metadata(None)
    asked: list[int] = []  # function-local: the pieces read for ``held`` alone, counted for the step's log line
    settled = rule.settle(
        index,
        _written_rows(table, folded, deltas),
        _removed(table, scope, schema, folded, deltas),
        partial(_held_of, folded, run, pieces, frozenset(reached.touched), side_rows, asked),
    )
    let_go = settled.let_go if settled.let_go is not None and settled.let_go.num_rows else None
    before, after = held, folded
    extra: tuple[int, ...] = ()  # the places of the pieces read and rewritten for let-go rows alone
    if let_go is not None:
        if run not in let_go.column_names:
            raise ValueError(f"{table.name} {scope}: its keep rule let rows go naming no {run!r}: no piece holds them")
        # the pieces holding a let-go run join the reached ones: every let-go row lies in its run's piece (the run is
        # one of the columns it is matched on), and no other piece is read for it. A piece the change did not reach
        # is unchanged by it, so its side rows are its rows before and after the change
        first = frozenset(reached.touched)
        reached = full_pieces.reach(
            pieces, np.concatenate([changed, _run_numbers(let_go.column(run))]), by_runs=by_runs
        )
        extra = tuple(at for at in reached.touched if at not in first)
        if extra:
            others = [side_rows(at).cast(folded.schema) for at in extra]
            before = pa.concat_tables([held.cast(folded.schema), *others])
            after = pa.concat_tables([folded, *others])
    kept_rows = rule.kept(after, let_go)
    # a run's store bytes judged from the part's own store bytes a row (its manifest, nothing read): the scale the
    # kept pieces' bytes are on (``pieces_of``: their store files' bytes), so the planner compares like with like
    per_row = part.store_bytes(root) / max(part.rows, 1)
    planned = full_pieces.plan(
        part.part, reached, _held_runs(kept_rows, run, time_column, per_row), rule.young_seconds, seq=seq
    )
    merged = [side_rows(place[piece.file]) for piece in planned.merged_in]
    added, removed = _added_removed(table, before, kept_rows, deltas, gone=let_go is not None)
    renewal = renew_newest(
        _read_ipc(root / part.newest_index).replace_schema_metadata(None),
        added,
        removed,
        _pieces_table(pieces),
        lambda at, _groups: side_rows(at),
        table.key,
        table.runs,
    )
    new_part = write_state_pieces(
        root,
        table.name,
        scope,
        version,
        pa.concat_tables([kept_rows, *merged]) if merged else kept_rows,
        planned,
        part=part.part,
        previous=part,
        key=table.key,
        runs=table.runs,
        stored=table.stored,
        newest=renewal.index,
        keep=settled.index,
    )
    if new_part is None:
        # the change left the state no row: an empty part, as an emptied state's was before
        new_part = write_full_part(
            root,
            table.name,
            scope,
            kept_rows.select(columns),
            version,
            key=table.key,
            scope_column=table.scope_column,
            runs=table.runs,
            stored=table.stored,
        )
    before_files = frozenset(piece.file for piece in part.pieces)
    fresh = [piece for piece in new_part.pieces if piece.file not in before_files]
    log.info(
        "a state was folded by the pieces its change reaches",
        extra={
            "extra_data": {
                "table": table.name,
                "scope": scope,
                "pieces": len(new_part.pieces),
                "pieces_read": len(read),
                "bytes_read": sum(int(sides[str(pieces[at].file)].side_bytes or 0) for at in read),
                "pieces_held": len(asked),
                "pieces_let_go": len(extra),
                "rows_let_go": after.num_rows - kept_rows.num_rows,
                "looks": renewal.reads,
                "pieces_written": len(fresh),
                "bytes_written": sum(int(piece.bytes or 0) + int(piece.side_bytes or 0) for piece in fresh),
                "rows_written": sum(piece.rows for piece in fresh),
                "pieces_kept": len(planned.kept),
                "pieces_dropped": len(planned.dropped),
                "pieces_merged": len(planned.merged_in),
                "seconds": round(time.monotonic() - started, 3),
            }
        },
    )
    return new_part


def _keeps_every_row(rule: type[DeltaKeepRule] | None) -> bool:
    """whether a table's keep rule keeps every row: none, or one that overrides none of ``keep``, ``index`` and
    ``settle`` (the base's answers: no index, nothing let go).

    :param rule: the rule
    :ptype rule: type[DeltaKeepRule] | None
    :return: whether it does
    :rtype: bool
    """
    if rule is None:
        return True
    return not any(
        name in vars(base)
        for base in rule.__mro__
        if base is not DeltaKeepRule and base is not object
        for name in ("keep", "index", "settle")
    )


def _side_rows(root: Path, piece: FullPiece, columns: Sequence[str], schema: Any) -> Any:
    """one piece's rows in the fold's columns: its side file, read whole (one piece, at most its cap), its checksum
    verified first.

    :param root: the delta files' root
    :ptype root: Path
    :param piece: the piece, of a ``pieces-2`` part
    :ptype piece: FullPiece
    :param columns: the table's columns
    :ptype columns: Sequence[str]
    :param schema: the fold's columns and types
    :ptype schema: pyarrow.Schema
    :return: its rows
    :rtype: pyarrow.Table
    """
    return _read_ipc(root / str(piece.side)).select(list(columns)).replace_schema_metadata(None).cast(schema)


def _change_runs(table: Folding, scope: str, deltas: Sequence[DeltaTable], pieces: Sequence[Any]) -> Any:
    """the runs one state's change reaches: its rows' and delete markers' runs (the run column is in the key), each
    run a prefix it clears names, and, for a prefix of this state naming no run, a run of every piece (such a prefix
    reaches the whole state): the first its run list names, or, for a piece with no list, its range's first. A piece's
    range is no longer its runs (ranges may overlap, a rewritten piece keeps its range as its runs thin), so its
    range's first may be a run it does not hold, or one another piece holds. NumPy, never a Python object a row.

    :param table: the table, cut by run
    :ptype table: Folding
    :param scope: the state
    :ptype scope: str
    :param deltas: the state's changes
    :ptype deltas: Sequence[DeltaTable]
    :param pieces: the state's pieces (``full_pieces.Piece``)
    :ptype pieces: Sequence[Piece]
    :return: the runs, repeats and all
    :rtype: numpy.ndarray
    """
    assert table.runs is not None  # noqa: S101 -- asked only of a table cut by run
    run = table.runs[0]
    found: list[Any] = []  # function-local: one array a delta or prefix
    for delta in deltas:
        column = delta.rows.column(run)
        values = column.combine_chunks() if isinstance(column, pa.ChunkedArray) else column
        found.append(np.asarray(values.to_numpy(zero_copy_only=False), dtype=np.int64))
        for named in _state_prefix_widths(table, scope, delta.prefixes):
            if run in named.column_names:
                found.append(_run_numbers(named.column(run)))
            else:
                found.append(np.fromiter((_a_run_of(piece) for piece in pieces), np.int64, len(pieces)))
    return np.concatenate(found) if found else np.empty(0, dtype=np.int64)


def _state_prefix_widths(table: Folding, scope: str, prefixes: Any) -> list[Any]:
    """one delta's cleared prefixes (typed, ``delta_files.file_prefixes``; None for none) that reach state ``scope``,
    one table a width (``arrow_keys.prefix_widths``, widths ascending): a width naming the table's scope column keeps
    only this state's prefixes; a width short of it (the empty prefix's included) reaches every state and is kept
    whole. Arrow over the prefixes (a few a change); each scope value named as ``scope_of`` names a state.

    :param table: the table
    :ptype table: Folding
    :param scope: the state
    :ptype scope: str
    :param prefixes: the prefixes
    :ptype prefixes: pyarrow.Table | None
    :return: each width's prefixes of this state, none empty
    :rtype: list[pyarrow.Table]
    """
    if prefixes is None or not prefixes.num_rows:
        return []
    found: list[Any] = []  # function-local: one table a width
    for named in prefix_widths(prefixes):
        if table.scope_column is not None and table.scope_column in named.column_names:
            values = named.column(table.scope_column).to_pylist()
            named = named.filter(pa.array([table.scope_of(value) == scope for value in values], pa.bool_()))
        if named.num_rows:
            found.append(named)
    return found


def _a_run_of(piece: Any) -> int:
    """one run a piece holds (``full_pieces.Piece``): the first its run list names, or its range's first for a piece
    with no list (it holds every run in its range).

    :param piece: the piece
    :ptype piece: Piece
    :return: the run
    :rtype: int
    """
    if piece.runs is None or not piece.runs.num_rows:
        return int(piece.first)
    return int(piece.runs.column("run")[0].as_py())


def _fold_seq(table: Folding, scope: str, version: str) -> int:
    """the fold's number, which marks the pieces it writes (``full_pieces.plan``'s ``seq``: ``-w<seq>.<ordinal>``):
    the count of the generation the state is current to after the change. A state's folds move its generation on, so
    no two of its folds share a count within an incarnation, and two pieces of one range keep two names.

    :param table: the table
    :ptype table: Folding
    :param scope: the state
    :ptype scope: str
    :param version: the generation token after the change
    :ptype version: str
    :return: the count
    :rtype: int
    :raises ValueError: when the token is not a generation token
    """
    parsed = split_generation_token(version)
    if parsed is None:
        raise ValueError(f"{table.name} {scope}: a fold's version {version!r} is not a generation token")
    return parsed[1]


def _held_runs(folded: Any, run: str, time_column: str, per_row: float) -> Any:
    """the runs a fold holds after its change, as the planner takes them (``full_pieces.HELD_COLUMNS``): one row a
    run, its rows, its store bytes (its rows times ``per_row``) and its newest time in seconds (a null time as -inf,
    as the piece writer reads it). NumPy over the run column, never a Python object a row.

    :param folded: the reached pieces' rows after the change, and the new runs'
    :ptype folded: pyarrow.Table
    :param run: the run column
    :ptype run: str
    :param time_column: the run's time column
    :ptype time_column: str
    :param per_row: the store bytes a row
    :ptype per_row: float
    :return: the runs
    :rtype: pyarrow.Table
    """
    column = folded.column(run)
    values = column.combine_chunks() if isinstance(column, pa.ChunkedArray) else column
    numbers = np.asarray(values.to_numpy(zero_copy_only=False), dtype=np.int64)
    distinct, inverse = np.unique(numbers, return_inverse=True)
    inverse = np.asarray(inverse, dtype=np.int64).reshape(-1)
    counts = np.bincount(inverse, minlength=len(distinct)).astype(np.int64)
    seconds = np.array(
        pc.fill_null(instant_seconds(folded.column(time_column)), -np.inf).to_numpy(zero_copy_only=False),
        dtype=np.float64,
    )
    seconds[np.isnan(seconds)] = -np.inf
    at = np.full(len(distinct), -np.inf)
    np.maximum.at(at, inverse, seconds)
    return pa.table(
        {
            "run": pa.array(distinct, pa.int64()),
            "rows": pa.array(counts, pa.int64()),
            "bytes": pa.array(np.ceil(counts * per_row).astype(np.int64), pa.int64()),
            "at": pa.array(at, pa.float64()),
        }
    )


def _written_texts(table: Folding, deltas: Sequence[DeltaTable]) -> Any:
    """every key a change writes or deletes, each once, as its joined key text (``joined_key_texts``): what the fold
    matches a state's rows against the change by, as ``fold_delta_tables`` matches keys.

    :param table: the table
    :ptype table: Folding
    :param deltas: the change
    :ptype deltas: Sequence[DeltaTable]
    :return: the texts; None when the change writes and deletes no key (it only clears prefixes)
    :rtype: pyarrow.Array | None
    """
    key = table.key
    changed = [key_text_table(delta.rows, key, table.instants) for delta in deltas if delta.rows.num_rows]
    return pc.unique(joined_key_texts(pa.concat_tables(changed), key)) if changed else None


def _written_rows(table: Folding, folded: Any, deltas: Sequence[DeltaTable]) -> Any:
    """the change's live rows as the state holds them after it (``DeltaKeepRule.settle``'s ``written``): the folded
    rows of every key the change writes or deletes, so a key deleted and not written again is not among them.

    :param table: the table
    :ptype table: Folding
    :param folded: the reached pieces' rows after the change, with the new runs'
    :ptype folded: pyarrow.Table
    :param deltas: the change
    :ptype deltas: Sequence[DeltaTable]
    :return: the rows, the table's columns, one a key
    :rtype: pyarrow.Table
    """
    written = _written_texts(table, deltas)
    if written is None:
        return folded.slice(0, 0)
    return folded.filter(
        pc.is_in(joined_key_texts(key_text_table(folded, table.key, table.instants), table.key), value_set=written)
    )


def _removed(table: Folding, scope: str, schema: Any, folded: Any, deltas: Sequence[DeltaTable]) -> Removed:
    """what one state's change removed (``DeltaKeepRule.settle``'s ``removed``): the keys its delete markers name that
    it did not write again (one row a key, those the folded rows no longer hold), and each prefix of this state it
    clears, as the delta files name them. Arrow, never a Python object a key.

    :param table: the table
    :ptype table: Folding
    :param scope: the state
    :ptype scope: str
    :param schema: the fold's columns and types
    :ptype schema: pyarrow.Schema
    :param folded: the reached pieces' rows after the change, with the new runs'
    :ptype folded: pyarrow.Table
    :param deltas: the change
    :ptype deltas: Sequence[DeltaTable]
    :return: the removed keys and prefixes
    :rtype: Removed
    """
    key = list(table.key)
    key_schema = pa.schema([schema.field(column) for column in key])
    marked = [
        delta.rows.filter(pc.fill_null(delta.deleted, False)).select(key).cast(key_schema)
        for delta in deltas
        if delta.rows.num_rows
    ]
    keys = pa.concat_tables(marked) if marked else key_schema.empty_table()
    if keys.num_rows:
        texts = joined_key_texts(key_text_table(keys, key, table.instants), key)
        # each key once: the first of each run of equal texts in sorted order, in Arrow
        order = pc.sort_indices(texts)
        ordered = texts.take(order)
        first = pa.concat_arrays([pa.array([True]), pc.not_equal(ordered.slice(1), ordered.slice(0, len(ordered) - 1))])
        keys, texts = keys.take(order.filter(first)), ordered.filter(first)
        live = joined_key_texts(key_text_table(folded, key, table.instants), key)
        keys = keys.filter(pc.invert(pc.is_in(texts, value_set=live)))
    # the keep rule takes prefixes as text dicts (``Removed.prefixes``, ``delta_files.under_prefix``'s form): each of
    # this state's typed prefixes spelled as a change record names a key (``_text_column``), a few a change
    prefixes: list[dict[str, str]] = []
    for delta in deltas:
        for named in _state_prefix_widths(table, scope, delta.prefixes):
            texts = {
                column: _text_column(named.column(column), instant=column in table.instants).to_pylist()
                for column in named.column_names
            }
            prefixes.extend({column: texts[column][at] for column in texts} for at in range(named.num_rows))
    return Removed(keys=keys, prefixes=tuple(prefixes))


def _held_of(
    folded: Any,
    run: str,
    pieces: Sequence[Any],
    touched: frozenset[int],
    side_rows: Callable[[int], Any],
    asked: list[int],
    runs: Any,
) -> Any:
    """the keep rule's ``held`` reader (``DeltaKeepRule.settle``): the state's rows of the runs named, as the change
    leaves them, before its let-go. A run the change reached (or a new run) is answered from the folded rows; a run of
    a piece the change did not reach from that piece's side file alone, which the change left as it was. Only the
    pieces holding a run asked are read: those whose run list names one, or, for a piece with no list, whose range
    holds one (ranges may overlap: a wide piece's range may hold a run another piece holds). Each is noted in
    ``asked`` (the fold's own, function-local).

    :param folded: the reached pieces' rows after the change, with the new runs'
    :ptype folded: pyarrow.Table
    :param run: the run column
    :ptype run: str
    :param pieces: the state's pieces, lowest range first (``full_pieces.Piece``)
    :ptype pieces: Sequence[Piece]
    :param touched: the places of the pieces the change reached
    :ptype touched: frozenset[int]
    :param side_rows: a piece's side rows by its place, read once a fold
    :ptype side_rows: Callable[[int], pyarrow.Table]
    :param asked: the places read for ``held`` alone, added to
    :ptype asked: list[int]
    :param runs: the runs the rule asks for
    :ptype runs: pyarrow.Array
    :return: their rows, the folded rows' columns
    :rtype: pyarrow.Table
    """
    numbers = _run_numbers(runs)
    named = pa.array(numbers, pa.int64()).cast(folded.schema.field(run).type)
    found = [folded.filter(pc.is_in(folded.column(run), value_set=named))]
    for at, piece in enumerate(pieces):
        if piece.runs is None:
            holds = (numbers >= piece.first) & (numbers <= piece.last)
        else:
            holds = np.isin(numbers, np.asarray(piece.runs.column("run").to_numpy(zero_copy_only=False), np.int64))
        if at in touched or not bool(holds.any()):
            continue
        if at not in asked:
            asked.append(at)
        rows = side_rows(at)
        found.append(rows.filter(pc.is_in(rows.column(run), value_set=named)).cast(folded.schema))
    return pa.concat_tables(found)


def _run_numbers(values: Any) -> Any:
    """run numbers (an Arrow column or array) as distinct NumPy int64s, ascending; never a Python object a run.

    :param values: the runs
    :ptype values: pyarrow.Array | pyarrow.ChunkedArray
    :return: the runs
    :rtype: numpy.ndarray
    :raises ValueError: when a run is null
    """
    numbers = values.combine_chunks() if isinstance(values, pa.ChunkedArray) else values
    if numbers.null_count:
        raise ValueError("a run asked or let go is null")
    return np.unique(np.asarray(numbers.to_numpy(zero_copy_only=False), dtype=np.int64))


def _added_removed(
    table: Folding, held: Any, folded: Any, deltas: Sequence[DeltaTable], *, gone: bool = False
) -> tuple[Any, Any]:
    """the rows a change puts in and takes out of a state, as its newest index is renewed from them
    (``full_newest.renew_newest``): put in, the folded rows of every key the change writes; taken out, the held rows
    of every key it writes or deletes and every held row under a prefix it clears, and with ``gone`` every held row
    the folded rows no longer hold (the rows the keep rule let go). A key in both is a rewrite. Keys matched by their
    texts, as the fold matches them (``fold_delta_tables``).

    :param table: the table
    :ptype table: Folding
    :param held: the rows the fold read before the change
    :ptype held: pyarrow.Table
    :param folded: the same rows after it and its let-go, with the new runs'
    :ptype folded: pyarrow.Table
    :param deltas: the change
    :ptype deltas: Sequence[DeltaTable]
    :param gone: the keep rule let rows go: a held row not in ``folded`` was taken out too
    :ptype gone: bool
    :return: ``(added, removed)``
    :rtype: tuple[pyarrow.Table, pyarrow.Table]
    """
    key = table.key
    prefixes = [delta.prefixes for delta in deltas if delta.prefixes is not None and delta.prefixes.num_rows]
    hit = np.zeros(held.num_rows, dtype=bool)
    added = folded.slice(0, 0)
    held_keys = key_text_table(held, key, table.instants)
    written = _written_texts(table, deltas)
    if written is not None:
        named = pc.is_in(joined_key_texts(held_keys, key), value_set=written)
        hit |= np.asarray(named.to_numpy(zero_copy_only=False), dtype=bool)
        put = pc.is_in(joined_key_texts(key_text_table(folded, key, table.instants), key), value_set=written)
        added = folded.filter(put)
    if prefixes and held.num_rows:
        columns = {column: held_keys.column(column) for column in key}
        for cleared in prefixes:
            hit |= _under_prefix_table(columns, held.num_rows, cleared, table.instants)
    if gone and held.num_rows:
        kept = joined_key_texts(key_text_table(folded, key, table.instants), key)
        left = pc.is_in(joined_key_texts(held_keys, key), value_set=kept)
        hit |= ~np.asarray(left.to_numpy(zero_copy_only=False), dtype=bool)
    return added, held.filter(pa.array(hit))


def _pieces_table(pieces: Sequence[Any]) -> Any:
    """a state's pieces as the newest index's renewal reads them (``full_newest.PIECES_SCHEMA``), one row a piece in
    the order given: a row's number is the piece's place.

    :param pieces: the pieces (``full_pieces.Piece``)
    :ptype pieces: Sequence[Piece]
    :return: the table
    :rtype: pyarrow.Table
    """
    return pa.table(
        {
            "first": pa.array([piece.first for piece in pieces], pa.int64()),
            "last": pa.array([piece.last for piece in pieces], pa.int64()),
            "at": pa.array([piece.at for piece in pieces], pa.float64()),
        },
        schema=PIECES_SCHEMA,
    )


def _ranged_part(root: Path, table: Folding, part: FullPart) -> FullPart | None:
    """one state's part rewritten cut by run (decision 57): its rows read once from its file, written again through
    :func:`~threetears.core.collections.volume_fulls.write_full_part` with the table's key, scope column, runs and store
    (a new file and its run-range pieces, each temp name then rename), at the part's own version. Built beside the
    part, never over it. In the round's worker process.

    Never fewer rows than the part: a rewrite holding fewer, or not cut by run (its rows more than one state's), has its
    files deleted and answers None, so nothing less than before is ever published. A part whose rows the writer refuses
    (a key named twice, damaged bytes) answers None too: one copy's ask never fails the round that folds every table. A
    volume error raises, as any of the round's reads does.

    :param root: the delta files' root
    :ptype root: Path
    :param table: the table
    :ptype table: Folding
    :param part: the state's part, not cut by run
    :ptype part: FullPart
    :return: the new part; None when it cannot be cut
    :rtype: FullPart | None
    :raises OSError: when the volume fails the read or a write
    """
    if table.runs is None or table.scope_column is None or part.scope is None:
        return None
    try:
        rows = _held_rows(root / part.whole_file, table.columns)
        new_part = write_full_part(
            root,
            table.name,
            part.scope,
            rows,
            part.version,
            key=table.key,
            scope_column=table.scope_column,
            runs=table.runs,
            stored=table.stored,
        )
    except (ValueError, DeltaFileUnreadableError) as error:  # NOSILENT: contained, said; the copy loads the part whole
        contain(
            error,
            log=log,
            what="a part a copy asked to be cut by run could not be rewritten; it stays as it is",
            extra={"table": table.name, "scope": part.scope, "file": part.file},
        )
        return None
    if new_part.rows < part.rows or not new_part.cut_by_run:
        log.warning(
            "a part a copy asked to be cut by run was not published: its rewrite held fewer rows or was not cut by run",
            extra={
                "extra_data": {
                    "table": table.name,
                    "scope": part.scope,
                    "rows": part.rows,
                    "rewritten": new_part.rows,
                    "pieces": len(new_part.pieces),
                }
            },
        )
        for file in new_part.own_files():
            (root / file).unlink(missing_ok=True)
        return None
    return new_part


def _by_table(asked: Collection[tuple[str, str]]) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """(table, scope) pairs as a round is handed them: each table's scopes, sorted.

    :param asked: the pairs
    :ptype asked: Collection[tuple[str, str]]
    :return: ``((table, (scope, ...)), ...)``
    :rtype: tuple
    """
    tables = sorted({table for table, _ in asked})
    return tuple((table, tuple(sorted(scope for name, scope in asked if name == table))) for table in tables)


def _of_state(table: Folding, scope: str, rows: Any) -> Any:
    """the rows of one state: those whose scope column's value names it (:meth:`Folding.scope_of`), judged once a
    distinct value (a delta's few states), the rows filtered in Arrow.

    :param table: the table, which has a scope column
    :ptype table: Folding
    :param scope: the state
    :ptype scope: str
    :param rows: a delta's rows
    :ptype rows: pyarrow.Table
    :return: the state's rows
    :rtype: pyarrow.Table
    """
    assert table.scope_column is not None  # noqa: S101 -- a scoped share is a scoped table's
    values = rows.column(table.scope_column)
    distinct = pc.unique(values)
    named = [value for value in distinct.to_pylist() if table.scope_of(value) == scope]
    return rows.filter(pc.is_in(values, value_set=pa.array(named, distinct.type)))


def _same_rows(table: Folding, schema: Any, folded: Any, rows: Any) -> bool:
    """whether the folded rows are exactly ``rows`` (a delta's rows written), one a key: compared in Arrow, each side in
    its keys' order.

    :param table: the table
    :ptype table: Folding
    :param schema: the part's schema
    :ptype schema: pyarrow.Schema
    :param folded: the rows a part would hold
    :ptype folded: pyarrow.Table
    :param rows: the last delta's rows written
    :ptype rows: pyarrow.Table
    :return: whether they are the same rows
    :rtype: bool
    """
    if folded.num_rows != rows.num_rows:
        return False
    written = joined_key_texts(key_text_table(rows, table.key), table.key)
    if pc.count_distinct(written).as_py() != rows.num_rows:
        # a key written twice in one commit: the file holds both rows, a part may hold only one
        return False
    held = joined_key_texts(key_text_table(folded, table.key), table.key)
    columns = list(table.columns)
    ours = folded.select(columns).cast(schema).take(pc.sort_indices(held)).combine_chunks()
    theirs = rows.select(columns).cast(schema).take(pc.sort_indices(written)).combine_chunks()
    return bool(ours.equals(theirs))


def _newest(table: str, tokens: Sequence[str]) -> str:
    """the newest of a table's generation tokens.

    :param table: the table, for the message
    :ptype table: str
    :param tokens: its tokens
    :ptype tokens: Sequence[str]
    :return: the newest
    :rtype: str
    :raises ValueError: when one is not a token, or two are of different incarnations (a reset: the table starts
        fresh from the writer's rebuild, never from a fold)
    """
    split = []
    for token in tokens:
        parsed = split_generation_token(token)
        if parsed is None:
            raise ValueError(f"{table}: {token!r} is not a generation token")
        split.append((parsed, token))
    if len({incarnation for (incarnation, _), _ in split}) != 1:
        raise ValueError(
            f"{table}: generations of incarnations {sorted({i for (i, _), _ in split})}: a reset starts the table "
            f"fresh from the writer's rebuild, never from a fold"
        )
    return max(split)[1]
