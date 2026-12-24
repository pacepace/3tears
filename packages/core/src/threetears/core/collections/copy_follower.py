"""A complete copy of collection tables in DuckDB, kept current by the keys each epoch changed.

**Why.** A pod that answers analytic queries over whole tables holds every row of them in a DuckDB L1. A copy kept by
:class:`CopyFollower` costs what changed, never the size of the table: it hears the keys of every committed write of its
tables through the registry's standard path (each row broadcast, and each epoch's change record a catch-up applies:
:meth:`~threetears.core.collections.registry.CollectionRegistry.register_derived_cache`), reads exactly those keys' rows
from L3, and swaps them in. Nothing here is a side system: the keys come from the epoch change log, the rows from L3,
and the copy is the registry's L1 backend's own tables.

**One state of every table.** A change is applied only at a settled stamp of the writer's seqlock (``settled``; on the
reports pod ``ScopeEpochs``): the stamp is read, every table is caught up to its generation read AFTER it, the keys
heard are read from L3 and staged beside the copy (:meth:`FollowerBackend.stage_rows`), the stamp is read again, and
only when it has not moved is everything staged applied in ONE change (:meth:`FollowerBackend.apply_staged`, in the
backend's apply worker, published as one version of the shared copy) and the copy labelled with the stamp. A stamp that
moved, or a write in progress, keeps every key pending for the next pass and the copy as it was: stale, never mixed. A
scope a waiting table holds (its changes held for a delta file or a full) is held whole the same way: every table's keys
of it wait, and apply together in the version in which its label moves (:meth:`CopyFollower._frozen_scopes`). The
label is exact when the writer's seqlock commit comes after the generation advances of the data it covers (a writer
whose last data transaction commits the stamp itself races that transaction's advance).

**From delta files, for a table that opts in** (:attr:`FollowedTable.delta_files`). Each key heard keeps the epoch
it was heard at; the epoch's record names the commit's delta file (``EpochChange.delta_file``), read off the shared
volume (``THREETEARS_DELTA_FILES_DIR``), and the key's row is the row the copy holds with each of its epochs' changes
applied in order, merged as L3 merged them (:func:`~threetears.core.testing.delta_files.apply_delta_row`): no
statement reaches L3, however many pods follow (``docs/design-pod-delta-files.md``, decisions 3, 4 and 19). The scope rules
are the same: a key left out of a change keeps its epochs and is staged again from its files. A key whose epoch names
no file (an older writer's record) is read from L3 by key as for any table, counted by why
(``copy_follower_delta_file_fallback_keys_total``). A commit too big to list its rows (a keys-unknown record) that
names its file is applied whole from it: the registry names every key the file holds, stamped with the epoch, and
each is staged from the file as above, so neither the change notes nor L3 is read for it and nothing a restarted copy
needs expires (decision 21). A commit of several records names one file in each; a key is applied from it once.
A load's or a clear's record that names its file (a bulk load from files, a key-prefix delete) is applied from it
too (decisions 17 and 23): each key the file names is heard at the epoch, and each prefix the file clears names every
key of it the copy holds or has heard, at the epoch, all staged as above, a key under a cleared prefix deleted before
the file's own change of it applies. L3 is read for none of it.

**A missing or unreadable file is waited for, never read from L3** (decision 29, which amends decision 3). A pass
that finds an epoch's file not on the volume, or there and not a delta file of the table
(:class:`~threetears.core.collections.delta_files.DeltaFileUnreadableError`), reads nothing from L3: the table waits for
that file (:attr:`FollowerStatus.waiting_for_file` names it), every change heard of it meanwhile is held, in order, as
the reset wait holds what it hears, and every other table is followed as before. The copy asks the writer once to
recreate the file (``recreate``, a NATS request the lease holder alone answers:
:mod:`~threetears.core.collections.delta_recreate`), reads it again when the writer answers or every
``file_poll_seconds``, and once it reads, applies the held changes in order. A load's or a clear's file, and a commit
too big to list, are found missing by the registry (:class:`~threetears.core.collections.registry.WantedFile`) and
waited for the same way; a commit too big to list cannot be recreated by key (its keys were only in the file), so its
table waits for the writer's recovery full (decision 28) when it starts from the volume. Counted by why
(``copy_follower_delta_file_waits_total``) and logged at WARNING; L3 is read once, by the writer, never by every pod.

**No full is asked for too** (Pace's ruling of 2026-11-24). A copy starting from the volume whose current full lacks
an opted-in table (none published: a new or emptied volume) asks the writer for it through the same request
(:class:`_FullRecreate`, ``DeltaRecreateRequester.full``) at each look while it waits, one table a look (the writer's
rebuild publishes every table its full lacks), and reads nothing from L3 meanwhile. Why: a writer whose load has nothing
new to write never begins a write, and its fold, started at a write's begin, never rebuilt the full; every copy waited
for ever. Counted (``copy_follower_full_requests_total``) and logged at WARNING when the answer changes.

**Bounded.** What this process holds of a change is a page of rows at a time: each page is staged as it is read.
The keys pending are the change's. A first warm reads each table a page at a time, by an order an index serves
(:attr:`FollowedTable.order`).

**One owner** (decision 37). The copy's working state has one owner: the holder of the pass lock (a pass, a reload
from the volume's swap, a waited-for file's arrival, a drift check; one at a time). A reload reads and stages its
table's full beside the copy with no lock held, and takes it only to judge and swap the table in (decision 52), so a
reload never holds another table's change back. What the registry tells (keys heard, a
partition, a cleared prefix, a reset, a file wanted), a schema change and the watchers' findings are messages on the
owner's inbox, applied in order at the points the owner judges them (:meth:`CopyFollower._drain`), never while it
awaits: a reset heard while a pass reads is judged before the apply, so a stage of the table it replaced is forgotten,
never applied. Keys are never a Python object each (decision 35): the registry hands an epoch's keys as one Arrow batch
(``on_keys``), each change heard is kept as the immutable batch it came as, a pass takes a snapshot (the batches'
references) and works on it on a thread, and what it leaves pending goes back as one new batch.

**Never a drop, never a rebuild.** An epoch the log cannot give (lost, aged out, keys unknown) leaves the registry
behind on the table (``CollectionRegistry.behind_on``): the copy keeps the stamp it has and says it is behind until
the log is put back (``LogKeeper``) and the catch-up applies it. A record that names the whole table (a
truncate, a file load) reads that table again beside the copy and swaps it in whole, in the same one transaction as
everything else.

**Drift, checked against the full** (decision 32). Every :data:`DRIFT_CHECK_SECONDS` (staggered, so pods do not
check at once), a copy that starts from the volume fingerprints its own rows of each (table, state) it holds at exactly
the version of the current full's part of that state, and compares with the fingerprint the part's manifest entry
carries (:func:`~threetears.core.collections.volume_fulls.rows_fingerprint`, one definition both sides use): a local
read of the copy and a worker process's hash, never L3. A state whose scope column leads the key is read by that
prefix, and one of a table keyed without its state by its scope column: every row the copy holds of it, so an extra
row is seen. Any other by the keys its part holds. A state the copy holds at another version is not comparable and is skipped. A state found equal to the same part
before, that no change, reload or start has written since, is not read again (``unchanged``).
A mismatch sets ``copy_follower_drift_parts{table,state}`` to 1 until a check finds the state equal again, and is
logged at WARNING; every check is counted by outcome (``copy_follower_drift_checks_total``). The version a copy holds a
state at is the newest epoch it applied of that state, from the full it loaded and each key's epochs since
(:meth:`CopyFollower._hold_state_versions`).

**Start.** :meth:`CopyFollower.start` registers with the registry and takes each table's mark: from a checkpoint
(:mod:`~threetears.core.collections.copy_checkpoint`), whose marks the registry adopts so the catch-up walks the log
from them, or, when there is none, from the head, after which every table is read whole once (the first start only).
A table that opts in to delta files starts instead from the full on the shared volume
(:mod:`~threetears.core.collections.volume_fulls`): with none published the follower waits for it, its status saying so,
and never reads that table whole from L3.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
import time
from itertools import chain, compress
from operator import attrgetter
from datetime import UTC, date, datetime
from decimal import Decimal
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from enum import Enum, StrEnum
from pathlib import Path
from typing import Annotated, Any, Final, Literal, NamedTuple, Protocol, TYPE_CHECKING, TypeGuard, runtime_checkable

from threetears.interfaces.keyed.keys import versioned_table
from threetears.interfaces.keyed.rows import DeclaredKey, DeclaredScope, KeyColumns
from threetears.observe import PeriodicTask, contain, get_logger, retry_until_done, slow_path
from threetears.observe.metrics import counter, gauge

from threetears.core.cache.duckdb import STAGE_PREFIX, StagedChange, WholeKind
from threetears.core.process_memory import ArrowHeld, HolderSize, register_holder, unregister_holders
from threetears.core.collections.complete_copy import (
    DEFAULT_PAGE_SIZE,
    Unsettled,
    committed_bounds,
    rail_arrow_types,
    unscoped_bound,
)
from threetears.core.collections.copy_rail import rail_typed
from threetears.core.collections.copy_key_work import (
    StagedFullParts,
    HEARD_INLINE_TEXT_KEYS,
    HEAR_NONE,
    HEAR_OWN,
    HEAR_WHOLE,
    INLINE_KEYS,
    RecordSpec,
    cleared_reach_job,
    cleared_reach_of,
    epoch_plan_answer,
    epoch_plan_job,
    epoch_plan_of,
    from_ipc,
    heard_job,
    heard_of,
    heard_schema,
    heard_epochs_of,
    heard_row_scopes_job,
    heard_scope_counts,
    heard_split,
    heard_split_rows,
    heard_scopes_job,
    heard_scopes_of,
    held_by_full,
    held_file_states_job,
    held_files_job,
    held_scopes_answer,
    held_scopes_job,
    held_scopes_of,
    holds_no_row,
    ipc_bytes,
    joined,
    joined_ipc,
    leaving_keys_job,
    leaving_keys_of,
    as_is_answer,
    as_is_job,
    merged_answer,
    merged_drops_and_record,
    merged_flags,
    merged_job,
    staged_prefix_rows_job,
    merged_rows_files,
    MERGED_KEYS,
    MERGED_SCOPES,
    newest_by_scope_job,
    newest_by_scope_of,
    page_scopes_answer,
    page_scopes_job,
    page_scopes_of,
    partition_mine_job,
    partition_mine_of,
    partition_page_job,
    partition_page_of,
    past_floor_job,
    past_floor_of,
    past_states_job,
    record_since,
    row_scope_counts,
    scopes_by_epoch,
    stage_cut,
    staged_of,
    staged_scopes_job,
    taken_answer,
    taken_job,
    taken_of,
    touched_job,
    touched_of,
    whole_page_answer,
    whole_page_job,
    whole_page_of,
    without_keys_answer,
    without_keys_job,
    without_keys_of,
)
from threetears.core.collections.copy_reads import (
    PREFIX_BATCH,
    ClearedRead,
    CopyReads,
    PinnedCopy,
    QueriedReads,
    cleared_rows,
    keyed_job,
    lookup_casts,
)
from threetears.core.collections.delta_copy_beats import CopyBeats
from threetears.core.collections.delta_keep import HELD_ORDER, HELD_UNORDERED, KeepNewestUnits
from threetears.core.collections.delta_files import (
    CheckedFile,
    DeltaFileUnreadableError,
    delta_file_version,
    delta_files_root,
    joined_key_texts,
    key_text_table,
    read_delta_file_keys,
    text_key_batch,
)
from threetears.core.loop_turns import LoopTurns, stepped
from threetears.core.frozen_state import frozen, with_chunk, with_entries, with_entry, without_entries, without_entry
from threetears.core.ddl.row_epoch import EPOCH_COLUMN, LANE_MARK_SEPARATOR, LANE_PREFIX, cleanup_floor, epoch_wall_ms
from threetears.core.collections.epoch_change import (
    EVERY_STATE,
    RECORD_DROPPED,
    EpochChange,
    EpochChangeReader,
    complete_scopes,
    names_file_after,
    read_changes,
)
from threetears.core.collections.copy_full_wait import RECOVERED_WHYS, FullWait, ReloadWhy, merged_wait
from threetears.core.collections.generation import HeldMarks, split_generation_token
from threetears.core.collections.recreate_answers import RecreateOutcome, recreate_answer
from threetears.core.collections.scope_standing import scope_standings
from threetears.core.collections.registry import (
    UNCONFIRMED_FILE_WAIT,
    UNKEYED_PARTITION_REFUSED,
    WHOLE_RECORD_REFUSED,
    CacheInvalidationMessage,
    ListCatchUp,
    WantedFile,
)
from threetears.core.collections.retry_waits import RETRY_WAITS
from threetears.core.collections.volume_lookup import file_on_volume, files_on_volume
from threetears.core.collections.scope_epochs import ScopeEpochs
from threetears.core.collections.whole_reloads import (
    LOST_LOG,
    LOST_LOG_PARTS,
    NOTES_WHOLE,
    NOTES_WHOLE_PARTS,
    WHOLE_RELOADS,
)
from threetears.core.collections.shared_copy import part_runs_job
from threetears.core.collections.volume_fulls import (
    START_PLAN_ORDER,
    FullAbsent,
    FullManifest,
    FullPart,
    FullTable,
    StagedFull,
    StatesNotSplitError,
    VolumeFulls,
    acurrent_full_manifest,
    state_groups,
    take_segment,
    FINGERPRINT_CHECK_SECONDS,
    FINGERPRINT_FORMAT,
    fingerprint_columns,
    fingerprint_comparable,
    fingerprint_kinds,
    full_table_floor,
    read_full_part,
    state_rows,
)
from threetears.core.collections.schema_backed import (
    BIGINT_TYPE,
    BOOL_TYPE,
    DATE_TYPE,
    FLOAT_TYPE,
    DATETIMETZ_TYPE,
    INT_TYPE,
    NUMERIC_TYPE,
    Column,
    TableSchema,
    rail_text,
    sql_cast,
)
from threetears.core.backends.broker_generation import GENERATION_BY_EPOCH
from threetears.core.declared import whole_read
from threetears.core.keyed import KeyBatch, WholeReads, read_keyed_arrow
from threetears.core.keyset import keyset_arrow_pages
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import SharedLease
from threetears.core.sql_fragments import quote_identifier
from threetears.interfaces.errors import PicklesWhole

if TYPE_CHECKING:
    from threetears.core.collections.copy_queries import CopyQueries
    from threetears.core.collections.copy_checkpoint import CopyCheckpoints
    from threetears.core.collections.registry import CollectionRegistry

try:
    import numpy as np
    import pyarrow as pa
    import pyarrow.compute as pc

    from threetears.core.arrow_keys import distinct_rows
except ImportError:  # NOSILENT: the snapshot extra is optional; a follower says so when built
    pa = None

__all__ = [
    "GATED_WHOLE_READ_WHYS",
    "WHOLE_READ_WHYS",
    "CopyFollower",
    "HubCapabilityMissingError",
    "FollowedTable",
    "FollowerBackend",
    "FollowerPhase",
    "FileRecreate",
    "FollowerStatus",
    "PartialStamp",
    "FollowerStages",
    "PreparesStaged",
    "is_reload_stage",
    "require_generation_by_epoch",
    "typed_text",
]

log = get_logger(__name__)

#: why a follower reads a table whole from L3, counted by table and why (``copy_follower_whole_reads_total``). Only
#: ``cold_start`` (a first start with no checkpoint) and ``reset`` (an operator's reset of that table) are expected;
#: every other is a change some writer did not record by key or key prefix
_WHOLE_READS: Final = WholeReads(
    "copy_follower_whole_reads_total",
    subject="tables a copy follower read whole from L3",
    whys={
        "cold_start": "a first start with no checkpoint: every table is read once",
        "reset": "an operator's reset of the table (SchemaBackedCollection.reset): that table's cold start",
        "schema_change": "a table dropped or recreated (CopyFollower.schema_changed): only that table is read again",
    },
    expected={"cold_start", "reset"},
)

#: every why a follower reads a table whole for, with what it means (``copy_follower_whole_reads_total``'s labels)
WHOLE_READ_WHYS: Final[Mapping[str, str]] = _WHOLE_READS.whys

#: the whys a replay or a soak requires to stay at zero: every whole read but a true cold start and an operator's reset
GATED_WHOLE_READ_WHYS: Final = _WHOLE_READS.gated

#: behind reasons the change notes have already failed to answer this pass: asking them again would only wait again
_NOTES_CANNOT: Final = frozenset({"notes_unavailable", "notes_not_covered", "notes_whole"})

#: behind reasons for a change the copy refused to apply (a record no supported writer makes): never resolved from the
#: change notes, which would call the table current past a change it never applied; the copy says it behind and
#: serves what it holds (late, never wrong), and nothing is read whole or reloaded for it
_REFUSED_CHANGES: Final = frozenset({WHOLE_RECORD_REFUSED, UNKEYED_PARTITION_REFUSED})

#: the registry's behind reasons that mean the copy can no longer walk a table's epoch log from its mark: the log was
#: replaced under a new incarnation (every NATS replica lost), it moved under the walk (``record_missing``), a record of
#: it is gone for good (``record_dropped``), the restored log does not reach the mark, or its retention passed the mark.
#: For a table that opts in to delta files and starts from the volume the copy reads nothing from L3 for it: it waits
#: for the writer's recovered full (decision 28 of the delta-files design, :meth:`CopyFollower._wait_for_recovery`). A
#: record whose file cannot name its keys (``keys_unknown``, ``notes_*``) is decision 29's, not a lost log.
#: ``record_dropped`` WHY (owner's ruling 2026-12-04): the walk's own word for what it answered as ``record_missing``
#: before, so the copy recovers on it exactly as it did; never a wait, as a record is never "not yet" on that walk.
#: ``restored``: a restored log's record of the table, whose bracket no pod pages (``EpochChange.restored``): the wait
#: is for a full at or past that record (:meth:`CopyFollower._recovery_wait`)
_LOG_LOST: Final = frozenset({"replaced", "record_missing", RECORD_DROPPED, "record_lost", "aged_out", "restored"})


#: failed passes, by what failed: ``stages_lost`` (the apply worker died and its stages with it: the change is read
#: again) or ``pass`` (any other failure: the stages are kept and the next pass tries again)
_PASS_FAILURES = counter(
    "copy_follower_pass_failures_total",
    description="copy follower passes that failed, by what failed; the copy keeps serving its last change",
    label_names=("what",),
)

#: when the copy stopped taking changes: unix time of the first failed pass since the last good one, 0 while current
_BEHIND_SINCE = gauge(
    "copy_follower_behind_since_timestamp_seconds",
    description="unix time of the first failed copy follower pass since the last change applied, 0 while passes "
    "succeed; alert when it is non-zero for several minutes (the copy serves an old change)",
)

#: consecutive failed passes after which the follower says FAILING (it keeps trying, at the longest wait)
FAILING_AFTER: Final = 5

#: passes that only relabelled the copy: nothing heard or staged, the writer's stamp moved. Such a pass relabels the
#: change the copy already holds in place and asks the backend for no apply (see ``CopyFollower._relabel``)
_RELABELS = counter(
    "copy_follower_relabels_total",
    description="copy follower passes that only relabelled the copy with a new stamp (nothing to apply): no apply, "
    "no settle, no publish",
)


#: passes past the bound that held states back and staged nothing: no change, no mark, and no pass asked for until
#: something is heard. The plan takes a state whenever it can, so this stays at zero; any count is a bug to find
#: (local run 18, 2026-12-08: such passes repeated twice a second, an empty version each, before they were stopped)
_BOUND_STAGED_NOTHING = counter(
    "copy_follower_bound_passes_staged_nothing_total",
    description="copy follower passes that held states back for the pass bound and staged nothing: nothing applied, "
    "the follower waits for the next thing heard; stays at zero",
)


#: keys of a table that opts in to delta files read from L3 by key instead of from their files, by table and why.
#: Only an older writer's records, mid-roll, reach here (decision 29: anything lost is waited for, never read):
#: ``no_file_named`` (the record names no file: a writer before delta files, 3tears < 0.95.0, or a write before the
#: table opted in) and ``no_epoch`` (the key was heard with no epoch that orders it: a row broadcast from a publisher
#: before epoch-stamped broadcasts, the keys the change notes name for a keys-unknown record of such a writer, or
#: epochs of two incarnations of the log, which the registry's ``replaced`` behind reason recovers). Every one is an L3
#: read the files were meant to save, and stays at zero once every writer runs 0.95.0
_DELTA_FILE_FALLBACKS = counter(
    "copy_follower_delta_file_fallback_keys_total",
    description="keys of a table that opts in to delta files read from L3 by key instead of from their files, by "
    "table and why; a missing or unreadable file is never one (copy_follower_delta_file_waits_total)",
    label_names=("table", "why"),
)

#: the slow-path sites (:func:`threetears.observe.slow_path`, ``threetears_slow_path_total{site}``) of a copy reading
#: L3 for what a delta file would have carried: keys of a table that opts in read by key (beside
#: :data:`_DELTA_FILE_FALLBACKS`, counted with the keys), and a key-prefix change of a table with no delta file read
#: back from L3 by every replica's copy (counted once a table a pass, with the rows L3 answered)
SLOW_DELTA_FILE_FALLBACK: Final = "copy_follower.delta_file_fallback"
SLOW_PARTITION_L3_READ: Final = "copy_follower.partition_l3_read"


#: the record keys a copy probed reading its record of recent deletes for a pass's keys, by table
#: (``CopyFollower._recorded``): at most ``keys * (key width + 1)`` a minute bucket the record holds, each a keyed search
#: of that bucket's part. Zero for a table the copy keeps no record of
_RECORD_PROBES = counter(
    "copy_follower_record_probes_total",
    description="record keys a copy follower probed reading its record of recent deletes for a pass's keys, by table; "
    "each a keyed search of one minute bucket's part",
    label_names=("table",),
)

#: the record rows a copy looked up by their own record key to judge a clear its pass applied whose prefix leads none of
#: the pass's keys (``CopyFollower._judged``), by table: one keyed search of one minute bucket's part a clear. Zero for a
#: pass handing back no such clear
_RECORD_CLEAR_LOOKUPS = counter(
    "copy_follower_record_clear_lookups_total",
    description="record rows a copy follower looked up by their own key to judge a clear leading none of its pass's "
    "keys, by table; each a keyed search of one minute bucket's part",
    label_names=("table",),
)

#: waits for a delta file, by table and why: ``file_missing`` (the record names a file the volume does not hold, or no
#: volume is mounted) or ``file_unreadable`` (it holds one under the name that is not the table's delta file:
#: truncated, garbage, another format, a damaged zstd buffer, another table's or write's), ``file_unconfirmed`` (a
#: load's file named unconfirmed: read once the writer confirmed it from L3), ``key_not_in_file`` (it reads,
#: and holds no change of a key its record named: read again only once the writer answered, which recreates it from
#: the record) or ``record_missing`` (the log holds no record of the epoch, so no file can be named: the writer recovers
#: the table, decision 28, and the copy waits for that full). Each is a file the writer recreated, or must; the copy
#: read nothing from L3 for it (decision 29)
_FILE_WAITS = counter(
    "copy_follower_delta_file_waits_total",
    description="times a copy follower's table began waiting for a missing or unreadable delta file, by table and why; "
    "the copy asks the writer to recreate it and reads nothing from L3 meanwhile",
    label_names=("table", "why"),
)

#: resets a copy applied from their delta file (the clear, then the reset's rows), by table: each empties the copy's
#: table by replacing its parts, no row of the old table read and no key of it enumerated, and stages the reset's rows;
#: never a reload (study of unknown keys, 2026-12-02, cause 2)
_EMPTIED_BY_RESET_FILE = counter(
    "copy_follower_resets_from_file_total",
    description="resets a copy follower applied from their delta file: the table's parts replaced, the reset's rows "
    "staged, nothing reloaded",
    label_names=("table",),
)

#: the copy's requests to the writer to recreate a delta file, by table and outcome: ``recreated``, ``present`` (the
#: writer found it whole), ``recovering`` (a commit too big to list: the writer recovers the table, decision 28),
#: ``no_writer`` (no lease holder answered: asked again), ``failed`` (the writer's recreation raised: asked again); the
#: label is the answer's :class:`~threetears.core.collections.recreate_answers.RecreateOutcome` alone (``unrecognised``
#: for a word this version does not know), never its text
_RECREATE_ASKS = counter(
    "copy_follower_delta_file_recreate_requests_total",
    description="a copy follower's requests to the writer to recreate a missing or unreadable delta file, by table and "
    "outcome",
    label_names=("table", "outcome"),
)

#: the copy's asks for a table's full the volume's current full lacks, by table and outcome: ``present``,
#: ``recovering`` (the writer's fold rebuilds it from L3 and publishes it), ``no_writer`` or ``failed`` (asked again);
#: the label is the answer's ``RecreateOutcome`` alone (``unrecognised`` for a word this version does not know)
_FULL_ASKS = counter(
    "copy_follower_full_requests_total",
    description="a copy follower's asks to the writer for a table's full the volume's current full lacks, by table and "
    "outcome; the copy waits for that full and reads nothing from L3",
    label_names=("table", "outcome"),
)

#: starts a copy refused, by table: the volume's full of the table was published by a writer before the commit gate
#: (``FullTable.commit_gated`` false) while a scope of the table is withheld, so its parts may hold a dead write's
#: part-way rows of that scope (design "a dead write's rows stay out", Design A's contract step). Stays at zero once no
#: writer older than the gate publishes a full; any count is a start that refused rather than serve such rows
_UNGATED_FULL_REFUSALS = counter(
    "copy_follower_ungated_full_refusals_total",
    description="copy follower starts refused because the volume's full of a table predates the commit gate while a "
    "scope of the table is withheld; the copy serves nothing until a gated full is published or the scope is released",
    label_names=("table",),
)


class UngatedFullRefusedError(RuntimeError):
    """a copy's start refused: the volume's full of a table holds parts a writer folded before the commit gate
    (``FullTable.commit_gated`` false) while a scope of that table is withheld, so a part may hold a dead write's
    part-way rows of it, and the copy would serve them as committed.

    Why (Design A of ``design-dead-write-rows-stay-out``, the rolling upgrade's contract step; reports' dev, 2026-12-13
    16:15Z: two pods started from the volume beside a dead LSF update's 36 withheld states): a copy cannot tell such
    rows from committed ones in a part, so it refuses loudly rather than guess. A full without the flag while no scope
    is withheld holds no dead write's rows (the pre-roll check's premise) and loads as before.
    """


#: the writer's answers after which the copy does not ask again for the same file: it reads it, or waits for the full
_ANSWERED: Final = frozenset({"recreated", "present", "recovering", "covered"})

#: a copy's asks that the writer cut a swept state's part by run (decision 57), by table and the writer's answer:
#: ``ranged``, ``ranging``, ``unranged``, ``no_writer``, ``failed``; ``present`` (or any other word a full's ask is
#: answered with) from a writer older than the ask
_RANGED_ASKS = counter(
    "copy_follower_ranged_part_requests_total",
    description="a copy follower's asks that the writer cut a swept state's part by run so its back fill reads only "
    "the runs it lacks, by table and the writer's answer (present: a writer older than the ask)",
    label_names=("table", "outcome"),
)

#: a swept state's part a copy's back fill loads whole, by table and why: ``not_supported`` (the writer is older than
#: the ask: said once, never asked again), ``unranged`` (the writer cannot cut it), ``no_asks`` (no ask path wired),
#: ``gave_up`` (the writer did not cut it within the hold's bound, :func:`_ranged_asks_bound`)
_RANGED_FALLBACKS = counter(
    "copy_follower_ranged_part_fallbacks_total",
    description="swept states whose part a copy follower's back fill loads whole, by table and why (not_supported: an "
    "older writer; unranged: the writer cannot cut it; no_asks: no ask path wired; gave_up: not cut within the hold's "
    "bound); stale, never missing",
    label_names=("table", "why"),
)

#: a copy's swept states whose runs wait for the writer to cut their part by run (decision 57), by table: set each time
#: the waits change, 0 once none of the table waits. While any waits, the copy applies no log change (``_back_fill``)
_RANGED_HELD = gauge(
    "copy_follower_ranged_part_held_states",
    description="swept states whose runs a copy follower holds out of its back fill until the writer cuts their part "
    "by run, by table; while any is held the copy's log catch-up waits (stale, never missing), at most the hold's bound",
    label_names=("table",),
)

#: the answers a writer that knows the ask to cut a part by run gives it (or the copy's own, for an ask that did not
#: cross); any other answer is a writer older than the ask (decision 57)
_RANGED_ANSWERS: Final = frozenset({"ranged", "ranging", "unranged", "no_writer", "failed"})

#: no state given up on (:meth:`CopyFollower._take_ranged`'s default)
_NO_RANGED_ASKS: Final[Mapping[tuple[str, str], tuple[int, str]]] = frozen(())


def _ranged_asks_bound(base: float, longest: float) -> int:
    """the asks a swept state's hold for the writer's cut takes before the copy gives up on the cut and loads the
    state's part whole (``gave_up``, :meth:`CopyFollower._take_ranged`): the first ask, then one after each of the
    hold's doubling waits (from ``base``, the first of ``retry_waits`` or the volume's poll interval if longer) up to
    and including the first wait at ``longest``.

    Why a bound (Pace's rule: stale is acceptable, missing never, and nothing waits for ever): the hold ended only when
    the writer cut the part or refused, and while any state is held the copy applies no log change to any table. A
    writer that answers ``failed`` (a 0.96.5 writer whose recreator refuses the full's ask, a forward that keeps timing
    out), ``no_writer`` or ``ranging`` (its fold rounds keep failing) every time held the copy for ever. With the
    shared ``RETRY_WAITS`` (1 s to 60 s) and a poll of 1 s or less: 8 asks, the waits 1+2+4+8+16+32+60 = 123 s for a
    state held when the task starts (one held later meets the task's current wait, so at most 8 asks 60 s apart).

    :param base: the first wait, seconds
    :ptype base: float
    :param longest: the longest wait, seconds
    :ptype longest: float
    :return: the asks
    :rtype: int
    """
    waits = 1
    while base * 2 ** (waits - 1) < longest:
        waits += 1
    return waits + 1


#: the waits whose file, though it reads, is read only once the writer answered for it: ``key_not_in_file`` (it lacks a
#: key its record named) and ``file_unconfirmed`` (a load's file, named unconfirmed: it may hold rows L3 never took,
#: and is applied only as the writer confirms it from L3; ``registry.UNCONFIRMED_FILE_WAIT``)
_READ_ONCE_ANSWERED: Final = frozenset({"key_not_in_file", "file_unconfirmed"})

#: the writer's answer to a wait for a load's intent record that a later record of the table names the same file in:
#: the wait ends with nothing heard, and that later record alone applies the file, once (``delta_recreate``)
_SUPERSEDED: Final = "superseded"

#: the writer's answer while a load's intent record's loading writer keeps its beat: the load may still run
#: (``delta_recreate``, ``DeltaRecreator._intent_held``); said at INFO for an intent wait (:meth:`CopyFollower._ask`)
_PENDING: Final = "pending"

#: the answers that say no writer confirmed anything: after one, a copy waiting for a load's unconfirmed file judges it
#: itself from what it already has (:meth:`CopyFollower._confirmed_here`). Why (0.96.2, cobalt prod 2026-12-01): with
#: data updates frozen no writer holds the lease, and a start waited for 1,627 such files, 6,761 asks all answered
#: ``no_writer``, though the log named every one in a later record and the files were on the volume: 17.5 min to Ready,
#: ended only by the held cap
_NO_WRITER_ANSWERS: Final = frozenset({"no_writer", "failed"})

#: how often a table waiting for a delta file looks for it again, besides when the writer answers (seconds)
FILE_POLL_SECONDS: Final = 5.0


class _PerRow(Enum):
    """a batch heard whose rows each name their own epoch (a run of row messages), as against one epoch for it all."""

    PER_ROW = "per_row"


#: the rows of a batch heard name their epochs (:meth:`CopyFollower._hear`)
_PER_ROW: Final = _PerRow.PER_ROW

#: the most changes a table waiting for a delta file holds, heard while it waits (a key at an epoch each), before it
#: stops holding them and waits for the writer's next full instead (:meth:`CopyFollower._held_past_cap`). Why: every
#: change heard meanwhile is held until the file reads, with no end if it never does (2026-11-23 audit). Held changes
#: are the table's batches heard (:attr:`_TableState.heard`: immutable Arrow, the key columns as text and ``__epoch``,
#: never a Python object a change), so a change costs its key's text and epoch in Arrow; the 2026-11-23 measure of
#: 310-400 bytes a change was of the per-key Python entries held before, and no longer holds. Since 0.96.1 a load's
#: wait holds only its own states' changes (:meth:`CopyFollower._light_holds`), so the cap is reached only by changes
#: truly ordered behind a file
HELD_WHILE_WAITING_CAP: Final = 500_000

#: the most rows a table's stage may carry while it keeps the keys of scopes left out of a change beside the copy
#: (:meth:`CopyFollower._leave_out`), counted as the keys staged since the stage was last applied whole: its own keys
#: and those of the change applied from it meanwhile (a stage's pages are kept as staged, a key applied left in place
#: by a leave page, so they stay in memory until the kept keys apply). Past it the kept keys go back heard and the
#: next pass stages them again from their files by key, as before 2026-11-29: never a whole read. Why: run 20 of the
#: reports replay (2026-11-28) left 97k and 76k keys of two LSF tables out pass after pass while each load committed
#: ~175k rows; 1,000,000 is some six such loads a scope may stay moving before its keys are read again
KEPT_STAGE_ROWS: Final = 1_000_000

#: the most keys newly heard one pass stages beside the copy (a stage kept from earlier passes is not counted): past it
#: the pass takes whole scopes (states) up to it and holds every other scope at the epoch the copy holds it at, as a
#: write in progress's scopes are held (:meth:`CopyFollower._deferred_scopes`); the next pass, poked at once, takes the
#: next. A scope larger than this alone is staged in slices of it, pass after pass, kept beside the copy unapplied
#: until every key of it is staged, then applied in one change (:meth:`CopyFollower._deferred_scopes`), so a pass
#: stages at most this many keys newly heard and no state is ever served partly applied. Why (0.96.2, cobalt prod
#: 2026-12-01): a start's one catch-up pass staged 1,276,014 rows (2,229,178 keys) at once; the
#: serving process peaked at 10.0 GB, two workers at 7.6 and 6.3 GB, and the pod hit its 24 GiB limit. A load commits
#: some 175,000 rows (replay run 20), so a follower keeping up stays one pass a change. Why the slices (start on 0.96.3,
#: 2026-12-02): taken whole, one state's 740k keys were one pass, and the copy worker reached 1.19-1.76 GB against its
#: 1 GiB (:data:`_COPY_PRIVATE_BYTES`); the owner's rule: loads are cut by size, not by state. Every table's keys
#: count: a table whose state is only in its rows by the state its delta file holds for each key, a table of no scope
#: (taken whole) against the room. Why (local start, 2026-12-06): only tables whose key names the state counted, so one
#: pass took 1,824,868 keys of the tables keyed by race alone and staged 1.44M rows at once, the serving process at
#: 4.96 GiB
PASS_STAGE_KEYS: Final = 250_000

#: the most rows of a per-run table (:attr:`FollowedTable.runs`) one step of a start from the volume stages and
#: applies: the newest runs before readers are let in, then the older runs newest to oldest while the copy serves
#: (:meth:`CopyFollower._back_fill`); a run larger than it alone is cut. Why (Pace, 2026-12-02: load the newest
#: first and work back, never a full load, in segments by size rather than by state): a start
#: loaded every table whole before it served (lsf_projections 9,040,089 rows on cobalt prod, 2026-12-01). Sized as
#: :data:`PASS_STAGE_KEYS` is, for the same copy worker and its 1 GiB (:data:`_COPY_PRIVATE_BYTES`)
START_SEGMENT_ROWS: Final = 250_000

#: the suffix of the stage that holds, through an apply, the keys of scopes left out of it (:meth:`CopyFollower._leave_out`)
_KEPT_STAGE_SUFFIX: Final = "__kept"

#: changes a waiting table holds, heard while it waits: those held as keys while it waits for a delta file, and
#: those held by file name while it waits for its full (decision 58: the keys their files name, counted, never held).
#: Set as each batch of them is heard (one a batch, never one a key), and at 0 once it holds none
_HELD_WHILE_WAITING = gauge(
    "copy_follower_held_while_waiting_changes",
    description="changes a copy follower's table holds, heard while it waits: for a delta file (a key at an epoch "
    "each, held in Arrow, heard since the wait began, never the backlog pending before it; past "
    "HELD_WHILE_WAITING_CAP the table waits for the writer's next full instead), or for its "
    "full (held by delta file name, the keys they name counted, never held)",
    label_names=("table",),
)

#: the most file names one fallback's log line lists
_FILES_NAMED: Final = 10

#: how often a copy that starts from the volume checks its states against the full's fingerprints (seconds; decision
#: 32), unless ``drift_check_seconds`` or :data:`_DRIFT_CHECK_ENV` says otherwise: a quarter hour, a local read of each
#: comparable state and its hash in a worker process, never L3
DRIFT_CHECK_SECONDS: Final = 900.0

#: the per-deployment setting of the check's period, in seconds; ``0`` turns it off
_DRIFT_CHECK_ENV: Final = "THREETEARS_COPY_DRIFT_CHECK_SECONDS"

#: (table, state) parts whose copy rows differ from the full's fingerprint at the same version: 1 while the last check
#: of the state found it so, 0 once one finds it equal (decision 32). The dashboard's; alerts are Grafana's
_DRIFT_PARTS = gauge(
    "copy_follower_drift_parts",
    description="1 while a copy's rows of a (table, state) differ from the full's fingerprint of the part at the same "
    "version, 0 once a check finds them equal; a local check, never L3",
    label_names=("table", "state"),
)

#: the drift checks of each part, by table and outcome: ``equal``, ``drift``, ``unchanged`` (found equal to the same
#: part before, and no change, reload or start has written the state since: not read again), ``skipped`` (the copy
#: holds the state at another version than the part's: not comparable), ``not_current`` (the table has a change pending, staged, waiting
#: or behind), ``version_unknown`` (a change of the state was applied with no epoch), ``no_fingerprint`` (an older
#: writer's part), ``other_columns`` (the copy holds other columns)
_DRIFT_CHECKS = counter(
    "copy_follower_drift_checks_total",
    description="a copy's checks of its states against the full's fingerprints, by table and outcome (equal, drift, "
    "unchanged: equal before and not written since, skipped: held at another version, not_current, version_unknown, no_fingerprint, other_columns)",
    label_names=("table", "outcome"),
)

#: a state's held version once a change of it was applied with no epoch: never a part's version
_VERSION_UNKNOWN: Final = ""


def _drift_check_seconds(given: float | None) -> float:
    """the drift check's period: ``given``, else :data:`_DRIFT_CHECK_ENV`, else :data:`DRIFT_CHECK_SECONDS`.

    :param given: the follower's argument
    :ptype given: float | None
    :return: seconds; 0 turns the check off
    :rtype: float
    :raises ValueError: when the period is negative or the setting is not a number (a start refuses it)
    """
    if given is None:
        named = os.environ.get(_DRIFT_CHECK_ENV)
        given = DRIFT_CHECK_SECONDS if not named else float(named)
    if given < 0:
        raise ValueError(f"the drift check's period is not negative, got {given}")
    return given


def _newest_epoch(epochs: Iterable[str | None]) -> str | None:
    """the newest of a key's epochs; None when one is missing or two are of different incarnations (no order).

    :param epochs: the epochs
    :ptype epochs: Iterable[str | None]
    :return: the newest, or None
    :rtype: str | None
    """
    parsed = [split_generation_token(epoch) if epoch is not None else None for epoch in epochs]
    if not parsed or None in parsed or len({p[0] for p in parsed if p is not None}) != 1:
        return None
    incarnation, count = max(p for p in parsed if p is not None)
    return f"{incarnation}:{count}"


def _full_data(entry: FullTable | None, floor: str | None) -> str | None:
    """where a table's data stands at the floor a copy loads it at, as the full's entry says it
    (:meth:`FullTable.data_at`); None when the entry says none for that floor, or there is no entry or floor.

    :param entry: the table's entry in the full loaded
    :ptype entry: FullTable | None
    :param floor: the floor the copy adopts
    :ptype floor: str | None
    :return: the data's token, or None
    :rtype: str | None
    """
    return None if entry is None or floor is None else entry.data_at(floor)


def _later_epoch(held: str | None, epoch: str) -> str:
    """a state's held version after a change of it at ``epoch`` applies: the later of the two, or ``epoch`` when they
    are of different incarnations (a table reset is reloaded from the volume, so the older one is gone).

    :param held: the state's held version; None when it held none
    :ptype held: str | None
    :param epoch: the change's
    :ptype epoch: str
    :return: the held version
    :rtype: str
    """
    if held is None:
        return epoch
    if held == _VERSION_UNKNOWN:
        return held
    old, new = split_generation_token(held), split_generation_token(epoch)
    if old is None or new is None or old[0] != new[0]:
        return epoch
    return held if old[1] >= new[1] else epoch


def _warms() -> Any:
    return counter(
        "copy_follower_warms_total",
        description="copy follower warms from L3 (every table, or one table again), by why; zero but the cold start",
        label_names=("why",),
    )


#: how many times a checkpoint pins the copy's current state looking for one that holds every change applied
#: (:meth:`CopyFollower.current`): an apply landing while it pins is rare, two back to back rarer; a state still behind
#: after these is not checkpointed (its stamp says none), never one that claims a change it does not hold
_PIN_TRIES: Final = 3

#: how many applied changes' stamps are kept for readers whose snapshot is older than the newest
_STAMPS_KEPT: Final = 256


class HubCapabilityMissingError(PicklesWhole, RuntimeError):
    """the hub's broker lacks a capability a copy follower needs: the copy would be silently stale, so it never serves.

    :ivar capability: the capability's name
    """

    def __init__(self, capability: str) -> None:
        self.capability = capability
        super().__init__(
            f"the hub does not announce {capability!r}: it advances no generation for a pod's own tables switched on "
            f"by their epoch, so a copy following them would never hear a change. Deploy the hub that announces it "
            f"before this pod; the pod stays not ready until then"
        )


async def require_generation_by_epoch(l3: Any) -> None:
    """refuse, before a copy follower serves, a hub whose broker does not advance the tables switched on by their
    epoch (a pod's own tables, which no class the hub imports declares).

    An L3 reached through the hub's broker (anything with ``hub_capabilities``) must announce
    :data:`~threetears.core.backends.broker_generation.GENERATION_BY_EPOCH`. An L3 reached directly (a SQL pool, a
    test's) has no broker between: its writers advance their own generations, and nothing is asked.

    :param l3: the pod's L3
    :ptype l3: Any
    :return: nothing
    :rtype: None
    :raises HubCapabilityMissingError: when the hub does not announce it
    """
    probe = getattr(l3, "hub_capabilities", None)
    if probe is None:
        return
    if GENERATION_BY_EPOCH not in await probe():
        raise HubCapabilityMissingError(GENERATION_BY_EPOCH)


#: the column of a batch of keys heard naming the epoch each key was heard at (null: heard with none)
_EPOCH: Final = "__epoch"

#: the wall milliseconds a minute bucket of a record of recent deletes spans (``copy_key_work.RECORD_BUCKET``)
_MINUTE_MS: Final = 60_000

#: the column of a batch of staged keys naming the scope of a row of each (null: a table of no scope)
_SCOPE: Final = "__scope"

#: the column of a pass's keys at their epochs naming each key's position among the pass's keys
_AT: Final = "__at"

#: messages the owner applies before it lets the loop run again, when it drains many (:meth:`CopyFollower._drained`).
#: Why on the loop at all: a row message is the Python object the registry built, and reading a run of them into one
#: Arrow batch (:meth:`CopyFollower._flush_rows`) is the work itself; handed to a worker process they would cross
#: pickled, the very object-a-key cost. Why 2,000: their Arrow build took 1.24 ms of the loop's CPU for 2,000, 8.9 ms
#: for 20,000 and 78 ms for 200,000 (2026-11-25, macOS arm64, Python 3.14), so a turn stays near a millisecond, and
#: every drain in an async step drains through :meth:`CopyFollower._drained`, never a run of every message waiting
_MESSAGES_PER_TURN: Final = 2000

#: a pass's keys of a table are taken (:func:`_taken`) on the loop up to this many keys heard and staged, in the
#: copy's worker process past it. Why so low: the take is some twenty Arrow kernels, each with a fixed cost. Measured
#: 2026-11-25 (macOS arm64, Python 3.14, two text key columns): here 0.32 ms at 250 keys, 0.75 ms at 500, 0.70 ms at
#: 1,000, 1.56 ms at 2,000, 73 ms at 100,000 and 948 ms at 1,000,000; through the worker 0.67-0.78 ms of the serving
#: process's CPU up to 2,000 keys (0.26-0.32 ms of it the loop's), 3.5 ms at 100,000 and 37 ms at 1,000,000
_TAKEN_INLINE_KEYS: Final = 500


#: the copy's worker's private memory past which it is replaced after a job (``ProcessWorkers``' ``private_bytes``),
#: as the apply worker is past its own (``shared_copy._APPLY_PRIVATE_BYTES``). Why (0.96.2, cobalt prod 2026-12-01):
#: the ``3t-copy`` worker sat at 3.7-4.0 GiB anon at rest after a catch-up, and nothing ever retired it; its jobs (a
#: pass's keys, a state's keys, a drift check) hold one pass's keys at most, and a fresh worker starts at ~0.3 GiB
_COPY_PRIVATE_BYTES: Final = 1 << 30

#: the one worker process every copy follower of this process shares (a pod has one copy): its drift checks and its
#: passes' key work (:mod:`~threetears.core.collections.copy_key_work`). Made at its first job and joined at the
#: interpreter's exit, as delta_save's: never one a follower, which leaked a pool and its threads for every follower that
#: never ran to its end (a test's: "can't start new thread" on the pool host monad-1, 2026-11-25)
#: A worker past :data:`_COPY_PRIVATE_BYTES` after a job is replaced before the next, as the apply worker is.
_COPY_WORKERS: Final = ProcessWorkers(
    workers=1, name="copy follower", process_name="3t-copy", private_bytes=_COPY_PRIVATE_BYTES
)


#: a row message's table, key values and epoch, read by Arrow off a run of them (:meth:`CopyFollower._flush_rows`)
_TABLE_OF: Final = attrgetter("table")
_IDS_OF: Final = attrgetter("ids")
_GENERATION_OF: Final = attrgetter("generation")


def _heard_schema(key: Sequence[str]) -> Any:
    """the schema of a batch of keys heard: each key column as text, named as the key, and the epoch.

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :return: the schema
    :rtype: pyarrow.Schema
    """
    return heard_schema(key)


def _heard_batch(table: FollowedTable, keys: Any, epoch: str | None) -> Any:
    """keys heard at one epoch, as one immutable batch (decision 37: one batch a change heard, never edited), a
    timestamp key column's in its canonical text (:attr:`FollowedTable.instant_keys`): a record, a change note and a
    delta file spell one instant differently, and a key is matched by its text.

    :param table: the table
    :ptype table: FollowedTable
    :param keys: one row a key, its key columns' values as text, in key order (by position)
    :ptype keys: pyarrow.Table
    :param epoch: the epoch they were heard at; None when heard with none
    :ptype epoch: str | None
    :return: the batch
    :rtype: pyarrow.Table
    """
    return heard_of(table.key, table.instant_keys, keys, epoch)


def _filtered(table: Any, stays: Any) -> Any:
    """a table's rows its flags keep: a copy of those rows' values, selected by the flags (Arrow's filter).

    Why a thread past the bound and not the worker: a filter does no work a value beyond copying it, the same as the
    hand-off to the worker would, and the round trip copies the table there and back. Measured 2026-11-25 (macOS arm64,
    Python 3.14, 15 columns, one row in seven left out): 3.3 ms here at 100,000 rows against 9.95 ms of the serving
    process's CPU through the worker; 0.07 ms at 1,000 rows, 0.11 ms at 2,000. So it is a memory copy (IO), on a thread
    past :data:`INLINE_KEYS` rows and on the loop under it, where the thread's hop costs more than the copy.

    :param table: the table
    :ptype table: pyarrow.Table
    :param stays: per row, whether it stays
    :ptype stays: numpy.ndarray
    :return: the rows kept
    :rtype: pyarrow.Table
    """
    return table.filter(pa.array(stays))


def _ipcs(tables: Sequence[Any]) -> tuple[bytes, ...]:
    """tables as Arrow IPC stream bytes, for the copy's worker process: a copy of their buffers, written with the
    interpreter lock released. Blocking: run it on a thread (on the loop a 200,000-key page's took it 7-10 ms).

    Why a thread and not the worker: it is the hand-off itself, a copy of the buffers into the stream with no pass over
    the values (the worker cannot read the serving process's memory), so it counts as IO. Measured 2026-11-25 (macOS
    arm64, Python 3.14): 0.26 ms for 100,000 two-column text keys, 2.5 ms for 1,000,000, 2.6-2.8 ms for 100,000-200,000
    rows of 15 columns: memory bandwidth, flat in the work a value takes.

    :param tables: the tables
    :ptype tables: Sequence[pyarrow.Table]
    :return: their bytes, in order
    :rtype: tuple[bytes, ...]
    """
    return tuple(ipc_bytes(table) for table in tables)


#: no table's generation read: no key is held back for being newer than the stamp
_NO_BARS: Final[Mapping[str, str | None]] = frozen()

#: no change taken for some states alone (:meth:`CopyFollower._take_files_of`)
_NO_ONLY: Final[Mapping[str, frozenset[str]]] = frozen()

#: no state's committed bound: nothing is taken under a write (:func:`_finished_bounds`)
_NO_BOUNDS: Final[Mapping[str, int]] = frozen()

#: no change's write version known (:meth:`CopyFollower._whole_states`)
_NO_CHANGE_VERSIONS: Final[Mapping[tuple[str, str], int | None]] = frozen()

#: no change record read ahead of a take (:meth:`CopyFollower._take_files_of`)
_NO_RECORDS: Final[Mapping[str, Any]] = frozen()

#: no table's change records read by a pass's take (:attr:`_FinishedTake.records`, :meth:`CopyFollower._stage`)
_NO_TABLE_RECORDS: Final[Mapping[str, Mapping[str, Any]]] = frozen()

#: no table holds keys heard as keys (:meth:`CopyFollower._heard_held_states`)
_NO_NAMED: Final[Mapping[str, frozenset[str] | None]] = frozen()


def _split_fixed(pending: dict[str, tuple[Any, ...]], fixed: frozenset[int]) -> dict[str, tuple[Any, ...]]:
    """the batches of finished changes a pass took (``fixed``, by identity) out of what it takes, by table: staged first,
    with the states they finished free of the write (order B5 of design "the copy applies finished loads under a
    write"). ``pending`` keeps the rest. Both the caller's function-local dicts; one entry a table, never one a key.

    :param pending: each table's batches taken (left with the rest)
    :ptype pending: dict[str, tuple[pyarrow.Table, ...]]
    :param fixed: the batches of finished changes, by identity
    :ptype fixed: frozenset[int]
    :return: each table's batches of finished changes
    :rtype: dict[str, tuple[pyarrow.Table, ...]]
    """
    first: dict[str, tuple[Any, ...]] = {}
    if not fixed:
        return first
    for name in list(pending):
        mine = tuple(batch for batch in pending[name] if id(batch) in fixed)
        if not mine:
            continue
        first[name] = mine
        rest = tuple(batch for batch in pending[name] if id(batch) not in fixed)
        if rest:
            pending[name] = rest
        else:
            del pending[name]
    return first


def _joined_takes(*takes: Mapping[str, tuple[Any, ...]]) -> dict[str, tuple[Any, ...]]:
    """several of a pass's takes (:func:`_split_fixed`) as one, each table's batches in order: what a failed pass puts
    back. Function-local to the caller; one entry a table.

    :param takes: the takes
    :ptype takes: Mapping[str, tuple[pyarrow.Table, ...]]
    :return: the batches by table
    :rtype: dict[str, tuple[pyarrow.Table, ...]]
    """
    joined_: dict[str, tuple[Any, ...]] = {}
    for take in takes:
        for name, batches in take.items():
            joined_[name] = (*joined_.get(name, ()), *batches)
    return joined_


def _joined(batches: Sequence[Any], schema: Any) -> Any:
    """some batches as one table (their chunks, not copied); the schema's empty table when there are none.

    :param batches: the batches, each of ``schema``'s columns at least
    :ptype batches: Sequence[pyarrow.Table]
    :param schema: what each holds
    :ptype schema: pyarrow.Schema
    :return: the table
    :rtype: pyarrow.Table
    """
    return joined(batches, schema)


def _scope_array(scopes: Iterable[str]) -> Any:
    """some scopes as one Arrow array, for the worker's key judgments.

    :param scopes: the scopes
    :ptype scopes: Iterable[str]
    :return: the array
    :rtype: pyarrow.Array
    """
    return pa.array(sorted(scopes), pa.string())


def _records_keys(
    records: Sequence[EpochChange | None], loop: asyncio.AbstractEventLoop, *, ipc: bool = False
) -> list[Any]:
    """each record's own keys as one Arrow batch (:func:`~threetears.core.collections.delta_files.text_key_batch`),
    None for None; on a thread, taking turns with ``loop`` between records and every
    :data:`~threetears.core.loop_turns.STEP_ITEMS` rows of one.

    Why (pool runs, 2026-12-14..16): a take's records' keys were made on the loop, every record of the pass in one
    turn, and a pass over a backlog of ten commits of 100,000 listed keys held it 0.29-0.8 s
    (``test_the_held_cap_counts_only_keys_heard_after_a_wait_began_never_the_backlog_before_it``); a record is bounded
    (256 KiB), a pass's records are not.

    :param records: the records, each listing its rows; None where no batch is wanted
    :ptype records: Sequence[EpochChange | None]
    :param loop: the caller's event loop, handed the turns
    :ptype loop: asyncio.AbstractEventLoop
    :param ipc: each batch as its IPC bytes (``ipc_bytes``), for a worker
    :ptype ipc: bool
    :return: by position with ``records``, each one's batch (pyarrow.Table, or its bytes) or None; built here and
        handed back whole
    :rtype: list[pyarrow.Table | bytes | None]
    """
    turns = LoopTurns(loop)
    batches: list[Any] = []  # function-local, handed back whole
    for record in records:
        turns.take()
        if record is None:
            batches.append(None)
            continue
        batch = text_key_batch([row.ids for row in stepped(record.rows, turns)])
        batches.append(ipc_bytes(batch) if ipc else batch)
    return batches


def _no_record(table: str, epoch: str) -> str:
    """what a wait for an epoch whose record the log lost is named by: no file can be (the record named it); the
    writer, asked with it, finds no record and recovers the table (decision 28).

    :param table: the table
    :ptype table: str
    :param epoch: the epoch
    :ptype epoch: str
    :return: the name
    :rtype: str
    """
    return f"{table}/no record of epoch {epoch}"


def _volume_failed(exc: OSError) -> FullAbsent:
    """a start's look at the full that the volume failed (EIO, ESTALE: an outage, not an answer) as one more failed
    look: no table named lacking, so the copy asks the writer for nothing over a volume blip, and looks again at the
    volume's pace. Why not raised: the error left the start, which failed with every table it had applied this start
    lost, so the next start applied them all again; before the lookups raised a volume error, the same look read "no
    full yet" and waited.

    :param exc: the volume's error
    :ptype exc: OSError
    :return: the failed look
    :rtype: FullAbsent
    """
    return FullAbsent(f"the volume failed a lookup of the full ({exc!r}); looking again")


@dataclass(frozen=True, slots=True)
class _WaitedReach:
    """what a waited-for delta file reaches: the prefixes it clears, and its keys as text (Arrow), once each, in order.

    :ivar prefixes: the key prefixes it clears, as text
    :ivar keys: one row a key, its key columns' values as text (``key_text``), named as the key
    :ivar heard: the keys as the batch heard at the wait's epoch (:func:`_heard_batch`), built in the worker process
    :ivar scopes: the states the heard keys name, found in the worker process for a file of :data:`INLINE_KEYS` keys or
        more of a table named by file (:meth:`_named_by_file`); None when not found ahead (:meth:`_hear` finds them)
    """

    prefixes: tuple[dict[str, str], ...]
    keys: Any
    heard: Any
    scopes: tuple[str, ...] | None = None


def _waited_reach(path: Any, table: str) -> tuple[tuple[dict[str, str], ...], Any]:
    """a waited-for file's reach: the prefixes it clears and its keys as Arrow text. Blocking: the read runs on a thread.

    :param path: the file
    :ptype path: Path
    :param table: the table whose file it must be
    :ptype table: str
    :return: its prefixes and keys
    :rtype: tuple[tuple[dict[str, str], ...], pyarrow.Table]
    :raises FileNotFoundError: when it is not there
    :raises DeltaFileUnreadableError: when it is not the table's delta file, or does not decode
    """
    reach = read_delta_file_keys(path, table=table)
    return reach.prefixes, reach.keys


@dataclass(frozen=True, slots=True, eq=False)
class _FilesJudge:
    """what the keys of the changes a table holds by file name (decision 58) are judged against once their file is
    read, from the fulls its waits landed: with ``by_state``, a key of a reloaded state at an epoch its part holds is
    dropped (:meth:`CopyFollower._take_held_files`), as held keys were. An epoch a full holds whole was let go unread
    when it landed (:meth:`CopyFollower._files_landed`).

    :ivar versions: each reloaded state's version (read-only), the newest landing's over an earlier one's
    :ivar incarnation: after a lost log, the incarnation the copy reads now; None otherwise
    :ivar by_state: whether the keys read are judged by state (a reload of some states landed), as held keys were
    """

    versions: Mapping[str | None, str]
    incarnation: str | None
    by_state: bool


def _held_by_reload(
    epoch: str,
    states: frozenset[str] | None,
    floor: tuple[str, int] | None,
    versions: Mapping[str | None, str] | None,
    incarnation: str | None,
) -> bool:
    """whether a full reloaded as the copy's held changes ask already holds the change of ``epoch`` heard while the
    table waited (decision 58): at or below the table's floor, or every state its keys name reloaded at a version that
    holds it. One judgment an epoch, never one a key.

    :param epoch: the epoch
    :ptype epoch: str
    :param states: the states its keys named; None when not named
    :ptype states: frozenset[str] | None
    :param floor: the reloaded full's floor (the table's oldest version), split; None when not judged by it
    :ptype floor: tuple[str, int] | None
    :param versions: each reloaded state's version; None when none is judged by state
    :ptype versions: Mapping[str | None, str] | None
    :param incarnation: after a lost log, the incarnation the copy reads now; None otherwise
    :ptype incarnation: str | None
    :return: whether it is held
    :rtype: bool
    """
    if held_by_full(epoch, floor, incarnation):
        return True
    if versions is None or not states:
        return False
    return all(
        state in versions and held_by_full(epoch, split_generation_token(versions[state]), incarnation)
        for state in states
    )


def _files_settled(state: _TableState) -> _TableState:
    """``state`` with each batch of keys heard with no epoch while it held changes by file name heard, once every
    change it held by file name at or before the newest held when the batch was heard is heard as keys (decision 58),
    in the order heard; and its judge let go once it holds none. As it is otherwise.

    Why by the newest held then, not until none is held (2026-12-07 amendment): every change heard of a table on delta
    files is held by file name now, so under back-to-back loads a table holds some at every pass, and a key of no epoch
    would wait for a moment none is held.

    :param state: the table's
    :ptype state: _TableState
    :return: the next state
    :rtype: _TableState
    """
    if state.full_after is not None:
        return state
    if not state.after_files and (state.files_judge is None or state.files_heard):
        return state
    oldest = min(map(_epoch_order, state.files_heard), default=None)
    due = 0
    for behind, _ in state.after_files:
        if oldest is not None and (behind is None or _epoch_order(behind) >= oldest):
            break
        due += 1
    judge = None if not state.files_heard else state.files_judge
    if not due and judge is state.files_judge:
        return state
    after = state.after_files
    state = replace(state, after_files=after[due:], files_judge=judge)
    for _, batch in after[:due]:
        state = state.heard_after(batch, batch.num_rows)
    return state


def _versions_arg(versions: Mapping[str | None, str]) -> tuple[tuple[str | None, str], ...]:
    """each state's version as the worker takes them: in order, the table's own (None) first.

    :param versions: each state's version
    :ptype versions: Mapping[str | None, str]
    :return: the pairs
    :rtype: tuple[tuple[str | None, str], ...]
    """
    return tuple(sorted(versions.items(), key=lambda item: (item[0] is not None, item[0] or "")))


def _clears_split(table: FollowedTable, state: _TableState) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    """a table's prefixes cleared, queued in order, split into those a pass names now and those that wait: a clear
    waits while a change held by file name at an older epoch may write its states (decision 58), or while an older
    clear of them waits; a clear or a change whose states are not known may be of any. Each clear's keys are then named
    after every older change of its states, never ahead of an older write under it.

    Why by state (2026-12-07 amendment of decision 58): every change heard is held by file name now, and a write in
    progress holds its states' changes in their files; judged by the oldest change of any state, a clear of a state no
    write holds would wait for the write too.

    :param table: the table
    :ptype table: FollowedTable
    :param state: its state
    :ptype state: _TableState
    :return: the clears named now, and those that wait, each in order
    :rtype: tuple[tuple[tuple[str, tuple[Mapping[str, str], ...]], ...], tuple[tuple[str, tuple[Mapping[str, str], ...]], ...]]
    """
    if not state.files_heard:
        return state.cleared, ()
    held = sorted((_epoch_order(epoch), entry.states) for epoch, entry in state.files_heard.items())
    due: list[Any] = []  # function-local: the clears named now, in order
    behind: list[Any] = []  # function-local: those that wait, in order
    waiting: set[str] = set()  # function-local: the states of a clear that waits
    unknown = False
    for item in state.cleared:
        at = _epoch_order(item[0])
        states = _prefix_states(table, item[1])
        older = [named for order, named in held if order < at]
        blocked = (
            unknown
            or any(named is None or states is None or bool(named & states) for named in older)
            or (states is None and bool(waiting))
            or (states is not None and bool(states & waiting))
        )
        if not blocked:
            due.append(item)
            continue
        behind.append(item)
        if states is None:
            unknown = True
        else:
            waiting.update(states)
    return tuple(due), tuple(behind)


def _clear_due(table: FollowedTable, state: _TableState) -> bool:
    """whether a table's prefixes cleared include one a pass names now (:func:`_clears_split`).

    :param table: the table
    :ptype table: FollowedTable
    :param state: its state
    :ptype state: _TableState
    :return: whether they do
    :rtype: bool
    """
    return bool(_clears_split(table, state)[0])


def _epoch_order(epoch: str) -> tuple[str, int]:
    """an epoch's place among a table's epochs: its incarnation and count (a token that is not one, first).

    :param epoch: the epoch
    :ptype epoch: str
    :return: its sort key
    :rtype: tuple[str, int]
    """
    return split_generation_token(epoch) or ("", -1)


@dataclass(frozen=True, slots=True, eq=False)
class _HeardSplit:
    """one table's batches heard split by the scopes a pass holds back for its bound
    (:func:`~threetears.core.collections.copy_key_work.heard_split`), on a thread, from the owner's snapshot.

    :ivar heard: the batches split (references), as the table held them
    :ivar taken: those of no scope held back
    :ivar kept: those of a scope held back
    :ivar kept_scopes: for a table whose state is only in its rows, each kept batch with its keys' states as found
        (:meth:`CopyFollower._heard_row_scopes`), carried so no later pass reads a file for them; empty otherwise
    """

    heard: tuple[Any, ...]
    taken: tuple[Any, ...]
    kept: tuple[Any, ...]
    kept_scopes: tuple[tuple[Any, Any], ...] = ()

    def leads(self, batches: tuple[Any, ...]) -> bool:
        """whether ``batches`` still begin with the batches split (by identity): only what was heard since follows.

        :param batches: the table's batches heard now
        :ptype batches: tuple[pyarrow.Table, ...]
        :return: whether they do
        :rtype: bool
        """
        return len(batches) >= len(self.heard) and all(
            now is then for now, then in zip(batches, self.heard, strict=False)
        )


@dataclass(frozen=True, slots=True, eq=False)
class _Deferral:
    """the scopes a pass holds back for :data:`PASS_STAGE_KEYS` (:meth:`CopyFollower._deferred_scopes`), and each
    table's batches heard split by them.

    Why the split (0.96.2, ``test_copy_start_budget``, markpace-mbp): a start from the volume with a night's deltas
    behind it (6.7M keys in 2,295 files, 51 states) took a state a pass, 51 passes, and each pass sent every key heard
    to the worker to be taken, the held-back ones sent back: the stage took 1.0 s plus 0.4 s a million keys left, 111
    of the start's 130 s. Split first, a pass takes only its own states' keys.

    :ivar scopes: the scopes held back; empty when the backlog fits
    :ivar splits: each table's split, by table
    :ivar cut: the scope this pass stages a slice of and leaves out of its change, kept staged beside the copy for the
        next pass (:meth:`CopyFollower._still`); empty when none is
    """

    scopes: frozenset[str]
    splits: Mapping[str, _HeardSplit]
    cut: frozenset[str] = frozenset()


_NO_SPLITS: Final[Mapping[str, _HeardSplit]] = frozen({})
_NO_DEFERRAL: Final = _Deferral(scopes=frozenset(), splits=_NO_SPLITS)


@dataclass(frozen=True, slots=True)
class _Take:
    """what a pass takes of one table's keys heard (on a thread, from the owner's snapshot of its batches).

    :ivar keys: the keys taken, each once, in key order: one row a key, its key columns as text
    :ivar pairs: each key taken at each epoch it was heard at (a key's stage from earlier passes' epochs included):
        the key columns, ``__epoch`` and ``__at`` (the key's position among :attr:`keys`), by position
    :ivar at: ``pairs``' positions, as numpy
    :ivar left: the keys at their epochs a write in progress holds the scope of (their key names it): left pending;
        None when none is
    :ivar left_keys: how many keys ``left`` holds
    :ivar later: whether some of them were heard past the generation read before the pass's stamp
        (:func:`~threetears.core.collections.copy_key_work.later_than`)
    :ivar fresh_pairs: per pair, whether the table's stage lacked it (numpy); None for every one
    :ivar fresh_keys: per key, whether the table's stage lacked it (numpy); None for every one
    """

    keys: Any
    pairs: Any
    at: Any
    left: Any
    left_keys: int
    later: bool = False
    fresh_pairs: Any = None
    fresh_keys: Any = None


def record_window(held: int | None, staged: int | None, newest: int) -> tuple[int, int]:
    """a record of recent deletes' window moved by a change naming ``newest`` (its highest row epoch): the table's
    newest applied epoch after it, the highest of ``held`` (the table's), ``staged`` (an earlier pass of the same
    stage's) and ``newest``, never lowered; and the minute its trim lets every bucket wholly below go, the wall minute
    of ``cleanup_floor`` of that epoch. Plain arithmetic on its arguments: no clock is read (owner's ruling,
    2026-12-05: the window moves only when the table applies a change).

    :param held: the table's newest applied epoch; None for none yet
    :ptype held: int | None
    :param staged: the newest epoch its stage already names; None for none
    :ptype staged: int | None
    :param newest: the change's highest row epoch
    :ptype newest: int
    :return: the newest applied epoch with the change, and the trim's minute
    :rtype: tuple[int, int]
    """
    moved = max((newest, *(epoch for epoch in (held, staged) if epoch is not None)))
    return moved, epoch_wall_ms(cleanup_floor(moved)) // _MINUTE_MS


def _scope_at(table: FollowedTable) -> tuple[str, int] | None:
    """a table's scope prefix and the key column naming its scope, when its key names it (:func:`taken_of`).

    :param table: the table
    :ptype table: FollowedTable
    :return: the prefix and the column's position; None when the key names no scope
    :rtype: tuple[str, int] | None
    """
    at = table.scope_in_key
    return None if table.scope is None or at is None else (table.scope[1], at)


def _hears(record: EpochChange) -> int:
    """how a record hears its delta file (:func:`~threetears.core.collections.copy_key_work.held_files_job`): one of
    several records of a split commit of rows (``part`` of a count above 1, each naming the commit's one file) its own
    listed keys alone (``HEAR_OWN``); a split whole-table change's prefix run (no keys listed) before its last, nothing
    (``HEAR_NONE``), the last the whole file once, at the write's epoch; any other record the whole file. Why
    (2026-12-18): each record of such a commit heard every key of the file at its own epoch, so a commit in R records
    was staged R times over.

    :param record: the record
    :ptype record: EpochChange
    :return: how it hears its file
    :rtype: int
    """
    part = record.part
    if part is None or part[1] <= 1:
        return HEAR_WHOLE
    if record.rows and not record.keys_unknown:
        return HEAR_OWN
    return HEAR_NONE if part[0] < part[1] - 1 else HEAR_WHOLE


def _write_parked(state: _TableState, held: frozenset[str] | None) -> Any:
    """the batch a table parked behind a write (:meth:`CopyFollower._park_behind_write`) that stays parked while a
    write holds ``held``: one still among its keys heard, every scope it was parked under still held, the table waiting
    for no file and no full. Taken again, each of its keys would only be put back (its scope is held). Once any of
    those scopes is released (the write committed or was abandoned) it is taken as any other batch is.

    :param state: the table's state
    :ptype state: _TableState
    :param held: the scopes a write in progress holds now; None when the caller judges every key heard as to read
    :ptype held: frozenset[str] | None
    :return: the batch; None when none stays parked
    :rtype: pyarrow.Table | None
    """
    parked, under = state.write_parked, state.write_parked_under
    if held is None or parked is None or not under or not under <= held or state.waiting:
        return None
    return parked if any(batch is parked for batch in state.heard) else None


def _forgotten(state: _TableState) -> tuple[Any, ...]:
    """the keys a table's wait past the held cap forgot, until the worker names their states (:attr:`FullWait.judge`):
    the copy lacks their changes until the full of those states reloads, so they hold their states as keys heard do.

    :param state: the table's state
    :ptype state: _TableState
    :return: the batches, read-only; empty for none
    :rtype: tuple[pyarrow.Table, ...]
    """
    after = state.full_after
    return after.judge if after is not None and after.judge else ()


def _unparked(state: _TableState, held: frozenset[str] | None) -> tuple[Any, ...]:
    """a table's batches heard, less the one parked behind a write while it holds ``held`` (:func:`_write_parked`).

    :param state: the table's state
    :ptype state: _TableState
    :param held: the scopes a write in progress holds now; None for every batch heard
    :ptype held: frozenset[str] | None
    :return: the batches, in the order heard
    :rtype: tuple[pyarrow.Table, ...]
    """
    parked = _write_parked(state, held)
    return state.heard if parked is None else tuple(batch for batch in state.heard if batch is not parked)


def _take_of(answer: tuple[Any, Any, Any, int, bool, Any, Any]) -> _Take:
    """a take from :func:`taken_of`'s answer: the pairs' positions read as numpy (the column's own buffer).

    :param answer: the keys, the pairs, those left pending, their keys' count, whether some were heard late, and the
        flags of the pairs and keys the stage lacked
    :ptype answer: tuple[pyarrow.Table, pyarrow.Table, pyarrow.Table | None, int, bool, numpy.ndarray, numpy.ndarray]
    :return: the take
    :rtype: _Take
    """
    keys, pairs, left, left_keys, later, fresh_pairs, fresh_keys = answer
    at = np.asarray(pairs.column(_AT).to_numpy(), dtype=np.int64)
    return _Take(
        keys=keys,
        pairs=pairs,
        at=at,
        left=left,
        left_keys=left_keys,
        later=later,
        fresh_pairs=fresh_pairs,
        fresh_keys=fresh_keys,
    )


def _taken(
    table: FollowedTable,
    batches: Sequence[Any],
    staged: Sequence[Any],
    held: frozenset[str],
    bar: str | None = None,
) -> _Take:
    """a pass's keys of one table from the batches heard (:func:`~threetears.core.collections.copy_key_work.taken_of`)
    in this process: on the loop, for a pass under :data:`_TAKEN_INLINE_KEYS` keys (:meth:`CopyFollower._taken_now`
    sends a larger one to the copy's worker process).

    :param table: the table
    :ptype table: FollowedTable
    :param batches: the batches heard, the owner's snapshot
    :ptype batches: Sequence[pyarrow.Table]
    :param staged: the keys at their epochs earlier passes staged and no apply has taken yet
    :ptype staged: Sequence[pyarrow.Table]
    :param held: the scopes a write in progress holds
    :ptype held: frozenset[str]
    :param bar: the table's generation read before the pass's stamp; None for none
    :ptype bar: str | None
    :return: the take
    :rtype: _Take
    """
    schema = _heard_schema(table.key)
    return _take_of(
        taken_of(
            table.key,
            _scope_at(table),
            table.delta_files,
            _joined(batches, schema),
            _joined(staged, schema) if staged else None,
            _scope_array(held) if held else None,
            bar,
        )
    )


@dataclass(frozen=True, slots=True)
class _EpochPlan:
    """the epochs a pass's keys of one opted-in table were heard at, each epoch's keys, oldest epoch first
    (:func:`~threetears.core.collections.copy_key_work.epoch_plan_of`).

    :ivar order: every epoch heard, oldest first (one incarnation's counts order them)
    :ivar positions: each epoch's keys, as their positions in the pass's keys: one run an epoch, in ``order``
    :ivar bounds: where each run starts (and the last ends)
    :ivar no_epoch: per key, heard with no epoch that orders it (none, or two incarnations')
    """

    order: tuple[str, ...]
    positions: Any
    bounds: Any
    no_epoch: Any


def _plan_ipc(pairs: Any) -> bytes:
    """a pass's pairs (``__epoch``, ``__at``) as IPC bytes for the copy's worker: the plan's hand-off, a copy of the
    columns' buffers (IO). Blocking: run it on a thread.

    :param pairs: the pairs
    :ptype pairs: pyarrow.Table
    :return: the bytes
    :rtype: bytes
    """
    return ipc_bytes(pairs)


def _column_ipc(batches: Sequence[Any], column: str) -> bytes:
    """one column of some batches as one IPC stream (a table of that column) for the copy's worker: their chunks
    joined, nothing copied, then their buffers copied into the stream (IO). Blocking: run it on a thread.

    :param batches: the batches
    :ptype batches: Sequence[pyarrow.Table]
    :param column: the column
    :ptype column: str
    :return: the bytes
    :rtype: bytes
    """
    return ipc_bytes(pa.concat_tables([batch.select([column]) for batch in batches]))


def _stage_cut_and_source(
    key: Sequence[str],
    take: _Take,
    staged: Any,
    left_out: Any,
    at: tuple[str, int] | None,
    row_scopes: Sequence[Any] | None,
    schema: Any,
) -> tuple[Any, Any, Any, Any, bytes | None]:
    """a pass's take cut for its stage (:func:`~threetears.core.collections.copy_key_work.stage_cut`: filters, a copy
    of the rows kept) and the hand-off of the column its scopes are found from: the staged keys' scope key column, or
    their rows' scopes; None for a table of no scope. Blocking: run it on a thread.

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param take: the pass's take
    :ptype take: _Take
    :param staged: per key, whether it was staged
    :ptype staged: numpy.ndarray
    :param left_out: per key, whether it was left pending
    :ptype left_out: numpy.ndarray
    :param at: the scope's prefix and key column, when the key names it
    :ptype at: tuple[str, int] | None
    :param row_scopes: for a table whose scope is in its rows, each page's staged keys with their rows' scopes; None
        otherwise
    :ptype row_scopes: Sequence[pyarrow.Table] | None
    :param schema: what a page of them holds (the key columns and ``__scope``, as text)
    :ptype schema: pyarrow.Schema
    :return: the staged pairs, the late pairs (None for none), the staged keys, the row scopes joined (None for a table
        whose scope is not in its rows), and the column's IPC or None
    :rtype: tuple[pyarrow.Table, pyarrow.Table | None, pyarrow.Table, pyarrow.Table | None, bytes | None]
    """
    pairs, late, kept = stage_cut(key, take.keys, take.pairs, staged, left_out, take.fresh_pairs)
    joined_scopes = None if row_scopes is None else _joined(row_scopes, schema)
    if at is not None:
        source: bytes | None = ipc_bytes(kept.select([key[at[1]]]))
    elif joined_scopes is not None:
        source = ipc_bytes(joined_scopes.select([_SCOPE]))
    else:
        source = None
    return pairs, late, kept, joined_scopes, source


def _scope_rows_lacked(key: Sequence[str], rows: Any, held: Sequence[Any]) -> tuple[Any, frozenset[str | None]]:
    """of a pass's staged keys with their rows' scopes (a table whose scope is in its rows), those the stage does not
    hold already, each key with its scope matched as text in Arrow, and every scope of them (one a scope). Blocking:
    run it on a thread.

    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param rows: the staged keys with their scopes (key columns as text, ``__scope``)
    :ptype rows: pyarrow.Table
    :param held: the stage's keys with their scopes
    :ptype held: Sequence[pyarrow.Table]
    :return: those of ``rows`` the stage lacks, and the distinct scopes of ``rows``
    :rtype: tuple[pyarrow.Table, frozenset[str | None]]
    """
    every = frozenset(pc.unique(rows.column(_SCOPE)).to_pylist())  # one a scope (a state), never a key
    known = [batch for batch in held if batch.num_rows]
    if not known or not rows.num_rows:
        return rows, every
    columns = [*key, _SCOPE]
    texts = joined_key_texts(pa.concat_tables([batch.select(columns) for batch in known]), columns)
    there = pc.fill_null(pc.is_in(joined_key_texts(rows, columns), value_set=texts), False)
    return rows.filter(pc.invert(there)), every


def _merge_ipc(
    keys: Any, held: Any, plan: _EpochPlan
) -> tuple[bytes, bytes, tuple[tuple[str, ...], bytes, bytes, bytes]]:
    """the merge's hand-off to the copy's worker: the pass's keys and the copy's rows of them as IPC, the plan's
    arrays as bytes; copies of their buffers (IO). Blocking: run it on a thread.

    :param keys: the pass's keys
    :ptype keys: pyarrow.Table
    :param held: the copy's rows of them
    :ptype held: pyarrow.Table
    :param plan: the epoch plan
    :ptype plan: _EpochPlan
    :return: the keys and the rows, IPC; the plan as :func:`~threetears.core.collections.copy_key_work.epoch_plan_job`
        answers it
    :rtype: tuple[bytes, bytes, tuple[tuple[str, ...], bytes, bytes, bytes]]
    """
    flags = np.asarray(plan.no_epoch, dtype=bool).tobytes()
    return (
        ipc_bytes(keys),
        ipc_bytes(held),
        (plan.order, plan.positions.astype(np.int64).tobytes(), plan.bounds.astype(np.int64).tobytes(), flags),
    )


@runtime_checkable
class _StagesDeltaFiles(Protocol):
    """a copy's backend whose apply worker reads a delta file it is handed by name (``copy_stages.SharedCopyStages``):
    what a file applied as it is (``copy_key_work.as_is_of``) is staged by, its rows never read here."""

    def stage_delta_file(
        self, stage: str, table: str, path: Path, *, rows: int, nbytes: int, checked: CheckedFile | None = None
    ) -> int:
        """stage the delta file at ``path`` (``rows`` rows, ``nbytes`` bytes) under ``stage``, its rows upserted after
        the stage's pages before it; the rows staged."""
        ...


@runtime_checkable
class _StagesCopyDrops(Protocol):
    """a copy's backend that counts the rows a writer's copy-only drops removed as let go (``copy_stages.
    SharedCopyStages``): the keys such a drop removed are staged as a drops page (``shared_copy.DROPS``), which its
    apply deletes as a keys page and counts. A backend with no let-go count (``cache.duckdb.DuckDBBackend``) is staged
    the keys page alone, as before."""

    def stage_drops(self, stage: str, table: str, key: Sequence[str], keys: Any) -> int:
        """add the keys a writer's copy-only drop removed to ``stage``, after its pages; the keys staged."""
        ...


@runtime_checkable
class _StagesRecords(Protocol):
    """a copy's backend that keeps a record of recent deletes beside some delta-file tables (``copy_stages.
    SharedCopyStages`` over ``shared_copy.SharedCopyBackend(records=)``): the merge builds the record's rows of the
    stamped deletes and clears it applied, in the copy's worker, and they are staged in the same change as the table's
    own rows. Any other backend keeps none and is staged nothing more."""

    def record_spec(self, table: str) -> RecordSpec | None:
        """what the merge builds ``table``'s record rows by; None for a table it keeps no record of."""
        ...

    def stage_record(self, stage: str, table: str, rows: Any) -> int:
        """add ``table``'s record rows to ``stage`` (a stage of ``table``), after its pages; the rows staged."""
        ...

    def stage_record_trim(self, stage: str, table: str, minute: int) -> None:
        """add to ``stage`` the trim of ``table``'s record: its buckets wholly below ``minute`` let go whole in the
        same change."""
        ...


class _ReadsStagedRows(Protocol):
    """a copy's backend that reads a stage's rows by key (the in-process copy's: ``DuckDBBackend.stage_rows_of_keys``
    through ``testing.published_copy.PublishedCopy``): what a merge's held rows of a table come from while its full is
    staged and not yet applied (:attr:`CopyFollower._held_from_full`). Blocking: on a thread."""

    def stage_rows_of_keys(self, stage: str, table: str, columns: Sequence[str], keys: Any, out: Sequence[str]) -> Any:
        """``stage``'s rows whose leading key ``columns`` equal a row of ``keys``, of ``out``; ``LookupError`` when the
        stage is not held."""
        ...


class _ReadsStagedParts(Protocol):
    """a copy's backend whose reload stages a full in the store's layout before it publishes (``copy_stages.
    SharedCopyStages``): what a merge's held rows of a table come from, read by key in the merge's worker, while its
    full is staged and not yet published (:attr:`CopyFollower._held_from_full`)."""

    async def staged_full_parts(self, stage: str, table: str, values: Collection[str] | None = None) -> StagedFullParts:
        """``table``'s full staged from ``stage``, once staged, as plain data for the worker (only ``values``' parts,
        for a full landed state by state); ``LookupError`` when no such reload waits to publish. On the event loop."""
        ...


def _reads_staged_parts(backend: object) -> TypeGuard[_ReadsStagedParts]:
    """whether a copy's backend hands a staged full's parts to the merge's worker (:class:`_ReadsStagedParts`), asked
    afresh at each call (:func:`_stages_merged_rows` says why not ``isinstance``)."""
    return callable(getattr(backend, "staged_full_parts", None))


def _reads_staged_rows(backend: object) -> TypeGuard[_ReadsStagedRows]:
    """whether a copy's backend reads a stage's rows by key (:class:`_ReadsStagedRows`), asked afresh at each call
    (:func:`_stages_merged_rows` says why not ``isinstance``)."""
    return callable(getattr(backend, "stage_rows_of_keys", None))


class _StagesMergedRows(Protocol):
    """a copy's backend whose stage holds tables of its store by reference (``copy_stages.SharedCopyStages``): a pass's
    merge and its pages are cut in the copy's worker and written to the store (``copy_key_work.merged_job`` with
    ``staging``), and staged as the worker wrote them, never read here. Each call blocking: on a thread."""

    def merged_rows_slot(self) -> tuple[str, str, int, int, str, bytes, int]:
        """a slot of the store for one table's pass, as plain data (``copy_key_work.merged_slot_plain``)."""
        ...

    def merged_rows(self, slot: tuple[str, str, int, int, str, bytes, int]) -> Mapping[str, Any]:
        """the slot's tables, claimed and mapped: each keeps its files while it is held, the store's to let go after."""
        ...

    def discard_merged_rows(self, slot: tuple[str, str, int, int, str, bytes, int]) -> None:
        """the slot let go unclaimed (its job failed, was abandoned, or its worker died)."""
        ...

    def merged_rows_version(self) -> SharedLease:
        """the copy's current version leased in the slot's store, for the worker to read the copy's rows of a pass's
        keys off it by key; the caller releases it."""
        ...


def _stages_merged_rows(backend: object) -> TypeGuard[_StagesMergedRows]:
    """whether a copy's backend stages a pass's merge in its store (:class:`_StagesMergedRows`): each of its four calls
    is there and callable on this backend, asked afresh at each call.

    **Why not** ``isinstance`` **on a runtime-checkable Protocol**: Python caches that answer per class (the ABC
    cache), so a backend whose class gains or loses one of the calls after a first check (a subclass, or a test setting
    ``merged_rows_slot`` to None to take the old path) was still answered from the cache: the old path's test failed
    with "'NoneType' object is not callable" whenever another test had checked a ``SharedCopyStages`` first
    (2026-12-07)."""
    return all(
        callable(getattr(backend, name, None))
        for name in ("merged_rows_slot", "merged_rows", "discard_merged_rows", "merged_rows_version")
    )


#: a pass's merge's room in the copy's store (:func:`_merge_room`): its slot, as plain data, and its version's lease
_MergeRoom = tuple[tuple[str, str, int, int, str, bytes, int], SharedLease]


def _merge_room(backend: _StagesMergedRows) -> _MergeRoom:
    """the copy's current version leased (the one the worker reads the copy's rows of the pass's keys off) and a slot
    reserved for the merge's stage, both of the backend's one store; the lease let go when no slot could be had.
    Blocking (locks, a sweep): on a thread.

    :param backend: the backend
    :ptype backend: _StagesMergedRows
    :return: the slot and the lease
    :rtype: _MergeRoom
    :raises LookupError: when nothing is published
    """
    lease = backend.merged_rows_version()
    try:
        return backend.merged_rows_slot(), lease
    except BaseException:
        lease.release()
        raise


def _merge_room_let_go(backend: _StagesMergedRows, room: _MergeRoom) -> None:
    """a merge's room let go unused: its slot discarded, its version's lease released. Blocking: on a thread.

    :param backend: the backend
    :ptype backend: _StagesMergedRows
    :param room: the slot and the lease
    :ptype room: _MergeRoom
    :return: nothing
    :rtype: None
    """
    slot, lease = room
    try:
        backend.discard_merged_rows(slot)
    finally:
        lease.release()


def _room_let_go_failed(done: asyncio.Future[Any]) -> None:
    """contain what letting a merge's room go raised, so it is logged and counted.

    :param done: the let-go, done
    :ptype done: asyncio.Future[Any]
    :return: nothing
    :rtype: None
    """
    failed = None if done.cancelled() else done.exception()
    if isinstance(failed, Exception):
        contain(failed, log=log, what="a pass's merge room (its slot, its version's lease) could not be let go")


def _let_go_when_taken(backend: _StagesMergedRows, taking: asyncio.Future[_MergeRoom]) -> None:
    """a merge's room its pass stopped waiting for (cancelled): let go on a thread once taken, never left holding the
    version or the slot.

    :param backend: the backend
    :ptype backend: _StagesMergedRows
    :param taking: the room being taken, done
    :ptype taking: asyncio.Future[_MergeRoom]
    :return: nothing
    :rtype: None
    """
    if taking.cancelled() or taking.exception() is not None:
        return
    releasing = asyncio.get_running_loop().run_in_executor(None, _merge_room_let_go, backend, taking.result())
    releasing.add_done_callback(_room_let_go_failed)


@dataclass(frozen=True, slots=True)
class _FromFiles:
    """a pass's rows of one opted-in table, merged from its epochs' files onto the copy's rows (on a thread).

    :ivar rows: the rows that exist after the change, typed as the rail answers them, in key position order
    :ivar at: each row's key's position in the pass's keys, ascending
    :ivar from_l3: per key, read from L3 by key instead (a fallback, counted)
    :ivar fallbacks: the keys read from L3, by why: their count and the files named (one a file, never one a key)
    :ivar applied: how many changes were applied from the files
    :ivar as_is: the files applied as they are (``copy_key_work.as_is_of``): each one's name, as its job verified it
        (``delta_files.CheckedFile.as_plain``) and its rows; staged by name after the pass's pages, so their rows are
        the last word on their keys (whose keys pages the pass stages with every other key's)
    :ivar dropped: per key, whether a writer's copy-only drop removed it (``HeldDeltaRows.dropped``): staged as a drops
        page too (:class:`_StagesCopyDrops`); None for none
    :ivar record: the rows of the table's record of recent deletes the merge built (:class:`_StagesRecords`); None
        for none
    :ivar newest: the highest row epoch the pass's change records name (their ``s_max``), one a commit: what moves the
        record's window (:attr:`_TableState.newest_applied`); None when none names one
    """

    rows: Any
    at: Any
    from_l3: Any
    fallbacks: Mapping[str, tuple[int, frozenset[str]]]
    applied: int
    as_is: tuple[tuple[str, tuple[int, int, int, int, int, bytes] | None, int], ...] = ()
    dropped: Any = None
    record: Any = None
    newest: int | None = None


@dataclass(frozen=True, slots=True)
class _MergedStage:
    """a pass's stage of one opted-in table as the copy's worker cut it into the store (:class:`_StagesMergedRows`):
    tables mapped from the store, staged by reference, and the flags the follower's bookkeeping needs.

    :ivar keys: the keys staged (key columns as text), mapped from the store
    :ivar rows: their rows, a table a file, mapped from the store
    :ivar scopes: for a table whose scope is in its rows, each staged key with its rows' scopes (copied out of the
        store, so the follower's bookkeeping never holds the store's files); None otherwise
    :ivar staged: per key of the take, whether the worker staged it
    :ivar left_out: per key of the take, whether it was left pending for a held scope
    :ivar by_l3: per key of the take, whether it is to be read from L3 and staged here
    :ivar as_is: the files applied as they are (:class:`_FromFiles`'s)
    :ivar dropped: per key of the take, whether a writer's copy-only drop removed it (:class:`_FromFiles`'s), read off
        the slot's flags; None for none
    :ivar record: the record rows to stage (:class:`_FromFiles`'s): the slot's judged rows, mapped from the store, and
        those of its unjudged clears found above the record; None for none
    :ivar newest: the highest row epoch the pass's change records name (:class:`_FromFiles`'s); None when none does
    """

    keys: Any
    rows: tuple[Any, ...]
    scopes: Any
    staged: Any
    left_out: Any
    by_l3: Any
    as_is: tuple[tuple[str, tuple[int, int, int, int, int, bytes] | None, int], ...] = ()
    dropped: Any = None
    record: Any = None
    newest: int | None = None


@dataclass(frozen=True, slots=True)
class _MergeInputs:
    """what a pass's merge of one opted-in table starts from (``CopyFollower._merge_inputs``), for both of its routes:
    the answer brought back (``CopyFollower._merge_from_files``) and the stage written to the store by the worker
    (``CopyFollower._merged_in_store``).

    :ivar plan: the epoch plan
    :ivar named: each epoch's file (one an epoch, a commit, never one a key)
    :ivar whys: each epoch naming no file, and why
    :ivar root: the delta files' directory; None for none
    :ivar flags: per key, whether a file applied as it is holds it; None for none
    :ivar as_is: the files applied as they are
    :ivar spec: the table's record of recent deletes, for a backend keeping one of it; None otherwise
    :ivar early: whether the record's entries were read for the pass's keys before the as-is check (a copy holding the
        row epoch); else they are read for the keys merged alone, beside the merge
    :ivar recorded: with ``early``, the record's entries reaching the pass's keys, IPC; empty otherwise or for none
    :ivar cleared: the record's rows of the clears of the files applied as they are that the merge never reads, IPC;
        empty for none
    :ivar newest: the highest row epoch the pass's change records name; None when none does
    :ivar since: the oldest minute bucket of the record the pass's read probes (``copy_key_work.record_since``, from
        its epochs' lowest stamps); None for every bucket
    """

    plan: _EpochPlan
    named: Mapping[str, str]
    whys: Mapping[str, str]
    root: Path | None
    flags: Any
    as_is: tuple[tuple[str, tuple[int, int, int, int, int, bytes] | None, int], ...]
    spec: RecordSpec | None
    early: bool
    recorded: bytes
    cleared: bytes
    newest: int | None
    since: int | None = None


def _copied(table: Any) -> Any:
    """a table's own copy, its buffers this process's (a mapped table's let go of the store's files). Blocking: on a
    thread.

    :param table: the table
    :ptype table: pyarrow.Table
    :return: the copy
    :rtype: pyarrow.Table
    """
    return from_ipc(ipc_bytes(table))


@dataclass(frozen=True, slots=True)
class _Staged:
    """what one table's keyed stage this pass holds: Arrow, built a page at a time.

    :ivar pairs: the keys staged at the epochs they were staged from (key columns, ``__epoch``)
    :ivar scopes: the keys staged with the scope of each row of them (key columns, ``__scope``)
    :ivar scope_set: the distinct scopes of :attr:`scopes` (one a state)
    :ivar late: the keys at their epochs left pending because a row of them is of a scope a write holds; None for none
    :ivar late_keys: how many keys ``late`` holds
    """

    pairs: Any
    scopes: Any
    scope_set: frozenset[str | None]
    late: Any
    late_keys: int


@dataclass(frozen=True, slots=True)
class _Kept:
    """a keyed stage less some keys (:meth:`CopyFollower._leave_out`).

    :ivar back: the keys taken out at the epochs they were staged from
    :ivar pairs: the keys kept at their epochs
    :ivar scopes: the keys kept with their scopes
    :ivar scope_set: the distinct scopes kept
    :ivar back_scopes: the keys taken out with their scopes
    :ivar back_scope_set: the distinct scopes of the keys taken out
    """

    back: Any
    pairs: Any
    scopes: Any
    scope_set: frozenset[str | None]
    back_scopes: Any
    back_scope_set: frozenset[str | None]


@dataclass(frozen=True, slots=True)
class _Keeping:
    """the keys of scopes left out of a change, kept staged beside the copy for a later change
    (:meth:`CopyFollower._leave_out`): their stage and its bookkeeping, held aside through the apply.

    :ivar change: the table's change as staged (its stages' names)
    :ivar pairs: the keys kept at the epochs they were staged from
    :ivar scopes: the keys kept with their scopes
    :ivar scope_set: the distinct scopes kept
    :ivar carry: the rows the stage carries, its own keys and those applied from it (:data:`KEPT_STAGE_ROWS`)
    :ivar copies: each of the change's stages with the stage holding its kept keys through the apply; empty when the
        whole stage is kept, in place, and none of it applied
    :ivar scope_counts: the rows kept of each scope (:attr:`CopyFollower._staged_scope_counts`)
    """

    change: StagedChange
    pairs: Any
    scopes: Any
    scope_set: frozenset[str | None]
    carry: int
    copies: tuple[tuple[str, str], ...]
    scope_counts: Mapping[str | None, int]


#: no rows of any scope
_NO_COUNTS: Mapping[str | None, int] = frozen()


def _stage_rows(scope_rows: Sequence[Any]) -> int:
    """the rows a keyed stage holds: its keys with their scopes (:attr:`CopyFollower._staged_scope_rows`), each key
    once a scope (:func:`~threetears.core.collections.copy_key_work.taken_of`'s flags), as the rows stage holds each key once. Never its keys at their
    epochs: a key staged from two loads' files is two of those and one row (the held-cap test's backlog, 2026-12-18:
    1,320,010 keys at epochs, 1,100,010 rows, counted as the former against :data:`KEPT_STAGE_ROWS`).

    :param scope_rows: the stage's batches of keys with their scopes
    :ptype scope_rows: Sequence[pyarrow.Table]
    :return: the rows
    :rtype: int
    """
    return sum(batch.num_rows for batch in scope_rows)


def _scope_counts(scopes: Any) -> dict[str | None, int]:
    """the rows of each scope among some keys with their scopes (key columns, ``__scope``): one count a scope (a
    state), never one a key, counted in Arrow. Function-local to the caller, read-only once kept.

    :param scopes: the keys with their scopes
    :ptype scopes: pyarrow.Table
    :return: the rows of each scope
    :rtype: dict[str | None, int]
    """
    if not scopes.num_rows:
        return {}
    counted = pc.value_counts(scopes.column(_SCOPE))
    return dict(
        zip(
            counted.field("values").to_pylist(),  # one a scope
            (int(count) for count in counted.field("counts").to_pylist()),
            strict=True,
        )
    )


def _counts_moved(
    held: Mapping[str | None, int],
    add: Mapping[str | None, int] | None = None,
    less: Mapping[str | None, int] | None = None,
) -> Mapping[str | None, int]:
    """a stage's rows of each scope with ``add`` staged and ``less`` taken out: a new mapping, ``held`` left as it is
    (replaced whole, never edited), a scope of none dropped.

    :param held: the rows of each scope held
    :ptype held: Mapping[str | None, int]
    :param add: the rows of each scope added; None for none
    :ptype add: Mapping[str | None, int] | None
    :param less: the rows of each scope taken out; None for none
    :ptype less: Mapping[str | None, int] | None
    :return: the rows of each scope after
    :rtype: Mapping[str | None, int]
    """
    moved = dict(held)  # function-local, frozen below
    for scope, count in (add or {}).items():
        moved[scope] = moved.get(scope, 0) + count
    for scope, count in (less or {}).items():
        moved[scope] = moved.get(scope, 0) - count
    return frozen({scope: count for scope, count in moved.items() if count > 0})


def _prefix_keys(columns: Sequence[str], lead: Sequence[str], last: Sequence[str]) -> Any:
    """one prefix shape's keys as a table of its columns as text (:func:`_prefix_batches`): the leading values on every
    row, a row a distinct value of the last column. Blocking: run it on a thread.

    :param columns: the prefix's key columns, in key order
    :ptype columns: Sequence[str]
    :param lead: the values of all but the last
    :ptype lead: Sequence[str]
    :param last: the last column's values
    :ptype last: Sequence[str]
    :return: the keys
    :rtype: pyarrow.Table
    """
    distinct = pc.unique(pa.array(last, pa.string()))
    held = {
        column: pa.repeat(pa.scalar(value, pa.string()), len(distinct))
        for column, value in zip(columns[:-1], lead, strict=True)
    }
    return pa.table({**held, columns[-1]: distinct})


def _key_prefix(table: FollowedTable, partition: Mapping[str, str]) -> bool:
    """whether a partition names the leading columns of the table's key: the one shape an index reads exactly (a key
    range), never the table.

    :param table: the table
    :ptype table: FollowedTable
    :param partition: the partition's columns and values
    :ptype partition: Mapping[str, str]
    :return: whether its columns are a key prefix
    :rtype: bool
    """
    return bool(partition) and set(partition) == set(table.key[: len(partition)])


def typed_text(kind: str, text: str) -> Any:
    """a value given as text (a record's partition, a key an epoch record names) as the L3 rail binds its column's type.

    Shared with the writer's recreation of a delta file (:mod:`~threetears.core.collections.delta_recreate`), which binds
    a record's keys and prefixes the same way.

    :param kind: the column's type tag
    :ptype kind: str
    :param text: the value
    :ptype text: str
    :return: the value
    :rtype: Any
    """
    if kind in (INT_TYPE, BIGINT_TYPE):
        return int(text)
    if kind == BOOL_TYPE:
        return text.lower() in ("true", "t", "1")
    if kind == NUMERIC_TYPE:
        return Decimal(text)
    if kind == DATETIMETZ_TYPE:
        return datetime.fromisoformat(text)
    if kind == DATE_TYPE:
        return date.fromisoformat(text)
    if kind == FLOAT_TYPE:
        return float(text)
    return text


def _prefix_batches(
    key: Annotated[Sequence[str], DeclaredKey], parts: Sequence[Mapping[str, str]]
) -> list[tuple[tuple[str, ...], tuple[str, ...], list[str]]]:
    """partitions grouped into reads: those of one shape (their columns, in key order, and the values of all but the
    last) are one read, every value of the last column bound at once, at most :data:`PREFIX_BATCH` a read.

    :param key: the table's key, whose order a prefix's columns take
    :ptype key: Sequence[str]
    :param parts: the partitions, each a key prefix or a held scope's column
    :ptype parts: Sequence[Mapping[str, str]]
    :return: ``(columns, leading values, the last column's values)`` per read
    :rtype: list[tuple[tuple[str, ...], tuple[str, ...], list[str]]]
    """
    grouped: dict[tuple[tuple[str, ...], tuple[str, ...]], dict[str, None]] = {}
    for part in parts:
        columns = tuple(sorted(part, key=lambda c: key.index(c) if c in key else len(key)))
        lead = tuple(part[c] for c in columns[:-1])
        grouped.setdefault((columns, lead), {})[part[columns[-1]]] = None
    return [
        (columns, lead, list(values)[start : start + PREFIX_BATCH])
        for (columns, lead), values in grouped.items()
        for start in range(0, len(values), PREFIX_BATCH)
    ]


@dataclass(frozen=True, slots=True)
class _ClearedCount:
    """what a pass's naming of its cleared prefixes did (:meth:`CopyFollower._keys_of_cleared_prefixes`), said on its
    line's ``before_stage``.

    :ivar keys: the keys the prefixes reached
    :ivar reads: the query worker jobs that read the copy under them
    :ivar parts: the parts of their tables those jobs searched
    """

    keys: int = 0
    reads: int = 0
    parts: int = 0


class FileRecreate(Protocol):
    """asks the writer to recreate one epoch's delta file, and answers how it went: the copy's side of
    :class:`~threetears.core.collections.delta_recreate.DeltaRecreateRequester` (a NATS request the lease holder alone
    answers), kept a protocol so the follower carries no NATS client.
    """

    async def __call__(self, table: str, file: str, epoch: str) -> str:
        """ask once; never raises for an answer the copy can wait out.

        :param table: the table
        :ptype table: str
        :param file: the file's name under the delta files' directory, as the epoch's record names it
        :ptype file: str
        :param epoch: the epoch whose record names it
        :ptype epoch: str
        :return: ``recreated``, ``present``, ``recovering``, ``no_writer``, ``failed``, ``pending`` (a load's intent
            whose writer may still be loading: asked again) or ``superseded`` (a later record applies the file)
        :rtype: str
        """
        ...


@runtime_checkable
class _StatesRecreate(Protocol):
    """asks the writer to fold some states of a table now and mark their parts current (0.96.1): the copy's side of
    :meth:`~threetears.core.collections.delta_recreate.DeltaRecreateRequester.full_of_states`, asked by a table
    waiting for the full of the states it held past its cap (:meth:`CopyFollower._ask_for_states`).
    """

    async def full_of_states(self, table: str, states: frozenset[str], at: str) -> str:
        """ask once; never raises for an answer the copy can wait out.

        :param table: the table
        :ptype table: str
        :param states: the states, as scopes
        :ptype states: frozenset[str]
        :param at: the generation the copy needs those parts current to
        :ptype at: str
        :return: ``recovering`` (the fold folds them), ``present``, ``no_writer`` or ``failed`` (asked again)
        :rtype: str
        """
        ...


@runtime_checkable
class _RangedRecreate(Protocol):
    """asks the writer to cut one state's part by run (decision 57): the copy's side of
    :meth:`~threetears.core.collections.delta_recreate.DeltaRecreateRequester.ranged_part`, asked by a start's back fill
    that met a swept state whose current part is not cut by run (:meth:`CopyFollower._replan`).
    """

    async def ranged_part(self, table: str, scope: str) -> str:
        """ask once; never raises for an answer the copy can wait out.

        :param table: the table
        :ptype table: str
        :param scope: the state, as a scope
        :ptype scope: str
        :return: ``ranged``, ``ranging``, ``unranged``, ``no_writer`` or ``failed``; any other word from a writer older
            than the ask
        :rtype: str
        """
        ...


@runtime_checkable
class _FullRecreate(Protocol):
    """asks the writer for a table's full the volume's current full lacks: the copy's side of
    :meth:`~threetears.core.collections.delta_recreate.DeltaRecreateRequester.full`. A ``recreate`` that has it is
    asked while a start waits for the full (module docstring, "No full is asked for too"); one without it asks nothing.
    """

    async def full(self, table: str) -> str:
        """ask once; never raises for an answer the copy can wait out.

        :param table: the table
        :ptype table: str
        :return: ``present``, ``recovering`` (the writer's fold publishes it; ``recovering: <its step>`` when the
            writer says how far its rebuild reads, ``rebuilding from L3: n of m tables read``, said in the copy's waiting
            status), ``no_writer`` or ``failed`` (asked again at the next look)
        :rtype: str
        """
        ...


@dataclass(frozen=True, slots=True)
class _FileWait:
    """one delta file a table waits for (decision 29): every change of the table is held until it reads. Immutable:
    the owner replaces it with what a look found (:meth:`CopyFollower._file_looked`), so a look whose wait was ended
    or replaced meanwhile is told apart by identity and discarded.

    :ivar epoch: the epoch whose record names it
    :ivar file: its name under the delta files' directory
    :ivar why: ``file_missing`` or ``file_unreadable``
    :ivar reach: what the file brings once it reads: ``keys`` (the keys the copy heard at the epoch, held pending),
        ``prefixes`` (a load's or a clear's: its prefixes and keys are heard from the file, as the registry would have
        told them) or ``keys_unknown`` (a commit too big to list: its keys are heard from the file)
    :ivar watch: whether the file is looked for; False for a commit too big to list whose table waits for the writer's
        recovery full instead (its file cannot be recreated by key)
    :ivar answer: the writer's last answer; None before it is asked
    :ivar scopes: the scopes (states) a commit too big to list touched, as its record names them
        (:attr:`~threetears.core.collections.registry.WantedFile.scopes`); None when the record names none, and for a
        keyed or a load's wait (their keys or prefixes say what they reach). Carried to the full the table then waits
        for (:attr:`FullWait.scopes`)
    :ivar prefixes: for a load's or a clear's wait (``prefixes``), the key prefixes its record names
        (:attr:`~threetears.core.collections.registry.WantedFile.prefixes`): the states it holds (:func:`_wait_states`);
        empty when the record named none (then it holds every state, as before 0.96.1)
    """

    epoch: str
    file: str
    why: str
    reach: str
    watch: bool = True
    answer: str | None = None
    scopes: frozenset[str] | None = None
    prefixes: tuple[Mapping[str, str], ...] = ()
    #: the wait is on a load's intent record (:attr:`~threetears.core.collections.registry.WantedFile.intent`): its load
    #: may still run. Said only (the wait's lines at INFO), never judged on
    intent: bool = False
    #: for a load's unconfirmed file judged here with no writer (:meth:`CopyFollower._confirmed_here`), the head of the
    #: table's log it was judged to: walked again only once the head moves
    judged_to: str | None = None
    #: the writer's answers in a row that ask again (``no_writer``, ``failed``), and the monotonic time before which it
    #: is not asked again: each such answer doubles the wait from ``file_poll_seconds`` to the longest of
    #: ``retry_waits`` (:meth:`CopyFollower._file_looked`); the file itself is still looked for at every poll
    asks: int = 0
    ask_after: float = 0.0

    def say(self) -> str:
        """the wait, for the status.

        :return: a line
        :rtype: str
        """
        asked = "not yet asked the writer" if self.answer is None else f"the writer answered {self.answer}"
        touched = f"; its commit touched {', '.join(sorted(self.scopes))}" if self.scopes else ""
        return f"{self.file} of epoch {self.epoch}: {self.why}; {asked}{touched}"


def _wait_states(table: FollowedTable, wait: _FileWait) -> frozenset[str] | None:
    """the states a file wait holds back, besides the keys the table heard (which name their own): none for a keyed
    wait (its keys are held heard); for a load's or a clear's wait, the states its record's prefixes name; None when
    they are not known (a commit too big to list, a prefix naming no state, a record naming no prefix): every state.

    Why (0.96.1, cobalt prod 2026-12-01): a load's intent record names its file unconfirmed before the load's first
    commit, and its wait held every scope, though the record names the states the load writes. Back-to-back LSF loads
    left no gap between such waits, so the reports site's label held all 1,261 scopes and its version never moved.

    :param table: the table
    :ptype table: FollowedTable
    :param wait: the wait
    :ptype wait: _FileWait
    :return: the states, as scopes; or None
    :rtype: frozenset[str] | None
    """
    if wait.reach == "keys":
        return frozenset()
    if wait.reach != "prefixes":
        return None
    return _prefix_states(table, wait.prefixes)


def _complete_states(table: FollowedTable, wait: _FileWait) -> frozenset[str] | None:
    """every state a waited-for file's commit wrote, when known: the scopes its record names complete, or, for a load's
    or a clear's record (which names none), the states its prefixes name (:func:`_prefix_states`); None otherwise.
    What a wait for the full that covers the file reloads, and what ends the file's wait once those states' parts hold
    its epoch.

    :param table: the table
    :ptype table: FollowedTable
    :param wait: the wait
    :ptype wait: _FileWait
    :return: the states, as scopes; or None
    :rtype: frozenset[str] | None
    """
    if wait.scopes is not None or wait.reach != "prefixes":
        return wait.scopes
    return _prefix_states(table, wait.prefixes)


def _prefix_states(table: FollowedTable, prefixes: Sequence[Mapping[str, str]]) -> frozenset[str] | None:
    """the states some key prefixes of ``table`` name, each prefix naming its state column; None when one names none,
    there are none, or the table has no scope: then they may reach every state.

    A load's or a clear's prefixes are every row its change wrote, so these states are complete for it: what a wait for
    its full reloads (:func:`_reload_states`) and what a wait for its file holds back (:func:`_wait_states`).

    :param table: the table
    :ptype table: FollowedTable
    :param prefixes: the prefixes
    :ptype prefixes: Sequence[Mapping[str, str]]
    :return: the states, as scopes; or None
    :rtype: frozenset[str] | None
    """
    if not prefixes or table.scope is None:
        return None
    column = table.scope[0]
    if any(column not in prefix for prefix in prefixes):
        return None
    return frozenset(table.scope_of(prefix[column]) for prefix in prefixes)


@dataclass(frozen=True, slots=True)
class _HeardScopes:
    """the scopes a waiting table's keys heard name, found ahead of a label in the copy's worker process
    (:meth:`CopyFollower._heard_scopes`): by table, the batches judged and the scopes they name.

    :ivar tables: by table, the batches judged (each by its identity) and the scopes their keys name: read-only
    :ivar batches: the batches judged, held so an identity stays theirs while the label is made
    """

    tables: Mapping[str, tuple[frozenset[int], frozenset[str]]]
    batches: tuple[Any, ...] = ()


#: no batch judged ahead: a label judges each one itself
_NO_HEARD_SCOPES: Final = _HeardScopes(tables=frozen())


class _FileWaitError(PicklesWhole, RuntimeError):
    """a pass found a key's epoch file missing or unreadable: the table waits for it, its keys held (decision 29).

    Not a ``LookupError``: a pass reads that as its stages lost with the apply worker.
    """

    def __init__(self, table: str, file: str, epoch: str, why: str) -> None:
        super().__init__(f"{table}: delta file {file} of epoch {epoch}: {why}")
        self.table = table
        self.file = file
        self.epoch = epoch
        self.why = why


class _PartlyStaged(PicklesWhole, Exception):
    """a table's keyed read failed while its stage was whole: the pages it finished (``staged``; None for none) are
    kept with the table's earlier stage, and its caller raises ``cause`` as the pass's failure
    (:meth:`CopyFollower._stage`). Raised only where every keys page staged has its rows page beside it.
    """

    def __init__(self, cause: Exception, staged: _Staged | None) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.staged = staged


@dataclass(frozen=True, slots=True)
class FollowedTable:
    """one table a :class:`CopyFollower` keeps whole.

    :ivar name: the table, as L3 and the copy both name it
    :ivar key: its primary key's columns, in declared order: the order a change record names a key's values in. For a
        versioned L3 table (``TableSchema(row_epoch=row_versions(...))``) the logical key, never L3's stored key: L3
        keeps a version of a key a write (its primary key the key, then the epoch), the copy one row a key, each key's
        newest live version (append-only L3, chunk 4)
    :ivar columns: the columns the copy holds, each read from L3 (``name`` and ``column_type``); every key column is one
    :ivar order: a unique column order an index of L3 serves, for the first warm's pages; the key when empty
    :ivar partition_order: a unique column order an index led by a load's constant columns serves, for the pages of a
        load's rows (a run's, a state's at a version); the key when empty
    """

    name: str
    key: KeyColumns
    columns: tuple[Column, ...]
    order: tuple[str, ...] = ()
    partition_order: tuple[str, ...] = ()
    #: every column L3 holds and its type tag, the copy's or not: a load's partition may name a column the copy does
    #: not hold (a version stamp), which the read of its rows still filters on
    l3_kinds: tuple[tuple[str, str], ...] = ()
    #: the scope each row belongs to, as the writer's seqlock names scopes: ``(column, prefix)``, a row's scope being
    #: ``prefix + str(row[column])`` (``("join_state_code", "state:")``). A write touches the scope of every row it
    #: writes, so while a write is in progress the follower still applies every scope it does not hold. None: the
    #: table's changes apply only at a settled stamp (a write in progress holds all of them back). Its column is the
    #: table's declared state column (DeclaredScope): a state's rows of the copy are read pinned by it
    scope: Annotated[tuple[str, str] | None, DeclaredScope] = None
    #: the table opts in to delta files (:attr:`~threetears.core.collections.schema_backed.TableSchema.delta_files`):
    #: each epoch's changes are applied from the file its record names, read off the shared volume, merged onto the
    #: row the copy holds, never read from L3 (``docs/design-pod-delta-files.md``, decisions 3, 4 and 19). A missing or
    #: unreadable file is waited for while the writer recreates it, never read from L3 (decision 29)
    delta_files: bool = False
    #: a per-run table's ``(run column, time column, *newest by)``: its rows are runs' (the run column a key column),
    #: each row carrying its run's time. A start from the volume then loads it newest first: each group's newest run
    #: (by the time, never the run's number) of every state before readers are let in, then the older runs, newest to
    #: oldest, in segments of at most :data:`START_SEGMENT_ROWS` while the copy serves (:meth:`CopyFollower._back_fill`).
    #: A group is a key without its run column, and with the columns after the time (none by default), each value of
    #: which keeps its own newest run: a reader taking the newest run of each model, say, names the model column, so
    #: no model's newest run waits for the back fill (``copy_parts.newest_runs``). None: the table loads whole at the
    #: start
    runs: tuple[str, ...] | None = None
    #: a table the copy derives (never followed) kept across scopes, at most this many rows: its rows are replaced by
    #: key (the keys a change's derived pages name, ``shared_copy.Applied.derived_keys``), never whole, and a change's
    #: settle sees every scope of it, not only the change's. Declared with no scope it is one part, its checkpoint part
    #: patched by those keys (the first shape); declared with a scope (a key column) it is a part per scope value in
    #: the copy and in the checkpoint, so a change rewrites its own scopes' parts alone (``copy_parts.PartRule.across``,
    #: ``copy_checkpoint.CopyCheckpoints.follow``; owner's ruling 2026-12-11 19:45Z). The bound is enforced: the apply
    #: refuses a part over it (``copy_parts.PartRule.across_scopes``), the checkpoint a table over it. None: the table
    #: is followed, or derived by its scope
    across_scopes: int | None = None
    #: the table's keep rule declared as data (``TableSchema.delta_keep_units``): the copy keeps, beside it, each
    #: group's held units (:attr:`held_units`, a derived table of 3tears' own, kept per change by key). None for none
    keep_units: KeepNewestUnits | None = None

    def __post_init__(self) -> None:
        if self.keep_units is not None:
            # a unit off the key's lead, a column the copy neither holds nor computes, a scoped table's unit or group
            # without its scope column: refused here, never first in the apply worker
            self.keep_units.checked_against(
                tuple(self.key),
                frozenset(column.name for column in self.columns),
                None if self.scope is None else self.scope[0],
            )
        if self.across_scopes is not None and (
            self.across_scopes < 1 or (self.scope is not None and self.scope[0] not in self.key)
        ):
            raise ValueError(
                f"{self.name}: a table kept across scopes declares a positive row bound, and a scope only by a key "
                f"column; got scope {self.scope!r} and bound {self.across_scopes!r}"
            )
        if self.runs is not None:
            if len(self.runs) < 2:
                raise ValueError(f"{self.name}: runs names its run column and its time column, then any newest by")
            run, *run_columns = self.runs
            if run not in self.key:
                raise ValueError(f"{self.name}: its run column {run!r} must be a key column")
            held_names = {column.name for column in self.columns}
            missing_runs = [column for column in run_columns if column not in held_names]
            if missing_runs:
                raise ValueError(f"{self.name}: the copy must hold its runs' time and newest-by columns {missing_runs}")
        versions = versioned_table(self.name, l3=True)
        if versions is not None and tuple(self.key) != versions.key:
            # every read of it the follower makes (keyed, a prefix's pages, a whole read) answers each logical key's
            # newest live version, one row a key: a copy keyed otherwise would hold a row a version (the epoch in its
            # key), or fold two keys into one
            raise ValueError(
                f"{self.name} is versioned (append-only L3): its copy is keyed by the logical key {list(versions.key)}, "
                f"one row a key, never L3's stored key with {versions.epoch!r}; got {list(self.key)}"
            )
        held = {column.name for column in self.columns}
        missing = [column for column in self.key if column not in held]
        if missing:
            raise ValueError(f"{self.name}: the copy must hold every key column; {missing} is not among its columns")
        if self.scope is not None and self.scope[0] not in held:
            raise ValueError(f"{self.name}: the copy must hold its scope column {self.scope[0]!r}")
        # a keyset read pages past the last row's values of its order: an order that is not unique skips every row
        # sharing the cursor's values at each page boundary, so the copy would hold fewer rows than L3 under L3's
        # epochs. Unique here means it holds every key column
        for named, order in (("order", self.order), ("partition_order", self.partition_order)):
            short = [column for column in self.key if order and column not in order]
            if short:
                raise ValueError(
                    f"{self.name}: {named} {list(order)} is not unique: a keyset read by it skips rows at page "
                    f"boundaries; it must hold every key column, missing {short}"
                )

    def scope_of(self, value: Any) -> str:
        """the scope a row whose scope column holds ``value`` belongs to.

        :param value: the scope column's value
        :ptype value: Any
        :return: the scope, as the writer's seqlock names it
        :rtype: str
        """
        assert self.scope is not None  # noqa: S101 -- asked only of a scoped table
        return f"{self.scope[1]}{value}"

    @property
    def instant_keys(self) -> frozenset[str]:
        """the key columns of a ``timestamptz`` column (``DATETIMETZ_TYPE``): each matched by its instant's one
        canonical text (:func:`~threetears.core.collections.epoch_change.key_text` with ``instant``), because the
        rail, a delta file, an epoch record and a change note spell one instant in different texts.

        :return: the columns
        :rtype: frozenset[str]
        """
        return frozenset(
            column.name for column in self.columns if column.name in self.key and column.column_type == DATETIMETZ_TYPE
        )

    @property
    def scope_in_key(self) -> int | None:
        """where the scope column sits in the key, or None when the key does not hold it (or the table has no scope).

        :return: its index
        :rtype: int | None
        """
        if self.scope is None or self.scope[0] not in self.key:
            return None
        return self.key.index(self.scope[0])

    @classmethod
    def of(
        cls, schema: TableSchema, *, columns: Sequence[str] | None = None, order: Sequence[str] = ()
    ) -> FollowedTable:
        """a table as its schema declares it.

        :param schema: the table's schema
        :ptype schema: TableSchema
        :param columns: the columns the copy holds, by name; every column when None
        :ptype columns: Sequence[str] | None
        :param order: a unique column order an index serves, for the first warm
        :ptype order: Sequence[str]
        :return: the table
        :rtype: FollowedTable
        """
        key = schema.primary_key if isinstance(schema.primary_key, tuple) else (schema.primary_key,)
        wanted = None if columns is None else set(columns)
        held = tuple(c for c in schema.columns if wanted is None or c.name in wanted)
        kinds = tuple((c.name, c.column_type) for c in schema.columns)
        return cls(
            name=schema.name,
            key=tuple(key),
            columns=held,
            order=tuple(order),
            l3_kinds=kinds,
            delta_files=schema.delta_files,
            keep_units=schema.delta_keep_units,
        )

    @property
    def held_units(self) -> FollowedTable | None:
        """the held-units table the copy keeps beside this one when it declares a keep rule as data (:attr:`keep_units`):
        a derived table (L3 holds none) named ``<table>__held_units``, scoped like this one, keyed by the rule's group
        then its unit (``KeepNewestUnits.held_key``) so a group's held units are one key prefix, each row a unit's
        largest order value in the group (``unit_order``, null for none) and whether it holds a row of the group with
        no order value (``unit_unordered``). List it with the copy's derived tables (its part declaration, its
        checkpoint), and give the backend the rule (``SharedCopyBackend(keeps=)``), which keeps it per change by key.

        :return: the table; None for a table with no rule as data
        :rtype: FollowedTable | None
        """
        rule = self.keep_units
        if rule is None:
            return None
        held = {column.name: column for column in self.columns}
        computed = rule.computed_types
        columns = [
            Column(name, computed[name]) if name in computed else replace(held[name], nullable=False)
            for name in rule.held_key
        ]
        return FollowedTable(
            name=KeepNewestUnits.held_name(self.name),
            key=rule.held_key,
            columns=(*columns, Column(HELD_ORDER, BIGINT_TYPE, nullable=True), Column(HELD_UNORDERED, BOOL_TYPE)),
            scope=self.scope,
        )

    @property
    def read_order(self) -> tuple[str, ...]:
        """the columns the first warm pages on.

        :return: :attr:`order`, or the key
        :rtype: tuple[str, ...]
        """
        return self.order or self.key

    def kind(self, column: str) -> str:
        """a column's type tag.

        :param column: a column the copy holds, or one its L3 table holds
        :ptype column: str
        :return: its type tag
        :rtype: str
        :raises ValueError: when neither names it
        """
        for held in self.columns:
            if held.name == column:
                return held.column_type
        for name, kind in self.l3_kinds:
            if name == column:
                return kind
        raise ValueError(f"{self.name}: neither the copy nor its schema names {column!r}")

    def key_cast(self, column: str) -> str:
        """the SQL type a key column's text is cast to.

        :param column: a key column
        :ptype column: str
        :return: the type
        :rtype: str
        """
        kind = next(c.column_type for c in self.columns if c.name == column)
        return sql_cast(kind)

    def held_key(self, column: str, alias: str | None = None) -> str:
        """a key column as the copy's semi-join on some keys compares it (``WHERE (<held keys>) IN (SELECT <keys cast
        by key_cast> FROM ({KEYS}))``): cast to its type (:meth:`key_cast`) when the rail answers it as text
        (:func:`~threetears.core.collections.schema_backed.rail_text`) though its type is not text, else as it is held.

        Why: the copy holds a ``DATETIMETZ_TYPE`` column as its ISO text (VARCHAR), and DuckDB's ``IN`` compares no
        VARCHAR with the ``TIMESTAMPTZ`` its key is cast to (a Binder Error that failed every pass of a copy of a table
        keyed by a timestamp, reports' ``result_snapshots_by_id``, 2026-11-24), where the ``=`` join the semi-join
        replaced (2026-11-23) cast the copy's text implicitly. Cast so, a key matches the instant it names, as the join
        matched it, whatever text form (``+00`` or ``+00:00``, a ``T`` or a space) the copy or the key carries. A text
        or BIGINT column is compared uncast.

        :param column: a key column
        :ptype column: str
        :param alias: the copy table's alias in the statement; None names the column bare
        :ptype alias: str | None
        :return: the column's SQL
        :rtype: str
        """
        held = quote_identifier(column) if alias is None else f"{alias}.{quote_identifier(column)}"
        cast = self.key_cast(column)
        return f"CAST({held} AS {cast})" if cast != "text" and rail_text(self.kind(column)) else held


@dataclass(frozen=True, slots=True)
class _KeyedRead:
    """how some keys' rows of one table are read from L3: :func:`~threetears.core.keyed.read_keyed_arrow` over the
    table's key, each key column's values bound as one text array and joined to the table on its key.

    On PostgreSQL and YugabyteDB the join is answered by the primary key, a lookup a key (``EXPLAIN`` shows an
    index scan of the key, never a scan of the table): its cost is the keys', whatever the table holds.

    :ivar casts: each key column's SQL type, its text cast back to
    :ivar types: each column's Arrow type, as the rail answers it
    """

    casts: tuple[str, ...]
    types: Mapping[str, Any]

    @classmethod
    def of(cls, table: FollowedTable) -> _KeyedRead:
        """the read of ``table``'s rows by key.

        :param table: the table
        :ptype table: FollowedTable
        :return: the read
        :rtype: _KeyedRead
        """
        return cls(casts=tuple(table.key_cast(column) for column in table.key), types=rail_arrow_types(table.columns))


def _stamp_table_of(
    stamp_table: str | None,
    settled: Callable[[], Awaitable[Any]],
    tables: Sequence[FollowedTable],
) -> str | None:
    """the table the writer's stamp is kept in, whose row messages wake the follower: the one named, else derived from
    ``settled`` when it is a ``ScopeEpochs.settled``; None for a follower none of whose tables has a scope, whose keys
    no write can hold.

    :raises ValueError: when a table has a scope and the stamp table is neither named nor derivable
    """
    if stamp_table is not None:
        return stamp_table
    epochs = getattr(settled, "__self__", None)
    if isinstance(epochs, ScopeEpochs):
        return epochs.table_name
    scoped = sorted(table.name for table in tables if table.scope is not None)
    if not scoped:
        return None
    raise ValueError(
        f"{scoped} have a scope a write may hold: pass stamp_table=, the table the writer's stamp is kept in "
        "(ScopeEpochs' own, ScopeEpochs.table_name), or settled=ScopeEpochs.settled to derive it; without it a "
        "follower holding a write's keys never hears another replica commit it"
    )


@dataclass(frozen=True, slots=True)
class PartialStamp:
    """what a copy holds while a write is in progress: every scope the write does not hold at its committed epoch, and
    each scope it holds at the epoch the copy last applied it at.

    A reader of a held scope reads its last settled version; a reader of any other reads the newest committed. The
    stamp the follower labels a change with when its ``settled`` answered :class:`Unsettled` (with each scope's epoch
    and the scopes the write touched).

    :ivar epochs: each scope's epoch as the copy holds it
    :ivar held: the scopes the write in progress holds, each at an older epoch than L3's rows may be
    :ivar version: the last committed write's version, when the writer's record names it
    :ivar withheld: of ``held``, the scopes held only because a write that died part way (or a commit) withheld them
        and no write has touched them since (``EpochSnapshot.withheld``, ``Unsettled.withheld``): never a scope a write
        in progress touched, nor one held for this pass's own lag (left out of the change, or waiting). Its writer reads
        it to load such a scope again (``writer_drops``' "A scope a dead write withheld")
    """

    epochs: Mapping[str, int]
    held: frozenset[str]
    version: int | None = None
    withheld: frozenset[str] = frozenset()

    def epoch(self, scope: str) -> int:
        """one scope's epoch as the copy holds it; 0 for a scope it holds at none.

        :param scope: the scope
        :ptype scope: str
        :return: the epoch
        :rtype: int
        """
        return self.epochs.get(scope, 0)


class _Poke(asyncio.Event):
    """the event that asks for a pass, counting what asked from outside the pass: a key or file heard, the stamp moved,
    a wait ended. A pass's own "the next pass takes the rest" (:meth:`due`) sets it uncounted.

    Why (local run 18, 2026-12-08, ``diagnosis-copy-spins-past-bound-run18``): a pass past the bound that staged
    nothing asked for the next pass itself, which did the same, twice a second with no end. Counted, such a pass tells
    its own asking from anything heard while it ran, and waits when nothing was (:meth:`CopyFollower._catch_up`).

    :ivar wakes: how many times anything but a pass's own bound asked
    """

    def __init__(self) -> None:
        super().__init__()
        self.wakes = 0

    def set(self) -> None:
        """ask for a pass: something new to read or judge.

        :return: nothing
        :rtype: None
        """
        self.wakes += 1
        super().set()

    def due(self) -> None:
        """ask for a pass because this pass left part of a backlog for the next (the bound): not counted as a wake.

        :return: nothing
        :rtype: None
        """
        super().set()


def _current_said(label: Any, held: frozenset[str], deferred: frozenset[str] = frozenset()) -> str:
    """the status a labelled copy says: "current" only when its label is the writer's stamp itself; under a
    :class:`PartialStamp`, how many scopes it holds at an older epoch, and why.

    Why (replay run 20, 2026-11-29): the status said "current" whenever no write was in progress at the pass's first
    stamp, though the pass had left scopes out of its change (the stamp moved under them while it read) or found a
    table waiting, and the copy's label kept those scopes at their older epochs.

    :param label: the stamp the copy is labelled with
    :ptype label: Any
    :param held: the scopes the pass held back: a write in progress's at its first stamp, and ``deferred``
    :ptype held: frozenset[str]
    :param deferred: the scopes it held back for its bound (:data:`PASS_STAGE_KEYS`), no write's. Why (local start on
        0.96.3, 2026-12-02): merged into ``held``, a settled start's backlog said "42 held by a write in progress"
    :ptype deferred: frozenset[str]
    :return: the status text
    :rtype: str

    A scope a dead write withheld is said as that, by the one rule its writer's readiness judges it by
    (``scope_standing.scope_standings``: only withheld, ``PartialStamp.withheld``). Why (reports' prod, 2026-12-20,
    write 4309 abandoned): its 441 scopes no later write had committed were said "held by a write in progress" for an
    hour after the close, with no write in progress.
    """
    if not isinstance(label, PartialStamp):
        return "current"
    standing = scope_standings(label.held, held=label.held, withheld=label.withheld)
    dead = standing.withheld
    rest = standing.held
    bound = rest & deferred
    by_write = (rest & held) - deferred
    behind = rest - held - deferred
    why = []
    if dead:
        why.append(f"{len(dead)} withheld by a dead write (loaded again only by a load replacing it)")
    if by_write:
        why.append(f"{len(by_write)} held by a write in progress")
    if bound:
        why.append(f"{len(bound)} left for the next pass (backlog bound)")
    if behind:
        why.append(f"{len(behind)} left out of the change or waiting, read again by the next pass")
    if not why:
        why.append("a write in progress, holding none of them")
    return f"current to every scope but {len(label.held)}: {'; '.join(why)}"


def _finished_bounds(stamp: Any, held: frozenset[str], seen: Mapping[str, int] = _NO_BOUNDS) -> Mapping[str, int]:
    """each held state whose finished loads a pass may apply though it is held, with its committed bound
    (:func:`~threetears.core.collections.complete_copy.committed_bounds`): a change file of version ``V`` is finished
    for the state when ``V`` is at most the bound. Under a write in progress, the states it holds; at a settled stamp,
    the states a commit or a dead write withheld (its pending ones), bounded by :func:`_withheld_bounds`, the one rule
    for those. Empty for a state no version applies to (today's rule: it waits for the commit that moves it). One
    entry a state, never one a key.

    :param stamp: what ``settled`` answered at the pass's start
    :ptype stamp: Any
    :param held: the scopes the write holds, or a settled stamp's pending ones
    :ptype held: frozenset[str]
    :param seen: each scope's committed epoch in the record read before the pass's generations (a settled stamp's
        bound alone)
    :ptype seen: Mapping[str, int]
    :return: the bounds, read-only
    :rtype: Mapping[str, int]
    """
    if not held:
        return _NO_BOUNDS
    if not isinstance(stamp, Unsettled):
        return _withheld_bounds(stamp, held, seen)
    return _bounds_of(stamp, held)


def _bounds_of(stamp: Unsettled, held: AbstractSet[str]) -> Mapping[str, int]:
    """``committed_bounds`` of the held scopes it names a version for, as a read-only mapping: one entry a state.

    :param stamp: the writer's record, with its rows holding each scope
    :ptype stamp: Unsettled
    :param held: the scopes wanted
    :ptype held: AbstractSet[str]
    :return: the bounds
    :rtype: Mapping[str, int]
    """
    table = committed_bounds(stamp)
    scopes = table.column("scope").to_pylist()  # one a state, never one a key
    values = table.column("bound").to_pylist()
    return frozen(
        {scope: int(bound) for scope, bound in zip(scopes, values, strict=True) if bound is not None and scope in held}
    )


def _withheld_bounds(stamp: Any, scopes: AbstractSet[str], seen: Mapping[str, int]) -> Mapping[str, int]:
    """THE rule a copy judges a withheld scope's changes by (Design A of ``design-dead-write-rows-stay-out``, the
    owner's ruling of 2026-12-13: a row counts for a state only once that state has committed at the row's own write),
    in one place so it can be tightened in one place: each scope's bound, a change of it by write version ``V``
    counting (applied, and no reason to call the scope held) exactly when ``V`` is at most the bound. Used by the
    pass's take of a settled stamp's withheld states (:func:`_finished_bounds`) and by the label
    (:meth:`CopyFollower._caught_withheld`); a scope absent from the answer has no change that counts (held as before).

    The bound is ``complete_copy.committed_bounds`` (the fold's restart takes the same one): S's committed epoch,
    lowered for each row still holding S pending to that lane's own last commit of S and to ``|pending| - 1``. WHY not
    S's bare epoch (the study "The exact rule with two lanes", 2026-12-13): another lane's commit can move S's epoch
    past a dead write's version without that write ever committing S, and the bare epoch would then let its part-way
    rows through. A record naming no rows (``holders`` absent or empty: a writer's record that is not ``ScopeEpochs``')
    gives S's epoch alone. And no bound at all this pass unless ``seen``, the record read before the pass read any table's
    generation, already had S at the same epoch: every commit it names is heard by the pass, while a commit after it
    may not be, and a dead write's change that commit replaced would be applied without it. The next pass judges S
    again (late, never wrong).

    Why at all (reports' dev, 2026-12-13 16:15Z): with every change of a withheld scope held back, a copy started from
    the volume or a checkpoint held back the commits after its start point as well as the dead write's, never said it
    held the scope at its committed epoch, and labelled 36 withheld states "held" for good; the forecast loader spun
    about 340 empty loads in ten minutes. Pure: the stamp already read, nothing else; one entry a scope.

    :param stamp: what ``settled`` answered
    :ptype stamp: Any
    :param scopes: the withheld (or pending) scopes to bound
    :ptype scopes: AbstractSet[str]
    :param seen: each scope's committed epoch in the record read before the pass's generations
    :ptype seen: Mapping[str, int]
    :return: the bounds, read-only
    :rtype: Mapping[str, int]
    """
    epochs = getattr(stamp, "epochs", None)
    if not scopes or not isinstance(epochs, Mapping):
        return _NO_BOUNDS
    holders = getattr(stamp, "holders", None)
    if not holders or not isinstance(holders, Mapping):
        # a record naming no rows holding a scope (not ``ScopeEpochs``'): its epoch alone
        bounds: Mapping[str, int] = {scope: int(epochs[scope]) for scope in scopes if scope in epochs}
    elif isinstance(stamp, Unsettled):
        bounds = _bounds_of(stamp, scopes)
    else:
        # the writer's rows holding each scope, read as a write in progress's are
        bounds = _bounds_of(
            Unsettled(
                "settled, with scopes withheld",
                epochs=epochs,
                pending=frozenset(scopes),
                holders=holders,
                lane_epochs=getattr(stamp, "lane_epochs", frozen()),
                laned=bool(getattr(stamp, "lanes", frozenset())),
            ),
            scopes,
        )
    return frozen(
        {scope: bound for scope, bound in bounds.items() if seen.get(scope) == epochs.get(scope)}  # one a state
    )


def _epochs_of(stamp: Any) -> Mapping[str, int]:
    """each scope's committed epoch as the writer's record says, the record's own mapping (nothing copied): what a later
    pass knows every commit at or below of is heard (:attr:`CopyFollower._epochs_seen`). Empty for a stamp naming no
    scope.

    :param stamp: what ``settled`` answered
    :ptype stamp: Any
    :return: the epochs, read-only
    :rtype: Mapping[str, int]
    """
    scoped = _scoped(stamp)
    return _NO_BOUNDS if scoped is None else scoped[0]


def _withholding(stamp: Any) -> frozenset[str]:
    """every scope a row of the writer's record withholds (a negative ``pending``: a dead write's or a commit's
    withhold), whether or not a write has touched it since, and every scope it says is only withheld: the scopes a
    part folded before the commit gate may hold a dead write's rows of (:class:`UngatedFullRefusedError`).

    :param stamp: what ``settled`` answered
    :ptype stamp: Any
    :return: the scopes
    :rtype: frozenset[str]
    """
    holders = getattr(stamp, "holders", None)
    marked: set[str] = set()  # function-local: one a scope
    if isinstance(holders, Mapping):
        for key, mark in holders.items():
            if int(mark) >= 0:
                continue
            # a scope's own row, or a lane's mark ``*lane:<name>|<scope>``
            _, separator, scope = str(key).removeprefix(LANE_PREFIX).partition(LANE_MARK_SEPARATOR)
            marked.add(scope if str(key).startswith(LANE_PREFIX) and separator else str(key))
    return frozenset(marked) | frozenset(getattr(stamp, "withheld", frozenset()))


def _scoped(stamp: Any) -> tuple[Mapping[str, int], frozenset[str]] | None:
    """a writer's record as each scope's epoch and the scopes a write in progress holds; None for a stamp that names
    no scope (the follower then applies only at a settled stamp, compared whole).

    :param stamp: what ``settled`` answered, or a label
    :ptype stamp: Any
    :return: the epochs and the held scopes
    :rtype: tuple[Mapping[str, int], frozenset[str]] | None
    """
    if isinstance(stamp, PartialStamp):
        return stamp.epochs, stamp.held
    epochs = getattr(stamp, "epochs", None)
    if not isinstance(epochs, Mapping):
        return None
    # a settled stamp's pending scopes are those a commit withheld (ScopeEpochs' "A commit may withhold scopes"): held
    # as a write in progress's are, at the epoch the copy has, so their rows a write left part way are never applied
    held = frozenset(getattr(stamp, "pending", frozenset()))
    return epochs, held


class FollowerPhase(StrEnum):
    """what a follower is doing."""

    STARTING = "starting"
    WARMING = "warming"
    FOLLOWING = "following"
    WAITING = "waiting"
    BEHIND = "behind"
    FAILING = "failing"
    STOPPED = "stopped"


@dataclass(slots=True)
class FollowerStatus:
    """what a follower says of itself.

    :ivar phase: what it is doing
    :ivar stamp: the writer's stamp the copy holds every table at; None until it holds one
    :ivar behind: the tables whose log the registry is behind on, with why: its reason
        (:data:`~threetears.core.collections.registry.BEHIND_REASONS`), as ``collection_epoch_behind_total`` labels it
    :ivar pending: keys heard and not yet applied, by table
    :ivar rows: each table's rows, as last counted
    :ivar applied: changes applied since start
    :ivar relabelled: passes since start that only relabelled the copy (nothing to apply, a new stamp): no apply
    :ivar last_apply_seconds: how long the last change took, from the first stamp read to the commit
    :ivar failures: passes failed in a row since the last good one; at :data:`FAILING_AFTER` the phase is FAILING
    :ivar behind_since: when the first of those failed (None while passes succeed): the copy serves the change it held
        then
    :ivar waiting_for_full: each opted-in table reset or recreated while the follower ran, waiting for the writer to
        publish its full on the delta-files volume (never read from L3), onto why it is still waiting; every other
        table keeps being followed meanwhile
    :ivar waiting_for_file: each opted-in table waiting for a missing or unreadable delta file the writer recreates
        (decision 29), onto which file and why; its changes are held meanwhile, every other table followed
    :ivar full_reach: each table in :attr:`waiting_for_full` whose wait is for lost or deleted delta files of commits
        too big to list that each named the states it touched, onto those states (decision 54 (c)); a table waiting for
        the whole table's full (a reset, a lost log, a record naming no states) is not in it
    :ivar held_files: each table holding changes by file name (decision 58 and its 2026-12-07 amendment: every
        change heard of a table on delta files, never held as keys), onto how many files (epochs) it holds; read from
        the follower's state at each call
    :ivar held_file_keys: each table holding changes by file name, onto the keys they name (counted in
        :attr:`pending` for a table not waiting for its full): :attr:`pending` less these is what it holds as keys
    :ivar held_keys: each table waiting for its full, onto the keys it still holds as keys (heard before the wait
        began, or with no epoch to name a file by): what :attr:`pending` leaves out of a waiting table
    :ivar detail: a line for an operator
    """

    phase: FollowerPhase = FollowerPhase.STARTING
    stamp: Any = None
    behind: Mapping[str, str] = field(default_factory=frozen)
    pending: Mapping[str, int] = field(default_factory=frozen)
    rows: Mapping[str, int] = field(default_factory=frozen)
    applied: int = 0
    relabelled: int = 0
    last_apply_seconds: float | None = None
    failures: int = 0
    behind_since: datetime | None = None
    waiting_for_full: Mapping[str, str] = field(default_factory=frozen)
    waiting_for_file: Mapping[str, str] = field(default_factory=frozen)
    full_reach: Mapping[str, tuple[str, ...]] = field(default_factory=frozen)
    held_files: Mapping[str, int] = field(default_factory=frozen)
    held_file_keys: Mapping[str, int] = field(default_factory=frozen)
    held_keys: Mapping[str, int] = field(default_factory=frozen)
    detail: str = ""


class _HeldFile(NamedTuple):
    """one change a table holds by file name (:attr:`_TableState.files_heard`): what names it, never its keys.

    :ivar states: the states its keys name; None when the table's key names no state
    :ivar keys: how many keys it named, for the gauge and the pass's bound
    :ivar version: the write version its delta file's name carries (``delta_files.delta_file_version``, decision 53),
        kept when the change is heard, from the file the registry tells with its keys (``on_keys_with_file``): no read
        of the log. A change heard with no file named learns it from its record when a pass reads that record for its
        take (:meth:`CopyFollower._take_files_of`), the one read of it option A makes. None: not known (heard by a
        peer's broadcast or this process's own write and not yet read, an older writer's record naming no file, a file
        of the older name). Why (order B3 of ``design-copy-applies-finished-loads-under-a-write``): a pass judges a
        held change finished, and so applies it under a write in progress, by this version against the state's
        committed bound (``complete_copy.committed_bounds``); a change whose version is None keeps today's rule
    """

    states: frozenset[str] | None
    keys: int
    version: int | None = None


@dataclass(frozen=True, slots=True)
class _WithheldLook:
    """what a pass judged ahead, with awaits, of the withheld scopes it may find the copy holds at their committed
    epoch (:meth:`CopyFollower._withheld_look`): one small value a pass, never one a key.

    :ivar bounds: each withheld scope's bound (:func:`_withheld_bounds`): a change of it counts at or below it
    :ivar candidates: the withheld scopes worth judging
    :ivar named: by table, the held states its keys heard as keys name (:meth:`CopyFollower._heard_held_states`)
    :ivar batches: by table, the batches heard those names were judged from, by identity
    """

    bounds: Mapping[str, int] = field(default_factory=frozen)
    candidates: frozenset[str] = frozenset()
    named: Mapping[str, frozenset[str] | None] = field(default_factory=frozen)
    batches: Mapping[str, frozenset[int]] = field(default_factory=frozen)


#: no withheld scope to judge
_NO_WITHHELD_LOOK: Final = _WithheldLook()


@dataclass(frozen=True, slots=True)
class _FinishedTake:
    """what a pass's take of finished loads' changes under a write gave (:meth:`CopyFollower._take_held_files`, orders B4
    and B5 of design "the copy applies finished loads under a write"): one small value a pass, never one a key.

    :ivar ready: the held states this pass took finished changes of, applied as if no write held them
    :ivar fixed: the batches those takes added to the keys heard (by identity), and those of a table of no scope taken
        to its committed bound: staged with the write's states they finished free (:meth:`CopyFollower._catch_up`)
    :ivar cut: of ``ready``, the states taken in part (past the pass's room alone): kept staged until whole
    :ivar left: the states a pass past its bound left in their files (whole states across every table,
        :meth:`CopyFollower._bound_plan`): held back in the label, the status and what listeners are told
    :ivar records: by table, each epoch's change record the take read (one an epoch, never one a key): the pass's
        stage merges from them, never reading the log for them again (:meth:`CopyFollower._merge_inputs`)
    :ivar files: the files the take read keys off, counted: said on the pass's line
    :ivar keys: the keys those files gave, counted: said on the pass's line
    """

    ready: frozenset[str] = frozenset()
    fixed: frozenset[int] = frozenset()
    cut: frozenset[str] = frozenset()
    left: frozenset[str] = frozenset()
    records: Mapping[str, Mapping[str, Any]] = _NO_TABLE_RECORDS
    files: int = 0
    keys: int = 0


@dataclass(frozen=True, slots=True)
class _StageSources:
    """what a pass's stage read, by source: counts and seconds a pass, said on its line ("copy follower pass
    applied"); never a key or a row. Replaced whole by the owner as each source is read (:meth:`CopyFollower._stage`).

    Why: on the dev replay a forecast update's pass staged 34k or 72k rows in 1.3-2.4 s either way, and its line said
    one ``stage`` total, so which source cost the time (files as they are, the merge from files, keyed reads of L3)
    could not be told, nor the next fix sized.

    :ivar as_is_files: delta files staged by name, applied as they are (:meth:`CopyFollower._stage_as_is`)
    :ivar as_is_rows: the rows those files hold, as their entries count them (the apply reads them, never the stage)
    :ivar as_is_seconds: the seconds staging them by name took
    :ivar merged_rows: the rows merged from the epochs' files onto the copy's (:meth:`CopyFollower._merge_from_files`,
        :meth:`CopyFollower._merged_in_store`)
    :ivar merged_seconds: the seconds the merge and its pages took
    :ivar keyed_keys: the keys read from L3 by key (:meth:`CopyFollower._rows_from_l3`)
    :ivar keyed_rows: the rows those reads gave
    :ivar keyed_seconds: the seconds those reads took
    :ivar held_parts: the copy's parts the merge worker searched for the pass's held rows, by key
        (``copy_key_work.merged_job``'s ``held_at``)
    :ivar held_rows_probed: the rows that read probed (``copy_key_work.merged_job``'s last figures): a change's keys' binary searches,
        never the rows the copy keeps. Why (dev replay 8, 2026-12-11): the stage grew with the copy's kept rows as the
        night went on, the read hashing the whole table, and the line could not say so
    :ivar held_unordered_parts: of those parts, the ones probed whole by hash for not saying they are in key order
    :ivar record_buckets: the minute buckets the pass's reads of the table's record of recent deletes probed
        (:meth:`CopyFollower._recorded`)
    :ivar record_probes: the record keys those reads searched for (``copy_follower_record_probes_total``'s count)
    :ivar record_seconds: the seconds those reads took, inside ``merged_seconds``. Why (dev replay 11, 2026-12-11):
        the same 34,001-row forecast pass's merge rose from 0.30 s to 1.42 s over twelve minutes while the held read
        stayed flat and files per version fell; the record grows a minute bucket a minute and every bucket was probed,
        and the line could not say so
    """

    as_is_files: int = 0
    as_is_rows: int = 0
    as_is_seconds: float = 0.0
    merged_rows: int = 0
    merged_seconds: float = 0.0
    keyed_keys: int = 0
    keyed_rows: int = 0
    keyed_seconds: float = 0.0
    held_parts: int = 0
    held_rows_probed: int = 0
    held_unordered_parts: int = 0
    record_buckets: int = 0
    record_probes: int = 0
    record_seconds: float = 0.0

    def said(self) -> dict[str, dict[str, int | float]]:
        """the sources as the pass's line says them.

        :return: each source's counts and seconds
        :rtype: dict[str, dict[str, int | float]]
        """
        return {
            "delta_as_is": {
                "files": self.as_is_files,
                "rows": self.as_is_rows,
                "seconds": round(self.as_is_seconds, 3),
            },
            "merged_from_files": {"rows": self.merged_rows, "seconds": round(self.merged_seconds, 3)},
            "keyed_read": {
                "keys": self.keyed_keys,
                "rows": self.keyed_rows,
                "seconds": round(self.keyed_seconds, 3),
            },
            "held_read": {
                "parts": self.held_parts,
                "rows_probed": self.held_rows_probed,
                "unordered_parts": self.held_unordered_parts,
            },
            "record": {
                "buckets": self.record_buckets,
                "probes": self.record_probes,
                "seconds": round(self.record_seconds, 3),
            },
        }


@dataclass(frozen=True, slots=True, eq=False)
class _TableState:
    """one followed table's working state, the owner's (decision 37): what it heard and has not staged, and what it
    waits for. Immutable: a transition builds the next record (:func:`dataclasses.replace`) and the owner puts it in
    :attr:`CopyFollower._states` in one assignment, so a table's state changes in one replacement, and a reader (the
    status, a coroutine across an await, a thread) sees the old record or the new one, never a mix.

    Why one record (boundary review R-4, 2026-11-26): the same state was spread over nine maps keyed by table, which
    every transition had to update together by hand, each a different subset; nothing checked that a new transition
    touched the right ones. Never compared by value (``eq=False``): it holds Arrow batches, whose ``==`` compares
    every row.

    :ivar heard: the keys heard and not yet staged: immutable batches (key columns as text, ``__epoch``), each a
        change heard, never edited
    :ivar heard_count: the keys heard and not yet staged, counted (a key heard twice since the last pass counts twice
        until the pass takes them): the status's ``pending``. Kept beside ``heard``, never derived from it: a batch put
        back names how many keys it is (:meth:`CopyFollower._put_back`)
    :ivar partitions: the loads' partitions heard and not yet applied: each the columns its rows hold and their values
        (one a load's prefix, never one a key)
    :ivar whole: why the table is read again whole at the next apply (:data:`WHOLE_READ_WHYS`): a cold start, a
        schema change, or an older writer's whole-table record mid-roll; a second drop before the read is the same
        read. None: no whole read is due
    :ivar cleared: for a table that opts in to delta files, the key prefixes a delta file cleared, with the epoch its
        record names, heard and not yet turned into the keys they reach
        (:meth:`CopyFollower._keys_of_cleared_prefixes`); one a clear, never a key. Always empty for any other table
    :ivar full_after: the full the table waits for, reset or recreated while the follower ran (:class:`FullWait`):
        it is reloaded from the volume alone, never read from L3 (:meth:`CopyFollower._wait_for_reload`). What is heard
        of it meanwhile is held by file name (:attr:`files_heard`, decision 58; a key heard with no epoch stays in its
        batch), taken by no pass (:meth:`CopyFollower._take`), and judged against the full once it is reloaded
        (:meth:`CopyFollower._reload_from_volume`). None: it waits for none
    :ivar file_waits: each delta file the table waits for (decision 29), by name: nothing of the table is staged or
        applied until every one reads (its keys, partitions and prefixes stay held, in order). Empty: it waits for none
    :ivar held_count: changes heard since the table began waiting for files and still held
        (:data:`HELD_WHILE_WAITING_CAP`), never the backlog pending before the wait (:meth:`CopyFollower._parked`);
        None once it holds none (its gauge at zero)
    :ivar whole_left_out: the scopes the table's staged whole read left out because a write held them (their
        partitions queued, read once the write commits), with the rows left out of each: a partition of one is never
        dropped as covered by that read (:meth:`CopyFollower._stage_partitions`), and each step that reads or keeps
        them says so. Empty when no whole read is staged
    :ivar parked: for a table whose load waits hold only their own states (:meth:`CopyFollower._light_holds`), the
        batch a pass put back of those states' keys (compared by identity): a pass takes it again only beside something
        heard since, or once the waits change, so a wait never makes every pass an empty apply. None: none parked
    :ivar emptied: the epoch of a reset heard from its delta file (the clear, the one empty prefix) and not yet staged:
        the next pass empties the copy's table (its parts replaced by name, no row of the old table read) and stages the
        keys heard after it onto nothing (:meth:`CopyFollower._clear_heard`). Everything heard before it was let go
        when it was heard. None: no reset is due
    :ivar listed: each epoch a catch-up from the durable list applied from its delta file
        (``CollectionRegistry.catch_up_from_list``), onto (the file, whether keys-only, its entry's ``s_min`` and
        ``s_max``, None for a writer's from before the field): the merge applies those epochs from these files
        (:meth:`CopyFollower._merge_from_files`), never asking the log for records its retention took, and the as-it-is
        check takes the range from here (``copy_key_work.as_is_routed_of``). Let go once the table is current
        (:meth:`CopyFollower._catch_up`). Empty: none
    :ivar heard_scopes: for a table whose state is only in its rows, batches of ``heard`` (each by its identity) with
        their keys' states as a pass past :data:`PASS_STAGE_KEYS` found them off their delta files
        (:meth:`CopyFollower._heard_row_scopes`): an Arrow column a batch, null where not known. A later pass plans
        from it and reads no file for them. Why (2026-12-06): read again every pass, a 1.8M-key backlog cut at 250,000
        keys read every remaining file eight times. A pair whose batch is no longer heard is let go when the batches
        are replaced (:meth:`heard_now`)
    :ivar write_parked: the keys a pass put back because a write in progress holds their scope, as one batch of
        ``heard`` (by its identity): no pass takes it again while every scope of ``write_parked_under`` is still held
        (:func:`_write_parked`, :meth:`CopyFollower._park_behind_write`). They stay heard keys at their epochs:
        nothing is timed, capped or forgotten. Why (2026-12-06, a load from empty,
        ``diagnosis-serving-cold-start-memory``): every pass while a write held a scope took its keys and put them
        back, 136.7M keys taken and 2,813 s of the follower in one load, for 1.7M keys held. None: none parked
    :ivar write_parked_under: the write's scopes ``write_parked`` was parked under: every key of it is of one of them.
        Empty when none is parked
    :ivar files_heard: the changes heard while the table waits for its full, held by what names them and never by
        their keys (decision 58 of ``docs/design-pod-delta-files.md``): each epoch heard (whose record names its delta
        file) onto the states its keys name (None when the table's key names no state) and how many keys it named.
        One entry an epoch, never one a key. Turned into keys from the files once the wait ends
        (:meth:`CopyFollower._take_held_files`), a pass at a time; an epoch whose file cannot be had then stays,
        and the table waits for the file (decision 29). Why (local run 15, 2026-12-07): kept as key batches while two LSF
        tables waited 9-12 min for fulls, 0.85-3.8M keys heard, they took the serving process's live mmapped blocks from
        4 MiB to 2,998 MiB and the pod was killed for memory. Every change heard while any is held joins them, so they
        apply in epoch order, each once. Why a pass at a time once the full lands: run 15's table waited 17 min while
        some 3.8M of its rows were written and fulls came 9-11 min apart, so the files newer than the full can name
        millions of keys; heard at once they were the same pile, only later. Empty: none held
    :ivar files_judge: what the keys of :attr:`files_heard` are judged against once read, from the fulls the table's
        waits landed (:class:`_FilesJudge`); None when no full landed since it began holding by file name
    :ivar files_confirmed: each load's file a later record applied while no wait for it stood, onto that record's
        epoch (:meth:`CopyFollower._read_by_later_record`): a load's intent naming it heard after that (the registry
        applying the confirm first) begins no wait. One entry a load, let go once the intent is heard or the
        registry's mark passes the epoch (no record before it is told after that). Why (local run 15, 2026-12-07): 15
        intents were applied after the record confirming their file, and the copy waited for a file already
        confirmed, once 52 s, once into the 03:11 cap trip. Empty: none
    :ivar after_files: keys heard with no epoch while the table waits for its full or holds changes by file name, each
        batch with the newest epoch held by file name when it was heard: they name no file, and a pass reads them as
        they are now (a key of no epoch is read by key, as before), so a batch is heard only once every change held by
        file name at or before that epoch is, never ahead of an older one (:func:`_files_settled`). Empty: none
    :ivar put_back: the batches of ``heard`` (by identity) a pass put back from a worker's answer
        (:meth:`CopyFollower._put_back`): measured alone in the process's memory report, nothing else. Each is a select
        over the answer's bytes, which keeps the whole answer alive. Let go with its batch (:meth:`heard_now`,
        :meth:`parked_behind_write`, :meth:`covered_by_whole`), so it never keeps a batch ``heard`` let go of; one
        joined with others into the parked batch is measured as that batch (``write_parked``). Why
        (local run 16, 2026-12-07): the serving process's large blocks rose to 861 MiB with Arrow's pool at 1 MiB, and
        these were a prime suspect nothing measured. Empty: none
    """

    heard: tuple[Any, ...] = ()
    heard_count: int = 0
    partitions: tuple[Mapping[str, str], ...] = ()
    whole: str | None = None
    cleared: tuple[tuple[str, tuple[Mapping[str, str], ...]], ...] = ()
    full_after: FullWait | None = None
    file_waits: Mapping[str, _FileWait] = field(default_factory=frozen)
    held_count: int | None = None
    whole_left_out: Mapping[str, int] = field(default_factory=frozen)
    parked: Any = None
    emptied: str | None = None
    listed: Mapping[str, tuple[str, bool, int | None, int | None]] = field(default_factory=frozen)
    #: for a table the copy keeps a record of recent deletes of: the highest row epoch a change applied to it named
    #: (its records' ``s_max``), never lowered. The record's window is ``cleanup_floor`` of it, so the window moves only
    #: when the table applies a change, and a quiet table keeps its record (owner's ruling, 2026-12-05): no clock is
    #: read, no timer runs. None until a change names one
    newest_applied: int | None = None
    heard_scopes: tuple[tuple[Any, Any], ...] = ()
    write_parked: Any = None
    write_parked_under: frozenset[str] = frozenset()
    files_heard: Mapping[str, _HeldFile] = field(default_factory=frozen)
    files_judge: _FilesJudge | None = None
    after_files: tuple[tuple[str | None, Any], ...] = ()
    files_confirmed: Mapping[str, str] = field(default_factory=frozen)
    put_back: tuple[Any, ...] = ()

    @property
    def files_heard_keys(self) -> int:
        """how many keys the changes held by file name (:attr:`files_heard`): what the held gauge says of them.

        :return: the keys
        :rtype: int
        """
        return sum(entry.keys for entry in self.files_heard.values())

    def file_heard(self, epochs: Mapping[str, _HeldFile]) -> _TableState:
        """this state with each epoch of ``epochs`` (its states, keys and version) held by file name, joined to any entry
        of the same epoch heard before (its states unioned, an unnamed state staying unnamed; its keys added; its version
        the one known, an epoch's record naming one file). An entry heard before whose states were looked up off its
        file (:meth:`CopyFollower._held_file_states`) keeps them when the same epoch is heard again naming none: they
        are its one file's, so the file is never read again for them.

        :param epochs: each epoch heard: the states its keys name (None: not named), how many keys, its write version
        :ptype epochs: Mapping[str, _HeldFile]
        :return: the next state
        :rtype: _TableState
        """
        joined: dict[str, _HeldFile] = {}  # function-local: one entry an epoch heard now
        for epoch, entry in epochs.items():
            had = self.files_heard.get(epoch)
            if had is None:
                joined[epoch] = entry
                continue
            if entry.states is None:
                both = had.states
            else:
                both = None if had.states is None else had.states | entry.states
            version = had.version if had.version is not None else entry.version
            joined[epoch] = _HeldFile(both, had.keys + entry.keys, version)
        return replace(self, files_heard=with_entries(self.files_heard, joined))

    @property
    def waiting(self) -> bool:
        """whether the table waits for a delta file or for its full: what it heard is held, not a pass's to apply.

        :return: whether it waits
        :rtype: bool
        """
        return self.full_after is not None or bool(self.file_waits)

    @property
    def current(self) -> bool:
        """whether nothing of the table is left to read: no key heard, no partition, no whole read, no prefix cleared,
        no wait.

        :return: whether it is current
        :rtype: bool
        """
        return (
            not self.heard
            and not self.files_heard
            and not self.after_files
            and not self.partitions
            and self.whole is None
            and not self.cleared
            and self.emptied is None
        )

    def heard_after(self, batch: Any, count: int) -> _TableState:
        """this state with ``batch`` heard after what it heard.

        :param batch: the keys at their epochs
        :ptype batch: pyarrow.Table
        :param count: how many keys they are
        :ptype count: int
        :return: the next state
        :rtype: _TableState
        """
        return replace(self, heard=(*self.heard, batch), heard_count=self.heard_count + count)

    def heard_ahead(self, batches: tuple[Any, ...], count: int) -> _TableState:
        """this state with ``batches`` put back pending, ahead of what it heard since.

        :param batches: the keys at their epochs
        :ptype batches: tuple[pyarrow.Table, ...]
        :param count: how many keys they are
        :ptype count: int
        :return: the next state
        :rtype: _TableState
        """
        return replace(self, heard=(*batches, *self.heard), heard_count=self.heard_count + count)

    def heard_now(self, heard: tuple[Any, ...]) -> _TableState:
        """this state holding ``heard`` as every key it heard, counted.

        :param heard: the keys at their epochs
        :ptype heard: tuple[pyarrow.Table, ...]
        :return: the next state
        :rtype: _TableState
        """
        # the states found of a batch no longer heard are let go (one pair a batch, never one a key); function-local:
        # the batches' identities, each batch alive in ``heard`` while it is used
        still = {id(batch) for batch in heard}
        scopes = tuple(pair for pair in self.heard_scopes if id(pair[0]) in still)
        # a batch parked behind a write that is no longer heard is let go with it
        parked = self.write_parked if id(self.write_parked) in still else None
        return replace(
            self,
            heard=heard,
            heard_count=sum(batch.num_rows for batch in heard),
            heard_scopes=scopes,
            write_parked=parked,
            write_parked_under=self.write_parked_under if parked is not None else frozenset(),
            put_back=tuple(batch for batch in self.put_back if id(batch) in still),
        )

    def parked_behind_write(self, parked: Any, under: frozenset[str], rest: tuple[Any, ...]) -> _TableState:
        """this state with ``parked`` first among its batches heard, parked behind a write holding ``under``, and
        ``rest`` heard after it. The keys heard are the same keys: their count stays.

        :param parked: the keys put back for the write's scopes, one batch
        :ptype parked: pyarrow.Table
        :param under: the write's scopes they were put back for
        :ptype under: frozenset[str]
        :param rest: every other batch heard, in order
        :ptype rest: tuple[pyarrow.Table, ...]
        :return: the next state
        :rtype: _TableState
        """
        heard = (parked, *rest)
        # function-local: the batches' identities, each batch alive in ``heard`` while it is used
        still = {id(batch) for batch in heard}
        scopes = tuple(pair for pair in self.heard_scopes if id(pair[0]) in still)
        put_back = tuple(batch for batch in self.put_back if id(batch) in still)
        return replace(
            self, heard=heard, heard_scopes=scopes, write_parked=parked, write_parked_under=under, put_back=put_back
        )

    def with_heard_scopes(self, pairs: tuple[tuple[Any, Any], ...]) -> _TableState:
        """this state with ``pairs`` (a batch heard and its keys' states) added to :attr:`heard_scopes`, those of a
        batch no longer heard left out.

        :param pairs: each batch and its keys' states
        :ptype pairs: tuple[tuple[pyarrow.Table, pyarrow.Array], ...]
        :return: the next state
        :rtype: _TableState
        """
        # function-local: the batches' identities, each batch alive in ``heard`` while it is used
        still = {id(batch) for batch in self.heard}
        kept = tuple(pair for pair in (*self.heard_scopes, *pairs) if id(pair[0]) in still)
        return replace(self, heard_scopes=kept)

    def covered_by_whole(self, why: str | None) -> _TableState:
        """this state with a whole read due (``why``; the first why stays) or taken (None): either way the read covers
        every key, change held by file name and partition heard before it, which are forgotten.

        :param why: a :data:`WHOLE_READ_WHYS` key; None once the read is taken
        :ptype why: str | None
        :return: the next state
        :rtype: _TableState
        """
        whole = None if why is None else (why if self.whole is None else self.whole)
        return replace(
            self,
            heard=(),
            heard_count=0,
            files_heard=frozen(),
            files_judge=None,
            after_files=(),
            partitions=(),
            whole=whole,
            write_parked=None,
            write_parked_under=frozenset(),
            put_back=(),
        )


def _held_by_full(epoch: str | None, floor: tuple[str, int] | None, after: FullWait) -> bool:
    """whether the full reloaded at ``floor`` already holds the change of ``epoch``
    (:func:`~threetears.core.collections.copy_key_work.held_by_full`).

    :param epoch: the epoch a change was heard at; None when it was heard with none (never judged held)
    :ptype epoch: str | None
    :param floor: the full's version of the table, split; None when it is not a generation token
    :ptype floor: tuple[str, int] | None
    :param after: what the table waited for: after a lost log, an epoch of the lost incarnation is held too
    :ptype after: FullWait
    :return: whether it is held
    :rtype: bool
    """
    return held_by_full(epoch, floor, after.incarnation)


def _older_version(held: str | None, new: str) -> str | None:
    """the older of two versions of a table's parts (generation tokens): what a reload's groups swapped in so far
    hold at least (:attr:`FullWait.reloaded_floor`). None when ``held`` is unknown, or the two cannot be compared (not
    tokens, or of two incarnations): no file wait is then judged held by the groups (:func:`_held_by_full`).

    :param held: the oldest version of the groups swapped in before; None when not known
    :ptype held: str | None
    :param new: the version the group swapped in now holds its states at (its oldest)
    :ptype new: str
    :return: the older, or None
    :rtype: str | None
    """
    if held is None:
        return None
    have, now = split_generation_token(held), split_generation_token(new)
    if have is None or now is None or have[0] != now[0]:
        return None
    return held if have[1] <= now[1] else new


def _reload_states(table: FollowedTable, scopes: frozenset[str] | None) -> frozenset[str] | None:
    """the states of ``table`` a reload from the full loads alone (decision 54 (c)): the scopes the lost or covered
    files' records named complete, those of the table's own prefix; None reloads the table whole; empty reloads nothing.

    None when the scopes are not known complete (``scopes`` None: a record not marked complete may name a strict
    subset), the table has no scope, none of the scopes is the table's, or its key does not name its state column:
    what the copy heard of it while it waited is keys at epochs, and a key's state must be read off the key to tell
    which held changes the reloaded states' parts already hold (:meth:`CopyFollower._past_states`).

    Empty when the scopes are known complete and name no state (a record marked complete naming none: its commit wrote
    no row and no delete marker, ``complete_scopes`` answers ``()``): nothing to reload, whatever the table. Why
    (2026-12-03): ``states or None`` read "known to be none" as "not known", and reloaded the whole table.

    :param table: the table
    :ptype table: FollowedTable
    :param scopes: the scopes the wait's records named complete (:attr:`FullWait.scopes`)
    :ptype scopes: frozenset[str] | None
    :return: the states, as scopes, or None
    :rtype: frozenset[str] | None
    """
    if scopes is not None and not scopes:
        return frozenset()
    if scopes is None or table.scope is None or table.scope[0] not in table.key:
        return None
    prefix = table.scope[1]
    states = frozenset(scope for scope in scopes if scope.startswith(prefix))
    # some scopes named, none the table's: which of its states they reach cannot be told, so the table whole
    return states or None


def _cleared_past_states(
    table: FollowedTable,
    cleared: Sequence[tuple[str, tuple[Mapping[str, str], ...]]],
    versions: Mapping[str | None, str],
    incarnation: str | None,
) -> tuple[tuple[str, tuple[Mapping[str, str], ...]], ...] | None:
    """the key prefixes a waiting table heard cleared, less those of a reloaded state at an epoch its part holds;
    None when a prefix names no state and is at an epoch some reloaded part holds: whose rows it clears cannot be told
    by state, so the reload goes whole. A handful of loads' prefixes: read here, never a key each.

    :param table: the table, scoped
    :ptype table: FollowedTable
    :param cleared: each epoch's prefixes heard cleared
    :ptype cleared: Sequence[tuple[str, tuple[Mapping[str, str], ...]]]
    :param versions: each reloaded state's version
    :ptype versions: Mapping[str | None, str]
    :param incarnation: after a lost log, the incarnation the copy reads now (:attr:`FullWait.incarnation`); None
        otherwise
    :ptype incarnation: str | None
    :return: the prefixes kept, by epoch; or None
    :rtype: tuple[tuple[str, tuple[Mapping[str, str], ...]], ...] | None
    """
    assert table.scope is not None  # noqa: S101 -- _reload_states names states only of a scoped table
    column, prefix = table.scope
    splits = {scope: split_generation_token(version) for scope, version in versions.items() if scope is not None}
    kept: list[tuple[str, tuple[Mapping[str, str], ...]]] = []
    for epoch, prefixes in cleared:
        left: list[Mapping[str, str]] = []
        for each in prefixes:
            if column not in each:
                if any(held_by_full(epoch, split, incarnation) for split in splits.values()):
                    return None
                left.append(each)
                continue
            split = splits.get(f"{prefix}{each[column]}")
            if split is None or not held_by_full(epoch, split, incarnation):
                left.append(each)
        if left:
            kept.append((epoch, tuple(left)))
    return tuple(kept)


@dataclass(frozen=True, slots=True)
class _KeysHeard:
    """a message for the owner: keys of a table heard at an epoch (an epoch record's rows, a delta file's keys).

    :ivar table: the table
    :ivar keys: one row a key, its key columns' values as text, in key order (by position)
    :ivar epoch: the epoch; None when heard with none
    :ivar held: whether it counts toward :data:`HELD_WHILE_WAITING_CAP` when the table waits for a file (a waited-for
        file's own keys do not)
    """

    table: str
    keys: Any
    epoch: str | None
    held: bool = True
    #: the keys as the batch heard (:func:`_heard_batch`), built ahead in the worker process
    #: (:meth:`CopyFollower._drained`); None until then
    batch: Any = None
    #: the states the batch's keys name, found ahead in the worker process for a table waiting for its full whose key
    #: names its state (:meth:`CopyFollower._drained`, decision 58); None when not found ahead
    scopes: tuple[str, ...] | None = None
    #: the write version of the delta file the epoch's record names (``delta_files.delta_file_version``), told with the
    #: keys (``on_keys_with_file``); None when no file came with them or its name carries none
    version: int | None = None


@dataclass(frozen=True, slots=True)
class _PartitionHeard:
    """a message for the owner: a load's partition of a table (an older writer's record, or a table that takes no
    files).

    :ivar table: the table
    :ivar partition: the columns its rows hold and their values
    """

    table: str
    partition: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class _ClearHeard:
    """a message for the owner: the key prefixes a load's or a clear's delta file clears, at its epoch.

    :ivar table: the table
    :ivar epoch: the epoch
    :ivar prefixes: the prefixes, as text
    """

    table: str
    epoch: str
    prefixes: tuple[dict[str, str], ...]


@dataclass(frozen=True, slots=True)
class _WholeHeard:
    """a message for the owner: read a table whole at the next apply (an older writer's whole-table record, a schema
    change of a table not loaded from the volume, an operator's reset of one).

    :ivar table: the table
    :ivar why: a :data:`WHOLE_READ_WHYS` key
    :ivar force: the why replaces one already queued (a reset)
    """

    table: str
    why: str
    force: bool = False


@dataclass(frozen=True, slots=True)
class _ReloadHeard:
    """a message for the owner: a table loaded from the volume was reset or recreated; it waits for the writer's full.

    :ivar table: the table
    :ivar why: ``reset`` or ``schema_change``
    :ivar token: the reset's generation token when the record named it
    :ivar bar: the newest generation heard of the table when the message was sent: a full past it is awaited when the
        record named no token (read when it was heard, never when it is applied)
    """

    table: str
    why: Literal["reset", "schema_change"]
    token: str | None
    bar: str | None


@dataclass(frozen=True, slots=True)
class _FileWantedHeard:
    """a message for the owner: an epoch's delta file the registry could not apply (decision 29).

    :ivar table: the table
    :ivar file: what the registry said
    """

    table: str
    file: WantedFile


@dataclass(frozen=True, slots=True)
class _FileReadHeard:
    """a message for the owner: the registry applies an epoch from its delta file (``on_file_read``), told before
    anything of the epoch.

    :ivar table: the table
    :ivar file: the file, as the record names it
    :ivar epoch: the epoch applied from it
    """

    table: str
    file: str
    epoch: str


class _StagesLostError(LookupError):
    """a pass's stages were lost with the worker holding them: forgotten, and the change is read again."""


@dataclass(frozen=True, eq=False)
class _Landing:
    """a table's reload from the volume's full, staged and judged, that no version shows yet: it lands state by state,
    each state in the pass that finds it quiet (:meth:`CopyFollower._landing_states`), in that pass's one version, with
    the changes the table heard after its full folded onto it, every other table's keys of the state and the state's
    label moved (owner's rulings of 2026-12-14). Immutable: a landed state leaves it in one replacement.

    :ivar after: the wait the full was judged against
    :ivar found: the full staged: its manifest, versions, floor and entry (its changes are the groups')
    :ivar floor: the full's floor of the table (its oldest version): what the copy's mark is once the last state lands
    :ivar groups: each state not yet landed (its scope) with its change: the copy's keys of the state leave and the
        full's rows of it go in. One group of no scope (None) when the table's rows cannot be landed by state (a table of
        no scope, a full not split by state, or a copy that does not know its states): the whole table, landed at once
    :ivar scopes: the scopes the landing holds in the label until it lands: its groups' states, or for a whole group the
        states the full's parts name
    :ivar versions: each state's version its part lands at (None: the table's, for a state with no part); for a
        reload of some states, the states staged so far, a group at a time
    :ivar of_states: a reload of only some states (a covered or lost file's, one held past the cap: decision 54 (c),
        :meth:`CopyFollower._stand_states`): the table's mark never moves, every state not reloaded is as the copy held
        it, and nothing of what the full covers by name becomes the copy's. Otherwise the whole table's full
    :ivar standing: for a reload of some states staged a group at a time, the wait its last group's stand left
        standing, narrowed to the states left (None once none is left): while the table waits for it, the landing is
        this wait's own and stands; a table that waits for any other full lets the landing go
        (:meth:`CopyFollower._let_landings_go`)
    :ivar recovered: for a lost log's recovered full of which only the parts it moved were staged (decision 28,
        :meth:`CopyFollower._recovered_parts_moved`), those states: once the last lands, every other state is at the
        full's version as the copy holds it, and the table's mark is the full's. None otherwise
    """

    after: FullWait
    found: StagedFull
    floor: str
    groups: Mapping[str | None, StagedChange]
    scopes: frozenset[str]
    versions: Mapping[str | None, str]
    of_states: bool = False
    standing: FullWait | None = None
    recovered: frozenset[str] | None = None


def _widened_wait(waiting: FullWait | None, landing: _Landing) -> FullWait:
    """the wait a table holds once ``landing`` is let go before every state of it landed: ``waiting`` (or, waiting for
    nothing, the landing's own wait) reaching the states not landed too: the whole table for a whole table's landing,
    or for a wait that already reaches it; else its states joined with the landing's left. None of the states left
    counts as reloaded under it any more (:attr:`FullWait.reloaded`), so their parts are staged again.

    :param waiting: the wait the table holds now; None when it waits for nothing
    :ptype waiting: FullWait | None
    :param landing: the landing let go
    :ptype landing: _Landing
    :return: the wait
    :rtype: FullWait
    """
    base = landing.after if waiting is None else waiting
    left = landing.scopes
    if not landing.of_states or (waiting is not None and waiting.scopes is None):
        return replace(base, scopes=None, judge=None, reloaded=frozenset(), reloaded_floor=None)
    scopes = left if waiting is None else (waiting.scopes or frozenset()) | left
    reloaded = frozenset() if waiting is None else waiting.reloaded - left
    return replace(base, scopes=scopes, reloaded=reloaded, reloaded_floor=None if not reloaded else base.reloaded_floor)


#: the end of the stage a running copy's reload stages its table's full in (:func:`_reload_stage`)
_RELOAD_STAGE_SUFFIX: Final = "__full"


def _reload_stage(table: str) -> str:
    """the stage a running copy's reload of ``table`` from the volume's full stages it in: a stage of its own, never
    the table's rows stage a pass stages in, because the reload stages beside the passes, outside the pass lock
    (:meth:`CopyFollower._reload_from_volume`), and no pass's sweep of stages left behind ever drops it
    (:meth:`CopyFollower._stage`). A backend that applies a reload on a lane of its own tells it by this name
    (:func:`is_reload_stage`).

    :param table: the table
    :ptype table: str
    :return: the stage's name
    :rtype: str
    """
    return f"{STAGE_PREFIX}{table}{_RELOAD_STAGE_SUFFIX}"


def _state_stage_name(index: int) -> Callable[[str], str]:
    """the stage names of the ``index``-th state of a reload staged a state at a time
    (:meth:`CopyFollower._stage_by_state`): each a reload's own (:func:`is_reload_stage`), one set a state.

    :param index: the state's place among the reload's states
    :ptype index: int
    :return: each table's (or its keys') stage name
    :rtype: Callable[[str], str]
    """

    def name(table: str) -> str:
        return _reload_stage(f"{table}__s{index}")

    return name


def _states_stage_name(serial: int) -> Callable[[str], str]:
    """the stage names of the ``serial``-th state a running copy stages for a reload of some states
    (:meth:`CopyFollower._stage_states`): each a reload's own (:func:`is_reload_stage`), never one a whole table's
    reload names (:func:`_state_stage_name`).

    :param serial: the copy's count of such states staged
    :ptype serial: int
    :return: each table's (or its keys') stage name
    :rtype: Callable[[str], str]
    """

    def name(table: str) -> str:
        return _reload_stage(f"{table}__r{serial}")

    return name


def _change_stages(changes: Iterable[StagedChange]) -> list[str]:
    """every stage staged changes name, their keys' and their rows'.

    :param changes: the changes
    :ptype changes: Iterable[StagedChange]
    :return: the stages
    :rtype: list[str]
    """
    return [stage for change in changes for stage in (change.rows, change.keys) if stage]


def is_reload_stage(stage: str) -> bool:
    """whether ``stage`` is a reload's (:func:`_reload_stage`): a pass's stages end ``__rows`` or ``__keys``.

    :param stage: the stage's name
    :ptype stage: str
    :return: whether it is
    :rtype: bool
    """
    return stage.startswith(STAGE_PREFIX) and stage.endswith(_RELOAD_STAGE_SUFFIX)


class _PreparesLanding(Protocol):
    """a :class:`FollowerBackend` whose reload worker stages a whole table's full and publishes it a state at a time,
    each state with the change of the pass that lands it, in one version (``copy_stages.SharedCopyStages``): what a
    landing on the copy's worker backend is built on (:meth:`CopyFollower._reload_to_land_in_worker`)."""

    async def prepare_landing(
        self, change: StagedChange, column: str, states: Mapping[str, str], *, states_only: bool = False
    ) -> bool:
        """give ``change`` (a whole reload's, or with ``states_only`` the parts of some states alone) to the reload
        worker held, each of ``states`` (a stage named and the scope value it publishes) a change of its own; whether
        it was taken by state (else it is published whole; a reload of some states is then refused)."""
        ...

    def lands_by_state(self, table: str, column: str) -> bool:
        """whether a reload of ``table`` can be published a state at a time, split by ``column``."""
        ...

    def drop_stage(self, *stages: str) -> None:
        """drop these stages, cancelling a reload prepared from them."""
        ...


def _prepares_landing(backend: object) -> TypeGuard[_PreparesLanding]:
    """whether a copy's backend publishes a reload a state at a time (:class:`_PreparesLanding`), asked afresh at each
    call (:func:`_stages_merged_rows` says why not ``isinstance``)."""
    return callable(getattr(backend, "prepare_landing", None))


@runtime_checkable
class PreparesStaged(Protocol):
    """a :class:`FollowerBackend` that does a staged change's heavy work before its apply: a reload's, outside the pass
    lock, so that only the short swap of :meth:`FollowerBackend.apply_staged` holds every other table's pass back.

    Why: a reload held the pass lock through the whole of its apply, and a pod's backend that rewrites the table's
    parts in a worker process took seconds for it (a local burst replay, 2026-11-24: writer commit to copy publish
    a median 0.5 s with no reload between, 9.4 s and up to 45 s with one). A backend without this method does the
    whole apply under the lock, as before.
    """

    async def prepare_staged(self, changes: Sequence[StagedChange]) -> None:
        """do the heavy work of applying ``changes`` (staged under :func:`_reload_stage` names) beside the copy, so
        their :meth:`FollowerBackend.apply_staged` is a short swap; dropping their stages lets go what it prepared.
        Raises ``LookupError`` when the stages are gone, as the apply does. A coroutine on the event loop, as the
        apply."""
        ...


@runtime_checkable
class _DerivesKeys(Protocol):
    """a :class:`FollowerBackend` whose copy derives tables kept across scopes (``FollowedTable.across_scopes``) and
    names the keys each publish derived rows of (``copy_stages.SharedCopyStages`` over ``shared_copy``'s
    ``Applied.derived_keys``): the follower counts them for its checkpoint, which patches each such table's one part
    by them alone. A backend without it derives no such table."""

    def take_derived_keys(self) -> Mapping[str, Any]:
        """each table kept across scopes and the keys its rows were derived by since the last call (Arrow, its key
        columns as text), forgotten once taken. On the event loop."""
        ...


@runtime_checkable
class _SettlesWhole(Protocol):
    """a :class:`FollowerBackend` whose copy holds tables derived from the followed ones, settled whole once after a
    start that read L3 whole (``copy_stages.SharedCopyStages`` over ``shared_copy.SharedCopyBackend``'s
    ``WholeHooks``).

    **Why** (reports' ``followed_copy``, moved here with its backend, R-1 of ``design-copy-worker-backend.md``). A
    start that read L3 whole, or loaded the volume's full, holds no derived row it may serve: a checkpoint's derived
    rows match no part at its own version, and a cold start holds none. Settled change by change, the start's first
    change (every row) was the whole copy settled on its own, and then settled whole again (6-7 s at prod's size, measured
    2026-11-17). So the follower tells the backend at the end of such a start (:meth:`defer_settles_until_whole`):
    its changes then apply with nothing derived, and once a pass labels the copy with one stamp of every table (the
    whole reads applied), the follower asks the one whole settle (:meth:`settle_whole`). A backend without these
    methods derives nothing whole, as before.
    """

    def defer_settles_until_whole(self) -> bool:
        """a start read L3 whole: apply each change with nothing derived until :meth:`settle_whole` publishes. Whether
        a whole settle is due (False: the copy derives nothing whole, and the follower asks for none)."""
        ...

    async def settle_whole(self) -> Any:
        """settle the whole copy once, as one publish; every change after it is derived as it applies. A coroutine on
        the event loop; what it raises fails the pass, and the next pass asks again."""
        ...


class FollowerStages(Protocol):
    """the staging half of a :class:`FollowerBackend`: what a change is staged through beside the copy, page by page,
    before its apply. A full's load from the volume stages through this alone (``volume_fulls.VolumeFulls.stage``).
    Each method is called on a thread.
    """

    def stage_rows(self, stage: str, table: str, rows: Any, key: Sequence[str]) -> int:
        """stage some rows of ``table`` under ``stage``; the rows staged."""
        ...

    def stage_keys(
        self, stage: str, table: str, key: Sequence[str], keys: Any, *, rows_stage: str | None = None
    ) -> int:
        """stage the keys read under ``stage`` (a key not among ``rows_stage``'s rows is deleted); the keys staged."""
        ...

    def unstage_keys(self, stages: Sequence[str], table: str, key: Sequence[str], keys: Any) -> int:
        """take these keys out of these stages of ``table`` (their keys, their rows), the rest of each kept; the keys
        given."""
        ...

    def copy_stage_keys(self, source: str, into: str, table: str, key: Sequence[str], keys: Any, others: Any) -> int:
        """make stage ``into`` hold ``source``'s rows and keys of ``keys`` alone, ``others`` being ``source``'s other
        keys (``into`` dropped when ``source`` is not held): a backend that copies rows copies ``keys`` by key, one
        that copies page references names ``others`` to leave; the keys given."""
        ...

    def move_stage(self, source: str, into: str) -> None:
        """make stage ``source`` the stage ``into`` by name, no row read (``into`` dropped when ``source`` is not
        held)."""
        ...

    def drop_stage(self, *stages: str) -> None:
        """drop these stages."""
        ...

    def staged_stages(self) -> list[str]:
        """every stage held."""
        ...


class FollowerBackend(FollowerStages, Protocol):
    """what a :class:`CopyFollower` keeps its copy in: a backend that stages a change beside the copy and applies
    everything staged as one change in its apply worker, publishing each applied state as a version of the shared copy
    (with the change's mark, ``shared_copy.MARK_TABLE``) that the follower's ``queries`` read. The staging methods are
    called on a thread; :meth:`apply_staged` is a coroutine awaited on the event loop, because the apply is the apply
    worker's, reached through the copy's apply lane on the loop (``copy_stages.SharedCopyStages``): a thread parked on
    it would hold one of the loop's threads while the lane's own publish needs one. It has no read: every read of the
    copy is a query worker's (``copy_reads``), never a cursor here (``design-copy-worker-backend.md``, chunk 3T-8: the
    in-process DuckDB is no follower's backend).
    """

    async def apply_staged(self, changes: Sequence[StagedChange], *, mark: int | None = None) -> int:
        """apply every change staged in one transaction, labelled with ``mark``; the rows applied. Raises
        ``LookupError`` when stages are gone (nothing applied): the follower then reads again the change of each table
        whose stage :meth:`staged_stages` no longer lists, and keeps the rest (``CopyFollower._stages_lost``). Any other
        failure keeps the stages for the apply to be tried again."""
        ...


@dataclass(frozen=True, slots=True, eq=False)
class _HolderMeasures:
    """one :class:`~threetears.core.process_memory.ArrowHeld` a holder of the copy follower, each read on the
    reporter's thread alone (its remembered batches its own)."""

    heard: ArrowHeld = field(default_factory=ArrowHeld)
    write_parked: ArrowHeld = field(default_factory=ArrowHeld)
    put_back: ArrowHeld = field(default_factory=ArrowHeld)
    light_parked: ArrowHeld = field(default_factory=ArrowHeld)
    after_files: ArrowHeld = field(default_factory=ArrowHeld)
    heard_scopes: ArrowHeld = field(default_factory=ArrowHeld)
    judged: ArrowHeld = field(default_factory=ArrowHeld)
    staged: ArrowHeld = field(default_factory=ArrowHeld)
    left_out: ArrowHeld = field(default_factory=ArrowHeld)
    backfill: ArrowHeld = field(default_factory=ArrowHeld)


def _file_entry_bytes(epoch: str, entry: _HeldFile) -> int:
    """the bytes one change held by file name keeps (:attr:`_TableState.files_heard`): its epoch's text, its entry, its
    key count, its version, its state set and the states' texts. One entry, never a key.

    :param epoch: the epoch
    :ptype epoch: str
    :param entry: its states, key count and version
    :ptype entry: _HeldFile
    :return: the bytes
    :rtype: int
    """
    states = entry.states
    named = 0 if states is None else sys.getsizeof(states) + sum(sys.getsizeof(state) for state in states)
    version = 0 if entry.version is None else sys.getsizeof(entry.version)
    return sys.getsizeof(epoch) + sys.getsizeof(entry) + sys.getsizeof(entry.keys) + version + named


def _top_part(parts: Mapping[str, int]) -> str | None:
    """the part holding most, for a holder's line; None when none holds any.

    :param parts: each part's bytes or count
    :ptype parts: Mapping[str, int]
    :return: its name
    :rtype: str | None
    """
    best = max(parts.items(), key=lambda item: (item[1], item[0]), default=None)
    return None if best is None or not best[1] else best[0]


class CopyFollower:
    """keeps tables whole in a DuckDB backend, current to the writer's settled stamp, by the keys each epoch changed.

    :param registry: the registry whose epoch catch-up names the keys; each table is followed there
    :ptype registry: CollectionRegistry
    :param tables: the tables, each created on ``backend`` already
    :ptype tables: Sequence[FollowedTable]
    :param backend: the copy
    :ptype backend: FollowerBackend
    :param l3: L3, the rail's proxy or anything with an asyncpg-shaped ``fetch``
    :ptype l3: Any
    :param settled: the writer's seqlock: a stamp, or :class:`Unsettled` while a write is in progress
    :ptype settled: Callable[[], Awaitable[Any]]
    :param generation: a table's current write generation, or None when it has none
    :ptype generation: Callable[[str], Awaitable[str | None]]
    :param changes: reads the epoch change log; None leaves every unheard epoch behind
    :ptype changes: EpochChangeReader | None
    :param page_size: rows a statement reads; under the rail's cap
    :ptype page_size: int
    :param checkpoints: where the copy's checkpoints are kept (:mod:`~threetears.core.collections.copy_checkpoint`);
        None keeps none, and every start reads L3 whole
    :ptype checkpoints: CopyCheckpoints | None
    :param stamp_table: the table the writer's stamp is kept in (``ScopeEpochs``' own), whose row messages the
        registry hears from every replica: each one asks a pass, so keys a write held are applied once another
        replica's commit moves its scopes, with nothing else heard. None derives it from ``settled`` when that is a
        ``ScopeEpochs.settled``, and hears none when no table has a scope (no write can hold its keys)
    :ptype stamp_table: str | None
    :param retry_waits: after a failed pass, the first wait before :meth:`run` tries again and the longest it doubles to
        (seconds)
    :ptype retry_waits: tuple[float, float]
    :param fulls: the full on the delta-files volume (:mod:`~threetears.core.collections.volume_fulls`) for the tables
        that opt in to delta files: a start loads them from it, waiting for one when none is published, and never
        reads them whole from L3; ``checkpoints`` then holds only the other tables. None: every table starts as before
    :ptype fulls: VolumeFulls | None
    :param recreate: asks the writer to recreate a missing or unreadable delta file (decision 29); None asks no one,
        and a table waiting for a file looks for it every ``file_poll_seconds`` until it reads
    :ptype recreate: FileRecreate | None
    :param file_poll_seconds: how often a table waiting for a delta file looks for it again, besides when the writer
        answers; None takes :data:`FILE_POLL_SECONDS` as it is when the follower is built
    :ptype file_poll_seconds: float | None
    :param drift_check_seconds: how often :meth:`run` checks the copy's states against the full's fingerprints
        (:meth:`check_drift`), the first check at a random point within one period; None reads
        ``THREETEARS_COPY_DRIFT_CHECK_SECONDS``, else :data:`DRIFT_CHECK_SECONDS`; 0 turns it off. Only with ``fulls``
    :ptype drift_check_seconds: float | None
    :param drift_workers: the worker processes a state's fingerprint is taken in, and a pass's key work
        (:mod:`~threetears.core.collections.copy_key_work`); None shares the process's one (:data:`_COPY_WORKERS`)
    :ptype drift_workers: ProcessWorkers | None
    :param queries: the copy's query pool (:class:`~threetears.core.collections.copy_queries.CopyQueries`) over the
        store ``backend`` publishes the copy in as shared Arrow: the follower's own reads of its copy (a pass's keyed
        lookups, a checkpoint's parts, a drift check's and a reload's rows of a state) run there, in query workers, and
        none opens a DuckDB connection or a cursor in this process (``copy_reads``)
    :ptype queries: CopyQueries
    :param beats: this copy's beat for a writer whose fold deletes its delta files (``retention="delete"``, decision
        54): the copy registers ``starting`` before it loads or follows anything and renews it until the start is
        done, then beats the marks it holds every key of each beat interval and after each change applied (off the
        pass), runs the recovery of gone copies' beats beside it, and deletes its beat when :meth:`run` ends. None
        (a writer that keeps its files): no beat, nothing paid
    :ptype beats: CopyBeats | None
    :raises ValueError: when a table has a scope and ``stamp_table`` is neither given nor derivable, or a table is both
        in ``fulls`` and in ``checkpoints``, or ``fulls`` holds a table the follower does not follow
    """

    def __init__(
        self,
        registry: CollectionRegistry,
        tables: Sequence[FollowedTable],
        backend: FollowerBackend,
        l3: Any,
        *,
        settled: Callable[[], Awaitable[Any]],
        generation: Callable[[str], Awaitable[str | None]],
        changes: EpochChangeReader | None,
        page_size: int = DEFAULT_PAGE_SIZE,
        checkpoints: CopyCheckpoints | None = None,
        stamp_table: str | None = None,
        retry_waits: tuple[float, float] = RETRY_WAITS,
        fulls: VolumeFulls | None = None,
        recreate: FileRecreate | None = None,
        file_poll_seconds: float | None = None,
        drift_check_seconds: float | None = None,
        drift_workers: ProcessWorkers | None = None,
        queries: CopyQueries,
        beats: CopyBeats | None = None,
    ) -> None:
        if pa is None:
            raise ImportError("a copy follower needs pyarrow: install 3tears[snapshot]")
        if page_size < 1:
            raise ValueError("page_size must be at least 1")
        self._stamp_table = _stamp_table_of(stamp_table, settled, tables)
        self._registry = registry
        self._tables: dict[str, FollowedTable] = {table.name: table for table in tables}
        self._reads = {table.name: _KeyedRead.of(table) for table in tables}
        self._backend = backend
        self._l3 = l3
        self._settled = settled
        self._generation = generation
        self._changes = changes
        self._page_size = page_size
        self._retry_waits = retry_waits
        # --- the owner's state (decision 37) -----------------------------------------------------------------------
        # Everything below is the copy's working state. Its owner is the holder of the pass lock (``_lock``): a pass,
        # a reload from the volume, a waited-for file's arrival, a drift check; one at a time. Nothing else touches it:
        # what the registry, the writer's answers and a reset tell the follower are messages on ``_inbox``, applied
        # in order by the owner (:meth:`_drain`) at the points it judges them, never while it awaits. Each entry
        # keyed by table is per-table bookkeeping, small; every per-key part is an immutable Arrow batch, one a change
        # heard (never edited: a new change is a new batch), and a pass works on a snapshot of the batches (their
        # references) and hands back what it left pending as one new batch.
        #: the messages for the owner, in the order sent (the one thing others touch: they append): an append-only log
        #: of immutable chunks replaced whole (with_chunk), which the owner takes whole when it drains
        self._inbox: tuple[tuple[Any, ...], ...] = ()
        #: the loads' partitions staged and not yet applied, by table, put back to be read again if a pass fails
        self._partitions_staged: Mapping[str, tuple[Mapping[str, str], ...]] = frozen()
        self._lock = asyncio.Lock()
        self._poked = _Poke()
        self._removers: tuple[Callable[[], None], ...] = ()
        self._status = FollowerStatus()
        #: replaced whole on add and remove
        self._listeners: tuple[Callable[[Any], None], ...] = ()
        #: rows applied since :meth:`take_rows_since_mark` was last called (the checkpoint's trigger)
        self._rows_since_mark = 0
        #: what is staged beside the copy and not yet applied, by table
        self._staged: Mapping[str, StagedChange] = frozen()
        #: each table's keyed stage: its keys at the epochs they were staged from, immutable batches (what an apply
        #: holds, what is put back pending when the stage is forgotten)
        self._staged_heard: Mapping[str, tuple[Any, ...]] = frozen()
        #: each table's keyed stage: its keys with the scope of each row of them, immutable batches: a scope the stamp
        #: moved under while a pass read (or a write took) leaves the stage by these keys alone (:meth:`_still`)
        self._staged_scope_rows: Mapping[str, tuple[Any, ...]] = frozen()
        #: by table, the rows its stage holds of each scope, kept with :attr:`_staged_scope_rows` (added as each pass
        #: stages, less what goes back or is let go): what a sliced state is judged against :data:`KEPT_STAGE_ROWS` by,
        #: a number, never a read of the stage's rows. Replaced whole, never edited
        self._staged_scope_counts: Mapping[str, Mapping[str | None, int]] = frozen()
        #: the keys each partition stage of a table with no scope replaces, immutable batches: with the keyed stage's,
        #: what a checkpoint patches the table's one part by
        self._staged_touched: Mapping[str, tuple[Any, ...]] = frozen()
        #: the tables staged whole, and why: put back to be read again only when their stage is forgotten
        self._staged_whole: Mapping[str, str] = frozen()
        #: the tables whose stage empties them for a reset heard from its delta file, onto the reset's epoch: their
        #: keys are staged onto nothing (never the copy's old rows), and a forgotten stage puts the reset back due
        #: (:attr:`_TableState.emptied`), never a whole read
        self._staged_emptied: Mapping[str, str] = frozen()
        #: the tables whose full is staged and not yet applied, each with the stages holding the full's rows, one a
        #: state not yet landed (None: one stage for the whole table): a merge's held rows of such a state (and the
        #: copy's keys of it a pass reads by key) come from that state's stage, read by key, never from the copy's rows
        #: from before it; a state already landed is read from the copy. So the changes the table heard after its full
        #: are folded onto the full before it is shown (owner's ruling of 2026-12-14: a reload lands in the one version
        #: that moves the label, with its table's later changes applied onto it). Set by the landing's stand, each
        #: state's cleared as it lands, under the pass lock; replaced whole
        self._held_from_full: Mapping[str, Mapping[str | None, str]] = frozen()
        #: the reloads staged and judged that no version shows yet (:class:`_Landing`), by table: each lands state by
        #: state in the passes that find its states quiet (:meth:`_landing_states`). Replaced whole
        self._landings: Mapping[str, _Landing] = frozen()
        #: during a pass, the states of a landing this pass may still land: not held for the landing in the label or in
        #: any table (:meth:`_landing_holds`), so their keys are taken; narrowed before the label to those that land.
        #: Empty outside a pass (:meth:`_landing_pass`). Replaced whole
        self._landing_now: frozenset[str] = frozenset()
        #: the reloads of some states staged so far, counted: each state's stage of one is named by it
        #: (:meth:`_stage_states`), so a group never names a stage another group or reload of the table still holds
        self._states_staged = 0
        #: for a table whose record of recent deletes its stage trims, the highest row epoch the stage's changes name:
        #: its :attr:`_TableState.newest_applied` once the change applies, dropped with a forgotten stage
        self._staged_newest: Mapping[str, int] = frozen()
        #: the delta files each table's stage names, staged by name (:meth:`_stage_as_is`), under the delta-files root:
        #: an apply missing one forgets only the tables whose file left the volume (:meth:`_stages_lost`)
        self._staged_files: Mapping[str, frozenset[str]] = frozen()
        #: each table's working state (:class:`_TableState`): its keys and partitions heard, its whole read due, its
        #: prefixes cleared, what it waits for, and the scopes its staged whole read left out; replaced whole, one
        #: record a table, in one assignment (:meth:`_put`)
        self._states: Mapping[str, _TableState] = frozen({name: _TableState() for name in self._tables})
        #: the scopes each table's stage holds rows of (None: rows of no scope, a table without one); one a state
        self._staged_scopes: Mapping[str, frozenset[str | None]] = frozen()
        #: the scopes the last :meth:`_still` left out of the change (their keys put back pending): the label keeps
        #: each at the epoch the copy holds it at, as it keeps a held one (:meth:`_label`)
        self._left_scopes: frozenset[str] = frozenset()
        #: the keys of each table the last :meth:`_still` left out of the change, for :meth:`_leave_out` (Arrow)
        self._leaving: Mapping[str, Any] = frozen()
        #: the keys of each table the last :meth:`_still` left out of the change for a scope a write holds (or a commit
        #: withheld): put back pending by :meth:`_leave_out` (Arrow)
        self._returning: Mapping[str, Any] = frozen()
        #: the tables every key of whose stage the last :meth:`_still` left out for a scope that only moved: kept whole,
        #: in place (:meth:`_leave_out`)
        self._leaving_whole: frozenset[str] = frozenset()
        #: the keys of scopes left out of the change in hand, kept staged for the next (:class:`_Keeping`): set by
        #: :meth:`_leave_out`, made each table's stage again once the change applied (:meth:`_keep_left_out`)
        self._keeping: Mapping[str, _Keeping] = frozen()
        #: the rows each table's stage carries since it was last applied whole (:data:`KEPT_STAGE_ROWS`)
        self._kept_carry: Mapping[str, int] = frozen()
        #: the scope the last pass staged a slice of, past :data:`PASS_STAGE_KEYS` alone, and kept beside the copy
        #: unapplied (:meth:`_deferred_scopes`): the next pass stages its next slice before any other scope. Replaced
        #: whole each pass, never edited; empty when none is
        self._part_staged: frozenset[str] = frozenset()
        #: the mark a stage carries when it was staged from finished loads' files alone under a write (order B5 of design
        #: "the copy applies finished loads under a write", 2.4): the states whose every stage, in every table, holds
        #: only rows of changes whose load had finished, read from the files their writes saved. Such a stage is fixed
        #: when staged: neither a commit nor the write still holding the state moves it, so it is never left out, put
        #: back, parked or forgotten for that (:meth:`_still`, :meth:`_forget_tables`). Replaced whole, never edited;
        #: a state staged any other way loses it (:meth:`_staged_more`), as does one whose stage is forgotten or whose
        #: keys go back heard (:meth:`_unmark_finished`)
        self._finished_staged: frozenset[str] = frozenset()
        #: the tables of no scope whose stage carries that mark (their finished changes judged by
        #: ``complete_copy.unscoped_bound``). Replaced whole, never edited
        self._finished_unscoped: frozenset[str] = frozenset()
        #: of the states marked, those staged in part: a state past the pass's room alone, staged from its finished
        #: files a slice a pass under the write and kept staged, unapplied, until a pass stages the rest (as
        #: :attr:`_part_staged`'s, never shown across two applies). Replaced whole, never edited
        self._finished_cut: frozenset[str] = frozenset()
        #: the states of the changes held by file name the last take left unread for the bound (not a write's): what
        #: the status says is left for the next pass (backlog bound). Replaced whole each take; empty when none is
        self._files_left: frozenset[str] = frozenset()
        #: each per-run table's older runs a start from the volume left to load (``volume_fulls.START_PLAN_SCHEMA``,
        #: newest first): each pass loads one step of them (:meth:`_back_fill`) until none is left, then follows.
        #: Replaced whole, never edited; empty when none is left
        self._backfill: Mapping[str, Any] = frozen()
        #: the mark of the last change applied, and the stamp of each recent one (a reader's snapshot names its mark)
        self._mark = 0
        #: the mark of the change the copy holds now (the last apply that succeeded); None before the first. A pass
        #: that only relabels the copy relabels this one in place (:meth:`_relabel`)
        self._applied_mark: int | None = None
        #: each recent change's stamp, its tables' marks, and the marks its label holds at (:meth:`_marks_labelled`)
        self._stamps: Mapping[int, tuple[Any, Mapping[str, str | None], Mapping[str, str | None]]] = frozen()
        #: each table's mark when the keys being staged were taken: what the next change applied holds
        self._staging_marks: Mapping[str, str | None] = frozen()
        #: the tables whose loads' waits hold only their own states as this pass took its keys, onto those states
        #: (:meth:`_light_holds`): read-only, replaced whole by the pass, the owner's
        self._wait_held: Mapping[str, frozenset[str]] = frozen()
        #: by table not waiting, the keys it holds back for scopes a waiting table holds whole, as the last pass counted
        #: them (:meth:`_held_for_waits`): read-only, replaced whole by the pass, the owner's
        self._held_for_waits_counts: Mapping[str, int] = frozen()
        #: by table, the writer's last answer to the ask for the states a wait past the held cap reloads
        #: (:meth:`_ask_for_states`): read-only, replaced whole, logged only when it changes
        self._states_asked: Mapping[str, str] = frozen()
        #: by table, the lost-log wait the writer was asked to recover it for (:meth:`_ask_for_recovery`): one ask a
        #: wait. Read-only, replaced whole, the owner's
        self._recovery_asked: Mapping[str, FullWait] = frozen()
        #: each table's mark the copy holds every key of, at or below it: what a checkpoint of the copy records. A table
        #: whose keys a write in progress holds (left pending) keeps the mark it was last current at, so a start from
        #: that checkpoint walks the log from there and hears those keys again
        self._current_marks: Mapping[str, str | None] = frozen()
        self._checkpoints = checkpoints
        self._fulls = fulls
        if fulls is not None:
            # an opted-in table's full is on the volume alone: the NATS checkpoint store keeps every other table
            unknown = sorted(set(fulls.tables) - set(self._tables))
            if unknown:
                raise ValueError(f"the volume's fulls name {unknown}, which this follower does not follow")
            both = sorted(set(fulls.tables) & set(checkpoints.table_names if checkpoints is not None else ()))
            if both:
                raise ValueError(f"{both} opt in to delta files: their full is on the volume, never in a checkpoint")
        if checkpoints is not None:
            # every other table the checkpoint holds is derived by the follower's owner: loaded with these, never warmed
            checkpoints.follow(self._tables)
        #: stages of forgotten tables, dropped before the next is staged; the table a pass reads now
        self._dropping: frozenset[str] = frozenset()
        self._reading: str | None = None
        #: what the pass staging now read, by source: counts and seconds for its line, set whole at each pass's stage
        self._sources = _StageSources()
        self._checkpointing: asyncio.Task[Any] | None = None
        self._beats = beats
        #: the task that keeps this copy's beat (:meth:`_keep_beating`); None without ``beats`` or before :meth:`start`
        self._beating: asyncio.Task[None] | None = None
        #: asks the beat task for a beat now: set after each change applied (marks moved), and when the start is done
        self._beat_wake = asyncio.Event()
        #: whether the start is done: until then the beat says ``starting`` (the copy's position is not known yet)
        self._started = False
        #: whether a whole settle is due (:class:`_SettlesWhole`): set by a start that read L3 whole, cleared once the
        #: first pass labelled with its stamp has settled the copy whole
        self._whole_settle = False
        #: whether the copy's derived tables are not filled yet: set as a start defers its settles (before its first
        #: apply, :meth:`start`), cleared once the whole settle has published (:meth:`_settled_whole`). Read before each
        #: pin of :meth:`current` (``HeldMarks.derived_whole``); unlike :attr:`_whole_settle` it holds through the start
        self._derived_due = False
        #: when each table was last current in the registry (its mark caught up, nothing behind): a table the registry
        #: falls behind on is resolved from the change notes since then (:meth:`CollectionRegistry
        #: .resolve_behind_from_notes`), never by a warm
        self._current_at: Mapping[str, datetime] = frozen()
        #: the tables told a partition on columns no key leads, which the copy refused (:meth:`_partition_heard`):
        #: each is said behind (``unkeyed_partition_refused``) until a whole read of it covers the change
        #: (:meth:`_read_whole`) or the process restarts. Replaced whole, never changed in place
        self._refused_partitions: frozenset[str] = frozenset()
        #: the task looking for each such table's full (it reads the volume, then hands the owner what it found)
        self._reloads: Mapping[str, asyncio.Task[None]] = frozen()
        self._recreate = recreate
        self._file_poll_seconds = FILE_POLL_SECONDS if file_poll_seconds is None else file_poll_seconds
        #: the task looking for each such table's files and asking the writer for them (it reads the volume and asks,
        #: then hands the owner what it found)
        self._file_tasks: Mapping[str, asyncio.Task[None]] = frozen()
        #: the one ask in flight for each file of a load whose record says nothing landed (:meth:`_ask_landed_nothing`),
        #: by file: never waited on, each let go as it ends
        self._landed_nothing_asks: Mapping[str, asyncio.Task[None]] = frozen()
        #: a start's back fill's missing runs of each swept state whose current part is not cut by run, by (table,
        #: scope), each the runs' rows of the back-fill plan (Arrow), read-only and replaced whole by the owner: held
        #: out of the plan until the writer cuts that part (decision 57). The log's catch-up waits for them as for any
        #: run still to back fill. The one task that asks the writer and looks for the cut parts
        #: (:meth:`_wait_for_ranged_parts`), and whether a writer answered that it does not know the ask (it is then
        #: never asked again by this copy)
        self._range_waits: Mapping[tuple[str, str], Any] = frozen()
        self._range_task: asyncio.Task[None] | None = None
        self._ranged_refused = False
        self._drift_seconds = _drift_check_seconds(drift_check_seconds)
        #: the copy's one worker process: its drift checks' fingerprints and a pass's key work (copy_key_work)
        self._workers = drift_workers if drift_workers is not None else _COPY_WORKERS
        #: the follower's reads of its copy: in query workers over the shared copy
        self._copy: CopyReads = QueriedReads(queries)
        #: for each opted-in table, the version the copy holds each state at (decision 32): the full's part's at the
        #: load, then the newest epoch applied of the state; :data:`_VERSION_UNKNOWN` once a change of it applied with
        #: no epoch. A table read whole or by partition since its load holds none (:meth:`_hold_state_versions`)
        self._state_versions: Mapping[str, Mapping[str | None, str]] = frozen()
        #: each (table, state) the drift check last found equal to its part, and that part's version and fingerprint,
        #: until a change, a reload or a start writes the state's rows again (:meth:`_drift_rows_written`): checked
        #: again only then, or once the part moves. ``(version, None)`` while a check of it runs: a write meanwhile
        #: takes it out, so the check that ends after it records nothing. The owner's, replaced whole
        self._drift_equal: Mapping[tuple[str, str | None], tuple[str, str | None]] = frozen()
        #: for each table a start loaded from a full (its mark the full's floor), each state's part's version, until the
        #: first pass has dropped the keys heard at an epoch their state's part holds (:meth:`_past_start_parts`)
        self._start_versions: Mapping[str, Mapping[str | None, str]] = frozen()
        #: each scope's committed epoch as the last writer's record read said (a pass's, or a start's): the record's own
        #: read-only mapping, never a copy. A pass takes it before reading any generation, so every commit of a scope at
        #: or below its epoch here is one that pass hears: a withheld scope's changes are applied only up to it
        #: (:func:`_finished_bounds`), and called caught up only at it (:meth:`_caught_withheld`)
        self._epochs_seen: Mapping[str, int] = frozen()
        #: for each opted-in table loaded whole from a full, that full's manifest entry (read-only): the delta files it
        #: covers by name hold changes the copy already has, so a load's unconfirmed file among them is waited for by
        #: nobody (:meth:`_file_wanted`, 0.96.2)
        self._loaded_entries: Mapping[str, FullTable] = frozen()
        #: what the copy's Arrow state keeps alive, measured for the process's memory report (:meth:`_heard_size` and
        #: the rest): one measure a holder, each read on the reporter's thread alone; and the pass line's own
        #: (:meth:`_pending_line`), on the loop alone
        self._measures = _HolderMeasures()
        self._pass_measure = ArrowHeld()
        # the follower's holders in the process's memory report (``process_memory.register_holder``), each measured
        # from the owner's state replaced whole, on the reporter's thread. Overlapping by design: ``put_back`` and
        # ``light_parked`` are parts of ``heard`` or of the parked batch, measured alone to name them
        for name, measure in (
            ("copy_follower.heard", CopyFollower._heard_size),
            ("copy_follower.write_parked", CopyFollower._write_parked_size),
            ("copy_follower.put_back", CopyFollower._put_back_size),
            ("copy_follower.light_parked", CopyFollower._light_parked_size),
            ("copy_follower.after_files", CopyFollower._after_files_size),
            ("copy_follower.heard_scopes", CopyFollower._heard_scopes_size),
            ("copy_follower.full_wait_judge", CopyFollower._judged_size),
            ("copy_follower.files_heard", CopyFollower._files_heard_size),
            ("copy_follower.table_entries", CopyFollower._entries_size),
            ("copy_follower.staged_keys", CopyFollower._staged_size),
            ("copy_follower.left_out", CopyFollower._left_out_size),
            ("copy_follower.backfill", CopyFollower._backfill_size),
            ("copy_follower.inbox", CopyFollower._inbox_size),
        ):
            register_holder(self, name, measure)

    # --- each table's state: one record a table, replaced whole ------------------------------------------------------

    def _put(self, table: str, state: _TableState) -> None:
        """make ``state`` ``table``'s state (the owner's): one assignment, so a reader sees the old record or the new.

        :param table: the table
        :ptype table: str
        :param state: its next state
        :ptype state: _TableState
        :return: nothing
        :rtype: None
        """
        self._states = with_entry(self._states, table, state)

    def _let_go_of_left_out(self) -> None:
        """every staged whole read was applied: no table's record keeps the scopes one left out (one assignment).

        :return: nothing
        :rtype: None
        """
        self._states = frozen(
            {
                name: replace(state, whole_left_out=frozen()) if state.whole_left_out else state
                for name, state in self._states.items()
            }
        )

    def _waiting_tables(self) -> frozenset[str]:
        """the tables waiting for a delta file or for their full (:attr:`_TableState.waiting`).

        :return: their names
        :rtype: frozenset[str]
        """
        return frozenset(name for name, state in self._states.items() if state.waiting)

    def _partitions_waiting(self) -> dict[str, int]:
        """each table's partitions queued and not yet applied, counted, in name order: for the log.

        :return: the counts, by table (function-local, read-only after)
        :rtype: dict[str, int]
        """
        states = self._states
        return {name: len(states[name].partitions) for name in sorted(states) if states[name].partitions}

    # --- what the registry tells it: messages for the owner --------------------------------------------------------

    def _post(self, message: Any) -> None:
        """hand the owner a message and ask for a pass: the one thing anything but the owner does to its state.

        :param message: the message
        :ptype message: Any
        :return: nothing
        :rtype: None
        """
        self._inbox = with_chunk(self._inbox, (message,))
        self._poked.set()

    def _on_row(self, table: str) -> Callable[[CacheInvalidationMessage], None]:
        def heard(message: CacheInvalidationMessage) -> None:
            # the owner adds the key, at its epoch, to the table's batches heard (_drain: a run of them one batch)
            self._post(message)

        return heard

    def _on_keys(self, table: str) -> Callable[[Any, str | None], None]:
        def heard(keys: Any, epoch: str | None) -> None:
            # an epoch's keys as one Arrow batch (an epoch record's rows, a delta file's): kept as they are
            self._post(_KeysHeard(table=table, keys=keys, epoch=epoch))

        return heard

    def _on_keys_with_file(self, table: str) -> Callable[[Any, str | None, str | None], None]:
        def heard(keys: Any, epoch: str | None, file: str | None) -> None:
            # as _on_keys, with the write version the record's file names (one name parsed, no log read): kept on the
            # change held (order B3)
            version = delta_file_version(file) if file is not None else None
            self._post(_KeysHeard(table=table, keys=keys, epoch=epoch, version=version))

        return heard

    def _on_dropped(self, table: str) -> Callable[[], None]:
        def dropped() -> None:
            # from 0.98.0 every drop heard here is this process's own (a migration here): the registry refuses an epoch
            # record naming the whole table with no reach, which no writer of 0.97.0 or later records (a migration's
            # announcement records a reset from 0.96.4, every load and clear its key prefixes), so the older writers'
            # re-read (legacy_whole_record, the rolling_upgrade read until 0.98.0) is gone. A table this process
            # dropped whole is a schema change: read again once, or reloaded from its full (schema_changed)
            self.schema_changed(table)

        return dropped

    def schema_changed(self, table: str, token: str | None = None) -> None:
        """a table was dropped or recreated (a migration): read it again whole, once, beside the copy. The one change
        a follower reads a table whole for, counted (``copy_follower_whole_reads_total{why="schema_change"}``). A table
        that opts in to delta files and starts from the volume is never read from L3: it waits for the writer's
        rebuild of it (:meth:`_wait_for_reload`). Told to the owner as a message, applied by the next pass.

        :param table: the table
        :ptype table: str
        :param token: the table's generation token once recreated, when known: an opted-in table's full is taken only
            at or past it
        :ptype token: str | None
        :return: nothing
        :rtype: None
        :raises KeyError: when the follower does not keep it
        """
        if table not in self._tables:
            raise KeyError(table)
        if self._fulls is not None and table in self._fulls.tables:
            bar = self._registry.generation_marks.highest_heard(table) if token is None else None
            self._post(_ReloadHeard(table=table, why="schema_change", token=token, bar=bar))
            return
        log.warning(
            "a followed table's schema changed; it alone is read again whole", extra={"extra_data": {"table": table}}
        )
        self._post(_WholeHeard(table=table, why="schema_change"))

    def _on_partition(self, table: str) -> Callable[[Mapping[str, str]], None]:
        def loaded(partition: Mapping[str, str]) -> None:
            self._post(_PartitionHeard(table=table, partition=dict(partition)))

        return loaded

    def _on_file_prefixes(self, table: str) -> Callable[[Sequence[Mapping[str, str]], str], None]:
        def cleared(prefixes: Sequence[Mapping[str, str]], epoch: str) -> None:
            self._post(_ClearHeard(table=table, epoch=epoch, prefixes=tuple(dict(prefix) for prefix in prefixes)))

        return cleared

    def _on_reset(self, table: str) -> Callable[[str | None], None]:
        def reset(token: str | None) -> None:
            if self._fulls is not None and table in self._fulls.tables:
                # the bar is the newest generation heard NOW, before anything heard after the reset raises it
                bar = self._registry.generation_marks.highest_heard(table) if token is None else None
                self._post(_ReloadHeard(table=table, why="reset", token=token, bar=bar))
                return
            log.info(
                "a followed table was reset by an operator; it alone is read again whole, as on a first start",
                extra={"extra_data": {"table": table, "why": "reset"}},
            )
            self._post(_WholeHeard(table=table, why="reset", force=True))

        return reset

    def _on_file_wanted(self, table: str) -> Callable[[WantedFile], None]:
        def wanted(file: WantedFile) -> None:
            self._post(_FileWantedHeard(table=table, file=file))

        return wanted

    def _on_file_read(self, table: str) -> Callable[[str, str], None]:
        def read(file: str, epoch: str) -> None:
            self._post(_FileReadHeard(table=table, file=file, epoch=epoch))

        return read

    def _on_file_landed_nothing(self, table: str) -> Callable[[str, str], None]:
        def landed_nothing(file: str, epoch: str) -> None:
            self._ask_landed_nothing(table, file, epoch)

        return landed_nothing

    def _ask_landed_nothing(self, table: str, file: str, epoch: str) -> None:
        """send the writer one ask for ``file``, a file whose record at ``epoch`` says nothing of its load landed, and
        never wait on it. The copy applied the record as no change already (the registry's
        ``_apply_unconfirmed_prefixes``): it holds nothing for it, waits for nothing, stages nothing, and the answer,
        a failure or no answer at all changes nothing here. Never asked again: no retry, no poll. An ask for the same
        file still in flight is not sent twice.

        MIGRATE STEP of 0.96.6's rolling upgrade; remove once no 0.96.5 writer can run. Why: a 0.96.5 writer that
        restarted (or took the lease) while the load ran left the file waiting to be confirmed at its start's walk,
        and only a copy's ask ends that (its confirm from L3 by key tells its fold). It then listed the file open in
        every full, never quiet-folded the table, and never marked the states it reaches current, so a copy past its
        held cap asking for those states never got its full. A 0.96.6 writer answers from what it heard, writing the
        file empty with no L3 read (``delta_recreate``'s ``_confirm_empty``). The ask rides the copy's one ask path
        (``recreate``, the ``delta-files`` forward family), counted by its answer on
        ``copy_follower_delta_file_recreate_requests_total``.

        :param table: the table
        :ptype table: str
        :param file: the file, as the record names it
        :ptype file: str
        :param epoch: the record's epoch
        :ptype epoch: str
        :return: nothing
        :rtype: None
        """
        asks = self._recreate
        if asks is None or self._status.phase is FollowerPhase.STOPPED:
            return
        held = self._landed_nothing_asks.get(file)
        if held is not None and not held.done():
            return

        async def ask() -> None:
            try:
                answer = await asks(table, file, epoch)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one ask, never sent again: the copy holds nothing for it
                contain(
                    exc,
                    log=log,
                    what="a copy follower's one ask for a file of a load that landed nothing failed; it is not sent "
                    "again and the copy holds nothing for it",
                )
                answer = "failed"
            _RECREATE_ASKS.labels(table=table, outcome=answer).inc()
            log.info(
                "a copy follower asked the writer once for a file of a load that landed nothing; it waits for nothing",
                extra={"extra_data": {"table": table, "file": file, "epoch": epoch, "answer": answer}},
            )

        def ended(task: asyncio.Task[None]) -> None:
            if self._landed_nothing_asks.get(file) is task:
                self._landed_nothing_asks = without_entry(self._landed_nothing_asks, file)

        task = asyncio.get_running_loop().create_task(ask(), name=f"copy follower one ask for {file}")
        task.add_done_callback(ended)
        self._landed_nothing_asks = with_entry(self._landed_nothing_asks, file, task)

    def _on_caught_up(self) -> None:
        self._poked.set()

    def _on_stamp_moved(self, message: CacheInvalidationMessage) -> None:
        self._poked.set()

    def _on_stamp_slice(self, prefix: Mapping[str, str]) -> None:
        # a slice of the stamp table moved: a pass reads the stamp, as for a row of it (nothing of the table is kept)
        self._poked.set()

    # --- the owner: applying the messages ---------------------------------------------------------------------------

    def _drain(self) -> None:
        """apply every message on the inbox, in the order sent. The owner's alone (the pass lock's holder), at the
        points it judges them; never while it awaits. A run of row messages becomes one batch a table (the only Python
        a key here: the message the registry built, and a column of it a run, both gone with the drain).

        :return: nothing
        :rtype: None
        """
        taken, self._inbox = self._inbox, ()
        messages = tuple(chain.from_iterable(taken))
        self._apply_messages(messages, 0, len(messages))

    async def _drained(self) -> None:
        """:meth:`_drain` a run of :data:`_MESSAGES_PER_TURN` at a time, letting the loop run between, until the inbox
        is short; the rest is drained with no await after it, so a caller's next step, with no await of its own, judges
        every message heard. Every drain of an async step is this one: a plain :meth:`_drain` of all that waited (the
        messages heard while a pass staged) held the loop 78 ms for 200,000 row messages (2026-11-25).

        :return: nothing
        :rtype: None
        """
        # the runs the inbox holds now beyond its last: a bounded count, never a loop on what arrives meanwhile (a
        # message posted while the loop runs between joins the last run, drained with no await)
        taken, self._inbox = self._inbox, ()
        messages = tuple(chain.from_iterable(taken))
        # the keys messages' batches built in the worker process, a table's at once; what is posted meanwhile waits in
        # the inbox behind these, as it would behind a run below. Function-local: the messages' places by table
        places: dict[str, list[int]] = {}
        for at, message in enumerate(messages):
            if isinstance(message, _KeysHeard) and message.batch is None and message.table in self._tables:
                places.setdefault(message.table, []).append(at)
        if places:
            built = list(messages)
            for name, ats in places.items():
                batches = await self._heard_batches(
                    self._tables[name], [(messages[at].keys, messages[at].epoch) for at in ats]
                )
                for at, batch in zip(ats, batches, strict=True):
                    built[at] = replace(messages[at], batch=batch)
            messages = tuple(built)
        messages = await self._named_ahead(messages)
        runs = max(0, (len(messages) - 1) // _MESSAGES_PER_TURN)
        for run in range(runs):
            self._apply_messages(messages, run * _MESSAGES_PER_TURN, (run + 1) * _MESSAGES_PER_TURN)
            await asyncio.sleep(0)
        left = messages[runs * _MESSAGES_PER_TURN :]
        if left:
            # ahead of what was posted meanwhile, drained with it and no await
            self._inbox = (left, *self._inbox)
        self._drain()

    async def _named_ahead(self, messages: tuple[Any, ...]) -> tuple[Any, ...]:
        """``messages``, each keys message of a table on delta files of :data:`INLINE_KEYS` keys or more with the states
        its keys name found in the copy's worker process (:attr:`_KeysHeard.scopes`): what the table then holds of it
        is its epoch and those states, never its keys (decision 58, :meth:`_hear`). The hand-off is the batch's state
        column copied into IPC on a thread, as :meth:`_heard_scopes` hands it. Why the worker: on the loop the states of
        100,000 keys took 8.6-9.3 ms (2026-11-25, :meth:`_heard_scopes`'s measure).

        :param messages: the messages taken, their key batches built
        :ptype messages: tuple[Any, ...]
        :return: the messages, those named carrying their states
        :rtype: tuple[Any, ...]
        """
        due = [
            at
            for at, message in enumerate(messages)
            if isinstance(message, _KeysHeard)
            and message.scopes is None
            and message.epoch is not None
            and message.batch is not None
            and message.batch.num_rows >= INLINE_KEYS
            and self._named_by_file(message.table)
        ]
        if not due:
            return messages
        built = list(messages)  # function-local: the messages, the named replaced
        for at in due:
            message = messages[at]
            followed = self._tables[message.table]
            assert followed.scope is not None and followed.scope_in_key is not None  # noqa: S101 -- _named_by_file's
            blob = await asyncio.to_thread(_column_ipc, [message.batch], followed.key[followed.scope_in_key])
            scopes = await self._workers.run(heard_scopes_job, followed.scope[1], blob)
            built[at] = replace(message, scopes=tuple(scopes))
        return tuple(built)

    def _named_by_file(self, table: str) -> bool:
        """whether a keys message of ``table`` is named in the worker ahead (decision 58): it takes delta files, the
        copy reads the epoch log, its key names its state, and it waits for its full or a file, or holds changes by
        file name.

        :param table: the table
        :ptype table: str
        :return: whether it does
        :rtype: bool
        """
        followed = self._tables.get(table)
        if followed is None or followed.scope_in_key is None or not self._names_files(table):
            return False
        # every change heard of it is held by file name (decision 58's 2026-12-07 amendment): its states named here
        return True

    def _apply_messages(self, messages: tuple[Any, ...], start: int, stop: int) -> None:
        """apply ``messages[start:stop]``, taken from the inbox, in order (:meth:`_drain`). One that raises is spent,
        as each before it; every message after it, to the end of ``messages``, goes back to the front of the inbox.

        :param messages: the messages taken
        :ptype messages: tuple[Any, ...]
        :param start: the first to apply
        :ptype start: int
        :param stop: one past the last to apply
        :ptype stop: int
        :return: nothing
        :rtype: None
        :raises ValueError: when a row message names another number of key values than its table's key holds
        """
        spent = start
        try:
            index = start
            while index < stop:
                # a run of row messages, each table's heard as one batch before any other message
                end = index
                while end < stop and isinstance(messages[end], CacheInvalidationMessage):
                    end += 1
                if end > index:
                    bad = self._flush_rows(messages, index, end)
                    if bad is not None:
                        spent = bad + 1
                        raise ValueError(
                            f"a row message of {messages[bad].table} names {len(messages[bad].ids)} key values, "
                            f"not the {len(self._tables[messages[bad].table].key)} its key holds"
                        )
                    spent = index = end
                    continue
                spent = index + 1
                self._apply_message(messages[index])
                index += 1
            spent = len(messages)
        finally:
            # raised: as the queue it was, what follows the message that raised stays the owner's to apply, first
            if spent < len(messages):
                self._inbox = (messages[spent:], *self._inbox)

    def _flush_rows(self, messages: tuple[Any, ...], start: int, stop: int) -> int | None:
        """each followed table's row messages of ``messages[start:stop]`` (every one a row message) heard as one batch,
        built by Arrow from the messages as they are: never a list a key (decision 35, and the 2026-11-24 ruling that
        rows and keys are Arrow end to end). A message of a table not followed is skipped. Why: the per-key lists this
        built on the event loop were part of ~10 s of loop stalls over a 40-minute local burst replay.

        :param messages: the messages taken
        :ptype messages: tuple[Any, ...]
        :param start: the first row message
        :ptype start: int
        :param stop: one past the last
        :ptype stop: int
        :return: the index of the first message naming another number of key values than its table's key, after
            every one before it was heard; None when there is none
        :rtype: int | None
        """
        run = messages[start:stop]
        names = pa.array(map(_TABLE_OF, run), pa.string())
        ids = pa.array(map(_IDS_OF, run), pa.list_(pa.string()))
        epochs = pa.array(map(_GENERATION_OF, run), pa.string())
        followed = [name for name in pc.unique(names).to_pylist() if name in self._tables]
        if not followed:
            return None
        widths = pc.take(
            pa.array([len(self._tables[name].key) for name in followed], pa.int32()),
            pc.index_in(names, value_set=pa.array(followed, pa.string())),
        )
        wrong = pc.fill_null(pc.not_equal(pc.list_value_length(ids), widths), False)
        bad: int | None = None
        if pc.any(wrong).as_py():
            bad = int(pc.index(wrong, True).as_py())
            names, ids, epochs = names.slice(0, bad), ids.slice(0, bad), epochs.slice(0, bad)
        for name in followed:
            mine = pc.equal(names, name)
            if not pc.any(mine).as_py():
                continue
            key = self._tables[name].key
            keys = ids.filter(mine)
            batch = pa.Table.from_arrays(
                [*(pc.list_element(keys, at) for at in range(len(key))), epochs.filter(mine)],
                schema=_heard_schema(key),
            )
            self._hear(name, batch, held=True)
        return None if bad is None else start + bad

    def _apply_message(self, message: Any) -> None:
        """apply one message that is not a row message (:meth:`_drain`).

        :param message: the message
        :ptype message: Any
        :return: nothing
        :rtype: None
        """
        if isinstance(message, _KeysHeard):
            self._hear(
                message.table,
                (
                    _heard_batch(self._tables[message.table], message.keys, message.epoch)
                    if message.batch is None
                    else message.batch
                ),
                held=message.held,
                epoch=message.epoch,
                scopes=message.scopes,
                version=message.version,
            )
        elif isinstance(message, _PartitionHeard):
            self._partition_heard(message.table, message.partition)
        elif isinstance(message, _ClearHeard):
            self._clear_heard(message.table, message.epoch, message.prefixes)
        elif isinstance(message, _WholeHeard):
            if message.force:
                self._put(message.table, replace(self._states[message.table], whole=message.why))
            self._read_whole(message.table, message.why)
        elif isinstance(message, _ReloadHeard):
            self._wait_for_reload(message.table, message.why, message.token, bar=message.bar)
        elif isinstance(message, _FileWantedHeard):
            self._file_wanted(message.table, message.file)
        elif isinstance(message, _FileReadHeard):
            self._read_by_later_record(message.table, message.file, message.epoch)
        else:  # pragma: no cover - every message type is listed above
            raise TypeError(f"a copy follower got a message it does not know: {type(message).__name__}")

    def _hear(
        self,
        table: str,
        batch: Any,
        *,
        held: bool,
        epoch: str | _PerRow | None = _PER_ROW,
        scopes: tuple[str, ...] | None = None,
        by_file: bool = True,
        version: int | None = None,
    ) -> None:
        """add a batch of keys heard to a table's (the owner's): kept as it is, never edited. Of a table on delta files
        whose epochs' records name their files, a batch is held by its epochs and states alone, its keys let go
        (decision 58 and its 2026-12-07 amendment, :meth:`_files_named`), and a pass reads its keys from the files a
        pass's bound at a time (:meth:`_take_held_files`); keys heard with no epoch wait until the changes held before
        them are heard (:attr:`_TableState.after_files`). Of any other table, and while it waits for its full, as before.

        Why every change, waiting or not (local run 16, 2026-12-07): the copy fell behind back-to-back LSF loads, and
        every key heard and not applied stayed in the serving process as Arrow batches, put back after each take and
        parked behind each write as one joined batch: the backlog grew to some 7.8M keys at 08:40 and 11.9M at 08:55,
        the serving process's large-block floor rose from 48 MiB to 861 MiB, and the pod was killed for memory. Held by
        file name the backlog is one entry an epoch, however far behind the copy is.

        :param table: the table
        :ptype table: str
        :param batch: the keys at their epochs (key columns as text, ``__epoch``)
        :ptype batch: pyarrow.Table
        :param held: whether it counts toward :data:`HELD_WHILE_WAITING_CAP` when the table waits for a file
        :ptype held: bool
        :param epoch: the one epoch every key was heard at (None: none); :data:`_PER_ROW` when the batch's rows say
        :ptype epoch: str | _PerRow | None
        :param scopes: the states the batch's keys name, found ahead in the worker; None when not found
        :ptype scopes: tuple[str, ...] | None
        :param by_file: whether it may be held by file name (False: keys a cleared prefix reaches, named by no file,
            heard only once no older change is held by file name, :meth:`_keys_of_cleared_prefixes`)
        :ptype by_file: bool
        :param version: the write version of the file the one epoch's record names (``epoch`` a str), kept on the
            change held by file name; None when not known
        :ptype version: int | None
        :return: nothing
        :rtype: None
        """
        if not batch.num_rows:
            return
        state = self._states[table]
        if by_file and self._names_files(table):
            named, unnamed = self._files_named(table, batch, epoch, scopes, version)
            if unnamed is not None and (state.files_heard or state.full_after is not None):
                # behind every change held by file name now: heard once those are (_files_settled)
                newest = max(state.files_heard, key=_epoch_order, default=None)
                state = replace(state, after_files=(*state.after_files, (newest, unnamed)))
            elif unnamed is not None:
                state = state.heard_after(unnamed, unnamed.num_rows)
            self._put(table, state.file_heard(named) if named else state)
            if held and state.file_waits and state.full_after is None:
                # a wait's cap counts what was heard since the wait began, held by file name or not
                self._held_while_waiting(table, batch.num_rows)
            elif state.waiting:
                self._say_held(table)
            return
        self._put(table, state.heard_after(batch, batch.num_rows))
        if held and state.file_waits and state.full_after is None:
            self._held_while_waiting(table, batch.num_rows)

    def _names_files(self, table: str) -> bool:
        """whether what is heard of ``table`` can be held by file name (decision 58): it takes delta files, and the copy
        reads the epoch log whose records name them.

        :param table: the table
        :ptype table: str
        :return: whether it can
        :rtype: bool
        """
        return self._changes is not None and self._tables[table].delta_files

    def _files_named(
        self,
        table: str,
        batch: Any,
        epoch: str | _PerRow | None,
        scopes: tuple[str, ...] | None,
        version: int | None = None,
    ) -> tuple[Mapping[str, _HeldFile], Any]:
        """what names a batch heard while ``table`` waits for its full or holds changes by file name (decision 58):
        each epoch it holds onto the states its keys name (None for a table whose key names no state) and how many
        keys, one entry an epoch, never one a key; and the keys heard with no epoch, which name no file (None: none).

        The states are read off the keys in the worker ahead (``scopes``, :meth:`_named_ahead`) for a keys message
        past :data:`INLINE_KEYS`; here otherwise. Here past that bound only where the table began to wait in the drain
        that heard it (a reset, a lost file's or a refused prefix's wait: the drain's later messages were not named
        ahead), or for a run of row messages (each row a message the drain built on the loop already, a run at most
        :data:`_MESSAGES_PER_TURN` messages but the drain's tail), or a waited file's keys read while it waits for its
        full: bounded by one batch heard, never by the wait.

        :param table: the table
        :ptype table: str
        :param batch: the keys at their epochs
        :ptype batch: pyarrow.Table
        :param epoch: the batch's one epoch, None for none, :data:`_PER_ROW` when its rows say
        :ptype epoch: str | _PerRow | None
        :param scopes: its keys' states found ahead, or None
        :ptype scopes: tuple[str, ...] | None
        :param version: the write version of the one epoch's file (``epoch`` a str); None when not known, and for a run
            of row messages (a row message names no file)
        :ptype version: int | None
        :return: the epochs and what each names; and the keys of no epoch, or None
        :rtype: tuple[Mapping[str, _HeldFile], pyarrow.Table | None]
        """
        followed = self._tables[table]
        at = followed.scope_in_key
        if epoch is None:
            return frozen(), batch
        if isinstance(epoch, str):
            if at is None:
                return frozen({epoch: _HeldFile(None, batch.num_rows, version)}), None
            if scopes is None:
                assert followed.scope is not None  # noqa: S101 -- scope_in_key's
                scopes = heard_scopes_of(followed.scope[1], batch.column(followed.key[at]))
            return frozen({epoch: _HeldFile(frozenset(scopes), batch.num_rows, version)}), None
        # a run of row messages, each row at its own epoch: one entry a distinct epoch (and state), never one a key
        epochs = batch.column(_EPOCH)
        unnamed = batch.filter(pc.is_null(epochs)) if epochs.null_count else None
        rows = batch.filter(pc.is_valid(epochs)) if unnamed is not None else batch
        columns = [_EPOCH] if at is None else [_EPOCH, followed.key[at]]
        # matched by Arrow's hash kernels (arrow_keys), never an Acero plan: a threaded plan can answer a null table
        pairs, places = distinct_rows(rows, columns)
        named: dict[str, _HeldFile] = {}  # function-local: one entry a distinct epoch
        heard = pairs.column(_EPOCH).to_pylist()  # one a distinct (epoch, state), never one a key
        counts = np.bincount(places, minlength=pairs.num_rows).tolist()
        values = pairs.column(columns[-1]).to_pylist() if at is not None else [None] * len(heard)
        for one, value, count in zip(heard, values, counts, strict=True):
            states, keys, _ = named.get(one, _HeldFile(None if at is None else frozenset(), 0))
            if states is not None:
                states = states | {followed.scope_of(value)}
            # a row message names no file: its version is learned when a pass reads its record (_take_files_of)
            named[one] = _HeldFile(states, keys + int(count))
        return frozen(named), unnamed if unnamed is not None and unnamed.num_rows else None

    def _say_held(self, table: str) -> None:
        """set ``table``'s held gauge: the changes it holds waiting for a file (:attr:`_TableState.held_count`) and the
        keys its changes held by file name name (:attr:`_TableState.files_heard`).

        :param table: the table
        :ptype table: str
        :return: nothing
        :rtype: None
        """
        state = self._states[table]
        # the changes held by file name count while the table waits for its full (they are what that wait holds); a
        # wait for a file counts what was heard since it began (held_count), never the backlog before it
        files = state.files_heard_keys if state.full_after is not None else 0
        _HELD_WHILE_WAITING.labels(table=table).set((state.held_count or 0) + files)

    def _put_back(self, table: str, rows: Any, keys: int | None = None) -> None:
        """put keys at their epochs back pending, ahead of what was heard since (the owner's).

        :param table: the table
        :ptype table: str
        :param rows: the keys at their epochs; None or empty for none
        :ptype rows: pyarrow.Table | None
        :param keys: how many keys they are, when known (else counted as rows)
        :ptype keys: int | None
        :return: nothing
        :rtype: None
        """
        if rows is None or not rows.num_rows:
            return
        back = (rows.select([*self._tables[table].key, _EPOCH]),)
        state = self._states[table].heard_ahead(back, rows.num_rows if keys is None else keys)
        # measured alone in the memory report (_TableState.put_back): the same batch, by identity
        self._put(table, replace(state, put_back=(*back, *state.put_back)))

    def _put_heard_back(self, table: str, batches: tuple[Any, ...]) -> None:
        """put batches of keys taken back pending, ahead of what was heard since (the owner's).

        :param table: the table
        :ptype table: str
        :param batches: the batches, as they were heard
        :ptype batches: tuple[Any, ...]
        :return: nothing
        :rtype: None
        """
        self._put(table, self._states[table].heard_ahead(batches, sum(batch.num_rows for batch in batches)))

    def _read_by_later_record(self, table: str, file: str, epoch: str) -> None:
        """the registry applies ``file`` at ``epoch`` (``on_file_read``), told before anything of the epoch: a wait for
        that file under an earlier epoch, a load's intent record named unconfirmed, ends here, as the writer's
        ``superseded`` ends it (:meth:`_file_looked`): the later record applies the file alone, once, and nothing of the
        intent is heard. So what that record and the records after it bring is never counted as held behind the file.

        Why (0.96.4, cobalt prod 2026-12-02 10:49:14-16 UTC): lsf_feed_why waited for a load's intent file; its next
        walk applied the hub's later record naming that same file and the back fill's next two loads, and every one of
        their keys counted as held: 510,720 past the 500,000 cap, two seconds into a wait the writer answered
        ``superseded`` 0.17 s later. The cap forgot what it held and reloaded 46 states whole from the full. The cap
        itself is unchanged: while a wait stands, every change held behind it counts, so its memory bound still holds
        for a wait that never ends. No time is judged: the wait ends on the record, never on how long it stood.

        :param table: the table
        :ptype table: str
        :param file: the file the epoch is applied from
        :ptype file: str
        :param epoch: the epoch
        :ptype epoch: str
        :return: nothing
        :rtype: None
        """
        state = self._states[table]
        wait = state.file_waits.get(file)
        if wait is None and self._tables[table].delta_files:
            # no wait stands: the intent may still be told after this record (the registry applied the confirm
            # first); it then begins none (_file_wanted)
            self._put(table, replace(state, files_confirmed=with_entry(state.files_confirmed, file, epoch)))
            return
        if wait is None or wait.why != UNCONFIRMED_FILE_WAIT:
            return
        waited, applied = split_generation_token(wait.epoch), split_generation_token(epoch)
        if waited is None or applied is None or waited[0] != applied[0] or waited[1] >= applied[1]:
            return  # only a later record of the same log supersedes the intent
        self._file_read(table, file, why="a later record of the table names the file")

    def _forget_confirmed(self, table: str) -> None:
        """let go of each file :attr:`_TableState.files_confirmed` holds at an epoch the registry's mark of ``table``
        has passed: every record before it was told, so no intent naming it is told after. Only after the drain that
        follows a walk: an intent the walk told is heard in that drain first.

        :param table: the table
        :ptype table: str
        :return: nothing
        :rtype: None
        """
        state = self._states[table]
        if not state.files_confirmed:
            return
        mark = split_generation_token(self._registry.generation_marks.recorded(table) or "")
        if mark is None:
            return
        gone = [
            file
            for file, epoch in state.files_confirmed.items()
            if (at := split_generation_token(epoch)) is not None and at[0] == mark[0] and at[1] <= mark[1]
        ]
        if gone:
            self._put(table, replace(state, files_confirmed=without_entries(state.files_confirmed, gone)))

    def _confirmed_before(self, table: str, file: WantedFile) -> bool:
        """whether a load's intent wait for ``file`` is told after a later record applied its file (the registry applied
        the confirm first): the later record applied the file alone, once, as it would have ended the wait
        (:meth:`_read_by_later_record`); the entry is let go.

        :param table: the table
        :ptype table: str
        :param file: what the registry said
        :ptype file: WantedFile
        :return: whether it was
        :rtype: bool
        """
        state = self._states[table]
        confirmed = state.files_confirmed.get(file.file)
        if file.why != UNCONFIRMED_FILE_WAIT or confirmed is None:
            return False
        waited, applied = split_generation_token(file.epoch), split_generation_token(confirmed)
        if waited is None or applied is None or waited[0] != applied[0] or waited[1] >= applied[1]:
            return False
        self._put(table, replace(state, files_confirmed=without_entry(state.files_confirmed, file.file)))
        log.info(
            "a load's intent was told after the record confirming its file: no wait begins",
            extra={"extra_data": {"table": table, "file": file.file, "epoch": file.epoch, "confirmed_at": confirmed}},
        )
        return True

    def _held_while_waiting(self, table: str, count: int) -> None:
        """count changes heard while ``table`` waits for a delta file; past :data:`HELD_WHILE_WAITING_CAP` stop
        holding them (:meth:`_held_past_cap`).

        :param table: the table
        :ptype table: str
        :param count: the changes just heard
        :ptype count: int
        :return: nothing
        :rtype: None
        """
        state = self._states[table]
        before = state.held_count or 0
        held = before + count
        self._put(table, replace(state, held_count=held))
        _HELD_WHILE_WAITING.labels(table=table).set(held)
        if held > HELD_WHILE_WAITING_CAP:
            # past a multiple of the cap now and not before: a count landing on a multiple (500,000) is not past it,
            # so its next count is the crossing (by floor division alone, 500,000 then 600,000 never said it)
            cap = HELD_WHILE_WAITING_CAP
            self._held_past_cap(table, held, crossed=before <= cap or (held - 1) // cap != (before - 1) // cap)

    def _held_past_cap(self, table: str, count: int, *, crossed: bool) -> None:
        """a table waiting for a delta file holds more changes than :data:`HELD_WHILE_WAITING_CAP`: it waits for the
        writer's next full at or past the newest epoch heard instead (:meth:`_wait_for_reload`), forgetting what it held
        and the files it waited for, which that full holds. Without fulls for the table there is nothing else to wait
        for: it keeps holding, said at WARNING once a cap's worth.

        Only the states what it forgot touched are reloaded and held meanwhile (:attr:`FullWait.judge`), and the
        writer is asked to fold them now (:meth:`_ask_for_states`). Why (0.96.1, cobalt prod 2026-12-01):
        lsf_county_projections held 539,090 changes at 03:54:39 and waited for the whole table's full at or past
        ``...:4111``, which never came: the fold folds a state only once its changes reach half its part, moves only
        the parts it folds, and its quiet pass skips a table with changes pending, so the table's oldest part stayed
        behind the bar while every scope of the site was held, writes stopped or not.

        :param table: the table
        :ptype table: str
        :param count: the changes it holds
        :ptype count: int
        :param crossed: whether this count crossed a multiple of the cap
        :ptype crossed: bool
        :return: nothing
        :rtype: None
        """
        if self._fulls is None or table not in self._fulls.tables:
            if crossed:
                log.warning(
                    "a copy follower's table waiting for a delta file holds past its cap and has no full to wait for "
                    "instead: it keeps holding",
                    extra={"extra_data": {"table": table, "held": count, "cap": HELD_WHILE_WAITING_CAP}},
                )
            return
        log.warning(
            "a copy follower's table waiting for a delta file held past its cap: it stops holding and waits for the "
            "writer's next full instead, reading nothing from L3",
            extra={"extra_data": {"table": table, "held": count, "cap": HELD_WHILE_WAITING_CAP}},
        )
        # the full at or past the newest epoch heard holds every change held
        self._wait_for_reload(
            table, "held_past_cap", self._registry.generation_marks.highest_heard(table), name_states=True
        )
        self._end_held_count(table)

    async def _held_for_waits(self, waits: frozenset[str]) -> bool:
        """count, for each table on delta files that does not wait, the keys it holds back for ``waits`` (the scopes a
        waiting table holds whole, :meth:`_frozen_scopes`) against :data:`HELD_WHILE_WAITING_CAP`, as a waiting table's
        own held changes count; past it the table stops holding them and waits for the writer's full of the states the
        keys it forgets name, through the same loud path (:meth:`_held_past_cap`: said at WARNING, the writer asked to
        fold those states, nothing read from L3), never a silent drop and never a whole table's reload when its keys
        name their states. Without fulls for it, it keeps holding, said at WARNING once a cap's worth.

        **Why** (the owner's ruling of 2026-12-14): a scope held whole holds every table's keys of it while one table
        waits, and the wait may be long (a writer recreating a file, a full not yet published); with no bound the other
        tables' held keys grew with no end. Counted one count a state over the table's keys heard, Arrow on a thread
        (:func:`~threetears.core.collections.copy_key_work.heard_scope_counts`), never one a key, and one count an epoch
        over its changes held by file name. Only while some scope is held whole: a pass with no wait counts nothing.

        :param waits: the scopes waiting tables hold whole
        :ptype waits: frozenset[str]
        :return: whether a table began to wait for its full
        :rtype: bool
        """
        counts: dict[str, int] = {}  # function-local: one a table
        went = False
        for name, table in sorted(self._tables.items()):
            state = self._states[name]
            if not table.delta_files or table.scope is None or table.scope_in_key is None or state.waiting:
                continue
            column = table.key[table.scope_in_key]
            prefix = table.scope[1]
            named = await asyncio.to_thread(
                heard_scope_counts, [(prefix, batch.column(column)) for batch in state.heard if batch.num_rows]
            )
            # the keys heard as keys of those scopes, and the changes held by file name that may name one of them (left
            # in their files while the wait holds them, _take_held_files), each by its keys, as a load's wait counts
            # them (_parked)
            held = sum(count for scope, count in named if scope in waits) + sum(
                entry.keys for entry in state.files_heard.values() if entry.states is None or entry.states & waits
            )
            if not held:
                continue
            counts[name] = held
            if held > HELD_WHILE_WAITING_CAP:
                before = self._held_for_waits_counts.get(name, 0)
                cap = HELD_WHILE_WAITING_CAP
                self._held_past_cap(name, held, crossed=before <= cap or (held - 1) // cap != (before - 1) // cap)
                went = went or self._states[name].waiting
        self._held_for_waits_counts = frozen(counts)
        return went

    def _parked(self, table: str, keys: int) -> None:
        """a pass put back the keys of the states ``table``'s loads' waits hold (:meth:`_light_holds`), just now as its
        newest-put-back batch: that batch is parked (taken again only beside something heard since). What counts toward
        :data:`HELD_WHILE_WAITING_CAP` is only what was heard since the wait began and is still held: the count heard
        since (:meth:`_held_while_waiting`), or the keys put back when fewer (the rest, of other states, applied).

        Why the put-back keys were the count (0.96.1, 2026-11-30): a load's wait then held only its own states, so the
        changes heard of every other state applied, and the count heard overstated what the wait held; the keys put
        back were what it held. That reason never needed the backlog pending before the wait: those keys were in memory
        with or without it, and the cap bounds what a wait adds, which grows with no end only if its file never comes.
        Counted whole, an LSF load naming every state of its table counted the table's whole backlog: in local run 15
        (2026-12-07) all 9 cap trips came 0-22 s into a wait with 518k-1.58M counted, while at most 122k keys were heard
        during any wait, and each asked for a full it never needed (its files were on the volume).

        :param table: the table
        :ptype table: str
        :param keys: the keys put back; 0 for none
        :ptype keys: int
        :return: nothing
        :rtype: None
        """
        state = self._states[table]
        parked = state.heard[0] if keys and state.heard else None
        # what the waits hold of the changes held by file name: each entry that may name one of their states
        light = self._wait_held.get(table, frozenset())
        files = sum(entry.keys for entry in state.files_heard.values() if entry.states is None or entry.states & light)
        self._put(table, replace(state, parked=parked, held_count=min(state.held_count or 0, keys + files)))
        self._say_held(table)

    def _park_behind_write(self, table: str, held: frozenset[str], put: int) -> None:
        """a pass put back ``table``'s keys whose scope a write in progress holds (``held``: every scope the pass
        held), just now as its ``put`` newest-put-back batches: they are parked as one batch, joined after any batch
        parked before and untaken this pass (:func:`_write_parked`), under ``held``. No pass takes them again while the
        write holds every scope of ``held``. The write's commit or abandon releases its scopes: the stamp's row moves
        and pokes a pass (:meth:`_on_stamp_moved`), and that pass, the write holding fewer scopes, takes them.

        Nothing is timed, capped or forgotten: they stay heard keys at their epochs (the status's ``pending`` counts
        them), read once and applied with every later key of theirs, which the same write holds and this joins to them.

        Never called for a pass that also held scopes back for the bound (its put-back keys may be theirs, and those
        are due the next pass), nor for one that put back a key heard past the generation read before its stamp (due
        the next pass's stamp, not a write): such a pass leaves what it put back to be taken again, as before.

        :param table: the table
        :ptype table: str
        :param held: the write's scopes, every scope the pass held
        :ptype held: frozenset[str]
        :param put: how many batches the pass just put back, at the head of the table's batches heard
        :ptype put: int
        :return: nothing
        :rtype: None
        """
        state = self._states[table]
        if not put or state.waiting:
            return
        before = _write_parked(state, held)
        new = state.heard[:put]
        # oldest first, as they were heard; one batch: the Arrow tables' chunks joined, nothing copied
        batches = new if before is None else (before, *new)
        parked = batches[0] if len(batches) == 1 else joined(batches, _heard_schema(self._tables[table].key))
        rest = tuple(batch for batch in state.heard[put:] if batch is not before)
        self._put(table, state.parked_behind_write(parked, held, rest))

    def _end_held_count(self, table: str) -> None:
        """``table`` holds nothing heard while waiting for a file any more: its count and gauge are zero.

        :param table: the table
        :ptype table: str
        :return: nothing
        :rtype: None
        """
        state = self._states[table]
        if state.held_count is not None:
            self._put(table, replace(state, held_count=None))
            _HELD_WHILE_WAITING.labels(table=table).set(0)

    def _forget_heard(self, table: str) -> None:
        """forget every key heard of ``table`` (the owner's): a whole read, a reset's full, replaces the table.

        :param table: the table
        :ptype table: str
        :return: nothing
        :rtype: None
        """
        self._put(
            table,
            replace(
                self._states[table],
                heard=(),
                heard_count=0,
                files_heard=frozen(),
                files_judge=None,
                after_files=(),
                put_back=(),
            ),
        )

    def _read_whole(self, table: str, why: str) -> None:
        """read ``table`` again whole at the next apply; drops heard before that read are one read.

        :param table: the table
        :ptype table: str
        :param why: a :data:`WHOLE_READ_WHYS` key
        :ptype why: str
        :return: nothing
        :rtype: None
        """
        self._put(table, self._states[table].covered_by_whole(why))
        # the whole read covers a partition the copy refused: no longer behind for it
        self._refused_partitions = self._refused_partitions - {table}
        self._poked.set()

    def _partition_heard(self, table: str, partition: Mapping[str, str]) -> None:
        """a load's partition of ``table`` (the owner's).

        A table that opts in to delta files refuses it, loudly: a record naming no file is the only way one reaches
        here (an older writer's or broker's, mid-roll), and reading its prefix back is an L3 read by every copy, the
        load election night could not carry. Counted (``copy_follower_partition_refused_total``) and logged at ERROR;
        the copy waits for the writer's full when it loads the table from the volume, and reads nothing from L3 (ruling
        C of 2026-11-23, step 5).

        :param table: the table
        :ptype table: str
        :param partition: the columns its rows hold and their values
        :ptype partition: Mapping[str, str]
        :return: nothing
        :rtype: None
        """
        if self._tables[table].delta_files:
            counter(
                "copy_follower_partition_refused_total",
                description="key prefixes of a table that opts in to delta files a copy was told to read again from L3 "
                "(a record naming no file: an older writer's or broker's) and refused; the copy waits for the "
                "writer's full instead, reading nothing from L3",
                label_names=("table",),
            ).labels(table=table).inc()
            waits = self._fulls is not None and table in self._fulls.tables
            log.error(
                "a copy refused to read a key prefix of a table that opts in to delta files from L3: its record names "
                "no file (an older writer or broker); the copy waits for the writer's full",
                extra={"extra_data": {"table": table, "prefix": dict(partition), "waits_for_full": waits}},
            )
            if waits:
                # only the states the prefix names are reloaded from the full, when it names its state column and the
                # key holds it (_reload_states); else the whole table. Why (2026-12-03): every refused prefix
                # reloaded the whole table from the full, though a load's prefix is every row its change wrote
                self._wait_for_reload(
                    table,
                    "partition_refused",
                    None,
                    keep=True,
                    scopes=_prefix_states(self._tables[table], (partition,)),
                )
            return
        if self._states[table].full_after is not None:
            # a load into the table a reset left: read once its full is reloaded (no pass takes it meanwhile)
            self._queue_partition(table, partition)
            return
        if self._states[table].whole is not None:
            return  # the whole read to come covers it, a partition on any columns
        if not _key_prefix(self._tables[table], partition):
            # a partition on columns no key leads: only a writer older than 0.95.0 recorded one, and from 0.98.0 none is
            # left in a roll (a release reads what the release before it writes; every 0.97.x load names key
            # prefixes). Refused, loudly: never read whole, which the rolling_upgrade read did until 0.98.0
            counter(
                "copy_follower_unkeyed_partition_refused_total",
                description="partitions on columns no key leads a copy was told to read again (only a writer older "
                "than 3tears 0.95.0 records one) and refused, reading nothing",
                label_names=("table",),
            ).labels(table=table).inc()
            log.error(
                "a copy refused a partition on columns no key leads: only a writer older than 3tears 0.95.0 records "
                "one, and none is supported from 0.98.0; nothing is read, and the table is behind until a whole read "
                "of it (a reset) or a restart",
                extra={"extra_data": {"table": table, "partition": dict(partition)}},
            )
            # never current past a change it did not apply: the pass says the table behind and holds the stamp
            self._refused_partitions = self._refused_partitions | {table}
            return
        self._queue_partition(table, partition)

    def _clear_heard(self, table: str, epoch: str, prefixes: Sequence[Mapping[str, str]]) -> None:
        """the key prefixes a delta file of ``table`` clears, at its epoch (the owner's): the keys they reach are named
        at the next pass (a local read of the copy), before its keys are taken. A table waiting for its full keeps them
        to name over the full once reloaded, never against the old copy.

        :param table: the table
        :ptype table: str
        :param epoch: the epoch
        :ptype epoch: str
        :param prefixes: the prefixes
        :ptype prefixes: Sequence[Mapping[str, str]]
        :return: nothing
        :rtype: None
        """
        if not self._tables[table].delta_files:
            return
        state = self._states[table]
        if state.whole is not None and state.full_after is None:
            return  # the whole read to come covers it
        if any(not prefix for prefix in prefixes):
            self._emptied_heard(table, epoch)
            return
        cleared = (*state.cleared, (epoch, tuple(frozen(prefix) for prefix in prefixes)))
        self._put(table, replace(state, cleared=cleared))

    def _emptied_heard(self, table: str, epoch: str) -> None:
        """a reset heard from its delta file (the clear, the one empty prefix) at ``epoch`` (the owner's): the table
        holds nothing older, so everything heard of it before (keys, partitions, prefixes cleared, and any stage of them)
        is let go, and the next pass empties the copy's table and stages the keys heard after it onto nothing
        (:meth:`_stage`). The registry tells the file's keys right after the clear, so every key heard from here is of
        the reset or later.

        Why (study of unknown keys, 2026-12-02, cause 2): a reset's record named no file, so a copy reloaded the table
        whole from the writer's full. Now its file names the change, and the copy's work is the reset's own rows: its
        parts of the table are replaced by name, no row of the old table read, no key of it enumerated.

        A table waiting for a delta file or for its full when the reset arrives keeps the reset as before (a reload
        from the volume at or past the reset): what it holds is judged against that full, and a wait is no time to
        empty it.

        :param table: the table
        :ptype table: str
        :param epoch: the reset's epoch
        :ptype epoch: str
        :return: nothing
        :rtype: None
        """
        if self._states[table].waiting:
            log.info(
                "a followed table waiting for a file or its full was reset: it is reloaded from the volume at or past the "
                "reset, as before",
                extra={"extra_data": {"table": table, "epoch": epoch}},
            )
            if self._fulls is not None and table in self._fulls.tables:
                self._wait_for_reload(table, "reset", epoch)
            else:
                self._put(table, replace(self._states[table], whole="reset"))
                self._read_whole(table, "reset")
            return
        # whatever an earlier pass staged of it is of the old table: forgotten, never applied
        self._forget_tables_now([table])
        state = self._states[table]
        if state.whole is not None:
            return  # a whole read staged and now due again reads the table past the reset: it covers it
        # the changes held by file name before the reset (decision 58), and the keys of no epoch heard behind them,
        # are of the old table too: let go with the keys heard (WHY, fold of 0.96.6 into the plans line: kept, the
        # take read them after the clear and put a write the reset removed back into the emptied table)
        self._put(
            table,
            replace(
                state.heard_now(()),
                partitions=(),
                cleared=(),
                parked=None,
                emptied=epoch,
                files_heard=frozen(),
                after_files=(),
            ),
        )
        _EMPTIED_BY_RESET_FILE.labels(table=table).inc()
        log.info(
            "a followed table was reset and its reset names its delta file: the copy's table is emptied and the reset's "
            "rows applied from the file, never reloaded",
            extra={
                "extra_data": {
                    "table": table,
                    "epoch": epoch,
                    "let_go_keys": state.heard_count,
                    "let_go_files": len(state.files_heard),
                }
            },
        )

    def _file_wanted(self, table: str, file: WantedFile) -> None:
        """an epoch's delta file the registry could not apply (the owner's): the table waits for it (decision 29).

        :param table: the table
        :ptype table: str
        :param file: what the registry said
        :ptype file: WantedFile
        :return: nothing
        :rtype: None
        """
        if self._confirmed_before(table, file):
            return
        if file.why == UNCONFIRMED_FILE_WAIT and self._covered_here(table, file.file):
            # the full this copy loaded the table from holds the load's change (it covers the file by name, decision
            # 53): nothing is waited for, nobody asked. Why: confirming it is the writer's only while a full does not
            # hold it already; a start with no writer waited here for ever (0.96.2, _NO_WRITER_ANSWERS)
            log.info(
                "a load's unconfirmed file is covered by the full the copy loaded: not waited for",
                extra={"extra_data": {"table": table, "file": file.file, "epoch": file.epoch}},
            )
            return
        # the states the record names its commit touched (a commit too big to list): read-only, carried to the wait
        scopes = frozenset(file.scopes) if file.scopes is not None else None
        if scopes is not None and not scopes and not file.prefixes:
            # its record names every state its commit wrote, and none (complete_scopes answers ()): no row and no
            # delete marker, so the file holds nothing to apply and no full holds anything of it. Nothing is waited
            # for or reloaded. Why (2026-12-03): read as "states not known", such a commit (0 rows) sent
            # the table waiting for the whole table's full, every state held meanwhile
            log.info(
                "an epoch's delta file whose commit wrote no state is not waited for: it holds nothing to apply",
                extra={"extra_data": {"table": table, "file": file.file, "epoch": file.epoch, "why": file.why}},
            )
            return
        if file.keys_unknown and self._fulls is not None and table in self._fulls.tables:
            # its keys were only in the file, so the writer recovers the table (decision 28) and publishes a full
            # holding it; the copy waits for that full, keeping what it heard, and asks the writer once
            self._wait_for_reload(table, "file_lost", file.epoch, keep=True, scopes=scopes)
            self._wait_for_file(
                table, file.file, file.epoch, file.why, reach="keys_unknown", watch=False, scopes=scopes
            )
            return
        self._wait_for_file(
            table,
            file.file,
            file.epoch,
            file.why,
            reach="keys_unknown" if file.keys_unknown else "prefixes",
            scopes=scopes,
            prefixes=file.prefixes,
            intent=file.intent,
        )

    def _wait_for_reload(
        self,
        table: str,
        why: ReloadWhy,
        token: str | None,
        *,
        keep: bool = False,
        bar: str | None = None,
        scopes: frozenset[str] | None = None,
        name_states: bool = False,
    ) -> None:
        """an opted-in table was reset or recreated: never read it from L3 (decisions 12 and 14 of the delta-files
        design: the writer rebuilds it from L3 once and publishes its full). Forget everything the copy heard or staged
        of the table the reset replaced, hold what is heard of it from now on, say in the status that it waits, and look
        for a full holding it at or past the reset (:meth:`_reload_when_published`). The copy keeps serving the table as
        it held it, and keeps following every other table. A second reset while it waits raises the bar to the newer.

        :param table: the table
        :ptype table: str
        :param why: what it waits for (:data:`ReloadWhy`; ``held_past_cap``: a table waiting for a file held more
            changes than :data:`HELD_WHILE_WAITING_CAP`, and the full at or past the newest heard holds them all)
        :ptype why: ReloadWhy
        :param token: the reset's generation token, when the record named it
        :ptype token: str | None
        :param keep: keep what the copy heard of the table and has not applied, to apply over the full (``file_lost``:
            the table was not replaced, a commit too big to list lost its file and the writer recovers the table,
            decision 28); a reset or a schema change replaced the table, so what was heard of the old one is forgotten
        :ptype keep: bool
        :param bar: the newest generation heard of the table when the reset was heard (its message's); None reads it now
        :ptype bar: str | None
        :param scopes: the scopes (states) the change the full must cover touched (:attr:`FullWait.scopes`); None
            when not known, or for a wait that replaces the table
        :ptype scopes: frozenset[str] | None
        :param name_states: (``held_past_cap``) reload only the states what the table forgets touched: those its waits,
            partitions and prefixes name, and those its keys heard name (:attr:`FullWait.judge`)
        :ptype name_states: bool
        :return: nothing
        :rtype: None
        """
        after = (
            FullWait(why=why, token=token, inclusive=True, scopes=scopes)
            if token is not None
            else FullWait(
                why=why,
                token=bar if bar is not None else self._registry.generation_marks.highest_heard(table),
                inclusive=False,
                scopes=scopes,
            )
        )
        waiting = self._states[table].full_after
        if self._told_again(waiting, after, keep=keep):
            # the same reset told a second time: a writer following its own copy hears its reset from the commit's
            # record (the reset's token) and from its own process (no token, the bar the newest heard). Heard after the
            # record, that bar is the reset's own generation, and a wait past it is never met by the full the writer
            # publishes at the reset (replay of 2026-11-03, run 2026-11-27: latest_results_candidates_by_id served its
            # pre-reset rows until the run was stopped). The wait the record set stands
            log.info(
                "a reset already waited for was told again with no token: the wait for the full at the reset stands",
                extra={"extra_data": {"table": table, "why": why, "full_after": waiting.token if waiting else None}},
            )
            return
        if keep:
            # one wait for the full covering both, with every reason of each and so every policy either had
            # (merged_wait): its states, bar and incarnation joined, never lowered
            after = merged_wait(waiting, after, keep=True)
        log.warning(
            "a followed table that opts in to delta files was reset or recreated: it is reloaded from the writer's "
            "full on the volume once published, never read from L3; the copy serves it as it held it meanwhile",
            extra={"extra_data": {"table": table, "why": why, "token": token, "full_after": after.token}},
        )
        self._count_reload(table, why)
        # a stage of the table from before the reset holds the table it replaced: never applied (its keys are put
        # back heard, then kept or forgotten below)
        self._forget_tables_now([table])
        # the full it waits for, and what it keeps or forgets, in one record
        state = self._states[table]
        if keep:
            # a key heard with no epoch has no change to apply from a file; its epochs say what it waits for
            kept = tuple(batch.filter(pc.is_valid(batch.column(_EPOCH))) for batch in state.heard)
            heard = tuple(batch for batch in kept if batch.num_rows)
            self._put(table, replace(state, whole=None, full_after=after).heard_now(heard))
            self._say_full_reach(table, after)
        else:
            named = self._named_states(table, state) if name_states else None
            if named is not None and state.files_heard:
                # the changes it held by file name are forgotten with its keys: their states are reloaded too, the
                # whole table when one names none (decision 58)
                by_file = [entry.states for entry in state.files_heard.values()]
                named = (
                    None
                    if any(states is None for states in by_file)
                    else named.union(*(states for states in by_file if states is not None))
                )
            if named is not None:
                # the states what is forgotten touched: those named now, and those its keys name, found in the worker
                # before the full is looked for (_judge_held_states). The batches are references, never copied
                after = replace(after, scopes=named, judge=state.heard or None)
            # every reason of the wait standing joins it, so it keeps every policy that wait had (merged_wait)
            after = merged_wait(waiting, after, keep=False)
            # what was heard of the table the reset replaced is forgotten with its whole read, partitions and prefixes
            self._put(table, replace(state.covered_by_whole(None), cleared=(), full_after=after))
            self._say_full_reach(table, after)
            # the waits were for files of the table the reset replaced
            self._end_file_waits(table, "the table was reset or recreated: its full replaces it")
        self._look_for_full(table, why)

    @staticmethod
    def _told_again(waiting: FullWait | None, after: FullWait, *, keep: bool) -> bool:
        """whether ``after``, a wait with no token, is a reset the copy already waits for at its token: the table waits
        for a full at a reset of the same kind (among the reasons that joined its wait), and the new wait's bar (the newest generation heard) is at or before
        that reset, so the reset it tells is that one or an older one. A newer reset's record names its own token and
        raises the bar as before.

        :param waiting: the wait the table holds, None when none
        :ptype waiting: FullWait | None
        :param after: the wait asked now
        :ptype after: FullWait
        :param keep: whether the wait asked now keeps what was heard (a lost file's, never a reset's)
        :ptype keep: bool
        :return: whether the wait asked now changes nothing
        :rtype: bool
        """
        if keep or after.inclusive or waiting is None or not waiting.inclusive or after.why not in waiting.reasons:
            return False
        if waiting.token is None or after.token is None:
            return False
        have, new = split_generation_token(waiting.token), split_generation_token(after.token)
        return have is not None and new is not None and have[0] == new[0] and have[1] >= new[1]

    def _wait_for_recovery(self, table: str, reason: str, token: str) -> None:
        """the copy can no longer walk an opted-in table's epoch log (a :data:`_LOG_LOST` reason): never read it from
        L3, by the change notes or whole (decision 28 of the delta-files design: the writer recovers the table with
        one recovery delta folded into its full, and publishes it). The copy waits for a full holding the table under
        the incarnation of the log it reads now and past its mark, then reloads the table alone from it
        (:meth:`_reload_from_volume`): only the parts it does not already hold as they are, those the recovery folded
        again (:meth:`_recovered_parts_moved`), and walks the log from the full's version. Unlike a reset, nothing the copy heard
        is of a table that was replaced: what it heard and had not applied is held, and put back over the full, less
        what the full already holds. The copy keeps serving the table as it held it, and keeps following every other
        table.

        :param table: the table
        :ptype table: str
        :param reason: the registry's behind reason
        :ptype reason: str
        :param token: the table's generation as read now, under the log the copy reads
        :ptype token: str
        :return: nothing
        :rtype: None
        """
        after = self._recovery_wait(table, reason, token)
        log.warning(
            "the epoch log of a followed table that opts in to delta files cannot be walked from the copy's mark: it is "
            "reloaded from the writer's recovered full on the volume once published, never read from L3; the copy "
            "serves it as it held it meanwhile",
            extra={"extra_data": {"table": table, "reason": reason, "read": token, "full_after": after.token}},
        )
        # counted once its reload lands, as what it reloaded (_count_recovered): only then is it known
        # a stage is put back as the keys it held, which are held with the rest of what was heard
        self._forget_tables_now([table])
        self._put(table, replace(self._states[table], whole=None, full_after=after))
        self._say_full_reach(table, after)
        self._look_for_full(table, after.why)

    def _recovery_wait(self, table: str, reason: str, token: str) -> FullWait:
        """the full a table whose log the copy cannot walk (``reason``) waits for: under the incarnation of the log it
        reads now, past its mark; for a restored log's record (``restored``), at or past that record's epoch.

        Why the record's epoch for ``restored`` and not the mark: the mark stops just before the record, so a full past
        the mark but before the record would be taken, its version adopted, and the next walk would meet the record
        again. A full at or past it holds every row the record brackets; the walk from its version starts after it.
        The why is the lost log's, so the copy asks the writer for its recovery once a wait (``asks_recovery``).

        :param table: the table
        :ptype table: str
        :param reason: the registry's behind reason, one of :data:`_LOG_LOST`
        :ptype reason: str
        :param token: the table's generation as read now, under the log the copy reads
        :ptype token: str
        :return: the wait
        :rtype: FullWait
        """
        restored = self._registry.restored_epoch(table) if reason == "restored" else None
        if restored is not None:
            return FullWait(
                why="lost epoch log", token=restored, inclusive=True, incarnation=restored.rpartition(":")[0]
            )
        return FullWait(
            why="lost epoch log",
            token=self._registry.generation_marks.recorded(table),
            inclusive=False,
            incarnation=token.rpartition(":")[0],
        )

    def _count_recovered(self, table: str, entry: FullTable, moved: frozenset[str] | None, after: FullWait) -> None:
        """count a lost log's reload once it landed, as what it reloaded (``collection_whole_reloads_total``): ``lost_log``
        when it reloaded every part of the recovered full, ``lost_log_parts`` when only some (their number said at
        WARNING), nothing when none (the copy held every part as it is). Why (2026-12-03): counted as the wait
        began, every such reload said ``lost_log``, though it reloaded only the parts the recovery moved, or none.

        :param table: the table
        :ptype table: str
        :param entry: the recovered full's entry of the table
        :ptype entry: FullTable
        :param moved: the states reloaded (:meth:`_recovered_parts_moved`); None for every one
        :ptype moved: frozenset[str] | None
        :param after: the wait it ended: counted once under each of its reasons in
            :data:`~threetears.core.collections.copy_full_wait.RECOVERED_WHYS` (a full past a whole-table note counts
            ``notes_whole`` and ``notes_whole_parts`` the same way), so a reload both waited for is seen
            under both
        :ptype after: FullWait
        :return: nothing
        :rtype: None
        """
        parts = len(entry.parts) if moved is None else sum(1 for part in entry.parts if part.scope in moved)
        if not parts and moved is not None:
            return
        for why in sorted(after.reasons & RECOVERED_WHYS):
            whole, some = (NOTES_WHOLE, NOTES_WHOLE_PARTS) if why == "notes_whole" else (LOST_LOG, LOST_LOG_PARTS)
            if parts == len(entry.parts):
                WHOLE_RELOADS.count(whole, table=table)
            else:
                WHOLE_RELOADS.count(some, detail={"parts": parts, "of": len(entry.parts)}, table=table)

    def _count_reload(self, table: str, why: ReloadWhy) -> None:
        """count the whole reload a wait for ``table``'s full makes (``collection_whole_reloads_total``), said at
        WARNING for a recovery (Pace, 2026-11-26: a recovery reload is never silent, and a replay fails on one).

        Counted as the wait begins, so a reload still waiting when a replay ends is seen; a lost log's is counted only
        once it lands, as what it reloaded (:meth:`_count_recovered`). One count a reload: a why
        joining a wait already counted under the same why (a second lost file, a second reset) is the same reload; one
        of another kind (a lost file while a reset waits) counts too. Before the wait is recorded
        (:attr:`_TableState.full_after`).

        :param table: the table
        :ptype table: str
        :param why: what it waits for (:attr:`FullWait.why`)
        :ptype why: ReloadWhy
        :return: nothing
        :rtype: None
        """
        counted = FullWait(why=why, token=None, inclusive=False).counted
        waiting = self._states[table].full_after
        for label in sorted(counted if waiting is None else counted - waiting.counted):
            WHOLE_RELOADS.count(label, table=table)

    def _set_full_after(self, table: str, after: FullWait | None) -> None:
        """record the full ``table`` waits for (None: it waits no more), and say in the status which states it reaches.

        :param table: the table
        :ptype table: str
        :param after: the full it waits for, or None
        :ptype after: FullWait | None
        :return: nothing
        :rtype: None
        """
        self._put(table, replace(self._states[table], full_after=after))
        self._say_full_reach(table, after)

    def _say_full_reach(self, table: str, after: FullWait | None) -> None:
        """say in the status which states the full ``table`` waits for reaches (None: it waits for none).

        :param table: the table
        :ptype table: str
        :param after: the full it waits for, or None
        :ptype after: FullWait | None
        :return: nothing
        :rtype: None
        """
        reach = self._status.full_reach
        if after is None:
            self._status.full_reach = without_entry(reach, table)
            return
        self._status.full_reach = (
            without_entry(reach, table)
            if after.scopes is None or after.judge is not None
            else with_entry(reach, table, tuple(sorted(after.scopes)))
        )

    def _look_for_full(self, table: str, why: str) -> None:
        """say in the status that ``table`` waits for a full, and look for one (:meth:`_reload_when_published`).

        :param table: the table
        :ptype table: str
        :param why: what it waits for, for the status
        :ptype why: str
        :return: nothing
        :rtype: None
        """
        self._say_waiting_for_full(table, f"{why}: looking for the writer's full of the table")
        task = self._reloads.get(table)
        if task is None or task.done():
            self._reloads = with_entry(
                self._reloads,
                table,
                asyncio.get_running_loop().create_task(
                    self._reload_when_published(table), name=f"copy follower reload of {table}"
                ),
            )

    def _recovers_from_volume(self, table: str, reason: str, token: str | None) -> bool:
        """whether ``table``, whose log the registry cannot walk (``reason``), waits for a full rather than counting
        behind: a table that opts in to delta files and starts from the volume does (:meth:`_wait_for_recovery`), once
        a generation names the log it reads now; one already waiting goes on waiting, unless its wait needs a full of
        an incarnation the log is no longer under (:meth:`~threetears.core.collections.copy_full_wait.FullWait.ended_by_lost_log`):
        the lost log's wait replaces it.

        :param table: the table
        :ptype table: str
        :param reason: the registry's behind reason, one of :data:`_LOG_LOST`
        :ptype reason: str
        :param token: the table's generation as read now, None when its store holds none
        :ptype token: str | None
        :return: whether it waits for a full
        :rtype: bool
        """
        if self._fulls is None or table not in self._fulls.tables:
            return False
        waiting = self._states[table].full_after
        if waiting is not None and not waiting.ended_by_lost_log(token):
            if reason == "restored" and token is not None:
                # a wait standing (a lost log's, before the restore was labelled) may end at a full before the restored
                # record, whose version, adopted, walks into the record again: its bar is raised to the record's
                # (never lowered: merged_wait), and the writer is asked again, once
                merged = merged_wait(waiting, self._recovery_wait(table, reason, token), keep=True)
                if merged != waiting:
                    self._set_full_after(table, merged)
            return True
        if token is None:
            return False  # no generation names the log read now: nothing to wait for yet; behind, as before
        self._wait_for_recovery(table, reason, token)
        return True

    async def _caught_up_from_list(self, table: str, token: str, reason: str) -> tuple[bool, str | None]:
        """catch an aged-out table up from the durable list of its records
        (``CollectionRegistry.catch_up_from_list``): the records the copy missed applied from their files, in the list's
        order, then the log from the list's end. Only for a table that opts in to delta files, with the volume mounted
        and a change reader, that waits for no full already.

        WHY (owner's ruling 2026-12-04, "the copy catches up from the saved files"): an aged-out table waited for the
        writer's recovered full and was reloaded whole off the volume (a counted whole read a replay fails on). The
        list holds every record for as long as the files, so the copy reads only what changed. Each epoch applied from
        a file is kept with the table (:attr:`_TableState.listed`) so the merge reads that file for it rather than the
        log, which no longer holds its record.

        :param table: the table
        :ptype table: str
        :param token: the table's generation as read now
        :ptype token: str
        :param reason: the registry's behind reason (``aged_out``)
        :ptype reason: str
        :return: (whether the list answered: False leaves the table to recover as before, its reason as given; the
            reason the table is behind after it, None when caught up)
        :rtype: tuple[bool, str | None]
        :raises GenerationUnavailableError: when the log cannot be read (the pass fails and is tried again)
        """
        root = delta_files_root()
        if (
            root is None
            or self._changes is None
            or not self._tables[table].delta_files
            or self._states[table].full_after is not None
        ):
            return False, reason
        answer: ListCatchUp = await self._registry.catch_up_from_list(
            table, token, root=root, workers=self._workers, changes=self._changes
        )
        if answer.files:
            state = self._states[table]
            # each epoch's range of row stamps beside its file, as its list entry says it (2026-12-05: the as-it-is
            # check's range rule reads it; the log no longer holds the record that says it)
            said = {epoch: (low, high) for epoch, low, high in answer.ranges}
            more = {epoch: (file, keys_only, *said.get(epoch, (None, None))) for epoch, file, keys_only in answer.files}
            self._put(table, replace(state, listed=frozen({**state.listed, **more})))
        # the keys and clears the list's files told, applied before the table is judged
        await self._drained()
        if answer.recover:
            return False, reason
        return True, answer.reason

    def _let_listed_go(self, table: str) -> None:
        """forget the epochs a catch-up from the list applied from their files (:attr:`_TableState.listed`) once the
        table is current and nothing of it is staged: every key heard at them is applied, so no merge asks for them
        again. Its memory is bounded by one catch-up's records.

        :param table: the table
        :ptype table: str
        :return: nothing
        :rtype: None
        """
        state = self._states[table]
        if (
            state.listed
            and state.current
            and table not in self._staged
            and table not in self._staged_heard
            and table not in self._keeping
        ):
            self._put(table, replace(state, listed=frozen()))

    def _waits_out_whole_notes(self, table: str, token: str | None) -> bool:
        """whether ``table``, behind with change notes that name a whole-table write (``notes_whole``), waits for a
        full rather than counting behind: a table that starts from the volume does (:meth:`_wait_for_whole_notes`),
        once a generation was read; one already waiting goes on waiting. Any other stays behind, as before.

        :param table: the table
        :ptype table: str
        :param token: the table's generation as read this pass, None when its store holds none
        :ptype token: str | None
        :return: whether it waits for a full
        :rtype: bool
        """
        if self._fulls is None or table not in self._fulls.tables:
            return False
        if self._states[table].full_after is not None:
            return True
        if token is None:
            return False
        self._wait_for_whole_notes(table, token)
        return True

    def _wait_for_whole_notes(self, table: str, token: str) -> None:
        """the copy is behind on an opted-in table, and the change notes since it was last current name a whole-table
        write whose reach they cannot say (``notes_whole``): every commit up to ``token``, the generation
        it read this pass, may have changed what is unknown. Never read from L3: the copy waits for a full holding the
        table at or past ``token`` (``inclusive``), asks the writer to fold every state of it to there
        (:meth:`_ask_for_states`), and reloads the table alone from it (:meth:`_reload_from_volume`): only the parts it
        does not already hold as they are (:meth:`_recovered_parts_moved`), its mark the full's, from which the next
        catch-up walks the log and ends the behind. What it heard and had not applied is held, and put back over the
        full, less what the full already holds. The copy keeps serving the table as it held it, and keeps following
        every other table.

        Why: the copy's mark does not move while behind, so every pass got the same answer and only a restart or a
        reload ever ended it. Why ``token`` and not the copy's mark (as a lost log's wait): a full past the mark but
        before the whole note would be taken, its version adopted, and the walk would meet the same hole again.

        Why no incarnation (:attr:`FullWait.incarnation`): with one, a change heard of a newer incarnation while it
        waits would be judged held by a full of this one and dropped; a lost log replaces this wait instead
        (:meth:`~threetears.core.collections.copy_full_wait.FullWait.ended_by_lost_log`).

        :param table: the table
        :ptype table: str
        :param token: the table's generation as read this pass
        :ptype token: str
        :return: nothing
        :rtype: None
        """
        after = FullWait(why="notes_whole", token=token, inclusive=True)
        log.warning(
            "a followed table that opts in to delta files is behind, and its change notes name a whole-table write: it "
            "is reloaded from the writer's full at or past the generation read, never from L3; the copy serves it as "
            "it held it meanwhile",
            extra={"extra_data": {"table": table, "full_after": token}},
        )
        # counted once its reload lands, as what it reloaded (_count_recovered); a stage is put back as the keys it
        # held, which are held with the rest of what was heard
        self._forget_tables_now([table])
        self._put(table, replace(self._states[table], whole=None, full_after=after))
        self._say_full_reach(table, after)
        self._look_for_full(table, after.why)

    async def _reload_when_published(self, table: str) -> None:
        """look for a full holding ``table`` at or past its reset every ``poll_seconds`` until one is published, then
        hand it to the owner to reload the table from it; the status says why each look found none. Nothing reads L3
        meanwhile. The look reads the volume alone; every judgment is the owner's (:meth:`_reload_from_volume`).

        :param table: the table
        :ptype table: str
        :return: nothing
        :rtype: None
        """
        fulls = self._fulls
        if fulls is None:
            return  # only a follower starting from the volume waits for a full
        #: failed looks in a row: each waits longer before the next (doubling from the first of ``retry_waits`` to the
        #: longest); a look that finds no full yet keeps the volume's own pace
        failed = 0

        async def looked() -> bool:
            nonlocal failed
            if self._status.phase is FollowerPhase.STOPPED:
                return True
            try:
                # a wait past the held cap first names the states its forgotten keys touch, in the worker
                await self._judge_held_states(table)
                # pinned in the copy's beat until the reload is done: the writer sweeps no part of it meanwhile
                manifest = await self._taken_full(fulls.root)
                try:
                    # the reload replaces the copy's table whole from the writer's full on the volume, never from L3:
                    # its apply (DuckDBBackend.apply_staged, two calls down) is declared there under the kind its
                    # stage carries
                    done = await whole_read(
                        self._reload_from_volume(table, fulls, manifest),
                        kind="recovery",
                        reason="a table waiting for the writer's full (a reset, a schema change, a lost epoch log or delta file) is reloaded whole from the full on the volume, never from L3",
                        ruling="Pace 2026-11-26: recovery reloads stay, but are never silent (each counted, collection_whole_reloads_total{why}, said at WARNING; a replay fails on any)",
                        proof="packages/core/tests/unit/collections/test_copy_follower_reset_from_volume.py::test_a_reload_from_the_volume_is_reached_only_while_a_table_waits_for_its_full",
                        speed="packages/core/tests/unit/collections/test_copy_follower_reset_from_volume.py::test_a_reload_from_the_volume_keeps_its_budget",
                    )
                finally:
                    await self._let_full_go(manifest)
                if not done:
                    await self._ask_for_states(table)
                    await self._ask_for_recovery(table)
                failed = 0
                return done
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one failed look leaves the copy as it was; the next looks again
                contain(exc, log=log, what="a copy follower could not reload a waiting table from the volume's full")
                failed += 1
                first, longest = self._retry_waits
                pause = min(longest, max(first, fulls.poll_seconds) * 2 ** (failed - 1))
                short = f"the reload failed ({type(exc).__name__}: {exc}); looking again in {pause:g} s"
            async with self._lock:
                await self._drained()
                if self._states[table].full_after is None:
                    return True
                self._say_short_of_full(table, short)
            # Why (2026-12-03): a reload that failed (a volume error, a part missing, a failed swap) was
            # tried again every poll_seconds (1 s) with no backoff, each try staging the table or its states from the
            # volume again
            await asyncio.sleep(pause)
            return False

        # the platform's never-give-up loop (threetears.observe), at the volume's own pace: a look every poll_seconds
        await retry_until_done(looked, first_delay=fulls.poll_seconds, max_delay=fulls.poll_seconds)

    async def _taken_full(self, root: Path) -> FullManifest | None:
        """the current full, pinned in this copy's beat (``CopyBeats.pin_full``) so the writer's fold deletes no file it
        names until :meth:`_let_full_go`; with no beat, read as before 0.96.4.

        **Why the read after the pin.** The fold reads the copies' pins once a round, before the round publishes
        (``DeltaFolds._pinned_fulls``), so a round whose read came before this pin landed does not know it. Such a round
        publishes one manifest and keeps that one and the one before it: so a manifest still current once the pin has
        landed is kept by it, and every later round reads the pin. A manifest no longer current then may already be
        swept: its pin is dropped and the new current one taken the same way. Each turn costs one L2 put; a second turn
        happens only when the writer published between this copy's read and its put (milliseconds, against a manifest
        every ~5 s during a back fill, cobalt prod 2026-12-02).

        A pin that cannot be put is contained and the full read unpinned, as before 0.96.4: a part swept meanwhile
        fails the look, which looks again (the start's ``FullAbsent``, the reload's next look).

        :param root: the delta files' root
        :ptype root: Path
        :return: the manifest taken (pinned when the copy beats), or None when none is published
        :rtype: FullManifest | None
        """
        manifest = await acurrent_full_manifest(root)
        beats = self._beats
        while manifest is not None and beats is not None:
            try:
                await beats.pin_full(manifest.name)
            except asyncio.CancelledError:
                await self._let_full_go(manifest)
                raise
            except Exception as exc:  # noqa: BLE001 - a pin not put leaves the read as it was before 0.96.4
                contain(exc, log=log, what="a copy could not pin the full it reads; it reads it unpinned")
                return manifest
            try:
                now = await acurrent_full_manifest(root)
            except BaseException:
                await self._let_full_go(manifest)
                raise
            if now is None or now.name == manifest.name:
                return manifest
            await self._let_full_go(manifest)
            manifest = now
        return manifest

    async def _let_full_go(self, manifest: FullManifest | None) -> None:
        """drop this copy's pin of ``manifest`` (:meth:`_taken_full`): the writer's next round may sweep what only it
        named. A put that fails is contained: the pin is dropped from the beat's state, so the next beat says so.

        :param manifest: the manifest taken; None for none
        :ptype manifest: FullManifest | None
        :return: nothing
        :rtype: None
        """
        if manifest is None or self._beats is None:
            return
        try:
            await self._beats.unpin_full(manifest.name)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the next interval's beat says the pin is gone
            contain(exc, log=log, what="a copy could not say it is done with a full; its next beat says so")

    async def _reload_from_volume(self, table: str, fulls: VolumeFulls, manifest: FullManifest | None) -> bool:
        """reload ``table`` alone from ``manifest``: its parts staged beside the copy and applied in place of the table
        the reset replaced, its mark taken as the full's oldest version (the next pass walks the log from there,
        applying each later epoch from its file), and what was heard of it while it waited judged against the full:
        only the changes the full does not hold are kept, to be applied over it.

        **A reload of some states goes in groups**, not in one change: each group's parts hold at most
        :data:`START_SEGMENT_ROWS` rows (a state larger alone is a group of its own), each state whole in one group.
        Between groups the wait stands, narrowed to the states left, so a state not yet reloaded is served as the copy
        held it (stale, never missing). Why (2026-12-05): 51 states, 5.7 M rows, as one change killed the 5 GiB apply
        worker. The next group goes on only under the wait the last group's swap put: a message that swap's drain took
        may replace it (a reset), and the groups left were staged from a full judged against the old wait. A replaced
        wait is left for the next look to judge with its own full.

        **Staged outside the pass lock; only the swap holds it** (decision 52 of ``docs/design-pod-delta-files.md``). The
        parts are read off the volume and staged (:func:`_reload_stage`), and a backend that prepares a change
        (:class:`PreparesStaged`) rewrites the table's parts, with no lock held: every other table's pass keeps
        applying and publishing meanwhile. Why: the reload held the lock through its stage and apply, so every table's
        ready change queued behind it (a local burst replay, 2026-11-24: writer commit to copy publish a median 0.5 s
        with no reload between, a median 9.4 s and up to 45 s with one; big reloads held it a median 12.6 s, up to
        25 s). The table is safe to stage beside the passes: while it waits for its full
        (:attr:`_TableState.full_after`) no pass takes anything of it (:meth:`_take`), so what is heard of it meanwhile
        stays held (by file name, decision 58), and no pass's sweep drops the reload's stage (:meth:`_stage`). The lock
        is taken again only to judge and swap. Once the wait ends, the changes held by file name that the full holds are
        let go unread, and the rest are read back as keys from their files a pass's bound at a time
        (:meth:`_files_landed`, :meth:`_take_held_files`).

        Every message that arrived while the full staged is judged before the swap: a second reset raises the bar,
        so this full is no longer the one awaited and its stages are dropped, never applied (decision 37: a stale
        result is discarded). One arriving during the swap is judged right after, and a reset then sends the table
        waiting again.

        :param table: the table
        :ptype table: str
        :param fulls: the volume's fulls
        :ptype fulls: VolumeFulls
        :param manifest: the manifest found
        :ptype manifest: FullManifest | None
        :return: whether the table no longer waits for a full (False: look again)
        :rtype: bool
        """
        async with self._lock:
            await self._drained()
            after = self._states[table].full_after
            if after is None:
                return True
            if after.judge is not None:
                return False  # its states are named first (_judge_held_states)
            # the states a covered or lost file's commit wrote, named complete, or those a wait past the held cap
            # forgot: only their parts are loaded (decision 54 (c)), and only they are judged; None: the table whole
            states = _reload_states(self._tables[table], after.scopes)
            if states is not None and not states:
                # its states are known, and none: nothing to reload, nothing read off the volume; what it held by file
                # name (decision 58) stays held, its files read a pass at a time (_take_held_files)
                self._reloaded_nothing(table)
                return True
            short = after.short_of(table, manifest, states)
            if short is not None:
                self._say_short_of_full(table, short)
                return False
            # a lost log's recovered full: only the parts the copy does not already hold as they are are loaded;
            # None: every part
            # a full past a whole-table note likewise
            entry = manifest.tables[table] if after.reloads_moved_parts and manifest is not None else None
            moved = self._recovered_parts_moved(table, entry) if entry is not None and states is None else None
            if moved is not None:
                states = moved
            await self._forget_tables([])  # the stage the reset forgot, among any others
        if entry is not None and moved is not None and not moved:
            # every part of the recovered full is one the copy holds as it is: nothing is read off the volume
            assert manifest is not None  # noqa: S101 -- entry is the manifest's
            async with self._lock:
                _, done = await self._swap_in_full(
                    table,
                    StagedFull(manifest=manifest.name, versions={}, marks={}, changes=[], rows=0),
                    after,
                    entry=entry,
                    states=moved,
                )
            self._poked.set()
            return done
        one = VolumeFulls(fulls.root, [fulls.tables[table]], poll_seconds=fulls.poll_seconds)
        # a reload of some states is staged and applied a group at a time, each group's parts holding at most
        # START_SEGMENT_ROWS rows by the manifest (a state larger alone is a group of its own), each state whole in one
        # group: a state not yet reloaded keeps what the copy holds, stale but never missing, and the wait, narrowed to
        # the states left after each group, stands until the last lands (_swap_in_states). A group that fails leaves the
        # wait as it stands, so the next look reloads only the states left. Why (2026-12-05, run 3 of a reports pod back
        # filling lsf_projections from a real warehouse): past its held cap a copy reloaded 51 states, 5,706,290 rows, as
        # one change; its apply worker passed 5.0 GiB of private memory and died twice (ApplyWorkerDied), and the pod ran
        # out of memory. The same reload had peaked at 1.8 GB private at 0.85 M rows and 3.35 GB at 1.5 M (1.5-1.8 KB a
        # row of the change), so a group of START_SEGMENT_ROWS holds some 0.4-0.5 GB. A state over the bound is still
        # one change of its own size: cutting it by run is not done here (a state applied in pieces would be served
        # partly reloaded)
        groups: tuple[frozenset[str] | None, ...] = (states,)
        if entry is None and states is not None and manifest is not None and table in manifest.tables:
            groups = state_groups(manifest.tables[table], states, START_SEGMENT_ROWS)
        done = False
        if entry is None and states is None and self._lands_by_pass():
            # the whole table's full: staged, then landed state by state by the passes (_stand_landing)
            return await self._reload_to_land(table, one, manifest, after)
        if entry is None and states is not None and self._lands_states_by_pass(table):
            # some states' parts: staged a group at a time, each state landed by the passes (_stand_states)
            return await self._reload_states_to_land(table, one, manifest, after, groups)
        if entry is not None and states is None and self._lands_by_pass():
            # a lost log's recovered full, every part moved: landed as a whole table's full, its mark the full's
            return await self._reload_to_land(table, one, manifest, after, recovered=entry)
        if entry is not None and states is not None and self._lands_states_by_pass(table):
            # a lost log's recovered full, the parts it moved alone: each state landed by the passes, the table's mark
            # and every state's version the full's once the last lands (_stand_landing's recovered)
            return await self._reload_states_to_land(table, one, manifest, after, (states,), recovered=entry)
        for states in groups:
            # outside the lock: the parts read off the volume and staged, and the backend's heavy work done
            try:
                try:
                    # a table staged whole is staged as the recovery it is: its apply empties the table under
                    # that declaration (DuckDBBackend.apply_staged), the one this reload's call is declared under
                    # (looked)
                    found = await one.stage(
                        self._backend,
                        manifest=manifest,
                        stage_name=_reload_stage,
                        states=states,
                        reads=self._copy,
                        whole_kind="recovery",
                    )
                except StatesNotSplitError as exc:
                    # NOSILENT: a full whose parts are not split by state is loaded whole, as before, said in the
                    # log
                    log.warning(
                        "a copy's table waiting for a covered or lost delta file is reloaded whole: its full is not "
                        "split by state",
                        extra={"extra_data": {"table": table, "states": len(states or ()), "why": str(exc)}},
                    )
                    async with self._lock:
                        await self._drained()
                        waiting = self._states[table].full_after
                        if waiting is not after:
                            return waiting is None
                        after = replace(after, scopes=None)
                        self._set_full_after(table, after)
                    states = moved = None
                    found = await one.stage(
                        self._backend, manifest=manifest, stage_name=_reload_stage, whole_kind="recovery"
                    )
            except FileNotFoundError as exc:
                # NOSILENT: a newer full swept a part this one names; said in the status, looked for again
                async with self._lock:
                    self._say_short_of_full(
                        table, f"a part of the current full is not on the volume ({exc.filename}); looking again"
                    )
                return False
            if isinstance(found, FullAbsent):
                async with self._lock:
                    self._say_short_of_full(table, found.reason)
                return False
            swapped = False
            standing: FullWait | None = None  # the wait the next group is judged against; None: no next group
            try:
                if isinstance(self._backend, PreparesStaged):
                    await self._backend.prepare_staged(found.changes)
                async with self._lock:
                    if entry is not None:
                        # a lost log's recovery: the table's mark and every state's version are the full's, as a
                        # whole reload's, whether every part was loaded or only those the copy did not hold
                        swapped, done = await self._swap_in_full(table, found, after, entry=entry, states=moved)
                        if swapped:
                            self._count_recovered(table, entry, moved, after)
                    elif states is None:
                        swapped, done = await self._swap_in_full(table, found, after)
                    else:
                        swapped, done, put = await self._swap_in_states(table, found, after, states)
                        # the next group goes on only under the wait this swap put: a message its drain took may have
                        # replaced it (a reset, a keeping wait past the full), and the groups left are staged from a
                        # full judged against the old one. That wait is left for the next look to judge with its own
                        # full (the poke below)
                        standing = put if self._states[table].full_after is put else None
            finally:
                if not swapped:
                    # a stale full (reset again meanwhile), or a failed prepare or swap: its stages are never
                    # applied, the keys a reload of some states staged as well as its rows
                    await asyncio.to_thread(
                        self._backend.drop_stage,
                        *(stage for change in found.changes for stage in (change.rows, change.keys) if stage),
                    )
            if swapped:
                self._reloaded_let_go(table, states)
            if not swapped or standing is None:
                break
            # the next group is judged against the wait the last put, narrowed to the states left
            after = standing
        self._poked.set()
        return done

    async def _judge_held_states(self, table: str) -> None:
        """name, in the copy's worker process, the states the keys a wait past the held cap forgot touch
        (:attr:`FullWait.judge`), and add them to the states it reloads: until then it holds every state. A wait
        ended or replaced meanwhile is left as it is (a stale result is discarded, decision 37).

        Why the worker: the forgotten keys number past :data:`HELD_WHILE_WAITING_CAP` (539,090 in cobalt prod,
        2026-12-01); naming the states of 1,000,000 keys held the loop 41-91 ms (:meth:`_heard_scopes`'s measure).

        :param table: the table
        :ptype table: str
        :return: nothing
        :rtype: None
        """
        after = self._states[table].full_after
        if after is None or after.judge is None:
            return
        followed = self._tables[table]
        assert followed.scope is not None and followed.scope_in_key is not None  # noqa: S101 -- _named_states's
        blob = await asyncio.to_thread(_column_ipc, after.judge, followed.key[followed.scope_in_key])
        scopes = await self._workers.run(heard_scopes_job, followed.scope[1], blob)
        async with self._lock:
            await self._drained()
            if self._states[table].full_after is not after:
                return
            named = replace(after, scopes=(after.scopes or frozenset()) | frozenset(scopes), judge=None)
            self._set_full_after(table, named)
            log.warning(
                "a copy's table past its held cap waits for the full of only the states the changes it forgot touched",
                extra={"extra_data": {"table": table, "states": len(named.scopes or ()), "full_after": after.token}},
            )

    async def _ask_for_states(self, table: str) -> None:
        """ask the writer to fold now the states a wait past the held cap reloads, and mark their parts current
        (:meth:`~threetears.core.collections.delta_recreate.DeltaRecreateRequester.full_of_states`): the fold would
        otherwise fold a state only once its changes reach half its part, so the full the wait needs may never come
        (:meth:`_held_past_cap`). Asked at every look until the full is reloaded; a writer older than 0.96.1 answers as
        for a full it holds, and the copy asks again. Never L3.

        A wait past a whole-table note (``notes_whole``, :meth:`_wait_for_whole_notes`) asks the same for every state,
        at the generation it waits for: the fold marks a part current only once it is asked or quiet, so the full at or
        past that generation may otherwise never come.

        :param table: the table
        :ptype table: str
        :return: nothing
        :rtype: None
        """
        asks = self._recreate
        after = self._states[table].full_after
        if not isinstance(asks, _StatesRecreate) or after is None or not after.asks_states:
            return
        if after.judge is not None or after.token is None:
            return  # its states are named first (_judge_held_states)
        # a wait whose states are not known (a table whose key names no state) waits for every state's part: the
        # writer is asked to fold every state of it now. Why (0.96.2, cobalt prod 2026-12-01 09:23): such a wait asked
        # for nothing, the writer's loads had nothing new to write, its fold never published the table, and the copy
        # waited with every scope held: every report answered empty for over ten minutes
        reach = _reload_states(self._tables[table], after.scopes)
        if reach is not None and not reach:
            return  # its states are known, and none: no full is waited for (_reloaded_nothing), nothing asked
        states = frozenset({EVERY_STATE}) if reach is None else reach
        answer = await asks.full_of_states(table, states, after.token)
        _FULL_ASKS.labels(table=table, outcome=recreate_answer(answer).outcome.value).inc()
        # read and replaced after the ask, with no await between: the writer's last answer, logged only when it changes
        if answer != self._states_asked.get(table):
            self._states_asked = with_entry(self._states_asked, table, answer)
            log.warning(
                "a copy waiting for the full of some states of a table (held past its cap, or past a whole-table note "
                "in its change notes) asked the writer to fold them",
                extra={
                    "extra_data": {
                        "table": table,
                        "why": after.why,
                        "states": len(states),
                        "at": after.token,
                        "answer": answer,
                    }
                },
            )

    async def _ask_for_recovery(self, table: str) -> None:
        """ask the writer, once a wait, to recover now a table whose epoch log the copy cannot walk from its mark
        (:meth:`_wait_for_recovery`), through the ask for its full
        (:meth:`~threetears.core.collections.delta_recreate.DeltaRecreateRequester.full`): the writer's fold judges its
        full against the log at once (``DeltaFolds.full_owed``) and recovers a table whose floor the log aged past. An
        answer the copy can wait out (``no_writer``, ``failed``) is asked again at the next look. Never L3.

        Why (dev 2026-12-02): a copy started from the volume while the writer's full of a quiet table had a floor the
        log's retention passed was judged ``aged_out``, and waited for the writer's next quiet pass (a quarter of the
        log's retention) to recover it: calls opened ~19 min after the pod started.

        :param table: the table
        :ptype table: str
        :return: nothing
        :rtype: None
        """
        asks = self._recreate
        after = self._states[table].full_after
        if not isinstance(asks, _FullRecreate) or after is None or not after.asks_recovery:
            return
        if self._recovery_asked.get(table) == after:
            return
        answer = await self._ask_full(asks, table)
        if recreate_answer(answer).outcome in (RecreateOutcome.NO_WRITER, RecreateOutcome.FAILED):
            return
        self._recovery_asked = with_entry(self._recovery_asked, table, after)
        log.warning(
            "a copy that cannot walk a table's epoch log from its mark asked the writer to recover it now",
            extra={"extra_data": {"table": table, "full_after": after.token, "answer": answer}},
        )

    def _reloaded_let_go(self, table: str, states: frozenset[str] | None) -> None:
        """once a reload took ``table``'s full (or these states of it): nothing of what it loaded is left to back fill,
        or waiting for the writer to cut a part (decision 57).

        :param table: the table
        :ptype table: str
        :param states: the states reloaded; None for the whole table
        :ptype states: frozenset[str] | None
        :return: nothing
        :rtype: None
        """
        if table in self._backfill:
            # the reload loaded the table (or these states) whole from a newer full: nothing of it is left to back fill
            plan = self._backfill[table]
            rest = (
                plan.slice(0, 0)
                if states is None
                else plan.filter(
                    pc.invert(pc.is_in(plan.column("scope"), value_set=pa.array(sorted(states), pa.string())))
                )
            )
            others = [(name, held) for name, held in self._backfill.items() if name != table]
            self._backfill = frozen([*others, (table, rest)] if rest.num_rows else others)
        self._set_range_waits(
            frozen(
                (key, lost)
                for key, lost in self._range_waits.items()
                if key[0] != table or (states is not None and key[1] not in states)
            )
        )

    def _lands_by_pass(self) -> bool:
        """whether a whole table's reload lands through the passes (:meth:`_stand_landing`): on a backend that reads a
        staged full by key in this process (the in-process copy), or one whose reload worker stages it for the merge's
        worker to read by key and publishes it a state at a time with a pass's change (the copy's worker backend,
        :class:`_PreparesLanding`).

        :return: whether it does
        :rtype: bool
        """
        backend = self._backend
        if _reads_staged_parts(backend):
            return _prepares_landing(backend)
        return _reads_staged_rows(backend)

    def _lands_states_by_pass(self, table: str) -> bool:
        """whether a reload of some states of ``table`` lands through the passes (:meth:`_stand_states`): on a backend
        that reads a staged state's rows by key in this process (the in-process copy), or one whose reload worker
        stages them for the merge's worker to read by key and publishes them a state at a time
        (:class:`_PreparesLanding`) for a table whose key leads with its state column (every key and cleared prefix of
        it names its state) and that it splits by that column. Any other applies the states alone as before
        (:meth:`_swap_in_states`): never published whole, and with no keyed read of the staged parts no later change
        could fold onto them.

        :param table: the table
        :ptype table: str
        :return: whether it does
        :rtype: bool
        """
        backend = self._backend
        if not _reads_staged_parts(backend):
            return _reads_staged_rows(backend)
        followed = self._tables[table]
        return (
            _prepares_landing(backend)
            and followed.scope is not None
            and tuple(followed.key[:1]) == (followed.scope[0],)
            and backend.lands_by_state(table, followed.scope[0])
        )

    async def _reload_states_to_land(
        self,
        table: str,
        one: VolumeFulls,
        manifest: FullManifest | None,
        after: FullWait,
        groups: Sequence[frozenset[str] | None],
        *,
        recovered: FullTable | None = None,
    ) -> bool:
        """stage ``table``'s parts of some states a group at a time outside the pass lock (:meth:`_stage_states`, a
        stage a state), and take each group as a landing under it (:meth:`_stand_states`; a lost log's recovered full,
        :meth:`_stand_some`): nothing is applied here.
        Between groups the wait stands narrowed to the states left, so a group that fails leaves it so and the next look
        stages only the states left; the next group goes on only under the wait the last stand put. A full not split by
        state sends the table waiting for its whole full, which lands as a whole table's does (:meth:`_reload_to_land`).

        :param table: the table
        :ptype table: str
        :param one: the volume's fulls, of this table alone
        :ptype one: VolumeFulls
        :param manifest: the manifest found
        :ptype manifest: FullManifest | None
        :param after: the wait the full is judged against
        :ptype after: FullWait
        :param groups: the states, a group each (:func:`state_groups`)
        :ptype groups: Sequence[frozenset[str] | None]
        :param recovered: a lost log's recovered full's entry of the table, whose moved parts these are (one group);
            None for a reload of some states
        :ptype recovered: FullTable | None
        :return: whether the table no longer waits for a full (False: look again)
        :rtype: bool
        """
        backend = self._backend
        if _reads_staged_parts(backend) and _prepares_landing(backend):
            every = frozenset(chain.from_iterable(group for group in groups if group is not None))
            return await self._reload_states_to_land_in_worker(
                table, one, manifest, after, backend, every, recovered=recovered
            )
        done = False
        for states in groups:
            assert states is not None  # noqa: S101 -- a reload of some states names them (_reload_from_volume)
            try:
                found, staged = await self._stage_states(table, one, manifest, states)
            except StatesNotSplitError as exc:
                # NOSILENT: a full whose parts are not split by state is loaded whole, said in the log
                log.warning(
                    "a copy's table waiting for a covered or lost delta file is reloaded whole: its full is not "
                    "split by state",
                    extra={"extra_data": {"table": table, "states": len(states), "why": str(exc)}},
                )
                async with self._lock:
                    await self._drained()
                    waiting = self._states[table].full_after
                    if waiting is not after:
                        return waiting is None
                    after = replace(after, scopes=None)
                    self._set_full_after(table, after)
                return await self._reload_to_land(table, one, manifest, after, recovered=recovered)
            except FileNotFoundError as exc:
                # NOSILENT: a newer full swept a part this one names; said in the status, looked for again
                async with self._lock:
                    self._say_short_of_full(
                        table, f"a part of the current full is not on the volume ({exc.filename}); looking again"
                    )
                return False
            if isinstance(found, FullAbsent):
                async with self._lock:
                    self._say_short_of_full(table, found.reason)
                return False
            swapped = False
            standing: FullWait | None = None
            try:
                if isinstance(self._backend, PreparesStaged):
                    await self._backend.prepare_staged(found.changes)
                async with self._lock:
                    swapped, done, put = await self._stand_some(table, found, after, states, staged, recovered)
                    # the next group goes on only under the wait this stand put (a message its drain took may have
                    # replaced it): that wait is left for the next look to judge with its own full
                    standing = put if self._states[table].full_after is put else None
            finally:
                if not swapped:
                    # a stale full, or a failed prepare or stand: its stages are never applied
                    await asyncio.to_thread(self._backend.drop_stage, *_change_stages(found.changes))
            if swapped:
                self._reloaded_let_go(table, states)
            if not swapped or standing is None:
                break
            after = standing
        self._poked.set()
        return done

    async def _reload_states_to_land_in_worker(
        self,
        table: str,
        one: VolumeFulls,
        manifest: FullManifest | None,
        after: FullWait,
        backend: _PreparesLanding,
        states: frozenset[str],
        *,
        recovered: FullTable | None = None,
    ) -> bool:
        """:meth:`_reload_states_to_land` on the copy's worker backend: the full's parts of ``states`` alone staged
        (each read once, by file), and given to the reload worker held, cut a part a state
        (:meth:`_PreparesLanding.prepare_landing`'s ``states_only``); each state then names a stage of its own
        (:func:`_states_stage_name`), a change that publishes that state's staged parts alone, in the version of the
        pass that finds it quiet. The merge's worker reads the staged parts of the states not yet landed by key
        (:meth:`_stage_merged`). The copy's keys of the states, staged beside the parts, are let go: a state's parts
        published replace the version's parts of it whole.

        Every state in one reload, never in groups: the merge reads a landing's staged parts off one reload, and the
        reload worker links the parts it cuts into the version, never one apply of their rows (the groups bound the
        apply worker's memory: 2026-12-05, 51 states as one apply passed 5.0 GiB). So the wait ends at its stand.

        :param table: the table
        :ptype table: str
        :param one: the volume's fulls, of this table alone
        :ptype one: VolumeFulls
        :param manifest: the manifest found
        :ptype manifest: FullManifest | None
        :param after: the wait the full is judged against
        :ptype after: FullWait
        :param backend: the backend
        :ptype backend: _PreparesLanding
        :param states: the states
        :ptype states: frozenset[str]
        :param recovered: a lost log's recovered full's entry of the table, whose moved parts these are; None for a
            reload of some states
        :ptype recovered: FullTable | None
        :return: whether the table no longer waits for a full (False: look again)
        :rtype: bool
        """
        followed = self._tables[table]
        assert followed.scope is not None  # noqa: S101 -- _lands_states_by_pass's
        column, prefix = followed.scope
        self._states_staged += 1
        try:
            found = await one.stage(
                self._backend,
                manifest=manifest,
                stage_name=_states_stage_name(self._states_staged),
                states=states,
                reads=self._copy,
                whole_kind="recovery",
                by_prefix=True,
            )
        except StatesNotSplitError as exc:
            # NOSILENT: a full whose parts are not split by state is loaded whole, said in the log
            log.warning(
                "a copy's table waiting for a covered or lost delta file is reloaded whole: its full is not split by "
                "state",
                extra={"extra_data": {"table": table, "states": len(states), "why": str(exc)}},
            )
            async with self._lock:
                await self._drained()
                waiting = self._states[table].full_after
                if waiting is not after:
                    return waiting is None
                after = replace(after, scopes=None)
                self._set_full_after(table, after)
            return await self._reload_to_land(table, one, manifest, after, recovered=recovered)
        except FileNotFoundError as exc:
            # NOSILENT: a newer full swept a part this one names; said in the status, looked for again
            async with self._lock:
                self._say_short_of_full(
                    table, f"a part of the current full is not on the volume ({exc.filename}); looking again"
                )
            return False
        if isinstance(found, FullAbsent):
            async with self._lock:
                self._say_short_of_full(table, found.reason)
            return False
        (change,) = found.changes
        names: dict[str, str] = {}  # function-local, read-only once built: each state's stage and its scope
        for scope in sorted(states):
            self._states_staged += 1
            names[_states_stage_name(self._states_staged)(table)] = scope
        stages = [*_change_stages(found.changes), *names]
        swapped = done = False
        try:
            await backend.prepare_landing(
                change,
                column,
                frozen((stage, scope[len(prefix) :]) for stage, scope in names.items()),
                states_only=True,
            )
            if change.keys is not None:
                # the copy's keys of the states: not the landing's (each state's parts replace the version's whole)
                await asyncio.to_thread(backend.drop_stage, change.keys)
            groups: Mapping[str | None, StagedChange] = frozen(
                (scope, StagedChange(table=table, key=followed.key, rows=stage)) for stage, scope in names.items()
            )
            async with self._lock:
                swapped, done, _ = await self._stand_some(table, found, after, states, groups, recovered)
        finally:
            if not swapped:
                # a stale full, or a failed prepare or stand: its stages are never applied
                await asyncio.to_thread(backend.drop_stage, *stages)
        if swapped:
            self._reloaded_let_go(table, states)
        self._poked.set()
        return done

    async def _reload_to_land(
        self,
        table: str,
        one: VolumeFulls,
        manifest: FullManifest | None,
        after: FullWait,
        *,
        recovered: FullTable | None = None,
    ) -> bool:
        """stage ``table``'s full outside the pass lock, then take it as a landing under it (:meth:`_stand_landing`):
        nothing is applied here. A table whose key names its state and whose copy knows its states
        (:attr:`_state_versions`) is staged a state at a time (:meth:`_stage_by_state`): each state of the full's
        parts, and each the copy holds rows of, in a stage of its own with the copy's keys of it, so each lands alone
        at the cost of its own part. Any other is staged whole, one group.

        :param table: the table
        :ptype table: str
        :param one: the volume's fulls, of this table alone
        :ptype one: VolumeFulls
        :param manifest: the manifest found; None reads the current one
        :ptype manifest: FullManifest | None
        :param after: the wait the full is judged against
        :ptype after: FullWait
        :param recovered: a lost log's recovered full's entry of the table, every part moved: counted as its reload
            once taken (:meth:`_count_recovered`); None for a reset's full
        :ptype recovered: FullTable | None
        :return: whether the table no longer waits for a full (False: look again)
        :rtype: bool
        """
        if manifest is None:
            manifest = await acurrent_full_manifest(one.root)
        followed = self._tables[table]
        entry = manifest.tables.get(table) if manifest is not None else None
        held = self._state_versions.get(table)
        by_state = (
            entry is not None
            and held is not None
            and followed.scope is not None
            and followed.scope_in_key is not None
            and all(part.scope is not None for part in entry.parts)
        )
        groups: Mapping[str | None, StagedChange] = frozen()
        backend = self._backend
        if _reads_staged_parts(backend) and _prepares_landing(backend):
            states = None
            # by state only for a key leading with its state column: every key and cleared prefix of it names its
            # state, so each is read where its state is (_folded_rows_of_keys); any other lands as one whole group
            if by_state and followed.scope is not None and tuple(followed.key[:1]) == (followed.scope[0],):
                assert entry is not None and held is not None  # noqa: S101 -- by_state's
                states = sorted(
                    {part.scope for part in entry.parts if part.scope is not None} | {s for s in held if s is not None}
                )
            return await self._reload_to_land_in_worker(
                table, one, manifest, after, backend, states, recovered=recovered
            )
        try:
            if by_state:
                assert manifest is not None and entry is not None and held is not None  # noqa: S101 -- by_state's
                found, groups = await self._stage_by_state(table, one, manifest, entry, held)
            else:
                found = await one.stage(
                    self._backend, manifest=manifest, stage_name=_reload_stage, whole_kind="recovery"
                )
                if not isinstance(found, FullAbsent):
                    groups = frozen([(None, found.changes[0])])
        except FileNotFoundError as exc:
            # NOSILENT: a newer full swept a part this one names; said in the status, looked for again
            async with self._lock:
                self._say_short_of_full(
                    table, f"a part of the current full is not on the volume ({exc.filename}); looking again"
                )
            return False
        if isinstance(found, FullAbsent):
            async with self._lock:
                self._say_short_of_full(table, found.reason)
            return False
        swapped = done = False
        try:
            if isinstance(self._backend, PreparesStaged):
                await self._backend.prepare_staged(found.changes)
            async with self._lock:
                swapped, done = await self._stand_landing(table, found, after, groups)
        finally:
            if not swapped:
                # a stale full (reset again meanwhile), or a failed prepare or stand: its stages are never applied
                await asyncio.to_thread(
                    self._backend.drop_stage,
                    *(stage for change in found.changes for stage in (change.rows, change.keys) if stage),
                )
        if swapped:
            self._reloaded_let_go(table, None)
            if recovered is not None:
                self._count_recovered(table, recovered, None, after)
        self._poked.set()
        return done

    async def _reload_to_land_in_worker(
        self,
        table: str,
        one: VolumeFulls,
        manifest: FullManifest | None,
        after: FullWait,
        backend: _PreparesLanding,
        states: Sequence[str] | None,
        *,
        recovered: FullTable | None = None,
    ) -> bool:
        """:meth:`_reload_to_land` on the copy's worker backend: the full staged whole (each part read once, by file)
        and given to the reload worker held, cut a part a state (:meth:`_PreparesLanding.prepare_landing`); each state
        of ``states`` then names a stage of its own (:func:`_state_stage_name`), a change that publishes that state's
        staged parts alone, so each lands at the cost of its own part in the pass that finds it quiet. A table the
        backend cannot publish by state (or ``states`` None) is one whole group. The merge's worker reads the staged
        parts of the states not yet landed by key (:meth:`_stage_merged`).

        :param table: the table
        :ptype table: str
        :param one: the volume's fulls, of this table alone
        :ptype one: VolumeFulls
        :param manifest: the manifest found
        :ptype manifest: FullManifest | None
        :param after: the wait the full is judged against
        :ptype after: FullWait
        :param backend: the backend
        :ptype backend: _PreparesLanding
        :param states: the states the reload lands one at a time (the full's parts' and those the copy holds rows
            of); None for the table whole
        :ptype states: Sequence[str] | None
        :param recovered: as :meth:`_reload_to_land`'s
        :ptype recovered: FullTable | None
        :return: whether the table no longer waits for a full (False: look again)
        :rtype: bool
        """
        followed = self._tables[table]
        try:
            found = await one.stage(self._backend, manifest=manifest, stage_name=_reload_stage, whole_kind="recovery")
        except FileNotFoundError as exc:
            # NOSILENT: a newer full swept a part this one names; said in the status, looked for again
            async with self._lock:
                self._say_short_of_full(
                    table, f"a part of the current full is not on the volume ({exc.filename}); looking again"
                )
            return False
        if isinstance(found, FullAbsent):
            async with self._lock:
                self._say_short_of_full(table, found.reason)
            return False
        (change,) = found.changes
        names: Mapping[str, str] = frozen()
        if states is not None and followed.scope is not None:
            prefix = followed.scope[1]
            names = frozen((_state_stage_name(index)(table), scope) for index, scope in enumerate(states))
        stages = [*_change_stages(found.changes), *names]
        swapped = done = False
        try:
            column = followed.scope[0] if followed.scope is not None else ""
            values = frozen((stage, scope[len(prefix) :]) for stage, scope in names.items()) if names else frozen()
            by_state = await backend.prepare_landing(change, column, values)
            groups: Mapping[str | None, StagedChange] = (
                frozen(
                    (scope, StagedChange(table=table, key=followed.key, rows=stage)) for stage, scope in names.items()
                )
                if by_state
                else frozen([(None, change)])
            )
            async with self._lock:
                swapped, done = await self._stand_landing(table, found, after, groups)
        finally:
            if not swapped:
                # a stale full (reset again meanwhile), or a failed prepare or stand: its stages are never applied
                await asyncio.to_thread(backend.drop_stage, *stages)
        if swapped:
            self._reloaded_let_go(table, None)
            if recovered is not None:
                self._count_recovered(table, recovered, None, after)
        self._poked.set()
        return done

    async def _stage_by_state(
        self,
        table: str,
        one: VolumeFulls,
        manifest: FullManifest,
        entry: FullTable,
        held: Mapping[str | None, str],
    ) -> tuple[StagedFull | FullAbsent, Mapping[str | None, StagedChange]]:
        """``table``'s full staged a state at a time, each in stages of its own (:meth:`VolumeFulls.stage` of that
        state alone): the full's part of it, and the copy's keys of it, which leave when it lands. The states are those
        of the full's parts and those the copy holds rows of (:attr:`_state_versions`): a state the full no longer has
        is staged with no rows, so its old rows leave when it lands. Each part is read once.

        :param table: the table
        :ptype table: str
        :param one: the volume's fulls, of this table alone
        :ptype one: VolumeFulls
        :param manifest: the manifest
        :ptype manifest: FullManifest
        :param entry: its entry of the table
        :ptype entry: FullTable
        :param held: the copy's states' versions of the table
        :ptype held: Mapping[str | None, str]
        :return: the full staged (its versions, floor and entry, as a whole stage's, its changes every state's), and
            each state's change; or why nothing was
        :rtype: tuple[StagedFull | FullAbsent, Mapping[str | None, StagedChange]]
        """
        states = sorted(
            {part.scope for part in entry.parts if part.scope is not None} | {s for s in held if s is not None}
        )
        # function-local, read-only once returned: each state's change
        groups: dict[str | None, StagedChange] = {}
        rows = 0
        try:
            for index, scope in enumerate(states):
                staged = await one.stage(
                    self._backend,
                    manifest=manifest,
                    stage_name=_state_stage_name(index),
                    states=frozenset({scope}),
                    reads=self._copy,
                    whole_kind="recovery",
                    by_prefix=True,
                )
                if isinstance(staged, FullAbsent):
                    await asyncio.to_thread(self._backend.drop_stage, *_change_stages(groups.values()))
                    return staged, frozen()
                (change,) = staged.changes
                groups[scope] = change
                rows += staged.rows
        except BaseException:
            await asyncio.to_thread(self._backend.drop_stage, *_change_stages(groups.values()))
            raise
        versions: dict[str | None, str] = {None: entry.version}
        versions.update((part.scope, part.version) for part in entry.parts)
        found = StagedFull(
            manifest=manifest.name,
            versions={table: versions},
            marks={table: full_table_floor(table, entry)},
            changes=list(groups.values()),
            rows=rows,
            entries=frozen({table: entry}),
        )
        return found, frozen(groups)

    async def _past_floor(self, table: FollowedTable, batches: Sequence[Any], floor: str, after: FullWait) -> Any:
        """the keys heard of a table while it waited, at the epochs the full it reloaded from does not hold: applied
        again over the full, an older change would undo a newer one the full holds (a row changed twice, the second in
        a record the copy never read). A key heard with no epoch is kept
        (:func:`~threetears.core.collections.copy_key_work.past_floor_of`), in the copy's worker process; under
        :data:`INLINE_KEYS` keys here, on the loop.

        Why the worker: on a thread it took 27 ms of the serving process's CPU at 100,000 keys heard and 396 ms at
        1,000,000 (2026-11-25, macOS arm64, Python 3.14); 0.6 ms at 2,000, under the round trip's 0.6-0.8 ms.

        :param table: the table
        :ptype table: FollowedTable
        :param batches: the keys heard at their epochs
        :ptype batches: Sequence[pyarrow.Table]
        :param floor: the full's version of the table (its oldest)
        :ptype floor: str
        :param after: what the table waited for
        :ptype after: FullWait
        :return: the keys at the epochs it does not hold, one batch
        :rtype: pyarrow.Table
        """
        schema = _heard_schema(table.key)
        if sum(batch.num_rows for batch in batches) < INLINE_KEYS:
            return past_floor_of(table.key, _joined(batches, schema), floor, after.incarnation)
        heard_ipc = await asyncio.to_thread(joined_ipc, batches, schema)
        return from_ipc(await self._workers.run(past_floor_job, tuple(table.key), heard_ipc, floor, after.incarnation))

    async def _past_states(
        self,
        table: FollowedTable,
        batches: Sequence[Any],
        versions: Mapping[str | None, str],
        incarnation: str | None,
    ) -> Any:
        """the keys heard of a table while it waited, less those of a reloaded state at an epoch its part holds
        (:meth:`_past_floor`, by state): applied again over the part, an older change would undo a newer one the part
        holds. Keys of every other state are kept, as is a key heard with no epoch. The table's key names its state
        column (:func:`_reload_states`). In the copy's worker process
        (:func:`~threetears.core.collections.copy_key_work.past_states_job`), however few the keys.

        Why the worker always: on a thread it took 77 ms of the serving process's CPU at 100,000 keys heard and 878 ms
        at 1,000,000, and 3.0 ms at 2,000 with 25 states reloaded (2026-11-25, macOS arm64, Python 3.14): its cost is a
        pass over the keys for each state, past the round trip's 0.6-0.8 ms at any size worth a reload.

        :param table: the table, scoped, its key naming its state column
        :ptype table: FollowedTable
        :param batches: the keys heard at their epochs
        :ptype batches: Sequence[pyarrow.Table]
        :param versions: each reloaded state's version (scope -> its part's, :attr:`StagedFull.versions`)
        :ptype versions: Mapping[str | None, str]
        :param incarnation: after a lost log, the incarnation the copy reads now (:attr:`FullWait.incarnation`); None
            otherwise
        :ptype incarnation: str | None
        :return: the keys kept, one batch
        :rtype: pyarrow.Table
        """
        assert table.scope is not None  # noqa: S101 -- _reload_states names states only of a scoped table
        heard_ipc = await asyncio.to_thread(joined_ipc, batches, _heard_schema(table.key))
        return from_ipc(
            await self._workers.run(
                past_states_job,
                tuple(table.key),
                tuple(table.scope),
                heard_ipc,
                tuple(sorted(versions.items(), key=lambda item: (item[0] is not None, item[0] or ""))),
                incarnation,
            )
        )

    def _files_landed(
        self,
        state: _TableState,
        *,
        floor: tuple[str, int] | None,
        versions: Mapping[str | None, str] | None,
        incarnation: str | None,
        by_state: bool,
    ) -> _TableState:
        """``state`` once its table's wait for a full lands, as to the changes it holds by file name (decision 58): an
        epoch the full holds (:func:`_held_by_reload`) is let go unread, one judgment an epoch, never a key, nothing
        read; every other stays held by name, its file read a pass at a time (:meth:`_take_held_files`), its keys judged
        then by the states reloaded (``by_state``). Once none is held, the keys heard with no epoch meanwhile are heard.
        Nothing here grows with the keys held: the landing is one pass over the epochs.

        :param state: the table's, the wait ended
        :ptype state: _TableState
        :param floor: the full's floor, split; None when not judged by it
        :ptype floor: tuple[str, int] | None
        :param versions: each reloaded state's version; None when none was reloaded
        :ptype versions: Mapping[str | None, str] | None
        :param incarnation: after a lost log, the incarnation the copy reads now; None otherwise
        :ptype incarnation: str | None
        :param by_state: whether the keys read later are judged by ``versions`` (a reload of some states)
        :ptype by_state: bool
        :return: the next state
        :rtype: _TableState
        """
        held = [
            epoch
            for epoch, entry in state.files_heard.items()
            if _held_by_reload(epoch, entry.states, floor, versions, incarnation)
        ]
        files = without_entries(state.files_heard, held) if held else state.files_heard
        judge = state.files_judge
        if files and by_state and versions:
            # a later landing's versions over an earlier one's: each is a part the copy holds now
            had = judge.versions if judge is not None else frozen()
            judge = _FilesJudge(versions=with_entries(had, versions), incarnation=incarnation, by_state=True)
        elif files and judge is not None:
            judge = replace(judge, incarnation=incarnation)
        return _files_settled(replace(state, files_heard=files, files_judge=judge))

    async def _take_held_files(
        self,
        held: frozenset[str],
        *,
        writing: bool,
        bars: Mapping[str, str | None] = _NO_BARS,
        bounds: Mapping[str, int] = _NO_BOUNDS,
        before: Mapping[str, frozenset[str]] | None = None,
        unscoped: int | None = None,
    ) -> _FinishedTake:
        """as the owner (under the pass lock), turn the changes the tables hold by file name (decision 58 and its
        2026-12-07 amendment: every change heard of a table on delta files) into keys heard, a pass's bound at a time.
        When every change held fits within :data:`PASS_STAGE_KEYS` with the keys heard already, each is taken, whole
        files, as before, and no state of one is looked up. When they do not, the pass takes whole states across every
        table (:meth:`_bound_plan`): every change held of each state it takes, in every table, and none of any other,
        which stays held by name, its states held back in the copy's label until a later pass takes it; a state past
        the bound alone is taken alone when nothing else is, and the pass stages it a slice at a time as any scope past
        the bound (:meth:`_deferred_scopes`). Each file's keys are read off the volume and judged in the copy's worker
        process (:func:`~threetears.core.collections.copy_key_work.held_files_job`) and handed back as Arrow IPC.

        A state a write in progress holds (``held``), or a load's wait holds (:meth:`_light_holds`), is left in its
        files: its keys are never read to be put back, and the file stays held by name for those states alone until
        the write or the wait ends (:meth:`_files_due`). When that is is not changed: as before, a held state applies
        once the write commits or the wait reads.

        Except a finished load's (order B4 of design "the copy applies finished loads under a write"): first, a state a
        write in progress holds is taken in every change of it whose load has finished (:meth:`_finished_plan`), across
        every table at once, and the pass then applies it as a state no write holds (the states answered). Only its
        finished changes are read, from the files their writes saved; the running load's stay in their files.

        Order B5 of the same design: a state past the pass's room alone is taken a slice of its finished changes a pass
        and kept staged until whole (:meth:`_finished_plan`), and a table of no scope is taken in its finished changes
        up to ``unscoped`` (:meth:`_finished_unscoped_due`), its keys staged with no state held. The batches these
        takes add to the keys heard are staged with the states they finished free of the write (:meth:`_catch_up`),
        and their stages are marked so (:attr:`_finished_staged`).

        Why here, after the stamp is read: which states a write holds is known only then. Why left in the file (local
        run 16, 2026-12-07): read and put back, the keys of every state an LSF load held were taken each pass, handed
        back as reply bytes and parked behind the write as one joined batch, some 7.8-11.9M keys in the serving process
        at the end. Why a pass at a time: run 15's table waited 17 min while some 3.8M of its rows were written, so the
        changes held can name millions of keys; heard at once they were the same pile, only later.

        :param held: the scopes the write in progress holds (empty at a settled stamp, or the scopes a commit withheld)
        :ptype held: frozenset[str]
        :param writing: whether a write is in progress
        :ptype writing: bool
        :param bars: each table's generation as read before the pass's stamp: a change past it waits for the next pass
        :ptype bars: Mapping[str, str | None]
        :param bounds: each held state's committed bound at the pass's stamp (:func:`_finished_bounds`: a write's
            states, or a settled stamp's withheld ones); empty takes nothing of a held state
        :ptype bounds: Mapping[str, int]
        :param before: each table's epochs held by file name before the pass's stamp was read: only those are judged
            finished; None for none
        :ptype before: Mapping[str, frozenset[str]] | None
        :param unscoped: the committed bound of a table of no scope at the pass's stamp
            (``complete_copy.unscoped_bound``); None takes nothing of one under a write
        :ptype unscoped: int | None
        :return: the held states this pass takes finished changes of (applied as if no write held them), the batches
            those takes added to the keys heard (by identity), the states taken in part, and the states the take left
            held by name for the bound (none when everything fitted): the pass holds them back as it holds back a state
            past the bound
        :rtype: _FinishedTake
        """
        # the keys heard already count against the bound: a pass's keys from files are what room they leave
        room = PASS_STAGE_KEYS - sum(
            batch.num_rows for state in self._states.values() if not state.waiting for batch in _unparked(state, held)
        )
        took = room < PASS_STAGE_KEYS
        # function-local: the files read and the keys they gave, counted for the pass's line
        files_read = 0
        keys_read = 0
        fixed: list[int] = []  # function-local: the batches of finished changes this take adds, by identity
        # function-local: by table, each epoch's change record the take read, handed to the pass's stage; one an epoch
        taken_records: dict[str, dict[str, Any]] = {}
        ready: frozenset[str] = frozenset()
        cut: frozenset[str] = frozenset()
        if bounds and before is not None:
            # under a write, or at a settled stamp for the states withheld (_finished_bounds: a withheld state's changes
            # its committed writes made apply, a dead write's stay held). The states the keys heard as keys name,
            # judged in the worker before the plan (no drain between)
            ready, plan, cut = self._finished_plan(
                held, bounds, before, bars, room, await self._heard_held_states(held)
            )
            spoiled: set[str] = set()  # function-local: the states a change of which stayed in its file, one a state
            for name, chosen in plan.items():
                only = {epoch: states - spoiled for epoch, states in chosen}  # function-local: one an epoch taken
                reads = [(epoch, frozenset[str]()) for epoch, states in only.items() if states]
                if not reads:
                    continue
                heard, batch, read = await self._take_files_of(name, reads, frozen(only))
                taken_records.setdefault(name, {}).update(read)
                files_read += len(reads)
                keys_read += heard
                if batch is not None:
                    fixed.append(id(batch))
                took = True
                room -= heard
                # a state a change of which stayed in its file (rewritten from L3, an older writer's, or not had) is
                # not finished this pass: in every table, as one state applies whole or not at all
                after = self._states[name].files_heard
                for epoch, states in only.items():
                    entry = after.get(epoch)
                    if entry is not None and states:
                        spoiled.update(states if entry.states is None else states & entry.states)
            ready = ready - spoiled
            cut = cut & ready
        if writing and unscoped is not None and before is not None:
            for name in sorted(self._tables):
                whole_due = self._finished_unscoped_due(name, unscoped, before, bars)
                if not whole_due:
                    continue
                # whole files while they fit the room left; the first of the pass alone past it (as below)
                whole_fit: list[str] = []  # function-local: one an epoch taken
                keys = 0
                for epoch, count in whole_due:
                    if (whole_fit or took) and keys + count > room:
                        self._poked.due()
                        break
                    whole_fit.append(epoch)
                    keys += count
                if not whole_fit:
                    continue
                # taken whole, but only from a file its write saved: the worker leaves one rewritten from L3 (and every
                # later one) in its file (held_files_job, a table of no scope taken alone)
                heard, batch, read = await self._take_files_of(
                    name,
                    [(epoch, frozenset[str]()) for epoch in whole_fit],
                    frozen(dict.fromkeys(whole_fit, frozenset[str]())),
                )
                taken_records.setdefault(name, {}).update(read)
                files_read += len(whole_fit)
                keys_read += heard
                if batch is not None:
                    fixed.append(id(batch))
                took = True
                room -= heard
        # tables in name order: each table's epochs are its own log's, never compared across tables
        names = sorted(name for name, state in self._states.items() if state.files_heard)
        wanted = sum(
            count
            for name in names
            for _, _, count in self._files_due(name, self._states[name], held, writing=writing, bar=bars.get(name))
            or ()
        )
        # Past the room, whole states across every table, never files. Why (2026-12-07): taking files oldest first,
        # table by table, until the room was used, one IL load's 3 keys in a table keyed by state applied while its 3
        # keys in a table keyed by race stayed in their file, and the copy was labelled current to that load: readers
        # (the reports' compare, which reads a state's live and geography rows once its epoch is reached) read one
        # load in one table and not the other. Taken whole, a state is in every table at the same load, or in none
        planned: dict[str, frozenset[str]] | None = None
        part: frozenset[str] = frozenset()
        records: dict[str, dict[str, Any]] = {}  # function-local: the records the lookup read, by table and epoch
        if wanted > room:
            planned, part, records = await self._bound_plan(held, writing=writing, bars=bars, room=room, alone=not took)
        left: set[str] = set()  # function-local: the states of the changes the plan leaves held, one a state
        for name in names:
            state = self._states.get(name)
            due = (
                self._files_due(name, state, held, writing=writing, bar=bars.get(name))
                if state is not None and state.files_heard
                else None
            )
            if not due:
                continue
            fit: list[tuple[str, frozenset[str]]] = []  # function-local: one an epoch taken, a pass's bound at most
            if planned is not None:
                # the changes of the states the plan takes, each file whole, in the table's own epoch order
                picked = planned.get(name, frozenset())
                fit = [(epoch, leave) for epoch, leave, _ in due if epoch in picked]
                for epoch, leave, _ in due:
                    named = state.files_heard[epoch].states if state is not None else None
                    if epoch not in picked and named is not None:
                        left.update(named - leave)
            else:
                # everything held fits: whole files while they fit the room left (what arrives meanwhile may not)
                keys = 0
                for epoch, leave, count in due:
                    if (fit or took) and keys + count > room:
                        break
                    fit.append((epoch, leave))
                    keys += count
            if len(fit) < len(due):
                # past the bound: the next pass takes the rest, poked so it comes at once
                self._poked.due()
            if not fit:
                continue
            heard, _, read = await self._take_files_of(name, fit, ahead=records.get(name, _NO_RECORDS))
            taken_records.setdefault(name, {}).update(read)
            files_read += len(fit)
            keys_read += heard
            took = True
            room -= heard
        # the states of what is left held by file name of a table no wait holds, but a write's: left for the bound
        self._files_left = (
            frozenset(
                chain.from_iterable(
                    entry[0]
                    for state in self._states.values()
                    if not state.waiting
                    for entry in state.files_heard.values()
                    if entry[0] is not None
                )
            )
            - held
        )
        # a state taken in part applies (its label held back by the changes left, _waiting_scopes); every other state
        # left in a file is held back by the pass, its keys heard staying heard
        return _FinishedTake(
            ready=ready,
            fixed=frozenset(fixed),
            cut=cut,
            left=frozenset(left) - held - part,
            records=frozen({name: frozen(read) for name, read in taken_records.items()}),
            files=files_read,
            keys=keys_read,
        )

    async def _heard_held_states(self, held: frozenset[str]) -> Mapping[str, frozenset[str] | None]:
        """each table of a state that holds keys heard as keys (not parked behind the write), with the held states those
        keys name: what keeps a held state's finished changes out (:meth:`_unfinishable`). None for a table some of
        whose keys name no state known (a key whose state is only in its row, its row's state not yet found).

        Judged in the copy's worker process over each table's batches heard, a distinct scope a state, never one a key
        (``heard_scopes_job``); under :data:`INLINE_KEYS` keys in all, here. A key whose state is in its row is judged by
        the state found of its batch before (:attr:`_TableState.heard_scopes`), counted on a thread as the pass's bound
        counts them (:meth:`_deferred_scopes`). Why (order B5 of design
        "the copy applies finished loads under a write"): order B4 kept every held state's finished changes out while
        any table held a key heard as a key, of any state: a backlog of states no write holds, waiting for the pass's
        bound, then kept every finished load out for as long as the backlog lasted. A key of a state no write holds
        never makes a held state's rows L3's.

        :param held: the scopes the write in progress holds
        :ptype held: frozenset[str]
        :return: by table, the held states named, read-only; a table holding none is not named
        :rtype: Mapping[str, frozenset[str] | None]
        """
        found: dict[str, frozenset[str] | None] = {}  # function-local: one a table, never one a key
        for name, state in self._states.items():
            table = self._tables[name]
            if table.scope is None or state.whole is not None or state.full_after is not None:
                continue
            batches = tuple(batch for batch in _unparked(state, held) if batch.num_rows)
            if not batches:
                continue
            if table.scope_in_key is not None:
                column = table.key[table.scope_in_key]
                if sum(batch.num_rows for batch in batches) < INLINE_KEYS:
                    named: tuple[str, ...] = ()
                    for batch in batches:
                        named += heard_scopes_of(table.scope[1], batch.column(column))
                else:
                    blob = await asyncio.to_thread(_column_ipc, batches, column)
                    named = await self._workers.run(heard_scopes_job, table.scope[1], blob)
                found[name] = frozenset(named) & held
                continue
            # function-local, read-only: the states found of each batch before, by its identity
            known = {id(pair[0]): pair[1] for pair in state.heard_scopes}
            if any(id(batch) not in known for batch in batches):
                found[name] = None
                continue
            # one count a state, never one a key, on a thread as the pass's bound counts them (_deferred_scopes)
            by_row, unknown = await asyncio.to_thread(row_scope_counts, tuple(known[id(batch)] for batch in batches))
            found[name] = None if unknown else frozenset(scope for scope, _ in by_row) & held
        return frozen(found)

    def _unfinishable(
        self, held: frozenset[str], named: Mapping[str, frozenset[str] | None] = _NO_NAMED
    ) -> frozenset[str] | None:
        """the held states whose finished changes a pass may not take under the write (:meth:`_finished_plan`): those
        the copy holds anything of but changes held by file name and stages of finished changes, whose rows it would
        read from L3 or that is older than those changes; None for every state (a table holds something of states not
        known).

        Each judged by what names it, never by reading a key here: the scopes a parked batch was parked under, a
        partition's or a cleared prefix's state, a stage's scopes (less those marked finished, :attr:`_finished_staged`),
        the states keys heard as keys name (``named``, :meth:`_heard_held_states`); keys heard of a table ``named`` does
        not judge, a whole read, a wait for a full, or a table not on delta files holding a partition, a clear or a
        stage, may name any state. Why (design "the copy applies finished loads under a write", 2.2): a held state is
        applied only from files its finished writes saved; any other source of its rows is L3's, where the running
        write's rows are committed part way. Stale, never mixed: such a state keeps today's rule this pass.

        :param held: the scopes the write in progress holds
        :ptype held: frozenset[str]
        :param named: by table, the held states its keys heard as keys name; None for a table's states not known
        :ptype named: Mapping[str, frozenset[str] | None]
        :return: the states, or None for every one
        :rtype: frozenset[str] | None
        """
        out: set[str] = set()  # function-local: one a state
        for name, state in self._states.items():
            table = self._tables[name]
            if table.scope is None:
                # a table of no state holds no state's rows: its own finished changes are judged alone
                # (:meth:`_finished_unscoped_due`)
                continue
            if state.whole is not None or state.full_after is not None or (state.file_waits and state.heard):
                # a whole read, or keys a wait holds back while other tables apply theirs: no state is whole this pass
                return None
            parked = _write_parked(state, held)
            heard = any(batch is not parked and batch.num_rows for batch in state.heard)
            if state.after_files:
                return None
            if not self._names_files(name) and (state.partitions or state.cleared or name in self._staged):
                return None
            if heard:
                states = named.get(name)
                if states is None:
                    return None
                out.update(states)
            if parked is not None:
                out.update(state.write_parked_under)
            column = table.scope[0]
            for part in state.partitions:
                if column not in part:
                    return None
                out.add(table.scope_of(part[column]))
            for _, prefixes in state.cleared:
                cleared = _prefix_states(table, prefixes)
                if cleared is None:
                    return None
                out.update(cleared)
            if state.file_waits:
                for entry in state.files_heard.values():
                    if entry.states is None:
                        return None
                    out.update(entry.states)
            staged = self._staged_scopes.get(name)
            if name in self._staged and staged is None:
                return None
            if staged:
                if None in staged:
                    return None
                # a stage of a state's finished changes (a slice of a state past the bound, kept) is no other source
                fixed = self._fixed_scopes(name)
                out.update(scope for scope in staged if scope is not None and scope not in fixed)
            light = self._light_holds(name) if state.file_waits else None
            if light:
                out.update(light)
        return frozenset(out)

    def _finished_plan(
        self,
        held: frozenset[str],
        bounds: Mapping[str, int],
        before: Mapping[str, frozenset[str]],
        bars: Mapping[str, str | None],
        room: int,
        named: Mapping[str, frozenset[str] | None] = _NO_NAMED,
    ) -> tuple[frozenset[str], dict[str, list[tuple[str, frozenset[str]]]], frozenset[str]]:
        """which held states a pass takes the finished changes of under the write, and, by table, each change it reads
        for them (oldest first) with the states it is read for: order B4 of design "the copy applies finished loads
        under a write" (2.3), and the states of them it takes in part (order B5).

        A change held by file name is finished for state S when it was held before the pass's stamp was read
        (``before``), it is no later than its table's generation read before the stamp, and its write's version is
        known and at most S's committed bound (``bounds``,
        :func:`~threetears.core.collections.complete_copy.committed_bounds`). S is taken only when every change of it
        held, in every table, is either finished or of a version past its bound (a write still running, or one its
        bound cannot yet tell finished), and in each table no finished change of it comes after one past its bound:
        then the changes taken are exactly the writes of S up to its bound, the same point in every table, and S is
        never shown one table at a load and another before it. Any other change of S (one of no version known, heard
        after the stamp, or past the generation read) keeps S out this pass, as today. A change of states not known
        counts for every state; one of them not judged keeps every state out.

        A state is taken whole, all its finished changes in every table in this pass, while the states taken fit
        ``room``, oldest first; one that does not waits for a later pass. A state larger than :data:`PASS_STAGE_KEYS`
        alone (order B5), when no other state is taken first, is cut: its finished changes are taken while they fit the
        room, table by table in each table's own order (at least one), the rest left in their files for the next pass,
        and the state is kept staged, unapplied, until a pass takes the rest (:attr:`_finished_cut`); a state staged in
        part already goes first, cut again while its rest does not fit. A state the copy holds anything else of
        (:meth:`_unfinishable`; never its own stage of finished changes) is not taken. A change's keys are counted as
        its share of the states it names (its keys over its states).

        Why only changes held before the stamp was read (B1's correction): a write that began before another lane's
        commit has a lower version than that commit; one that first touches a state after the stamp was read is not
        in that stamp, so the bound alone would pass its half-written file. Why judged by version across tables and
        not by epoch: each table's epochs are its own log's, never comparable across tables; versions are one counter.

        Serving-process work: one compare a change and state named, metadata only, never a key. Function-local.

        :param held: the scopes the write in progress holds
        :ptype held: frozenset[str]
        :param bounds: each held state's committed bound
        :ptype bounds: Mapping[str, int]
        :param before: each table's epochs held by file name when the stamp was read
        :ptype before: Mapping[str, frozenset[str]]
        :param bars: each table's generation read before the stamp
        :ptype bars: Mapping[str, str | None]
        :param room: the keys the pass may still take
        :ptype room: int
        :param named: by table, the held states its keys heard as keys name (:meth:`_heard_held_states`)
        :ptype named: Mapping[str, frozenset[str] | None]
        :return: the states taken, by table each change read and the states it is read for, and the states taken in
            part
        :rtype: tuple[frozenset[str], dict[str, list[tuple[str, frozenset[str]]]], frozenset[str]]
        """
        blocked = self._unfinishable(held, named)
        if blocked is None:
            return frozenset(), {}, frozenset()
        candidates = {scope: bound for scope, bound in bounds.items() if scope in held and scope not in blocked}
        if not candidates:
            return frozenset(), {}, frozenset()
        names = frozenset(candidates)
        out: set[str] = set()  # function-local: the states kept out this pass, one a state
        # function-local: each state's finished changes, (table, epoch, its keys' share), and its oldest version
        carries: dict[str, list[tuple[str, str, float]]] = {}
        oldest: dict[str, int] = {}
        for name, state in self._states.items():
            if not state.files_heard or self._tables[name].scope is None:
                continue
            seen = before.get(name, frozenset())
            bar = bars.get(name)
            top = _epoch_order(bar) if bar is not None else None
            above: set[str] = set()  # function-local: the states a change past its bound was seen of in this table
            for epoch in sorted(state.files_heard, key=_epoch_order):
                entry = state.files_heard[epoch]
                version = entry.version
                judged = version is not None and epoch in seen and (top is None or _epoch_order(epoch) <= top)
                if entry.states is None and (version is None or not judged):
                    # it may hold any state and cannot be judged: every state keeps today's rule this pass
                    return frozenset(), {}, frozenset()
                of = names if entry.states is None else entry.states & names
                share = float(entry.keys) if entry.states is None else entry.keys / max(len(entry.states), 1)
                for scope in of:
                    if version is None or not judged:
                        out.add(scope)
                    elif version > candidates[scope]:
                        above.add(scope)
                    elif scope in above:
                        # a finished change after one past the bound, in the table's own order: kept out, never ahead
                        out.add(scope)
                    else:
                        carries.setdefault(scope, []).append((name, epoch, share))
                        oldest[scope] = min(oldest.get(scope, version), version)
        chosen: dict[str, dict[str, set[str]]] = {}  # function-local: by table, each epoch read and its states
        used = 0.0
        ready: set[str] = set()
        cut: set[str] = set()  # function-local: the states taken in part, one a state
        continuing = self._finished_cut
        # a state staged in part already first (its rest before any other), then oldest version first
        for scope in sorted(set(carries) - out, key=lambda one: (one not in continuing, oldest[one], one)):
            cost = sum(share for _, _, share in carries[scope])
            if used + cost > room:
                if not ready and room > 0 and (scope in continuing or cost > PASS_STAGE_KEYS):
                    # past the room alone: a slice of its finished changes now, table by table in each table's order,
                    # the rest left in their files; kept staged until whole (order B5, as _deferred_scopes cuts a
                    # state's keys heard: the same bound, PASS_STAGE_KEYS, never raised)
                    sliced = 0.0
                    count = 0
                    for name, epoch, share in carries[scope]:
                        if count and sliced + share > room:
                            break
                        sliced += share
                        count += 1
                        chosen.setdefault(name, {}).setdefault(epoch, set()).add(scope)
                    used += sliced
                    ready.add(scope)
                    if count < len(carries[scope]):
                        cut.add(scope)
                    # the room is spent: the next pass, poked so it comes at once
                    self._poked.due()
                    break
                if cost <= PASS_STAGE_KEYS:
                    # it fits a pass alone: the next, poked so it comes at once
                    self._poked.due()
                continue
            used += cost
            ready.add(scope)
            for name, epoch, _ in carries[scope]:
                chosen.setdefault(name, {}).setdefault(epoch, set()).add(scope)
        plan = {
            name: sorted(
                ((epoch, frozenset(states)) for epoch, states in epochs.items()), key=lambda one: _epoch_order(one[0])
            )
            for name, epochs in chosen.items()
        }
        return frozenset(ready), plan, frozenset(cut)

    def _finished_unscoped_due(
        self, name: str, bound: int, before: Mapping[str, frozenset[str]], bars: Mapping[str, str | None]
    ) -> list[tuple[str, int]]:
        """the changes of a table of no scope a pass may take under a write in progress, oldest first, each with its
        keys: those whose load has finished, judged by the table's committed bound (``complete_copy.unscoped_bound``,
        order B5 of design "the copy applies finished loads under a write"), up to the first that is not.

        A change is finished when it was held by file name before the pass's stamp was read (``before``), it is no
        later than the table's generation read before the stamp, and its write's version is known and at most
        ``bound``. Empty for a table that holds anything else (keys heard as keys, a partition, a clear, a wait, a
        whole read, a stage not of finished changes), and for one not on delta files: its rows would be L3's, where the
        running write's rows are committed part way. A table of no scope is one state: a prefix of its finished changes
        in its own order is a state of it some commit left. Metadata only, one compare a change, never a key.

        :param name: the table
        :ptype name: str
        :param bound: the committed bound
        :ptype bound: int
        :param before: each table's epochs held by file name when the stamp was read
        :ptype before: Mapping[str, frozenset[str]]
        :param bars: each table's generation read before the stamp
        :ptype bars: Mapping[str, str | None]
        :return: each epoch and its keys
        :rtype: list[tuple[str, int]]
        """
        table = self._tables[name]
        state = self._states[name]
        if (
            table.scope is not None
            or not table.delta_files
            or not state.files_heard
            or state.waiting
            or state.whole is not None
            or state.heard
            or state.partitions
            or state.cleared
            or state.after_files
            or (name in self._staged and None not in self._fixed_scopes(name))
        ):
            return []
        seen = before.get(name, frozenset())
        bar = bars.get(name)
        top = _epoch_order(bar) if bar is not None else None
        due: list[tuple[str, int]] = []  # function-local: one a change, never one a key
        for epoch in sorted(state.files_heard, key=_epoch_order):
            entry = state.files_heard[epoch]
            version = entry.version
            if version is None or epoch not in seen or (top is not None and _epoch_order(epoch) > top):
                break
            if version > bound:
                break
            due.append((epoch, entry.keys))
        return due

    def _whole_states(
        self,
        carries: Mapping[str, Sequence[tuple[str, str, float]]],
        oldest: Mapping[str, int],
        room: float,
        *,
        whole_files: bool = False,
        alone: bool = False,
        versions: Mapping[tuple[str, str], int | None] = _NO_CHANGE_VERSIONS,
    ) -> tuple[set[str], dict[str, dict[str, set[str]]], set[str]]:
        """the states a pass takes whole, every change of each in every table, while they fit ``room``: the one rule
        both a finished load's take under a write (:meth:`_finished_plan`) and a settled backlog past the bound
        (:meth:`_bound_plan`) choose by. Oldest write version first (a state of none known after every state of one,
        then by name); one that does not fit waits for a later pass, poked when it fits a pass alone.

        Why by version and never by epoch: each table's epochs are its own log's, never comparable across tables;
        versions are one counter. Serving-process work: one look a change and state named, never a key. Function-local.

        :param carries: each state's changes: the table, the epoch, and its keys counted against the room (a share of
            the change's keys, or every key of it with ``whole_files``)
        :ptype carries: Mapping[str, Sequence[tuple[str, str, float]]]
        :param oldest: each state's oldest write version known among its changes; a state left out has none known
        :ptype oldest: Mapping[str, int]
        :param room: the keys the pass may still take
        :ptype room: float
        :param whole_files: whether each change is read whole, whatever states are taken of it: its keys then count
            once, against the first state taken that names it, and a state whose every change is taken already is
            taken too
        :ptype whole_files: bool
        :param alone: whether the first state, when it does not fit, is taken alone (nothing else is taken), its
            oldest changes only (:meth:`_oldest_part`)
        :ptype alone: bool
        :param versions: with ``alone``, each change's write version (None: not known), by table and epoch
        :ptype versions: Mapping[tuple[str, str], int | None]
        :return: the states taken, by table each epoch read and the states it is read for, and the state taken in part
            (its oldest changes alone; empty when none is)
        :rtype: tuple[set[str], dict[str, dict[str, set[str]]], set[str]]
        """
        chosen: dict[str, dict[str, set[str]]] = {}  # function-local: by table, each epoch read and its states
        counted: set[tuple[str, str]] = set()  # function-local: the changes counted already, one a change
        used = 0.0
        ready: set[str] = set()
        part: set[str] = set()  # function-local: the state taken in part, at most one
        for scope in sorted(carries, key=lambda one: (one not in oldest, oldest.get(one, 0), one)):
            owed = [(name, epoch, cost) for name, epoch, cost in carries[scope] if (name, epoch) not in counted]
            cost = sum(keys for _, _, keys in owed)
            changes = carries[scope]
            if used + cost > room and alone and not ready:
                # past the room alone: its oldest changes, at one load in every table
                changes = self._oldest_part(owed, room - used, versions)
                cost = sum(keys for _, _, keys in changes)
                if len(changes) < len(owed):
                    part.add(scope)
            elif used + cost > room and not (whole_files and not owed):
                if cost <= PASS_STAGE_KEYS:
                    # it fits a pass alone: the next, poked so it comes at once
                    self._poked.due()
                continue
            used += cost
            ready.add(scope)
            if whole_files:
                counted.update((name, epoch) for name, epoch, _ in changes)
            for name, epoch, _ in changes:
                chosen.setdefault(name, {}).setdefault(epoch, set()).add(scope)
        return ready, chosen, part

    @staticmethod
    def _oldest_part(
        changes: Sequence[tuple[str, str, float]], room: float, versions: Mapping[tuple[str, str], int | None]
    ) -> list[tuple[str, str, float]]:
        """the oldest changes of a state past a pass's room alone, while they fit it (the oldest load always): each
        load whole, in every table at once, by write version, so every table holds the state at the same load after
        the pass. A state of one table is taken by its own epoch order when a version is not known. When versions are
        not known and the state is in several tables, every change of it: they cannot be put in one order across tables
        (each table's epochs are its own log's), and the pass stages it a slice at a time and applies it once, whole
        (:meth:`_deferred_scopes`).

        Why a part and not the whole state: a state held over many changes can name millions of keys (local run 15: some
        3.8M of one table's rows written while it waited); taken whole they were heard at once, the pile decision 58's
        amendment removed. Function-local, one look a change.

        :param changes: the state's changes not yet counted: table, epoch, keys
        :ptype changes: Sequence[tuple[str, str, float]]
        :param room: the keys the pass may still take
        :ptype room: float
        :param versions: each change's write version, None when not known
        :ptype versions: Mapping[tuple[str, str], int | None]
        :return: the changes taken
        :rtype: list[tuple[str, str, float]]
        """
        known = [versions.get((name, epoch)) for name, epoch, _ in changes]
        if all(version is not None for version in known):
            # function-local: the changes of each load (one version), oldest first
            loads: dict[int, list[tuple[str, str, float]]] = {}
            for change, version in zip(changes, known, strict=True):
                assert version is not None  # noqa: S101 -- all known, above
                loads.setdefault(version, []).append(change)
            groups = [loads[version] for version in sorted(loads)]
        elif len({name for name, _, _ in changes}) == 1:
            groups = [[change] for change in sorted(changes, key=lambda change: _epoch_order(change[1]))]
        else:
            return list(changes)
        taken: list[tuple[str, str, float]] = []
        used = 0.0
        for group in groups:
            keys = sum(cost for _, _, cost in group)
            if taken and used + keys > room:
                break
            taken.extend(group)
            used += keys
        return taken

    async def _bound_plan(
        self,
        held: frozenset[str],
        *,
        writing: bool,
        bars: Mapping[str, str | None],
        room: int,
        alone: bool,
    ) -> tuple[dict[str, frozenset[str]], frozenset[str], dict[str, dict[str, Any]]]:
        """which changes held by file name a pass takes when they do not all fit its bound: by table, the epochs.
        Whole states across every table (:meth:`_whole_states`), each change read whole, its keys counted against the
        room once: every change held of a state taken, in every table, and none of a state not taken. A change of
        several states brings each with it; one of them that still has a change held elsewhere is held back by the pass
        (:meth:`_take_held_files`' third answer), its keys staying heard. First, each change whose states are not
        known is looked up (:meth:`_held_file_states`). Taken whatever their states: one whose states stay unknown (its
        record or file not had: the take's read waits for it, decision 29, as before), and a table of no scope's, whole
        files in its epoch order while they fit (the first alone when nothing else is), as before.

        Why each change whole and never split by state: a change of a table keyed without its state split by state is
        read again for its rows' states each pass that takes a part of it; whole, its keys are read once, and a pass
        past the bound splits the keys heard by state as it always has (:meth:`_deferred_scopes`).

        :param held: the scopes the write in progress holds
        :ptype held: frozenset[str]
        :param writing: whether a write is in progress
        :ptype writing: bool
        :param bars: each table's generation read before the stamp
        :ptype bars: Mapping[str, str | None]
        :param room: the keys the pass may still take
        :ptype room: int
        :param alone: whether nothing is taken yet (no key heard): a first state past the room is then taken alone
        :ptype alone: bool
        :return: by table, the epochs taken; and the state taken in part, its oldest loads alone, which the pass applies
            (each table at the same load of it) while its label holds it back until its last change is taken; and the
            records the lookup read, by table and epoch (:meth:`_held_file_states`)
        :rtype: tuple[dict[str, frozenset[str]], frozenset[str], dict[str, dict[str, EpochChange | None]]]
        """
        read = await self._held_file_states(held, writing=writing, bars=bars)
        # function-local: each state's changes (table, epoch, keys) and its oldest version; the changes taken whatever
        carries: dict[str, list[tuple[str, str, float]]] = {}
        oldest: dict[str, int] = {}
        taken: dict[str, set[str]] = {}
        unscoped: list[tuple[str, str, int]] = []  # function-local: a table of no scope's changes, in its epoch order
        versions: dict[tuple[str, str], int | None] = {}  # function-local: each change's write version, one a change
        used = 0
        for name in sorted(self._states):
            state = self._states[name]
            due = self._files_due(name, state, held, writing=writing, bar=bars.get(name)) if state.files_heard else None
            if not due:
                continue
            table = self._tables[name]
            for epoch, leave, count in due:
                if table.scope is None:
                    unscoped.append((name, epoch, count))
                    continue
                entry = state.files_heard[epoch]
                named = entry.states - leave if entry.states is not None else frozenset()
                if not named:
                    taken.setdefault(name, set()).add(epoch)
                    used += count
                    continue
                versions[(name, epoch)] = entry.version
                for scope in named:
                    carries.setdefault(scope, []).append((name, epoch, float(count)))
                    if entry.version is not None:
                        oldest[scope] = min(oldest.get(scope, entry.version), entry.version)
        for name, epoch, count in unscoped:
            if (used or not alone) and used + count > room:
                break
            taken.setdefault(name, set()).add(epoch)
            used += count
        _, chosen, part = self._whole_states(
            carries, oldest, room - used, whole_files=True, alone=alone and not used, versions=versions
        )
        if not chosen and not taken and carries:
            # Nothing fitted the room the keys heard left, and nothing else is taken: the oldest state is taken alone,
            # its oldest load in every table. Why (local run 18, 2026-12-08, diagnosis-copy-spins-past-bound-run18):
            # the keys heard can all be of states that also hold a change in a file. Those states are left for the
            # bound here, and the pass's split (_deferred_scopes) never takes a left state's keys heard, so nothing
            # was taken: 337,116 keys read and put back, 51 states held back, an empty change published twice a
            # second for as long as the run lasted. A state taken here is whole (its keys heard and its file), so the
            # split may take it; the stage stays bounded there
            _, chosen, part = self._whole_states(
                carries, oldest, room - used, whole_files=True, alone=True, versions=versions
            )
        for name, epochs in chosen.items():
            taken.setdefault(name, set()).update(epochs)
        return {name: frozenset(epochs) for name, epochs in taken.items()}, frozenset(part), read

    async def _held_file_states(
        self, held: frozenset[str], *, writing: bool, bars: Mapping[str, str | None]
    ) -> dict[str, dict[str, Any]]:
        """as the owner, look up the states of each change a pass may take that a table keyed without its state holds
        by file name and names no state of: from its record when the record names every state its commit wrote
        (:func:`~threetears.core.collections.epoch_change.complete_scopes`), else from its file's state column alone,
        read in the copy's worker process
        (:func:`~threetears.core.collections.copy_key_work.held_file_states_job`). Each change's states are kept on
        its entry (:class:`_HeldFile`), one set a change and never its keys, so no later pass looks it up again. A
        change whose record or file is not had keeps none (the take's read waits for it, decision 29).

        Only when a pass's changes held do not all fit its bound (:meth:`_bound_plan`): one that fits is taken whole
        and nothing of it is looked up. Why the states and never the keys: holding the keys of every change heard took
        a serving process from 4 MiB to 2,998 MiB (decision 58's amendment, local run 15).

        :param held: the scopes the write in progress holds
        :ptype held: frozenset[str]
        :param writing: whether a write is in progress
        :ptype writing: bool
        :param bars: each table's generation read before the stamp
        :ptype bars: Mapping[str, str | None]
        :return: by table, the records read, by epoch: every change the pass may take of a table looked up, read in one
            read of the log, which the take reads its files by and does not read again (function-local to the pass)
        :rtype: dict[str, dict[str, EpochChange | None]]
        """
        root = delta_files_root()
        read: dict[str, dict[str, Any]] = {}  # function-local: by table, each epoch's record, one an epoch
        if self._changes is None:
            return read
        for name in sorted(self._states):
            table = self._tables[name]
            state = self._states[name]
            if table.scope is None or table.scope_in_key is not None or not state.files_heard:
                continue
            due = self._files_due(name, state, held, writing=writing, bar=bars.get(name)) or []
            if all(state.files_heard[epoch].states is not None for epoch, _, _ in due):
                continue
            # every change the pass may take of the table, in one read of the log: the take reads its files by these
            every = [epoch for epoch, _, _ in due]
            read[name] = dict(zip(every, await self._held_records(name, every), strict=True))
            epochs = [epoch for epoch in every if state.files_heard[epoch].states is None]
            records = [read[name][epoch] for epoch in epochs]
            # function-local: each epoch's states found and its version, one an epoch, never one a key
            found: dict[str, tuple[frozenset[str], int | None]] = {}
            files: list[tuple[str, str, int | None]] = []  # function-local: each file to read, its epoch and version
            for epoch, record in zip(epochs, records, strict=True):
                if record is None or record.delta_file is None:
                    continue
                version = delta_file_version(record.delta_file)
                complete = complete_scopes(record.scopes)
                if complete is not None:
                    found[epoch] = (frozenset(complete), version)
                else:
                    files.append((epoch, record.delta_file, version))
            if files and root is not None:
                answers = await self._workers.run(
                    held_file_states_job,
                    name,
                    str(root),
                    tuple(file for _, file, _ in files),
                    table.scope[0],
                    table.scope[1],
                )
                for (epoch, _, version), states in zip(files, answers, strict=True):
                    if states is not None:
                        found[epoch] = (frozenset(states), version)
            # the entries as they are now, after the reads: one still held and still naming no state takes its states
            state = self._states[name]
            named: dict[str, _HeldFile] = {}  # function-local: one an epoch looked up
            for epoch, (states, version) in found.items():
                entry = state.files_heard.get(epoch)
                if entry is not None and entry.states is None:
                    named[epoch] = _HeldFile(
                        states, entry.keys, entry.version if entry.version is not None else version
                    )
            if named:
                self._put(name, replace(state, files_heard=with_entries(state.files_heard, named)))
        return read

    def _files_due(
        self, name: str, state: _TableState, held: frozenset[str], *, writing: bool, bar: str | None
    ) -> list[tuple[str, frozenset[str], int]] | None:
        """the epochs a pass may take of the changes ``name`` holds by file name (:meth:`_take_held_files`), oldest
        first, each with the states left in its file and its keys; None when it cannot be taken now (it waits, a whole read covers it, or it has no scope while a write is in
        progress, as :meth:`_take` leaves such a table whole).

        Left in a file, its states stay held by its name: each a write in progress holds (``held``) or a load's wait
        holds (:meth:`_light_holds`), and each a prefix cleared at an older epoch names while the clear waits for an
        older change (:func:`_clears_split`). An epoch every state of which is left is not read at all. One whose states are not known
        is read, its keys left by their rows' states in the worker; past a clear that may reach it, it and every later
        one wait. A change past ``bar`` (the generation read before the stamp, so the stamp may not hold its commit)
        and every later one wait for the next pass, poked.

        :param name: the table
        :ptype name: str
        :param state: its state
        :ptype state: _TableState
        :param held: the scopes the write in progress holds
        :ptype held: frozenset[str]
        :param writing: whether a write is in progress
        :ptype writing: bool
        :param bar: the table's generation read before the stamp; None for none
        :ptype bar: str | None
        :return: each epoch, the states left in its file, and the keys it names; or None
        :rtype: list[tuple[str, frozenset[str], int]] | None
        """
        if state.full_after is not None or state.whole is not None:
            return None
        table = self._tables[name]
        light = self._light_holds(name) if state.file_waits else frozenset()
        if light is None or (writing and table.scope is None):
            return None
        # read beside what is heard, staged or kept of it: one take merges them all, each key at its newest epoch
        # (:func:`_taken`), as keys heard always were; what is left in a file is of a state none of those apply now
        leave = (held | light) if table.scope is not None else frozenset()
        # the clears and the changes in epoch order, a clear before a change of its own epoch's turn as _clears_split
        # judges them (strictly older): a clear waits while a change older than it of its states stays held this
        # pass (left in its file, or of states not known), or an older clear of them waits; a change waits for the
        # states of a clear that waits. A clear whose older changes this pass reads is named this pass, after the
        # take, and merged with what is read beside it, each key at its newest epoch, as before
        events = sorted(
            [(_epoch_order(epoch), 0, epoch) for epoch in state.files_heard]
            + [(_epoch_order(epoch), 1, at) for at, (epoch, _) in enumerate(state.cleared)],
            key=lambda event: (event[0], -event[1]),
        )
        top = _epoch_order(bar) if bar is not None else None
        stays: set[str] = set()  # function-local: the states a change held this pass may still write (one a state)
        waits: set[str] = set()  # function-local: the states of a clear that waits
        stays_any = False  # a change held this pass may still write a state not known
        waits_any = False  # a clear that waits may reach a state not known
        due: list[tuple[str, frozenset[str], int]] = []  # function-local: one an epoch heard, never one a key
        for order, kind, which in events:
            if kind == 1:
                named = _prefix_states(table, state.cleared[int(which)][1])
                if named is None:
                    waits_any = waits_any or stays_any or bool(stays) or bool(waits)
                elif stays_any or waits_any or named & (stays | waits):
                    waits.update(named)
                continue
            epoch = str(which)
            states, count, _ = state.files_heard[epoch]
            if top is not None and order > top:
                self._poked.set()
                break
            if waits_any or (states is None and waits):
                # behind a clear that waits and may reach it: it and every later change wait
                break
            if states is None:
                # read, its keys left by their rows' states; what it may still write is then not known
                stays_any = stays_any or bool(leave)
                due.append((epoch, leave, count))
                continue
            left = leave | (frozenset(waits) & states)
            if states and table.scope is not None and states <= left:
                stays.update(states)
                continue
            stays.update(states & left)
            due.append((epoch, left & states, count))
        return due

    async def _held_records(self, name: str, epochs: Sequence[str]) -> list[EpochChange | None]:
        """each epoch's change record for a take of the changes held by file name (decision 58): an epoch a catch-up
        from the durable list applied (:attr:`_TableState.listed`) as its list entry names it, the rest in one read of
        the log, by key.

        WHY (fold of 0.96.6 into the plans line, 2026-12-08): 0.96.6 holds every change heard by its file's name and
        reads its record from the log at the take to find the file; the plans line's catch-up from the list applies
        epochs whose records the log's retention took (owner's ruling 2026-12-04). Read from the log, each such epoch
        was ``record_missing`` and the copy waited for a full it was caught up past. The list's entry names the file,
        whether it is keys-only and its range of row stamps; it names no keys and no scopes, so it stands as a record of
        keys unknown naming that file, and the take reads the file for both, as for a commit too big to list.

        :param name: the table
        :ptype name: str
        :param epochs: the epochs, in the order answered
        :ptype epochs: Sequence[str]
        :return: by position with ``epochs``, each record (None: the log holds none)
        :rtype: list[EpochChange | None]
        :raises GenerationUnavailableError: when the log cannot be read
        """
        listed = self._states[name].listed
        asked = [epoch for epoch in epochs if epoch not in listed]
        fresh = (
            dict(zip(asked, await read_changes(self._changes, name, asked), strict=True))
            if asked and self._changes is not None
            else {}
        )
        records: list[EpochChange | None] = []
        for epoch in epochs:
            if epoch in listed:
                file, keys_only, low, high = listed[epoch]
                records.append(
                    EpochChange(
                        table=name,
                        token=epoch,
                        # the entry names no key: its file names them, as a commit too big to list's does
                        keys_unknown=True,
                        delta_file=file,
                        delta_file_keys_only=keys_only,
                        s_min=low,
                        s_max=high,
                    )
                )
            else:
                records.append(fresh.get(epoch))
        return records

    async def _take_files_of(
        self,
        name: str,
        due: Sequence[tuple[str, frozenset[str]]],
        only: Mapping[str, frozenset[str]] = _NO_ONLY,
        *,
        ahead: Mapping[str, Any] = _NO_RECORDS,
    ) -> tuple[int, Any, Mapping[str, Any]]:
        """one table's part of :meth:`_take_held_files`: ``due``'s files read, oldest first, each less the states left
        in it, which stay held by its name.

        :param name: the table
        :ptype name: str
        :param due: each epoch taken and the states left in its file
        :ptype due: Sequence[tuple[str, frozenset[str]]]
        :param only: of a finished load's change taken under a write, by epoch, the states it is taken for alone: every
            other state stays in its file, and so do these unless its write saved the file
            (:func:`~threetears.core.collections.copy_key_work.held_files_job`)
        :ptype only: Mapping[str, frozenset[str]]
        :return: the keys heard, the batch of them added to the table's keys heard (None for none), and each epoch's
            change record read for the take (for the pass's stage: the log read once a table, :meth:`_merge_inputs`)
        :rtype: tuple[int, pyarrow.Table | None, Mapping[str, EpochChange]]
        :raises GenerationUnavailableError: when the log cannot be read (the pass fails and is tried again)
        """
        state = self._states[name]
        assert self._changes is not None  # noqa: S101 -- nothing is held by file name without the log (_names_files)
        followed = self._tables[name]
        epochs = [epoch for epoch, _ in due]
        # the records this pass's lookup of states read already are not read again (one read of the log a table)
        asked = [epoch for epoch in epochs if epoch not in ahead]
        # an epoch the catch-up from the list applied as the list names it, never asked of the log (_held_records)
        fresh = dict(zip(asked, await self._held_records(name, asked), strict=True)) if asked else {}
        records = tuple(ahead[epoch] if epoch in ahead else fresh[epoch] for epoch in epochs)
        # function-local: each file read, its epoch, the states left, and those taken alone (None: every one not left)
        files: list[tuple[str, str, tuple[str, ...], tuple[str, ...] | None]] = []
        unread: list[str] = []  # function-local: the epochs whose record says every state is left
        # function-local: by position with ``files``, the record whose keys the worker judges the file by (made IPC on
        # a thread, _records_keys), None for one that lists none: as the writer does, since the keys heard are the
        # file's now
        listing: list[EpochChange | None] = []
        # function-local: by position with ``files``, how its record hears its file (copy_key_work.HEAR_*)
        shared: list[int] = []
        named: dict[str, _HeldFile] = {}  # function-local: an epoch's states, its record's
        # function-local: each epoch's write version, as its entry holds it or its record's file names it (the record
        # read here for the take, option A's one read: no other). One an epoch taken, never one a key
        versions: dict[str, int] = {}
        legacy: Any = None
        stop: tuple[str, str, str, frozenset[str] | None] | None = None  # the epoch not had: file, why, its states
        # function-local: each epoch whose change holds rows of one state alone, known, and that state
        single: dict[str, str] = {}
        behind = False  # the take stopped at a record naming no file with epochs of ``due`` after it untried
        for place, ((epoch, leave), record) in enumerate(zip(due, records, strict=True)):
            held = state.files_heard[epoch]
            states = held.states
            if states is not None and len(states) == 1:
                single[epoch] = next(iter(states))
            version = held.version
            if version is None and record is not None and record.delta_file is not None:
                version = delta_file_version(record.delta_file)
            if version is not None:
                versions[epoch] = version
            if record is not None and record.delta_file is None and record.rows:
                # an older writer's record naming no file: its keys are its rows, as the registry tells them; taken
                # alone, so its keys are heard in order with the files'
                if not files:
                    legacy = (epoch, record)
                behind = place + (legacy is not None) < len(due)
                break
            if record is None or record.delta_file is None:
                # never read from L3: no record names a file, so the writer recovers the table (as a pass's wait)
                stop = (epoch, _no_record(name, epoch), "record_missing", states)
                break
            alone = only.get(epoch)
            if record.scopes is not None:
                states = frozenset(record.scopes)
                if held.states is None:
                    named[epoch] = _HeldFile(states, held.keys, version)
                leave = leave & states
                if (
                    followed.scope is not None
                    and states
                    and (states <= leave or (alone is not None and not states & alone))
                ):
                    # every state its record names is left: it stays held by name, unread
                    unread.append(epoch)
                    continue
            files.append(
                (record.delta_file, epoch, tuple(sorted(leave)), None if alone is None else tuple(sorted(alone)))
            )
            # the record's own keys, already decoded as the log answered it; bounded by a record's size cap (a commit
            # too big to list names none, keys_unknown), one batch a record, never kept past this read
            listing.append(record if record.rows and not record.keys_unknown else None)
            shared.append(_hears(record))
            # a wait names the states its record names (a commit too big to list, decision 31), never its keys'
            stop = (epoch, record.delta_file, "file_missing", None if record.scopes is None else states)
        taken: list[str] = []  # function-local: the epochs heard as keys, every state of them
        partly: dict[str, _HeldFile] = {}  # function-local: those read less states left
        heard: Any = None
        if legacy is not None:
            [keys] = await asyncio.to_thread(_records_keys, [legacy[1]], asyncio.get_running_loop())
            [heard] = await self._heard_batches(followed, [(keys, legacy[0])])
            taken.append(legacy[0])
            stop = None
        elif files:
            root = delta_files_root()
            read, why = 0, "file_missing"
            if root is not None:
                judge = state.files_judge
                by_state = judge is not None and judge.by_state and followed.scope is not None
                scope = followed.scope
                at = followed.scope_in_key
                leaves = scope is not None and any(leave or alone is not None for _, _, leave, alone in files)
                listed = await asyncio.to_thread(_records_keys, listing, asyncio.get_running_loop(), ipc=True)
                blob, read, answer, left = await self._workers.run(
                    held_files_job,
                    name,
                    tuple(followed.key),
                    frozenset(followed.instant_keys),
                    str(root),
                    tuple(files),
                    tuple(followed.scope) if by_state and followed.scope is not None else None,
                    _versions_arg(judge.versions) if by_state and judge is not None else None,
                    judge.incarnation if judge is not None else None,
                    (scope[0], followed.key[at] if at is not None else None, scope[1])
                    if leaves and scope is not None
                    else None,
                    tuple(listed),
                    tuple(shared),
                )
                heard = from_ipc(blob)
                why = answer or why
                for (_, epoch, _, _), (states_left, keys_left) in zip(files[:read], left, strict=True):
                    if keys_left:
                        # a table of no scope keeps its entry naming no state (a file left whole, order B5)
                        partly[epoch] = _HeldFile(
                            frozenset(states_left) if followed.scope is not None else state.files_heard[epoch].states,
                            keys_left,
                            versions.get(epoch),
                        )
                    else:
                        taken.append(epoch)
            if read < len(files):
                file, epoch, _, _ = files[read]
                record = records[epochs.index(epoch)]
                stop = (epoch, file, why, None if record is None or record.scopes is None else frozenset(record.scopes))
            elif stop is not None and stop[2] != "record_missing":
                stop = None
        # of a table keyed without its state, each key's state when every file read holds one state alone, known: a
        # pass that stages a state past its bound a slice at a time then never reads those files again for it
        scopes: Any = None
        if (
            heard is not None
            and heard.num_rows
            and legacy is None
            and followed.scope is not None
            and followed.scope_in_key is None
            and all(epoch in single for _, epoch, _, _ in files)
        ):
            scopes = await asyncio.to_thread(scopes_by_epoch, heard, tuple(single.items()))
        # what arrived while the files were read: a whole read covers them; a reset sends the table waiting again,
        # and what was read is heard all the same (older than anything heard since, judged by the full that lands)
        await self._drained()
        state = self._states[name]
        if state.whole is not None:
            return 0, None, _NO_RECORDS
        kept = without_entries(state.files_heard, [epoch for epoch in taken if epoch in state.files_heard])
        # an epoch read less the states left keeps only those, with their keys; one named by its record now, its states
        renamed = {epoch: entry for epoch, entry in (*named.items(), *partly.items()) if epoch in kept}
        # an entry still held that was heard with no file named (a broadcast, a run of row messages) keeps the version
        # its record's file names, read now: judged on the entry as it is after the read, never as it was before it
        for epoch, version in versions.items():
            entry = renamed.get(epoch, kept.get(epoch))
            if entry is not None and entry.version is None:
                renamed[epoch] = entry._replace(version=version)
        if renamed:
            kept = with_entries(kept, renamed)
        state = replace(state, files_heard=kept)
        if heard is not None and heard.num_rows:
            state = state.heard_after(heard, heard.num_rows)
            if scopes is not None:
                state = state.with_heard_scopes(((heard, scopes),))
        self._put(name, _files_settled(state))
        if stop is not None and stop[0] in kept and state.full_after is None:
            epoch, file, why, states = stop
            self._wait_for_file(name, file, epoch, why, reach="keys", watch=why != "record_missing", scopes=states)
        if behind and stop is None and taken:
            # the take stopped at a record naming no file (one a table a pass) after taking changes, with changes of
            # the table after it: the next pass takes the rest, poked as the bound's is. Why (reports pod tests,
            # 2026-12-08, diagnosis-schema-change-settle-reads-more): nothing asked, and a copy with two or more such
            # records stayed a change short until something outside woke it. Only when this take removed a change:
            # with nothing heard, changes held only shrink, so this never loops; a take that removed none (a file
            # waited for) asks for nothing (local run 18, diagnosis-copy-spins-past-bound-run18)
            self._poked.due()
        self._say_held(name)
        count = 0 if heard is None else heard.num_rows
        added = heard if heard is not None and heard.num_rows else None
        (log.info if stop is not None or state.full_after is not None or state.files_judge is not None else log.debug)(
            "a copy's table heard a pass's share of the changes it held by file name",
            extra={
                "extra_data": {
                    "table": name,
                    "files": len(taken) + len(partly),
                    "keys": count,
                    "files_left": len(kept),
                    "states_left_in_files": len(partly) + len(unread),
                    "waits": None if stop is None else stop[2],
                    "finished_under_write": len(only),
                }
            },
        )
        in_hand = frozen({epoch: record for epoch, record in zip(epochs, records, strict=True) if record is not None})
        return count, added, in_hand

    async def _past_start_parts(self) -> None:
        """as the owner (under the pass lock), on the first pass after a start loaded the full: of each table whose key
        names its state, drop the keys heard at an epoch their state's part already holds (:meth:`_past_states`), and
        the prefixes heard cleared at one (:func:`_cleared_past_states`). The table's mark is the full's floor (its
        oldest part's version), so the log read from it names every state's changes since then, and a state whose part
        is newer already holds them: the start applies only each state's open tail. A table whose cleared prefixes
        cannot be told by state, or whose keys heard changed under the judgment, is left as heard (applied over the
        full as before). No L3 read; the L2 log read is unchanged.

        Why: a local start on 0.96.3 (2026-12-02) took 1.21M keys for an 862k-row full, every state replayed from the
        table's oldest part.
        """
        by_table = self._start_versions
        self._start_versions = frozen()
        for name, versions in by_table.items():
            followed = self._tables.get(name)
            if followed is None or followed.scope_in_key is None:
                continue
            state = self._states[name]
            if state.full_after is None and state.files_heard:
                # the changes held by file name: an epoch every state of which its part holds is let go unread, and
                # the keys read later of a state at an epoch its part holds are dropped (_FilesJudge), one judgment an
                # epoch here, never a key (decision 58's 2026-12-07 amendment)
                past = _cleared_past_states(followed, state.cleared, versions, None)
                if past is not None:
                    state = self._files_landed(
                        replace(state, cleared=past), floor=None, versions=versions, incarnation=None, by_state=True
                    )
                    self._put(name, state)
            if state.full_after is not None or not state.heard:
                continue
            cleared = _cleared_past_states(followed, state.cleared, versions, None)
            if cleared is None:
                continue
            snapshot = state.heard
            kept = await self._past_states(followed, snapshot, versions, None)
            await self._drained()
            now = self._states[name]
            if (
                now.full_after is not None
                or now.cleared != state.cleared
                or len(now.heard) < len(snapshot)
                or any(was is not heard for was, heard in zip(snapshot, now.heard, strict=False))
            ):
                # what was heard changed under the judgment (a whole read, a reset): left as it is
                continue
            since = now.heard[len(snapshot) :]
            self._put(name, replace(now, cleared=cleared).heard_now((kept, *since) if kept.num_rows else since))
            log.info(
                "copy follower's start dropped the keys heard its full's parts already hold",
                extra={
                    "extra_data": {"table": name, "heard": sum(b.num_rows for b in snapshot), "kept": kept.num_rows}
                },
            )

    def _recovered_parts_moved(self, table: str, entry: FullTable) -> frozenset[str] | None:
        """the states of ``table`` a lost log's recovered full (decision 28) holds otherwise than the copy does: those
        its reload loads; empty when every part is one the copy holds as it is; None to reload the whole table.

        A part the recovery does not reach keeps its file and fingerprint, its version carried to the recovery's
        (``delta_fold.recovery_round``), and every fold rewrites the part of each state it folds: a part whose file and
        fingerprint are those of the part the copy loaded the table from (:attr:`_loaded_entries`) is a state no
        change has reached since, so the copy holds it as the full does. Any doubt reloads it: a state of no such part
        on either side, a state the copy applied a change of since (its version not the loaded part's, or unknown),
        a key of no known state, a table still back filling its start, or one not loaded whole from a full since a
        read from L3 (no versions). A table whose full is not split by state (a part of no state) reloads whole if its
        one part moved. The copy ends as a whole reload would leave it, the parts it already held read off no volume.

        Why (2026-12-03): a copy whose epoch log was lost (``replaced``, ``record_missing``, ``record_lost``,
        ``aged_out``) reloaded the whole table from the recovered full, though the recovery folds only the states its
        leftover delta files reach.

        :param table: the table
        :ptype table: str
        :param entry: the recovered full's entry of the table
        :ptype entry: FullTable
        :return: the states to load, as scopes; or None for the whole table
        :rtype: frozenset[str] | None
        """
        loaded = self._loaded_entries.get(table)
        versions = self._state_versions.get(table)
        if (
            loaded is None
            or versions is None
            or table in self._backfill
            or any(waited == table for waited, _ in self._range_waits)
        ):
            return None
        before = {part.scope: part for part in loaded.parts}
        now = {part.scope: part for part in entry.parts}
        if versions.get(None) != loaded.version:
            return None  # a change of a key of no known state applied since the load
        moved: set[str | None] = set()
        for scope in before.keys() | now.keys() | (versions.keys() - {None}):
            was, part = before.get(scope), now.get(scope)
            if (
                was is None
                or part is None
                or part.file != was.file
                or part.fingerprint != was.fingerprint
                or versions.get(scope) != was.version
            ):
                moved.add(scope)
        if not moved:
            return frozenset()
        if self._tables[table].scope is None or None in before or None in now:
            return None
        return frozenset(scope for scope in moved if scope is not None)

    async def _swap_in_full(
        self,
        table: str,
        found: StagedFull,
        after: FullWait,
        *,
        entry: FullTable | None = None,
        states: frozenset[str] | None = None,
    ) -> tuple[bool, bool]:
        """as the owner (under the pass lock), make the full staged for ``table`` current, unless a reset heard since
        it was looked for replaced the bar it was judged against (:meth:`_reload_from_volume`).

        :param table: the table
        :ptype table: str
        :param found: the full staged
        :ptype found: StagedFull
        :param after: the wait the full was judged against
        :ptype after: FullWait
        :param entry: a lost log's recovered full's entry of the table (:meth:`_recovered_parts_moved`): the table's
            mark and every state's version are taken from it, though ``found`` staged only ``states`` (none: nothing
            staged, nothing applied); every other part is one the copy holds as it is. None: ``found`` is the whole
            table's
        :ptype entry: FullTable | None
        :param states: with ``entry``, the states staged; None for every one
        :ptype states: frozenset[str] | None
        :return: whether the full was applied, and whether the table no longer waits for a full
        :rtype: tuple[bool, bool]
        """
        # judged before the snapshot: what arrived while the full staged (a second reset, a newer bar)
        await self._drained()
        if self._states[table].full_after is not after:
            return self._stale_full(table, found)
        floor = found.marks[table] if entry is None else full_table_floor(table, entry)
        # what was heard of the table while it waited, the changes heard while the full staged among them: the owner's
        # alone while the lock is held (nothing drains but the owner), so the snapshot is still the table's head below
        snapshot = self._states[table].heard
        kept = await self._past_floor(self._tables[table], snapshot, floor, after)
        # judged with no await before the apply: what arrived while the change heard was judged
        await self._drained()
        if self._states[table].full_after is not after:
            return self._stale_full(table, found)
        # what the changes it held by file name (decision 58) are judged by: an epoch the full holds (by its floor, or
        # by each state's part) is let go unread at the put below; nothing is read here
        if entry is None:
            judged: Mapping[str | None, str] = found.versions[table]
        else:
            judged = frozen([(None, entry.version), *((part.scope, part.version) for part in entry.parts)])
        # nothing staged (a lost log's recovered full whose every part the copy holds): nothing applied, the copy
        # labelled again at the change it holds
        if found.changes or self._applied_mark is None:
            self._mark += 1
            mark = self._mark
            rows = await self._apply_staged(found.changes, mark=mark)
        else:
            rows, mark = 0, self._applied_mark
        # the reload's own bookkeeping, before anything that arrived during the apply is judged
        self._applied_mark = mark
        # where the data stands as the full says it for this floor, else withheld until read: never the floor
        # (GenerationMarks.adopt_full's why, cobalt dev 2026-12-16)
        self._registry.generation_marks.adopt_full(table, floor, _full_data(entry or found.entries.get(table), floor))
        self._current_marks = with_entry(self._current_marks, table, floor)
        if entry is None:
            self._state_versions = with_entry(self._state_versions, table, frozen(found.versions[table]))
            self._drift_rows_written(table, None)
            if table in found.entries:
                # the table whole from this full: what it covers by name is in the copy
                self._loaded_entries = with_entry(self._loaded_entries, table, found.entries[table])
        else:
            # every state as the full holds it: the parts staged loaded, every other one the copy held as it is
            versions: dict[str | None, str] = {None: entry.version}
            versions.update((part.scope, part.version) for part in entry.parts)
            self._state_versions = with_entry(self._state_versions, table, frozen(versions))
            self._drift_rows_written(table, None if states is None else frozenset(states))
            self._loaded_entries = with_entry(self._loaded_entries, table, entry)
        label = self._status.stamp
        self._stamp(mark, label, self._current_marks)
        self._full_wait_ended(table, snapshot, kept, floor, judged, after)
        self._rows_since_mark += rows
        self._status.applied += 1
        log.info(
            "a reset table was reloaded from the writer's full on the volume",
            extra={
                "extra_data": {
                    "table": table,
                    "why": after.why,
                    "manifest": found.manifest,
                    "rows": found.rows,
                    "mark": floor,
                    "heard_while_waiting": kept.num_rows,
                    "states_loaded": None if entry is None or states is None else len(states),
                }
            },
        )
        if label is not None:
            for listener in tuple(self._listeners):
                listener(label)
        # what arrived during the apply: a reset now sends the table waiting again, for a newer full
        await self._drained()
        return True, self._states[table].full_after is None

    def _full_wait_ended(
        self,
        table: str,
        snapshot: tuple[Any, ...],
        kept: Any,
        floor: str,
        judged: Mapping[str | None, str],
        after: FullWait,
    ) -> None:
        """as the owner (under the pass lock), end ``table``'s wait for the full it reloads from, in one record: what
        was heard while it waited, past the full (``kept``), with what was heard since ``snapshot`` after it, in order;
        the prefixes heard cleared at epochs the full does not hold; no full waited for; the changes held by file name
        the full holds let go unread, and the file waits it holds ended.

        :param table: the table
        :ptype table: str
        :param snapshot: the keys heard the judgment of ``kept`` read (the table's head then)
        :ptype snapshot: tuple[pyarrow.Table, ...]
        :param kept: the keys of ``snapshot`` at epochs the full does not hold (:meth:`_past_floor`)
        :ptype kept: pyarrow.Table
        :param floor: the full's floor of the table
        :ptype floor: str
        :param judged: what the changes held by file name are judged by (each state's version the full holds)
        :ptype judged: Mapping[str | None, str]
        :param after: the wait the full was judged against
        :ptype after: FullWait
        :return: nothing
        :rtype: None
        """
        held = split_generation_token(floor)
        state = self._states[table]
        since = state.heard[len(snapshot) :]
        cleared = tuple((epoch, prefixes) for epoch, prefixes in state.cleared if not _held_by_full(epoch, held, after))
        heard = (kept, *since) if kept.num_rows else since
        landed = self._files_landed(
            replace(state, cleared=cleared, full_after=None).heard_now(heard),
            floor=held,
            versions=judged,
            incarnation=after.incarnation,
            by_state=False,
        )
        self._put(table, landed)
        self._say_held(table)
        self._say_full_reach(table, None)
        for name, wait in tuple(state.file_waits.items()):
            if _held_by_full(wait.epoch, held, after):
                self._file_read(table, name, why=f"the full at {floor} holds epoch {wait.epoch}")
        self._say_waiting_for_full(table, None)

    async def _stand_landing(
        self,
        table: str,
        found: StagedFull,
        after: FullWait,
        groups: Mapping[str | None, StagedChange],
        *,
        recovered: frozenset[str] | None = None,
    ) -> tuple[bool, bool]:
        """as the owner (under the pass lock), take the full staged for ``table`` as a landing (:class:`_Landing`):
        judged as :meth:`_swap_in_full` judges it, the table's wait ends, but nothing is applied and no version shows
        the full. Each state lands in the pass that finds it quiet (:meth:`_landing_states`), in that pass's one
        version, with the changes the table heard after the full folded onto it (:meth:`fold_onto_staged_full`, set
        here a state at a time), every other table's keys of the state, and the state's label moved; until then the
        state is held in the label and in every table (:meth:`_landing_holds`). The copy's mark of the table, its
        states' versions and what its full covers are the full's only once its last state lands (:meth:`_landed`).

        **Why** (the owner's rulings of 2026-12-14): the swap published the full alone under the label from before
        it, so one label covered rows of two moments (the red proof's full case); and a landing that waited for the
        whole table to be quiet could wait as long as any one state kept changing. The table's log is walked from the
        full's floor from here, as after a swap, so the changes past the full are heard to fold.

        :param table: the table
        :ptype table: str
        :param found: the full staged (its changes are the groups')
        :ptype found: StagedFull
        :param after: the wait the full was judged against
        :ptype after: FullWait
        :param groups: each state's change, or the whole table's (None)
        :ptype groups: Mapping[str | None, StagedChange]
        :param recovered: a lost log's recovered full of which only these states' parts were staged (the groups'):
            ``found`` names every state's version and the floor of the full's entry (:attr:`_Landing.recovered`)
        :ptype recovered: frozenset[str] | None
        :return: whether it was taken, and whether the table no longer waits for a full
        :rtype: tuple[bool, bool]
        """
        await self._drained()
        if self._states[table].full_after is not after:
            return self._stale_full(table, found)
        floor = found.marks[table]
        snapshot = self._states[table].heard
        kept = await self._past_floor(self._tables[table], snapshot, floor, after)
        await self._drained()
        if self._states[table].full_after is not after:
            return self._stale_full(table, found)
        # the table's log is walked from the full's floor, as after a swap: what the full does not hold is heard. Where
        # the data stands as the full says it for this floor, else withheld until read (GenerationMarks.adopt_full)
        self._registry.generation_marks.adopt_full(table, floor, _full_data(found.entries.get(table), floor))
        self._full_wait_ended(table, snapshot, kept, floor, found.versions[table], after)
        whole = None in groups
        scopes = frozenset(scope for scope in (found.versions[table] if whole else groups) if scope is not None)
        # a landing of the table standing from before (some states' reload): the whole table's full lands over every
        # state of it, so its stages are let go, never applied
        await self._drop_landing(table)
        self._landings = with_entry(
            self._landings,
            table,
            _Landing(after, found, floor, frozen(groups), scopes, found.versions[table], recovered=recovered),
        )
        for scope, change in groups.items():
            assert change.rows is not None  # noqa: S101 -- a landing's group always stages the full's rows
            self.fold_onto_staged_full(table, change.rows, scope=scope)
        log.info(
            "a table's full is staged and judged; it lands state by state as passes find each state quiet",
            extra={
                "extra_data": {
                    "table": table,
                    "why": after.why,
                    "manifest": found.manifest,
                    "rows": found.rows,
                    "mark": floor,
                    "heard_while_waiting": kept.num_rows,
                    "states": None if whole else len(groups),
                }
            },
        )
        self._poked.set()
        # what arrived meanwhile: a reset sends the table waiting again, and its landing is let go at the next pass
        await self._drained()
        return True, self._states[table].full_after is None

    def _unlanded(self, *, landable: bool = False) -> frozenset[str]:
        """the states every landing holds until it lands (:attr:`_Landing.scopes`).

        :param landable: only those of a landing whose table waits for no full, which a pass may land: a landing of a
            table still waiting (some states' reload between its groups, or a table sent waiting again) lands in no
            pass, so its states stay held whole in every table while the pass takes its keys
        :ptype landable: bool
        :return: the scopes
        :rtype: frozenset[str]
        """
        return frozenset(
            chain.from_iterable(
                landing.scopes
                for table, landing in self._landings.items()
                if not landable or self._states[table].full_after is None
            )
        )

    def _landing_holds(self) -> frozenset[str]:
        """the states a landing holds back now, in the label and in every table (:meth:`_frozen_scopes`,
        :meth:`_waiting_scopes`): every state not yet landed, but those the pass under way may land
        (:attr:`_landing_now`). Their rows in the reloaded table are the copy's from before its full, so no other
        table's rows of them apply and the label keeps them at the epoch the copy holds them at.

        :return: the scopes
        :rtype: frozenset[str]
        """
        return self._unlanded() - self._landing_now if self._landings else frozenset()

    @asynccontextmanager
    async def _landing_pass(self) -> AsyncIterator[None]:
        """a pass's hold on :attr:`_landing_now`: whatever it set it to is let go when the pass ends, however it ends.

        :return: the pass's body
        :rtype: AsyncIterator[None]
        """
        try:
            yield
        finally:
            self._landing_now = frozenset()

    async def _drop_landing(self, table: str) -> _Landing | None:
        """as the owner (under the pass lock), drop ``table``'s landing: its stages dropped, never applied, its fold
        switch cleared. Nothing else is changed.

        :param table: the table
        :ptype table: str
        :return: the landing dropped; None when it had none
        :rtype: _Landing | None
        """
        landing = self._landings.get(table)
        if landing is None:
            return None
        self._landings = without_entry(self._landings, table)
        self.fold_onto_staged_full(table, None)
        await asyncio.to_thread(self._backend.drop_stage, *_change_stages(landing.groups.values()))
        return landing

    async def _let_landings_go(self, tables: Iterable[str], *, wait_again: bool) -> None:
        """as the owner (under the pass lock), let go of the landings of ``tables`` (:meth:`_drop_landing`), and have
        each table reload what had not landed: the table waits for the full of the states left (a reload of some
        states), or of the whole table, joined to the wait it holds now if any (:func:`_widened_wait`).
        ``wait_again``: a stage of it was lost (its rows are the copy's from before the full, so it is reloaded again,
        never shown part way); otherwise the table was sent waiting for another full meanwhile (a reset, a lost file)
        whose reload does not cover the states not yet landed until they join it.

        **Why** (order 5 of the label fix, 2026-12-14): a landing let go with the table waiting for another full
        trusted that full to reload it. A reset's does (the whole table); a lost file's, or a held cap's, reloads only
        its own states, so a state staged and not landed kept the copy's rows from before its own full for good.

        :param tables: the tables
        :ptype tables: Iterable[str]
        :param wait_again: whether a table that waits for nothing waits again
        :ptype wait_again: bool
        :return: nothing
        :rtype: None
        """
        for table in tuple(tables):
            landing = await self._drop_landing(table)
            if landing is None:
                continue
            log.warning(
                "a table's staged full was let go before every state landed; it is reloaded again",
                extra={"extra_data": {"table": table, "states_left": len(landing.groups), "waits_again": wait_again}},
            )
            waiting = self._states[table].full_after
            if waiting is None and not wait_again:
                continue
            self._set_full_after(table, _widened_wait(waiting, landing))
            self._look_for_full(table, "a staged reload was let go before every state landed")

    async def _let_waiting_landings_go(self) -> None:
        """as the owner (under the pass lock), let go of every landing whose table waits for a full that is not the
        one its own stand left standing (:attr:`_Landing.standing`: some states' reload between its groups), joining
        what had not landed to that wait (:meth:`_let_landings_go`).

        :return: nothing
        :rtype: None
        """
        await self._let_landings_go(
            [
                name
                for name, landing in self._landings.items()
                if self._states[name].full_after is not None and self._states[name].full_after is not landing.standing
            ],
            wait_again=False,
        )

    def _landing_states(
        self, first: Any, second: Any, excluded: frozenset[str], *, writing: bool
    ) -> dict[str, frozenset[str | None]]:
        """the states of each landing that land in this pass's version: every state not yet landed that the pass
        found quiet, by table. A state is mid-change, and stays staged under its old label for a later pass, when it is
        held (a write's, another table's wait, the bound's: ``excluded``), left out of this change (its keys moved
        under the stamp, :meth:`_still`), or moved between the pass's two stamp reads with nothing of it staged. A
        whole table's group lands only when nothing of the table is left unapplied and no write is in progress.

        :param first: what ``settled`` answered first
        :ptype first: Any
        :param second: what it answered after the stage
        :ptype second: Any
        :param excluded: the scopes held or left out of this change
        :ptype excluded: frozenset[str]
        :param writing: whether a write is in progress
        :ptype writing: bool
        :return: each table's states that land (None: its whole group)
        :rtype: dict[str, frozenset[str | None]]
        """
        before, after = _scoped(first), _scoped(second)
        moved = frozenset(
            scope
            for scope in self._unlanded()
            if before is not None and after is not None and before[0].get(scope) != after[0].get(scope)
        )
        out: dict[str, frozenset[str | None]] = {}  # function-local: read-only once returned
        for table, landing in self._landings.items():
            state = self._states[table]
            if state.full_after is not None:
                continue
            if None in landing.groups:
                quiet = (
                    not writing
                    and landing.scopes.isdisjoint(excluded | moved)
                    and not state.heard
                    and not state.files_heard
                    and not state.cleared
                    and not state.partitions
                    and table not in self._keeping
                )
                if quiet:
                    out[table] = frozenset({None})
                continue
            states = frozenset(scope for scope in landing.groups if scope not in excluded and scope not in moved)
            if states:
                out[table] = states
        return out

    def _landed(self, landed: Mapping[str, frozenset[str | None]]) -> None:
        """after the apply that landed them: each state landed leaves its landing, its fold switch cleared and its
        version the full's part's; once a table's last state lands, the table is the full's: its mark the full's floor,
        what the full covers the copy's, and its landing gone.

        :param landed: each table's states landed (:meth:`_landing_states`)
        :ptype landed: Mapping[str, frozenset[str | None]]
        :return: nothing
        :rtype: None
        """
        for table, states in landed.items():
            landing = self._landings[table]
            versions = landing.versions
            left = without_entries(landing.groups, states)
            for scope in states:
                self.fold_onto_staged_full(table, None, scope=scope)
            if left or landing.of_states:
                held = self._state_versions.get(table)
                if held is not None:
                    # each state landed at its part's version (a reload of some states names every state it staged)
                    landed_versions = {
                        scope: versions[scope] if scope in versions else versions[None] for scope in states
                    }
                    self._state_versions = with_entry(self._state_versions, table, with_entries(held, landed_versions))
                self._drift_rows_written(table, frozenset(states))
                if not left:
                    # some states' reload: the table's mark is not moved, and what the full covers by name is not the
                    # copy's (every state it did not reload is as the copy held it)
                    self._landings = without_entry(self._landings, table)
                    log.info(
                        "a table waiting for a covered or lost delta file, or past its held cap, had the last of its "
                        "states reloaded from the full land",
                        extra={
                            "extra_data": {
                                "table": table,
                                "why": landing.after.why,
                                "manifest": landing.found.manifest,
                                "states": len(states),
                            }
                        },
                    )
                    continue
                self._landings = with_entry(
                    self._landings,
                    table,
                    replace(
                        landing, groups=left, scopes=landing.scopes - frozenset(s for s in states if s is not None)
                    ),
                )
                continue
            self._landings = without_entry(self._landings, table)
            held = self._state_versions.get(table)
            if None in states or held is None:
                self._state_versions = with_entry(self._state_versions, table, frozen(versions))
            else:
                # the states landed before keep what their passes applied over the full (_hold_state_versions)
                last = {None: versions[None], **{scope: versions.get(scope, versions[None]) for scope in states}}
                if landing.recovered is not None:
                    # a recovered full's parts not moved: the copy holds them as the full does, at its versions
                    last.update(
                        (scope, version)
                        for scope, version in versions.items()
                        if scope is not None and scope not in landing.recovered
                    )
                self._state_versions = with_entry(self._state_versions, table, with_entries(held, last))
            self._drift_rows_written(table, None if landing.recovered is None else frozenset(states))
            entry = landing.found.entries.get(table)
            if entry is not None:
                self._loaded_entries = with_entry(self._loaded_entries, table, entry)
            self._current_marks = with_entry(self._current_marks, table, landing.floor)
            log.info(
                "a reset table was reloaded from the writer's full on the volume",
                extra={
                    "extra_data": {
                        "table": table,
                        "why": landing.after.why,
                        "manifest": landing.found.manifest,
                        "rows": landing.found.rows,
                        "mark": landing.floor,
                    }
                },
            )

    async def _swap_in_states(
        self, table: str, found: StagedFull, after: FullWait, states: frozenset[str]
    ) -> tuple[bool, bool, FullWait | None]:
        """as the owner (under the pass lock), make the full's parts of ``states`` staged for ``table`` current, and
        leave every other state as the copy holds it (decision 54 (c)): the wait was for covered or lost delta files
        whose records named complete every state their commits wrote, so these parts hold all of their changes.

        The table's mark is not moved: its other states are as the copy held them, and what it heard of them while it
        waited applies from their files as before. Of what it heard, the keys of a reloaded state at an epoch its part
        holds are dropped (:meth:`_past_states`), as are the prefixes heard cleared in them; the file waits the parts
        cover end (:meth:`_file_read`), so the next pass applies the rest. A prefix heard cleared whose state cannot be
        told sends the table waiting for the whole table's full instead (nothing applied).

        ``states`` may be one group of the states the wait reloads (:meth:`_reload_from_volume`): while states are left,
        the wait stands, narrowed to them (its :attr:`FullWait.scopes`), with the states swapped in so far and their
        parts' oldest version (:attr:`FullWait.reloaded`, :attr:`FullWait.reloaded_floor`), so no pass takes the table
        and the next group (or, past a failure, the next look) reloads only the states left. A file wait ends once every
        state its commit wrote is among those swapped in under the wait, at a version holding its epoch.

        :param table: the table
        :ptype table: str
        :param found: the states staged (:meth:`VolumeFulls.stage` with ``states``)
        :ptype found: StagedFull
        :param after: the wait the full was judged against
        :ptype after: FullWait
        :param states: the states staged
        :ptype states: frozenset[str]
        :return: whether the parts were applied, whether the table no longer waits for a full, and the wait this swap
            put for the states left (None: none left, or nothing applied). The drain that ends the swap may replace it,
            so the next group goes on only while it is the one standing (:meth:`_reload_from_volume`)
        :rtype: tuple[bool, bool, FullWait | None]
        """
        await self._drained()
        if self._states[table].full_after is not after:
            return (*self._stale_full(table, found), None)
        followed = self._tables[table]
        versions = found.versions[table]
        snapshot = self._states[table].heard
        kept = await self._past_states(followed, snapshot, versions, after.incarnation)
        await self._drained()
        if self._states[table].full_after is not after:
            return (*self._stale_full(table, found), None)
        cleared = _cleared_past_states(followed, self._states[table].cleared, versions, after.incarnation)
        if cleared is None:
            log.warning(
                "a copy's reload of some states was dropped, never applied: a load it heard cleared a prefix that names "
                "no state, so the table is reloaded whole",
                extra={"extra_data": {"table": table, "manifest": found.manifest, "states": len(states)}},
            )
            self._set_full_after(table, replace(after, scopes=None))
            self._say_short_of_full(table, "a prefix heard cleared names no state: the whole table's full is loaded")
            return False, False, None
        left = (_reload_states(followed, after.scopes) or frozenset()) - states
        # the last group: the changes it held by file name (decision 58) are judged by every state this wait reloaded,
        # each at its part's version (those of earlier groups as the copy holds them now); nothing read here
        before = self._state_versions.get(table) or frozen()
        judged = frozen(
            [*((scope, version) for scope, version in before.items() if scope in after.reloaded), *versions.items()]
        )
        self._mark += 1
        mark = self._mark
        rows = await self._apply_staged(found.changes, mark=mark)
        self._applied_mark = mark
        held = self._state_versions.get(table)
        if held is not None:
            # each reloaded state is at its part's version; every other state at the version it was
            self._state_versions = with_entry(self._state_versions, table, with_entries(held, versions))
        self._drift_rows_written(table, frozenset(states))
        label = self._status.stamp
        self._stamp(mark, label, self._current_marks)
        # the states swapped in under this wait so far, and the oldest version of their parts
        reloaded = after.reloaded | states
        oldest = found.marks[table] if not after.reloaded else _older_version(after.reloaded_floor, found.marks[table])
        # the wait stands, narrowed to the states left, until the last group lands; else no full is waited for
        standing = (
            replace(
                after,
                scopes=(after.scopes or frozenset()) - states,
                reloaded=reloaded,
                reloaded_floor=oldest,
            )
            if left
            else None
        )
        # one record: what was heard, less what the parts hold, the prefixes heard cleared past them, and the wait
        state = self._states[table]
        since = state.heard[len(snapshot) :]
        heard = (kept, *since) if kept.num_rows else since
        put = replace(state, cleared=cleared, full_after=standing).heard_now(heard)
        if standing is None:
            put = self._files_landed(put, floor=None, versions=judged, incarnation=after.incarnation, by_state=True)
        self._put(table, put)
        self._say_held(table)
        self._say_full_reach(table, standing)
        floor = split_generation_token(oldest) if oldest is not None else None
        for name, wait in tuple(state.file_waits.items()):
            # a wait ends only when the parts hold its epoch and it named every state its commit wrote among them
            reach = _reload_states(followed, _complete_states(followed, wait))
            if reach is not None and reach <= reloaded and _held_by_full(wait.epoch, floor, after):
                self._file_read(table, name, why=f"the full's parts of its states hold epoch {wait.epoch}")
        if standing is None:
            self._say_waiting_for_full(table, None)
        self._rows_since_mark += rows
        self._status.applied += 1
        log.info(
            "a table waiting for a covered or lost delta file had only its commit's states reloaded from the full",
            extra={
                "extra_data": {
                    "table": table,
                    "why": after.why,
                    "manifest": found.manifest,
                    "states": len(states),
                    "states_left": len(left),
                    "rows": found.rows,
                    "mark": found.marks[table],
                    "heard_while_waiting": kept.num_rows,
                }
            },
        )
        if label is not None:
            for listener in tuple(self._listeners):
                listener(label)
        await self._drained()
        return True, self._states[table].full_after is None, standing

    async def _stage_states(
        self, table: str, one: VolumeFulls, manifest: FullManifest | None, states: frozenset[str]
    ) -> tuple[StagedFull | FullAbsent, Mapping[str | None, StagedChange]]:
        """the full's parts of ``states`` staged a state at a time, each in stages of its own (:meth:`VolumeFulls.stage`
        of that state alone, its copy's rows leaving by the key's leading state column where the key leads with it):
        a reload of some states that lands by state (:meth:`_stand_states`). Each part is read once. Each stage is
        named by this copy's count of such stages (:attr:`_states_staged`), never by a state's place in the group, so
        no group names a stage an earlier one of the table still holds.

        :param table: the table
        :ptype table: str
        :param one: the volume's fulls, of this table alone
        :ptype one: VolumeFulls
        :param manifest: the manifest found; None reads the current one
        :ptype manifest: FullManifest | None
        :param states: the states
        :ptype states: frozenset[str]
        :return: the states staged (their versions, their oldest as the floor, every state's change), and each state's
            change; or why nothing was
        :rtype: tuple[StagedFull | FullAbsent, Mapping[str | None, StagedChange]]
        :raises StatesNotSplitError: when the full is not split by state (nothing is left staged)
        """
        # function-local, read-only once returned: each state's change, and the states' versions
        groups: dict[str | None, StagedChange] = {}
        versions: dict[str | None, str] = {}
        floor: str | None = None
        rows = 0
        name = manifest.name if manifest is not None else ""
        try:
            for scope in sorted(states):
                self._states_staged += 1
                staged = await one.stage(
                    self._backend,
                    manifest=manifest,
                    stage_name=_states_stage_name(self._states_staged),
                    states=frozenset({scope}),
                    reads=self._copy,
                    whole_kind="recovery",
                    by_prefix=True,
                )
                if isinstance(staged, FullAbsent):
                    await asyncio.to_thread(self._backend.drop_stage, *_change_stages(groups.values()))
                    return staged, frozen()
                (change,) = staged.changes
                groups[scope] = change
                versions.update(staged.versions[table])
                mark = staged.marks[table]
                floor = mark if floor is None else (_older_version(floor, mark) or floor)
                rows += staged.rows
                name = staged.manifest
        except BaseException:
            await asyncio.to_thread(self._backend.drop_stage, *_change_stages(groups.values()))
            raise
        assert floor is not None  # noqa: S101 -- a reload of some states names at least one (_reload_states)
        found = StagedFull(
            manifest=name,
            versions={table: versions},
            marks={table: floor},
            changes=list(groups.values()),
            rows=rows,
        )
        return found, frozen(groups)

    async def _stand_some(
        self,
        table: str,
        found: StagedFull,
        after: FullWait,
        states: frozenset[str],
        groups: Mapping[str | None, StagedChange],
        recovered: FullTable | None,
    ) -> tuple[bool, bool, FullWait | None]:
        """as the owner (under the pass lock), take some states' parts staged for ``table`` as a landing: a reload of
        some states (:meth:`_stand_states`), or the parts a lost log's recovered full moved (``recovered``): judged as
        the whole recovered full, its mark and every state's version the full's once the last lands, as the swap took
        them (:meth:`_stand_landing`, counted as the reload it is, :meth:`_count_recovered`).

        :param table: the table
        :ptype table: str
        :param found: the states staged (:meth:`_stage_states`, or one stage of them on the worker backend)
        :ptype found: StagedFull
        :param after: the wait the full was judged against
        :ptype after: FullWait
        :param states: the states staged
        :ptype states: frozenset[str]
        :param groups: each state's change
        :ptype groups: Mapping[str | None, StagedChange]
        :param recovered: the recovered full's entry of the table; None for a reload of some states
        :ptype recovered: FullTable | None
        :return: as :meth:`_stand_states`
        :rtype: tuple[bool, bool, FullWait | None]
        """
        if recovered is None:
            return await self._stand_states(table, found, after, states, groups)
        versions: dict[str | None, str] = {None: recovered.version}  # function-local, read-only once frozen
        versions.update((part.scope, part.version) for part in recovered.parts)
        whole = StagedFull(
            manifest=found.manifest,
            versions={table: frozen(versions)},
            marks={table: full_table_floor(table, recovered)},
            changes=found.changes,
            rows=found.rows,
            entries=frozen({table: recovered}),
        )
        taken, done = await self._stand_landing(table, whole, after, groups, recovered=states)
        if taken:
            self._count_recovered(table, recovered, states, after)
        return taken, done, None

    async def _stand_states(
        self,
        table: str,
        found: StagedFull,
        after: FullWait,
        states: frozenset[str],
        groups: Mapping[str | None, StagedChange],
    ) -> tuple[bool, bool, FullWait | None]:
        """as the owner (under the pass lock), take the full's parts of ``states`` staged for ``table`` as a landing
        of some states (:class:`_Landing`, ``of_states``): judged as :meth:`_swap_in_states` judges them, and the
        table's wait narrowed or ended as it narrows or ends it, but nothing is applied and no version shows the
        parts. Each state lands in the pass that finds it quiet (:meth:`_landing_states`), in that pass's one version,
        with the table's later changes of it folded on (:meth:`fold_onto_staged_full`), every other table's held keys
        of it and its label moved; until then it is held in the label and in every table.

        As :meth:`_swap_in_states`: the table's mark is not moved; of what it heard, the keys of a reloaded state at an
        epoch its part holds are dropped (:meth:`_past_states`), as are the prefixes heard cleared in them; the file
        waits the parts cover end; a prefix heard cleared naming no state sends the table waiting for the whole table's
        full instead. ``states`` may be one group of the states the wait reloads: the wait stands narrowed to the states
        left, and the next group's stand joins this landing (:attr:`_Landing.standing`). The table lands only once its
        wait has ended: no pass takes anything of a table that waits, so its later changes could not fold on.

        **Why** (the owner's rulings of 2026-12-14, order 5): the swap applied the parts alone, under the label as it
        stood, while every other table's rows of those states were held back: one label over rows of two moments.

        :param table: the table
        :ptype table: str
        :param found: the states staged (:meth:`_stage_states`)
        :ptype found: StagedFull
        :param after: the wait the full was judged against
        :ptype after: FullWait
        :param states: the states staged
        :ptype states: frozenset[str]
        :param groups: each state's change
        :ptype groups: Mapping[str | None, StagedChange]
        :return: whether the parts were taken, whether the table no longer waits for a full, and the wait this stand
            put for the states left (None: none left, or nothing taken)
        :rtype: tuple[bool, bool, FullWait | None]
        """
        await self._drained()
        if self._states[table].full_after is not after:
            return (*self._stale_full(table, found), None)
        landing = self._landings.get(table)
        if landing is not None and landing.standing is not after:
            # a landing of another wait the table no longer waits for: let go, its states joined to the wait (which
            # then is not the one these parts were judged against: they are staged again with them)
            await self._let_landings_go([table], wait_again=False)
            return (*self._stale_full(table, found), None)
        followed = self._tables[table]
        versions = found.versions[table]
        snapshot = self._states[table].heard
        kept = await self._past_states(followed, snapshot, versions, after.incarnation)
        await self._drained()
        if self._states[table].full_after is not after:
            return (*self._stale_full(table, found), None)
        cleared = _cleared_past_states(followed, self._states[table].cleared, versions, after.incarnation)
        if cleared is None:
            log.warning(
                "a copy's reload of some states was dropped, never applied: a load it heard cleared a prefix that names "
                "no state, so the table is reloaded whole",
                extra={"extra_data": {"table": table, "manifest": found.manifest, "states": len(states)}},
            )
            # any landing of this wait's earlier groups is let go at the next pass: the table waits for another full
            self._set_full_after(table, replace(after, scopes=None))
            self._say_short_of_full(table, "a prefix heard cleared names no state: the whole table's full is loaded")
            return False, False, None
        left = (_reload_states(followed, after.scopes) or frozenset()) - states
        # the last group: the changes it held by file name (decision 58) are judged by every state this wait reloaded,
        # each at its part's version (those of earlier groups as their landing holds them); nothing read here
        before = landing.versions if landing is not None else (self._state_versions.get(table) or frozen())
        judged = frozen(
            [*((scope, version) for scope, version in before.items() if scope in after.reloaded), *versions.items()]
        )
        # the states taken under this wait so far, and the oldest version of their parts
        reloaded = after.reloaded | states
        oldest = found.marks[table] if not after.reloaded else _older_version(after.reloaded_floor, found.marks[table])
        standing = (
            replace(after, scopes=(after.scopes or frozenset()) - states, reloaded=reloaded, reloaded_floor=oldest)
            if left
            else None
        )
        # one record: what was heard, less what the parts hold, the prefixes heard cleared past them, and the wait
        state = self._states[table]
        since = state.heard[len(snapshot) :]
        heard = (kept, *since) if kept.num_rows else since
        put = replace(state, cleared=cleared, full_after=standing).heard_now(heard)
        if standing is None:
            put = self._files_landed(put, floor=None, versions=judged, incarnation=after.incarnation, by_state=True)
        self._put(table, put)
        self._say_held(table)
        self._say_full_reach(table, standing)
        floor = split_generation_token(oldest) if oldest is not None else None
        for name, wait in tuple(state.file_waits.items()):
            # a wait ends only when the parts hold its epoch and it named every state its commit wrote among them
            reach = _reload_states(followed, _complete_states(followed, wait))
            if reach is not None and reach <= reloaded and _held_by_full(wait.epoch, floor, after):
                self._file_read(table, name, why=f"the full's parts of its states hold epoch {wait.epoch}")
        if standing is None:
            self._say_waiting_for_full(table, None)
        # the landing: this group's states joined to the earlier groups' of the same wait
        earlier = landing.groups if landing is not None else frozen()
        replaced = [change for scope, change in earlier.items() if scope in groups]
        if replaced:
            await asyncio.to_thread(self._backend.drop_stage, *_change_stages(replaced))
        self._landings = with_entry(
            self._landings,
            table,
            _Landing(
                after=landing.after if landing is not None else after,
                found=found,
                floor=found.marks[table],
                groups=with_entries(earlier, groups),
                scopes=(landing.scopes if landing is not None else frozenset()) | states,
                versions=with_entries(landing.versions, versions) if landing is not None else frozen(versions),
                of_states=True,
                standing=standing,
            ),
        )
        for scope, change in groups.items():
            assert change.rows is not None  # noqa: S101 -- a state's change always stages its part's rows
            self.fold_onto_staged_full(table, change.rows, scope=scope)
        log.info(
            "a table waiting for a covered or lost delta file, or past its held cap, had its states' parts staged and "
            "judged; each lands as a pass finds it quiet",
            extra={
                "extra_data": {
                    "table": table,
                    "why": after.why,
                    "manifest": found.manifest,
                    "states": len(states),
                    "states_left": len(left),
                    "rows": found.rows,
                    "mark": found.marks[table],
                    "heard_while_waiting": kept.num_rows,
                }
            },
        )
        self._poked.set()
        # what arrived meanwhile: a reset sends the table waiting again, and the landing is let go at the next pass
        await self._drained()
        return True, self._states[table].full_after is None, standing

    def _reloaded_nothing(self, table: str) -> None:
        """as the owner (under the pass lock), end ``table``'s wait for a full whose states are known and none
        (:func:`_reload_states` empty): nothing is read off the volume or applied, and the table's mark does not move.
        What it heard while it waited applies from its files as before. Why (2026-12-03): such a wait
        reloaded the whole table. What it held by file name stays held, nothing judged held (decision 58).

        :param table: the table
        :ptype table: str
        :return: nothing
        :rtype: None
        """
        state = replace(self._states[table], full_after=None)
        self._put(table, self._files_landed(state, floor=None, versions=None, incarnation=None, by_state=False))
        self._say_held(table)
        self._say_full_reach(table, None)
        self._say_waiting_for_full(table, None)
        log.info(
            "a table's wait for a full whose states are known and none ended: nothing reloaded",
            extra={"extra_data": {"table": table}},
        )
        self._poked.set()

    def _stale_full(self, table: str, found: StagedFull) -> tuple[bool, bool]:
        """a full staged for ``table`` that a reset heard since replaced: never applied (its stage is dropped by
        :meth:`_reload_from_volume`), and the table waits for a newer one.

        :param table: the table
        :ptype table: str
        :param found: the full staged
        :ptype found: StagedFull
        :return: as :meth:`_swap_in_full`: not applied, and whether the table no longer waits
        :rtype: tuple[bool, bool]
        """
        log.info(
            "a full staged for a reset table was dropped, never applied: the table was reset again meanwhile",
            extra={"extra_data": {"table": table, "manifest": found.manifest}},
        )
        if table not in self._status.waiting_for_full:
            self._say_short_of_full(table, "the table was reset again while its full loaded")
        return False, self._states[table].full_after is None

    def _wait_for_file(
        self,
        table: str,
        file: str,
        epoch: str,
        why: str,
        *,
        reach: str,
        watch: bool = True,
        scopes: frozenset[str] | None = None,
        prefixes: tuple[Mapping[str, str], ...] = (),
        intent: bool = False,
    ) -> None:
        """hold ``table`` until ``file`` reads (the owner's): nothing of it is staged or applied meanwhile, and nothing
        read from L3 (decision 29). A load's wait whose record names the states it writes holds only those states'
        changes (:meth:`_light_holds`); every other state's keep applying. The writer is asked once to recreate it, and it is looked for again when the writer
        answers and every ``file_poll_seconds`` (:meth:`_await_files`); every other table is followed as before.

        :param table: the table
        :ptype table: str
        :param file: the file's name, as the epoch's record names it
        :ptype file: str
        :param epoch: the epoch
        :ptype epoch: str
        :param why: ``file_missing`` or ``file_unreadable``
        :ptype why: str
        :param reach: what the file brings once read (:class:`_FileWait`)
        :ptype reach: str
        :param watch: whether the file is looked for (False: the table waits for the writer's recovery full)
        :ptype watch: bool
        :param scopes: the scopes the record names its commit touched (:attr:`_FileWait.scopes`); None when it names none
        :ptype scopes: frozenset[str] | None
        :param prefixes: the key prefixes a load's or a clear's record names (:attr:`_FileWait.prefixes`)
        :ptype prefixes: tuple[Mapping[str, str], ...]
        :param intent: the wait is on a load's intent record (:attr:`_FileWait.intent`): said at INFO as a running
            load's, never a failure; handled exactly as any wait
        :ptype intent: bool
        :return: nothing
        :rtype: None
        """
        state = self._states[table]
        waits = state.file_waits
        had = waits.get(file)
        if had is not None and not (why == "file_unconfirmed" and had.epoch != epoch):
            return
        # a later record naming the same file unconfirmed (the hub's own record of a load it answered failed, after
        # its intent record) supersedes the wait: the file is waited for, and asked after, at that record's epoch
        wait = _FileWait(
            epoch=epoch,
            file=file,
            why=why,
            reach=reach,
            watch=watch,
            scopes=scopes,
            prefixes=prefixes,
            intent=intent,
        )
        # what the table holds back changed: the keys parked for the waits before are judged again (_take)
        self._put(table, replace(state, file_waits=with_entry(waits, file, wait), parked=None))
        _FILE_WAITS.labels(table=table, why=why).inc()
        said = {"table": table, "file": file, "epoch": epoch, "why": why, "reach": reach}
        if intent:
            # a load's intent record: its load may still run, and its own confirming record ends this wait (dev,
            # 2026-12-14: 54 such waits, each ended by that record, median 0.21 s, longest 5.8 s, all at WARNING)
            log.info(
                "a copy follower's table holds a running load's states until its confirming record or the writer's "
                "answer: nothing is read from L3; every other table is followed meanwhile",
                extra={"extra_data": said},
            )
        else:
            log.warning(
                "a copy follower's table waits for a delta file: its changes are held, nothing is read from L3, and the "
                "writer is asked to recreate it; every other table is followed meanwhile",
                extra={"extra_data": said},
            )
        self._say_file_waits(table)
        task = self._file_tasks.get(table)
        if task is None or task.done():
            self._file_tasks = with_entry(
                self._file_tasks,
                table,
                asyncio.get_running_loop().create_task(
                    self._await_files(table), name=f"copy follower wait for {table}'s delta file"
                ),
            )

    def _say_file_waits(self, table: str) -> None:
        waits = self._states[table].file_waits
        if waits:
            said = with_entry(self._status.waiting_for_file, table, "; ".join(wait.say() for wait in waits.values()))
        else:
            said = without_entry(self._status.waiting_for_file, table)
        self._status.waiting_for_file = said

    def _say_waiting_for_full(self, table: str, why: str | None) -> None:
        """say in the status why ``table`` still waits for a full; None: it waits no more.

        :param table: the table
        :ptype table: str
        :param why: why it waits, or None
        :ptype why: str | None
        :return: nothing
        :rtype: None
        """
        waiting = self._status.waiting_for_full
        self._status.waiting_for_full = (
            without_entry(waiting, table) if why is None else with_entry(waiting, table, why)
        )

    def _say_short_of_full(self, table: str, short: str) -> None:
        """say in the status that ``table`` still waits for a full, and why the last look found none, after what it
        waits for (its :attr:`FullWait.why`: ``reset``, ``file_covered``, ``file_lost``, ...).

        Why the wait's own why leads every look's text: the status is a level, read at any moment, not an edge. The
        look replaced the wait's why with its own (``no full on the volume``) one poll after the wait began, so an
        owner (and a test) reading it a poll late never learned the table waits for a covered file, only that no full
        was there (test_lost_files_of_commits_too_big_to_list_carry_their_states_to_the_full_the_table_waits_for: 8
        of 54 runs on the pool, 2026-11-25, each a read past the 10 ms poll under load).

        :param table: the table
        :ptype table: str
        :param short: why the last look found no full it could reload from
        :ptype short: str
        :return: nothing
        :rtype: None
        """
        after = self._states[table].full_after
        self._say_waiting_for_full(table, short if after is None else f"{after.why}: {short}")

    def _stamp(
        self,
        mark: int,
        label: Any,
        marks: Mapping[str, str | None],
        labelled: Mapping[str, str | None] | None = None,
    ) -> None:
        """record the stamp and epoch marks of the change at ``mark``, keeping the newest :data:`_STAMPS_KEPT`.

        :param mark: the change's mark
        :ptype mark: int
        :param label: the writer's stamp it holds
        :ptype label: Any
        :param marks: each table's epoch mark it holds
        :ptype marks: Mapping[str, str | None]
        :param labelled: each table's mark the label holds at (:meth:`_marks_labelled`); None for ``marks`` (a change
            no pass labelled: a reload, a start)
        :ptype labelled: Mapping[str, str | None] | None
        :return: nothing
        :rtype: None
        """
        held = frozen(marks)
        stamps = with_entry(self._stamps, mark, (label, held, held if labelled is None else frozen(labelled)))
        if len(stamps) > _STAMPS_KEPT:
            stamps = frozen(sorted(stamps.items())[len(stamps) - _STAMPS_KEPT :])
        self._stamps = stamps

    def _queue_partition(self, table: str, partition: Mapping[str, str]) -> None:
        """queue a load's partition of ``table`` to read, once.

        :param table: the table
        :ptype table: str
        :param partition: the columns its rows hold and their values
        :ptype partition: Mapping[str, str]
        :return: nothing
        :rtype: None
        """
        state = self._states[table]
        if partition not in state.partitions:
            self._put(table, replace(state, partitions=(*state.partitions, frozen(partition))))

    async def _await_files(self, table: str) -> None:
        """look for each file ``table`` waits for until every one reads, asking the writer once for each. The look
        reads the volume and asks the writer from a snapshot of the waits; every judgment of what it found is the
        owner's (:meth:`_file_looked`), and a wait ended or replaced meanwhile discards it.

        :param table: the table
        :ptype table: str
        :return: nothing
        :rtype: None
        """

        async def looked() -> bool:
            # a look at each file; once the writer answered, the files are read again at once, else at the next poll
            while True:
                async with self._lock:
                    await self._drained()
                    waits = tuple(self._states[table].file_waits.values())
                if not waits or self._status.phase is FollowerPhase.STOPPED:
                    return True
                answered = False
                for wait in waits:
                    reach: _WaitedReach | None = None
                    why = wait.why
                    if wait.watch and (wait.why not in _READ_ONCE_ANSWERED or wait.answer in _ANSWERED):
                        # a file that reads and lacks a key is read again only once the writer answered for it
                        reach, why = await self._look_for(table, wait)
                    answer = wait.answer
                    judged_to = wait.judged_to
                    asked = (
                        reach is None
                        and self._recreate is not None
                        and wait.answer not in _ANSWERED
                        and time.monotonic() >= wait.ask_after
                    )
                    if asked:
                        answer = await self._ask(table, wait)
                    if reach is None and wait.why == UNCONFIRMED_FILE_WAIT and answer in _NO_WRITER_ANSWERS:
                        # no writer confirms it: judged here, from the full loaded and the log, never L3
                        judged, judged_to = await self._confirmed_here(table, wait)
                        if judged:
                            answer = _SUPERSEDED
                    async with self._lock:
                        await self._drained()
                        answered = (
                            self._file_looked(table, wait, reach, why, answer, judged_to, asked_now=asked) or answered
                        )
                if not answered:
                    return False

        # the platform's never-give-up loop (threetears.observe), at the file poll's own pace
        await retry_until_done(looked, first_delay=self._file_poll_seconds, max_delay=self._file_poll_seconds)

    def _file_looked(
        self,
        table: str,
        wait: _FileWait,
        reach: _WaitedReach | None,
        why: str,
        answer: str | None,
        judged_to: str | None = None,
        *,
        asked_now: bool = False,
    ) -> bool:
        """what a look at a waited-for file found, judged by the owner: discarded when the wait was ended or replaced
        meanwhile (a reset's full replaced the table), else the file's reach heard and the wait ended, or the wait
        replaced with what was found.

        :param table: the table
        :ptype table: str
        :param wait: the wait looked at
        :ptype wait: _FileWait
        :param reach: what the file reaches; None while it is missing or unreadable
        :ptype reach: _WaitedReach | None
        :param why: why it is waited for now
        :ptype why: str
        :param answer: the writer's answer now (``superseded`` too when judged here, :meth:`_confirmed_here`)
        :ptype answer: str | None
        :param judged_to: the head of the log a load's unconfirmed file was judged to here, if it was
        :ptype judged_to: str | None
        :param asked_now: whether this look asked the writer (``answer`` is its answer)
        :ptype asked_now: bool
        :return: whether the writer answered this look so that the files are read again at once
        :rtype: bool
        """
        waits = self._states[table].file_waits
        if waits.get(wait.file) is not wait:
            return False  # ended or replaced meanwhile: a stale look, discarded
        if answer == _SUPERSEDED and reach is None:
            # a load's intent record a later record names the same file in: nothing of it is heard here, the later
            # record applies the file once
            self._file_read(table, wait.file, why="a later record of the table names the file")
            return False
        if reach is not None:
            self._hear_file(table, wait, reach)
            self._file_read(table, wait.file, why="the file reads")
            return False
        asked = answer != wait.answer
        new = replace(wait, why=why, answer=answer, judged_to=judged_to if judged_to is not None else wait.judged_to)
        if asked_now and answer in _NO_WRITER_ANSWERS:
            # asked again only after a wait doubling with each such answer in a row. Why (2026-12-03): with no
            # writer, or a writer whose recreation failed (its read of the file's keys from L3, done again on each
            # ask), every copy asked again at every file poll (5 s), for as long as the wait lasted
            pause = min(max(self._file_poll_seconds, self._retry_waits[1]), self._file_poll_seconds * 2**wait.asks)
            new = replace(new, asks=wait.asks + 1, ask_after=time.monotonic() + pause)
        answered = asked and new.watch and answer in _ANSWERED
        recovering = new.watch or new.why == "record_missing"
        covered = answer == "covered"
        if (
            asked
            and (recovering or covered)
            and answer in ("recovering", "covered")
            and self._fulls is not None
            and table in self._fulls.tables
        ):
            # the writer recovers the table (decision 28: a commit too big to list, its keys only in the file, or a
            # record the log lost), or the file is gone because the current full covers it (decision 54: a fold that
            # deletes took it): the file never comes, a full at or past its epoch holds its change. Never L3
            new = replace(new, watch=False)
            self._put(table, replace(self._states[table], file_waits=with_entry(waits, wait.file, new)))
            # the states the full reloads: those the record names complete, or a load's or a clear's, the states its
            # prefixes name (every row its change wrote). Why (2026-12-03): a load's or a clear's record
            # names no scopes, so its covered or lost file reloaded the whole table from the full
            self._wait_for_reload(
                table,
                "file_covered" if covered else "file_lost",
                wait.epoch,
                keep=True,
                scopes=_complete_states(self._tables[table], wait),
            )
        else:
            self._put(table, replace(self._states[table], file_waits=with_entry(waits, wait.file, new)))
        self._say_file_waits(table)
        return answered

    def _covered_here(self, table: str, file: str) -> bool:
        """whether the full this copy loaded ``table`` whole from covers ``file`` by name (decision 53): its change is
        in the copy already.

        :param table: the table
        :ptype table: str
        :param file: the delta file, under the root
        :ptype file: str
        :return: whether it is covered
        :rtype: bool
        """
        entry = self._loaded_entries.get(table)
        return entry is not None and entry.covers(file)

    async def _confirmed_here(self, table: str, wait: _FileWait) -> tuple[bool, str | None]:
        """judge a load's unconfirmed file with no writer to ask (0.96.2): it needs no confirmation when the full the
        copy loaded covers it (:meth:`_covered_here`), or when a later record of the table names the same file (the
        writer's own rule, :func:`~threetears.core.collections.epoch_change.names_file_after`: that record alone applies
        it). Read from the epoch log (NATS) from the wait's epoch to the head, once a head; never L3. A load that may
        have failed part way, named by no later record, still waits for a writer to confirm it (ruling C of
        2026-11-23).

        :param table: the table
        :ptype table: str
        :param wait: the wait, for a load's unconfirmed file
        :ptype wait: _FileWait
        :return: whether it needs no confirmation; and the head judged to (None when the log was not walked)
        :rtype: tuple[bool, str | None]
        """
        if self._covered_here(table, wait.file):
            return True, wait.judged_to
        if self._changes is None:
            return False, wait.judged_to
        try:
            head = await self._generation(table)
            if head is None or head == wait.epoch or head == wait.judged_to:
                return False, wait.judged_to
            walk = await self._changes.changes_after(table, wait.epoch, head)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - judged again at the next look, said
            contain(exc, log=log, what="a copy could not walk the log for a load's unconfirmed file; it looks again")
            return False, wait.judged_to
        if names_file_after(walk.changes, wait.file, wait.epoch):
            log.warning(
                "no writer answered for a load's unconfirmed file, and a later record of the table names it: that "
                "record alone applies it",
                extra={"extra_data": {"table": table, "file": wait.file, "epoch": wait.epoch}},
            )
            return True, head
        return False, head

    async def _look_for(self, table: str, wait: _FileWait) -> tuple[_WaitedReach | None, str]:
        """read a waited-for file off the volume on a thread: its checksum over every byte, its key columns decoded, and
        the keys it names as Arrow text, each once in the order first written.

        Why not the whole file: the wait needs only what the file reaches (its keys and the prefixes it clears); the
        pass that applies it reads it whole, validated, as Arrow (:meth:`_merge_from_files`). Turning its rows into
        Python here cost the loop a key at a time (337,000 keys for a commit too big to list, 2026-11-23 audit).

        :param table: the table
        :ptype table: str
        :param wait: the wait
        :ptype wait: _FileWait
        :return: what the file reaches, or None while it is still missing or unreadable; and why it is waited for
        :rtype: tuple[_WaitedReach | None, str]
        """
        root = delta_files_root()
        if root is None:
            return None, wait.why
        try:
            prefixes, keys = await asyncio.to_thread(_waited_reach, root / wait.file, table)
        except FileNotFoundError:
            return None, "file_missing"  # NOSILENT: the wait goes on, said in the status
        except DeltaFileUnreadableError:
            return None, "file_unreadable"  # NOSILENT: the wait goes on, said in the status
        except OSError as exc:
            # the volume itself failed the read (an errno): looked for again at the next poll
            contain(exc, log=log, what="a copy follower could not read a delta file it waits for; it looks again")
            return None, wait.why
        # the keys spelled as the batch heard in the worker process: on the loop a 200,000-key file held one turn
        # 11.1 ms (the pool host brooks-14th-mbp, 2026-11-25)
        [heard] = await self._heard_batches(self._tables[table], [(keys, wait.epoch)])
        # the states those keys name, found in the worker process as a keys message's are (:meth:`_named_ahead`): on
        # the loop the states of a 200,000-key file held one turn 9.5 ms of the 10 ms bar (the pool host brooks-nas,
        # 2026-12-24)
        scopes: tuple[str, ...] | None = None
        if heard.num_rows >= INLINE_KEYS and self._named_by_file(table):
            followed = self._tables[table]
            assert followed.scope is not None and followed.scope_in_key is not None  # noqa: S101 -- _named_by_file's
            blob = await asyncio.to_thread(_column_ipc, [heard], followed.key[followed.scope_in_key])
            scopes = tuple(await self._workers.run(heard_scopes_job, followed.scope[1], blob))
        return _WaitedReach(prefixes=prefixes, keys=keys, heard=heard, scopes=scopes), wait.why

    async def _ask(self, table: str, wait: _FileWait) -> str:
        """ask the writer once to recreate a waited-for file; counted by outcome.

        :param table: the table
        :ptype table: str
        :param wait: the wait
        :ptype wait: _FileWait
        :return: the writer's answer (:class:`FileRecreate`)
        :rtype: str
        """
        assert self._recreate is not None  # noqa: S101 -- the caller's condition
        try:
            answer = await self._recreate(table, wait.file, wait.epoch)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a requester that raised is asked again at the next poll, said
            contain(exc, log=log, what="a copy follower's request to recreate a delta file failed; it asks again")
            answer = "failed"
        _RECREATE_ASKS.labels(table=table, outcome=recreate_answer(answer).outcome.value).inc()
        said = {"table": table, "file": wait.file, "epoch": wait.epoch, "answer": answer}
        if wait.intent and answer in (_PENDING, _SUPERSEDED):
            # a load's intent: the writer says its load still runs (pending) or its own record names the file
            # (superseded); nothing failed. Every other answer, and every other wait's, keeps the WARNING
            log.info("a copy follower asked the writer about a running load's delta file", extra={"extra_data": said})
        else:
            log.warning("a copy follower asked the writer to recreate a delta file", extra={"extra_data": said})
        return answer

    def _hear_file(self, table: str, wait: _FileWait, reach: _WaitedReach) -> None:
        """a waited-for load's, clear's or commit too big to list's file reads (the owner's): its prefixes and keys are
        heard at its epoch, as the registry would have told them, while the table still waits (no pass stages any of
        it until all are heard). A keyed epoch's keys were held pending already.

        Why one batch: a commit too big to list names hundreds of thousands of keys (337,000 in the 2026-11-23 audit);
        heard a key at a time they cost the loop a key each and left the collector a tuple a key to walk (decision
        35). The file's keys, read as Arrow on a thread, are kept as the one batch they are.

        :param table: the table
        :ptype table: str
        :param wait: its wait
        :ptype wait: _FileWait
        :param reach: what the file reaches (:meth:`_look_for`)
        :ptype reach: _WaitedReach
        :return: nothing
        :rtype: None
        """
        if wait.reach not in ("prefixes", "keys_unknown"):
            return
        if reach.prefixes:
            self._clear_heard(table, wait.epoch, reach.prefixes)
        # the file's own keys: what the wait was for, never counted as held past it; the file's version kept with them
        self._hear(
            table,
            reach.heard,
            held=False,
            epoch=wait.epoch,
            scopes=reach.scopes,
            version=delta_file_version(wait.file),
        )

    def _file_read(self, table: str, name: str, *, why: str) -> None:
        """a waited-for file reads (its reach heard first, :meth:`_hear_file`), or a full now holds its epoch: it is no
        longer waited for. Once the table waits for no file, its held changes are applied in order by the next pass.

        :param table: the table
        :ptype table: str
        :param name: the file
        :ptype name: str
        :param why: why the wait ends, for the log
        :ptype why: str
        :return: nothing
        :rtype: None
        """
        state = self._states[table]
        wait = state.file_waits.get(name)
        if wait is None:
            return
        waits = without_entry(state.file_waits, name)
        # what the table holds back changed: the keys parked for the waits are judged again (_take)
        state = replace(state, file_waits=waits, parked=None)
        # an epoch held by file name whose file a pass could not have (decision 58) stays held: the next pass reads
        # its file (:meth:`_take_held_files`), or a full that holds it let it go when it landed
        self._put(table, state)
        if not waits:
            self._end_held_count(table)
        self._say_held(table)
        self._say_file_waits(table)
        log.warning(
            "a copy follower's table no longer waits for a delta file; its held changes apply",
            extra={"extra_data": {"table": table, "file": name, "epoch": wait.epoch, "why": why}},
        )
        self._poked.set()

    def _end_file_waits(self, table: str, why: str) -> None:
        """stop waiting for every file of ``table``: what replaces the table holds them (a reset's full, a whole read).

        :param table: the table
        :ptype table: str
        :param why: for the log
        :ptype why: str
        :return: nothing
        :rtype: None
        """
        for name in tuple(self._states[table].file_waits):
            self._file_read(table, name, why=why)

    # --- start -----------------------------------------------------------------------------------

    def register(self) -> None:
        """hear every table's changes through the registry; idempotent.

        The owner follows each table in the registry and schedules its catch-up pass (``CollectionRegistry
        .follow_generation`` and ``threetears.epoch.generation_catchup_tick``), as for any table it follows: the pass
        applies a missed epoch's rows, which reach this follower as heard keys, and pokes it.

        :return: nothing
        :rtype: None
        :raises ValueError: when a table is not followed in the registry
        """
        if self._removers:
            return
        unfollowed = sorted(name for name in self._tables if not self._registry.generation_marks.follows(name))
        if unfollowed:
            raise ValueError(
                f"follow {unfollowed} in the registry and schedule its catch-up pass before a copy follower hears them"
            )
        for name in self._tables:
            remover = self._registry.register_derived_cache(
                name,
                on_row=self._on_row(name),
                on_table_dropped=self._on_dropped(name),
                on_caught_up=self._on_caught_up,
                on_partition=self._on_partition(name),
                on_table_reset=self._on_reset(name),
                on_file_prefixes=self._on_file_prefixes(name) if self._tables[name].delta_files else None,
                on_file_wanted=self._on_file_wanted(name) if self._tables[name].delta_files else None,
                on_keys=self._on_keys(name),
                on_file_read=self._on_file_read(name) if self._tables[name].delta_files else None,
                on_file_landed_nothing=(self._on_file_landed_nothing(name) if self._tables[name].delta_files else None),
                on_keys_with_file=self._on_keys_with_file(name) if self._tables[name].delta_files else None,
            )
            self._removers = (*self._removers, remover)
        if self._stamp_table is not None:
            # the writer's stamp moved (a write begun, a commit on any replica): a pass reads it; nothing of the stamp
            # table itself is read or kept
            remover = self._registry.register_derived_cache(
                self._stamp_table,
                on_row=self._on_stamp_moved,
                on_table_dropped=self.poke,
                on_partition=self._on_stamp_slice,
            )
            self._removers = (*self._removers, remover)

    def adopt_marks(self, marks: Mapping[str, str | None]) -> None:
        """take each table's mark from a checkpoint: the catch-up walks the log from there.

        Call after :meth:`register` and before the first :meth:`catch_up`, once the checkpoint's rows are the copy's.

        :param marks: each table's generation the checkpoint holds it at
        :ptype marks: Mapping[str, str | None]
        :return: nothing
        :rtype: None
        :raises ValueError: when a table has no mark
        """
        missing = sorted(set(self._tables) - set(marks))
        if missing:
            raise ValueError(f"a checkpoint names no mark for {missing}")
        for name in self._tables:
            self._registry.generation_marks.adopt_generation(name, marks[name])

    async def start(self) -> bool:
        """register, and fill the copy: each table from the checkpoint that holds it (the newest, else the previous),
        whose marks the registry adopts so the next :meth:`catch_up` walks the log from them. A table no checkpoint
        holds at its schema is read whole, alone (why ``cold_start`` or ``schema_change``); with no checkpoint at
        all, every table is (:meth:`warm`).

        A table the checkpoint holds that this follower does not follow (one its owner derives from the followed
        ones) is never warmed here: when the checkpoint cannot give it, its owner derives it again (``settle_all``),
        which a start not wholly from a checkpoint asks for.

        :return: whether the start was wholly from a checkpoint (every table it holds loaded); False asks the owner to
            derive its derived tables again
        :rtype: bool
        """
        if self._beats is not None and self._beating is None:
            # before anything is loaded or followed: a fold that deletes keeps every file while this copy is starting
            await self._beats.register()
            self._beating = asyncio.create_task(self._keep_beating(self._beats), name="copy beat")
        self.register()
        if self._fulls is not None:
            # a start from the volume is never whole (_start_from_volume): settles deferred BEFORE its first apply, as
            # the back fill's are. WHY (cobalt prod 2026-12-03, a reports pod 13.5 min to start): deferred only after
            # the start, six whole newest-first steps at 64-68 s each re-derived 46 states' pages, never served, that
            # the whole settle after the start derives again. The follower's due flag is set once the start ends (a
            # start that failed part way too: its applies derived nothing), so only a pass after it asks that settle.
            due = isinstance(self._backend, _SettlesWhole) and self._backend.defer_settles_until_whole()
            # every version the start publishes holds no derived row until the whole settle (current()'s why)
            self._derived_due = due
            try:
                whole = await self._start_from_volume(self._fulls)
            finally:
                self._whole_settle = due
        elif self._checkpoints is None:
            await self.warm()
            whole = False
        else:
            # the writer's record before the checkpoint's marks are adopted: the first pass then knows every commit of
            # a withheld scope at or below its epoch is heard (_caught_withheld)
            await self._record_at_start()
            staged = await self._checkpoints.stage()
            async with self._lock:
                await self._drained()
                whole = await self._start_from_checkpoint(staged)
        # a start not wholly from a checkpoint holds no derived row it may serve: its changes apply with nothing
        # derived, and the first pass that labels the copy settles it whole (_SettlesWhole's why)
        if not whole and isinstance(self._backend, _SettlesWhole):
            self._whole_settle = self._backend.defer_settles_until_whole()
            self._derived_due = self._derived_due or self._whole_settle
        self._started = True
        self._beat_wake.set()
        return whole

    async def _keep_beating(self, beats: CopyBeats) -> None:
        """this copy's beat (decision 54), until cancelled: ``starting`` renewed each interval until the start is done,
        then the marks the copy holds every key of (:attr:`_current_marks`, the conservative ones: a beat behind keeps
        files longer, never lets one go early), put each interval and, when they moved, after a change applied; and
        each interval the recovery of gone copies' beats (one replica holds its lease a pass). Off the pass: a beat
        that fails is contained and the next interval tries again, and a copy whose beat goes stale is a gone copy's
        to the fold, whose files it then asks the writer for (``covered``: loaded from the full).

        **Renewed by the time since the last renewal, never by a quiet wait** (0.96.4). The renewal (a put whatever
        changed, then the recovery pass) is due once :attr:`CopyBeats.beat_seconds` have passed on the monotonic clock
        since the last one, however often a change wakes the loop between. Why: the loop renewed only when one wait
        ran out with no wake, so a copy woken more often than every interval (a change every few seconds during a
        back fill) renewed never; a pins-only beat (``CopyBeats(marks=False)``) puts nothing on a wake, so after the
        stale time a quieter replica's recovery removed the busy copy's beat and its pins under a live reload (a scratch
        repro, interval 0.2 s and stale 1 s with a change every 0.05 s: 1 put in 2 s, the pin gone at 2.5 s), and the
        busy copy itself never ran the recovery. Puts stay one an interval when quiet, and one an interval plus one a
        change of marks when put after each change (``marks=False``: one an interval, whatever the changes).

        :param beats: the copy's beat
        :ptype beats: CopyBeats
        :return: nothing
        :rtype: None
        """
        renewed: float | None = None
        while True:
            if renewed is not None:
                left = renewed + beats.beat_seconds - time.monotonic()
                if left > 0:
                    try:
                        await asyncio.wait_for(self._beat_wake.wait(), timeout=left)
                    except TimeoutError:  # NOSILENT: the interval ran out: the renewal is due
                        pass
            self._beat_wake.clear()
            renew = renewed is None or time.monotonic() - renewed >= beats.beat_seconds
            if renew:
                # taken before the put, so a put that fails is tried again an interval later, never in a hot loop
                renewed = time.monotonic()
            try:
                if self._started:
                    await beats.beat(self._current_marks, renew=renew)
                else:
                    await beats.register()
                if renew:
                    await beats.recover_pass()
            except asyncio.CancelledError, KeyboardInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001 - a beat missed is renewed next interval; never stops the copy
                contain(exc, log=log, what="a copy's beat failed; the next interval beats again")

    async def _start_from_checkpoint(self, staged: Any) -> bool:
        """:meth:`start` from a checkpoint, as the owner (under the pass lock).

        :param staged: what the checkpoint staged
        :ptype staged: Any
        :return: as :meth:`start`
        :rtype: bool
        """
        if not staged.loaded:
            await self._warm_tables({name: staged.missing.get(name, "cold_start") for name in self._tables})
            return False
        followed_missing = {name: why for name, why in staged.missing.items() if name in self._tables}
        self._mark += 1
        self._drift_equal = frozen()
        await self._apply_staged(staged.changes, mark=self._mark)
        self._applied_mark = self._mark
        # the loaded tables' marks alone: a table still to be read whole has no mark a checkpoint may record
        self._stamp(self._mark, staged.stamp, staged.marks)
        self._current_marks = frozen(staged.marks)
        for name, mark in staged.marks.items():
            self._registry.generation_marks.adopt_generation(name, mark)
        self._status.stamp = staged.stamp
        if followed_missing:
            await self._warm_tables(followed_missing)
        self._say(
            FollowerPhase.FOLLOWING,
            f"loaded a checkpoint of {staged.rows} rows ({len(followed_missing)} tables read whole, "
            f"{len(staged.missing) - len(followed_missing)} derived tables to derive again); catching up",
        )
        self._poked.set()
        return not staged.missing

    async def _start_from_volume(self, fulls: VolumeFulls) -> bool:
        """:meth:`start` for a follower whose opted-in tables start from the full on the delta-files volume: wait for a
        full holding every one of them (the status says so, and nothing reads L3 meanwhile), stage it, and stage every
        other table from the checkpoint as before; apply both in one transaction, take each table's mark (an opted-in
        table's oldest part version), and read whole only the other tables no checkpoint holds.

        The copy is not labelled with a stamp here: the full's parts are each at their own version, so the copy holds
        one state of every table only once the first catch-up applies what came after each.

        :param fulls: the volume's fulls
        :ptype fulls: VolumeFulls
        :return: False: the copy's derived tables are derived again, since none matches parts at their own versions (and
            False too when the follower was stopped while it waited)
        :rtype: bool
        """
        full = await self._wait_for_full(fulls)
        if full is None:
            return False
        staged = await self._checkpoints.stage() if self._checkpoints is not None else None
        async with self._lock:
            await self._drained()
            return await self._load_full(full, staged)

    async def _record_at_start(self) -> Any:
        """read the writer's record once at a start, before the copy adopts its start point: the first pass then knows
        every commit of a scope the record says is only withheld, at or below its epoch, is heard
        (:attr:`_epochs_seen`). Nothing for a follower with no scope. A read that fails is contained: the first pass
        then judges no withheld scope by what it holds back, and the next does (one pass later, never wrong).

        One read of the record (``ScopeEpochs.snapshot``: the pending index and the scopes moved since, never a table).

        :return: what ``settled`` answered; None for no scope, or a read that failed
        :rtype: Any
        """
        if self._stamp_table is None:
            return None
        try:
            stamp = await self._settled()
        except asyncio.CancelledError, KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001 - the first pass reads it again; the label waits one pass
            contain(exc, log=log, what="a copy could not read the writer's record at its start; the first pass does")
            return None
        self._epochs_seen = _epochs_of(stamp)
        return stamp

    async def _refused_full(self, manifest: FullManifest, loaded: frozenset[str]) -> str | None:
        """whether a start may not load ``manifest``: None when it may; else why it waits. Raises when a table of it
        not yet loaded predates the commit gate (``FullTable.commit_gated`` false) while a scope of that table is
        withheld.

        Why (Design A of ``design-dead-write-rows-stay-out``, its rolling upgrade's contract step; reports' dev,
        2026-12-13 16:15Z): a writer before the commit gate folded a write's rows into a state's part as each commit
        landed, whether or not that write ever committed the state, so a part of such a full may hold a dead write's
        part-way rows of a withheld state, and a copy loading it would serve them as committed. A copy cannot tell them
        apart in a part, so it refuses rather than guess. While no scope is withheld such a full holds no dead write's
        rows (the pre-roll check's premise), and it loads as before: the rolling upgrade's path.

        Reads the writer's record (``ScopeEpochs.snapshot``: the pending index and the scopes moved since) once a look;
        it is also the start's record (:meth:`_record_at_start`). A read that fails while an ungated table waits says
        so and looks again: never a guess.

        :param manifest: the full taken
        :ptype manifest: FullManifest
        :param loaded: the tables this start applied already, from a full it took before
        :ptype loaded: frozenset[str]
        :return: why it waits, or None
        :rtype: str | None
        :raises UngatedFullRefusedError: when a table it would load is refused
        """
        stamp = await self._record_at_start()
        ungated = sorted(
            name
            for name, entry in manifest.tables.items()
            if name in self._tables
            and name not in loaded
            and self._tables[name].scope is not None
            and not entry.commit_gated
        )
        if not ungated:
            return None
        if stamp is None:
            return (
                f"the full {manifest.name} predates the commit gate for {ungated[:5]}, and the writer's record could "
                "not be read to tell whether a scope of them is withheld; looking again"
            )
        withheld = _withholding(stamp)
        refused: dict[str, list[str]] = {}  # function-local: one a table refused, its withheld scopes
        for name in ungated:
            scope = self._tables[name].scope
            named = sorted(held for held in withheld if scope is not None and held.startswith(scope[1]))
            if named:
                refused[name] = named
        if not refused:
            return None
        for name in refused:
            _UNGATED_FULL_REFUSALS.labels(table=name).inc()
        scopes = sorted({scope for named in refused.values() for scope in named})
        message = (
            f"REFUSED: this copy will not start {sorted(refused)} from the volume's full {manifest.name}: it was "
            "published by a writer before the commit gate (no commit_gated flag), while the writer's record withholds "
            f"{len(scopes)} of their scopes ({scopes[:10]}). Such a full's parts may hold a dead write's part-way rows "
            "of those scopes, which this copy would serve as committed. HOW TO FIX: a commit-gated writer re-reads "
            "those scopes' parts from L3 by state at its start, under the committed-only rule, and publishes the "
            "table flagged; this copy then starts on its own. If the refusal stays, read the writer's log for "
            "'withheld states' parts' (delta_fold_recoveries_total{why=\"unvouched\"}): a re-read that failed is "
            "retried; a state no write ever finished, a table without the write version column, or a state a write "
            "touched during the re-read (outcome moved) stays unvouched until a load that rewrites and commits it "
            "(reports' LSF rescue) or a reset of the table, or, for one moved, the writer's next start. A writer "
            "older than the gate never flags a table: upgrade it. The pre-roll check (no scope withheld) keeps a "
            "roll from reaching here."
        )
        log.error(
            "a copy refused to start from a full that predates the commit gate while scopes are withheld",
            extra={
                "extra_data": {
                    "manifest": manifest.name,
                    "tables": sorted(refused),
                    "withheld": len(scopes),
                    "scopes": scopes[:20],
                }
            },
        )
        self._say(FollowerPhase.FAILING, message)
        raise UngatedFullRefusedError(message)

    async def _apply_from_full(self, change: StagedChange) -> None:
        """apply one table of the full a start stages (:meth:`_wait_for_full`), as soon as it is staged, as the owner
        (under the pass lock): its stage is let go before the next table is read.

        Why (0.96.1, cobalt prod 2026-12-01): the start staged every table of the full beside the copy (19 tables,
        11,212,963 rows, lsf_projections 6,829,491) and applied them as one change; a replacement reports pod was
        OOMKilled at 16 GiB about 40 s after "full staged from the volume". A table at a time, the start's peak is the
        copy so far plus one table's stage and apply.

        No reader takes the copy as current meanwhile: its mark is in no stamp until :meth:`_load_full` applies the
        last change and records the stamp, so a pinned state of these marks says no stamp (:meth:`current`), and the
        follower is not started until then. A start that fails part way leaves its tables applied, each whole; the
        next look stages and applies only the tables not yet applied (:meth:`_wait_for_full`'s ``loaded``), each
        applied one held at the full it was loaded from: the catch-up takes each table from its own floor, as it takes
        every part from its own version, and a delta file a newer full swept since is waited for and its states
        reloaded as any covered file's are.

        :param change: the table's change, whole
        :ptype change: StagedChange
        :return: nothing
        :rtype: None
        """
        async with self._lock:
            await self._drained()
            self._mark += 1
            self._drift_rows_written(change.table, None)
            await self._apply_staged([change], mark=self._mark)

    async def _load_full(self, full: StagedFull, staged: Any) -> bool:
        """:meth:`_start_from_volume`'s load of the full and the checkpoint, as the owner (under the pass lock).

        :param full: the full staged
        :ptype full: StagedFull
        :param staged: what the checkpoint staged; None without checkpoints
        :ptype staged: Any
        :return: False (:meth:`_start_from_volume`)
        :rtype: bool
        """
        checkpointed = staged is not None and staged.loaded
        marks: dict[str, str | None] = dict(full.marks)
        changes = list(full.changes)
        if staged is not None and checkpointed:
            marks.update(staged.marks)
            changes.extend(staged.changes)
        missing = {
            name: (staged.missing.get(name, "cold_start") if staged is not None else "cold_start")
            for name in self._tables
            if name not in marks
        }
        self._mark += 1
        await self._apply_staged(changes, mark=self._mark)
        self._applied_mark = self._mark
        self._stamp(self._mark, None, marks)
        self._current_marks = frozen(marks)
        self._state_versions = frozen({name: frozen(held) for name, held in full.versions.items()})
        self._drift_equal = frozen()
        # a table a checkpoint moved past the full is at its checkpoint's mark, not the full's parts
        self._start_versions = frozen(
            {name: frozen(held) for name, held in full.versions.items() if marks.get(name) == full.marks.get(name)}
        )
        self._loaded_entries = frozen(full.entries)
        # a table a checkpoint moved past the full holds the checkpoint's rows: the full's older runs are not its
        self._backfill = frozen(
            (name, plan)
            for name, plan in full.backfill.items()
            if plan.num_rows and marks.get(name) == full.marks.get(name)
        )
        for name, mark in marks.items():
            if mark is not None and mark == full.marks.get(name):
                # a table at the full's floor: where its data stands as the full says it, else withheld until read,
                # never the floor (GenerationMarks.adopt_full's why: cobalt dev 2026-12-16, a cold-started pod handed
                # the quiet-moved floor :1050283 out as its data mark, the data at :945032, and 306 cuts were refused)
                self._registry.generation_marks.adopt_full(name, mark, _full_data(full.entries.get(name), mark))
            else:
                # a checkpoint's walk mark, as before
                self._registry.generation_marks.adopt_generation(name, mark)
        for name in sorted(full.marks):
            WHOLE_RELOADS.count("cold_start", table=name)
        if missing:
            await self._warm_tables(missing)
        left = sum(int(pc.sum(plan.column("length")).as_py() or 0) for plan in self._backfill.values())
        self._say(
            FollowerPhase.FOLLOWING,
            f"loaded full {full.manifest} from the volume ({full.rows} rows, {len(full.marks)} tables, "
            f"{left} rows of older runs to back fill) and {len(marks) - len(full.marks)} tables from a checkpoint "
            f"({len(missing)} read whole); catching up",
        )
        self._poked.set()
        return False

    async def _wait_for_full(self, fulls: VolumeFulls) -> StagedFull | None:
        """the current full staged, once the writer has published one holding every opted-in table: until then the
        status says the follower is waiting for the full, and it looks again every ``poll_seconds``. A copy never reads
        an opted-in table whole from L3 (decision 14 of the delta-files design: the writer rebuilds the full from L3
        once). A part the manifest names that is gone (a newer full was published and the old one swept) is looked
        for again the same way, and so is a look the volume fails with an error of its own (:func:`_volume_failed`):
        the tables already applied this start are kept, never applied again.

        :param fulls: the volume's fulls
        :ptype fulls: VolumeFulls
        :return: what was staged; None when the follower was stopped while it waited
        :rtype: StagedFull | None
        """
        staged: StagedFull | None = None
        #: the last reason logged: each new one is logged once, not at every look
        said = ""
        #: the writer's last answer to the copy's ask for a full, by the table asked: logged only when it changes
        heard = ""
        #: function-local, this start's alone: each table applied so far and its entry in the full it was loaded from.
        #: A look that meets a part a newer full swept looks again and applies only the tables not yet applied, never
        #: one twice (``VolumeFulls.stage``'s ``loaded``): the restarted cobalt prod pod (2026-12-01) applied the same
        #: tables three times, lsf_projections' 9,040,089 rows each, while the writer's folds swept the parts it read
        loaded: dict[str, FullTable] = {}
        #: function-local, this start's alone: each per-run table's older runs left to back fill, kept across looks with
        #: ``loaded`` (a table loaded newest first by an earlier look is not staged again, its back fill still due)
        backfills: dict[str, Any] = {}

        async def looked() -> bool:
            nonlocal staged, said, heard
            if self._status.phase is FollowerPhase.STOPPED:
                return True
            found: StagedFull | FullAbsent
            try:
                # pinned in the copy's beat for the look: the writer sweeps no part of it while the start reads it
                manifest = await self._taken_full(fulls.root)
            except OSError as exc:
                if exc.errno is None:
                    raise
                manifest, found = None, _volume_failed(exc)
            else:

                def done(table: str, backfill: Any) -> None:
                    if manifest is not None:
                        loaded[table] = manifest.tables[table]
                    if backfill is not None:
                        backfills[table] = backfill

                try:
                    if manifest is not None:
                        # the writer's record, before any table of the full is applied: a table whose full predates the
                        # commit gate is refused while a scope of it is withheld (Design A's contract step)
                        refused = await self._refused_full(manifest, frozenset(loaded))
                        if refused is not None:
                            self._say(FollowerPhase.WAITING, refused)
                            return False
                    # a table at a time, each applied before the next is staged (_apply_from_full): never the whole
                    # full; a per-run table newest first, in steps of START_SEGMENT_ROWS, its older runs left to
                    # _back_fill
                    found = await fulls.stage(
                        self._backend,
                        manifest=manifest,
                        apply_each=self._apply_from_full,
                        loaded=frozen(loaded),
                        part_runs=self._part_runs,
                        segment_rows=START_SEGMENT_ROWS,
                        on_loaded=done,
                    )
                except FileNotFoundError as exc:
                    found = FullAbsent(
                        f"a part of the current full is not on the volume ({exc.filename}); looking again"
                    )
                except OSError as exc:
                    if exc.errno is None:
                        raise
                    found = _volume_failed(exc)
                finally:
                    await self._let_full_go(manifest)
            if isinstance(found, StagedFull):
                staged = replace(found, backfill=frozen(backfills))
                return True
            if found.reason != said:
                said = found.reason
                log.warning(
                    "a copy waits for the full on the volume, reading nothing from L3",
                    extra={"extra_data": {"reason": found.reason}},
                )
            reason = found.reason
            if found.lacking and isinstance(self._recreate, _FullRecreate):
                # the writer may never begin a write (its load has nothing new), so its fold would never rebuild the
                # full: asked at every look, one table (its rebuild publishes every table lacking), never read from L3
                answer = await self._ask_full(self._recreate, found.lacking[0])
                if f"{found.lacking[0]}:{answer}" != heard:
                    heard = f"{found.lacking[0]}:{answer}"
                    log.warning(
                        "a copy waiting for the full asked the writer for it",
                        extra={
                            "extra_data": {"table": found.lacking[0], "lacking": list(found.lacking), "answer": answer}
                        },
                    )
                reason = f"{reason} (asked the writer for {found.lacking[0]}: {answer})"
            self._say(FollowerPhase.WAITING, f"waiting for the full: {reason}")
            return False

        # the platform's never-give-up loop (threetears.observe), at the volume's own pace: a look every poll_seconds
        await retry_until_done(looked, first_delay=fulls.poll_seconds, max_delay=fulls.poll_seconds)
        return staged

    async def _part_runs(self, table: FollowedTable, part: FullPart, path: Path) -> Any:
        """a per-run table's part's runs (``shared_copy.part_runs_job``), found in the copy's worker process: the part
        mapped there, never read here.

        :param table: the table
        :ptype table: FollowedTable
        :param part: its part
        :ptype part: FullPart
        :param path: the part's file
        :ptype path: Path
        :return: the part as the job verified it (``delta_files.CheckedFile``: the plan carries it to each step, so the
            start hashes it once), and its runs (``shared_copy.PART_RUNS_SCHEMA``; None when they are not ranges of it)
        :rtype: tuple[CheckedFile | None, pyarrow.Table | None]
        """
        assert table.runs is not None  # noqa: S101 -- asked only of a per-run table
        checked, found = await self._workers.run(part_runs_job, str(path), part.rows, tuple(table.key), *table.runs)
        return None if checked is None else CheckedFile.from_plain(checked), None if found is None else from_ipc(found)

    async def _back_fill(self) -> bool:
        """one step of a start's back fill, as the owner (under the pass lock): the per-run table whose next older run
        is newest by its time gets its next :data:`START_SEGMENT_ROWS` rows of older runs, staged from the full's parts
        (by their files and ranges) and applied, adding to what the copy serves; never a row taken away.

        **Why the log waits for it.** The full's older runs are rows at each part's version; a change after it (a run
        replaced, a key deleted) applied before them would be undone when they land. So the catch-up of the log starts
        once every run of the full is in the copy, exactly as after a whole load: readers meanwhile see every state's
        newest runs (stale, never missing). The settle of derived tables is deferred through it
        (:meth:`start`, ``_SettlesWhole``) and done once, whole, after the first pass that labels the copy.

        A part a newer full swept meanwhile (:meth:`_replan`) is planned again from the current full's part of its
        state: its runs still to load are taken from there.

        :return: False: the copy is not caught up while runs are left
        :rtype: bool
        """
        fulls = self._fulls
        assert fulls is not None  # noqa: S101 -- a back fill is left only by a start from the volume
        async with self._lock:
            await self._drained()
            if not self._backfill:
                # only runs waiting for the writer to cut their parts are left: the waiting task pokes once it plans
                # them (:meth:`_take_ranged`); a pass meanwhile does nothing, never a busy loop
                self._poked.clear()
                waiting = sum(int(lost.num_rows) for lost in self._range_waits.values())
                self._say(
                    FollowerPhase.FOLLOWING,
                    f"back filling older runs: {waiting} runs of {len(self._range_waits)} states wait for the writer "
                    "to cut their parts by run",
                )
                return False
            # the table whose next run is newest: one Python object a table, never a run
            name = max(sorted(self._backfill), key=lambda table: self._backfill[table].column("at")[0].as_py())
            plan = self._backfill[name]
            segment, rest = take_segment(plan, START_SEGMENT_ROWS)
            try:
                change, staged = await fulls.stage_segment(self._backend, name, segment)
            except FileNotFoundError as exc:
                # NOSILENT: a newer full swept a part: its runs still to load are planned from the current full
                await self._replan(name, exc)
                self._poked.set()
                return False
            try:
                self._mark += 1
                self._drift_rows_written(change.table, None)
                await self._apply_staged([change], mark=self._mark)
            except BaseException:
                await asyncio.to_thread(self._backend.drop_stage, *(stage for stage in (change.rows,) if stage))
                raise
            self._applied_mark = self._mark
            self._stamp(self._mark, None, self._current_marks)
            others = [(table, held) for table, held in self._backfill.items() if table != name]
            self._backfill = frozen([*others, (name, rest)] if rest.num_rows else others)
            left = sum(int(pc.sum(held.column("length")).as_py() or 0) for held in self._backfill.values())
        log.info(
            "a copy back filled a step of a per-run table's older runs",
            extra={
                "extra_data": {
                    "table": name,
                    "segment_rows": staged,
                    "runs": segment.num_rows,
                    "left": left,
                    "bound": START_SEGMENT_ROWS,
                }
            },
        )
        self._say(FollowerPhase.FOLLOWING, f"back filling older runs from the full: {left} rows left")
        self._poked.set()
        return False

    async def _replan(self, name: str, exc: FileNotFoundError) -> None:
        """a back fill's plan of ``name`` with each part no longer on the volume planned again from the current full's
        part of its state: the runs still to load of it, as that part holds them (a run the writer let go since is
        gone there too). A part cut in run-range pieces is planned by the pieces holding a missing run, from the
        manifest alone (:meth:`_pieces_for_runs`). A part not cut by run is never loaded whole while the writer can cut
        it: its missing runs wait for the writer to cut it (decision 57, :meth:`_hold_for_range`); with no ask path, or
        a writer older than the ask, it is planned as a start plans it (:meth:`_whole_part_runs`: whole when its runs
        are not ranges of it). A state the current full holds no part of loads nothing more; the log's catch-up holds
        what the writer does.

        :param name: the table
        :ptype name: str
        :param exc: what the stage met
        :ptype exc: FileNotFoundError
        :return: nothing
        :rtype: None
        :raises OSError: when the volume fails a part's lookup with anything but "not there": nothing is replanned
        """
        fulls = self._fulls
        assert fulls is not None  # noqa: S101 -- as _back_fill
        plan = self._backfill[name]
        files = pc.unique(plan.column("file")).to_pylist()  # one a part (a state), never a run
        # gone only by the volume's answer (volume_lookup): a volume error raises, the plan is kept whole, and the pass
        # fails into its doubling wait (run). Why: Path.is_file answers False on any OSError, so during a volume outage
        # a part still on the volume was planned again from the current full
        present = set(await asyncio.to_thread(files_on_volume, fulls.root, files))
        gone = [file for file in files if file not in present]
        manifest = await acurrent_full_manifest(fulls.root)
        entry = None if manifest is None else manifest.tables.get(name)
        kept = [plan.filter(pc.invert(pc.is_in(plan.column("file"), value_set=pa.array(gone, pa.string()))))]
        waiting = 0
        for file in gone:
            lost = plan.filter(pc.equal(plan.column("file"), file))
            scope = lost.column("scope")[0].as_py()
            part = None if entry is None else next((held for held in entry.parts if held.scope == scope), None)
            if part is not None and part.cut_by_run:
                kept.append(await self._pieces_for_runs(fulls, name, part, lost))
                continue
            if part is not None and scope is not None and self._asks_ranged() is not None:
                # WHY (decision 57): loaded whole here, 100% of the state's rows; the writer cuts it once for every copy
                self._hold_for_range(name, scope, lost)
                waiting += lost.num_rows
                continue
            if part is not None:
                _RANGED_FALLBACKS.labels(table=name, why=self._ranged_fallback_why()).inc()
            found = await self._whole_part_runs(fulls, name, entry, part, lost)
            if found is not None:
                kept.append(found)
        replanned = pa.concat_tables(kept).sort_by(START_PLAN_ORDER)
        others = [(table, held) for table, held in self._backfill.items() if table != name]
        self._backfill = frozen([*others, (name, replanned)] if replanned.num_rows else others)
        log.warning(
            "a copy's back fill met a part a newer full swept; its runs still to load are planned from the current full",
            extra={
                "extra_data": {
                    "table": name,
                    "gone": gone,
                    "missing": exc.filename,
                    "runs": replanned.num_rows,
                    "waiting_for_the_writer": waiting,
                }
            },
        )

    def _asks_ranged(self) -> _RangedRecreate | None:
        """the ask path that can ask the writer to cut a part by run; None when none is wired or a writer said it does
        not know the ask (decision 57).

        :return: the asks, or None
        :rtype: _RangedRecreate | None
        """
        asks = self._recreate
        return asks if isinstance(asks, _RangedRecreate) and not self._ranged_refused else None

    def _ranged_fallback_why(self) -> str:
        """why a swept state's part not cut by run is loaded whole: ``not_supported`` or ``no_asks``.

        :return: the why
        :rtype: str
        """
        return "not_supported" if self._ranged_refused else "no_asks"

    async def _pieces_for_runs(self, fulls: VolumeFulls, name: str, part: FullPart, lost: Any) -> Any:
        """the back fill's plan of the pieces of ``part`` (cut by run, :attr:`FullPart.cut_by_run`) whose run range
        holds a run of ``lost``: from the manifest alone, nothing read to plan it (a stat a piece). A piece is never cut
        (it is the copy's part as a whole), so a piece holding a missing run loads whole, its runs already served
        loaded over the copy again, which takes nothing away (the full's rows, at or past those served).

        A run ``lost`` names by a piece of an older part (its ``part`` set: the run is that piece's highest, its lowest
        unknown) takes every piece at or below it: more rows, never fewer. Why by range: a plan of a part's pieces
        names each by its highest run alone, and taking those whose highest run was still to load dropped a piece whose
        highest run was not, though it held runs that were.

        :param fulls: the volume's fulls
        :ptype fulls: VolumeFulls
        :param name: the table
        :ptype name: str
        :param part: the current full's part of the state
        :ptype part: FullPart
        :param lost: the state's runs still to load (``volume_fulls.START_PLAN_SCHEMA``)
        :ptype lost: pyarrow.Table
        :return: the pieces' plan, none of it newest
        :rtype: pyarrow.Table
        :raises FileNotFoundError: when a piece is not on the volume
        """
        plan = await fulls.part_plan(fulls.tables[name], part, self._part_runs)
        assert plan is not None  # noqa: S101 -- a part cut by run always plans by its pieces
        firsts = np.array([piece.first for piece in part.pieces], np.int64)  # one a piece, never one a run
        lasts = np.array([piece.last for piece in part.pieces], np.int64)
        runs = lost.column("run").to_numpy()
        by_piece = lost.column("part").is_valid().to_numpy(zero_copy_only=False)
        each = np.unique(runs[~by_piece])
        if (each < 0).any():
            hit = np.ones(len(firsts), np.bool_)  # a range of a whole part: every run
        elif len(each):
            at = np.searchsorted(each, firsts, side="left")
            hit = (at < len(each)) & (each[np.minimum(at, len(each) - 1)] <= lasts)
        else:
            hit = np.zeros(len(firsts), np.bool_)
        if by_piece.any():
            hit |= firsts <= int(runs[by_piece].max())
        taken = plan.filter(pa.array(hit))
        return taken.set_column(8, taken.schema.field("newest"), pa.array(np.zeros(taken.num_rows, np.bool_)))

    async def _whole_part_runs(
        self, fulls: VolumeFulls, name: str, entry: FullTable | None, part: FullPart | None, lost: Any
    ) -> Any | None:
        """the back fill's plan of a swept state's runs still to load, from the current full's part of it planned as a
        start plans a part (``VolumeFulls.start_plan``): a part whose runs are not ranges of it (an older writer's
        order) as one range of all its rows (run -1, said at WARNING), its rows every run's. Why: planned by its runs
        alone it answered None, and the state's runs still to load were dropped with an ERROR, missing from the copy
        until a restart or a reload. Its rows are the current full's, at or past those the back fill loaded, and the
        newest runs it holds again are rows the copy already serves: loading them over the copy takes nothing away.
        Taken only when the writer cannot cut the part (decision 57: no ask path, or a writer older than the ask).

        :param fulls: the volume's fulls
        :ptype fulls: VolumeFulls
        :param name: the table
        :ptype name: str
        :param entry: the current full's entry of the table; None when it holds none
        :ptype entry: FullTable | None
        :param part: the current full's part of the state; None when it holds none
        :ptype part: FullPart | None
        :param lost: the state's runs still to load (``volume_fulls.START_PLAN_SCHEMA``)
        :ptype lost: pyarrow.Table
        :return: the plan, none of it newest; None when the current full holds no part of the state: no older run of
            it is owed (said at WARNING, the why at the line)
        :rtype: pyarrow.Table | None
        :raises FileNotFoundError: when the part is not on the volume
        """
        scope = lost.column("scope")[0].as_py()
        found = (
            None
            if part is None or entry is None
            else await fulls.start_plan(
                fulls.tables[name], FullTable(version=entry.version, parts=(part,)), self._part_runs
            )
        )
        if found is None:
            # WHY nothing is owed, so nothing is missing (2026-12-03, traced through delta_fold): every manifest a
            # writer publishes carries every table of the one before (``dict(current.tables)`` in each publisher), and
            # a fold round always leaves a part for a state it folds (empty when its rows were deleted). A state has
            # NO part only when L3 held no row of it the keep rule keeps at the newer full's version: a rebuild from L3
            # (``_parts_of_rows``), a recovery that replaced the state (decision 31), or a reset published empty. So
            # every run ``lost`` names was deleted (or reset) after the full the copy started from. The copy's log
            # catch-up starts at that full's marks, after this back fill (never a gap: a lost epoch leaves the copy
            # behind until the log is put back), and applies each of those changes: a delete of a row the copy never
            # loaded takes nothing, and every row written since comes through the log. Loading the older runs would
            # only load rows the log then deletes. Tested: test_copy_start_newest_first, a state a newer full holds no
            # part of, at the hold's bound.
            log.warning(
                "a copy's back fill met a part a newer full swept, and the current full holds no row of its state: "
                "L3 held none at that full's version (deleted, reset, or rebuilt without it), so no older run of it "
                "is owed; the log's catch-up from the start's full applies every change since",
                extra={"extra_data": {"table": name, "scope": scope, "runs": lost.num_rows}},
            )
            return None
        runs = pc.or_(
            pc.is_in(found.column("run"), value_set=pc.unique(lost.column("run"))),
            pc.equal(found.column("run"), pa.scalar(-1, pa.int64())),
        )
        taken = found.filter(runs)
        return taken.set_column(8, taken.schema.field("newest"), pa.array(np.zeros(taken.num_rows, np.bool_)))

    def _hold_for_range(self, name: str, scope: str, lost: Any) -> None:
        """hold a swept state's runs still to load out of the back fill until the writer cuts its part by run (decision
        57), and start the one task that asks the writer and looks for the cut part. The owner's.

        :param name: the table
        :ptype name: str
        :param scope: the state
        :ptype scope: str
        :param lost: its runs still to load (``volume_fulls.START_PLAN_SCHEMA``)
        :ptype lost: pyarrow.Table
        :return: nothing
        :rtype: None
        """
        held = self._range_waits.get((name, scope))
        self._set_range_waits(
            with_entry(self._range_waits, (name, scope), lost if held is None else pa.concat_tables([held, lost]))
        )
        task = self._range_task
        if task is None or task.done():
            self._range_task = asyncio.get_running_loop().create_task(
                self._wait_for_ranged_parts(), name="copy follower asks the writer to cut parts by run"
            )

    async def _wait_for_ranged_parts(self) -> None:
        """the one task for every state whose runs wait for the writer to cut its part by run (decision 57): ask the
        writer once for each, take what is cut (:meth:`_take_ranged`), then wait, doubling from the first to the
        longest of ``retry_waits`` (the shared ``RETRY_WAITS``), look again, and ask again for what is still not cut:
        once per wait, never at once, never per commit or per pass. A writer older than the ask stops the asks at its
        first answer (one ask, never again), and every waiting state is then planned as before.

        Why one task, not one a state: its asks go one after another, so a writer older than the ask is asked exactly
        once by this copy however many states wait.

        **Bounded, a state at a time** (:func:`_ranged_asks_bound`): a state asked that many times and still not cut
        is given up on and planned whole, as for an older writer (``gave_up``), said once at WARNING; the other states
        keep their own count. Counted in asks, never by a clock: each state's asks so far, function-local here.

        :return: nothing
        :rtype: None
        """
        fulls = self._fulls
        assert fulls is not None  # noqa: S101 -- held only by a start from the volume
        first, longest = self._retry_waits
        base = max(first, fulls.poll_seconds)
        bound = _ranged_asks_bound(base, longest)
        # function-local: each waiting state's asks and the writer's last answer; a state planned is dropped from it
        asked: dict[tuple[str, str], tuple[int, str]] = {}
        waits = 0
        while self._range_waits and self._status.phase is not FollowerPhase.STOPPED:
            try:
                answers = await self._ask_for_ranges()
                for key, answer in answers.items():
                    asked[key] = (asked.get(key, (0, ""))[0] + 1, answer)
                await self._take_ranged(
                    answers, gave_up=frozen((key, each) for key, each in asked.items() if each[0] >= bound)
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one failed look keeps every wait; the next looks after its wait
                contain(exc, log=log, what="a copy follower could not plan the runs waiting for the writer's cut parts")
            asked = {key: each for key, each in asked.items() if key in self._range_waits}
            if not self._range_waits:
                return
            await asyncio.sleep(min(longest, base * 2**waits))
            waits += 1
            try:
                await self._take_ranged({})
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - as above
                contain(exc, log=log, what="a copy follower could not plan the runs waiting for the writer's cut parts")

    async def _ask_for_ranges(self) -> Mapping[tuple[str, str], str]:
        """ask the writer once for each waiting state, in order, stopping at a writer older than the ask.

        :return: each state asked and the writer's answer (read-only)
        :rtype: Mapping[tuple[str, str], str]
        """
        answers: dict[tuple[str, str], str] = {}  # function-local: one a waiting state
        for table, scope in sorted(self._range_waits):
            asks = self._asks_ranged()
            if asks is None:
                break
            try:
                answer = (await asks.ranged_part(table, scope)).partition(":")[0]
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the ask is asked again after the wait
                contain(exc, log=log, what="a copy follower's ask that the writer cut a part by run failed")
                answer = "failed"
            _RANGED_ASKS.labels(table=table, outcome=answer).inc()
            answers[(table, scope)] = answer
            if answer not in _RANGED_ANSWERS:
                break  # a writer older than the ask: no other state is asked
        return frozen(answers)

    async def _take_ranged(
        self,
        answers: Mapping[tuple[str, str], str],
        *,
        gave_up: Mapping[tuple[str, str], tuple[int, str]] = _NO_RANGED_ASKS,
    ) -> None:
        """as the owner, plan each waiting state whose part the current full holds cut by run (its pieces holding a
        missing run, :meth:`_pieces_for_runs`) into the back fill, and each the writer cannot cut (``unranged``), a
        writer older than the ask was asked for (any other answer), or the hold gave up on (``gave_up``) as a start
        plans it (:meth:`_whole_part_runs`, whole when not ranged); the rest keep waiting. Pokes a pass when any moved.
        The states given up on are said in one WARNING: each one's runs, asks and the writer's last answer.

        :param answers: the writer's answers this round of asks, by state
        :ptype answers: Mapping[tuple[str, str], str]
        :param gave_up: the states asked as many times as the hold's bound (:func:`_ranged_asks_bound`) and the
            writer's last answer, by state: planned whole unless cut meanwhile (read-only)
        :ptype gave_up: Mapping[tuple[str, str], tuple[int, str]]
        :return: nothing
        :rtype: None
        :raises OSError: when the volume fails the manifest's read: every wait is kept
        """
        fulls = self._fulls
        assert fulls is not None  # noqa: S101 -- as _wait_for_ranged_parts
        async with self._lock:
            await self._drained()
            if not self._range_waits:
                return
            if any(answer not in _RANGED_ANSWERS for answer in answers.values()) and not self._ranged_refused:
                self._ranged_refused = True
                log.warning(
                    "the writer does not know the ask to cut a part by run (an older writer): it is not asked again by "
                    "this copy, and each waiting state's part is planned as before, whole when not ranged by run",
                    extra={"extra_data": {"answers": dict(answers), "waiting": len(self._range_waits)}},
                )
            manifest = await acurrent_full_manifest(fulls.root)
            moved: list[tuple[tuple[str, str], Any]] = []  # function-local: one a waiting state
            given: list[dict[str, Any]] = []  # function-local: one a state given up on, for its one WARNING
            for (table, scope), lost in sorted(self._range_waits.items(), key=lambda item: item[0]):
                entry = None if manifest is None else manifest.tables.get(table)
                part = None if entry is None else next((held for held in entry.parts if held.scope == scope), None)
                answer = answers.get((table, scope))
                bounded = gave_up.get((table, scope))
                try:
                    if part is not None and part.cut_by_run:
                        found = await self._pieces_for_runs(fulls, table, part, lost)
                    elif self._ranged_refused or answer == "unranged" or part is None or bounded is not None:
                        why = (
                            "unranged"
                            if answer == "unranged"
                            else "gave_up"
                            if bounded is not None and not self._ranged_refused
                            else self._ranged_fallback_why()
                        )
                        found = await self._whole_part_runs(fulls, table, entry, part, lost)
                        if part is not None:
                            _RANGED_FALLBACKS.labels(table=table, why=why).inc()
                        if why == "gave_up" and bounded is not None:
                            given.append(
                                {
                                    "table": table,
                                    "scope": scope,
                                    "runs": int(lost.num_rows),
                                    "asks": bounded[0],
                                    "last_answer": bounded[1],
                                    # what happened to it: its part loaded whole, or nothing, the current full holding
                                    # no row of it (no older run owed, _whole_part_runs says why)
                                    "planned": "whole" if found is not None else "nothing_owed",
                                }
                            )
                    else:
                        continue  # not cut yet: looked again after the wait
                except FileNotFoundError:
                    continue  # NOSILENT: a newer full swept it meanwhile; the next look reads the newer manifest
                moved.append(((table, scope), found))
            if given:
                log.warning(
                    "the writer did not cut swept states' parts by run within the hold's bound: each state's "
                    "'planned' says what happened to it: 'whole', its part loaded whole as for an older writer (stale, "
                    "never missing); 'nothing_owed', the current full holds no row of it, so no older run is owed. "
                    "The copy's log catch-up waits no longer for them",
                    extra={"extra_data": {"states": given, "waiting": len(self._range_waits) - len(given)}},
                )
            if not moved:
                return
            plans = dict(self._backfill)  # function-local: each table's plan, merged then frozen whole
            for (table, scope), found in moved:
                if found is not None and found.num_rows:
                    held = plans.get(table)
                    plans[table] = (found if held is None else pa.concat_tables([held, found])).sort_by(
                        START_PLAN_ORDER
                    )
                log.info(
                    "a copy's back fill planned a swept state's runs waiting for the writer's cut part",
                    extra={
                        "extra_data": {
                            "table": table,
                            "scope": scope,
                            "runs": int(self._range_waits[(table, scope)].num_rows),
                            "rows": 0 if found is None else int(pc.sum(found.column("length")).as_py() or 0),
                        }
                    },
                )
            self._backfill = frozen(plans)
            planned = frozenset(key for key, _ in moved)
            self._set_range_waits(frozen((key, lost) for key, lost in self._range_waits.items() if key not in planned))
        self._poked.set()

    def _set_range_waits(self, waits: Mapping[tuple[str, str], Any]) -> None:
        """replace the states waiting for the writer's cut whole, and set each table's gauge of them
        (:data:`_RANGED_HELD`). The owner's.

        :param waits: the waiting states' runs, by (table, scope) (read-only)
        :ptype waits: Mapping[tuple[str, str], Any]
        :return: nothing
        :rtype: None
        """
        tables = {table for table, _ in self._range_waits} | {table for table, _ in waits}  # function-local
        self._range_waits = waits
        for table in sorted(tables):
            _RANGED_HELD.labels(table=table).set(sum(1 for held, _ in waits if held == table))

    @staticmethod
    async def _ask_full(asks: _FullRecreate, table: str) -> str:
        """ask the writer once for ``table``'s full; counted by outcome. The requester answers every way a request can
        fail (``no_writer``, ``failed``) and never raises for one (:class:`_FullRecreate`), so nothing is caught here.

        :param asks: the requester
        :ptype asks: _FullRecreate
        :param table: the table
        :ptype table: str
        :return: the writer's answer (:class:`_FullRecreate`)
        :rtype: str
        """
        answer = await asks.full(table)
        # counted by the outcome alone (recreate_answers.recreate_answer): the rebuild's step after it is for the status,
        # never a label
        _FULL_ASKS.labels(table=table, outcome=recreate_answer(answer).outcome.value).inc()
        return answer

    async def _warm_tables(self, whys: Mapping[str, str]) -> None:
        """take these tables' marks at the head and read each whole at the next apply, counted by why.

        :param whys: each table and why (:data:`WHOLE_READ_WHYS`)
        :ptype whys: Mapping[str, str]
        :return: nothing
        :rtype: None
        """
        self._status.phase = FollowerPhase.WARMING
        for why in sorted(set(whys.values())):
            _warms().labels(why=why).inc()
        for name in whys:
            token = await self._generation(name)
            await self._registry.catch_up_generation(name, token, changes=self._changes)
        # what the catch-up told is covered by the whole read: applied, then forgotten by it
        await self._drained()
        for name, why in whys.items():
            self._read_whole(name, why)

    async def warm(self) -> None:
        """the first start: take each table's mark at the head, then read every table whole beside the copy and swap
        it in, in one transaction. A change committed while it reads is heard (the marks were taken first) and applied
        by the next :meth:`catch_up`; the copy is labelled by that catch-up, not here.

        :return: nothing
        :rtype: None
        """
        async with self._lock:
            await self._drained()
            await self._warm_tables(dict.fromkeys(self._tables, "cold_start"))

    def marks(self) -> dict[str, str | None]:
        """each table's mark in the registry now, at the data the copy holds (``GenerationMarks.held``): the token of
        the table's newest record the copy holds. What a consumer compares; two copies holding the same rows answer the
        same marks, whatever moment each pass read the log at (owner's ruling 2026-12-15).

        :return: table -> its mark at its data
        :rtype: dict[str, str | None]
        """
        return {name: self._registry.generation_marks.held(name) for name in self._tables}

    def labelled(self) -> dict[str, str | None]:
        """each table's position the copy's label holds at now, at its data: what a pin's ``HeldMarks.labelled`` says
        of the change applied now (``WriterCopy.label_at``, what the one per-scope rule judges each scope by:
        ``scope_standing``), read with no pin from what the follower keeps of that change (its stamp record,
        :meth:`_marks_labelled`); :meth:`marks` for a table it records none of. Read with :meth:`marks` and
        :attr:`stamp` on the loop, no await between, for the same moment. Nothing read: a few tokens a table.

        WHY (the owner's ruling of 2026-12-20; reports' LSF writer waiting on its copy): a consumer waiting for a
        change that could make a scope ready compared :meth:`marks` and the held scopes alone, and a label whose
        position moved with both unchanged (a dead write's held-back changes keep the table's mark short) woke no wait.

        :return: table -> the label's position at its data
        :rtype: dict[str, str | None]
        """
        entry = None if self._applied_mark is None else self._stamps.get(self._applied_mark)
        walk: Mapping[str, str | None] = {} if entry is None else entry[2]
        marks = self._registry.generation_marks
        return {name: marks.held_at(name, walk[name]) if name in walk else marks.held(name) for name in self._tables}

    def withheld(self) -> frozenset[str]:
        """the tables whose :meth:`marks` read None now because the mark is withheld (``GenerationMarks.withheld``: a
        full's floor loaded with no data mark, until the catch-up reads the table's newest or applies a record of it),
        never a table with no mark at all. Read with :meth:`marks` on the loop, no await between, for the same moment;
        a pin's own is ``current()``'s ``HeldMarks.withheld`` (cobalt dev 2026-12-16: a consumer that took a withheld
        table for one with no mark recorded a set position without it).

        :return: the withheld tables
        :rtype: frozenset[str]
        """
        marks = self._registry.generation_marks
        return frozenset(name for name in self._tables if marks.withheld(name))

    def _walk_marks(self) -> dict[str, str | None]:
        """each table's mark in the registry now, where its walk of the log stands (``GenerationMarks.recorded``): what
        the copy's change is stamped with, a checkpoint records (``HeldMarks.resume``) and the copy's beats say. A quiet
        table's moves with the log's head, inside its retention; never handed to a consumer as is (:meth:`marks`,
        :meth:`current`).

        :return: table -> its generation mark
        :rtype: dict[str, str | None]
        """
        return {name: self._registry.generation_marks.recorded(name) for name in self._tables}

    # --- the apply -------------------------------------------------------------------------------

    async def catch_up(self) -> bool:
        """one pass (:meth:`_catch_up`), counted: a failed pass raises as it did, and is counted in the status
        (``failures``, ``behind_since``, FAILING after :data:`FAILING_AFTER` in a row) and in
        ``copy_follower_pass_failures_total`` / ``copy_follower_behind_since_timestamp_seconds``; a good one clears
        them. The copy keeps serving its last change throughout.

        :return: as :meth:`_catch_up`
        :rtype: bool
        """
        try:
            # a start's older runs first, a step a pass, while the copy serves: the log's changes after the full apply
            # once every run the full holds is in the copy (_back_fill's why)
            done = await self._back_fill() if self._backfill or self._range_waits else await self._catch_up()
            if done and self._whole_settle:
                await self._settled_whole()
        except asyncio.CancelledError, KeyboardInterrupt:
            raise
        except _StagesLostError as exc:
            self._failed("stages_lost", exc)
            raise
        except Exception as exc:
            self._failed("pass", exc)
            raise
        if self._status.failures:
            log.info(
                "copy follower recovered",
                extra={"extra_data": {"failures": self._status.failures, "since": str(self._status.behind_since)}},
            )
        self._status.failures = 0
        self._status.behind_since = None
        _BEHIND_SINCE.set(0)
        return done

    async def _settled_whole(self) -> None:
        """the whole settle a start that read L3 whole left due (:class:`_SettlesWhole`), once a pass has labelled the
        copy with one stamp of every table: its whole reads applied, nothing derived yet. A failure raises, failing the
        pass; the next pass asks again.

        :return: nothing
        :rtype: None
        """
        backend = self._backend
        assert isinstance(backend, _SettlesWhole)  # noqa: S101 -- due only for a backend that settles whole
        began = time.monotonic()
        await backend.settle_whole()
        self._count_derived_keys()
        self._whole_settle = False
        # cleared after the settle published and before the listeners are told: the pin a listener's consumer takes
        # now holds the filled derived tables and says so (current()'s why)
        self._derived_due = False
        if self._checkpoints is not None:
            # the checkpoint held back while the settle was due (_checkpoint_if_due's why), now over the settled copy
            self._checkpoint_if_due()
        log.info(
            "the copy settled whole after its start: its derived tables hold every scope",
            extra={"extra_data": {"seconds": round(time.monotonic() - began, 3)}},
        )
        # WHY (dev 2026-12-02): the pass told its listeners before this settle, its derived tables still empty; with no
        # later change nothing told them again, and a product building on a listener's word (reports' ReportData, the
        # calls gate) waited 17 min for an idle writer's next change. Told once more, at the stamp the copy holds now.
        label = self._status.stamp
        if label is not None:
            for listener in tuple(self._listeners):
                listener(label)

    def _failed(self, what: str, exc: BaseException) -> None:
        """count a failed pass: its counter, the status's run of failures and when it began, FAILING at the bound.

        :param what: ``stages_lost`` or ``pass``
        :ptype what: str
        :param exc: what it raised
        :ptype exc: BaseException
        :return: nothing
        :rtype: None
        """
        _PASS_FAILURES.labels(what=what).inc()
        self._status.failures += 1
        if self._status.behind_since is None:
            self._status.behind_since = datetime.now(UTC)
            _BEHIND_SINCE.set(self._status.behind_since.timestamp())
        line = f"a pass failed ({self._status.failures} in a row): {type(exc).__name__}: {exc}"
        if self._status.failures >= FAILING_AFTER:
            self._say(
                FollowerPhase.FAILING,
                f"{line}; serving the copy at {self._status.stamp} since {self._status.behind_since.isoformat()}",
            )
        else:
            self._say(FollowerPhase.WAITING, line)

    async def _catch_up(self) -> bool:
        """apply every key heard at one stamp of the writer's seqlock; label the copy with it.

        At a settled stamp every key heard is applied. While a write is in progress, and the writer names each scope's
        epoch and the scopes the write holds (:class:`Unsettled`), every change of a scope the write does not hold is
        applied and the copy labelled with a :class:`PartialStamp`: a held scope stays at the epoch the copy last
        applied it at, its keys pending until the write commits.

        What a pass reads is staged beside the copy and kept there until a pass ends at a stamp that held still for
        every scope it staged: a pass the stamp moved under keeps its stages, and the next pass reads only the keys
        heard since (a key named again leaves the stage and is read again); a scope the stamp moved under is left out
        of the change and its keys kept staged the same way (:meth:`_leave_out`). A stage holding a scope a write has since
        taken is forgotten (its keys read again once the write commits) -- but a stage of finished loads' changes, read
        from the files their writes saved, is fixed when staged and never is (order B5, :attr:`_finished_staged`). A
        pass whose apply fails keeps every stage
        and tries only the apply again -- unless the backend says stages are gone (``LookupError``: a stage it no longer
        holds) or a file a stage names left the volume: then only the tables whose stage is gone are forgotten, their
        keys, partitions and whole reads put back, so the next pass reads their change again (never more than the
        change); every other table keeps its stage (:meth:`_stages_lost`).

        The pass is the owner of the copy's working state (decision 37): it drains the messages heard so far before
        it takes the keys, and again right before the apply, so a reset (or anything else) heard while it read is
        judged then: a table reset meanwhile has its stage forgotten and is never applied from it.

        :return: whether the copy is now labelled with this pass's stamp (False: a write in progress whose record
            names no scope, the stamp moved while it read, or the registry is behind on a table; the copy is as it was)
        :rtype: bool
        """
        async with self._lock, self._landing_pass():
            began = time.monotonic()
            self._poked.clear()
            if self._keeping:
                # a pass that failed after leaving scopes out (:meth:`_leave_out`): their keys are read again
                self._let_kept_go()
            # the finished marks name only what is staged now (order B5)
            self._prune_finished()
            await self._drained()
            # a landing whose table waits for another full (a reset, a lost file heard since) never lands: its stages
            # are let go, and what had not landed joins that wait. One whose table waits between its own groups stands
            await self._let_waiting_landings_go()
            # every state not yet landed may land in this pass: not held for its landing while the pass takes its keys
            # and every other table's (_landing_holds); narrowed to those that land before the label. A landing whose
            # table still waits between its groups lands in no pass, so its states stay held
            self._landing_now = self._unlanded(landable=True)
            # each scope's committed epoch as a record read before any generation below said: every commit of one at or
            # below it is heard by this pass (_finished_bounds, _caught_withheld)
            seen = self._epochs_seen
            # taken before any generation is read: every epoch at or below a mark read after it is in the copy's reach
            now = datetime.now(UTC)
            behind: dict[str, str] = {}
            # function-local: each table's generation as read before the stamp (below): a key heard at a later epoch
            # was committed after it, so the stamp may not hold its commit, and it waits for the next pass (_taken)
            bars: dict[str, str | None] = {}
            # function-local: the seconds of each step before the stage, and what the takes read, said on the pass's
            # line. Why: on the dev replay a forecast update's pass spent 1.25-1.52 s before its stage whatever its
            # size (34k or 72k rows), and the line said one total, so the next fix could not be sized
            steps: dict[str, float] = {}
            step = time.monotonic()
            for name in self._tables:
                self._let_listed_go(name)
                token = await self._generation(name)
                bars[name] = token
                await self._registry.catch_up_generation(name, token, changes=self._changes)
                # what the catch-up told, applied before the table is judged (a recovery keeps what was heard)
                await self._drained()
                self._forget_confirmed(name)
                reason = self._registry.behind_reason(name)
                from_list = False
                if reason == "aged_out" and token is not None:
                    # the owner's ruling 2026-12-04: the missed records are read from the durable list and applied
                    # from their files, never a whole reload; a list wait is a wait (never the change notes, which
                    # hold nothing that old), and only a list that cannot answer recovers, as before
                    from_list, reason = await self._caught_up_from_list(name, token, reason)
                if not from_list and reason in _LOG_LOST and self._recovers_from_volume(name, reason, token):
                    # decision 28: the table waits for the writer's recovered full, and holds no other table back
                    continue
                if (
                    not from_list
                    and reason is not None
                    and reason not in _NOTES_CANNOT
                    and reason not in _REFUSED_CHANGES
                    and token is not None
                    and name in self._current_at
                ):
                    # never a warm: the keys the change notes name since the table was last current are read instead.
                    # A restored record (``restored``) reaches here only for a copy that does not start from the volume
                    # (no writer's full to wait for): it reads from its own last-current point, by key, sized by what it
                    # missed, never the record's bracket from the restore's floor
                    resolved = await self._registry.resolve_behind_from_notes(name, self._current_at[name], token)
                    await self._drained()
                    reason = resolved if resolved is not None else self._registry.behind_reason(name)
                    if reason == "notes_whole" and self._waits_out_whole_notes(name, token):
                        # a whole-table note: the table waits for a full at or past the generation read, and holds no
                        # other table back
                        continue
                if reason is None and name in self._refused_partitions:
                    # a change the copy refused (BEHIND_REASONS): behind, never current past it
                    reason = UNKEYED_PARTITION_REFUSED
                if reason is not None:
                    # the registry's reason (BEHIND_REASONS): the status and collection_epoch_behind_total say the same
                    behind[name] = reason
                else:
                    self._current_at = with_entry(self._current_at, name, now)
            steps["generations"] = time.monotonic() - step
            # what asked for a pass up to here was this pass's own catch-up, its messages drained above with no await
            # since; and what the copy holds back now. A pass that makes no progress waits for anything asked after
            # this (a key, a file, the stamp), unless it changed what is held back itself (_held_shape)
            wakes = self._poked.wakes
            shape = self._held_shape()
            self._status.behind = frozen(behind)
            if behind:
                self._say(FollowerPhase.BEHIND, f"behind on {sorted(behind)}; serving the copy at {self._status.stamp}")
                return False
            if self._start_versions:
                # the first pass after a start from the full: each state from its own part's version, never the floor
                await self._past_start_parts()
            # the stamp read after every table's generation: each commit at or before a generation read is one the
            # stamp holds (a write's scopes settle in its own commit). Read first, a record committed after it reached
            # the pass, was read, then left out when the stamp moved, and read again: two L3 reads of one changed row
            # (reports' test_one_changed_row_reaches_the_other_replica_by_its_key_alone, 3 runs in 13, 2026-11-25)
            # the changes held by file name before the stamp is read: only these may be judged finished under a write
            # (complete_copy.committed_bounds holds only for them). One frozenset of epochs a table, never of keys
            before = frozen({name: frozenset(state.files_heard) for name, state in self._states.items()})
            step = time.monotonic()
            first = await self._settled()
            steps["settled"] = time.monotonic() - step
            self._epochs_seen = _epochs_of(first)
            scoped = _scoped(first)
            writing = isinstance(first, Unsettled)
            if writing and scoped is None:
                self._say(FollowerPhase.WAITING, f"a write is in progress: {first.reason}")
                return False
            held = scoped[1] if scoped is not None else frozenset()
            # the scopes a waiting table holds whole (_frozen_scopes): no table's keys, partitions or changes held by
            # file name of them apply until it catches up, and then all apply in the version that moves their label.
            # Judged before anything is taken, so their changes stay in their files as a write's do; the waiting
            # tables' keys heard are named in the worker (_heard_scopes), and the label below reuses what it named.
            # No drain here: a message heard while the pass plans is judged where the pass always judged it
            step = time.monotonic()
            known = await self._heard_scopes(first, drain=False)
            waits = self._frozen_scopes(known) if scoped is not None else frozenset()
            if waits and await self._held_for_waits(waits):
                # a table past the cap for what it held back now waits for its full: what it forgot holds its states
                known = await self._heard_scopes(first, known, drain=False)
                waits = self._frozen_scopes(known)
            elif not waits:
                self._held_for_waits_counts = frozen()
            steps["frozen_scopes"] = time.monotonic() - step
            # the oldest changes held by file name (decision 58), a pass's bound of keys, read and judged in the worker:
            # after the stamp, so the states a write or a wait holds are left in their files, never read to be put back
            # -- but for a state a write holds, its finished loads, read from their own files and applied under the
            # write (orders B4, B5)
            step = time.monotonic()
            finished = await self._take_held_files(
                held | waits,
                writing=writing,
                bars=bars,
                bounds=_finished_bounds(first, held, seen),
                before=before,
                unscoped=unscoped_bound(first) if isinstance(first, Unsettled) else None,
            )
            steps["take_held_files"] = time.monotonic() - step
            # a state a wait holds is never applied under a write as finished: held whole, it applies with its label
            ready = finished.ready - waits
            # a state staged in part from its finished changes stays so while the write holds it and this pass did not
            # take its rest; one no write holds is applied by the older rules (order B5)
            self._finished_cut = finished.cut | ((self._finished_cut - ready) & held)
            # a stage holding a scope the write now holds (or a table of no scope, while any write is) is read again;
            # a keyed stage loses only that scope's keys, once this pass has read (_still). A stage of finished changes
            # is fixed: never (order B5)
            await self._forget_tables(
                [
                    name
                    for name, scopes in self._staged_scopes.items()
                    if self._held_back(scopes - self._fixed_scopes(name), held, writing=writing)
                    and (None in scopes or not self._splittable(name))
                ]
            )
            # the scopes waiting tables' keys heard name, found in the worker; it ends with a drain and no await after
            step = time.monotonic()
            look = await self._withheld_look(first, held, seen)
            known = await self._heard_scopes(first, known)
            steps["heard_scopes"] = time.monotonic() - step
            caught = self._caught_withheld(look, first, held, known=known)
            label = self._label(first, held, known=known, look=look, caught=caught)
            # keys parked behind a write or a wait that still holds their scopes are not this pass's to read
            # (_write_parked)
            # a landing waiting for a pass is something to apply
            if (
                self._nothing_to_read(held | waits)
                and not self._staged
                and not self._landings
                and label == self._status.stamp
            ):
                self._say(FollowerPhase.FOLLOWING, _current_said(label, held, self._files_left))
                return True
            if (
                self._nothing_to_read(held | waits)
                and not self._staged
                and not self._landings
                and self._applied_mark in self._stamps
            ):
                return await self._relabel(first, label, held=held)
            # a backlog past the pass's bound is taken a few whole scopes at a time, the rest held (PASS_STAGE_KEYS);
            # a scope past it alone is staged a slice a pass and applied once whole (only under a stamp naming scopes,
            # which can leave it out of the change)
            step = time.monotonic()
            deferral = await self._deferred_scopes(
                (held | waits) - ready, cut=scoped is not None, writing=writing, fixed=ready, left=finished.left
            )
            steps["deferred_scopes"] = time.monotonic() - step
            # a state the take left in a file for the bound is held back as one past the bound is, in every table: its
            # keys heard stay heard, and the label keeps it at the epoch the copy holds it at, so no table shows a
            # load of it another table has not applied
            deferred = deferral.scopes | finished.left
            # a state staged in part from its finished changes is left out of the change and kept, as one cut here is
            part = deferral.cut | self._finished_cut
            self._part_staged = part
            # the states this pass stages a new slice of: only these make the next pass due at once (a state staged in
            # part whose rest this pass could not take waits for what releases it, never a pass poked again and again)
            slicing = deferral.cut | finished.cut
            # the write's own scopes and the waits': what is parked behind them is judged by these alone, never the
            # backlog bound's
            writes = held | waits
            # what a whole read waits on and leaves out: the write's and the bound's, never a wait's. A waiting table's
            # own whole read ends its wait, so waiting on its scopes it would never be read; and a scope left out of a
            # whole read is missing from the copy until it is read again (late is allowed, missing is not)
            whole_held = held | deferred
            held = held | waits | deferred
            # the keys a cleared prefix reaches join the keys heard; none is left queued past the last drain, so the
            # marks below cover them too
            step = time.monotonic()
            cleared = _ClearedCount()
            while True:
                named = await self._keys_of_cleared_prefixes()
                cleared = _ClearedCount(
                    cleared.keys + named.keys, cleared.reads + named.reads, cleared.parts + named.parts
                )
                await self._drained()
                if not self._clears_queued():
                    break
            steps["cleared_prefixes"] = time.monotonic() - step
            # taken with the keys, no await between: every key of an epoch at or below these marks is among them
            self._staging_marks = self._walk_marks()
            # the tables whose loads' waits hold only their own states: their other states' keys are taken
            self._wait_held = frozen(
                {name: states for name in self._tables if (states := self._light_holds(name)) is not None}
            )
            # what the take leaves pending: every state the write holds (order B5). The batches of finished changes this
            # pass took (by identity) are staged first, with the states they finished free of the write; everything
            # else, anything of those states reached since included, is staged with every held state held, as today.
            # So a state reached by anything else meanwhile keeps its finished keys staged and its other keys pending:
            # what it shows is a prefix of its loads, never a running load's row (B4 parked its finished keys too)
            ready = ready - deferred - deferral.cut
            step = time.monotonic()
            pending, whole, partitions = self._take(
                held,
                writing=writing,
                splits=deferral.splits,
                writes=writes,
                fixed=finished.fixed,
                whole_held=whole_held,
            )
            steps["take"] = time.monotonic() - step
            first_round = _split_fixed(pending, finished.fixed)
            # each phase's seconds and what it moved, said on the pass's line (why: replay run 20's passes took 50-70 s,
            # 23-47 s staging and 20-36 s applying, and the logs could not say where)
            staging = time.monotonic()
            taken = {
                "keys": sum(
                    batch.num_rows for batches in (*pending.values(), *first_round.values()) for batch in batches
                ),
                "whole": len(whole),
                "partitions": sum(len(parts) for parts in partitions.values()),
                "staged_before": sum(batch.num_rows for pairs in self._staged_heard.values() for batch in pairs),
            }
            # what the steps before the stage did, beside their seconds (the rest of before_stage is the bookkeeping
            # between them)
            before_stage = {
                **{key: round(seconds, 3) for key, seconds in steps.items()},
                "held_files_read": finished.files,
                "held_file_keys": finished.keys,
                "cleared_prefix_keys": cleared.keys,
                # the query worker jobs that read the copy under the cleared prefixes, and the parts they searched
                # (why: on the dev replay this step took 1.16-1.5 s a forecast pass whatever its keys, a job a state)
                "cleared_prefix_reads": cleared.reads,
                "cleared_prefix_parts": cleared.parts,
            }
            # each source the stage reads, counted from here (_StageSources)
            self._sources = _StageSources()
            try:
                # a pass that held scopes back for the bound parks nothing: the keys it puts back may be theirs
                await self._stage(
                    first_round,
                    {},
                    held - ready,
                    bars,
                    park=None if deferred else writes - ready,
                    finished=ready,
                    records=finished.records,
                )
                await self._stage(
                    pending,
                    whole,
                    held,
                    bars,
                    park=None if deferred else writes,
                    records=finished.records,
                    whole_held=whole_held,
                )
                await self._stage_partitions(partitions, held)
            except LookupError as exc:
                # stages were lost while this pass staged: what it had not staged is put back, and the stage of each
                # table the backend no longer holds is forgotten, to be read again; the rest keep theirs
                await self._unstaged(_joined_takes(first_round, pending), whole, partitions)
                await self._stages_lost(exc)
                raise _StagesLostError(f"the stages were lost while staging: {exc}") from exc
            except BaseException:
                # the table being read when it failed is read again, unless its read kept its stage whole (_stage):
                # then it keeps the pages it finished; every table staged before it keeps its stage
                await self._unstaged(_joined_takes(first_round, pending), whole, partitions)
                raise
            staged_at = time.monotonic()
            second = await self._settled()
            # judged before the stamp is: a table reset while this pass read has its stage forgotten here; and a table
            # that began to wait while it read holds its scopes whole from now (_frozen_scopes): a keyed stage's keys of
            # them are left out, kept staged
            known = await self._heard_scopes(first, known)
            still = await self._still(
                first, second, bound=part, waiting=self._frozen_scopes(known) if scoped is not None else frozenset()
            )
            judged_at = time.monotonic()
            if not still:
                log.info(
                    "copy follower kept its stages for the next pass: the stamp moved while the change was read",
                    extra={
                        "extra_data": {
                            "staged_whole": dict(sorted(self._staged_whole.items())),
                            "staged_tables": sorted(self._staged),
                            "partitions_waiting": self._partitions_waiting(),
                            "held": sorted(held),
                            "taken": taken,
                            "pending": self._pending_line(),
                            "seconds": {
                                "before_stage": round(staging - began, 3),
                                "stage": round(staged_at - staging, 3),
                                "still": round(judged_at - staged_at, 3),
                            },
                            "before_stage": before_stage,
                            "stage_sources": self._sources.said(),
                        }
                    },
                )
                self._say(FollowerPhase.WAITING, "the stamp moved while the change was read; the next pass tops it up")
                if slicing:
                    # a state staged in part: its next slice is due at once
                    self._poked.set()
                return False
            try:
                await self._leave_out()
            except LookupError as exc:
                await self._stages_lost(exc)
                raise _StagesLostError(f"the stages were lost leaving scopes out of the change: {exc}") from exc
            left_at = time.monotonic()
            # the states of each landing this pass finds quiet: they land in its version (_landing_states)
            # A state another table's wait holds whole (waits) stays staged too: its label cannot move while that table
            # waits, so it lands with that table's catch-up (a reload held past the cap while results waits, order 5)
            landing = self._landing_states(first, second, held | part | self._left_scopes | waits, writing=writing)
            if self._keeping and not self._staged and not landing:
                # every stage's keys were left out, each kept whole: nothing of this pass is applied
                await self._keep_left_out()
                if part:
                    # a slice of a state past the bound, kept staged: the next pass, poked at once, stages the next
                    log.info(
                        "copy follower pass staged a slice of a state past its bound and applied nothing; the next "
                        "pass stages the next slice",
                        extra={
                            "extra_data": {
                                "cut": sorted(part),
                                "deferred": len(deferred),
                                "bound": PASS_STAGE_KEYS,
                                "taken": taken,
                                "kept_keys": {
                                    name: sum(b.num_rows for b in pairs)
                                    for name, pairs in sorted(self._staged_heard.items())
                                },
                            }
                        },
                    )
                    self._say(
                        FollowerPhase.FOLLOWING,
                        f"{len(part | deferred)} left for the next pass (backlog bound); nothing applied this pass",
                    )
                    if slicing:
                        self._poked.set()
                    return False
                self._say(FollowerPhase.WAITING, "the stamp moved under every scope staged; the next pass tops it up")
                return False
            versions = await self._staged_versions()
            had = bool(self._staged)
            # the last judgment before the apply, with no await between: anything heard since the stamp was read
            # (:meth:`_heard_scopes` ends with a drain and no await after it)
            look = await self._withheld_look(first, held, seen, left=self._left_scopes)
            known = await self._heard_scopes(first)
            # a table a reset sent waiting again meanwhile never lands from the full it waited for before
            landing = {name: states for name, states in landing.items() if self._states[name].full_after is None}
            if had and not self._staged:
                # every stage was forgotten (a reset heard while the pass read): nothing of this pass is applied
                await self._keep_left_out()
                self._say(FollowerPhase.WAITING, "every stage of the pass was forgotten; the next pass reads again")
                return False
            # only the states that land are let go of their landing's hold: the label keeps every other one where the
            # copy holds it (_landing_holds)
            self._landing_now = frozenset(
                chain.from_iterable(
                    self._landings[name].scopes if None in states else (s for s in states if s is not None)
                    for name, states in landing.items()
                )
            )
            caught = self._caught_withheld(look, first, held, left=self._left_scopes, known=known)
            label = self._label(first, held, left=self._left_scopes, known=known, look=look, caught=caught)
            # a landing's states that do not land have nothing of them in this change (_landing_states); but a landing
            # whose table was sent waiting meanwhile: its states were taken as landing, and now are held
            late = (
                self._frozen_scopes(known) - held - self._left_scopes - self._unlanded(landable=True)
                if scoped is not None
                else frozenset()
            )
            if late and any(
                not late.isdisjoint(scopes)
                for name, scopes in self._staged_scopes.items()
                if name not in self._staged_whole
            ):
                # a table began to wait after the stamp was judged, and this change holds rows of its scopes: never
                # applied under a label holding them. The pass ends as a failed one does (its left-out keys read again,
                # its stages kept); the next, poked at once, leaves those scopes out (_still). A whole read's stage is
                # never held for a wait (_still's why)
                self._say(
                    FollowerPhase.WAITING, "a table began to wait on scopes this change holds; the next pass tops it up"
                )
                self._poked.set()
                return False
            if (
                not self._staged
                and not any(self._partitions_staged.values())
                and not part
                and not landing
                and self._applied_mark in self._stamps
            ):
                # nothing staged and nothing cut: nothing reaches the backend, no mark, no version
                if deferred:
                    # States held back for the bound and nothing staged: this pass made no progress, and the next,
                    # with nothing new heard, would do the same. It waits for what is heard: a key or a file (_post),
                    # the writer's stamp moving (_on_stamp_moved). Why (local run 18, 2026-12-08,
                    # diagnosis-copy-spins-past-bound-run18): published and poked again, such a pass repeated twice a
                    # second with no end, an empty version each time. The plan takes a state whenever it can, so this
                    # should never be reached: it warns and counts when it is
                    self._stalled_at_bound(deferred, taken)
                    if self._poked.wakes == wakes and self._held_shape() == shape:
                        # nothing heard since, and this pass changed nothing the next would plan from: only its own
                        # "the next pass takes the rest" asked, and the next pass would be this one again
                        self._poked.clear()
                    writes_held = held - deferred
                    return await self._applied_nothing(label, writes_held, taken, began, bound=deferred)
                # every key taken named a scope a write holds and went back pending
                return await self._applied_nothing(label, held, taken, began)
            self._mark += 1
            mark = self._mark
            # what this apply touches, for the checkpoint's incremental parts: a table read whole is every scope
            touched: dict[str, frozenset[str] | None] = {
                name: None
                if name in self._staged_whole
                else frozenset(scope for scope in self._staged_scopes.get(name, ()) if scope is not None)
                for name in self._staged
            }
            # a table with no scope: the keys it replaced, which a checkpoint patches its one part by, made distinct
            # in the copy's worker process beside the apply (its batches taken now, no await before the apply)
            touching = (
                asyncio.ensure_future(self._touched_keys(self._touched_batches(touched)))
                if self._checkpoints is not None
                else None
            )
            # a failed apply keeps every stage: the next pass tries only the apply again, never a read -- unless the
            # stages died with the worker holding them: then the change is read again
            # each landing state's change first: the copy's keys of the state leave and the full's rows go in, then the
            # pass's own change of the table, its later changes folded onto the full, over them, in one transaction
            landing_changes = [
                self._landings[name].groups[scope] for name, states in sorted(landing.items()) for scope in states
            ]
            try:
                try:
                    rows = await self._apply_staged([*landing_changes, *self._staged.values()], mark=mark)
                except BaseException:
                    if touching is not None:
                        touching.cancel()
                    raise
            except LookupError as exc:
                await self._stages_lost(exc)
                # a landing's stage may be what was lost: its table is reloaded again, never shown part way
                await self._let_landings_go(landing, wait_again=True)
                raise _StagesLostError(f"the stages were lost applying the change: {exc}") from exc
            except FileNotFoundError as exc:
                # a delta file staged by name (_stage_as_is) left the volume before the apply read it: the stage of each
                # table whose file is gone is forgotten and its change read again, where a missing file is the wait it
                # is (decision 29); kept, the apply would fail on it every pass. Every other table keeps its stage
                await self._stages_lost(exc)
                raise _StagesLostError(f"a file staged by name left the volume before the apply: {exc}") from exc
            applied_at = time.monotonic()
            log.info(
                "copy follower pass applied",
                extra={
                    "extra_data": {
                        "mark": mark,
                        "rows": rows,
                        "tables": len(touched),
                        "taken": taken,
                        "staged_keys": sum(batch.num_rows for pairs in self._staged_heard.values() for batch in pairs),
                        "kept_keys": {name: held.pairs.num_rows for name, held in sorted(self._keeping.items())},
                        "pending": self._pending_line(),
                        "seconds": {
                            "before_stage": round(staging - began, 3),
                            "stage": round(staged_at - staging, 3),
                            "still": round(judged_at - staged_at, 3),
                            "leave_out": round(left_at - judged_at, 3),
                            "apply": round(applied_at - left_at, 3),
                            "total": round(applied_at - began, 3),
                        },
                        "before_stage": before_stage,
                        "stage_sources": self._sources.said(),
                    }
                },
            )
            self._applied_mark = mark
            # each landed state's bookkeeping, before the versions its pass applied over the full are held
            self._landed(landing)
            self._hold_state_versions(versions)
            if self._staged_whole or any(self._partitions_staged.values()):
                log.info(
                    "copy follower applied a change",
                    extra={
                        "extra_data": {
                            "mark": mark,
                            "rows": rows,
                            "applied_whole": {
                                n: {"why": w, "left_out": sorted(self._states[n].whole_left_out)}
                                for n, w in sorted(self._staged_whole.items())
                            },
                            "partitions_applied": {n: len(p) for n, p in sorted(self._partitions_staged.items()) if p},
                            "partitions_waiting": self._partitions_waiting(),
                            "held": sorted(held),
                        }
                    },
                )
            # each table current at the marks taken for this pass (:meth:`_marks_current`)
            self._current_marks = self._marks_current(self._staging_marks)
            self._stamp(
                mark, label, self._current_marks, self._marks_labelled(label, self._staging_marks, self._current_marks)
            )
            # why each table read whole was: the situation a checkpoint writing it whole again is in
            whole_whys = {name: why for name, why in self._staged_whole.items() if name in touched}
            self._newest_applied(touched)
            self._staged = frozen()
            self._staged_heard = frozen()
            self._staged_scope_rows = frozen()
            self._staged_scope_counts = frozen()
            self._staged_touched = frozen()
            self._staged_whole = frozen()
            self._staged_emptied = frozen()
            self._let_go_of_left_out()
            self._staged_scopes = frozen()
            self._partitions_staged = frozen()
            # the left-out keys, kept aside through the apply, are each table's stage again for the next pass
            await self._keep_left_out()
            self._staged_files = frozen(
                {name: files for name, files in self._staged_files.items() if name in self._staged}
            )
            self._rows_since_mark += rows
            self._status.stamp = label
            self._status.applied += 1
            self._status.last_apply_seconds = time.monotonic() - began
            self._say(FollowerPhase.FOLLOWING, _current_said(label, held, deferred | part | self._files_left))
            if deferred or part:
                # the scopes held back for the bound, and a state staged in part: the next pass takes them, at once
                log.info(
                    "copy follower pass took part of a backlog past its bound; the next pass takes the rest",
                    extra={
                        "extra_data": {
                            "mark": mark,
                            "deferred": len(deferred),
                            "cut": sorted(part),
                            "bound": PASS_STAGE_KEYS,
                        }
                    },
                )
                if deferred or slicing:
                    self._poked.set()
            for listener in tuple(self._listeners):
                listener(label)
            # the copy is labelled and the pass's state let go: the wait for the keys made distinct holds nothing
            touched_keys = await touching if touching is not None else {}
            self._checkpoint_when_due(rows, touched, touched_keys, whole_whys)
            # what arrived during the apply, judged now (a reset sends its table waiting for its full)
            await self._drained()
            return True

    def _clears_queued(self) -> bool:
        """whether a cleared prefix of a table not waiting is queued, its keys not yet named: one behind a change held
        by file name waits for it (:meth:`_keys_of_cleared_prefixes`), so it is not queued for this pass.

        :return: whether one is
        :rtype: bool
        """
        return any(
            state.cleared and not state.waiting and _clear_due(self._tables[name], state)
            for name, state in self._states.items()
        )

    def _nothing_to_read(self, held: frozenset[str] | None = None) -> bool:
        """whether nothing heard is left for a pass to read: a table waiting for a delta file or its full holds what was
        heard of it, which is not a pass's to apply; nor are keys parked behind a write while it holds ``held``
        (:func:`_write_parked`).

        :param held: the scopes a write in progress holds now; None judges every key heard as to read
        :ptype held: frozenset[str] | None
        :return: whether nothing is
        :rtype: bool
        """
        return not any(self._to_read(name, state, held) for name, state in self._states.items())

    def _to_read(self, name: str, state: _TableState, held: frozenset[str] | None = None) -> bool:
        """whether a pass has something of a table to read: anything heard of a table not waiting, less a batch parked
        behind a write while it holds ``held``; of one whose loads' waits hold only their own states
        (:meth:`_light_holds`), a batch heard since its parked one, a partition, or a prefix of another state cleared.

        :param name: the table
        :ptype name: str
        :param state: its state
        :ptype state: _TableState
        :param held: the scopes a write in progress holds now; None for every key heard
        :ptype held: frozenset[str] | None
        :return: whether it has
        :rtype: bool
        """
        if state.whole is not None:
            return True
        if not state.waiting:
            return bool(_unparked(state, held) or state.partitions or state.cleared or state.emptied is not None)
        light = self._light_holds(name)
        if light is None:
            return False
        table = self._tables[name]
        assert table.scope is not None  # noqa: S101 -- _light_holds's
        column = table.scope[0]
        return (
            any(batch is not state.parked for batch in state.heard)
            or bool(state.partitions)
            or any(table.scope_of(p[column]) not in light for _, cleared in state.cleared for p in cleared)
        )

    def _touched_batches(self, touched: Mapping[str, frozenset[str] | None]) -> dict[str, tuple[Any, ...]]:
        """each table with no scope this apply touches (not whole), and the batches of the keys it replaces (key
        columns as text): references to the stage's own batches, nothing copied (:meth:`_touched_keys`).

        :param touched: each table the apply touches, and its scopes (None: read whole)
        :ptype touched: Mapping[str, frozenset[str] | None]
        :return: the batches, by table (function-local, read-only after)
        :rtype: dict[str, tuple[pyarrow.Table, ...]]
        """
        batches: dict[str, tuple[Any, ...]] = {}
        for name, scopes in touched.items():
            table = self._tables[name]
            if scopes is None or table.scope is not None:
                continue
            batches[name] = (*self._staged_heard.get(name, ()), *self._staged_touched.get(name, ()))
        return batches

    async def _touched_keys(self, batches: Mapping[str, Sequence[Any]]) -> dict[str, Any]:
        """the keys each table with no scope replaced, each once (:func:`copy_key_work.touched_of`): what a checkpoint
        patches its one part by (:meth:`~threetears.core.collections.copy_checkpoint.CopyCheckpoints.applied`), as one
        Arrow table of the key columns (an empty one: none replaced). In the copy's worker process; under
        :data:`INLINE_KEYS` keys here, on the loop.

        Why the worker: made distinct on the loop they held it 20 ms at 100,000 keys, 48 ms at 200,000 and 286 ms at
        1,000,000 (2026-11-25, macOS arm64, Python 3.14). The hand-off is the batches' key columns joined and copied
        into one IPC stream on a thread (:func:`joined_ipc`, IO).

        :param batches: each table's batches of the keys staged (:meth:`_touched_batches`)
        :ptype batches: Mapping[str, Sequence[pyarrow.Table]]
        :return: the keys, by table
        :rtype: dict[str, pyarrow.Table]
        """
        keys: dict[str, Any] = {}
        for name, held in batches.items():
            key = list(self._tables[name].key)
            schema = pa.schema([(column, pa.string()) for column in key])
            if sum(batch.num_rows for batch in held) < INLINE_KEYS:
                keys[name] = touched_of(key, _joined(held, schema))
                continue
            ipc = await asyncio.to_thread(joined_ipc, held, schema)
            keys[name] = from_ipc(await self._workers.run(touched_job, tuple(key), ipc))
        return keys

    async def _relabel(self, first: Any, label: Any, *, held: frozenset[str]) -> bool:
        """a pass with nothing heard, staged, or to read whole, and a new stamp: the change the copy holds is relabelled
        in place. Its rows are those of the new stamp already, so the backend is asked for nothing: no apply, so on a
        pod's backend no worker round trip, no settle of an empty change, no publish of unchanged rows.

        Why in place: a reader learns its stamp from the mark its state holds (:meth:`current`), so the new
        label goes on the mark the copy holds now, with each table's mark now where nothing of it is left to read, as an
        apply judges it (:meth:`_marks_current`). A reader that opened before still reads the same rows; it reads them under the label it read first.
        Everything a labelling pass did besides the apply is kept: the stamp read again and the pass taken only when it
        held still (as :meth:`_still` judges a pass with nothing staged), the listeners told (a reader's epochs moved),
        the checkpoint counted (no rows; it may be due by time or a left-out table).

        Measured (E1, 2026-11-15, S/e1/measure_relabel.py, log S/e1/measure.log): every such pass before this sent
        the backend an empty change. Reports' pod relabels the copy around each write in progress that holds no state
        it is behind on (a PartialStamp in, the settled record out). On reports' shared copy at prod's size (9.52M
        lsf_projections rows, test_follower_change_cost's seed), followed as the pod follows it (settle in the apply
        worker), one empty apply took 181 ms median (144-241 ms, 10 runs; machine load 4.4 at start) for nothing
        changed; followed with no settle, 3.6 ms. Now such a pass costs one stamp read and a dict assignment.
        Counted by ``copy_follower_relabels_total``.

        :param first: what ``settled`` answered first
        :ptype first: Any
        :param label: the stamp the copy is labelled with
        :ptype label: Any
        :param held: the scopes the write holds
        :ptype held: frozenset[str]
        :return: whether the copy is now labelled with the new stamp (False: the stamp moved while it was read)
        :rtype: bool
        """
        marks = self._walk_marks()
        second = await self._settled()
        if not await self._still(first, second):
            self._say(FollowerPhase.WAITING, "the stamp moved while the change was read; the next pass tops it up")
            return False
        current = self._marks_current(marks)
        self._relabelled(label, held, current, labelled=self._marks_labelled(label, marks, current))
        return True

    def _marks_current(self, marks: Mapping[str, str | None]) -> Mapping[str, str | None]:
        """each table's mark the copy is current at once a pass labels it: ``marks`` for a table with nothing of it left
        to read (no key left pending -- a scope the write holds, a table of no scope while any write is -- no whole
        read, no partition, no prefix cleared, no wait for a delta file or a full), unless its left-out keys stay
        staged (:meth:`_leave_out`); every other table keeps the mark it was last current at. The one rule of an apply
        and of a relabel: a reader (a checkpoint) is never told a table is current while rows of it are held or
        pending.

        :param marks: the marks taken with the pass's keys
        :ptype marks: Mapping[str, str | None]
        :return: the marks, every table's
        :rtype: Mapping[str, str | None]
        """
        return with_entries(
            self._current_marks,
            {
                name: marks.get(name)
                for name in self._tables
                if self._states[name].current and name not in self._keeping and name not in self._landings
            },
        )

    def _marks_labelled(
        self, label: Any, marks: Mapping[str, str | None], current: Mapping[str, str | None]
    ) -> Mapping[str, str | None]:
        """each table's mark the pass's label holds at: ``marks`` (the pass's, taken with its keys) for a table with
        nothing of it left but changes of scopes ``label`` holds, else its mark ``current`` (:meth:`_marks_current`).
        What ``scope_standing``'s rule judges each scope by: at it, every record of the table is applied or held back
        for a scope the label holds, so a scope the label does not hold is held at every record up to it, and one only
        withheld lacks only a dead write's (``PartialStamp.withheld``).

        WHY (reports' prod, 2026-12-20, write 4309 abandoned): the table's own mark moves only once the whole table is
        current, and a dead write's changes stay held back until a later write commits each of its scopes; a writer
        judging readiness by that mark refused every state, the rescue too (``scope_standing``'s why). Held back by
        scope, a change keeps only its scopes behind.

        Only what names its scope counts as held for one: a batch parked behind the label's held scopes
        (:func:`_write_parked`), and a change held by file name naming only held states. Anything else left of the
        table (keys heard not parked, a whole read, a partition, a prefix cleared, a reset, a wait for a file or a
        full, keys kept staged, a landing) may be of any scope, and keeps the table at ``current``: late, never wrong.
        Metadata only: no key read, one look a table.

        :param label: the stamp the pass labels the copy with (:meth:`_label`)
        :ptype label: Any
        :param marks: the marks taken with the pass's keys
        :ptype marks: Mapping[str, str | None]
        :param current: each table's mark once the pass labels it (:meth:`_marks_current`)
        :ptype current: Mapping[str, str | None]
        :return: the marks, every table's
        :rtype: Mapping[str, str | None]
        """
        held = label.held if isinstance(label, PartialStamp) else frozenset()
        if not held:
            return current
        return with_entries(current, {name: marks.get(name) for name in self._tables if self._held_only_by(name, held)})

    def _held_only_by(self, name: str, held: frozenset[str]) -> bool:
        """whether everything left of ``name`` is a change of a scope of ``held`` (:meth:`_marks_labelled`), and
        something is: a table current takes its mark from :meth:`_marks_current` already.

        :param name: the table
        :ptype name: str
        :param held: the scopes the label holds
        :ptype held: frozenset[str]
        :return: whether it is
        :rtype: bool
        """
        state = self._states[name]
        if (
            state.current
            or self._tables[name].scope is None
            or name in self._keeping
            or name in self._landings
            or state.waiting
            or state.whole is not None
            or state.partitions
            or state.cleared
            or state.emptied is not None
            or state.after_files
        ):
            return False
        parked = _write_parked(state, held)
        if any(batch is not parked and batch.num_rows for batch in state.heard):
            return False
        return all(entry.states is not None and entry.states <= held for entry in state.files_heard.values())

    def _relabelled(
        self,
        label: Any,
        held: frozenset[str],
        current: Mapping[str, str | None],
        bound: frozenset[str] = frozenset(),
        *,
        labelled: Mapping[str, str | None] | None = None,
    ) -> None:
        """label the change the copy holds with ``label`` and ``current`` in place (:meth:`_relabel`): no apply, no
        publish; the listeners told once.

        :param label: the stamp the copy is labelled with
        :ptype label: Any
        :param held: the scopes the write holds
        :ptype held: frozenset[str]
        :param current: each table's mark the copy is current at (:meth:`_marks_current`)
        :ptype current: Mapping[str, str | None]
        :param bound: the scopes the pass held back for its bound, said as left for the next pass, never as a write's
        :ptype bound: frozenset[str]
        :param labelled: each table's mark the label holds at (:meth:`_marks_labelled`); None for ``current``
        :ptype labelled: Mapping[str, str | None] | None
        :return: nothing
        :rtype: None
        """
        assert self._applied_mark is not None  # noqa: S101 -- narrowed by the callers (a mark in self._stamps)
        self._current_marks = current
        # one assignment: a reader on another thread reads the old entry or the new, never half of one
        self._stamp(self._applied_mark, label, self._current_marks, labelled)
        self._status.stamp = label
        self._status.relabelled += 1
        _RELABELS.inc()
        self._say(FollowerPhase.FOLLOWING, _current_said(label, held | bound, self._files_left | bound))
        for listener in tuple(self._listeners):
            listener(label)
        self._checkpoint_when_due(0, {}, {}, {})

    def _held_shape(self) -> tuple[int, int, frozenset[str]]:
        """what the copy holds back, as a pass plans from it: the changes held by file name, the keys heard, and the
        tables waiting for a file or a full. One count a table summed, never one a key.

        Why (local run 18, 2026-12-08, ``diagnosis-copy-spins-past-bound-run18``): a pass past the bound that staged
        nothing waits for what is heard next, but only when it changed none of these. One that did (a state's change
        read from its file into keys heard, a table set waiting for a file its take found missing) plans differently
        next time, so the next pass runs at once: a table that began waiting has its changes left out of the next
        plan, and the state behind it is taken. Never a loop: with nothing heard, changes held only shrink, waits only
        begin, and keys put back keep their count from one pass to the next.

        :return: the changes held by file name, the keys heard, and the tables waiting
        :rtype: tuple[int, int, frozenset[str]]
        """
        return (
            sum(len(state.files_heard) for state in self._states.values()),
            sum(state.heard_count for state in self._states.values()),
            frozenset(name for name, state in self._states.items() if state.file_waits or state.full_after is not None),
        )

    def _stalled_at_bound(self, deferred: frozenset[str], taken: Mapping[str, int]) -> None:
        """say, loudly, that a pass past the bound held states back and staged nothing, and count it
        (``copy_follower_bound_passes_staged_nothing_total``).

        :param deferred: the states held back for the bound
        :ptype deferred: frozenset[str]
        :param taken: what the pass took (its line's ``taken``)
        :ptype taken: Mapping[str, int]
        :return: nothing
        :rtype: None
        """
        _BOUND_STAGED_NOTHING.inc()
        log.warning(
            "copy follower pass past its bound staged nothing while it held states back; it applies nothing and waits "
            "for what is heard next",
            extra={
                "extra_data": {
                    "states": len(deferred),
                    "keys_heard": sum(state.heard_count for state in self._states.values()),
                    "file_keys": sum(
                        entry.keys for state in self._states.values() for entry in state.files_heard.values()
                    ),
                    "taken": dict(taken),
                    "bound": PASS_STAGE_KEYS,
                }
            },
        )

    async def _applied_nothing(
        self,
        label: Any,
        held: frozenset[str],
        taken: Mapping[str, int],
        began: float,
        *,
        bound: frozenset[str] = frozenset(),
    ) -> bool:
        """a pass that staged nothing after all: every key it took named a scope a write holds, and went back pending
        (:meth:`_stage`). Nothing reaches the backend: no apply, no settle, no publish of a version that writes no row.
        With the label and each table's current mark as they were, the copy is left as it is and no listener told; with
        either moved (a scope's epoch advanced with no row for this copy), the change the copy holds is relabelled in
        place (:meth:`_relabelled`), its marks judged as an apply judges them (:meth:`_marks_current`).

        Why (from-empty load, 2026-12-06): while a write holds scopes every message pokes a pass (median gap 1.0 s);
        each took every pending key, put them all back, and still applied an empty change: 855 of them, 342 s of apply,
        each a version published, and about 770 passes of reports' default views (830 s) that recomputed nothing. The
        label moved in 16 of 750.

        What the empty apply did besides, kept here: the pass's stage bookkeeping let go (all empty but the carry of
        kept stages, ended as an apply ends it, :meth:`_keep_left_out`), the follower's phase said, the checkpoint
        asked whether one is due, and the messages heard meanwhile drained. Not kept, as nothing was applied: a new
        mark, ``status().applied``, ``last_apply_seconds``, and the line of a pass applied (its own INFO line here, with
        the keys pending: :meth:`_pending_line`).

        :param label: the stamp this pass would label the copy with (:meth:`_label`)
        :ptype label: Any
        :param held: the scopes the write holds
        :ptype held: frozenset[str]
        :param taken: what the pass took (its line's ``taken``)
        :ptype taken: Mapping[str, int]
        :param began: when the pass began (monotonic)
        :ptype began: float
        :param bound: the scopes the pass held back for its bound (none staged): said as left for the next pass, never
            as a write's
        :ptype bound: frozenset[str]
        :return: True: the copy is labelled with this pass's stamp
        :rtype: bool
        """
        self._staged = frozen()
        self._staged_heard = frozen()
        self._staged_scope_rows = frozen()
        self._staged_scope_counts = frozen()
        self._staged_touched = frozen()
        self._staged_whole = frozen()
        self._let_go_of_left_out()
        self._staged_scopes = frozen()
        self._partitions_staged = frozen()
        await self._keep_left_out()
        self._staged_files = frozen()
        current = self._marks_current(self._staging_marks)
        labelled = self._marks_labelled(label, self._staging_marks, current)
        moved = label != self._status.stamp or dict(current) != dict(self._current_marks)
        stored = None if self._applied_mark is None else self._stamps.get(self._applied_mark)
        if not moved and self._applied_mark is not None and stored is not None and dict(labelled) != dict(stored[2]):
            # only where the label holds moved (keys of its held scopes heard and put back): kept on the change for the
            # writer's per-scope readiness (``scope_standing``), nothing a reader's rows or label changed, so no
            # listener is told and no relabel counted
            self._stamp(self._applied_mark, stored[0], stored[1], labelled)
        # at INFO with the keys pending (local run 16, 2026-12-07: the copy applied nothing for its last 14 minutes,
        # and at DEBUG nothing said why or what it held)
        log.info(
            "copy follower pass applied nothing: every key it took names a scope a write holds",
            extra={
                "extra_data": {
                    "taken": dict(taken),
                    "pending": self._pending_line(),
                    "held": len(held),
                    "bound": len(bound),
                    "relabelled": moved,
                    "seconds": round(time.monotonic() - began, 3),
                }
            },
        )
        if moved:
            self._relabelled(label, held, current, bound, labelled=labelled)
        else:
            self._say(FollowerPhase.FOLLOWING, _current_said(label, held | bound, self._files_left | bound))
            self._checkpoint_when_due(0, {}, {}, {})
        # what arrived during the pass, judged now (a reset sends its table waiting for its full)
        await self._drained()
        return True

    async def _apply_staged(self, changes: Sequence[StagedChange], *, mark: int | None = None) -> int:
        """apply ``changes`` on the backend (:meth:`FollowerBackend.apply_staged`), then count the keys the publish
        derived rows of in the tables kept across scopes (:meth:`_count_derived_keys`), with no await between.

        :param changes: each table's change
        :ptype changes: Sequence[StagedChange]
        :param mark: the change's mark
        :ptype mark: int | None
        :return: the rows applied
        :rtype: int
        """
        rows = await self._backend.apply_staged(changes, mark=mark)
        self._count_derived_keys()
        return rows

    def _count_derived_keys(self) -> None:
        """count, for the next checkpoint, the keys the backend's publishes since the last count derived rows of in the
        tables kept across scopes (:class:`_DerivesKeys`): each such table's one part is patched by them alone,
        never read whole and never per scope (``copy_checkpoint.CopyCheckpoints.applied``). No rows are counted: what
        makes a checkpoint due is the followed tables' change.

        :return: nothing
        :rtype: None
        """
        backend = self._backend
        if not isinstance(backend, _DerivesKeys):
            return
        keys = backend.take_derived_keys()
        if self._checkpoints is None or not keys:
            return
        held = {name: found for name, found in keys.items() if name in self._checkpoints.table_names}
        if held:
            self._checkpoints.applied(0, {name: frozenset() for name in held}, held)

    def _checkpoint_when_due(
        self,
        rows: int,
        touched: Mapping[str, frozenset[str] | None],
        keys: Mapping[str, Any],
        whys: Mapping[str, str],
    ) -> None:
        """count a change's rows toward the next checkpoint, and write one beside the follower when it is due.

        :param rows: the rows the change applied
        :ptype rows: int
        :param touched: each table the change applied and the scopes it touched; None for a table read whole
        :ptype touched: Mapping[str, frozenset[str] | None]
        :param keys: each table with no scope the change applied (not whole), and the keys it replaced (Arrow)
        :ptype keys: Mapping[str, pyarrow.Table]
        :param whys: each table read whole, onto why (``cold_start``, ``reset``, ``schema_change``)
        :ptype whys: Mapping[str, str]
        :return: nothing
        :rtype: None
        """
        if self._checkpoints is None:
            return
        self._checkpoints.applied(rows, touched, keys, whys)
        self._checkpoint_if_due()

    def _checkpoint_if_due(self) -> None:
        """write a checkpoint beside the follower when one is due and none is being written.

        :return: nothing
        :rtype: None
        """
        assert self._checkpoints is not None  # noqa: S101 -- narrowed by the callers
        if self._checkpointing is not None and not self._checkpointing.done():
            return  # the write's end asks again
        if self._whole_settle:
            # WHY (2026-12-03, test_copy_stages.py::
            # test_a_replica_started_from_the_first_checkpoint_after_a_whole_read_holds_every_derived_row): after a
            # start not wholly from a checkpoint, the first pass's checkpoint was started before the whole settle
            # published (the settle runs after the pass, seconds in the apply worker), so its write pinned the copy
            # with the derived tables empty and wrote them so; later writes rewrite a derived table only in the scopes
            # a change touched, so a quiet scope was never repaired, and a replica started wholly from any of those
            # checkpoints served no derived row of it. None is due until the settle has published; _settled_whole
            # asks for it then. Nothing extra is read: the followed tables' whole touch is still counted, so that
            # write plans the derived tables whole over the settled copy, as the first write did before
            return
        if self._checkpoints.due():
            self._checkpointing = asyncio.create_task(self._write_checkpoint())
            self._checkpointing.add_done_callback(self._checkpoint_done)

    def _checkpoint_done(self, task: asyncio.Task[Any]) -> None:
        """let go of a checkpoint's write once it is done.

        WHY: a task cancelled keeps the CancelledError that left its coroutine (``Task._cancelled_exc``), whose
        traceback holds :meth:`_write_checkpoint`'s frame, which holds this follower (``self``, a cell its lambda closes
        over). Kept here, that is a cycle: follower -> task -> error -> traceback -> frame -> follower, and a follower
        stopped while it wrote a checkpoint (:meth:`stop` cancels the write) was freed, with its copy and its mapped
        version, only by a full collection, which a pod that runs none never does.

        :param task: the write, done
        :ptype task: asyncio.Task[Any]
        :return: nothing
        :rtype: None
        """
        if self._checkpointing is task:
            self._checkpointing = None

    async def _write_checkpoint(self) -> None:
        """write a checkpoint beside the follower, of the state :meth:`current` pins.

        Why pinned, not a cursor: a checkpoint's parts are read in jobs over the pinned state (``copy_reads``), which
        over a shared copy run in query workers, so the write opens no DuckDB connection or cursor in this process and
        holds no engine slot; the pin is a lease taken on a thread.

        :return: nothing
        :rtype: None
        """
        assert self._checkpoints is not None  # noqa: S101 -- narrowed by the caller
        try:
            written = await self._checkpoints.write(self.current)
        except asyncio.CancelledError, KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001 - a checkpoint is a start's shortcut; the copy is unaffected
            contain(
                exc,
                log=log,
                what="a copy checkpoint could not be written; the next change that makes one due tries again",
            )
            return
        if written is not None:
            # a change applied while it was written stays counted: asked again once this write is done
            asyncio.get_running_loop().call_soon(self._checkpoint_if_due)

    async def checkpointed(self) -> None:
        """wait for a checkpoint being written, if one is.

        :return: nothing
        :rtype: None
        """
        if self._checkpointing is not None:
            await asyncio.gather(self._checkpointing, return_exceptions=True)

    @classmethod
    def _held_back(cls, scopes: AbstractSet[str | None], held: frozenset[str], *, writing: bool) -> bool:
        """whether a stage of these scopes may not be applied now: while a write is in progress, as :meth:`_clashes`;
        at a settled stamp, only when it holds a scope a commit withheld (a table of no scope is applied as ever).

        :param scopes: the scopes a stage holds rows of (None: a table of no scope)
        :ptype scopes: AbstractSet[str | None]
        :param held: the scopes held (a write's, or a commit's withheld)
        :ptype held: frozenset[str]
        :param writing: whether a write is in progress
        :ptype writing: bool
        :return: whether it is held back
        :rtype: bool
        """
        return cls._clashes(scopes, held) if writing else bool(scopes & held)

    @staticmethod
    def _clashes(scopes: AbstractSet[str | None], held: frozenset[str]) -> bool:
        """whether a stage of these scopes may not be applied while a write holds ``held``.

        :param scopes: the scopes a stage holds rows of (None: a table of no scope)
        :ptype scopes: AbstractSet[str | None]
        :param held: the scopes the write holds
        :ptype held: frozenset[str]
        :return: whether it clashes
        :rtype: bool
        """
        return None in scopes or bool(scopes & held)

    def _label(
        self,
        first: Any,
        held: frozenset[str],
        *,
        left: frozenset[str] = frozenset(),
        known: _HeardScopes = _NO_HEARD_SCOPES,
        look: _WithheldLook = _NO_WITHHELD_LOOK,
        caught: Mapping[str, int] = _NO_BOUNDS,
    ) -> Any:
        """the stamp the copy holds once this pass applies: ``first`` itself at a settled stamp with nothing left out;
        otherwise a :class:`PartialStamp` keeping each held scope, and each scope left out of the change
        (:meth:`_still`), at the epoch the copy holds it at now.

        **Only withheld** (:attr:`PartialStamp.withheld`) is a promise ``WriterDrops._prune`` and ``ready`` rest on:
        the copy holds the scope at its bound (:func:`_withheld_bounds`: its committed epoch, lowered to each pending
        holder's own last commit of it), every commit of it applied and only writes that never committed it held back.
        A scope is so labelled when the writer's record says it is only withheld, it is not left out of this change,
        and either the copy's previous label kept it at its bound with nothing of it waiting (what it held is what was
        committed, and nothing heard since is below it), or ``caught`` names it: the pass found every change of it
        still held back to be of a write version above its bound, and nothing else of it held (:meth:`_caught_withheld`, the owner's ruling of 2026-12-13: a row counts for a state only once that
        state has committed at the row's own write). The second holds whatever the copy started from: the volume, a
        checkpoint, or both. Why (reports' dev, 2026-12-13 16:15Z): with only the first, a copy started from the volume
        kept no epoch, both pods labelled 36 withheld states "held" for good, and the forecast loader spun about 340
        empty loads in ten minutes.

        :param first: what ``settled`` answered first
        :ptype first: Any
        :param held: the scopes the write holds
        :ptype held: frozenset[str]
        :param left: the scopes left out of this change, their keys read again by the next pass
        :ptype left: frozenset[str]
        :param known: the scopes waiting tables' batches heard name, found ahead (:meth:`_heard_scopes`)
        :ptype known: _HeardScopes
        :param look: the pass's look at its withheld scopes, with their bounds (:meth:`_withheld_look`)
        :ptype look: _WithheldLook
        :param caught: the withheld scopes the pass found the copy holds at their bound by what it holds back, with
            that bound (:meth:`_caught_withheld`)
        :ptype caught: Mapping[str, int]
        :return: the label
        :rtype: Any
        """
        scoped = _scoped(first)
        waiting = self._waiting_scopes(known) if scoped is not None else frozenset()
        if not isinstance(first, Unsettled) and not held and not left and not waiting:
            return first
        epochs = dict(scoped[0]) if scoped is not None else dict(first.epochs or {})
        before = _scoped(self._status.stamp)
        kept = before[0] if before is not None else {}
        older = held | left | waiting
        for scope in older:
            epochs.pop(scope, None)
            if scope in kept:
                epochs[scope] = kept[scope]
        # only withheld: by the writer's record, never left out in this pass, and held at its bound: kept there by the
        # last label with nothing of it waiting, or every change of it still held back above it (``caught``). A scope
        # held back while the copy was still behind a commit of it lacks that commit's rows (and its removals): it is
        # held for that too, and is not only withheld
        bounds = look.bounds
        withheld = frozenset(
            scope
            for scope in (frozenset(getattr(first, "withheld", frozenset())) & held) - left
            if scope in caught or (scope not in waiting and scope in bounds and kept.get(scope) == bounds[scope])
        )
        for scope in withheld:
            # the epoch it holds now: every commit of it at or below its bound applied, nothing of it above
            epochs[scope] = caught.get(scope, bounds[scope])
        return PartialStamp(epochs=epochs, held=older, version=getattr(first, "version", None), withheld=withheld)

    async def _withheld_look(
        self, first: Any, held: frozenset[str], seen: Mapping[str, int], *, left: frozenset[str] = frozenset()
    ) -> _WithheldLook:
        """the part of :meth:`_caught_withheld` that awaits, taken before the pass's last drain (:meth:`_heard_scopes`)
        so the label after it has no await of its own: the withheld scopes worth judging, and the held states the keys
        heard as keys name, judged in the copy's worker (:meth:`_heard_held_states`), with the batches judged.

        A scope is worth judging when ``first`` says it is only withheld, :func:`_withheld_bounds` gives it a bound,
        and it is not left out or staged in part. Nothing judged when none is: a copy whose label already holds its
        withheld scopes at their bounds truly costs nothing here.

        :param first: what ``settled`` answered at the pass's start
        :ptype first: Any
        :param held: the scopes held this pass
        :ptype held: frozenset[str]
        :param seen: each scope's committed epoch as the record read before this pass's generations said
        :ptype seen: Mapping[str, int]
        :param left: the scopes left out of this change
        :ptype left: frozenset[str]
        :return: the look
        :rtype: _WithheldLook
        """
        scoped = _scoped(first)
        if scoped is None:
            return _NO_WITHHELD_LOOK
        withheld = frozenset(getattr(first, "withheld", frozenset())) & held
        bounds = _withheld_bounds(first, withheld, seen)
        before = _scoped(self._status.stamp)
        kept = before[0] if before is not None else {}
        candidates = frozenset(
            scope
            for scope in withheld - left - self._finished_cut
            if scope in bounds
            # kept at its bound by the last label: only a change held by file name can keep it from that
            and (kept.get(scope) != bounds[scope] or self._held_by_file(scope))
        )
        if not candidates:
            return _WithheldLook(bounds=bounds) if bounds else _NO_WITHHELD_LOOK
        named = await self._heard_held_states(held)
        judged = frozen(
            {
                name: frozenset(id(batch) for batch in _unparked(state, held) if batch.num_rows)
                for name, state in self._states.items()
                if self._tables[name].scope is not None
            }
        )
        return _WithheldLook(bounds=bounds, candidates=candidates, named=named, batches=judged)

    def _held_by_file(self, scope: str) -> bool:
        """whether a table holds a change of ``scope`` by file name (a change naming no state counts for every scope).

        :param scope: the scope
        :ptype scope: str
        :return: whether one does
        :rtype: bool
        """
        return any(
            entry.states is None or scope in entry.states
            for name, state in self._states.items()
            if self._tables[name].scope is not None
            for entry in state.files_heard.values()
        )

    def _caught_withheld(
        self,
        look: _WithheldLook,
        first: Any,
        held: frozenset[str],
        *,
        left: frozenset[str] = frozenset(),
        known: _HeardScopes = _NO_HEARD_SCOPES,
    ) -> Mapping[str, int]:
        """the withheld scopes the copy holds at their bound (:func:`_withheld_bounds`) by what it still holds back,
        with that bound: each scope ``first`` says is only withheld whose every change still held back, in every table,
        is of a write version above its bound, with nothing else of it held. What lets :meth:`_label` call such a scope only withheld whatever
        the copy started from (the owner's ruling of 2026-12-13: a row counts for a state only once that state has
        committed at the row's own write). No await: judged with the label, after the pass's last drain.

        A scope S counts only when (``look``, :meth:`_withheld_look`, names the candidates):

        - S has a bound (:func:`_withheld_bounds`, the one rule): its committed epoch lowered to every pending
          holder's own last commit of S, given only when the record read before this pass read any generation had S
          at the same epoch, so every commit of S at or below it is heard;
        - every change of S a table holds by file name names its write's version (decision 53) and that version is
          above S's bound: a write that never committed S, in progress or dead, even when another lane's commit moved
          S's epoch past it. A change naming no version (an older writer's file, a record naming no file) may be a
          commit of S, and keeps S held, as today;
        - nothing else of S is held anywhere (:meth:`_unfinishable`: keys heard as keys, a parked batch, a partition, a
          cleared prefix, a stage not of finished changes, a load's or a full's wait), and S is not staged in part.
          Keys heard after the look's worker judged them keep every candidate held this pass.

        Then every commit of S after the copy's start point (the volume's part, the checkpoint, or both) is applied or
        staged in this pass (``_finished_bounds``' take, by the same bound), and the part or checkpoint holds nothing
        above S's committed epoch (the fold folds a write's share only once it committed the state; a checkpoint only ever held what a copy
        applied), so the copy holds S at that epoch.

        Cost: one look a change held by file name and state named, metadata only, never a key; nothing read from L3 or
        the volume.

        :param look: the candidates and the states keys heard name, judged ahead
        :ptype look: _WithheldLook
        :param first: what ``settled`` answered at the pass's start
        :ptype first: Any
        :param held: the scopes held this pass
        :ptype held: frozenset[str]
        :param left: the scopes left out of this change
        :ptype left: frozenset[str]
        :param known: the scopes waiting tables' batches heard name, found ahead (:meth:`_heard_scopes`)
        :ptype known: _HeardScopes
        :return: the scopes, with their bounds
        :rtype: Mapping[str, int]
        """
        if _scoped(first) is None or not look.candidates:
            return _NO_BOUNDS
        bounds = look.bounds
        for name, state in self._states.items():
            if self._tables[name].scope is None:
                continue
            judged = look.batches.get(name, frozenset())
            if any(id(batch) not in judged for batch in _unparked(state, held) if batch.num_rows):
                # keys heard since the look: the states they name are not known here
                return _NO_BOUNDS
        blocked = self._unfinishable(held, look.named)
        if blocked is None:
            return _NO_BOUNDS
        # function-local: one a withheld scope, never one a key. A landing's state held back is the copy's from before
        # the full in its table: never only withheld
        out = set(look.candidates - left - self._finished_cut - blocked - self._landing_holds())
        waiting = self._waiting_tables()
        for name, state in self._states.items():
            if not out:
                break
            if self._tables[name].scope is None:
                continue
            if name in waiting:
                # a load's wait or a full's reload names its states, as a reset's wait does its table's: held for that,
                # whatever the files say
                out -= self._held_states(name) | self._reset_states(name)
            for entry in state.files_heard.values():
                for scope in tuple(out if entry.states is None else out & entry.states):
                    if entry.version is None or entry.version <= bounds[scope]:
                        # a commit of it, or a change that may be one, still held back: the copy is behind it
                        out.discard(scope)
        return frozen({scope: bounds[scope] for scope in out})

    def _waiting_heard(self, known: _HeardScopes) -> list[tuple[FollowedTable, list[Any]]]:
        """each waiting table whose key names its scope, with its batches heard that ``known`` has not judged: what
        :meth:`_waiting_scopes` reads the scopes of, a batch at a time.

        :param known: the batches judged ahead
        :ptype known: _HeardScopes
        :return: the tables and their batches not judged, in name order
        :rtype: list[tuple[FollowedTable, list[pyarrow.Table]]]
        """
        due: list[tuple[FollowedTable, list[Any]]] = []
        for name in sorted(self._waiting_tables()):
            table = self._tables[name]
            state = self._states[name]
            if table.scope is None or table.scope_in_key is None:
                continue
            judged = known.tables.get(name, (frozenset(), frozenset()))[0]
            # a batch parked for a load's wait names only the states the wait holds already (_take); the keys a wait
            # past the held cap forgot hold their states until the worker names them for the reload
            # (_judge_held_states)
            batches = [
                batch
                for batch in (*state.heard, *_forgotten(state))
                if id(batch) not in judged and batch is not state.parked
            ]
            if batches:
                due.append((table, batches))
        return due

    async def _heard_scopes(
        self, first: Any, known: _HeardScopes = _NO_HEARD_SCOPES, *, drain: bool = True
    ) -> _HeardScopes:
        """drain the inbox, and find the scopes a waiting table's batches heard name (:meth:`_waiting_scopes`) in the
        copy's worker process, until those not yet judged are under :data:`INLINE_KEYS` keys: those the label judges
        itself, on the loop. It ends with a drain and no await after it, so the caller's label, with no await of its
        own, judges every message heard.

        Why the worker: on the loop the scopes of a waiting table's keys heard took 8.6-9.3 ms at 100,000 keys and
        41-91 ms at 1,000,000 (in batches of 200,000 or 1,000; 2026-11-25, macOS arm64, Python 3.14); 0.2 ms at 2,000,
        under the round trip's 0.6-0.8 ms. The hand-off is the batches' scope column copied into IPC on a thread.

        :param first: what ``settled`` answered first: a stamp of no scope labels nothing by scope, so nothing is judged
        :ptype first: Any
        :param known: what an earlier call of this pass judged: those batches are not judged again, and the scopes they
            named stay named for the rest of the pass even if a reset let them go meanwhile (held a pass longer, never
            less)
        :ptype known: _HeardScopes
        :param drain: whether to drain the inbox first; False judges only what was heard before the call, leaving the
            pass's drains where they were (a key heard while the pass plans is judged where it always was)
        :ptype drain: bool
        :return: the batches judged and the scopes they name
        :rtype: _HeardScopes
        """
        while True:
            if drain:
                await self._drained()
            due = self._waiting_heard(known) if _scoped(first) is not None else []
            if sum(batch.num_rows for _, batches in due for batch in batches) < INLINE_KEYS:
                return known
            # function-local, then read-only in the answer: by table, the batches judged and the scopes they name
            tables = dict(known.tables)
            held = list(known.batches)
            for table, batches in due:
                assert table.scope is not None and table.scope_in_key is not None  # noqa: S101 -- _waiting_heard's
                column = table.key[table.scope_in_key]
                blob = await asyncio.to_thread(_column_ipc, batches, column)
                scopes = await self._workers.run(heard_scopes_job, table.scope[1], blob)
                judged, named = tables.get(table.name, (frozenset(), frozenset()))
                tables[table.name] = (judged | {id(batch) for batch in batches}, named | frozenset(scopes))
                held.extend(batches)
            known = _HeardScopes(tables=frozen(tables), batches=tuple(held))

    def _waiting_scopes(
        self, known: _HeardScopes = _NO_HEARD_SCOPES, *, names: frozenset[str] | None = None
    ) -> frozenset[str]:
        """the scopes whose rows a waiting table holds back: a table waiting for a delta file (decision 29), for its
        full after a reset or a schema change, or for the writer's recovery of a lost log (decision 28). Its rows in
        those scopes are as the copy held them, older than the stamp, so the label keeps each such scope at the epoch
        the copy holds it at (:meth:`_label`), as a scope a write in progress holds, and every other table's keys and
        partitions of the scope are held with it (:meth:`_frozen_scopes`): a reader is told stale rows are as old as
        they are, and never reads rows of one scope from two moments under one label.

        Which scopes: each a held key, partition or cleared prefix names; the states a load's wait names
        (:func:`_wait_states`); the states a full waited for reloads (:func:`_reload_states`). A wait whose reach is
        not known (a reset, a lost log, a big commit's file not yet read, a load naming no state, a key whose scope is
        only in its row) holds no scope for what it cannot name: the copy keeps serving the table's rows as it holds
        them, the table's own mark (its generation, :attr:`_current_marks`) still at the epoch it holds them at, and
        every other table's scopes stay current. A table of no scope is labelled by its own mark, which a waiting table
        never moves (:meth:`_catch_up`, :meth:`_relabel`). Except a reset (the owner's ruling of 2026-12-14): a table
        reset and waiting for its full holds every state it held rows of before the reset (:meth:`_reset_states`).

        **Why** (Pace, 2026-12-01: stale is OK, missing is a P0): 0.96.1 held every scope for such a wait, so one table
        whose key names no state (``result_snapshots_by_id``) waiting on the writer held all 1,261 of the reports site's
        scopes, and every report answered empty (cobalt prod 09:23-09:43 2026-12-01).

        :param known: the scopes waiting tables' batches heard name, found ahead in the worker (:meth:`_heard_scopes`):
            each batch it judged is not judged again here
        :ptype known: _HeardScopes
        :param names: only these waiting tables' scopes, and none a table holds by file name without waiting; None for
            every one
        :ptype names: frozenset[str] | None
        :return: the scopes
        :rtype: frozenset[str]
        """
        scopes: set[str] = set()
        waiting = self._waiting_tables()
        # the states of the changes a table holds by file name (decision 58), waiting or not, as its held keys'
        # states: one an epoch. Until each is heard as keys and applied its states stay at the epoch the copy holds
        for name, state in self._states.items() if names is None else ():
            if state.files_heard and name not in waiting and self._tables[name].scope is not None:
                scopes.update(
                    chain.from_iterable(
                        entry.states for entry in state.files_heard.values() if entry.states is not None
                    )
                )
        for name in sorted(waiting if names is None else waiting & names):
            table = self._tables[name]
            if table.scope is None:
                continue
            state = self._states[name]
            scopes.update(self._held_states(name))
            scopes.update(
                chain.from_iterable(entry.states for entry in state.files_heard.values() if entry.states is not None)
            )
            scopes.update(self._reset_states(name))
            at = table.scope_in_key
            column = table.scope[0]
            # a batch parked for a load's wait names only the states the wait holds (_take); the keys a wait past the
            # held cap forgot name the states it reloads, held until the worker names them (_judge_held_states): until
            # then the copy lacks those changes, so their states are not labelled current
            batches = tuple(batch for batch in (*state.heard, *_forgotten(state)) if batch is not state.parked)
            if at is not None:
                judged, named = known.tables.get(name, (frozenset(), frozenset()))
                scopes.update(named)
                for batch in batches:
                    if id(batch) in judged:
                        continue
                    # one a distinct scope (a state) of the batch, never one a key: under INLINE_KEYS keys in all
                    scopes.update(heard_scopes_of(table.scope[1], batch.column(table.key[at])))
            reached = [*state.partitions, *(p for _, cleared in state.cleared for p in cleared)]
            # a prefix naming no state holds none (the table's rows serve as held); one naming its state holds it
            scopes.update(table.scope_of(prefix[column]) for prefix in reached if column in prefix)
        if names is None:
            # a landing's states not yet landed: the reloaded table's rows of them are the copy's from before its full
            scopes.update(self._landing_holds())
        return frozenset(scopes)

    def _frozen_scopes(self, known: _HeardScopes = _NO_HEARD_SCOPES) -> frozenset[str]:
        """the scopes held whole while a table waits: every table's keys, partitions and changes held by file name of
        them stay unapplied, as a write in progress's scopes' do (:meth:`_take`, :meth:`_stage`, :meth:`_still`), until
        the waiting table catches up; they then apply together, in the copy version in which the scope's label moves.
        Each waiting table's held scopes (:meth:`_waiting_scopes`), except a table whose loads' waits hold only their own
        states (:meth:`_light_holds`): only those states, since its other states' keys apply as they come. Holding the
        scopes its heard keys name would hold back those very keys, and the scopes would never be let go.

        **Why** (the owner's ruling of 2026-12-14, after a reports pod 2026-12-06 back filling ``lsf_projections``):
        while that table waited, the label held its states at one version for 18 minutes while 63 copy versions applied
        14.8M other tables' rows of those states. A reader keying an answer by the label read the waiting table's old
        rows beside the other tables' new ones, a combination that never existed in L3, under that label. Late is
        allowed; a label covering rows of two moments is not.

        :param known: the scopes waiting tables' batches heard name, found ahead (:meth:`_heard_scopes`)
        :ptype known: _HeardScopes
        :return: the scopes
        :rtype: frozenset[str]
        """
        # each waiting table with its light holds, or None when its wait holds every scope it names: no table is read
        # by this, it only names which scopes are held
        holds = tuple((name, self._light_holds(name)) for name in self._waiting_tables())
        scopes = {scope for _, light in holds if light is not None for scope in light}
        naming = frozenset(name for name, light in holds if light is None)
        if naming:
            scopes.update(self._waiting_scopes(known, names=naming))
        # a landing's states not yet landed, held whole as a waiting table's are, but in the pass that may land them
        scopes.update(self._landing_holds())
        return frozenset(scopes)

    def _reset_states(self, name: str) -> frozenset[str]:
        """the states a table reset and waiting for its full held rows of before the reset: those it holds a version
        of (:attr:`_state_versions`, metadata, no row read). Its rows of them are of before the reset, so no such
        state's label moves to the reset's epoch, or past it, until the reload lands (:meth:`_waiting_scopes`), and
        every table's rows of them are held with it (:meth:`_frozen_scopes`). Empty for any other wait, and for a table
        that holds no version (read whole from L3 since its last load from the volume), as before.

        **Why** (the owner's ruling of 2026-12-14, for this case alone, over that of 2026-12-01 in
        :meth:`_waiting_scopes`: "a reset holds no scope, its table labelled by its own mark"): right after a reset was
        heard the copy labelled the reset's states current at the reset's epoch while the waiting table still served
        its rows from before it, and a reader going by a state's label alone was told those rows were current.

        :param name: the table
        :ptype name: str
        :return: the states, as scopes
        :rtype: frozenset[str]
        """
        after = self._states[name].full_after
        if after is None or "reset" not in after.reasons:
            return frozenset()
        return frozenset(scope for scope in self._state_versions.get(name, frozen()) if scope is not None)

    def _held_states(self, name: str) -> frozenset[str]:
        """the states a waiting table's waits name and hold back, besides those its keys heard name: each load's
        wait's (:func:`_wait_states`) and the full's it waits for, when that full reloads only some states
        (:func:`_reload_states`). A wait that names none (a reset, a lost log, a record naming no state) adds none: the
        table's rows serve as the copy holds them (:meth:`_waiting_scopes`' why).

        :param name: the table
        :ptype name: str
        :return: the states, as scopes
        :rtype: frozenset[str]
        """
        table = self._tables[name]
        state = self._states[name]
        held: set[str] = set()
        after = state.full_after
        if after is not None and after.judge is None:
            held.update(_reload_states(table, after.scopes) or ())
        for wait in state.file_waits.values():
            held.update(_wait_states(table, wait) or ())
        return frozenset(held)

    def _light_holds(self, name: str) -> frozenset[str] | None:
        """the states a table waiting only for loads' or clears' files holds back, when each wait's record names them
        and the table's key names its state: its other states' changes keep applying, as a write in progress's other
        scopes do (:meth:`_take`, :meth:`_stage`); None when it holds the whole table (any other wait, a full waited
        for, a whole read due, a prefix queued that names no state).

        Why (0.96.1, cobalt prod 2026-12-01): every load names its file unconfirmed in an intent record before its first
        commit, and each such wait held every change of its table. Back-to-back LSF loads left no gap between the waits,
        so lsf_county_projections never applied and its held changes grew to 539,090, past the cap of 500,000 (about
        120,000 keys a load), which sent it waiting for a full. A load writes only the states its prefixes name, so only
        those states' changes need to wait for its file: a change of another state is never ordered against it.

        :param name: the table
        :ptype name: str
        :return: the states held, as scopes; or None
        :rtype: frozenset[str] | None
        """
        state = self._states[name]
        table = self._tables[name]
        if not state.file_waits or state.full_after is not None or state.whole is not None:
            return None
        if table.scope is None or table.scope_in_key is None:
            return None
        held: set[str] = set()
        for wait in state.file_waits.values():
            waited = _wait_states(table, wait) if wait.reach == "prefixes" else None
            if not waited:
                return None
            held.update(waited)
        column = table.scope[0]
        if any(column not in prefix for prefix in (*state.partitions, *(p for _, c in state.cleared for p in c))):
            return None
        return frozenset(held)

    def _named_states(self, name: str, state: _TableState) -> frozenset[str] | None:
        """the states a table's waits, partitions and cleared prefixes name, besides its keys heard: what a wait for
        its full past the held cap reloads with the states those keys name (:meth:`_held_past_cap`); None when one names
        no state, or the table's key does not name its state (the whole table is reloaded, as before 0.96.1).

        :param name: the table
        :ptype name: str
        :param state: its state as the wait begins
        :ptype state: _TableState
        :return: the states, as scopes; or None
        :rtype: frozenset[str] | None
        """
        table = self._tables[name]
        if table.scope is None or table.scope_in_key is None or table.scope[0] not in table.key:
            return None
        held: set[str] = set()
        for wait in state.file_waits.values():
            waited = _wait_states(table, wait)
            if waited is None:
                return None
            held.update(waited)
        column = table.scope[0]
        reached = [*state.partitions, *(p for _, cleared in state.cleared for p in cleared)]
        if any(column not in prefix for prefix in reached):
            return None
        held.update(table.scope_of(prefix[column]) for prefix in reached)
        return frozenset(held)

    def _splittable(self, name: str) -> bool:
        """whether a table's stage may lose some keys and keep the rest: a keyed stage, never a whole read's or a
        partition's.

        :param name: the table
        :ptype name: str
        :return: whether it may
        :rtype: bool
        """
        return (
            bool(self._staged_scope_rows.get(name))
            and name not in self._staged_whole
            and not self._partitions_staged.get(name)
        )

    async def _deferred_scopes(
        self,
        held: frozenset[str],
        *,
        cut: bool = True,
        writing: bool = False,
        fixed: frozenset[str] = frozenset(),
        left: frozenset[str] = frozenset(),
    ) -> _Deferral:
        """the scopes this pass holds back so it stages at most :data:`PASS_STAGE_KEYS` keys newly heard: whole scopes,
        in order, taken while they fit, every other one held as a write in progress's scope is (its keys stay heard,
        its label at the epoch the copy holds it at), for the next pass. A scope already staged is always taken with
        its new keys. Empty when the keys newly heard fit.

        A first scope larger than the bound alone is cut: the pass takes its first :data:`PASS_STAGE_KEYS` keys heard
        (oldest first), holds back the rest, and leaves the scope out of its change (:meth:`_still`), its slice kept
        staged beside the copy unapplied (:meth:`_leave_out`) and the scope labelled at the epoch the copy holds it at:
        "left for the next pass (backlog bound)". The next pass takes that scope's next slice before any other, and
        applies it, every key of it staged, in one change only once no key of it is left heard past the bound: readers
        see the state wholly old, then wholly new, never a commit of it across two applies. A pass always stages
        something (the first scope, whole or cut). Why the cut: :data:`PASS_STAGE_KEYS`; the kept slices are bounded by
        :data:`KEPT_STAGE_ROWS` (:meth:`_leave_out`).

        What earlier passes left staged does not count against the bound. WHY (review, 2026-12-01): a stage kept beside
        the copy (a scope a write in progress holds, its left-out keys kept pass after pass, :meth:`_keep_left_out`) is
        carried up to :data:`KEPT_STAGE_ROWS`, four times the bound: counted, it left no room, and every scope not
        staged already was held back every pass, so one long LSF write stalled every other state's AP updates.

        Every table's keys heard count, one count a scope, on a thread (Arrow,
        :func:`~threetears.core.collections.copy_key_work.heard_scope_counts`):

        - a table whose key names its state: by that key column, as before;
        - a table whose state is only in its rows: each key heard by the state its epoch's delta file holds for it, the
          files' key and state columns read in the copy's worker process (:meth:`_heard_row_scopes`); its keys of a
          scope held back stay heard, as a keyed table's do. A key whose state is not known that way (an epoch naming
          no file, a file missing or unreadable, a row that left the state out, a table not on delta files) counts
          against the bound and is always taken, as before; its row's state is judged as it is read, and a key of a
          scope held back (or a write's) is left pending then (:meth:`_stage_keyed`), so the label never moves past a
          key not applied;
        - a table of no scope (one state, named by no scope a label can hold): counts against the bound and is always
          taken whole, as before (left whole while a write is in progress, :meth:`_take`, so then it does not count).

        The keys always taken count first; the scopes share what room they leave, the first scope still taken (whole,
        or a slice of the room left). Why every table (2026-12-06, a local start, ``diagnosis-serving-cold-start-memory``):
        only tables whose key names the state were counted, so the reports' tables keyed by race alone were passed over,
        and one pass took 1,824,868 keys against the bound of 250,000 and staged 1.44M rows at once; the serving process
        reached 4.96 GiB. Why the files: a key heard names no state, and the state is only in its row; the file the pass
        reads the row from holds it, so its key and state columns are read beside the rest (no L3 read, nothing kept
        across passes), the cost a pass past the bound pays for the bound.

        With the scopes, each such table (waiting for no file) has its batches heard split on a thread into those this
        pass takes and those it holds back (:func:`~threetears.core.collections.copy_key_work.heard_split`,
        :func:`~threetears.core.collections.copy_key_work.heard_split_rows`), so the pass sends only its own scopes'
        keys to be taken (:meth:`_take`). Why: :class:`_Deferral`.

        :param held: the scopes a write in progress holds
        :ptype held: frozenset[str]
        :param cut: whether a scope larger than the bound may be cut (a stamp naming scopes, which can leave one out of
            a change); otherwise it is taken whole, as before 0.96.4
        :ptype cut: bool
        :param writing: whether a write is in progress (a table of no scope is then not taken, :meth:`_take`)
        :ptype writing: bool
        :param fixed: the held states whose finished changes this pass took under the write (order B5): already bound
            by the take (:meth:`_finished_plan`, a state past the bound taken a slice), so never held back or cut here,
            their keys counted first. Held back, their keys would stay heard past the pass that took them, and the
            next pass could no longer tell them finished
        :ptype fixed: frozenset[str]
        :param left: the states the pass's take left in their files for the bound (:meth:`_take_held_files`): held
            back by the pass whatever this judges, so never taken, cut or counted here
        :ptype left: frozenset[str]
        :return: the scopes held back, each table's batches split by them, and the scope cut
        :rtype: _Deferral
        """
        columns: list[tuple[str, Any]] = []  # function-local: a batch's state column each, references
        # function-local: each table's batches heard as counted (the owner's snapshot, references), to split by scope
        heard: dict[str, tuple[Any, ...]] = {}
        # function-local: the same, of each table whose state is only in its rows
        rowed: dict[str, tuple[Any, ...]] = {}
        # the keys heard this pass takes whatever their scope: a table of no scope's
        always = 0
        for name, table in self._tables.items():
            state = self._states[name]
            if state.full_after is not None or state.whole is not None:
                continue
            if state.file_waits and self._light_holds(name) is None:
                continue
            # keys parked behind a write that still holds their scopes are not this pass's (_take leaves them, by the
            # same judgment): they count once a pass takes them
            batches = _unparked(state, held)
            if table.scope is None:
                if not writing:
                    always += sum(batch.num_rows for batch in batches)
                continue
            if table.scope_in_key is None:
                if batches:
                    rowed[name] = batches
                continue
            column = table.key[table.scope_in_key]
            columns.extend((table.scope[1], batch.column(column)) for batch in batches)
            if not state.file_waits and batches:
                heard[name] = batches
        newly = sum(len(column) for _, column in columns) + sum(
            batch.num_rows for batches in rowed.values() for batch in batches
        )
        if newly + always <= PASS_STAGE_KEYS and not left:
            return _NO_DEFERRAL
        keyed = await asyncio.to_thread(heard_scope_counts, columns)
        row_scopes = await self._heard_row_scopes(rowed)
        by_row, unknown = await asyncio.to_thread(row_scope_counts, tuple(row_scopes.values()))
        always += unknown
        # function-local: one entry a scope (a state), never one a key
        merged: dict[str, int] = dict(keyed)
        for scope, keys in by_row:
            merged[scope] = merged.get(scope, 0) + keys
        counts = sorted(merged.items())
        already = frozenset(scope for scopes in self._staged_scopes.values() for scope in scopes if scope is not None)
        # the scope a pass before staged a slice of, still staged: its next slice first, counted against the bound
        part = self._part_staged & already
        room = max(PASS_STAGE_KEYS - always - sum(keys for scope, keys in counts if scope in fixed), 0)
        # the finished states' keys are this pass's first: a scope past the room left is held back, never sliced to none
        took = any(scope in fixed for scope, _ in counts)
        sliced: str | None = None
        sliced_room = 0
        deferred: set[str] = set()  # function-local: one a scope
        # one entry a scope (a state), never one a key: the part-staged scope first, then by scope as counted
        for scope, keys in sorted(counts, key=lambda counted: counted[0] not in part):
            if scope in held or scope in fixed or scope in left or (scope in already and scope not in part):
                continue
            if keys <= room or (not took and not cut):
                room -= keys
                took = True
            elif not took:
                # larger than the bound alone: its first slice now, the rest held back for the next passes
                sliced, sliced_room = scope, room
                room = 0
                took = True
            else:
                deferred.add(scope)
        # the states the take left in their files keep their keys heard here too, split off untaken as a scope held
        # back is. Why (local run 18, 2026-12-08, diagnosis-copy-spins-past-bound-run18): skipped above but not split
        # off, their keys of a table whose state is only in its rows were taken, their rows read and put back, every
        # pass the backlog lasted (337,116 keys a pass)
        scopes = frozenset(deferred) | (left & frozenset(merged))
        if not scopes and sliced is None:
            return _NO_DEFERRAL
        splits: dict[str, _HeardSplit] = {}  # function-local: one a table, frozen when returned
        for name, batches in heard.items():
            table = self._tables[name]
            assert table.scope is not None and table.scope_in_key is not None  # noqa: S101 -- chosen above
            taken, kept, of_cut = await asyncio.to_thread(
                heard_split, table.scope[1], table.key[table.scope_in_key], batches, scopes, sliced, sliced_room
            )
            # the slice's room is shared by every table naming the scope, in table order
            sliced_room -= of_cut
            splits[name] = _HeardSplit(heard=batches, taken=taken, kept=kept)
        for name, batches in rowed.items():
            taken, kept, kept_scopes, of_cut = await asyncio.to_thread(
                heard_split_rows, batches, row_scopes[name], scopes, sliced, sliced_room
            )
            sliced_room -= of_cut
            splits[name] = _HeardSplit(heard=batches, taken=taken, kept=kept, kept_scopes=kept_scopes)
        return _Deferral(
            scopes=scopes, splits=frozen(splits), cut=frozenset((sliced,)) if sliced is not None else frozenset()
        )

    async def _heard_row_scopes(self, rowed: Mapping[str, tuple[Any, ...]]) -> dict[str, Any]:
        """each key heard's scope, of each table whose state is only in its rows: the state its epoch's delta file holds
        for it (:func:`~threetears.core.collections.copy_key_work.heard_row_scopes_of`), the epochs' records read in
        one read of the log (by epoch, :func:`read_changes`) and the files' key and state columns in the copy's worker
        process; null where not known (a table not on delta files: all of it).

        Found once a batch heard: each batch's answer is kept with it on the table's state
        (:attr:`_TableState.heard_scopes`, the record replaced whole), so a later pass plans from it and reads a file
        only for the batches heard since. Read again every pass, a 1,800,000-key backlog cut into passes of 250,000
        read every named file's key and state columns 8 times over (2026-12-06). A batch put back by the stage is a
        new batch: it is looked up once, the first pass that meets it.

        :param rowed: each such table's batches heard (the owner's snapshot)
        :ptype rowed: Mapping[str, tuple[pyarrow.Table, ...]]
        :return: by table, each key heard's scope in the order heard, a null where not known: function-local to the
            caller
        :rtype: dict[str, pyarrow.Array | pyarrow.ChunkedArray]
        """
        found: dict[str, Any] = {}  # function-local: one a table, the caller's
        root = delta_files_root()
        for name, batches in rowed.items():
            table = self._tables[name]
            # function-local: one a batch (never one a key), by the identity of a batch alive in ``batches``: the
            # states the table's state record already holds for it
            known = {id(pair[0]): pair[1] for pair in self._states[name].heard_scopes}
            new = tuple(batch for batch in batches if id(batch) not in known)
            answers = await self._row_scopes_of(table, new, root) if new else pa.nulls(0, pa.string())
            offsets = np.cumsum([0, *(batch.num_rows for batch in new)])
            pairs = tuple((batch, answers.slice(int(offsets[at]), batch.num_rows)) for at, batch in enumerate(new))
            if pairs:
                self._put(name, self._states[name].with_heard_scopes(pairs))
            known.update((id(batch), scopes) for batch, scopes in pairs)
            found[name] = pa.chunked_array([known[id(batch)] for batch in batches], pa.string())
        return found

    async def _row_scopes_of(self, table: FollowedTable, batches: tuple[Any, ...], root: Path | None) -> Any:
        """each key of ``batches`` (a table whose state is only in its rows) and its scope, read once
        (:meth:`_heard_row_scopes`): the epochs' records in one read of the log, the named files' key and state
        columns in the copy's worker process; null where not known.

        :param table: the table
        :ptype table: FollowedTable
        :param batches: the batches heard not looked up before
        :ptype batches: tuple[pyarrow.Table, ...]
        :param root: the delta files' root, None when there are none
        :ptype root: pathlib.Path | None
        :return: each key's scope in the order of ``batches``
        :rtype: pyarrow.Array
        """
        count = sum(batch.num_rows for batch in batches)
        epochs = (
            await asyncio.to_thread(heard_epochs_of, batches)
            if table.delta_files and self._changes is not None and root is not None
            else ()
        )
        records = await read_changes(self._changes, table.name, epochs) if epochs and self._changes is not None else ()
        named = tuple(
            (epoch, record.delta_file)
            for epoch, record in zip(epochs, records, strict=True)
            if record is not None and record.delta_file is not None
        )
        if not named or table.scope is None:
            return pa.nulls(count, pa.string())
        blob = await asyncio.to_thread(joined_ipc, batches, _heard_schema(table.key))
        answer = await self._workers.run(
            heard_row_scopes_job,
            table.name,
            tuple(table.key),
            frozenset(table.instant_keys),
            tuple(table.scope),
            blob,
            named,
            str(root),
        )
        return from_ipc(answer).column(_SCOPE).combine_chunks()

    def _take(
        self,
        held: frozenset[str],
        *,
        writing: bool,
        splits: Mapping[str, _HeardSplit] = _NO_SPLITS,
        writes: frozenset[str] | None = None,
        fixed: frozenset[int] = frozenset(),
        whole_held: frozenset[str] | None = None,
    ) -> tuple[dict[str, tuple[Any, ...]], dict[str, str], dict[str, list[Mapping[str, str]]]]:
        """take what was heard for this pass (the owner's snapshot), leaving pending what a write in progress holds.

        Each table's batches heard are taken whole, as references (nothing copied): the pass splits them on a thread
        (:func:`_taken`), and puts back as one new batch the keys of a scope the write holds whose key names it. A
        key whose scope only its row names is taken, and left after its row is read (:meth:`_stage_keyed`). A table of
        no scope is left whole while any write is in progress, but for the batches of its finished changes this pass
        took to its committed bound (``fixed``, order B5). A table to read whole is taken only at a settled stamp,
        or on the first start (nothing to keep: its held scopes are read once the write commits). A table waiting for
        a delta file or for its full is never taken: what was heard of it is held, in order, until it reads or is
        reloaded.

        :param held: the scopes the write holds
        :ptype held: frozenset[str]
        :param writing: whether a write is in progress
        :ptype writing: bool
        :param splits: each table's batches heard split by the scopes this pass holds back (:meth:`_deferred_scopes`):
            the held-back ones stay heard, untaken, while the table's batches still begin with those split
        :ptype splits: Mapping[str, _HeardSplit]
        :param writes: the scopes the write itself holds (``held`` less those held back for the bound): a batch parked
            behind a write stays heard, untaken, while it holds every scope the batch was parked under
            (:func:`_write_parked`); None parks nothing
        :ptype writes: frozenset[str] | None
        :param fixed: the batches of finished changes this pass took (:attr:`_FinishedTake.fixed`), by identity
        :ptype fixed: frozenset[int]
        :param whole_held: the scopes a scoped table's whole read waits on (the write's and the bound's); None:
            ``held``. Never a wait's (:meth:`_frozen_scopes`): a waiting table's own whole read ends its wait, so waiting
            on its own scopes it would never be read
        :ptype whole_held: frozenset[str] | None
        :return: each table's batches taken, the tables read whole and why, and the partitions taken
        :rtype: tuple[dict[str, tuple[Any, ...]], dict[str, str], dict[str, list[Mapping[str, str]]]]
        """
        pending: dict[str, tuple[Any, ...]] = {}
        partitions: dict[str, list[Mapping[str, str]]] = {}
        whole: dict[str, str] = {}
        blocks_whole = held if whole_held is None else whole_held
        for name, table in self._tables.items():
            if writing and table.scope is None:
                state = self._states[name]
                mine = tuple(batch for batch in state.heard if id(batch) in fixed)
                if mine and not state.waiting and state.whole is None:
                    pending[name] = mine
                    self._put(name, state.heard_now(tuple(batch for batch in state.heard if id(batch) not in fixed)))
                continue
            state = self._states[name]
            if state.full_after is not None:
                # waiting for its full: what was heard of it is judged against the full once it is reloaded
                continue
            if state.whole is not None:
                why = state.whole
                # a scoped table is read whole again only once no scope is held (a withheld one's rows are part way)
                if (writing or (blocks_whole and table.scope is not None)) and why not in ("cold_start", "reset"):
                    continue
                whole[name] = why
                self._put(name, state.covered_by_whole(None))
                # the whole read holds every file the table waited for
                self._end_file_waits(name, f"the table is read whole ({why})")
                continue
            light = self._wait_held.get(name)
            if state.file_waits and light is None:
                # waiting for a delta file: its keys and partitions stay held, in order, until it reads
                continue
            # a table whose loads' waits hold only their own states: those states' keys stay held, as a write in
            # progress's scopes do (_stage), and every other state's are taken; a batch parked for those states alone
            # is taken again only beside something heard since
            # keys parked behind a write stay heard, untaken, while it holds every scope they were parked under:
            # taken, each would only be put back (never a waiting table's: _write_parked)
            parked = _write_parked(state, writes)
            batches = _unparked(state, writes)
            kept: tuple[Any, ...] = ()
            kept_scopes: tuple[tuple[Any, Any], ...] = ()
            split = splits.get(name)
            if light is None and split is not None and split.leads(batches):
                # the scopes held back for the bound stay heard as they were, never sent to be taken; what was heard
                # since the split is taken whole (its held-back keys left pending as a write's are). A batch held back
                # keeps its keys' states as found (_heard_row_scopes): no later pass reads a file for them
                kept = split.kept
                kept_scopes = split.kept_scopes
                batches = (*split.taken, *batches[len(split.heard) :])
            if batches and not (light is not None and all(batch is state.parked for batch in batches)):
                pending[name] = batches
            else:
                batches = ()
            parts = state.partitions
            column = table.scope[0] if table.scope is not None else None
            table_held = held if light is None else held | light
            if table_held:
                # a partition naming its scope is judged by it; one whose scope is in its rows only is judged as it is
                # read (:meth:`_stage_partitions`), and put back if a held scope turns up
                go = [
                    p for p in parts if column is None or column not in p or table.scope_of(p[column]) not in table_held
                ]
            else:
                go = list(parts)
            if go:
                partitions[name] = go
            if batches or go:
                # what this pass takes leaves the table's state in one replacement
                left = tuple(p for p in parts if p not in go) if go else parts
                if parked is not None:
                    kept = (parked, *kept)
                taken = state.heard_now(kept).with_heard_scopes(kept_scopes) if batches else state
                self._put(name, replace(taken, partitions=left))
        return pending, whole, partitions

    async def _still(
        self, first: Any, second: Any, *, bound: frozenset[str] = frozenset(), waiting: frozenset[str] = frozenset()
    ) -> bool:
        """whether a change is left to apply at ``first``: every stage, less the keys of each scope the stamp did not
        hold still for.

        A stamp that names no scope must be the same whole. Otherwise a staged scope that moved between the two reads,
        or that a write in progress now holds, is left out of this change: a keyed stage loses those scopes' keys alone,
        the rest of it is applied, and the label keeps each scope left out at the epoch the copy holds it at
        (:meth:`_label`). The keys of a scope that only moved (a commit, nothing held now) are kept staged beside the
        copy for the next pass, which tops them up with the keys heard since and judges the scope again by its own
        epoch (:meth:`_leave_out`); a keyed stage every key of is such is kept whole, in place, none of it applied.
        Those of a scope a write now holds (or a commit withheld) go back pending, read again once the write commits,
        as a stage holding a scope a write took always is (:meth:`_catch_up`); a keyed stage every key of is such is
        forgotten whole.

        A stage of finished loads' changes (order B5 of design "the copy applies finished loads under a write", 2.4:
        :meth:`_fixed_scopes`, staged from the files those loads' writes saved, each change's version at most its
        state's committed bound at the stamp it was staged at) is fixed when staged: a commit or a write begun since
        cannot change its rows, and a commit is never undone. So it is never left out, put back or forgotten because
        its scope moved or a write still holds it; it is applied, unless its state is staged in part (``bound``,
        :attr:`_finished_cut`), when it is kept staged beside the copy like any state staged in part.

        A stage read from L3 that cannot be split by key (a partition's) or a table of no scope (unless its stage is of
        finished changes) is judged as a whole: when the stamp did not hold still for it, it alone is forgotten, its
        keys and partitions read again (never more than its change), its scopes left out of the label, and the pass
        applies every other table (design 2.4). A whole read's stage keeps the older rule (read again, it would be a
        whole read again): nothing is applied, and a write holding it forgets its stage.

        Why per scope: a pass that read for minutes while an LSF load committed a state every ~13 s found some staged
        scope moved on every pass, and kept every stage for the next; the pages froze for the rest of the night
        (reports' burst replay, 2026-11-23: 21 passes in a row kept their stages, none applied after 10:42). Why a
        stage alone (order B5): local run 16 (2026-12-07) lost 27 passes of 200-250k keys each, 16-61 s of staging
        apiece, to a pass judged whole for one table's stage while back-to-back loads moved the stamp.

        :param first: what ``settled`` answered before the pass read
        :ptype first: Any
        :param second: what it answered after
        :ptype second: Any
        :param bound: the scope this pass staged a slice of, past :data:`PASS_STAGE_KEYS` alone
            (:meth:`_deferred_scopes`, :meth:`_finished_plan`): left out of the change as a scope that only moved is,
            its keys kept staged beside the copy, so the state applies once, whole. Never put back pending
        :ptype bound: frozenset[str]
        :param waiting: the scopes waiting tables hold whole now (:meth:`_frozen_scopes`), a finished stage's too: a
            keyed stage's keys of them are left out as a scope that only moved is, kept staged beside the copy until the
            waiting table catches up, so no other table's rows of them change under a label that holds them; a
            partition's stage holding one is forgotten, read again once the wait ends. A whole read's stage is not
            judged by them: a whole read waits on none of them (:meth:`_take`), and left out its rows would be missing
        :ptype waiting: frozenset[str]
        :return: whether to apply
        :rtype: bool
        """
        self._leaving = frozen()
        self._returning = frozen()
        self._leaving_whole = frozenset()
        self._left_scopes = frozenset()
        a, b = _scoped(first), _scoped(second)
        if a is None or b is None:
            return bool(second == first)
        (epochs_a, _), (epochs_b, held_b) = a, b
        unsettled = isinstance(second, Unsettled)
        moved = {scope for scope in set(epochs_a) | set(epochs_b) if epochs_a.get(scope) != epochs_b.get(scope)}
        whole_moved = bool(moved) or (unsettled != isinstance(first, Unsettled))
        # held_b at a settled stamp: the scopes a commit withheld, never applied until a later commit moves them; a
        # state staged in part (bound) is left out as one that only moved is, its slices kept staged
        stopped = frozenset(moved) | held_b
        forget: list[str] = []
        every_left: set[str] = set()
        left: set[str] = set()
        leaving: dict[str, Any] = {}
        returning: dict[str, Any] = {}
        whole_rule = False
        for name, scopes in list(self._staged_scopes.items()):
            fixed = self._fixed_scopes(name)
            if None in scopes:
                if None in fixed or not (unsettled or whole_moved):
                    continue
                if name in self._staged_whole:
                    whole_rule = True
                    continue
                # an L3 stage of a table of no scope (or keys of no known state): it alone is read again
                forget.append(name)
                left.update(scope for scope in scopes if scope is not None)
                continue
            frozen_here = waiting if name not in self._staged_whole else frozenset()
            hit = frozenset(
                scope
                for scope in scopes
                if scope is not None
                and ((scope in stopped and scope not in fixed) or scope in bound or scope in frozen_here)
            )
            if not hit:
                continue
            if not self._splittable(name):
                # a whole read's or a partition's stage is never split: the stamp is judged for it as a whole
                if name in self._staged_whole:
                    whole_rule = True
                    continue
                forget.append(name)
                left.update(scope for scope in scopes if scope is not None)
                continue
            left.update(hit)
            rows, pairs = self._staged_scope_rows[name], self._staged_heard.get(name, ())
            # a scope a write holds now (or a commit withheld): its keys go back pending, as ever; one that only moved,
            # or a finished state staged in part, keeps its keys staged (:meth:`_leave_out`)
            taken = frozenset(scope for scope in hit if scope in held_b and scope not in fixed)
            moved_only = hit - taken
            if taken:
                keys, every = await self._leaving_keys(self._tables[name], rows, pairs, taken)
                if every:
                    forget.append(name)
                    continue
                if keys.num_rows:
                    returning[name] = keys
            if moved_only:
                keys, every = await self._leaving_keys(self._tables[name], rows, pairs, moved_only)
                if every and not taken:
                    every_left.add(name)
                elif keys.num_rows:
                    leaving[name] = keys
        if whole_rule:
            # nothing applies this pass: a stage holding a scope a write took is forgotten (its keys read again once
            # the write commits); one whose scope only moved is kept, its keys heard again topping it up. A stage of
            # finished changes is neither
            if unsettled or held_b:
                self._forget_tables_now(
                    [
                        name
                        for name, scopes in self._staged_scopes.items()
                        if self._held_back(scopes - self._fixed_scopes(name), held_b, writing=unsettled)
                    ]
                )
            return False
        if forget:
            log.info(
                "copy follower left some tables' stages out of a change: the stamp moved under them while it was read",
                extra={"extra_data": {"forgotten": sorted(forget), "left_scopes": len(left)}},
            )
        self._forget_tables_now(forget)
        self._leaving = frozen(leaving)
        self._returning = frozen(returning)
        self._leaving_whole = frozenset(every_left)
        self._left_scopes = frozenset(left)
        # a pass whose every stage was forgotten has nothing to apply; one that staged nothing (a relabel) may
        return not forget or bool(self._staged)

    async def _leave_out(self) -> None:
        """take out of each stage the keys :meth:`_still` left out of the change, and keep them staged beside the copy
        for the next pass (:class:`_Keeping`): their keys alone are copied aside (by key in the in-process copy, never
        its stage whole; the shared copy's pages as references, the change's other keys left), the change leaves them,
        and once the change applied the copy aside is moved back as the table's stage, by name
        (:meth:`_keep_left_out`). A stage every key of is left out is held aside whole, in place. The next pass tops a
        kept stage up with only the keys heard since (a key heard again at an epoch staged is not read again,
        :func:`_taken`) and judges its scopes again by their own epochs, so a pass costs the change since, not the
        backlog (reports' replay run 20, 2026-11-28: a stage unstaged and read again every pass grew to 97k keys
        and passes of 50-70 s, AP's keys behind it past the 30 s bound).

        Past :data:`KEPT_STAGE_ROWS` rows carried, a table's left-out keys go back pending at the epochs they were
        staged from instead, the next pass staging them again from their files by key: never a whole read. A table
        holding a state staged in slices (:attr:`_part_staged`) is the exception (:meth:`_part_past_keep`): put back,
        its slices would be staged again from the first, past the bound again, never applied.

        :return: nothing
        :rtype: None
        """
        leaving, self._leaving = self._leaving, frozen()
        returning, self._returning = self._returning, frozen()
        every, self._leaving_whole = self._leaving_whole, frozenset()
        # function-local, then read-only once set: by table, what this call keeps, set on what is kept now once the
        # awaits below are done (a copy of ``_keeping`` taken here would bring back anything let go meanwhile)
        keeping: dict[str, _Keeping] = {}
        returned: dict[str, int] = {}
        for name, keys in returning.items():
            # a scope a write holds now: its keys go back pending at the epochs they were staged from
            if name in self._staged:
                await self._unstage_back(name, keys)
                returned[name] = keys.num_rows
        for name in sorted(every):
            change = self._staged.get(name)
            if change is None:
                continue
            pairs = self._staged_heard.get(name, ())
            carry = self._kept_carry.get(name, 0) + _stage_rows(self._staged_scope_rows.get(name, ()))
            if carry > KEPT_STAGE_ROWS and self._part_past_keep(name, carry):
                returned[name] = sum(batch.num_rows for batch in pairs)
                continue
            if carry > KEPT_STAGE_ROWS and not self._staged_scopes.get(name, frozenset()) & self._part_staged:
                returned[name] = sum(batch.num_rows for batch in pairs)
                self._forget_tables_now([name])
                continue
            if carry > KEPT_STAGE_ROWS:
                # the sliced state within its own bound keeps its slices; every other state's kept keys go back
                returned[name] = await self._put_back_unsliced(name, self._staged_scopes.get(name, frozenset()))
                pairs = self._staged_heard.get(name, ())
            schema = _heard_schema(self._tables[name].key)
            keeping[name] = _Keeping(
                change=change,
                pairs=_joined(pairs, schema),
                scopes=pa.concat_tables(self._staged_scope_rows.get(name, ())),
                scope_set=self._staged_scopes.get(name, frozenset()),
                carry=self._kept_carry.get(name, 0),
                copies=(),
                scope_counts=self._staged_scope_counts.get(name, _NO_COUNTS),
            )
            # held aside: neither applied nor dropped by this change
            self._staged = without_entry(self._staged, name)
            self._staged_heard = without_entry(self._staged_heard, name)
            self._staged_scope_rows = without_entry(self._staged_scope_rows, name)
            self._staged_scope_counts = without_entry(self._staged_scope_counts, name)
            self._staged_scopes = without_entry(self._staged_scopes, name)
        for name, keys in leaving.items():
            change = self._staged.get(name)
            if change is None:
                continue
            carry = self._kept_carry.get(name, 0) + _stage_rows(self._staged_scope_rows.get(name, ()))
            if carry > KEPT_STAGE_ROWS and self._part_past_keep(name, carry):
                returned[name] = returned.get(name, 0) + keys.num_rows
                continue
            if carry > KEPT_STAGE_ROWS and not self._staged_scopes.get(name, frozenset()) & self._part_staged:
                await self._unstage_back(name, keys)
                returned[name] = returned.get(name, 0) + keys.num_rows
                continue
            table = self._tables[name]
            if carry > KEPT_STAGE_ROWS:
                # the sliced state within its own bound keeps its slices; every other state left out goes back
                sliced = self._part_staged & self._staged_scopes.get(name, frozenset())
                returned[name] = returned.get(name, 0) + await self._put_back_unsliced(
                    name, self._left_scopes & self._staged_scopes.get(name, frozenset())
                )
                keys, _ = await self._leaving_keys(
                    table,
                    self._staged_scope_rows.get(name, ()),
                    self._staged_heard.get(name, ()),
                    sliced & self._left_scopes,
                )
                if not keys.num_rows:
                    continue
            stages = [stage for stage in (change.keys, change.rows) if stage is not None]
            copies = tuple((stage, f"{stage}{_KEPT_STAGE_SUFFIX}") for stage in stages)
            kept = await self._without_keys(
                table, self._staged_heard.get(name, ()), self._staged_scope_rows.get(name, ()), keys
            )
            # the copy aside holds the left-out keys alone: by key in a backend that copies rows (never its stage
            # whole), by the change's other keys left in one that copies page references (copy_stage_keys)
            applied = kept.pairs.select(list(table.key))
            for stage, aside in copies:
                await asyncio.to_thread(self._backend.copy_stage_keys, stage, aside, name, table.key, keys, applied)
            await asyncio.to_thread(self._backend.unstage_keys, stages, name, table.key, keys)
            keeping[name] = _Keeping(
                change=change,
                pairs=kept.back,
                scopes=kept.back_scopes,
                scope_set=kept.back_scope_set,
                carry=carry - kept.back_scopes.num_rows,
                copies=copies,
                scope_counts=frozen(_scope_counts(kept.back_scopes)),
            )
            self._staged_heard = with_entry(self._staged_heard, name, (kept.pairs,))
            self._staged_scope_rows = with_entry(self._staged_scope_rows, name, (kept.scopes,))
            self._staged_scope_counts = with_entry(
                self._staged_scope_counts,
                name,
                _counts_moved(self._staged_scope_counts.get(name, _NO_COUNTS), less=_scope_counts(kept.back_scopes)),
            )
            self._staged_scopes = with_entry(self._staged_scopes, name, frozenset(kept.scope_set))
        self._keeping = with_entries(self._keeping, keeping)
        if leaving or returning or every:
            log.info(
                "copy follower left scopes out of a change: the stamp moved under them while the change was read",
                extra={
                    "extra_data": {
                        "left_keys": {
                            name: sum(keys.num_rows for keys in (leaving.get(name), returning.get(name)) if keys)
                            for name in sorted({*leaving, *returning})
                        },
                        "kept_whole": sorted(name for name in every if name in keeping),
                        "kept_keys": {name: held.pairs.num_rows for name, held in sorted(keeping.items())},
                        "kept_rows": {name: held.scopes.num_rows for name, held in sorted(keeping.items())},
                        "kept_carry": {name: held.carry for name, held in sorted(keeping.items())},
                        "put_back_keys": dict(sorted(returned.items())),
                        "left_scopes": len(self._left_scopes),
                    }
                },
            )

    def _part_past_keep(self, name: str, carry: int) -> bool:
        """``name``'s stage holds a state staged in slices (:attr:`_part_staged`) whose own staged rows pass
        :data:`KEPT_STAGE_ROWS`: the state is too large to stage beside the copy, a slice a pass, and apply whole. With
        fulls for the table it waits for the writer's full of the states its keys name instead, as a table waiting for
        a delta file past :data:`HELD_WHILE_WAITING_CAP` does (``held_past_cap``, :meth:`_wait_for_reload`, the writer
        asked to fold them, :meth:`_ask_for_states`), forgetting its stage and its keys heard, reading nothing from L3;
        the copy serves those states as it held them meanwhile (stale, never missing). Without fulls there is nothing
        else to wait for: the stage is kept past the bound, the state applied whole once staged (never put back: its
        slices would start again from the first, the state never applied), said at WARNING.

        Why the full (a start's backlog, 2026-12-02): one state's keys past :data:`KEPT_STAGE_ROWS` are some six of a
        night's loads (~175k rows each) behind; the writer folds them into the state's part once, and the copy loads
        it, cheaper than replaying them a slice a pass.

        The bound is the sliced state's own rows, never the stage's carry summed over every state (the owner's ruling:
        one state past the bound waits for its full). Why: a stage of many states each under the bound carries past it
        together, and judged by the whole carry a load's 1,100,000-key backlog over ten states of ~110,000 keys each
        (one of them sliced) waited for a full it never needed, the writer asked for every state
        (``test_the_held_cap_counts_only_keys_heard_after_a_wait_began_never_the_backlog_before_it`` with records of
        the writer's bound, 2026-12-18). Read off the stage's rows of each scope, counted as its slices were staged
        (:attr:`_staged_scope_counts`): a number, no row of the stage read.

        :param name: the table
        :ptype name: str
        :param carry: the rows its stage carries (said in the log)
        :ptype carry: int
        :return: whether it now waits for the full (its stage forgotten); False when it does not hold a state staged in
            slices, when that state's own rows are within the bound, or when it keeps it past the bound
        :rtype: bool
        """
        part = frozenset(scope for scope in self._staged_scopes.get(name, frozenset()) if scope in self._part_staged)
        if not part:
            return False
        counts = self._staged_scope_counts.get(name, _NO_COUNTS)
        sliced = sum(counts.get(scope, 0) for scope in part)
        if sliced <= KEPT_STAGE_ROWS:
            return False
        if self._fulls is None or name not in self._fulls.tables:
            log.warning(
                "a copy follower's stage of a state staged in slices carries past its bound and has no full to wait "
                "for instead: it keeps the stage until the state is whole",
                extra={
                    "extra_data": {
                        "table": name,
                        "carry": carry,
                        "sliced_rows": sliced,
                        "bound": KEPT_STAGE_ROWS,
                        "cut": sorted(self._part_staged),
                    }
                },
            )
            return False
        log.warning(
            "a copy follower's stage of a state staged in slices carries past its bound: it waits for the writer's "
            "full of the states it holds instead, reading nothing from L3",
            extra={
                "extra_data": {
                    "table": name,
                    "carry": carry,
                    "sliced_rows": sliced,
                    "bound": KEPT_STAGE_ROWS,
                    "cut": sorted(self._part_staged),
                }
            },
        )
        self._wait_for_reload(name, "held_past_cap", None, name_states=True)
        return True

    async def _unstage_back(self, name: str, keys: Any) -> None:
        """take ``keys`` out of ``name``'s stage and put them back pending at the epochs they were staged from: the next
        pass stages them again from their files (never from L3), at a stamp that holds their scope still.

        :param name: the table
        :ptype name: str
        :param keys: the keys (key columns as text)
        :ptype keys: pyarrow.Table
        :return: nothing
        :rtype: None
        """
        change = self._staged[name]
        table = self._tables[name]
        stages = [stage for stage in (change.keys, change.rows) if stage is not None]
        await asyncio.to_thread(self._backend.unstage_keys, stages, name, table.key, keys)
        kept = await self._without_keys(
            table, self._staged_heard.get(name, ()), self._staged_scope_rows.get(name, ()), keys
        )
        self._put_back(name, kept.back, keys.num_rows)
        # their states' keys are heard again: not staged from finished changes alone any more (order B5)
        self._unmark_finished(frozenset(kept.back_scope_set))
        self._staged_heard = with_entry(self._staged_heard, name, (kept.pairs,))
        self._staged_scope_rows = with_entry(self._staged_scope_rows, name, (kept.scopes,))
        self._staged_scope_counts = with_entry(
            self._staged_scope_counts,
            name,
            _counts_moved(self._staged_scope_counts.get(name, _NO_COUNTS), less=_scope_counts(kept.back_scopes)),
        )
        self._staged_scopes = with_entry(self._staged_scopes, name, frozenset(kept.scope_set))

    async def _put_back_unsliced(self, name: str, scopes: AbstractSet[str | None]) -> int:
        """of ``name``'s stage past :data:`KEPT_STAGE_ROWS`, holding a state staged in slices within its own bound, the
        keys of ``scopes`` but the sliced states' taken out and put back pending at the epochs they were staged from
        (:meth:`_unstage_back`), as any stage past the bound's left-out keys are: the sliced state keeps its slices, and
        the stage does not grow past the bound while it is sliced.

        :param name: the table
        :ptype name: str
        :param scopes: the scopes whose keys may go back
        :ptype scopes: AbstractSet[str | None]
        :return: how many keys went back
        :rtype: int
        """
        others = frozenset(scope for scope in scopes if scope is not None and scope not in self._part_staged)
        if not others:
            return 0
        keys, _ = await self._leaving_keys(
            self._tables[name], self._staged_scope_rows.get(name, ()), self._staged_heard.get(name, ()), others
        )
        if keys.num_rows:
            await self._unstage_back(name, keys)
        return int(keys.num_rows)

    async def _keep_left_out(self) -> None:
        """once the change applied (or nothing of it is): each kept stage of :meth:`_leave_out` is its table's stage
        again, with its bookkeeping, for the next pass to top up. The carry of every other table's stage ends with the
        apply.

        :return: nothing
        :rtype: None
        """
        keeping, self._keeping = self._keeping, frozen()
        for name, held in sorted(keeping.items()):
            for stage, aside in held.copies:
                # the change dropped the stage it applied: its copy aside, the left-out keys alone, takes its name,
                # moved by name (no row read), so no copy aside is left behind
                await asyncio.to_thread(self._backend.move_stage, aside, stage)
            self._staged = with_entry(self._staged, name, held.change)
            self._staged_heard = with_entry(self._staged_heard, name, (held.pairs,))
            self._staged_scope_rows = with_entry(self._staged_scope_rows, name, (held.scopes,))
            self._staged_scope_counts = with_entry(self._staged_scope_counts, name, held.scope_counts)
            self._staged_scopes = with_entry(self._staged_scopes, name, held.scope_set)
        self._kept_carry = frozen({name: held.carry for name, held in keeping.items()})

    def _let_kept_go(self, names: AbstractSet[str] | None = None) -> None:
        """the kept stages of :meth:`_leave_out` not to be kept (a reset or reload of their table, lost stages, or a
        pass that failed after leaving them out): their keys go back pending at the epochs they were staged from, read
        again by key from their files, and their stages aside (or held in place) are dropped by the next pass.

        :param names: the tables; None for every one kept
        :ptype names: AbstractSet[str] | None
        :return: nothing
        :rtype: None
        """
        going = [name for name in self._keeping if names is None or name in names]
        # their keys go back heard: a state of them is no longer staged from finished changes alone (order B5)
        self._unmark_finished(
            frozenset(chain.from_iterable(self._keeping[name].scope_set for name in going)), frozenset(going)
        )
        for name in going:
            held = self._keeping[name]
            self._keeping = without_entry(self._keeping, name)
            self._put_heard_back(name, (held.pairs,))
            dropped = (
                [aside for _, aside in held.copies]
                if held.copies
                else [stage for stage in (held.change.keys, held.change.rows) if stage is not None]
            )
            self._dropping = self._dropping | frozenset(dropped)
        self._kept_carry = without_entries(self._kept_carry, going)

    async def _staged_versions(self) -> dict[str, dict[str | None, str]]:
        """before an apply, each staged opted-in table's states at the newest epoch a staged key of each was staged
        from (:meth:`_newest_by_scope`, in the copy's worker): what :meth:`_hold_state_versions` takes once the apply holds them.

        :return: by table, each state's newest epoch or :data:`_VERSION_UNKNOWN`
        :rtype: dict[str, dict[str | None, str]]
        """
        versions: dict[str, dict[str | None, str]] = {}
        for name, pairs in self._staged_heard.items():
            if name not in self._state_versions or name in self._staged_whole:
                continue
            versions[name] = await self._newest_by_scope(
                self._tables[name], pairs, self._staged_scope_rows.get(name, ())
            )
        return versions

    async def _leaving_keys(
        self, table: FollowedTable, scopes: Sequence[Any], pairs: Sequence[Any], hit: frozenset[str]
    ) -> tuple[Any, bool]:
        """the keys of a keyed stage with a row of a scope in ``hit`` (the stamp moved under it), and whether that is
        every key staged (:func:`~threetears.core.collections.copy_key_work.leaving_keys_of`), in the copy's worker
        process; under :data:`INLINE_KEYS` keys here, on the loop.

        Why the worker: on a thread it took 14.7 ms of the serving process's CPU at 100,000 staged keys and 163 ms at
        1,000,000 (2026-11-25, macOS arm64, Python 3.14); 0.4 ms at 2,000, under the round trip's 0.6-0.8 ms.

        :param table: the table
        :ptype table: FollowedTable
        :param scopes: the stage's keys with their scopes
        :ptype scopes: Sequence[pyarrow.Table]
        :param pairs: the stage's keys at their epochs: every key staged
        :ptype pairs: Sequence[pyarrow.Table]
        :param hit: the scopes left out
        :ptype hit: frozenset[str]
        :return: the keys leaving (key columns as text) and whether they are every key staged
        :rtype: tuple[pyarrow.Table, bool]
        """
        key = list(table.key)
        if sum(rows.num_rows for rows in (*scopes, *pairs)) < INLINE_KEYS:
            staged = pa.concat_tables([pair.select(key) for pair in pairs]) if pairs else None
            return leaving_keys_of(key, pa.concat_tables(scopes), staged, _scope_array(hit))
        scopes_ipc, pairs_ipc = await asyncio.to_thread(
            lambda: (
                ipc_bytes(pa.concat_tables(scopes)),
                ipc_bytes(pa.concat_tables([pair.select(key) for pair in pairs])) if pairs else b"",
            )
        )
        leaving, every = await self._workers.run(
            leaving_keys_job, tuple(key), scopes_ipc, pairs_ipc, tuple(sorted(hit))
        )
        return from_ipc(leaving), every

    async def _without_keys(
        self, table: FollowedTable, pairs: Sequence[Any], scopes: Sequence[Any], keys: Any
    ) -> _Kept:
        """a keyed stage's bookkeeping less ``keys`` (:func:`~threetears.core.collections.copy_key_work.without_keys_of`),
        in the copy's worker process; under :data:`INLINE_KEYS` keys here, on the loop.

        Why the worker: on a thread it took 12.6 ms of the serving process's CPU at 100,000 staged keys and 156 ms at
        1,000,000 (2026-11-25, macOS arm64, Python 3.14); 0.4 ms at 2,000, under the round trip's 0.6-0.8 ms.

        :param table: the table
        :ptype table: FollowedTable
        :param pairs: the stage's keys at their epochs
        :ptype pairs: Sequence[pyarrow.Table]
        :param scopes: the stage's keys with their scopes
        :ptype scopes: Sequence[pyarrow.Table]
        :param keys: the keys taken out (key columns as text)
        :ptype keys: pyarrow.Table
        :return: what is kept, and what goes back
        :rtype: _Kept
        """
        schema = _heard_schema(table.key)
        if sum(rows.num_rows for rows in (*pairs, *scopes)) + keys.num_rows < INLINE_KEYS:
            back, kept, kept_scopes, scope_set, back_scopes, back_set = without_keys_of(
                table.key, _joined(pairs, schema), pa.concat_tables(scopes) if scopes else None, keys
            )
        else:
            heard_ipc, scopes_ipc, keys_ipc = await asyncio.to_thread(
                lambda: (
                    joined_ipc(pairs, schema),
                    ipc_bytes(pa.concat_tables(scopes)) if scopes else b"",
                    ipc_bytes(keys),
                )
            )
            back, kept, kept_scopes, scope_set, back_scopes, back_set = without_keys_answer(
                await self._workers.run(without_keys_job, tuple(table.key), heard_ipc, scopes_ipc, keys_ipc)
            )
        return _Kept(
            back=back,
            pairs=kept,
            scopes=pa.table({}) if kept_scopes is None else kept_scopes,
            scope_set=frozenset(scope_set),
            back_scopes=pa.table({}) if back_scopes is None else back_scopes,
            back_scope_set=frozenset(back_set),
        )

    async def _newest_by_scope(
        self, table: FollowedTable, pairs: Sequence[Any], scopes: Sequence[Any]
    ) -> dict[str | None, str]:
        """each scope's newest epoch among the staged keys of it (decision 32's held version), :data:`_VERSION_UNKNOWN`
        when one of them was heard with no epoch that orders it
        (:func:`~threetears.core.collections.copy_key_work.newest_by_scope_of`), in the copy's worker process; under
        :data:`_TAKEN_INLINE_KEYS` keys here, on the loop.

        Why the worker: on a thread it took 51 ms of the serving process's CPU at 100,000 staged keys and 649 ms at
        1,000,000 (2026-11-25, macOS arm64, Python 3.14); through the worker, 3.2 ms and 22 ms. Its fixed cost is
        higher than the other jobs': here 0.5-0.7 ms at 250-1,000 keys (500-2,000 rows of pairs and scopes) and 1.8 ms
        at 2,000, against the round trip's 0.6-0.8 ms, so it stays here only to the take's lower bound, in rows.

        :param table: the table
        :ptype table: FollowedTable
        :param pairs: the staged keys at their epochs
        :ptype pairs: Sequence[pyarrow.Table]
        :param scopes: the staged keys with their scopes
        :ptype scopes: Sequence[pyarrow.Table]
        :return: one entry a scope (a state), never one a key
        :rtype: dict[str | None, str]
        """
        if not pairs or not scopes:
            return {}
        schema = _heard_schema(table.key)
        if sum(rows.num_rows for rows in (*pairs, *scopes)) <= _TAKEN_INLINE_KEYS:
            found = newest_by_scope_of(table.key, _joined(pairs, schema), pa.concat_tables(scopes), _VERSION_UNKNOWN)
        else:
            pairs_ipc, scopes_ipc = await asyncio.to_thread(
                lambda: (joined_ipc(pairs, schema), ipc_bytes(pa.concat_tables(scopes)))
            )
            found = await self._workers.run(
                newest_by_scope_job, tuple(table.key), pairs_ipc, scopes_ipc, _VERSION_UNKNOWN
            )
        # one entry a scope (a state), never one a key
        return dict(found)

    def _hold_state_versions(self, versions: Mapping[str, Mapping[str | None, str]]) -> None:
        """after an apply: each state a staged key's row is of is held at the newest epoch a key of it was staged from,
        if later than the state's; a key staged with no epoch that orders it leaves its states' versions unknown. A
        table read whole or by partition (rows from L3, at no epoch a state names) holds no version at all until it is
        loaded from the volume again. What :meth:`check_drift` compares with a part's version (decision 32).

        :param versions: :meth:`_staged_versions`, taken before the apply
        :ptype versions: Mapping[str, Mapping[str | None, str]]
        :return: nothing
        :rtype: None
        """
        partitioned = {name for name, partitions in self._partitions_staged.items() if partitions}
        for name in self._staged:
            # the states the apply wrote: a keyed stage's, by the states its keys' rows are of; a whole read's or a
            # partition's, or a key of no known state, every state of the table
            newest = versions.get(name)
            if (
                newest is None
                or name in self._staged_whole
                or name in partitioned
                or (None in newest and self._tables[name].scope is not None)
            ):
                self._drift_rows_written(name, None)
            else:
                self._drift_rows_written(name, frozenset(newest))
        self._state_versions = without_entries(
            self._state_versions,
            (*self._staged_whole, *(name for name, partitions in self._partitions_staged.items() if partitions)),
        )
        for name, newest in versions.items():
            held = self._state_versions.get(name)
            if held is None or name not in self._staged:
                continue
            self._state_versions = with_entry(
                self._state_versions,
                name,
                with_entries(
                    held,
                    {
                        scope: _VERSION_UNKNOWN if epoch == _VERSION_UNKNOWN else _later_epoch(held.get(scope), epoch)
                        for scope, epoch in newest.items()
                    },
                ),
            )

    def _drift_rows_written(self, table: str, states: frozenset[str | None] | None) -> None:
        """the copy's rows of these states of ``table`` (None: every state) were written: the drift check reads them
        again at its next look (:attr:`_drift_equal`).

        :param table: the table
        :ptype table: str
        :param states: the states written, as scopes; None for every one
        :ptype states: frozenset[str | None] | None
        :return: nothing
        :rtype: None
        """
        gone = [key for key in self._drift_equal if key[0] == table and (states is None or key[1] in states)]
        if gone:
            self._drift_equal = without_entries(self._drift_equal, gone)

    def _forget_tables_now(self, names: Sequence[str]) -> None:
        """put back what these tables' stages hold, to be read again; their stages are dropped by the next pass.

        :param names: the tables
        :ptype names: Sequence[str]
        :return: nothing
        :rtype: None
        """
        # a state whose stage of finished changes is forgotten in one table is no longer whole in any (order B5)
        self._unmark_finished(
            frozenset(chain.from_iterable(self._staged_scopes.get(name, ()) for name in names)), frozenset(names)
        )
        self._let_kept_go(frozenset(names))
        self._kept_carry = without_entries(self._kept_carry, names)
        for name in names:
            self._staged = without_entry(self._staged, name)
            self._staged_scopes = without_entry(self._staged_scopes, name)
            self._staged_scope_rows = without_entry(self._staged_scope_rows, name)
            self._staged_scope_counts = without_entry(self._staged_scope_counts, name)
            self._staged_touched = without_entry(self._staged_touched, name)
            self._staged_files = without_entry(self._staged_files, name)
            # its keys at their epochs go back heard (each key is staged again from its files), its partitions go
            # back queued, and a whole read staged is due again: the table's state in one replacement
            back = self._staged_heard.get(name, ())
            why = self._staged_whole.get(name)
            emptied = self._staged_emptied.get(name)
            state = self._states[name]
            if back:
                state = state.heard_ahead(back, sum(batch.num_rows for batch in back))
            state = replace(state, partitions=(*state.partitions, *self._partitions_staged.get(name, ())))
            if emptied is not None:
                # a reset from its file: due again as a reset (the keys after it put back above), never a whole read
                state = replace(state, emptied=emptied if state.emptied is None else state.emptied)
            elif why is not None:
                state = replace(state, whole=why if state.whole is None else state.whole, whole_left_out=frozen())
            self._put(name, state)
            self._staged_heard = without_entry(self._staged_heard, name)
            self._staged_newest = without_entry(self._staged_newest, name)
            self._partitions_staged = without_entry(self._partitions_staged, name)
            self._staged_whole = without_entry(self._staged_whole, name)
            self._staged_emptied = without_entry(self._staged_emptied, name)
            self._dropping = self._dropping | {f"{STAGE_PREFIX}{name}__rows", f"{STAGE_PREFIX}{name}__keys"}

    async def _stages_lost(self, exc: BaseException) -> None:
        """the backend lost stages (``LookupError``), or a delta file a stage names left the volume
        (``FileNotFoundError``): forget only the tables whose stage is gone -- a stage of its change, or of its keys
        kept aside, the backend no longer holds (``staged_stages``: the names, never a row), or a file its stage names
        no longer on the volume -- putting back what each held to be read again by key. Every other table keeps its
        stage, and the next pass tops it up as after any pass. When nothing names what was lost, every stage is
        forgotten, as before: kept, a stage the backend cannot apply fails every pass (the copy froze on its last
        version until a restart while its status said running, 0.9x, 2026-11-13).

        Why (2026-12-03): every table's stage was forgotten, kept stages of up to
        :data:`KEPT_STAGE_ROWS` rows a table among them, and read again from files and L3. A backend whose apply
        worker holds the stages (the in-process copy's staging tables when it ran in a worker) loses them all, and
        says so here by holding none; the shared copy (``copy_stages.SharedCopyStages``) holds them in the serving
        process, so a dead or replaced apply worker loses none (``copy_lane``: the change is given once more to a fresh
        worker; a second death is ``ApplyWorkerDied``, a failed apply that keeps every stage).

        :param exc: what the backend raised
        :ptype exc: BaseException
        :return: nothing
        :rtype: None
        """
        held = frozenset(await asyncio.to_thread(self._backend.staged_stages))
        lost = {
            name
            for name, change in self._staged.items()
            if any(stage is not None and stage not in held for stage in (change.keys, change.rows))
        }
        kept_lost = {
            name
            for name, keeping in self._keeping.items()
            if any(
                stage not in held
                for stage in (
                    [aside for _, aside in keeping.copies]
                    if keeping.copies
                    else [stage for stage in (keeping.change.keys, keeping.change.rows) if stage is not None]
                )
            )
        }
        if isinstance(exc, FileNotFoundError):
            lost |= await self._tables_of_gone_files()
        if not lost and not kept_lost:
            # NOSILENT: what was lost is not named by any stage or file: every stage is forgotten, as before
            log.warning(
                "copy follower lost stages it cannot name: every table's stage is forgotten and its change read again",
                extra={"extra_data": {"error": f"{type(exc).__name__}: {exc}", "staged": sorted(self._staged)}},
            )
            self._let_kept_go()
            self._forget_tables_now(sorted(self._staged))
            return
        log.warning(
            "copy follower lost some tables' stages: only theirs are forgotten and read again",
            extra={
                "extra_data": {
                    "lost": sorted(lost),
                    "kept_lost": sorted(kept_lost),
                    "kept": sorted(set(self._staged) - lost),
                    "error": f"{type(exc).__name__}: {exc}",
                }
            },
        )
        self._let_kept_go(frozenset(kept_lost))
        self._forget_tables_now(sorted(lost))

    async def _tables_of_gone_files(self) -> set[str]:
        """the tables whose stage names a delta file no longer on the volume (:attr:`_staged_files`), each file looked
        for by its name on a thread.

        :return: the tables
        :rtype: set[str]
        :raises OSError: when the volume fails a file's lookup with anything but "not there": no stage is forgotten
        """
        root = delta_files_root()
        if root is None:
            return set()
        gone: set[str] = set()
        for name, files in self._staged_files.items():
            for file in sorted(files):
                # gone only by the volume's answer (volume_lookup): a volume error raises, every stage is kept, and
                # the pass fails into its doubling wait. Why: Path.is_file answers False on any OSError, so during a
                # volume outage a stage whose file was still there was forgotten and its change read again
                if not await asyncio.to_thread(file_on_volume, root / file):
                    gone.add(name)
                    break
        return gone

    async def _forget_tables(self, names: Sequence[str]) -> None:
        """:meth:`_forget_tables_now`, and drop the stages of every table forgotten so far.

        :param names: the tables
        :ptype names: Sequence[str]
        :return: nothing
        :rtype: None
        """
        self._forget_tables_now(names)
        if self._dropping:
            dropping, self._dropping = sorted(self._dropping), frozenset()
            await asyncio.to_thread(self._backend.drop_stage, *dropping)

    async def _unstaged(
        self,
        pending: Mapping[str, tuple[Any, ...]],
        whole: Mapping[str, str],
        partitions: Mapping[str, list[Mapping[str, str]]],
    ) -> None:
        """after a pass failed while it read: put back what it had not staged, and forget the table it was reading
        when its stage could not be kept. A keyed read that failed with its stage whole kept it (:meth:`_stage`, the
        pages it finished with its earlier passes'), and is no longer reading: its keys put back here are read again
        only where not staged (:func:`_taken`).

        :param pending: each table's batches not yet staged (each table's entry leaves once its stage is complete)
        :ptype pending: Mapping[str, tuple[Any, ...]]
        :param whole: the tables not yet read whole
        :ptype whole: Mapping[str, str]
        :param partitions: the partitions not yet staged
        :ptype partitions: Mapping[str, list[Mapping[str, str]]]
        :return: nothing
        :rtype: None
        """
        for name, batches in pending.items():
            self._put_heard_back(name, batches)
        for name, why in whole.items():
            state = self._states[name]
            if state.whole is None:
                self._put(name, replace(state, whole=why))
        for name, parts in partitions.items():
            state = self._states[name]
            self._put(name, replace(state, partitions=(*state.partitions, *parts)))
        reading, self._reading = self._reading, None
        await self._forget_tables([reading] if reading is not None else [])

    async def _stage(
        self,
        pending: dict[str, tuple[Any, ...]],
        whole: dict[str, str],
        held: frozenset[str],
        bars: Mapping[str, str | None] = _NO_BARS,
        *,
        park: frozenset[str] | None = None,
        finished: frozenset[str] | None = None,
        records: Mapping[str, Mapping[str, Any]] = _NO_TABLE_RECORDS,
        whole_held: frozenset[str] | None = None,
    ) -> None:
        """stage each table's change beside the copy, a page at a time, onto what earlier passes staged. Each table's
        entry leaves ``pending`` or ``whole`` once its stage is complete. ``records``: by table, the change records this
        pass's take read already (:attr:`_FinishedTake.records`), so the merge never reads them from the log again.

        :param pending: the batches taken, by table
        :ptype pending: dict[str, tuple[Any, ...]]
        :param whole: the tables to read whole, and why
        :ptype whole: dict[str, str]
        :param held: the scopes a write in progress holds
        :ptype held: frozenset[str]
        :param bars: each table's generation as read before the pass's stamp
        :ptype bars: Mapping[str, str | None]
        :param park: the write's scopes, when they are every scope this pass holds: the keys it puts back for them are
            parked behind the write (:meth:`_park_behind_write`); None parks nothing
        :ptype park: frozenset[str] | None
        :param finished: the states ``pending`` holds finished loads' keys of alone, read from the files their writes
            saved (order B5, :meth:`_staged_more`): their stages carry the finished mark; None for keys of any source
        :ptype finished: frozenset[str] | None
        :param whole_held: the scopes a whole read leaves out (each queued as a partition); None: ``held``. Never a
            wait's: left out, a scope's rows would be missing from the copy until read again (late is allowed, missing
            is not)
        :ptype whole_held: frozenset[str] | None
        :return: nothing
        :rtype: None
        """
        by_whole = held if whole_held is None else whole_held
        if not self._staged:
            # a stage no change holds is one an earlier process or a failed pass left: never applied
            # a reload's stage is never one: it stages beside the passes, outside the lock, and drops its own on every
            # path (_reload_from_volume); swept here, a reload of a big table would lose its stage mid-way
            found = await asyncio.to_thread(self._backend.staged_stages)
            left = [stage for stage in found if not is_reload_stage(stage)]
            if left:
                await asyncio.to_thread(self._backend.drop_stage, *left)
            self._dropping = frozenset()
        await self._forget_tables([])
        for name, table in self._tables.items():
            rows_stage = f"{STAGE_PREFIX}{name}__rows"
            keys_stage = f"{STAGE_PREFIX}{name}__keys"
            emptied = self._states[name].emptied
            if emptied is not None and name not in whole:
                # a reset heard from its delta file (_emptied_heard): the change empties the copy's table (the apply
                # replaces its parts by name, no row of the old table read), and the keys heard after the reset, staged
                # below onto nothing (_held_arrow), are its rows. Marked whole under the declaration the apply already
                # makes for a reset's rows replacing the table (copy_stages.apply_staged: cold_start, "a cold start's
                # or an operator's reset's complete rows"); nothing is read whole here
                self._put(name, replace(self._states[name], emptied=None))
                self._staged = with_entry(
                    self._staged,
                    name,
                    StagedChange(table=name, key=table.key, whole=True, whole_kind="cold_start"),
                )
                self._staged_whole = with_entry(self._staged_whole, name, "reset")
                self._staged_emptied = with_entry(self._staged_emptied, name, emptied)
                self._staged_scopes = with_entry(self._staged_scopes, name, frozenset())
            if name in whole:
                self._reading = name
                await self._forget_tables([name])
                # a whole read covers every key and partition heard before it
                self._put(name, self._states[name].covered_by_whole(None))
                why = whole[name]
                # the reason is known here: each is read by its own function, and declared as that situation
                kind: WholeKind
                if why == "schema_change":
                    kind = "schema_change"
                    scopes = await whole_read(
                        self._stage_schema_change(table, rows_stage, by_whole),
                        kind="schema_change",
                        reason="a followed table was dropped or recreated by a migration: that table alone is read again",
                        ruling="Pace 2026-11-12: the one full load is a true no-data cold start; coordinator 2026-11-12: reset, schema change, rolling upgrade",
                        proof="packages/core/tests/unit/collections/test_copy_follower.py::test_stage_whole_is_reached_only_at_a_cold_start_a_reset_or_a_schema_change",
                        speed="packages/core/tests/integration/test_copy_follower_whole_reads_live.py::test_stage_whole_speed_at_real_size",
                    )
                else:
                    kind = "cold_start"
                    scopes = await whole_read(
                        self._stage_cold_start(table, rows_stage, why, by_whole),
                        kind="cold_start",
                        reason="the copy holds nothing valid for the table: a first start with no checkpoint, or an operator's reset",
                        ruling="Pace 2026-11-12: the one full load is a true no-data cold start; coordinator 2026-11-12: reset, schema change, rolling upgrade",
                        proof="packages/core/tests/unit/collections/test_copy_follower.py::test_stage_whole_is_reached_only_at_a_cold_start_a_reset_or_a_schema_change",
                        speed="packages/core/tests/integration/test_copy_follower_whole_reads_live.py::test_stage_whole_speed_at_real_size",
                    )
                # the apply empties the copy's table under the same declared kind as this read (apply_staged)
                self._staged = with_entry(
                    self._staged,
                    name,
                    StagedChange(table=name, key=table.key, rows=rows_stage, whole=True, whole_kind=kind),
                )
                self._staged_whole = with_entry(self._staged_whole, name, why)
                self._staged_scopes = with_entry(self._staged_scopes, name, frozenset(scopes))
                # rows read from L3: a state of them staged elsewhere from finished changes is no longer that alone
                self._unmark_finished(frozenset(scopes))
                del whole[name]
                self._reading = None
                continue
            batches = pending.get(name)
            if not batches:
                pending.pop(name, None)
                continue
            self._reading = name
            try:
                # every table's: a key heard again at an epoch staged already is not read again (_taken); a table
                # that opts in to delta files also merges each such key again from every epoch staged
                staged_before = self._staged_heard.get(name, ())
                # a table whose loads' waits hold only their own states holds them as a write's scopes (_take)
                table_held = held | self._wait_held.get(name, frozenset())
                try:
                    take = await self._taken_now(table, batches, staged_before, table_held, bars.get(name))
                except LookupError:
                    raise
                except Exception as exc:
                    # nothing of this pass staged: the table's earlier stage is whole and kept (below)
                    raise _PartlyStaged(exc, None) from exc
                staged = await self._stage_keyed(
                    table, take, keys_stage, rows_stage, table_held, ahead=records.get(name, _NO_RECORDS)
                )
            except _PartlyStaged as part:
                # the table keeps its stage, earlier passes' and the pages this one finished; every key taken goes back
                # pending (_unstaged), and the next pass reads only those not staged (_taken). The pass fails as it did
                if part.staged is not None and part.staged.pairs.num_rows:
                    self._staged_more(table, part.staged, keys_stage, rows_stage)
                self._reading = None
                raise part.cause from part.cause.__cause__  # as it was raised, its own cause kept
            except _FileWaitError as wait:
                # nothing of the table is applied while it waits: its keys are put back, its stage (this pass's pages
                # and any earlier pass's) forgotten, every one of them held with its epochs until the file reads
                self._put_heard_back(name, batches)
                self._forget_tables_now([name])
                del pending[name]
                self._reading = None
                self._wait_for_file(
                    name, wait.file, wait.epoch, wait.why, reach="keys", watch=wait.why != "record_missing"
                )
                continue
            # the keys a write holds the scope of stay pending, as one new batch
            self._put_back(name, take.left, take.left_keys)
            if name in self._wait_held:
                self._parked(name, take.left_keys if take.left is not None and take.left.num_rows else 0)
            if take.later:
                # a key past the generation read before the stamp is read by the next pass, whose stamp holds its
                # commit: poked now, since the commit may have nothing more to tell this copy
                self._poked.set()
            self._put_back(name, staged.late, staged.late_keys)
            if park and name not in self._wait_held and not take.later:
                # how many batches this pass just put back, at the head of the table's batches heard (_put_back)
                put = int(take.left is not None and take.left.num_rows > 0) + int(
                    staged.late is not None and staged.late.num_rows > 0
                )
                self._park_behind_write(name, park, put)
            if staged.pairs.num_rows:
                self._staged_more(table, staged, keys_stage, rows_stage, finished)
            del pending[name]
            self._reading = None

    def _staged_more(
        self,
        table: FollowedTable,
        staged: _Staged,
        keys_stage: str,
        rows_stage: str,
        finished: frozenset[str] | None = None,
    ) -> None:
        """a table's keyed stage this pass, added to what earlier passes staged of it: its change, its keys at their
        epochs and their scopes (the owner's, on the loop). ``staged`` holds only what the stage lacked
        (:func:`~threetears.core.collections.copy_key_work.taken_of`'s flags), so the append holds each key at each
        epoch once and each key with each scope once.

        With ``finished``, the keys were staged from the files of finished loads alone (order B5 of design "the copy
        applies finished loads under a write", :meth:`_catch_up`): the states of them in ``finished`` carry the mark
        (:attr:`_finished_staged`), and a table of no scope carries it whole (:attr:`_finished_unscoped`). Every other
        state staged here, and a table of no scope staged any other way, loses it: its stage holds rows of another
        source now.

        :param table: the table
        :ptype table: FollowedTable
        :param staged: what this pass staged of it
        :ptype staged: _Staged
        :param keys_stage: the keys' stage
        :ptype keys_stage: str
        :param rows_stage: the rows' stage
        :ptype rows_stage: str
        :param finished: the states staged from finished loads' files alone; None for a stage of any other source
        :ptype finished: frozenset[str] | None
        :return: nothing
        :rtype: None
        """
        name = table.name
        was = self._staged.get(name)
        self._staged = with_entry(
            self._staged,
            name,
            StagedChange(
                table=name,
                key=table.key,
                keys=keys_stage,
                rows=rows_stage,
                whole=was is not None and was.whole,
                whole_kind=None if was is None else was.whole_kind,
            ),
        )
        self._staged_heard = with_entry(self._staged_heard, name, (*self._staged_heard.get(name, ()), staged.pairs))
        self._staged_scope_rows = with_entry(
            self._staged_scope_rows, name, (*self._staged_scope_rows.get(name, ()), staged.scopes)
        )
        self._staged_scope_counts = with_entry(
            self._staged_scope_counts,
            name,
            _counts_moved(self._staged_scope_counts.get(name, _NO_COUNTS), add=_scope_counts(staged.scopes)),
        )
        self._staged_scopes = with_entry(
            self._staged_scopes, name, self._staged_scopes.get(name, frozenset()) | frozenset(staged.scope_set)
        )
        scopes = frozenset(scope for scope in staged.scope_set if scope is not None)
        if table.scope is None:
            if finished is None:
                self._unmark_finished(frozenset(), frozenset((name,)))
            elif staged.scope_set:
                self._finished_unscoped = self._finished_unscoped | {name}
            return
        marked = scopes & finished if finished is not None else frozenset()
        self._unmark_finished(scopes - marked)
        self._finished_staged = self._finished_staged | marked

    def _fixed_scopes(self, name: str) -> frozenset[str | None]:
        """the scopes of ``name``'s stage that carry the finished mark (order B5): staged from finished loads' files
        alone, fixed when staged (:meth:`_still`). None among them for a table of no scope staged so. Empty for a stage
        that cannot be split (a whole read's, a partition's): its rows are L3's.

        :param name: the table
        :ptype name: str
        :return: the scopes, one a state
        :rtype: frozenset[str | None]
        """
        scopes = self._staged_scopes.get(name, frozenset())
        if not scopes or name in self._staged_whole or self._partitions_staged.get(name):
            return frozenset()
        if self._tables[name].scope is None:
            return frozenset((None,)) if name in self._finished_unscoped else frozenset()
        return frozenset(scope for scope in scopes if scope is not None and scope in self._finished_staged)

    def _unmark_finished(self, scopes: AbstractSet[str | None], tables: AbstractSet[str] = frozenset()) -> None:
        """these states (in every table) and these tables of no scope no longer carry the finished mark: a stage of
        them was forgotten, or holds rows of another source, or their keys went back heard. Each state's mark holds
        only while every stage of it, in every table, is of finished changes alone, so one table's stage is never
        applied ahead of another's (one state, one load, across its tables). Replaced whole.

        :param scopes: the states
        :ptype scopes: AbstractSet[str | None]
        :param tables: the tables (their mark of no scope)
        :ptype tables: AbstractSet[str]
        :return: nothing
        :rtype: None
        """
        named = frozenset(scope for scope in scopes if scope is not None)
        if named & self._finished_staged:
            self._finished_staged = self._finished_staged - named
        if named & self._finished_cut:
            self._finished_cut = self._finished_cut - named
        if tables & self._finished_unscoped:
            self._finished_unscoped = self._finished_unscoped - tables

    def _prune_finished(self) -> None:
        """let go of the finished marks of states and tables no stage holds any more (applied, or never staged):
        the marks name only what is staged now. Replaced whole.

        :return: nothing
        :rtype: None
        """
        staged = frozenset(chain.from_iterable(self._staged_scopes.values()))
        self._finished_staged = self._finished_staged & staged
        self._finished_cut = self._finished_cut & self._finished_staged
        self._finished_unscoped = self._finished_unscoped & frozenset(self._staged_scopes)

    @staticmethod
    def _copy_columns(table: FollowedTable) -> tuple[str, ...]:
        """the copy's own key and scope columns of a table.

        :param table: the table
        :ptype table: FollowedTable
        :return: the columns
        :rtype: tuple[str, ...]
        """
        return tuple(table.key) + (
            (table.scope[0],) if table.scope is not None and table.scope[0] not in table.key else ()
        )

    async def _copy_rows_of_keys(
        self, table: FollowedTable, columns: Annotated[Sequence[str], DeclaredKey], keys: Any
    ) -> Any:
        """the copy's own key and scope columns of the rows some keys, or key prefixes, name: a keyed lookup of the
        copy on a leading part of the key (the whole key, or a load's prefix), never L3; each row once: a query
        worker's (``copy_reads.QueriedReads``), never a cursor here.

        :param table: the table
        :ptype table: FollowedTable
        :param columns: the key columns named, a leading part of the key in key order
        :ptype columns: Sequence[str]
        :param keys: the keys, ``columns`` as text, a row a key
        :ptype keys: pyarrow.Table
        :return: the rows
        :rtype: pyarrow.Table
        """
        full = self._held_from_full.get(table.name)
        if full is not None:
            # a table whose full is staged and not yet applied holds the full's keys of each state not yet landed,
            # never the copy's from before it (_held_from_full); a backend that cannot read them refuses, loud
            return await self._full_rows_of_keys(table, full, columns, keys, self._copy_columns(table))
        return await self._copy.rows_of_keys(table, columns, keys, self._copy_columns(table))

    async def _folded_rows_of_keys(
        self, table: FollowedTable, columns: Sequence[str], keys: Any, out: Sequence[str]
    ) -> tuple[Any, tuple[str, ...]]:
        """the ``out`` columns of the rows some keys or key prefixes name in a table whose full is staged and not yet
        landed (:attr:`_held_from_full`): a key of a state not yet landed off the staged full, every other off the
        copy, by key, never the table; and the copy's parts searched. In process, off the full's stages
        (:meth:`_full_rows_of_keys`); on the worker backend, off the reload's staged parts of the keys' states alone, in
        a copy worker (``copy_key_work.staged_prefix_rows_job``), keys split by the key's state column.

        :param table: the table
        :ptype table: FollowedTable
        :param columns: the key columns named, a leading part of the key in key order
        :ptype columns: Sequence[str]
        :param keys: the keys or prefixes, ``columns`` as text
        :ptype keys: pyarrow.Table
        :param out: the columns read
        :ptype out: Sequence[str]
        :return: the rows, and the copy's parts searched
        :rtype: tuple[pyarrow.Table, tuple[str, ...]]
        :raises LookupError: when the backend reads no staged full by key, or a key of a full staged by state does not
            name its state
        """
        full = self._held_from_full[table.name]
        backend = self._backend
        if not _reads_staged_parts(backend):
            return await self._full_rows_of_keys(table, full, columns, keys, out), ()
        whole = full.get(None)
        staged_keys, rest = keys, keys.slice(0, 0)
        values: tuple[str, ...] | None = None
        if whole is None:
            if table.scope is None or table.scope[0] not in columns:
                raise LookupError(f"{table.name}: a key of a full staged by state names its state")
            column, prefix = table.scope
            held = tuple(sorted(scope[len(prefix) :] for scope in full if scope is not None))
            states = pa.array(held, pa.string())
            mine = pc.fill_null(pc.is_in(keys.column(column), value_set=states), False)
            staged_keys, rest = keys.filter(mine), keys.filter(pc.invert(mine))
            # only the states the keys name: never another state's parts. Picked among the stages' own states (a
            # state a stage, already named here), by an Arrow mask over them: no key's value is made a Python object
            named = pc.is_in(states, value_set=staged_keys.column(column)).to_numpy(zero_copy_only=False)
            values = tuple(compress(held, named))
        found: list[Any] = []  # function-local: the staged rows and the copy's
        searched: tuple[str, ...] = ()
        if rest.num_rows:
            rows, searched = await self._copy.searched_rows_of_keys(table, columns, rest, out)
            found.append(rows)
        if staged_keys.num_rows:
            parts = await backend.staged_full_parts(whole or next(iter(full.values())), table.name, values)
            # each prefix compared as the copy's read of the landed states' keys above compares it (one spelling)
            answer = await self._workers.run(
                staged_prefix_rows_job,
                parts,
                table.name,
                tuple(columns),
                ipc_bytes(staged_keys),
                tuple(out),
                lookup_casts(table, columns),
            )
            staged = from_ipc(answer)
            if staged.num_rows or not found:
                found.append(staged)
        if len(found) == 1:
            return found[0], searched
        return pa.concat_tables(found, promote_options="permissive"), searched

    def fold_onto_staged_full(self, table: str, stage: str | None, *, scope: str | None = None) -> None:
        """while ``table``'s full is staged under ``stage`` and not yet applied, take every merge's held rows of it
        (and the keys of it a pass reads by key) from that full, read by key, never from the copy's rows from before
        it: the changes the table heard after its full then fold onto the full (:attr:`_held_from_full`). With
        ``scope``, only that state's: ``stage`` holds the full's rows of it alone, and keys of every other state are
        read as before (a state landed already, from the copy). None lets the full (or the state's) go: it is read from
        the copy again. The landing of a reload sets one a state at its stand and clears each as its state lands, under
        the pass lock; a test of the fold sets it directly.

        :param table: a followed table
        :ptype table: str
        :param stage: the stage holding the full's rows (the reload's own); None for none
        :ptype stage: str | None
        :param scope: the state the stage holds the full's rows of; None for the whole table (every state's stage let
            go with it)
        :ptype scope: str | None
        :return: nothing
        :rtype: None
        :raises ValueError: for a table this copy does not follow, or a state of a table of no scope
        """
        followed = self._tables.get(table)
        if followed is None:
            raise ValueError(f"{table!r} is not a followed table")
        if scope is not None and (followed.scope is None or followed.scope_in_key is None):
            raise ValueError(f"{table!r}: its key names no state, so its full folds whole, never by state")
        held = self._held_from_full.get(table, frozen())
        if scope is None:
            stages: Mapping[str | None, str] = frozen() if stage is None else frozen([(None, stage)])
        else:
            stages = without_entry(held, scope) if stage is None else with_entry(held, scope, stage)
        self._held_from_full = (
            with_entry(self._held_from_full, table, stages) if stages else without_entry(self._held_from_full, table)
        )

    async def _full_rows_of_keys(
        self,
        table: FollowedTable,
        stages: Mapping[str | None, str],
        columns: Sequence[str],
        keys: Any,
        out: Sequence[str],
    ) -> Any:
        """a staged full's rows of some keys, or key prefixes, read by key off its stages (:attr:`_held_from_full`):
        only the rows they name reach Arrow, on a thread (IO). Staged by state, each key is read off its own state's
        stage, and a key of a state landed already off the copy: never a stage of another state, never the table.
        A prefix that does not name its state reads every state's stage it may lie in and the copy's rows of the
        states landed (a cleared prefix of a column after the state's).

        :param table: the table
        :ptype table: FollowedTable
        :param stages: the stages holding its full's rows: one a state not yet landed, or one of no scope (None) for
            the whole table
        :ptype stages: Mapping[str | None, str]
        :param columns: the key columns asked by, a leading part of the key in key order
        :ptype columns: Sequence[str]
        :param keys: the keys or prefixes, ``columns`` as text
        :ptype keys: pyarrow.Table
        :param out: the columns answered
        :ptype out: Sequence[str]
        :return: the rows
        :rtype: pyarrow.Table
        :raises LookupError: when the backend reads no stage by key, or the stage is not held: the pass fails, and
            its change is read again (never the copy's old rows in its place)
        """
        backend = self._backend
        if not _reads_staged_rows(backend):
            raise LookupError(f"{table.name}: the copy's backend reads no staged full by key")
        whole = stages.get(None)
        if whole is not None:
            return await asyncio.to_thread(backend.stage_rows_of_keys, whole, table.name, columns, keys, out)
        assert table.scope is not None  # noqa: S101 -- a full folds by state only for a table of scope (fold_onto_staged_full)
        column, prefix = table.scope
        values = {scope: scope[len(prefix) :] for scope in stages if scope is not None}
        # function-local: the rows read, a stage or the copy each
        read: list[Any] = []
        if column in columns:
            keyed = keys.column(column)
            staged_mask = None
            for scope, value in sorted(values.items()):
                hit = pc.fill_null(pc.equal(keyed, value), False)
                mine = keys.filter(hit)
                staged_mask = hit if staged_mask is None else pc.or_(staged_mask, hit)
                if mine.num_rows:
                    read.append(
                        await asyncio.to_thread(
                            backend.stage_rows_of_keys, stages[scope], table.name, columns, mine, out
                        )
                    )
            rest = keys if staged_mask is None else keys.filter(pc.invert(staged_mask))
            if rest.num_rows or not read:
                read.append(await self._copy.rows_of_keys(table, columns, rest, out))
        else:
            if column not in out:
                raise LookupError(f"{table.name}: a prefix naming no state is read by state only with its state column")
            for scope in sorted(values):
                read.append(
                    await asyncio.to_thread(backend.stage_rows_of_keys, stages[scope], table.name, columns, keys, out)
                )
            mine = await self._copy.rows_of_keys(table, columns, keys, out)
            landed = pc.invert(
                pc.fill_null(pc.is_in(mine.column(column), value_set=pa.array(sorted(values.values()))), False)
            )
            read.append(mine.filter(landed))
        return read[0] if len(read) == 1 else pa.concat_tables(read, promote_options="permissive")

    async def _copy_rows_of_prefixes(
        self, table: FollowedTable, columns: Sequence[str], lead: Sequence[str], last: Sequence[str]
    ) -> Any:
        """the copy's own key and scope columns of some key prefixes' rows (one prefix shape: its leading columns'
        values, and the last column's values), read by that prefix of the key (:meth:`_copy_rows_of_keys`).

        :param table: the table
        :ptype table: FollowedTable
        :param columns: the prefix's key columns, in key order
        :ptype columns: Sequence[str]
        :param lead: the values of all but the last, as text
        :ptype lead: Sequence[str]
        :param last: the last column's values, as text
        :ptype last: Sequence[str]
        :return: the rows
        :rtype: pyarrow.Table
        """
        keys = await asyncio.to_thread(_prefix_keys, columns, lead, last)
        return await self._copy_rows_of_keys(table, columns, keys)

    async def _keys_of_cleared_prefixes(self) -> _ClearedCount:
        """name, at its epoch, every key a cleared prefix reaches (:meth:`_clear_heard`): each key of it the copy
        holds (a local read by the prefix, never L3) and each key heard or staged and not yet applied that lies under
        it, as one new batch. Each is then staged from its epochs' files as any key heard (:meth:`_merge_from_files`),
        deleted at the clearing epoch, so a row L3 deleted under the prefix leaves the copy too. Runs until none is
        queued (the owner's: nothing is heard meanwhile but into the inbox), so the caller's marks, taken after its
        last drain, cover every one heard.

        :return: the keys the prefixes reached, the worker jobs that read the copy under them and the parts those
            searched, counted (the pass's line says them)
        :rtype: _ClearedCount
        """
        found = reads = parts = 0
        waiting = self._waiting_tables()
        for name in [name for name, table in self._tables.items() if table.delta_files]:
            state = self._states[name]
            queued = state.cleared
            light = self._light_holds(name) if name in waiting else None
            if not queued or (name in waiting and light is None):
                # a table waiting for a delta file or its full keeps its prefixes queued, in order, until it reads
                continue
            behind: tuple[tuple[str, tuple[Mapping[str, str], ...]], ...] = ()
            if state.files_heard:
                # a prefix cleared at an epoch past a change held by file name that may write its states waits until
                # that change is heard as keys (:meth:`_take_held_files` stops each state at its oldest prefix queued),
                # so the clear is never named ahead of an older write under it (decision 58); the rest are named now
                queued, behind = _clears_split(self._tables[name], state)
                if not queued:
                    continue
            kept: tuple[tuple[str, tuple[Mapping[str, str], ...]], ...] = ()
            if light is not None:
                # a load's wait holds its own states' prefixes queued, in order, until its file reads; every other
                # state's are named now (each names its state: _light_holds)
                queued, kept = self._split_cleared(name, queued, light)
                if not queued:
                    continue
            # the clears left queued, in epoch order (a load's own and those behind a change held by file name)
            left = tuple(sorted((*kept, *behind), key=lambda item: _epoch_order(item[0])))
            self._put(name, replace(state, cleared=left))
            if state.whole is not None:
                continue  # the whole read to come covers it
            table = self._tables[name]
            for epoch, prefixes in queued:
                # the copy's keyed lookup (a query worker over a shared copy); its keys spelled in the worker below. A
                # table whose full is staged and not yet landed reaches the full's rows of its states not yet landed
                # (_folded_rows_of_keys): a clear it heard after the full folds onto the full, a key the copy never
                # held among them
                read: ClearedRead = await cleared_rows(
                    self._copy,
                    table,
                    prefixes,
                    self._copy_columns(table),
                    read=self._folded_rows_of_keys if name in self._held_from_full else None,
                )
                reads += read.reads
                parts += read.parts
                known = (*self._states[name].heard, *self._staged_heard.get(name, ()))
                # a cleared prefix reaches a whole state's keys: matched, made distinct and spelled in the worker process
                keys = await self._cleared_reach(table, read.rows, known, prefixes, epoch)
                found += keys.num_rows
                self._hear(name, keys, held=False, by_file=False)
        return _ClearedCount(found, reads, parts)

    def _split_cleared(
        self,
        name: str,
        cleared: tuple[tuple[str, tuple[Mapping[str, str], ...]], ...],
        held: frozenset[str],
    ) -> tuple[
        tuple[tuple[str, tuple[Mapping[str, str], ...]], ...], tuple[tuple[str, tuple[Mapping[str, str], ...]], ...]
    ]:
        """a table's cleared prefixes split by the states its loads' waits hold: those of other states, and those of
        held states, each by epoch in order. A handful of loads' prefixes, never a key each.

        :param name: the table (each prefix names its state: :meth:`_light_holds`)
        :ptype name: str
        :param cleared: each epoch's prefixes
        :ptype cleared: tuple
        :param held: the states held
        :ptype held: frozenset[str]
        :return: the prefixes to name now, and those kept queued
        :rtype: tuple
        """
        table = self._tables[name]
        assert table.scope is not None  # noqa: S101 -- _light_holds's
        column = table.scope[0]
        go: list[tuple[str, tuple[Mapping[str, str], ...]]] = []
        kept: list[tuple[str, tuple[Mapping[str, str], ...]]] = []
        for epoch, prefixes in cleared:
            mine = tuple(p for p in prefixes if table.scope_of(p[column]) in held)
            other = tuple(p for p in prefixes if table.scope_of(p[column]) not in held)
            if other:
                go.append((epoch, other))
            if mine:
                kept.append((epoch, mine))
        return tuple(go), tuple(kept)

    async def _stage_keyed(
        self,
        table: FollowedTable,
        take: _Take,
        keys_stage: str,
        rows_stage: str,
        held: frozenset[str],
        *,
        ahead: Mapping[str, Any] = _NO_RECORDS,
    ) -> _Staged:
        """stage some keys' rows, read from L3 by key a page at a time -- or, for a table that opts in to delta files,
        merged from their epochs' files onto the copy's rows (:meth:`_merge_from_files`), L3 read only for a key whose
        epoch names no file (a missing or unreadable file raises, and the table waits for it); a key whose row (in L3
        or its file, or in the copy) is of a scope a write holds is left pending, unstaged. Every key and its scopes
        stay Arrow: a page's slice of the take, never a Python object a key.

        :param table: the table
        :ptype table: FollowedTable
        :param take: the pass's keys at their epochs (:func:`_taken`)
        :ptype take: _Take
        :param keys_stage: the keys' stage
        :ptype keys_stage: str
        :param rows_stage: the rows' stage
        :ptype rows_stage: str
        :param held: the scopes a write in progress holds
        :ptype held: frozenset[str]
        :return: what was staged, and what was left pending
        :rtype: _Staged
        :raises _FileWaitError: when a key's epoch file is missing or unreadable (the caller holds the table)
        """
        if table.delta_files and _stages_merged_rows(self._backend):
            # the merge's rows and its pages stay in the store, cut in the copy's worker (:meth:`_stage_merged`)
            return await self._stage_merged(table, take, keys_stage, rows_stage, held, ahead=ahead)
        at = table.scope_in_key
        held_scopes = _scope_array(held) if held else None
        #: for a table that opts in to delta files: every key's row merged from its epochs' files, once this pass
        fallbacks: dict[str, dict[str, Any]] = {}
        merging = time.monotonic()
        try:
            from_files = (
                await self._merge_from_files(table, take, fallbacks, ahead=ahead) if table.delta_files else None
            )
        except _FileWaitError, LookupError:
            raise
        except Exception as exc:
            # nothing of this pass staged yet: the table's earlier stage is whole and kept (_stage)
            raise _PartlyStaged(exc, None) from exc
        merged_seconds = time.monotonic() - merging
        merged_rows = 0
        count = take.keys.num_rows
        # function-local: which keys this pass staged and which it left for a held scope, one flag a key (numpy); the
        # stage's bookkeeping is cut from the take by them once, in the worker (:meth:`_staged_now`). A page's table a page
        # is kept only for a table whose scope is in its rows (each page's scopes are read with its rows)
        staged = np.zeros(count, dtype=bool)
        left_out = np.zeros(count, dtype=bool)
        row_scopes: list[Any] = []
        # function-local: whether a keys page is staged without its rows page yet, and the pages of row scopes done
        torn = False
        scoped_done = 0
        try:
            for start in range(0, count, self._page_size):
                scoped_done = len(row_scopes)
                page = take.keys.slice(start, self._page_size)
                positions = np.arange(start, start + page.num_rows, dtype=np.int64)
                keep: Any = None
                mine: Any = None
                if table.scope is not None and at is None:
                    # the scope is in the row only: first the copy's own rows (a local read), so a key whose row is of
                    # a scope a write holds waits for it without an L3 read, and is read once, after the write commits
                    mine, keep = await self._held_scopes(table, page, held_scopes)
                chunk = page if keep is None else page.filter(pa.array(keep))
                chunk_positions = positions if keep is None else positions[keep]
                if keep is not None:
                    left_out[positions[~keep]] = True
                if not chunk.num_rows:
                    continue
                if from_files is not None:
                    merging = time.monotonic()
                    keyed = self._sources
                    rows = await self._rows_of_page(table, from_files, start, page.num_rows, keep, chunk)
                    # a page's keys whose epoch names no file are read from L3 in it: counted there, not here
                    merged_seconds += time.monotonic() - merging - (self._sources.keyed_seconds - keyed.keyed_seconds)
                    merged_rows += rows.num_rows - (self._sources.keyed_rows - keyed.keyed_rows)
                else:
                    rows = await self._rows_from_l3(table, chunk)
                if table.scope is not None and at is None:
                    # the row L3 holds now beside the one the copy holds (a delete's, a move's): a key whose new row is
                    # of a held scope (a row new to the copy, or moved into it) waits too. On a thread: on the loop this
                    # held it 12.2 s in one page (distinct_keys, the local burst replay of 2026-11-25)
                    scopes, stays, rows_stay = await self._page_scopes(table, chunk, rows, mine, held_scopes)
                    row_scopes.append(scopes)
                    if stays is not None:
                        left_out[chunk_positions[~stays]] = True
                        chunk_positions = chunk_positions[stays]
                        # the filters copy the page's rows kept: on the thread the stage writes them from, past the
                        # bound
                        chunk, rows = await self._kept(chunk, stays, rows, rows_stay)
                if not chunk.num_rows:
                    continue
                torn = True
                await asyncio.to_thread(
                    self._backend.stage_keys, keys_stage, table.name, table.key, chunk, rows_stage=rows_stage
                )
                await asyncio.to_thread(self._backend.stage_rows, rows_stage, table.name, rows, table.key)
                if from_files is not None and from_files.dropped is not None:
                    await self._stage_drops(table, rows_stage, chunk, from_files.dropped[chunk_positions])
                torn = False
                staged[chunk_positions] = True
        except _FileWaitError, LookupError:
            raise
        except Exception as exc:
            if torn or (from_files is not None and from_files.as_is):
                # a keys page staged without its rows (it would delete its keys' rows), or keys whose rows come from
                # files staged after the pages (_stage_as_is): the stage is not whole, so the table is read again
                raise
            # every page finished has its keys and rows staged: kept, with the table's earlier stage, and the next pass
            # reads only the keys not staged (a key heard again at an epoch staged is not read again, :func:`_taken`).
            # Why (2026-12-03): a pass failing mid-read (an L3 timeout, a file error) dropped the table's
            # whole stage, earlier passes' included, and the next pass read every key of it again. The keys left out
            # for a held scope are not kept apart: every key taken goes back pending (_unstaged), those staged skipped
            part = (
                await self._staged_now(table, take, staged, np.zeros(count, dtype=bool), row_scopes[:scoped_done])
                if staged.any()
                else None
            )
            raise _PartlyStaged(exc, part) from exc
        if from_files is not None:
            self._sources = replace(
                self._sources,
                merged_rows=self._sources.merged_rows + merged_rows,
                merged_seconds=self._sources.merged_seconds + merged_seconds,
            )
        if from_files is not None and from_files.as_is:
            await self._staged_as_is(table, rows_stage, from_files.as_is)
            self._staged_files = with_entry(
                self._staged_files,
                table.name,
                self._staged_files.get(table.name, frozenset()) | frozenset(file for file, _, _ in from_files.as_is),
            )
        if from_files is not None and from_files.record is not None:
            # in the same change as the table's rows: a record entry and the delete it names publish together
            backend = self._backend
            assert isinstance(backend, _StagesRecords)  # noqa: S101 -- the merge builds a record only for such a backend
            await asyncio.to_thread(backend.stage_record, rows_stage, table.name, from_files.record)
        if from_files is not None and from_files.newest is not None and (staged.any() or from_files.as_is):
            await self._stage_trim(table, rows_stage, from_files.newest)
        if fallbacks:
            self._fell_back(table, fallbacks)
        return await self._staged_now(table, take, staged, left_out, row_scopes)

    async def _stage_trim(self, table: FollowedTable, rows_stage: str, newest: int) -> None:
        """move ``table``'s record window to ``newest`` (the pass's highest row epoch) and stage its trim in the same
        change: every minute bucket of the record wholly below ``cleanup_floor`` of the newest epoch applied is let go
        whole by the apply (``copy_stages.SharedCopyStages.stage_record_trim``). A table the copy keeps no record of is
        staged nothing.

        **Why no clock** (owner's ruling, 2026-12-05): the window is the table's own newest applied epoch, never lowered
        (an older change applied after a newer one leaves it), so it moves only when the table applies a change, and a
        quiet table keeps its record until its next change. The floor is quiet cleanup's (``cleanup_floor``, 20
        minutes behind): an entry below it reaches no row a late file could still bring back. The epoch becomes the
        table's once the change applies (:meth:`_newest_applied`); a forgotten stage drops it.

        :param table: the table
        :ptype table: FollowedTable
        :param rows_stage: the rows' stage
        :ptype rows_stage: str
        :param newest: the highest row epoch the pass's change records name
        :ptype newest: int
        :return: nothing
        :rtype: None
        """
        backend = self._backend
        if not isinstance(backend, _StagesRecords) or backend.record_spec(table.name) is None:
            return
        name = table.name
        moved, minute = record_window(self._states[name].newest_applied, self._staged_newest.get(name), newest)
        self._staged_newest = with_entry(self._staged_newest, name, moved)
        await asyncio.to_thread(backend.stage_record_trim, rows_stage, name, minute)

    def newest_applied(self, table: str) -> int | None:
        """the highest row epoch a change applied to ``table`` named (:attr:`_TableState.newest_applied`): what its
        record of recent deletes' window is behind; None until a change names one.

        :param table: the table
        :ptype table: str
        :return: the epoch, or None
        :rtype: int | None
        :raises KeyError: for a table the follower does not follow
        """
        return self._states[table].newest_applied

    def _newest_applied(self, applied: Collection[str]) -> None:
        """each applied table's staged newest epoch (:meth:`_stage_trim`) made its own: the higher of it and the one
        held, never lowered. A table held aside from this change keeps its staged one for the change that applies it.

        :param applied: the tables the change applied
        :ptype applied: Collection[str]
        :return: nothing
        :rtype: None
        """
        done = [name for name in self._staged_newest if name in applied]
        for name in done:
            state = self._states[name]
            staged = self._staged_newest[name]
            held = state.newest_applied
            self._put(name, replace(state, newest_applied=staged if held is None else max(held, staged)))
        self._staged_newest = without_entries(self._staged_newest, done)

    async def _stage_drops(self, table: FollowedTable, rows_stage: str, chunk: Any, flags: Any) -> None:
        """the page's keys a writer's copy-only drop removed (``flags``, the merge's ``HeldDeltaRows.dropped``),
        staged as a drops page after the page's rows (``shared_copy.DROPS``), for a backend that counts them
        (:class:`_StagesCopyDrops`): its apply counts the held rows they delete as let go. A later page of the same
        change that writes a key again (a later pass's rows) is the last word on it, so the mark never survives a
        rewrite. The page's keys pages already delete them: a backend counting nothing is staged nothing more.

        :param table: the table
        :ptype table: FollowedTable
        :param rows_stage: the rows' stage
        :ptype rows_stage: str
        :param chunk: the page's keys staged now
        :ptype chunk: pyarrow.Table
        :param flags: per key of ``chunk``, whether a copy-only drop removed it
        :ptype flags: numpy.ndarray
        :return: nothing
        :rtype: None
        """
        backend = self._backend
        if not flags.any() or not isinstance(backend, _StagesCopyDrops):
            return
        # a filter is a copy of the keys kept (:func:`_filtered`): the drop's keys, a few of the page's
        dropped = (
            _filtered(chunk, flags)
            if chunk.num_rows < INLINE_KEYS
            else await asyncio.to_thread(_filtered, chunk, flags)
        )
        await asyncio.to_thread(backend.stage_drops, rows_stage, table.name, table.key, dropped)

    async def _staged_as_is(
        self,
        table: FollowedTable,
        rows_stage: str,
        files: Sequence[tuple[str, tuple[int, int, int, int, int, bytes] | None, int]],
    ) -> None:
        """:meth:`_stage_as_is` on a thread, its files, rows and seconds counted for the pass's line
        (:class:`_StageSources`).

        :raises FileNotFoundError: as :meth:`_stage_as_is`
        """
        began = time.monotonic()
        await asyncio.to_thread(self._stage_as_is, table, rows_stage, files)
        sources = self._sources
        self._sources = replace(
            sources,
            as_is_files=sources.as_is_files + len(files),
            as_is_rows=sources.as_is_rows + sum(count for _, _, count in files),
            as_is_seconds=sources.as_is_seconds + time.monotonic() - began,
        )

    def _stage_as_is(
        self,
        table: FollowedTable,
        rows_stage: str,
        files: Sequence[tuple[str, tuple[int, int, int, int, int, bytes] | None, int]],
    ) -> None:
        """the pass's files applied as they are, staged by name after its pages (``shared_copy.part_files_page``): the
        apply worker reads each (its hash skipped while it is the file the as-is job verified) and upserts its rows,
        the last word on their keys, whose keys pages the pass staged with every other key's. Blocking: on a thread.

        :raises FileNotFoundError: when a file left the volume since its job read it
        """
        backend = self._backend
        assert isinstance(backend, _StagesDeltaFiles)  # noqa: S101 -- _as_is answers files only for such a backend
        root = delta_files_root()
        assert root is not None  # noqa: S101 -- as _as_is
        for name, plain, count in files:
            checked = None if plain is None else CheckedFile.from_plain(plain)
            path = root / name
            size = path.stat().st_size if checked is None else checked.size
            backend.stage_delta_file(rows_stage, table.name, path, rows=count, nbytes=size, checked=checked)

    async def _stage_merged(
        self,
        table: FollowedTable,
        take: _Take,
        keys_stage: str,
        rows_stage: str,
        held: frozenset[str],
        *,
        ahead: Mapping[str, Any] = _NO_RECORDS,
    ) -> _Staged:
        """:meth:`_stage_keyed` of a table that opts in to delta files, over a backend whose stage holds its store's
        tables (:class:`_StagesMergedRows`): the merge, and each page's held scopes, filters and cut, run in the copy's
        worker (``copy_key_work.merged_job`` with ``staging``), which writes the stage's keys and rows into the store;
        here they are staged by reference, never read. A key read from L3 instead (an older writer's epoch, a key no
        epoch orders) is read and staged here a page at a time, as before.

        Why (cobalt prod 2026-12-06, ``diagnosis-serving-cold-start-memory-2026-12-06``): the merge's answer was every
        merged row of the table as one pickled ``bytes`` in this process, then each page of 999 keys was scoped,
        filtered (a copy) and staged on the event loop, the pages held until the apply joined them (590 ms on the
        loop). One pass staged 1.44M rows: this process rose 2.9 to 4.96 GiB for three minutes, with 19 loop stalls.
        Now it holds the store's tables mapped (their pages the store's, counted by its bound) and a byte a key of
        flags; the pass's rows never pass through its own memory.

        :param table: the table
        :ptype table: FollowedTable
        :param take: the pass's keys at their epochs
        :ptype take: _Take
        :param keys_stage: the keys' stage
        :ptype keys_stage: str
        :param rows_stage: the rows' stage
        :ptype rows_stage: str
        :param held: the scopes a write in progress holds
        :ptype held: frozenset[str]
        :return: what was staged, and what was left pending
        :rtype: _Staged
        :raises _FileWaitError: when a key's epoch file is missing or unreadable (the caller holds the table)
        """
        row_scoped = table.scope is not None and table.scope_in_key is None
        held_scopes = _scope_array(held) if held else None
        # function-local: the keys read from L3 this pass, by why
        fallbacks: dict[str, dict[str, Any]] = {}
        merging = time.monotonic()
        try:
            merged = await self._merged_in_store(table, take, fallbacks, held, row_scoped, ahead=ahead)
        except _FileWaitError, LookupError:
            raise
        except Exception as exc:
            # nothing of this pass staged yet: the table's earlier stage is whole and kept (_stage)
            raise _PartlyStaged(exc, None) from exc
        merged_seconds = time.monotonic() - merging
        count = take.keys.num_rows
        # function-local, as _stage_keyed's: which keys this pass staged and which it left for a held scope
        staged = np.zeros(count, dtype=bool)
        left_out = np.array(merged.left_out, dtype=bool)
        row_scopes: list[Any] = [merged.scopes] if row_scoped else []
        torn = False
        scoped_done = 0
        try:
            if merged.keys.num_rows:
                torn = True
                paging = time.monotonic()
                await asyncio.to_thread(self._stage_merged_pages, table, keys_stage, rows_stage, merged)
                merged_seconds += time.monotonic() - paging
                if merged.dropped is not None:
                    # the staged keys are the take's staged ones in order: their drops, after their rows
                    await self._stage_drops(table, rows_stage, merged.keys, merged.dropped[merged.staged])
                torn = False
                staged |= merged.staged
            self._sources = replace(
                self._sources,
                merged_rows=self._sources.merged_rows + sum(rows.num_rows for rows in merged.rows),
                merged_seconds=self._sources.merged_seconds + merged_seconds,
            )
            # the keys read from L3 by key instead (a fallback, counted): a page at a time, as _stage_keyed reads them
            for start in range(0, count, self._page_size):
                page_l3 = merged.by_l3[start : start + self._page_size]
                if not page_l3.any():
                    continue
                scoped_done = len(row_scopes)
                chunk_positions = start + np.flatnonzero(page_l3)
                chunk = take.keys.take(pa.array(chunk_positions))
                rows = await self._rows_from_l3(table, chunk)
                if row_scoped:
                    # the worker kept these keys on the copy's same rows (the copy changes only by this follower's
                    # applies, never during its pass): their held rows' scopes, for the new rows' judgment
                    mine, _ = await self._held_scopes(table, chunk, held_scopes)
                    scopes, stays, rows_stay = await self._page_scopes(table, chunk, rows, mine, held_scopes)
                    row_scopes.append(scopes)
                    if stays is not None:
                        left_out[chunk_positions[~stays]] = True
                        chunk_positions = chunk_positions[stays]
                        chunk, rows = await self._kept(chunk, stays, rows, rows_stay)
                if not chunk.num_rows:
                    continue
                torn = True
                await asyncio.to_thread(
                    self._backend.stage_keys, keys_stage, table.name, table.key, chunk, rows_stage=rows_stage
                )
                await asyncio.to_thread(self._backend.stage_rows, rows_stage, table.name, rows, table.key)
                torn = False
                staged[chunk_positions] = True
            scoped_done = len(row_scopes)
        except _FileWaitError, LookupError:
            raise
        except Exception as exc:
            if torn or merged.as_is:
                # as _stage_keyed: a keys page without its rows, or files staged after the pages: read again
                raise
            part = (
                await self._staged_now(table, take, staged, np.zeros(count, dtype=bool), row_scopes[:scoped_done])
                if staged.any()
                else None
            )
            raise _PartlyStaged(exc, part) from exc
        if merged.as_is:
            await self._staged_as_is(table, rows_stage, merged.as_is)
            self._staged_files = with_entry(
                self._staged_files,
                table.name,
                self._staged_files.get(table.name, frozenset()) | frozenset(file for file, _, _ in merged.as_is),
            )
        if merged.record is not None:
            # in the same change as the table's rows: a record entry and the delete it names publish together
            backend = self._backend
            assert isinstance(backend, _StagesRecords)  # noqa: S101 -- the merge builds a record only for such a backend
            await asyncio.to_thread(backend.stage_record, rows_stage, table.name, merged.record)
        if merged.newest is not None and (staged.any() or merged.as_is):
            await self._stage_trim(table, rows_stage, merged.newest)
        if fallbacks:
            self._fell_back(table, fallbacks)
        return await self._staged_now(table, take, staged, left_out, row_scopes)

    def _stage_merged_pages(self, table: FollowedTable, keys_stage: str, rows_stage: str, merged: _MergedStage) -> None:
        """the worker's stage staged by reference: its keys (a keys page in each stage, as each page's keys were) and
        its rows, a page a file. Blocking: on a thread.

        A keys page then a rows page for every key at once is the change a keys page and a rows page a page made: a
        pass's keys are distinct, so no page's keys undo another page's rows.
        """
        self._backend.stage_keys(keys_stage, table.name, table.key, merged.keys, rows_stage=rows_stage)
        for rows in merged.rows:
            self._backend.stage_rows(rows_stage, table.name, rows, table.key)

    async def _merged_in_store(
        self,
        table: FollowedTable,
        take: _Take,
        fallbacks: dict[str, dict[str, Any]],
        held: frozenset[str],
        row_scoped: bool,
        *,
        ahead: Mapping[str, Any] = _NO_RECORDS,
    ) -> _MergedStage:
        """a pass's merge of a table that opts in to delta files, and its pages cut, in the copy's worker, written into
        a slot of the backend's store (``copy_key_work.merged_job`` with ``staging``) and claimed here mapped. The
        slot is let go unclaimed whenever the job does not answer (it failed, its worker died, the pass was
        cancelled) or answers a wait: nothing of it is left in the store.

        :param table: the table
        :ptype table: FollowedTable
        :param take: the pass's keys at their epochs
        :ptype take: _Take
        :param fallbacks: the keys read from L3 this pass, by why: their count and the files named; filled here
        :ptype fallbacks: dict[str, dict[str, Any]]
        :param held: the scopes a write in progress holds
        :ptype held: frozenset[str]
        :param row_scoped: whether the table's scope is in its rows alone
        :ptype row_scoped: bool
        :return: the stage
        :rtype: _MergedStage
        :raises _FileWaitError: when an epoch's file is missing or unreadable
        """
        backend = self._backend
        assert _stages_merged_rows(backend)  # noqa: S101 -- _stage_keyed's condition
        inputs = await self._merge_inputs(table, take, ahead=ahead)
        plan, named, whys, root, flags, as_is = (
            inputs.plan,
            inputs.named,
            inputs.whys,
            inputs.root,
            inputs.flags,
            inputs.as_is,
        )
        spec, recorded, cleared = inputs.spec, inputs.recorded, inputs.cleared
        count = take.keys.num_rows
        if flags is not None and bool(flags.all()):
            # every key's row is a file's, applied as it is (never a table whose scope is in its rows, _as_is): its
            # keys staged as they were taken (a selection, no copy), no merge
            return _MergedStage(
                keys=take.keys.select(list(table.key)),
                rows=(),
                scopes=None,
                staged=np.ones(count, dtype=bool),
                left_out=np.zeros(count, dtype=bool),
                by_l3=np.zeros(count, dtype=bool),
                as_is=as_is,
                # no merge runs: the clears of the files applied as they are are each judged by one keyed lookup of
                # their own record key, as the merge's unprobed clears are
                record=await self._judged(table, spec, None, from_ipc(cleared) if cleared else None),
                newest=inputs.newest,
            )
        if not inputs.early:
            # the record's entries of the keys merged, read by key in a query worker (_recorded), as _merge_from_files
            # reads them beside the held rows
            merging = take.keys if flags is None else take.keys.filter(pa.array(~flags))
            recorded = await self._recorded(table, spec, merging, inputs.since)
        # the copy's rows of the pass's keys (each held row, and for a table whose scope is in its rows the key and
        # scope columns of every key's rows) are read by the worker, by key, off the version leased here
        # (copy_key_work.merged_job's held_at): only the keys, the version's name, its store and the rows' rail schema
        # cross. Why (a whole load, 2026-12-06): read here (_held_arrow, _copy_rows_of_keys) and copied to IPC for the
        # job, they crossed this process twice, and on a warm copy a load is mostly updates, so they are as many as
        # the merged rows: this process held 3.1-3.9 GiB private, 2-2.7 GiB of it in blocks of 64 MiB or more
        types = self._reads[table.name].types
        # a table whose full is staged and not yet published: the worker reads its held rows off the full's staged
        # parts, by key, never the leased version's rows from before it (_held_from_full)
        full = self._held_from_full.get(table.name)
        staged_full = None
        staged_states: tuple[str, tuple[str, ...]] | None = None
        if full is not None:
            hands = self._backend
            if not _reads_staged_parts(hands):
                raise LookupError(f"{table.name}: the copy's backend hands no staged full to the merge")
            whole = full.get(None)
            if whole is not None:
                staged_full = await hands.staged_full_parts(whole, table.name)
            else:
                # landed state by state: the parts of the states not yet landed alone, and each key read where its
                # state is (copy_key_work._held_in_version's staged_states)
                if table.scope is None or table.scope_in_key is None:
                    raise LookupError(f"{table.name}: a full staged by state is read by its key's state column")
                column, prefix = table.scope
                values = tuple(sorted(scope[len(prefix) :] for scope in full if scope is not None))
                staged_full = await hands.staged_full_parts(next(iter(full.values())), table.name, values)
                staged_states = (column, values)
        keys_ipc, held_ipc, plan_bytes = await asyncio.to_thread(
            _merge_ipc, take.keys, pa.schema(list(types.items())).empty_table(), plan
        )
        taking = asyncio.ensure_future(asyncio.to_thread(_merge_room, backend))
        try:
            slot, lease = await asyncio.shield(taking)
        except asyncio.CancelledError:
            taking.add_done_callback(lambda done: _let_go_when_taken(backend, done))
            raise
        finally:
            # it holds the take's error, which raises through this frame: let go, or the two are a cycle only a full
            # collection frees (frames_released's WHY)
            del taking
        tables: Mapping[str, Any] = frozen()
        try:
            try:
                (
                    wait,
                    _rows,
                    _at,
                    _from_l3,
                    fell_back,
                    _applied,
                    _dropped,
                    _kept,
                    _unjudged,
                    held_read,
                ) = await self._workers.run(
                    merged_job,
                    table.name,
                    tuple(table.key),
                    frozenset(table.instant_keys),
                    keys_ipc,
                    held_ipc,
                    plan_bytes,
                    tuple(sorted(named.items())),
                    tuple(sorted(whys.items())),
                    None if root is None else str(root),
                    b"" if flags is None else np.asarray(flags, dtype=bool).tobytes(),
                    None if spec is None else spec.plain(),
                    recorded,
                    cleared,
                    (
                        slot,
                        self._page_size,
                        (table.scope[0], table.scope[1]) if row_scoped and table.scope is not None else None,
                        b"",
                        tuple(sorted(held)) if held else None,
                    ),
                    (
                        slot[0],
                        lease.version.name,
                        lookup_casts(table, table.key),
                        self._copy_columns(table) if row_scoped else (),
                        # a table this change empties for a reset holds no row before it (_held_arrow's rule,
                        # copy_key_work.holds_no_row): the worker reads none of the leased version's old rows
                        table.name in self._staged_emptied,
                    ),
                    staged_full,
                    staged_states,
                )
            finally:
                # the job answered, failed, its worker died, or the pass no longer awaits it (cancelled): the version
                # goes (shielded, so a second cancel cannot keep it). A worker still reading holds the version's read
                # lock itself; one not yet reading finds it gone and fails, which nobody awaits
                await asyncio.shield(asyncio.to_thread(lease.release))
            # what the worker's read of the held rows cost, for the pass's line (_StageSources.held_read)
            parts, probed, unordered = held_read
            self._sources = replace(
                self._sources,
                held_parts=self._sources.held_parts + parts,
                held_rows_probed=self._sources.held_rows_probed + probed,
                held_unordered_parts=self._sources.held_unordered_parts + unordered,
            )
            if wait is None:
                tables = await asyncio.to_thread(backend.merged_rows, slot)
        except BaseException:
            # the job failed, its worker died or the pass was cancelled: the slot goes, whatever it holds (shielded,
            # so a second cancel cannot leave it)
            await asyncio.shield(asyncio.to_thread(backend.discard_merged_rows, slot))
            raise
        if wait is not None:
            await asyncio.to_thread(backend.discard_merged_rows, slot)
            name, epoch, why, error = wait
            if why == "file_unreadable":
                log.warning(
                    "an epoch's delta file is on the volume and cannot be read",
                    extra={"extra_data": {"table": table.name, "epoch": epoch, "file": name, "error": error}},
                )
            # never read around (decision 29): the table waits for the writer to recreate it, counted and logged
            raise _FileWaitError(table.name, name, epoch, why)
        for why, keys_read, files in fell_back:
            fell = fallbacks.setdefault(why, {"keys": 0, "files": set()})
            fell["keys"] += keys_read
            fell["files"] |= set(files)
        staged, left_out, by_l3 = await asyncio.to_thread(merged_flags, tables)
        # the merge's drops and record rows, written to the slot by the worker beside the stage (owner's ruling on the
        # fold of v0.96.6, 2026-12-08): the drops a byte a key, the record's rows mapped from the store
        dropped, kept, unjudged = await asyncio.to_thread(merged_drops_and_record, tables)
        scopes = await asyncio.to_thread(_copied, tables[MERGED_SCOPES]) if row_scoped else None
        return _MergedStage(
            keys=tables[MERGED_KEYS],
            rows=tuple(merged_rows_files(tables)),
            scopes=scopes,
            staged=staged,
            left_out=left_out,
            by_l3=by_l3,
            as_is=as_is,
            dropped=dropped if dropped.any() else None,
            record=await self._judged(table, spec, kept, unjudged),
            newest=inputs.newest,
        )

    async def _staged_now(
        self, table: FollowedTable, take: _Take, staged: Any, left_out: Any, row_scopes: Sequence[Any]
    ) -> _Staged:
        """one table's keyed stage this pass, cut from the take by which keys were staged and which left out
        (:func:`~threetears.core.collections.copy_key_work.staged_of`), in the copy's worker process; under
        :data:`INLINE_KEYS` pairs here, on the loop.

        Why the split: on a thread it took 6.3 ms of the serving process's CPU at 100,000 keys and 64 ms at 1,000,000
        (2026-11-25, macOS arm64, Python 3.14), half of it the filters (a copy of the rows kept, 24 ms at 1,000,000) and
        half each key's scope spelled and the distinct ones found (26 ms). The whole cut sent to the worker cost the
        serving process 63 ms at 1,000,000, the take and the stage copied there and back, so the filters stay a memory
        copy on a thread (:func:`_filtered`'s rule) and only the scopes cross: the keys' scope column out, each key's
        scope back. 0.2 ms at 2,000 here, under the round trip's 0.6-0.8 ms. Before the thread it was a page's table
        joined and let go on the loop, which cost it milliseconds a pass (4,000 pages of 50 keys, 2026-11-23).

        :param table: the table
        :ptype table: FollowedTable
        :param take: the pass's keys at their epochs
        :ptype take: _Take
        :param staged: per key of the take, whether it was staged
        :ptype staged: numpy.ndarray
        :param left_out: per key of the take, whether it was left pending for a held scope a row of it is of
        :ptype left_out: numpy.ndarray
        :param row_scopes: for a table whose scope is in its rows, each page's staged keys with their rows' scopes
        :ptype row_scopes: Sequence[pyarrow.Table]
        :return: the stage
        :rtype: _Staged
        """
        key = tuple(table.key)
        row_scoped = table.scope is not None and table.scope_in_key is None
        schema = pa.schema([(column, pa.string()) for column in key] + [(_SCOPE, pa.string())])
        late_keys = int(np.count_nonzero(left_out))
        # every scope staged this pass, a key's the stage held already among them (its finished mark, _staged_more)
        also: frozenset[str | None] = frozenset()
        if row_scoped and take.fresh_keys is not None and not take.fresh_keys[staged].all():
            # a key the stage holds already, whose scope is in its rows: its row's scope is new to the stage only if
            # the stage lacks that key with that scope (the row may have moved state)
            lacked, also = await asyncio.to_thread(
                _scope_rows_lacked, key, _joined(row_scopes, schema), self._staged_scope_rows.get(table.name, ())
            )
            row_scopes = (lacked,)
        if take.pairs.num_rows < INLINE_KEYS:
            pairs, scopes, scope_set, late, late_keys = staged_of(
                key,
                _scope_at(table),
                row_scoped,
                take.keys,
                take.pairs,
                staged,
                left_out,
                _joined(row_scopes, schema) if row_scoped else None,
                take.fresh_pairs,
                take.fresh_keys,
            )
            return _Staged(
                pairs=pairs, scopes=scopes, scope_set=frozenset(scope_set) | also, late=late, late_keys=late_keys
            )
        # the cut is filters, a copy of the rows kept (memory, as _filtered): on a thread, with the scope column's hand-off
        at = _scope_at(table)
        pairs, late, kept, joined_scopes, source = await asyncio.to_thread(
            _stage_cut_and_source, key, take, staged, left_out, at, row_scopes if row_scoped else None, schema
        )
        if source is None:
            # a table of no scope: its one state, named None
            scopes = kept.append_column(_SCOPE, pa.nulls(kept.num_rows, pa.string()))
            scope_set = (None,) if kept.num_rows else ()
        else:
            column, scope_set = await self._workers.run(staged_scopes_job, None if at is None else at[0], source)
            assert at is not None or joined_scopes is not None  # noqa: S101 -- a source is one or the other
            scopes = joined_scopes if at is None else kept.append_column(_SCOPE, from_ipc(column).column(_SCOPE))
        if take.fresh_keys is not None and not row_scoped:
            # a key the stage holds already holds its scope there (its key, or none, names it): its row is staged
            # again, never its scope
            scopes = await asyncio.to_thread(scopes.filter, pa.array(take.fresh_keys[staged]))
        scopes = scopes.select([*key, _SCOPE])
        return _Staged(
            pairs=pairs, scopes=scopes, scope_set=frozenset(scope_set) | also, late=late, late_keys=late_keys
        )

    async def _heard_batches(self, table: FollowedTable, batches: Sequence[tuple[Any, str | None]]) -> list[Any]:
        """each batch of keys at its epoch as the batch heard (:func:`_heard_batch`), spelled in the copy's worker
        process (:mod:`~threetears.core.collections.copy_key_work`); text keys up to
        :data:`~threetears.core.collections.copy_key_work.HEARD_INLINE_TEXT_KEYS` (a timestamp key's under
        :data:`INLINE_KEYS`) here, on the loop.

        :param table: the table
        :ptype table: FollowedTable
        :param batches: each batch of keys (one row a key, by position) and its epoch
        :ptype batches: Sequence[tuple[pyarrow.Table, str | None]]
        :return: the heard batches, in order
        :rtype: list[pyarrow.Table]
        """
        # text keys inline on the loop up to their measured bound; a timestamp key's, past the general one (copy_key_work)
        bound = INLINE_KEYS if table.instant_keys else HEARD_INLINE_TEXT_KEYS
        if sum(keys.num_rows for keys, _ in batches) <= bound:
            return [_heard_batch(table, keys, epoch) for keys, epoch in batches]
        blobs = await asyncio.to_thread(_ipcs, [keys for keys, _ in batches])
        answer = await self._workers.run(
            heard_job,
            tuple(table.key),
            frozenset(table.instant_keys),
            blobs,
            tuple(epoch for _, epoch in batches),
        )
        return [from_ipc(batch) for batch in answer]

    async def _cleared_reach(
        self,
        table: FollowedTable,
        held: Sequence[Any],
        known: Sequence[Any],
        prefixes: Sequence[Mapping[str, str]],
        epoch: str,
    ) -> Any:
        """the keys cleared prefixes reach as the batch heard at their epoch
        (:func:`copy_key_work.cleared_reach_of`): the copy's rows under them, and the keys heard or staged under them,
        matched, made distinct and spelled in the copy's worker process; under :data:`INLINE_KEYS` keys here.

        Why the worker: matching every key heard or staged against the prefixes took a thread 2.6 ms of CPU at 100,000
        keys and 20 ms at 1,000,000 (2026-11-25, macOS arm64, Python 3.14), CPU the serving process's cores owe its
        page serving; the hand-off is a copy of the batches' buffers on a thread (:func:`_ipcs`).

        :param table: the table
        :ptype table: FollowedTable
        :param held: the copy's rows under the prefixes (key columns as it holds them), in batches
        :ptype held: Sequence[pyarrow.Table]
        :param known: the keys heard or staged and not yet applied (key columns as text, ``__epoch``), in batches
        :ptype known: Sequence[pyarrow.Table]
        :param prefixes: the prefixes cleared
        :ptype prefixes: Sequence[Mapping[str, str]]
        :param epoch: the clearing epoch
        :ptype epoch: str
        :return: the batch
        :rtype: pyarrow.Table
        """
        pairs = tuple(tuple(sorted(prefix.items())) for prefix in prefixes)
        schema = _heard_schema(table.key)
        if sum(rows.num_rows for rows in held) + sum(batch.num_rows for batch in known) < INLINE_KEYS:
            return cleared_reach_of(table.key, table.instant_keys, held, _joined(known, schema), pairs, epoch)
        rows, keys = await asyncio.to_thread(lambda: (_ipcs(held), joined_ipc(known, schema)))
        return from_ipc(
            await self._workers.run(
                cleared_reach_job, tuple(table.key), frozenset(table.instant_keys), rows, keys, pairs, epoch
            )
        )

    async def _taken_now(
        self,
        table: FollowedTable,
        batches: Sequence[Any],
        staged: Sequence[Any],
        held: frozenset[str],
        bar: str | None,
    ) -> _Take:
        """a pass's keys of one table from the batches heard (:func:`copy_key_work.taken_of`), in the copy's worker
        process; under :data:`_TAKEN_INLINE_KEYS` keys here, on the loop.

        Why the worker: on a thread it took 84 ms of CPU at 100,000 keys, 167 ms at 200,000 and 1.06 s at 1,000,000
        (2026-11-25, macOS arm64, Python 3.14): the serving process's cores, taken from page serving. The hand-off is
        the batches joined and copied into one IPC stream on a thread (:func:`joined_ipc`, IO).

        :param table: the table
        :ptype table: FollowedTable
        :param batches: the batches heard, the owner's snapshot
        :ptype batches: Sequence[pyarrow.Table]
        :param staged: the keys at their epochs earlier passes staged and no apply has taken yet
        :ptype staged: Sequence[pyarrow.Table]
        :param held: the scopes a write in progress holds
        :ptype held: frozenset[str]
        :param bar: the table's generation read before the pass's stamp; None for none
        :ptype bar: str | None
        :return: the take
        :rtype: _Take
        """
        if sum(batch.num_rows for batch in (*batches, *staged)) <= _TAKEN_INLINE_KEYS:
            return _taken(table, batches, staged, held, bar)
        schema = _heard_schema(table.key)
        heard_ipc, staged_ipc = await asyncio.to_thread(
            lambda: (joined_ipc(batches, schema), joined_ipc(staged, schema) if staged else b"")
        )
        answer = await self._workers.run(
            taken_job,
            tuple(table.key),
            _scope_at(table),
            table.delta_files,
            heard_ipc,
            staged_ipc,
            tuple(sorted(held)) if held else None,
            bar,
        )
        return _take_of(taken_answer(answer))

    @staticmethod
    async def _kept(chunk: Any, stays: Any, rows: Any, rows_stay: Any) -> tuple[Any, Any]:
        """a page's keys and rows less those left pending: the flags' filters, a copy of every kept row's values. On a
        thread past :data:`INLINE_KEYS` rows, here on the loop under it (:func:`_filtered`).

        :param chunk: the page's keys
        :ptype chunk: pyarrow.Table
        :param stays: per key, whether it stays
        :ptype stays: numpy.ndarray
        :param rows: the page's rows
        :ptype rows: pyarrow.Table
        :param rows_stay: per row, whether it stays
        :ptype rows_stay: numpy.ndarray
        :return: the keys and the rows kept
        :rtype: tuple[pyarrow.Table, pyarrow.Table]
        """
        if chunk.num_rows + rows.num_rows < INLINE_KEYS:
            return _filtered(chunk, stays), _filtered(rows, rows_stay)
        return await asyncio.to_thread(lambda: (_filtered(chunk, stays), _filtered(rows, rows_stay)))

    async def _held_scopes(self, table: FollowedTable, page: Any, held_scopes: Any) -> tuple[Any, Any]:
        """the rows the copy holds of a page's keys, each key with its scope, and which keys of the page are staged now
        (a key whose held row is of a scope a write holds is left out): the copy's read on a thread (IO), the rest in
        the copy's worker process (:func:`copy_key_work.held_scopes_of`); under :data:`INLINE_KEYS` keys here.

        :param table: a table whose scope is in its rows only
        :ptype table: FollowedTable
        :param page: the page's keys, key columns as text
        :ptype page: pyarrow.Table
        :param held_scopes: the scopes a write in progress holds; None for none
        :ptype held_scopes: pyarrow.Array | None
        :return: the held rows' keys and scopes (key columns as text, ``__scope``), and per key of the page whether it
            is staged now; None when every one is
        :rtype: tuple[pyarrow.Table, numpy.ndarray | None]
        """
        assert table.scope is not None  # noqa: S101 -- the caller's condition
        held = await self._copy_rows_of_keys(table, table.key, page)
        if page.num_rows + held.num_rows < INLINE_KEYS:
            return held_scopes_of(table.key, table.instant_keys, table.scope, page, held, held_scopes)
        page_ipc, held_ipc = await asyncio.to_thread(_ipcs, [page, held])
        answer = await self._workers.run(
            held_scopes_job,
            tuple(table.key),
            frozenset(table.instant_keys),
            tuple(table.scope),
            page_ipc,
            held_ipc,
            None if held_scopes is None else tuple(held_scopes.to_pylist()),
        )
        return held_scopes_answer(answer)

    async def _page_scopes(
        self, table: FollowedTable, chunk: Any, rows: Any, mine: Any, held_scopes: Any
    ) -> tuple[Any, Any, Any]:
        """a page's keys' scopes, the row the copy holds and the row read now each, and which keys and rows stay staged
        (:func:`copy_key_work.page_scopes_of`), in the copy's worker process; under :data:`INLINE_KEYS` keys here.

        :param table: a table whose scope is in its rows only
        :ptype table: FollowedTable
        :param chunk: the page's keys staged now, key columns as text
        :ptype chunk: pyarrow.Table
        :param rows: their rows read now
        :ptype rows: pyarrow.Table
        :param mine: the rows the copy holds of the page (:meth:`_held_scopes`)
        :ptype mine: pyarrow.Table
        :param held_scopes: the scopes a write in progress holds; None for none
        :ptype held_scopes: pyarrow.Array | None
        :return: the keys with each row's scope, and per key of the chunk and per row whether it stays (None: all do)
        :rtype: tuple[pyarrow.Table, numpy.ndarray | None, numpy.ndarray | None]
        """
        assert table.scope is not None  # noqa: S101 -- the caller's condition
        # the rows' key and scope columns alone cross: a selection of the rows' own columns, nothing copied
        found = rows.select([*table.key, table.scope[0]])
        if chunk.num_rows + found.num_rows + mine.num_rows < INLINE_KEYS:
            return page_scopes_of(table.key, table.instant_keys, table.scope, chunk, found, mine, held_scopes)
        chunk_ipc, found_ipc, mine_ipc = await asyncio.to_thread(_ipcs, [chunk, found, mine])
        answer = await self._workers.run(
            page_scopes_job,
            tuple(table.key),
            frozenset(table.instant_keys),
            tuple(table.scope),
            chunk_ipc,
            found_ipc,
            mine_ipc,
            None if held_scopes is None else tuple(held_scopes.to_pylist()),
        )
        return page_scopes_answer(answer)

    async def _rows_from_l3(self, table: FollowedTable, keys: Any) -> Any:
        """some keys' rows as L3 holds them now, read by key in one statement.

        :param table: the table
        :ptype table: FollowedTable
        :param keys: the keys, key columns as text: a page of them
        :ptype keys: pyarrow.Table
        :return: one Arrow table of the rows that exist, typed as the rail answers them
        :rtype: pyarrow.Table
        """
        read = self._reads[table.name]
        began = time.monotonic()
        # the page's key columns bound as they are, Arrow (KeyBatch's Arrow mode): never a Python object a key
        rows: list[Any] = await read_keyed_arrow(
            self._l3,
            table.name,
            keys=KeyBatch(table.key, [keys.column(column) for column in table.key], read.casts),
            types=read.types,
            batch=keys.num_rows,
        )
        sources = self._sources
        self._sources = replace(
            sources,
            keyed_keys=sources.keyed_keys + keys.num_rows,
            keyed_rows=sources.keyed_rows + rows[0].num_rows,
            keyed_seconds=sources.keyed_seconds + time.monotonic() - began,
        )
        return rows[0]

    async def _merge_from_files(
        self,
        table: FollowedTable,
        take: _Take,
        fallbacks: dict[str, dict[str, Any]],
        *,
        ahead: Mapping[str, Any] = _NO_RECORDS,
    ) -> _FromFiles:
        """every key's row of a table that opts in to delta files, from its epochs' files: the row the copy holds, with
        every change of it in each epoch it was heard at applied in order, as L3 merged them
        (:class:`~threetears.core.collections.delta_files.HeldDeltaRows`). A key one of whose epochs names no file (an
        older writer's), or whose record is gone, is read from L3 by key instead, and counted in ``fallbacks``; a
        missing or unreadable file is never read around (decision 29): it raises, and the table waits for it.

        Why one merge a pass, in the copy's worker process: each file was read into Python rows (``to_pylist``, about
        ten times its Arrow: 291 MB for 200,000 rows of 15 text columns) and every epoch's kept through the pass, and
        each key's changes grouped and merged in a Python loop on the event loop (2026-11-23 audit, P0). Then the merge
        ran on a thread: 98 ms of the serving process's CPU for 100,000 keys over four files and 210 ms for 200,000,
        and the files' reads (validated in full) 8-13 ms more (2026-11-25, macOS arm64, Python 3.14), cores the pod's
        page serving needs. Now the plan (:func:`~threetears.core.collections.copy_key_work.epoch_plan_of`) and the
        merge (:func:`~threetears.core.collections.copy_key_work.merged_job`, the files read there) run in the copy's
        worker; the loop's own part is the epochs' records, read together (:func:`read_changes`), and the copy's rows are
        read here on a thread (IO). The keys' epochs are the owner's snapshot (immutable batches), so nothing heard
        meanwhile can change them.

        A file whose rows are whole and final for every key it holds this pass (``copy_key_work.as_is_of``) is applied as
        it is: its keys are neither merged nor read from the copy, and the file is staged by name after the pass's pages
        (:meth:`_stage_as_is`). Measured at election-night size (2026-12-02, ``test_copy_start_newest_first_budget``,
        a local run): of the catch-up's 75.7 s over 51 passes, 31.9 s was this read of the copy's rows and 14.1 s the
        merge, for files that held new runs and whole offices loaded again.

        :param table: the table
        :ptype table: FollowedTable
        :param take: the pass's keys at their epochs
        :ptype take: _Take
        :param fallbacks: the keys read from L3 this pass, by why: their count and the files named; filled here
        :ptype fallbacks: dict[str, dict[str, Any]]
        :return: the merged rows
        :rtype: _FromFiles
        :raises _FileWaitError: when an epoch's file is missing or unreadable
        :raises GenerationUnavailableError: when the log cannot be read (the pass fails and is tried again)
        """
        inputs = await self._merge_inputs(table, take, ahead=ahead)
        plan, named, whys, root = inputs.plan, inputs.named, inputs.whys, inputs.root
        flags, as_is, spec, early = inputs.flags, inputs.as_is, inputs.spec, inputs.early
        recorded, cleared, newest = inputs.recorded, inputs.cleared, inputs.newest
        if flags is not None and bool(flags.all()):
            empty = pa.schema(list(self._reads[table.name].types.items())).empty_table()
            return _FromFiles(
                rows=empty,
                at=np.zeros(0, dtype=np.int64),
                from_l3=np.zeros(take.keys.num_rows, dtype=bool),
                fallbacks=frozen(),
                applied=sum(rows for _, _, rows in as_is),
                as_is=as_is,
                newest=newest,
                # no merge runs: the clears of the files applied as they are are each judged by one keyed lookup of
                # their own record key, as the merge's unprobed clears are
                record=await self._judged(table, spec, None, from_ipc(cleared) if cleared else None),
            )
        # the copy's rows of every other key (a local read, IO): a key read from L3 instead is held and left out at
        # the end
        merging = take.keys if flags is None else take.keys.filter(pa.array(~flags))
        held = await self._held_arrow(table, merging)
        keys_ipc, held_ipc, plan_bytes = await asyncio.to_thread(_merge_ipc, take.keys, held, plan)
        if not early:
            # read by key beside the held rows for the keys merged
            recorded = await self._recorded(table, spec, merging, inputs.since)
        wait, rows, at, from_l3, fell_back, applied, dropped, kept, unjudged = merged_answer(
            await self._workers.run(
                merged_job,
                table.name,
                tuple(table.key),
                frozenset(table.instant_keys),
                keys_ipc,
                held_ipc,
                plan_bytes,
                tuple(sorted(named.items())),
                tuple(sorted(whys.items())),
                None if root is None else str(root),
                b"" if flags is None else np.asarray(flags, dtype=bool).tobytes(),
                None if spec is None else spec.plain(),
                recorded,
                cleared,
            )
        )
        if wait is not None:
            name, epoch, why, error = wait
            if why == "file_unreadable":
                log.warning(
                    "an epoch's delta file is on the volume and cannot be read",
                    extra={"extra_data": {"table": table.name, "epoch": epoch, "file": name, "error": error}},
                )
            # never read around (decision 29): the table waits for the writer to recreate it, counted and logged
            raise _FileWaitError(table.name, name, epoch, why)
        for why, count, files in fell_back:
            fell = fallbacks.setdefault(why, {"keys": 0, "files": set()})
            fell["keys"] += count
            fell["files"] |= set(files)
        return _FromFiles(
            rows=rows,
            at=at,
            from_l3=from_l3,
            fallbacks=frozen({why: (count, frozenset(files)) for why, count, files in fell_back}),
            applied=applied + sum(rows for _, _, rows in as_is),
            as_is=as_is,
            dropped=dropped if dropped is not None and dropped.any() else None,
            record=await self._judged(table, spec, kept, unjudged),
            newest=newest,
        )

    async def _merge_inputs(
        self, table: FollowedTable, take: _Take, *, ahead: Mapping[str, Any] = _NO_RECORDS
    ) -> _MergeInputs:
        """what a pass's merge of a table that opts in to delta files starts from, for both of its routes
        (:meth:`_merge_from_files`, :meth:`_merged_in_store`): the epoch plan, each epoch's file (or why it names
        none), the files' directory, the files applied as they are with the keys they hold, the table's record of
        recent deletes with its entries read for the pass, the clears' record rows of the files the merge never reads,
        and the newest row epoch the pass's records name.

        :param table: the table
        :ptype table: FollowedTable
        :param take: the pass's keys at their epochs
        :ptype take: _Take
        :param ahead: each epoch's change record this pass's take read already (:meth:`_take_files_of`): not read again
        :ptype ahead: Mapping[str, EpochChange]
        :return: the inputs
        :rtype: _MergeInputs
        :raises _FileWaitError: when an epoch's record is gone
        """
        plan = await self._epoch_plan(take)
        # function-local: each epoch's file, or why it names none (one an epoch, a commit, never one a key)
        named: dict[str, str] = {}
        whys: dict[str, str] = {}
        # each epoch's range of row stamps as its record or list entry says it (s_min, s_max; None for a writer's from
        # before the field), for the as-it-is check's range rule (fast-path order 2, 2026-12-05): one an epoch
        ranges: dict[str, tuple[int | None, int | None]] = {}
        # the epochs a catch-up from the durable list applied take their file from it, never the log, which aged past
        # their records (owner's ruling 2026-12-04); the plan orders them with the rest, oldest token first: the list's
        # order, which is the log's
        listed = self._states[table.name].listed
        for epoch in plan.order:
            if epoch in listed:
                file, keys_only, low, high = listed[epoch]
                ranges[epoch] = (low, high)
                if keys_only:
                    whys[epoch] = "keys_only_file"
                else:
                    named[epoch] = file
        # every other epoch's record in one read of the log (a key): one read an epoch was 560 round trips for one
        # load's pass, 23-47 s of its staging (replay run 20, 2026-11-29)
        # the records the pass's take read already are not read again (why: the take of changes held by file name
        # reads their records to find their files, and the merge read every one again, two reads of the log a pass)
        asked = [epoch for epoch in plan.order if epoch not in listed and epoch not in ahead]
        fresh = (
            dict(zip(asked, await read_changes(self._changes, table.name, asked), strict=True))
            if asked and self._changes is not None
            else {}
        )
        recorded_epochs = tuple(epoch for epoch in plan.order if epoch not in listed)
        records = tuple(ahead[epoch] if epoch in ahead else fresh.get(epoch) for epoch in recorded_epochs)
        for epoch, record in zip(recorded_epochs, records, strict=True):
            if record is None:
                # never read from L3 (decision 29): no record names a file, so the writer recovers the table
                raise _FileWaitError(table.name, _no_record(table.name, epoch), epoch, "record_missing")
            ranges[epoch] = (record.s_min, record.s_max)
            if record.delta_file is None:
                whys[epoch] = "no_file_named"
            elif record.delta_file_keys_only:
                # a keys-only file (lost-write recovery's, a log restore's) names keys without their rows: each key's
                # current row is read from L3 by key in the pages staging reads (_rows_of_page: found is upserted,
                # absent deleted), never the file's null columns merged. A key named that did not change reads back as
                # the row the copy holds. Never the file read here: the worker's row reader refuses it
                whys[epoch] = "keys_only_file"
            else:
                named[epoch] = record.delta_file
        root = delta_files_root()
        # the highest row epoch the pass's commits stamped, one a commit (never one a key): the record's window
        # (:meth:`_stage_trim`). An epoch a catch-up took from the durable list has no record read, so names none
        newest = max(
            (record.s_max for record in records if record is not None and record.s_max is not None), default=None
        )
        # the table's record of recent deletes, for a backend keeping one of it; its new rows built where the merge runs
        backend = self._backend
        spec = backend.record_spec(table.name) if isinstance(backend, _StagesRecords) else None
        # Why read before the as-is check (record build order step 4, 2026-12-05): for a copy holding the row epoch the
        # as-is check routes a whole file holding a key the record floors above its row to the merge, so it needs the
        # entries first. Read ONCE for the pass's keys, by key, and handed to both jobs: the merge never reads it again.
        # No probe is added: such a copy merges every key while the range rule is off (as_is_routed_of's guard), so the
        # keys merged were the pass's keys already. A copy holding no epoch keeps today's read, after the check, for the
        # keys merged alone (the check applies its files whatever the record says, and records nothing)
        early = spec is not None and EPOCH_COLUMN in self._reads[table.name].types
        # the record's buckets that can bar a row of this pass: from the minute before its lowest stamp's on, never the
        # clock (copy_key_work.record_since says why nothing is missed). Every epoch of the plan has its range here
        since = record_since(tuple(ranges[epoch][0] for epoch in plan.order))
        recorded = await self._recorded(table, spec, take.keys, since) if early else b""
        # the files applied as they are, and the keys they hold: no held row read for them, and no merge
        flags, as_is, cleared = await self._as_is(
            table, take, plan, named, whys, root, ranges, spec if early else None, recorded
        )
        return _MergeInputs(
            plan=plan,
            named=named,
            whys=whys,
            root=root,
            flags=flags,
            as_is=as_is,
            spec=spec,
            early=early,
            recorded=recorded,
            cleared=cleared,
            newest=newest,
            since=since,
        )

    async def _as_is(
        self,
        table: FollowedTable,
        take: _Take,
        plan: _EpochPlan,
        named: Mapping[str, str],
        whys: Mapping[str, str],
        root: Path | None,
        ranges: Mapping[str, tuple[int | None, int | None]],
        spec: RecordSpec | None = None,
        recorded: bytes = b"",
    ) -> tuple[Any, tuple[tuple[str, tuple[int, int, int, int, int, bytes] | None, int], ...], bytes]:
        """the pass's files applied as they are and the keys they hold (``copy_key_work.as_is_routed_of``), found in
        the copy's worker process: none for a backend whose apply worker does not read a file by name, a table whose
        scope is in its rows alone (its held scopes are read off each key's row), or an epoch naming no file.

        Each named epoch's range of row stamps (``ranges``) goes with it; the range rule stays off (``keep_newer``
        False) until the follower wiring switches it on with the apply's compare (fast-path order 3, after the
        catch-up speed is measured on a quiet machine, owner's ruling of 2026-12-05). Off, its routes count nothing.
        The table's record (``spec``) and its entries read for the pass's keys (``recorded``) go with it too, for the
        check's record route (record build order step 4); off, the check reads neither.

        :return: per key, whether a file applied as it is holds it (None: none is), those files, and the record's
            rows of the clears of the files the merge will not read, IPC (empty for none)
        :rtype: tuple[numpy.ndarray | None, tuple[tuple[str, tuple | None, int], ...], bytes]
        """
        if (
            root is None
            or whys
            or not named
            or not isinstance(self._backend, _StagesDeltaFiles)
            or (table.scope is not None and table.scope_in_key is None)
        ):
            return None, (), b""
        keys_ipc, _, plan_bytes = await asyncio.to_thread(_merge_ipc, take.keys, take.keys.slice(0, 0), plan)
        flags, as_is, _, cleared = as_is_answer(
            await self._workers.run(
                as_is_job,
                table.name,
                tuple(table.key),
                frozenset(table.instant_keys),
                tuple(self._reads[table.name].types),
                keys_ipc,
                plan_bytes,
                tuple(sorted(named.items())),
                str(root),
                tuple((epoch, *ranges.get(epoch, (None, None))) for epoch in sorted(named)),
                False,
                None if spec is None else spec.plain(),
                recorded,
            )
        )
        if not as_is or flags is None:
            # no file applied as it is: the merge reads every file, and records their clears itself
            return None, (), b""
        return flags, as_is, cleared

    async def _epoch_plan(self, take: _Take) -> _EpochPlan:
        """which keys each epoch names, and which keys no epoch orders
        (:func:`~threetears.core.collections.copy_key_work.epoch_plan_of`), in the copy's worker process; under
        :data:`INLINE_KEYS` pairs here, on the loop.

        Why the worker: on a thread it took 7.8 ms of the serving process's CPU at 100,000 keys and 77 ms at 1,000,000
        (2026-11-25, macOS arm64, Python 3.14); 0.2 ms at 2,000, under the worker's round trip (0.6-0.8 ms of the
        serving process's CPU). The hand-off is the pairs' two columns copied into IPC on a thread (:func:`_plan_ipc`).

        :param take: the pass's keys at their epochs
        :ptype take: _Take
        :return: the plan
        :rtype: _EpochPlan
        """
        pairs = take.pairs.select([_EPOCH, _AT])
        count = take.keys.num_rows
        if pairs.num_rows < INLINE_KEYS:
            order, positions, bounds, no_epoch = epoch_plan_of(pairs, count)
        else:
            blob = await asyncio.to_thread(_plan_ipc, pairs)
            order, positions, bounds, no_epoch = epoch_plan_answer(await self._workers.run(epoch_plan_job, blob, count))
        return _EpochPlan(order=order, positions=positions, bounds=bounds, no_epoch=no_epoch)

    async def _recorded(
        self, table: FollowedTable, spec: RecordSpec | None, keys: Any, since: int | None = None
    ) -> bytes:
        """the entries of ``table``'s record of recent deletes reaching any of ``keys``, as the merge job takes them
        (IPC; empty for none): read by key in a query worker (``CopyReads.record_of_keys``), its probes counted
        (:data:`_RECORD_PROBES`) and its buckets, probes and seconds added to the pass's line
        (:class:`_StageSources`, ``record``). A table the copy keeps no record of (``spec`` None) reads nothing.

        Why beside the held rows (2026-12-05): the merge seeds each key's floor from these entries, so a late upsert
        below a delete or clear an earlier pass applied is turned away; the read is the held rows' kind, by key in a
        query worker, its cost the keys' (``keys * (width + 1)`` probes a minute bucket), never the table's.

        :param table: the table
        :ptype table: FollowedTable
        :param spec: its record; None for none
        :ptype spec: RecordSpec | None
        :param keys: the keys read for, key columns as text: the pass's keys for a copy holding the row epoch (read
            once before the as-is check, record build order step 4), else the keys merged
        :ptype keys: pyarrow.Table
        :param since: the oldest bucket probed (``copy_key_work.record_since``); None for every bucket
        :ptype since: int | None
        :return: the entries, IPC; empty for none
        :rtype: bytes
        """
        found = b""
        if spec is not None:
            reading = time.monotonic()
            entries, counts = await self._copy.record_of_keys(spec, keys, since=since)
            if counts.probes:
                _RECORD_PROBES.labels(table=table.name).inc(counts.probes)
            self._sources = replace(
                self._sources,
                record_buckets=self._sources.record_buckets + counts.buckets,
                record_probes=self._sources.record_probes + counts.probes,
                record_seconds=self._sources.record_seconds + time.monotonic() - reading,
            )
            if entries.num_rows:
                found = await asyncio.to_thread(ipc_bytes, entries)
        return found

    async def _judged(self, table: FollowedTable, spec: RecordSpec | None, kept: Any, unjudged: Any) -> Any:
        """the record rows a pass stages: ``kept`` (judged by the merge against the entries read for the pass's keys)
        and those of ``unjudged`` (clears leading none of the merged keys) above what the record holds for their own
        bucket, depth and key, read by key in a query worker (``CopyReads.record_above``), counted
        (:data:`_RECORD_CLEAR_LOOKUPS`). A pass handing back no such clear asks no worker.

        Why (2026-12-05): the apply replaces a record row by its key, so a clear stamped below the entry its bucket
        holds for the same prefix replaced it, and an upsert between the two could come back later. The record read
        before the merge found it only for a clear leading one of the pass's keys.

        :param table: the table
        :ptype table: FollowedTable
        :param spec: its record; None for none
        :ptype spec: RecordSpec | None
        :param kept: the merge's judged record rows; None for none
        :ptype kept: pyarrow.Table | None
        :param unjudged: the merge's record rows of clears leading none of the merged keys; None for none
        :ptype unjudged: pyarrow.Table | None
        :return: the record rows to stage; None for none
        :rtype: pyarrow.Table | None
        """
        if spec is None or unjudged is None or not unjudged.num_rows:
            return kept
        above, counts = await self._copy.record_above(spec, unjudged)
        if counts.probes:
            _RECORD_CLEAR_LOOKUPS.labels(table=table.name).inc(counts.probes)
        if not above.num_rows:
            return kept
        if kept is None:
            return above
        # both the record's columns: the chunks put side by side, no row copied
        return pa.concat_tables([kept, above.cast(kept.schema)])

    async def _held_arrow(self, table: FollowedTable, keys: Any) -> Any:
        """the rows the copy holds of some keys, typed as the L3 rail answers them: a keyed lookup of the copy, never
        L3 (a query worker's, never a cursor here).

        Why the copy's: an upsert keeps every column its write left out, and the row's ``date_created``, from the row
        L3 held, which is the row the copy holds before the change (``docs/design-pod-delta-files.md``, decision 19).

        :param table: the table
        :ptype table: FollowedTable
        :param keys: the keys, key columns as text
        :ptype keys: pyarrow.Table
        :return: the held rows, every column typed as the rail answers it
        :rtype: pyarrow.Table
        """
        types = self._reads[table.name].types
        schema = pa.schema(list(types.items()))
        full = self._held_from_full.get(table.name)
        if full is not None and keys.num_rows:
            # a table whose full is staged and not yet applied: its keys merge onto the full's rows, never the copy's
            # from before it (_held_from_full)
            mine = await self._full_rows_of_keys(
                table, full, table.key, keys, [column.name for column in table.columns]
            )
            return await asyncio.to_thread(rail_typed, mine, types, schema)
        if holds_no_row(keys.num_rows, table.name in self._staged_emptied):
            # a table this change empties for a reset (_emptied_heard) holds no row before it: its keys merge onto
            # nothing, as L3 inserted them after the reset's marker (the worker's read of the staged route asks the
            # same, copy_key_work.holds_no_row)
            return schema.empty_table()
        mine = await self._copy.rows_of_keys(table, table.key, keys, [column.name for column in table.columns])
        return await asyncio.to_thread(rail_typed, mine, types, schema)

    async def _rows_of_page(
        self,
        table: FollowedTable,
        merged: _FromFiles,
        start: int,
        count: int,
        keep: Any,
        chunk: Any,
    ) -> Any:
        """a page's rows of the pass's merge (:meth:`_merge_from_files`), and the keys it reads from L3 read by key.

        :param table: the table
        :ptype table: FollowedTable
        :param merged: the pass's merge
        :ptype merged: _FromFiles
        :param start: the page's first key's position
        :ptype start: int
        :param count: how many keys the page holds
        :ptype count: int
        :param keep: per key of the page, whether it is staged now (a key of a held scope left out); None: every one
        :ptype keep: numpy.ndarray | None
        :param chunk: the page's keys staged now, in order
        :ptype chunk: pyarrow.Table
        :return: the rows that exist after the change, typed as the rail answers them
        :rtype: pyarrow.Table
        """
        low, high = (int(edge) for edge in np.searchsorted(merged.at, [start, start + count]))
        rows = merged.rows.slice(low, high - low)
        page_l3 = merged.from_l3[start : start + count]
        if keep is not None:
            # each merged row's key is of this page (its position in [start, start + count)): its flag is the key's
            # own, one gather (an np.isin sorted the page's positions, 0.15 ms of the loop for a 999-key page)
            stays = keep[merged.at[low:high] - start]
            # a filter is a copy of the rows kept (:func:`_filtered`): on a thread past the bound
            rows = (
                _filtered(rows, stays)
                if rows.num_rows < INLINE_KEYS
                else await asyncio.to_thread(_filtered, rows, stays)
            )
            page_l3 = page_l3[keep]
        if page_l3.any():
            read = await self._rows_from_l3(table, chunk.filter(pa.array(page_l3)))
            rows = pa.concat_tables([rows, read.select(rows.column_names).cast(rows.schema)])
        return rows

    def _fell_back(self, table: FollowedTable, fallbacks: Mapping[str, Mapping[str, Any]]) -> None:
        """count and say the keys of a table that opts in to delta files a pass read from L3 instead of their files.

        :param table: the table
        :ptype table: FollowedTable
        :param fallbacks: by why, the keys' count and the files named
        :ptype fallbacks: Mapping[str, Mapping[str, Any]]
        :return: nothing
        :rtype: None
        """
        for why, fell in sorted(fallbacks.items()):
            _DELTA_FILE_FALLBACKS.labels(table=table.name, why=why).inc(fell["keys"])
            slow_path(SLOW_DELTA_FILE_FALLBACK, fell["keys"], f"keys read from L3 by key, not their delta files: {why}")
            extra = {
                "extra_data": {
                    "table": table.name,
                    "why": why,
                    "keys": fell["keys"],
                    "files": sorted(fell["files"])[:_FILES_NAMED],
                }
            }
            if why == "keys_only_file":
                log.info("copy follower read keys from L3 by key: their epochs name a keys-only file", extra=extra)
            else:
                log.info(
                    "copy follower read keys from L3 by key: an older writer's epochs name no delta file", extra=extra
                )

    async def _stage_partitions(self, partitions: dict[str, list[Mapping[str, str]]], held: frozenset[str]) -> None:
        """stage each partition's change beside the copy as keyed changes: the partition is replaced. The copy's own
        rows of it leave (a local read) and L3's rows of it go in, read a page at a time as a key range: the
        partitions of one shape are batched, every value of the prefix's last column bound as one array beside its
        leading columns' values, and paged by the key. A load from files and a clear of a key prefix are alike.

        While a write holds some scopes, a partition whose rows (the copy's, or L3's) turn out to be of a held scope
        is put back with everything the table staged, to be read once the write commits.

        :param partitions: each table's partitions taken; each table's entry leaves once staged
        :ptype partitions: dict[str, list[Mapping[str, str]]]
        :param held: the scopes a write in progress holds
        :ptype held: frozenset[str]
        :return: nothing
        :rtype: None
        """
        held_scopes = _scope_array(held) if held else None
        for name in list(partitions):
            parts = partitions[name]
            table = self._tables[name]
            held_stage = self._staged.get(name)
            if held_stage is not None and held_stage.whole and name in self._staged_whole:
                # a whole read beside covers the partitions of the scopes it read; never those it left out for a write
                # (queued by :meth:`_stage_whole`, read once the write commits), nor one whose scope its key does not
                # name. Dropped as covered, a left-out scope's rows were missing from the copy for as long as it ran:
                # the whole stage, kept across a pass whose stamp moved, empties the table on apply without them
                # (2026-11-22 replay: IA, SC, SD, TN and TX held none of their L3 rows)
                left_out = self._states[name].whole_left_out
                column = table.scope[0] if table.scope is not None else None
                prefix = table.scope[1] if table.scope is not None else ""
                covered = [
                    p for p in parts if column is not None and column in p and f"{prefix}{p[column]}" not in left_out
                ]
                kept = [p for p in parts if p not in covered]
                log.info(
                    "copy follower dropped the partitions a staged whole read covers",
                    extra={
                        "extra_data": {
                            "table": name,
                            "dropped": sorted(f"{prefix}{p[column]}" for p in covered if column is not None),
                            "kept_to_read": len(kept),
                            "whole_why": self._staged_whole.get(name),
                            "whole_left_out": sorted(left_out),
                            "held": sorted(held),
                        }
                    },
                )
                if not kept:
                    del partitions[name]
                    continue
                # the rest are read as any partition is, into the same stage: the whole read's apply empties the
                # table and puts back its rows and theirs
                parts = kept
                partitions[name] = kept
            self._reading = name
            keys_stage = f"{STAGE_PREFIX}{name}__keys"
            rows_stage = f"{STAGE_PREFIX}{name}__rows"
            types = rail_arrow_types(table.columns)
            selected = ", ".join(quote_identifier(column) for column in types)
            scopes: set[str | None] = set()
            #: a table with no scope: the keys its partitions replace, for the checkpoint's patch (Arrow, one a read)
            replaced: list[Any] = []
            clashed = False
            #: whether this pass handed the backend a page of keys, of rows: a stage is made by its first page, so a
            #: partition that staged none must not name it (the apply failed on the missing table, every pass after)
            keys_made = rows_made = False
            #: prefixes the copy holds a row of a held scope in: they wait for the write, the rest are read now
            waiting: list[Mapping[str, str]] = []
            #: whether a prefix was read back from L3, and its rows: a slow path (SLOW_PARTITION_L3_READ)
            read_l3 = False
            l3_rows = 0
            for columns, lead, batch in _prefix_batches(table.key, parts):
                last = columns[-1]
                mine = await self._copy_rows_of_prefixes(table, columns, lead, batch)
                late, mine_keys, found, mine_replaced = await self._partition_mine(table, last, mine, held_scopes)
                if late:
                    # the prefix values a held scope's rows sit under: one a prefix of the batch, never one a row
                    late_values = frozenset(late)
                    waiting += [
                        dict(p)
                        for p in parts
                        if tuple(sorted(p)) == tuple(sorted(columns))
                        and tuple(p[c] for c in columns[:-1]) == lead
                        and p[last] in late_values
                    ]
                    batch = [value for value in batch if value not in late_values]
                    if not batch:
                        continue
                scopes.update(found)
                if mine_replaced is not None:
                    replaced.append(mine_replaced)
                if mine_keys.num_rows:
                    await asyncio.to_thread(
                        self._backend.stage_keys,
                        keys_stage,
                        name,
                        table.key,
                        mine_keys,
                        rows_stage=rows_stage,
                    )
                    keys_made = True
                read_l3 = True
                pages = keyset_arrow_pages(
                    self._l3,
                    f"SELECT {selected} FROM {quote_identifier(name)}",  # noqa: S608 - trusted identifiers
                    table.key,
                    types=types,
                    where={c: typed_text(table.kind(c), v) for c, v in zip(columns[:-1], lead, strict=True)} or None,
                    where_any={
                        last: (
                            f"{sql_cast(table.kind(last))}[]",
                            [typed_text(table.kind(last), v) for v in batch],
                        )
                    },
                    page_size=self._page_size,
                    table=name,
                )
                async for page in pages:
                    l3_rows += page.num_rows
                    if page.num_rows == 0:
                        continue
                    clashed, found, page_replaced = await self._partition_page(table, page, held_scopes)
                    if clashed:
                        break
                    scopes.update(found)
                    if page_replaced is not None:
                        replaced.append(page_replaced)
                    await asyncio.to_thread(
                        self._backend.stage_keys,
                        keys_stage,
                        name,
                        table.key,
                        page.select(list(table.key)),
                        rows_stage=rows_stage,
                    )
                    await asyncio.to_thread(self._backend.stage_rows, rows_stage, name, page, table.key)
                    keys_made = rows_made = True
                if clashed:
                    break
            if read_l3:
                # every replica's copy reads the prefixes back from L3: the delta file a table that opts in has saves it
                slow_path(
                    SLOW_PARTITION_L3_READ,
                    l3_rows,
                    "a key-prefix change of a table with no delta file: its rows read back from L3",
                )
            if clashed:
                # a row of a scope the write holds: everything this table staged waits for the write to commit
                log.info(
                    "copy follower put partitions back: a row of a held scope turned up",
                    extra={"extra_data": {"table": name, "partitions": len(parts), "held": sorted(held)}},
                )
                state = self._states[name]
                self._put(name, replace(state, partitions=(*state.partitions, *parts)))
                self._forget_tables_now([name])
                del partitions[name]
                self._reading = None
                continue
            state = self._states[name]
            self._put(name, replace(state, partitions=(*state.partitions, *waiting)))
            self._staged_scopes = with_entry(
                self._staged_scopes, name, self._staged_scopes.get(name, frozenset()) | frozenset(scopes)
            )
            # rows read from L3: a state of them staged elsewhere from finished changes is no longer that alone
            self._unmark_finished(frozenset(scopes))
            if replaced:
                self._staged_touched = with_entry(
                    self._staged_touched, name, (*self._staged_touched.get(name, ()), *replaced)
                )
            self._partitions_staged = with_entry(
                self._partitions_staged,
                name,
                (*self._partitions_staged.get(name, ()), *(frozen(p) for p in parts if p not in waiting)),
            )
            was = self._staged.get(name)
            # each stage named only once a page made it, here or by an earlier pass's change of the table: partitions
            # neither the copy nor L3 holds a row of change nothing, and stage nothing
            keys_named = keys_stage if keys_made or (was is not None and was.keys is not None) else None
            rows_named = rows_stage if rows_made or (was is not None and was.rows is not None) else None
            if was is not None or keys_named is not None or rows_named is not None:
                self._staged = with_entry(
                    self._staged,
                    name,
                    StagedChange(
                        table=name,
                        key=table.key,
                        keys=keys_named,
                        rows=rows_named,
                        whole=was is not None and was.whole,
                        whole_kind=None if was is None else was.whole_kind,
                    ),
                )
            del partitions[name]
            self._reading = None

    @staticmethod
    def _held_tuple(held_scopes: Any) -> tuple[str, ...] | None:
        """the scopes a write holds as a job takes them: plain text, sorted.

        :param held_scopes: the scopes; None for none
        :ptype held_scopes: pyarrow.Array | None
        :return: the scopes, or None
        :rtype: tuple[str, ...] | None
        """
        return None if held_scopes is None else tuple(held_scopes.to_pylist())  # one a held scope (a state)

    async def _whole_page(self, table: FollowedTable, page: Any, held_scopes: Any) -> tuple[Any, Any, Any]:
        """a page of a whole read judged (:func:`copy_key_work.whole_page_of`): the page less its rows of a scope a
        write holds (None: every row stays), the scopes staged, the held scopes' counts. In the copy's worker process;
        under :data:`INLINE_KEYS` rows here, on the loop (the rail's 999-row page: 0.11 ms, 0.35 ms with a scope held).

        Why the worker: a 200,000-row page of 15 columns took the loop 6.5 ms for its scopes and 19.7 ms with a scope
        held, 2026-11-25, macOS arm64, Python 3.14; through the worker, 0.9 ms of the serving process's CPU at 100,000
        rows (0.26 ms of it the loop's). Only its scope column crosses; the flags come back, and the page is filtered
        on a thread (:func:`_filtered`: sent whole to be filtered there, it cost 10.8 ms against 8.5 ms here).

        :param table: the table
        :ptype table: FollowedTable
        :param page: the page
        :ptype page: pyarrow.Table
        :param held_scopes: the scopes a write in progress holds; None for none
        :ptype held_scopes: pyarrow.Array | None
        :return: the page kept or None, the scopes, the held scopes' counts
        :rtype: tuple[pyarrow.Table | None, tuple[str | None, ...], tuple[tuple[str, int], ...]]
        """
        if table.scope is None or page.num_rows < INLINE_KEYS:
            stays, scopes, counts = whole_page_of(table.scope, page, held_scopes)
            return (None if stays is None else _filtered(page, stays)), scopes, counts
        (scope_ipc,) = await asyncio.to_thread(_ipcs, [page.select([table.scope[0]])])
        stays, scopes, counts = whole_page_answer(
            await self._workers.run(whole_page_job, tuple(table.scope), scope_ipc, self._held_tuple(held_scopes))
        )
        # the page's rows of a held scope left out: a copy of the rows kept, on a thread (:func:`_filtered`)
        return (None if stays is None else await asyncio.to_thread(_filtered, page, stays)), scopes, counts

    async def _partition_page(self, table: FollowedTable, page: Any, held_scopes: Any) -> tuple[bool, Any, Any]:
        """a page of a partition's L3 rows judged (:func:`copy_key_work.partition_page_of`): whether a row is of a held
        scope, the scopes staged, the keys a table of no scope replaces. Its key and scope columns cross to the copy's
        worker process; under :data:`INLINE_KEYS` rows here, on the loop (the same work as :meth:`_whole_page`'s).

        :param table: the table
        :ptype table: FollowedTable
        :param page: the page
        :ptype page: pyarrow.Table
        :param held_scopes: the scopes a write in progress holds; None for none
        :ptype held_scopes: pyarrow.Array | None
        :return: whether it clashed, the scopes, the keys replaced (None for none)
        :rtype: tuple[bool, tuple[str | None, ...], pyarrow.Table | None]
        """
        scope = None if table.scope is None else tuple(table.scope)
        if page.num_rows < INLINE_KEYS:
            return partition_page_of(table.key, table.instant_keys, table.scope, page, held_scopes)
        columns = list(table.key) + (
            [table.scope[0]] if table.scope is not None and table.scope[0] not in table.key else []
        )
        (page_ipc,) = await asyncio.to_thread(_ipcs, [page.select(columns)])
        clashed, scopes, replaced = await self._workers.run(
            partition_page_job,
            tuple(table.key),
            frozenset(table.instant_keys),
            scope,
            page_ipc,
            self._held_tuple(held_scopes),
        )
        return clashed, scopes, (from_ipc(replaced) if replaced else None)

    async def _partition_mine(
        self, table: FollowedTable, last: str, mine: Any, held_scopes: Any
    ) -> tuple[tuple[str, ...], Any, Any, Any]:
        """the copy's own rows of some partitions judged (:func:`copy_key_work.partition_mine_of`): the prefix values a
        held scope's rows sit under, the rows kept (key columns), their scopes, the keys a table of no scope replaces.
        In the copy's worker process; under :data:`INLINE_KEYS` rows here, on the loop (the same work as
        :meth:`_whole_page`'s, over a state's rows the copy holds).

        :param table: the table
        :ptype table: FollowedTable
        :param last: the prefix's last column
        :ptype last: str
        :param mine: the copy's rows under the prefixes (key and scope columns)
        :ptype mine: pyarrow.Table
        :param held_scopes: the scopes a write in progress holds; None for none
        :ptype held_scopes: pyarrow.Array | None
        :return: the late values, the rows kept, the scopes, the keys replaced (None for none)
        :rtype: tuple[tuple[str, ...], pyarrow.Table, tuple[str | None, ...], pyarrow.Table | None]
        """
        if mine.num_rows < INLINE_KEYS:
            return partition_mine_of(table.key, table.instant_keys, table.scope, last, mine, held_scopes)
        (mine_ipc,) = await asyncio.to_thread(_ipcs, [mine])
        late, kept, scopes, replaced = await self._workers.run(
            partition_mine_job,
            tuple(table.key),
            frozenset(table.instant_keys),
            None if table.scope is None else tuple(table.scope),
            last,
            mine_ipc,
            self._held_tuple(held_scopes),
        )
        return late, from_ipc(kept), scopes, (from_ipc(replaced) if replaced else None)

    @staticmethod
    def _whole_select(table: FollowedTable) -> tuple[str, dict[str, Any], str]:
        """a table's whole read beside the copy: its select of every column, the columns' arrow types, and its lead
        column's array cast (declared, so hashed on YugabyteDB: no declaration names a range-sharded lead).

        :param table: the table
        :ptype table: FollowedTable
        :return: the select, the types and the lead array cast
        :rtype: tuple[str, dict[str, Any], str]
        """
        types = rail_arrow_types(table.columns)
        selected = ", ".join(quote_identifier(column) for column in types)
        select = f"SELECT {selected} FROM {quote_identifier(table.name)}"  # noqa: S608 - trusted identifiers
        return select, types, f"{sql_cast(table.kind(table.read_order[0]))}[]"

    async def _stage_cold_start(
        self, table: FollowedTable, rows_stage: str, why: str, held: frozenset[str]
    ) -> set[str | None]:
        """read a table whole beside the copy because the copy holds nothing valid for it: a first start with no checkpoint
        (``cold_start``) or an operator's reset of the table (``reset``).

        :return: the scopes of the rows staged
        :rtype: set[str | None]
        """
        select, types, lead = self._whole_select(table)
        pages = whole_read(
            keyset_arrow_pages(
                self._l3,
                select,
                table.read_order,
                types=types,
                page_size=self._page_size,
                lead_array=lead,
                table=table.name,
            ),
            kind="cold_start",
            reason="the copy holds nothing valid for the table: a first start with no checkpoint, or an operator's reset",
            ruling="Pace 2026-11-12: the one full load is a true no-data cold start; coordinator 2026-11-12: reset, schema change, rolling upgrade",
            proof="packages/core/tests/unit/collections/test_copy_follower.py::test_stage_whole_is_reached_only_at_a_cold_start_a_reset_or_a_schema_change",
            speed="packages/core/tests/integration/test_copy_follower_whole_reads_live.py::test_stage_whole_speed_at_real_size",
        )
        return await self._stage_whole(table, rows_stage, why, held, pages)

    async def _stage_schema_change(
        self, table: FollowedTable, rows_stage: str, held: frozenset[str]
    ) -> set[str | None]:
        """read a table whole beside the copy because a migration dropped or recreated it (``schema_change``).

        :return: the scopes of the rows staged
        :rtype: set[str | None]
        """
        select, types, lead = self._whole_select(table)
        pages = whole_read(
            keyset_arrow_pages(
                self._l3,
                select,
                table.read_order,
                types=types,
                page_size=self._page_size,
                lead_array=lead,
                table=table.name,
            ),
            kind="schema_change",
            reason="a followed table was dropped or recreated by a migration: that table alone is read again",
            ruling="Pace 2026-11-12: the one full load is a true no-data cold start; coordinator 2026-11-12: reset, schema change, rolling upgrade",
            proof="packages/core/tests/unit/collections/test_copy_follower.py::test_stage_whole_is_reached_only_at_a_cold_start_a_reset_or_a_schema_change",
            speed="packages/core/tests/integration/test_copy_follower_whole_reads_live.py::test_stage_whole_speed_at_real_size",
        )
        return await self._stage_whole(table, rows_stage, "schema_change", held, pages)

    async def _stage_whole(
        self,
        table: FollowedTable,
        rows_stage: str,
        why: str,
        held: frozenset[str],
        pages: AsyncIterator[Any],
    ) -> set[str | None]:
        """stage a table's whole read (each situation's own function declares it) beside the copy, counted by why. While a write holds
        some scopes (a first start beside a long write) their rows are left out and each is read as a partition once
        the write commits.

        :param pages: the table's keyset pages, read whole
        :ptype pages: AsyncIterator[Any]
        :return: the scopes of the rows staged
        :rtype: set[str | None]
        """
        _WHOLE_READS.count(why, table=table.name)
        if why != "cold_start":
            _warms().labels(why=why).inc()
        scopes: set[str | None] = set()
        left_out: dict[str, int] = {}
        staged_rows = 0
        await asyncio.to_thread(self._backend.stage_rows, rows_stage, table.name, pa.table({}), table.key)
        held_scopes = _scope_array(held) if held else None
        async for page in pages:
            kept, found, counts = await self._whole_page(table, page, held_scopes)
            # one count a held scope (a state), never one a row
            for scope, count in counts:
                left_out[scope] = left_out.get(scope, 0) + count
            page = page if kept is None else kept
            scopes.update(found)
            staged_rows += page.num_rows
            await asyncio.to_thread(self._backend.stage_rows, rows_stage, table.name, page, table.key)
        queued: list[str] = []
        parts: list[Mapping[str, str]] = []
        if held and table.scope is not None:
            column, prefix = table.scope
            for scope in held:
                if scope.startswith(prefix):
                    parts.append(frozen({column: scope[len(prefix) :]}))
                    queued.append(scope)
                    left_out.setdefault(scope, 0)
        # the held scopes' partitions queued and what the read left out, in one replacement
        state = self._states[table.name]
        self._put(
            table.name,
            replace(state, partitions=(*state.partitions, *parts), whole_left_out=frozen(left_out)),
        )
        log.info(
            "copy follower staged a whole read",
            extra={
                "extra_data": {
                    "table": table.name,
                    "why": why,
                    "rows_staged": staged_rows,
                    "scopes_staged": len(scopes),
                    "held": sorted(held),
                    "left_out_rows": dict(sorted(left_out.items())),
                    "queued_partitions": sorted(queued),
                }
            },
        )
        return scopes or ({None} if table.scope is None else set())

    # --- running ---------------------------------------------------------------------------------

    # --- drift, against the full (decision 32) ------------------------------------------------------

    async def check_drift(self) -> dict[tuple[str, str | None], str]:
        """check each state of each opted-in table against the current full: a state the copy holds at exactly its
        part's version is read from the copy (a local read, never L3), fingerprinted in a worker process
        (:func:`~threetears.core.collections.volume_fulls.rows_fingerprint`) and compared with the fingerprint the
        part's manifest entry carries. Sets ``copy_follower_drift_parts{table,state}`` (1 drifted, 0 equal), counts
        each part's outcome (``copy_follower_drift_checks_total``) and logs a drift at WARNING. :meth:`run` calls it
        every ``drift_check_seconds``.

        :return: each part's outcome, by (table, state)
        :rtype: dict[tuple[str, str | None], str]
        """
        if self._fulls is None or self._backfill or self._range_waits:
            # a start's back fill still loading older runs: no state of a per-run table is its part's whole yet
            return {}
        manifest = await acurrent_full_manifest(self._fulls.root)
        if manifest is None:
            return {}
        outcomes: dict[tuple[str, str | None], str] = {}
        for name in sorted(self._fulls.tables):
            entry = manifest.tables.get(name)
            if entry is None:
                continue
            kinds = fingerprint_kinds(self._reads[name].types)
            for part in entry.parts:
                began = time.monotonic()
                outcome = await self._check_part(self._tables[name], part, kinds, manifest.name)
                _DRIFT_CHECKS.labels(table=name, outcome=outcome).inc()
                FINGERPRINT_CHECK_SECONDS.labels(outcome=outcome).observe(time.monotonic() - began)
                outcomes[(name, part.scope)] = outcome
        return outcomes

    def _drift_current(self, name: str) -> bool:
        """whether a table holds no change it has heard and not applied: nothing pending, staged, queued, waiting or
        behind, so each state is exactly at the version :meth:`_hold_state_versions` says.

        :param name: the table
        :ptype name: str
        :return: whether it is current
        :rtype: bool
        """
        return self._states[name].current and name not in self._staged and name not in self._status.behind

    async def _check_part(
        self, table: FollowedTable, part: FullPart, kinds: tuple[tuple[str, str], ...], manifest: str
    ) -> str:
        """one part's drift check (:meth:`check_drift`).

        :param table: the table
        :ptype table: FollowedTable
        :param part: the current full's part
        :ptype part: FullPart
        :param kinds: the copy's columns' fingerprint kinds, by the types the rail answers them as
        :ptype kinds: tuple[tuple[str, str], ...]
        :param manifest: the full's name, for the log line
        :ptype manifest: str
        :return: the outcome (``copy_follower_drift_checks_total``)
        :rtype: str
        """
        if part.fingerprint is None or not fingerprint_comparable(part.fingerprint):
            # none, or one an older writer made another way: never read as drift
            return "no_fingerprint"
        if not part.fingerprint.startswith(f"{FINGERPRINT_FORMAT}:{fingerprint_columns(kinds)}-"):
            return "other_columns"
        keys = await asyncio.to_thread(self._part_keys, table, part)
        # under the pass lock, as the owner: no apply moves the state between its version's check and the snapshot read
        async with self._lock:
            await self._drained()
            if not self._drift_current(table.name):
                return "not_current"
            held = self._state_versions.get(table.name, {}).get(part.scope)
            if held == _VERSION_UNKNOWN:
                return "version_unknown"
            if held != part.version:
                return "skipped"
            checked = (table.name, part.scope)
            if self._drift_equal.get(checked) == (part.version, part.fingerprint):
                # Why (2026-12-03): every check read every state of the copy and hashed it, on each replica
                # every period, though a state no change wrote since it was found equal to the same part cannot differ
                return "unchanged"
            self._drift_equal = with_entry(self._drift_equal, checked, (part.version, None))
            # the state pinned as the lock holds it (no apply moves it), and read and fingerprinted after, the lock let
            # go: a job over the pinned state (a query worker over a shared copy, its rows never crossing)
            pinned = await self._copy.current()
        try:
            job, args, tables = self._state_read(table, part, keys)
            mine = await pinned.fingerprint(job, args, kinds, tables=tables)
        finally:
            await pinned.close()
        state = part.scope if part.scope is not None else ""
        if mine == part.fingerprint:
            if self._drift_equal.get(checked) == (part.version, None):
                # nothing wrote the state while it was read: not read again until something does
                self._drift_equal = with_entry(self._drift_equal, checked, (part.version, part.fingerprint))
            _DRIFT_PARTS.labels(table=table.name, state=state).set(0)
            return "equal"
        self._drift_equal = without_entry(self._drift_equal, checked)
        _DRIFT_PARTS.labels(table=table.name, state=state).set(1)
        log.warning(
            "a copy's rows of a state differ from the full's at the same version",
            extra={
                "extra_data": {
                    "table": table.name,
                    "state": part.scope,
                    "version": part.version,
                    "manifest": manifest,
                    "full": part.fingerprint,
                    "copy": mine,
                }
            },
        )
        return "drift"

    def _part_keys(self, table: FollowedTable, part: FullPart) -> Any:
        """the keys a part holds, each key column's values as text, for a part the copy cannot read by its state (a
        table with no scope, or one whose scope column sits in the key but does not lead it); None for one it can (its
        scope column leads the key, or is not in the key: read by the column). Read off the volume (an immutable file),
        never L3. Blocking: run it on a thread.

        :param table: the table
        :ptype table: FollowedTable
        :param part: the part
        :ptype part: FullPart
        :return: one row a key, its key columns as text; None when the state is read by its key prefix
        :rtype: pyarrow.Table | None
        """
        if part.scope is not None and table.scope is not None and table.scope_in_key in (0, None):
            return None
        assert self._fulls is not None  # noqa: S101 -- a drift check runs only for a follower started from the volume
        return key_text_table(
            read_full_part(self._fulls.root, part).select(list(table.key)), table.key, table.instant_keys
        )

    def _state_read(
        self, table: FollowedTable, part: FullPart, keys: Any
    ) -> tuple[Callable[[Any, Sequence[Any]], Any], tuple[Any, ...], Mapping[str, Any] | None]:
        """the job that reads the copy's rows of one state, for the drift check to fingerprint: a read of the copy,
        never L3. A state whose scope column leads the key is read by that prefix, and one of a table keyed without its
        state (AP results, its state in a row column) by that column (``volume_fulls.state_rows``): either way every
        row the copy holds of the state, so a row the copy holds and the part does not is seen. Any other (a table with
        no scope, or one whose scope column sits deeper in the key) is read by the keys its part holds.

        :param table: the table
        :ptype table: FollowedTable
        :param part: the part
        :ptype part: FullPart
        :param keys: :meth:`_part_keys`
        :ptype keys: pyarrow.Table | None
        :return: the job, its arguments, the tables it is handed
        :rtype: tuple[Callable, tuple[Any, ...], Mapping[str, pyarrow.Table] | None]
        """
        columns = tuple(column.name for column in table.columns)
        if keys is None:
            assert part.scope is not None and table.scope is not None  # noqa: S101 -- _part_keys said so
            value = part.scope[len(table.scope[1]) :]
            if table.scope_in_key != 0:
                return state_rows, (table, value, columns), None
            keys = pa.table({table.key[0]: pa.array([value], pa.string())})
            return keyed_job(table, table.key[:1], columns, keys)
        return keyed_job(table, table.key, columns, keys)

    def _drift_checks(self) -> PeriodicTask | None:
        """the periodic drift check :meth:`run` keeps, started; None when the copy starts from no full or the check
        is off. Its first check falls at a random point within one period, so the pods of a deployment, started
        together, do not all read and hash at once.

        :return: the task
        :rtype: PeriodicTask | None
        """
        if self._fulls is None or self._drift_seconds <= 0:
            return None
        task = PeriodicTask(
            self.check_drift,
            interval=self._drift_seconds,
            name="copy drift check",
            logger=log,
            first_delay=secrets.SystemRandom().uniform(0, self._drift_seconds),
            failure_message="a copy's drift check failed; the next period checks again",
        )
        task.start()
        return task

    async def run(self) -> None:
        """apply each change as it is heard, until cancelled: a pass whenever the registry hears a key, catches up, or
        :meth:`poke` is called (the writer's stamp moved). Never on a timer while passes succeed; after a failed pass,
        the next is tried after a wait doubling from the first of ``retry_waits`` to the longest (a poke does not
        shorten it), FAILING in the status after :data:`FAILING_AFTER` in a row, until one succeeds. Beside it, the drift
        check every ``drift_check_seconds`` (:meth:`check_drift`), ended with it.

        :return: nothing
        :rtype: None
        """
        drift = self._drift_checks()
        try:
            await self._passes()
        finally:
            if drift is not None:
                await drift.stop()
            await self._stop_beating()

    async def _stop_beating(self) -> None:
        """end this copy's beat and delete it (a clean stop: the copy needs no file any more); nothing without one.

        :return: nothing
        :rtype: None
        """
        task, self._beating = self._beating, None
        if task is None or self._beats is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await self._beats.stop()

    async def _passes(self) -> None:
        """:meth:`run`'s passes, until cancelled.

        :return: nothing
        :rtype: None
        """
        while True:
            if self._status.failures:
                # a failed pass is tried again after a wait (doubling to the longest), poked or not: the keys it left
                # pending are never left waiting for a change that may not come, and what is heard meanwhile joins
                # that pass. Why (2026-12-03): a poke ended the wait, and every key heard pokes, so under a
                # steady flow of changes a failing pass (L3 down, a file error) was tried again at once, pass after
                # pass, with no backoff at all
                first, longest = self._retry_waits
                await asyncio.sleep(min(longest, first * 2 ** (self._status.failures - 1)))
            else:
                await self._poked.wait()
            try:
                await self.catch_up()
                if self._beats is not None:
                    self._beat_wake.set()  # the marks may have moved: the beat task says so, off the pass
            except asyncio.CancelledError, KeyboardInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001 - one failed pass leaves the copy as it was; the next tries again
                contain(
                    exc, log=log, what="a copy follower's pass failed; the copy is as it was and the keys stay pending"
                )

    def poke(self) -> None:
        """ask for a pass: the writer's stamp moved.

        :return: nothing
        :rtype: None
        """
        self._poked.set()

    def on_change(self, listener: Callable[[Any], None]) -> Callable[[], None]:
        """call ``listener`` with the stamp after every change applied.

        :param listener: called with the stamp, on the loop; must not raise
        :ptype listener: Callable[[Any], None]
        :return: a call that removes it
        :rtype: Callable[[], None]
        """
        self._listeners = (*self._listeners, listener)

        def remove() -> None:
            held = self._listeners
            if listener in held:
                at = held.index(listener)
                self._listeners = (*held[:at], *held[at + 1 :])

        return remove

    def stop(self) -> None:
        """stop hearing the registry.

        :return: nothing
        :rtype: None
        """
        for remove in self._removers:
            remove()
        self._removers = ()
        if self._checkpointing is not None:
            self._checkpointing.cancel()
        if self._beating is not None:
            # a stop outside :meth:`run` leaves the beat to the recovery, which removes it once stale
            self._beating.cancel()
            self._beating = None
        for task in self._reloads.values():
            task.cancel()
        self._reloads = frozen()
        for task in self._file_tasks.values():
            task.cancel()
        self._file_tasks = frozen()
        for task in self._landed_nothing_asks.values():
            task.cancel()
        self._landed_nothing_asks = frozen()
        if self._range_task is not None:
            self._range_task.cancel()
            self._range_task = None
        # a stopped copy holds no state for the writer's cut: its gauge reads 0, never the count at the stop
        self._set_range_waits(frozen())
        # a stopped copy's holders are not reported (its state may outlive the stop until the follower is let go)
        unregister_holders(self)
        self._status.phase = FollowerPhase.STOPPED

    # --- reading ---------------------------------------------------------------------------------

    @property
    def stamp(self) -> Any:
        """the stamp the copy holds every table at; None until the first change is applied.

        :return: the stamp
        :rtype: Any
        """
        return self._status.stamp

    @asynccontextmanager
    async def current(self) -> AsyncIterator[tuple[PinnedCopy, Any, Mapping[str, str | None]]]:
        """the state of the copy applied now, pinned for the block (``copy_reads.PinnedCopy``: a version leased with
        its mark, no cursor and no DuckDB here), with the stamp and each table's epoch mark of the change it holds:
        what a checkpoint of it records, and what a product's read of one state of its copy pins.

        The marks are a :class:`~threetears.core.collections.generation.HeldMarks`: read as a mapping, each table's
        mark at the data the change holds (the token of its newest record), the same on every copy holding the same
        rows; its ``resume``, the walk's marks the change was stamped with, is what a checkpoint records (owner's
        ruling 2026-12-15); its ``withheld``, the tables whose mark reads None because it is withheld (a full's floor
        loaded with no data mark, until the catch-up reads the table's newest), never a table with no mark at all: a
        consumer waits on those rather than taking them for tables the change holds nothing of (cobalt dev 2026-12-16).
        Its ``derived_whole`` says whether the pinned state's derived tables are filled: False for a state published
        before the whole settle after a start not wholly from a checkpoint (its derived tables empty).

        WHY ``derived_whole`` (owner-approved, cobalt dev 2026-12-16): after a cold start the follower published the
        full as c-21 and reached ``current`` (04:32:23.288Z), its listeners told, and published the filled derived
        tables as c-22 only ~0.7 s later (:meth:`_settled_whole`). A reports move told at ``current`` pinned c-21 and
        ran 219 s on it, writing cuts with the derived ``lsf_held_runs`` and ``lsf_projections_newest`` empty: first
        views of 2,532 rows against 2,975 on earlier rolls, 443 derived rows missing, stuck. Read before each pin, as
        ``WriterCopy.of``'s ``settle_due`` is: a settle that publishes between the read and the pin only makes the
        state look less filled than it is, never more.

        A state pinned while a change was being applied may hold the change before it, which a checkpoint counts as
        held: pinned again, up to :data:`_PIN_TRIES` times; one still behind says no stamp (a checkpoint of it writes
        nothing). Nothing awaits between the last pin's check and the block: a checkpoint takes what it counts at its
        start, with no change applied between.

        :return: ``(state, stamp, marks)``; the stamp None and the marks empty before the first change
        :rtype: AsyncIterator[tuple[PinnedCopy, Any, Mapping[str, str | None]]]
        """
        filled = not self._derived_due
        state = await self._copy.current()
        try:
            for _ in range(_PIN_TRIES - 1):
                if self._holds_applied(state.mark):
                    break
                await state.close()
                filled = not self._derived_due
                state = await self._copy.current()
            mark = state.mark
            if mark is None or not self._holds_applied(mark):
                yield state, None, {}
            else:
                stamp, marks, labelled = self._stamps.get(mark, (None, {}, {}))
                # each mark at the data the change holds, the walk's beside it for a checkpoint (HeldMarks' why), and
                # where the label holds (``scope_standing``: what a writer judges each scope by)
                yield (
                    state,
                    stamp,
                    HeldMarks(marks, self._registry.generation_marks, derived_whole=filled, labelled=labelled),
                )
        finally:
            await state.close()

    def _holds_applied(self, mark: int | None) -> bool:
        """whether a state of this mark holds every change applied.

        :param mark: the state's mark; None before any
        :ptype mark: int | None
        :return: whether it does
        :rtype: bool
        """
        return self._applied_mark is None or (mark is not None and mark >= self._applied_mark)

    def take_rows_since_mark(self) -> int:
        """the rows applied since the last call, and start counting again: what a checkpoint's trigger weighs.

        :return: the rows
        :rtype: int
        """
        rows, self._rows_since_mark = self._rows_since_mark, 0
        return rows

    # --- what it holds, for the process's memory report -------------------------------------------------------------

    def _heard_size(self) -> HolderSize:
        """the keys heard and not applied (:attr:`_TableState.heard`), less those parked behind a write (their own
        holder): bytes kept alive, keys, and the table holding most. Read on the reporter's thread, of the states
        replaced whole; one lookup a batch, never a walk per key.

        :return: its size
        :rtype: HolderSize
        """
        states = self._states
        found = self._measures.heard.measure_by(
            (name, tuple(batch for batch in state.heard if batch is not state.write_parked))
            for name, state in states.items()
            if state.heard
        )
        keys = sum(
            state.heard_count - (state.write_parked.num_rows if state.write_parked is not None else 0)
            for state in states.values()
        )
        return HolderSize(nbytes=sum(found.values()), count=keys, top=_top_part(found))

    def _write_parked_size(self) -> HolderSize:
        """the keys parked behind a write in progress (:attr:`_TableState.write_parked`, one joined batch a table).

        :return: its size
        :rtype: HolderSize
        """
        states = self._states
        found = self._measures.write_parked.measure_by(
            (name, (state.write_parked,)) for name, state in states.items() if state.write_parked is not None
        )
        keys = sum(state.write_parked.num_rows for state in states.values() if state.write_parked is not None)
        return HolderSize(nbytes=sum(found.values()), count=keys, top=_top_part(found))

    def _put_back_size(self) -> HolderSize:
        """the batches a pass put back from a worker's answer (:attr:`_TableState.put_back`): a part of ``heard``, or
        of the parked batch, measured alone; each keeps the whole answer alive.

        :return: its size
        :rtype: HolderSize
        """
        states = self._states
        found = self._measures.put_back.measure_by(
            (name, state.put_back) for name, state in states.items() if state.put_back
        )
        keys = sum(batch.num_rows for state in states.values() for batch in state.put_back)
        return HolderSize(nbytes=sum(found.values()), count=keys, top=_top_part(found))

    def _light_parked_size(self) -> HolderSize:
        """the batch a pass put back of the states a load's waits hold (:attr:`_TableState.parked`): a part of
        ``heard``, measured alone.

        :return: its size
        :rtype: HolderSize
        """
        states = self._states
        found = self._measures.light_parked.measure_by(
            (name, (state.parked,)) for name, state in states.items() if state.parked is not None
        )
        keys = sum(state.parked.num_rows for state in states.values() if state.parked is not None)
        return HolderSize(nbytes=sum(found.values()), count=keys, top=_top_part(found))

    def _after_files_size(self) -> HolderSize:
        """keys heard with no epoch while changes are held by file name (:attr:`_TableState.after_files`).

        :return: its size
        :rtype: HolderSize
        """
        states = self._states
        found = self._measures.after_files.measure_by(
            (name, tuple(batch for _, batch in state.after_files))
            for name, state in states.items()
            if state.after_files
        )
        keys = sum(batch.num_rows for state in states.values() for _, batch in state.after_files)
        return HolderSize(nbytes=sum(found.values()), count=keys, top=_top_part(found))

    def _heard_scopes_size(self) -> HolderSize:
        """the states found of batches heard (:attr:`_TableState.heard_scopes`), an Arrow column a batch.

        :return: its size; its count the batches
        :rtype: HolderSize
        """
        states = self._states
        found = self._measures.heard_scopes.measure_by(
            (name, tuple(scopes for _, scopes in state.heard_scopes))
            for name, state in states.items()
            if state.heard_scopes
        )
        pairs = sum(len(state.heard_scopes) for state in states.values())
        return HolderSize(nbytes=sum(found.values()), count=pairs, top=_top_part(found))

    def _judged_size(self) -> HolderSize:
        """the keys a wait past the held cap forgot, kept to judge the full against (:attr:`FullWait.judge`).

        :return: its size
        :rtype: HolderSize
        """
        states = self._states
        judged = tuple(
            (name, state.full_after.judge)
            for name, state in states.items()
            if state.full_after is not None and state.full_after.judge
        )
        found = self._measures.judged.measure_by(judged)
        keys = sum(batch.num_rows for _, batches in judged for batch in batches)
        return HolderSize(nbytes=sum(found.values()), count=keys, top=_top_part(found))

    def _files_heard_size(self) -> HolderSize:
        """the changes held by file name (:attr:`_TableState.files_heard`, every change heard of a table on delta files
        since decision 58's 2026-12-07 amendment): one small Python entry an epoch (its text, its states, its key
        count), never one a key. Its bytes are the entries' own, summed an entry at a time (``sys.getsizeof``, the
        state names counted once each per entry); the count is the entries; the top is the table holding most bytes.

        :return: its size
        :rtype: HolderSize
        """
        found = {
            name: sum(_file_entry_bytes(epoch, entry) for epoch, entry in state.files_heard.items())
            for name, state in self._states.items()
            if state.files_heard
        }
        count = sum(len(state.files_heard) for state in self._states.values())
        return HolderSize(nbytes=sum(found.values()), count=count, top=_top_part(found))

    def _entries_size(self) -> HolderSize:
        """the per-table entries of one a file, a wait, a partition or a prefix cleared: the files confirmed
        (:attr:`_TableState.files_confirmed`), the files waited for, the partitions queued and the prefixes cleared;
        small Python entries, counted.

        :return: its size
        :rtype: HolderSize
        """
        counts = {
            name: len(state.files_confirmed) + len(state.file_waits) + len(state.partitions) + len(state.cleared)
            for name, state in self._states.items()
        }
        return HolderSize(nbytes=None, count=sum(counts.values()), top=_top_part(counts))

    def _staged_size(self) -> HolderSize:
        """a pass's keyed stage kept beside the copy until its apply: the keys staged at their epochs, with their
        scopes, and the keys each partition stage replaces.

        :return: its size; its count the keys staged
        :rtype: HolderSize
        """
        heard, scope_rows, touched = self._staged_heard, self._staged_scope_rows, self._staged_touched
        found = self._measures.staged.measure_by(
            (name, (*heard.get(name, ()), *scope_rows.get(name, ()), *touched.get(name, ())))
            for name in {*heard, *scope_rows, *touched}
        )
        keys = sum(batch.num_rows for batches in heard.values() for batch in batches)
        return HolderSize(nbytes=sum(found.values()), count=keys, top=_top_part(found))

    def _left_out_size(self) -> HolderSize:
        """the keys a stage left out of the change in hand (:meth:`_still`, :meth:`_leave_out`), and those kept staged
        for the next change (:attr:`_keeping`).

        :return: its size; its count the keys kept staged
        :rtype: HolderSize
        """
        leaving, returning, keeping = self._leaving, self._returning, self._keeping
        found = self._measures.left_out.measure_by(
            (
                name,
                (
                    leaving.get(name),
                    returning.get(name),
                    *((keeping[name].pairs, keeping[name].scopes) if name in keeping else ()),
                ),
            )
            for name in {*leaving, *returning, *keeping}
        )
        keys = sum(kept.pairs.num_rows for kept in keeping.values())
        return HolderSize(nbytes=sum(found.values()), count=keys, top=_top_part(found))

    def _backfill_size(self) -> HolderSize:
        """a start's back fill still to load (:attr:`_backfill`) and the runs held for the writer's cut
        (:attr:`_range_waits`): Arrow plans.

        :return: its size; its count the plans' rows
        :rtype: HolderSize
        """
        backfill, ranges = self._backfill, self._range_waits
        found = self._measures.backfill.measure_by(
            (
                *((name, (plan,)) for name, plan in backfill.items()),
                *((name, (runs,)) for (name, _), runs in ranges.items()),
            )
        )
        rows = sum(plan.num_rows for plan in backfill.values()) + sum(runs.num_rows for runs in ranges.values())
        return HolderSize(nbytes=sum(found.values()), count=rows, top=_top_part(found))

    def _inbox_size(self) -> HolderSize:
        """the messages heard and not yet drained (:attr:`_inbox`): counted by its chunks (about log2 of them), never
        walked; their keys' bytes are measured once drained, as ``heard``.

        :return: its size
        :rtype: HolderSize
        """
        return HolderSize(nbytes=None, count=sum(len(chunk) for chunk in self._inbox))

    def _pending_line(self) -> dict[str, dict[str, Any]]:
        """each table's keys heard and not applied, for a pass's line: the keys, the bytes kept alive behind them (each
        root buffer once), those parked behind a write, and the changes still held by file name (entries and the keys
        they name). On the loop, by its own measure: one lookup a batch seen
        before, the roots of a batch heard since (one step a buffer, never one a key).

        :return: by table, those holding any (function-local, read-only after)
        :rtype: dict[str, dict[str, Any]]
        """
        states = self._states
        held = {name: state for name, state in states.items() if state.heard or state.files_heard}
        found = self._pass_measure.measure_by((name, state.heard) for name, state in held.items() if state.heard)
        line: dict[str, dict[str, Any]] = {}
        for name in sorted(held):
            state = held[name]
            entry: dict[str, Any] = {"keys": state.heard_count, "mib": round(found.get(name, 0) / (1 << 20), 1)}
            if state.write_parked is not None:
                entry["parked_keys"] = state.write_parked.num_rows
            if state.files_heard:
                # the changes still to read from their files (decision 58's 2026-12-07 amendment): entries, not keys
                entry["files"] = len(state.files_heard)
                entry["file_keys"] = state.files_heard_keys
                # the write versions they hold (order B3): the oldest and newest known, and how many hold none (heard
                # with no file named and not yet read, an older writer's). One look an entry, never a key
                known = [held.version for held in state.files_heard.values() if held.version is not None]
                if known:
                    entry["file_versions"] = [min(known), max(known)]
                if len(known) < len(state.files_heard):
                    entry["files_no_version"] = len(state.files_heard) - len(known)
            line[name] = entry
        return line

    def status(self) -> FollowerStatus:
        """what the follower is doing, with each table's pending keys counted now.

        :return: the status
        :rtype: FollowerStatus
        """
        # a read of the owner's counts: a table waiting for its full holds what it heard for the full, not pending.
        # One read of the states: each table's count and wait come from the same record
        states = self._states
        # the changes held by file name count too, by the keys they name (decision 58's 2026-12-07 amendment)
        self._status.pending = {
            name: state.heard_count + state.files_heard_keys
            for name, state in states.items()
            if (state.heard_count or state.files_heard) and state.full_after is None
        }
        # the changes a table holds by file name, counted (decision 58): the pile a wait for a full holds, by files
        self._status.held_files = frozen(
            (name, len(state.files_heard)) for name, state in states.items() if state.files_heard
        )
        self._status.held_file_keys = frozen(
            (name, state.files_heard_keys) for name, state in states.items() if state.files_heard
        )
        self._status.held_keys = frozen(
            (name, state.heard_count)
            for name, state in states.items()
            if state.heard_count and state.full_after is not None
        )
        return self._status

    def _say(self, phase: FollowerPhase, detail: str) -> None:
        if (self._status.phase, self._status.detail) != (phase, detail):
            log.info("copy follower", extra={"extra_data": {"phase": phase.value, "detail": detail}})
        self._status.phase = phase
        self._status.detail = detail
