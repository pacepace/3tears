"""The copy's apply in a worker process: a change to a copied table rewrites the parts it lands in, and a new shared
Arrow version names every other part's file as the version before it held it.

**Why** (``design-copy-worker-backend.md``). 3tears' in-process copy (``cache.duckdb.DuckDBBackend``) applies each
change on the serving process's threads: CPU beside the event loop. Here the apply runs in one worker process of a
:class:`~threetears.core.shared_arrow.SharedArrowPool` (named ``copy-apply``): the change's pages cross to it
through the store's hand-off (``SharedArrowStore.hand``, Arrow IPC in shared memory, never pickled), it maps the
version it applies to read-only, and it writes each part it rewrites into a result slot in pieces
(``reserve_pieces``). The serving process does IO alone: it hands the pages over and publishes the result on the
version it was applied to (``SharedArrowStore.publish`` with ``base=``), each rewritten part's file linked from the
result, never copied, and every other part's file kept as the base's own. A change costs its parts, not its table's.

**The parts** follow :mod:`~threetears.core.collections.copy_parts`: a table split by its declared scope is a part per
scope value at every size; a per-run table at the tier floor or over (``PartRule.run_column``) a part per scope value and run, in tiers
(:func:`~threetears.core.collections.copy_parts.tier_part`), merged by :meth:`SharedCopyBackend.merge` as a publish of
its own (never between a change and the pages that show it, its merge job); every other table one part
(:data:`~threetears.core.collections.copy_parts.WHOLE_PART`). A table whose held parts are not the shape its rule
names (a version a copy of other rules published) is rewritten whole in its rule's shape by the next change to it. A split table keyed without its scope column is
found through its locator (:class:`~threetears.core.collections.copy_parts.Locator`), published in the version beside
it as ``__located__<table>`` (:data:`_LOCATED_PREFIX`), a part a scope value like the table (each holding the locator
values of its scope), so the worker reads it with the parts, the serving process holds no copy of it, and a change
rewrites the locator parts of the scopes it lands in alone.

**Fewer files a version, when asked** (decision 2b). A copy given ``pack_below`` (none by default: a change to a
packed scope rewrites its whole pack, every other scope of it with it) packs a split table's scope values under it into
packs (``copy_parts.pack_name``) filled to ``copy_parts.PACK_TARGET_BYTES``, named in the version beside it as
``__packed__<table>`` (:data:`_PACKED_PREFIX`: each packed scope value's part name and its pack). A row of a packed
scope lands in its pack, whatever its run; every other row as above. A whole change cuts the table afresh, packed; a
change rewrites the packs and parts it lands in alone, a pack grown past ``PACK_TARGET_BYTES + pack_below``
re-cut as it is rewritten; and the small parts a change leaves (a new small scope, a pack emptied) are packed by
:meth:`SharedCopyBackend.merge`, a publish of its own, like a tier merge. A version holding more files than its bound
(:data:`_MAX_VERSION_FILES`) makes a merge due, which then packs every scope under ``PACK_TARGET_BYTES``.

A whole change of a per-run table (a cold start, a reload) lands in the parts the shared planner cuts each state's
runs into (``run_pieces.whole_cut``, :func:`_whole_tiers`), never a part a run. A change finds its keys by its state's
run index, the union of its parts' footer run lists (:func:`_indexed`), never by a part's run range: a key held lands
in its part, every other row of the state in the change's arrival part (:func:`_arrival_parts`), or past
``copy_parts.TIER_LIMIT`` in its newest part, renamed to cover them; the merge on the copy's clock brings a scope back
under the bound (:func:`_bound_job`). A per-run part with no run list is refused (:func:`_refused_listless`); a
writer's piece is adopted with its list (:func:`_store_part_file`). A part's name is its scope value's
(``copy_parts.part_name``): escaped, or hashed, for a value the store would refuse as a name.

**A change** is pages in the order they were staged (:class:`ChangePage`): a rows page upserts its rows, a keys page
deletes its keys, and a key's last page wins (a key named in a keys page after its rows page is gone, a rows page after
it is back; a page naming a key twice keeps its last row): the semantics of the staging tables this was moved from
(reports' ``follower_parts.Stages``), settled in Arrow (:func:`~threetears.core.arrow_keys.last_rows`). A leave page
(:data:`LEAVE`) names keys the change leaves as the copy holds them: every earlier page's naming of them is void, a
later page's stands (a follower's ``unstage_keys``, ``copy_stages``). A page may join several pages of a change
(``ChangePage.places``: each run of its rows and its place among them): the worker slices it back into its places
before settling, so a change staged as thousands of small pages crosses as a few. A table named in ``whole`` is
replaced by the change's rows: every part it held is dropped or rewritten.

**A part's rows** are its held rows but those whose keys the change names, plus the rows the change writes to it, in
key order, so a row keeps its place and a column the change leaves alone keeps its column token (``shared_arrow.
stamped``); a change replacing held rows one for one writes each in its row's place, the part never sorted. All of it
in Arrow's kernels and NumPy over the row numbers, never a Python object a row or a key: Python objects here are one a
table, a part or a page.

**An instant in a key.** A table's key columns named in ``instants`` hold an instant as text in one spelling
(``arrow_keys.stored_instants``, in Arrow), of the rows and the keys alike: a key a change record names
(``2026-11-03T23:59:00.000000+00:00``) finds the row the rail wrote (``2026-11-03T23:59:00Z``).

**A key held as text in one spelling.** A table's key columns named in ``canonical`` (a ``NUMERIC`` or a UUID the
copy holds as the rail's text) are kept in their type's one spelling (``arrow_keys.canonical_texts``: ``1.50`` is
``1.5``, a UUID lower-cased), of the rows and the keys alike, once as each change is applied: a lookup
(``copy_queries.CopyQueries.lookup``) then spells only the keys it is asked, never the held column.

**One change at a time, in order.** :class:`SharedCopyBackend` applies the change it is given; its callers give
changes through :class:`~threetears.core.collections.copy_lane.ApplyLane`, which orders them, bounds them, schedules
the merges and replaces a dead worker.

**Product behaviour stays behind a seam** (reports' settle and retention, R-1 of ``design-copy-worker-backend.md``).
:class:`ApplyHooks` (``derive``) runs in the worker after the change is applied. It sees what the change did and the
version with it applied (:class:`AppliedTables`: the rows upserted, the keys deleted and the rows they named as held,
the scopes touched, and :meth:`AppliedTables.table`, a read of any table in place, never a DuckDB connection in the
serving process), and returns (:class:`DerivedPages`) changes to tables of its own (a product's derived tables)
applied into the same result, so they land in the change's publish, and rows to let go (:class:`LetGoRows`, by key or by any of a
table's columns: a whole run, inside a pack too), published as a version of their own right after the change's in the
same apply turn. :class:`WholeHooks` adds ``derive_whole``: after a start that read L3 whole,
:meth:`SharedCopyBackend.defer_hooks_until_whole` applies changes with no ``derive`` until
:meth:`SharedCopyBackend.settle_whole` derives every scope at once, its let-go in the same publish.
:class:`LeaveOutHooks` adds ``leave_out``: before a change is written, the change's own rows its ``derive`` would let
go in that same change, never written (a backfill's older runs).
:class:`MergePolicy` picks a per-run table's tier merge (:class:`ByCount` by default; reports merges its LSF runs by
their retention's ages), seeing each run's time and model from the table :class:`RunTimes` names. :class:`ColumnHooks`
(``compute``) runs in the worker before a change is written: it computes columns of a table's rows the copy holds and
L3 does not (reports' snapshots' ``most_recent_ind``, the newest upload of each row), over the change's rows and the
version's held rows (:meth:`AppliedTables.table`, mapped), and gives back the change's rows with them computed and any
held row whose value moved, written with the change. :class:`PartitionedColumns` adds ``partition``: the columns
naming the rows one value is computed over (row-local when not declared); :func:`computed_reach` says whether that is
safe per run piece. All are module-level objects, pickled to the worker by name.

**A per-run table's tiers follow its size.** Given ``declared`` (``copy_parts.PartDeclaration``), the copy sizes its
tables from the version's manifest after each change's publish: a per-run table crossing
``copy_parts.TIER_FLOOR_BYTES`` is cut by state and run in tiers from the next change to it, once; under it, a part a
state (Pace, 2026-11-29). Every scoped table is cut by its scope at every size, from its first row.

**Moved from reports** (``aibots_reports.pod.follower_parts`` and ``shared_backend``): the part rewrite (``_part_rows``,
``_in_place``, ``_in_key_order``), tiers and their merge by count, ``held_parts``, ``file_name``, the change's publish
on its base with its mark (:data:`MARK_TABLE`), the let-go drop (``drop_let_go``, now :class:`LetGoRows`), the whole
settle (``settle_whole``, ``defer_settles_until_whole``) and the run times a merge sees (``_run_times``). Not moved:
reports' settle and retention policy themselves (its hooks) and its DuckDB staging.

**The copy's health** (moved from reports' ``enr_shared_copy_*`` metrics with the apply, R-1). Every failed apply,
reload publish and whole settle is counted by why (``shared_copy_apply_failures_total{why}``: ``died``, the apply
worker died under it, ``BrokenProcessPool``, and :class:`~threetears.core.collections.copy_lane.ApplyLane` gives the
change once more to a fresh one; ``failed``, anything else), the copy serving its last good version meanwhile. After
each, failed or not, the store's room is set (``shared_copy_store_room_bytes``: its bound less what it holds), from the
store's own tallies (``SharedArrowStore.status``), never a directory walk, so the event loop sets it at no cost.

**What the copy lets go** (moved from reports' ``CountedCopyBackend``). Every row the hooks let go, of an apply, a
reload publish or a whole settle, is counted by table (``shared_copy_let_go_rows_total{table}``), and
:attr:`SharedCopyBackend.let_go` holds the same counts since the copy started, for a product's status: each
``Applied.let_go`` added up on the event loop as it publishes, no row read.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from collections.abc import Collection, Coroutine, Iterator, Mapping, Sequence
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final, Protocol, runtime_checkable

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as ipc

from threetears.core.arrow_keys import (
    CANONICAL_CASTS,
    canonical_texts,
    key_codes,
    last_rows,
    rows_named,
    instant_seconds,
    stored_instants,
)
from threetears.core.collections.copy_pieces import (
    PARTS,
    APPLY_PIECE_BYTES,
    APPLY_PIECE_MINIMUM_BYTES,
    paged_bytes,
    apply_piece_bytes,
    reload_piece_bytes,
)
from threetears.core.collections.copy_parts import (
    PACK_TARGET_BYTES,
    TIER_LIMIT,
    TIER_MERGE_AT,
    TIER_TARGET,
    WHOLE_PART,
    Locator,
    PartDeclaration,
    PartRule,
    is_pack,
    newest_runs,
    pack_name,
    part_name,
    parts_of_keys,
    run_list,
    run_list_of,
    tier_of,
    tier_part,
    tier_scope,
    united_run_lists,
    with_run_list,
)
from threetears.core.collections.delta_files import (
    CHECKED_FILE_TYPE,
    ORDERED_METADATA,
    CheckedFile,
    DeltaFileUnreadableError,
    checked_volume_body,
    checked_volume_file,
    in_key_order,
    part_rows_of,
    unverified_volume_body,
)
from threetears.core.collections.run_pieces import ARRIVAL, HELD_COLUMNS, arrival_cut, route, whole_cut
from threetears.core.declared import whole_read
from threetears.core.frozen_state import EMPTY, frozen
from threetears.core.shared_arrow import (
    JobContext,
    JobResult,
    MappedSegment,
    Parts,
    PiecedSlot,
    SegmentSlot,
    SharedArrowPool,
    SharedArrowStore,
    VersionFile,
    WriteStep,
    merged_rows,
    stamped,
    version_files,
)
from threetears.observe import contain, get_logger
from threetears.observe.metrics import counter, gauge

__all__ = [
    "INDEX_PREFIXES",
    "KEYS",
    "LEAVE",
    "MARK_TABLE",
    "PARTS",
    "ROWS",
    "RUNS_SCHEMA",
    "Applied",
    "AppliedTables",
    "ApplyPlan",
    "ApplyHooks",
    "ByCount",
    "ChangePage",
    "ColumnHooks",
    "ComputedReach",
    "ComputedRows",
    "DerivedPages",
    "LeaveOutHooks",
    "LetGoRows",
    "LetGone",
    "MergePolicy",
    "Merged",
    "PartitionedColumns",
    "ReloadScope",
    "ReloadStale",
    "Reloaded",
    "RunTimes",
    "SharedCopyBackend",
    "StagedReload",
    "WholeHooks",
    "apply_job",
    "computed_reach",
    "file_name",
    "held_parts",
    "part_files_page",
    "part_runs_job",
]

log = get_logger(__name__)

#: the copy's applies, reload publishes and whole settles that failed, by why: ``died`` (the apply worker died under it,
#: ``BrokenProcessPool``: the apply lane gives the change once more to a fresh one) or ``failed`` (anything else). The
#: copy serves its last good version meanwhile. A product's dashboard reads it (reports' copy health row)
_APPLY_FAILURES = counter(
    "shared_copy_apply_failures_total",
    description="shared copy changes (applies, reload publishes, whole settles) that failed, by why (died: the apply "
    "worker died; failed: anything else); the copy serves its last good version",
    label_names=("why",),
)

#: the store's room: its bound less what it holds, from the store's own tallies (``SharedArrowStore.status``, never a
#: directory walk), set after every apply, reload publish and whole settle, failed or not
_STORE_ROOM = gauge(
    "shared_copy_store_room_bytes",
    description="bytes the shared copy's store has left: its bound less what it holds, set after each change",
)

#: the rows the copy's hooks let go (:class:`DerivedPages`'s ``let_go``), by table, of every apply, reload publish and
#: whole settle that published them (``Applied.let_go``). A product's dashboard reads it (reports' retention row)
_LET_GO_ROWS = counter(
    "shared_copy_let_go_rows_total",
    description="rows the shared copy's hooks let go (retention), by table, of each apply, reload publish and whole "
    "settle that published them",
    label_names=("table",),
)

#: a page of rows to upsert (:class:`ChangePage`)
ROWS: Final = "rows"
#: a page of keys to delete (:class:`ChangePage`)
KEYS: Final = "keys"
#: a page of keys the change leaves as the copy holds them: what an earlier page of the change said of each is void
#: (:class:`ChangePage`). Why: a follower takes keys back out of a change it staged when their scope moved while it
#: read (``copy_follower.CopyFollower._leave_out``); settled here, in the apply worker, so the serving process never
#: filters the staged pages
LEAVE: Final = "leave"

#: between a table and its part in a version's file name, and the files' suffix: ``{table}@{part}.arrow``
#: (``shared_arrow.version_files``' contract)
_PART_SEPARATOR: Final = "@"
_TABLE_SUFFIX: Final = ".arrow"

#: a split table's locator is published beside it as this prefix and its name, a part a scope value (its part name,
#: ``copy_parts.part_name``) holding that scope's locator values. WHY a part a scope: held as one part, every change
#: rewrote the whole table's locator (550 rows of reports' extract for a 442-row state's change, 2026-11-28), against
#: Pace's rule that a change rewrites its own scopes' rows alone. A version written with the locator as one part
#: (:data:`WHOLE_PART`) is cut a part a scope by the next change to its table
_LOCATED_PREFIX: Final = "__located__"

#: a split table's packs index is published beside it as this prefix and its name, one part (:data:`WHOLE_PART`): each
#: packed scope value's part name and its pack (``copy_parts.pack_name``)
_PACKED_PREFIX: Final = "__packed__"

#: the prefixes of the tables a version holds beside the copy's own (a locator, a packs index): no query sees them
INDEX_PREFIXES: Final = (_LOCATED_PREFIX, _PACKED_PREFIX)

#: the highest level a tier merge names: a tier's name holds its level, and the store takes a part name of 128
#: characters at most (``copy_parts.tier_part``: a scope's name of 96 and 30 more for levels under 100)
_TOP_LEVEL: Final = 99

#: the most files a version of the copy holds before a merge is due to pack its small parts (every table's parts, its
#: schema file, its locator and packs index, the mark). A version over it is said at WARNING; for a copy that packs
#: (``pack_below``) it makes a merge due (:meth:`SharedCopyBackend.merge`) that packs every scope value under
#: ``copy_parts.PACK_TARGET_BYTES``, not only those under ``pack_below``, until it is under again or nothing is
#: left to pack.
#:
#: **Unpacked, the default** (Pace, 2026-11-29: a change rewrites only its own scopes' rows), a version holds a file
#: a scope value of every scoped table (and a scope's tiers, for a per-run table), so its bound is the layout's, not
#: this number: reports' change-cost night (49 states) held 49 files a state-scoped table and ~1,200 a per-run LSF
#: table, ~8-9.5k a version (measured 2026-11-28), over this bound, against the 2,240 files whose let-go stalled the
#: loop 35-37 ms below. That trade is open, said at WARNING as the copy crosses the bound.
#:
#: **Why 512** (decision 2b; ``research-shared-arrow-free.md``). Letting a version go frees every array of its files,
#: and glibc consolidated the small frees in one ``free()`` holding the GIL: 35-37 ms for the replay's 2,240 files
#: (~200 arrays each), 12.9 ms for 500, 2.6 ms for 100, growing with the arrays, never the bytes. Packed, reports'
#: small scopes no longer add a file each, so a version is its tables' schema files and big parts: a quarter of the
#: replay's count at most, and a fifth of its stall. The let-go lateness test on the Linux pool is the proof at size
#: (``test_shared_arrow_let_go_loop``).
_MAX_VERSION_FILES: Final = 512

#: the one-row table each change's mark is published as (``mark``, int64): a reader of a version reads the mark of
#: the rows it maps, never a newer one. Moved from reports (``follower_parts.MARK_TABLE``)
MARK_TABLE: Final = "__staged_mark__"

#: how many neighbouring parts of one level :class:`ByCount` merges into one of the next. Moved from reports
#: (``follower_parts.FAN_OUT``): a scope of N runs holds about ``FAN_OUT * log10(N)`` parts and each row is rewritten
#: once a level, ``copy_parts.TIER_LIMIT`` at most whatever the policy
_FAN_OUT: Final = 10

#: an apply worker holding more private memory than this after a change is replaced before the next, so what a
#: change's scratch copies allocated goes back to the system. Judged by private (anonymous) memory
#: (``shared_arrow.private_bytes``), never resident memory, which counts the store's pages it maps: judged so, reports'
#: apply worker was retired 227 times on cobalt prod (2026-11-01). Moved from reports
#: (``shared_backend.APPLY_WORKER_PRIVATE_BYTES``)
_APPLY_PRIVATE_BYTES: Final = 2 << 30

#: the name the apply worker gives itself (``/proc/<pid>/comm``, 15 bytes at most): what an operator's fault aims at
_APPLY_PROCESS_NAME: Final = "copy-apply"

#: a published change's version: ``c-<n>``
_VERSION: Final = re.compile(r"^c-(?P<n>\d+)$")

#: a part's row's place among the rows of a change: its rows page's row, or none for a keys page's key
_ROW: Final = "__row"

#: whether a key's event is a leave page's (:data:`LEAVE`): a key whose last event is one is left as held
_LEFT: Final = "__left"

#: a scope value no key's locator names (a key the copy never held): its part is none
_NO_SCOPE: Final = "\x00none"


@dataclass(frozen=True, slots=True)
class ChangePage:
    """one page of a change, in the order staged.

    :ivar kind: :data:`ROWS` (upsert its rows), :data:`KEYS` (delete its keys), :data:`LEAVE` (leave its keys as
        held: the change's earlier pages of them are void) or :data:`PARTS` (a full's part files, :data:`_PART_FILES`:
        their rows upserted, read by the apply worker itself, :func:`part_files_page`)
    :ivar table: the table
    :ivar rows: its rows (every column of the table) or its keys (the key's columns, as text or typed)
    :ivar places: for a page joining several of its change's pages, each run of its rows, in row order: its place and
        its rows. Neighbouring pages with places are one run of the change, applied in place order (a place given
        once, rising across changes: ``copy_stages``); empty for a page applied where it stands

    **Why places.** Each page crosses to the apply worker as a file of its own, and a follower stages a big change a
    page of keys and a page of rows at a time, the two kinds alternating: a commit of 25,000 keys in pages of 50 was
    some 1,900 files, past the process's open files. Joined by kind with their places, they cross as a few, and the
    worker slices them back (zero-copy) into the order they were staged in.
    """

    kind: str
    table: str
    rows: pa.Table
    places: tuple[tuple[int, int], ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in (ROWS, KEYS, LEAVE, PARTS):
            raise ValueError(f"a change's page is {ROWS!r}, {KEYS!r}, {LEAVE!r} or {PARTS!r}, not {self.kind!r}")
        if self.kind == PARTS and not self.rows.schema.equals(_PART_FILES):
            raise ValueError(f"a page of part files holds {_PART_FILES.names}, not {self.rows.schema.names}")
        if self.places and sum(rows for _place, rows in self.places) != self.rows.num_rows:
            raise ValueError(
                f"a page's places name {sum(r for _p, r in self.places)} rows; it holds {self.rows.num_rows}"
            )


#: a page of part files' rows (:data:`PARTS`): each file's path (absolute, on the delta-files volume every pod mounts),
#: the rows its manifest says it holds, its bytes on the volume, and the row ranges of it the change takes (each
#: range's first row and its rows, ascending; null for the whole file): a start from the volume takes a per-run table's
#: part a few runs at a time (``copy_follower.START_SEGMENT_ROWS``), each run's rows one range of the part; and the
#: file as the start's plan verified it (``delta_files.CheckedFile``; null when none did): the worker skips its hash
#: while the file on disk is still that one, and verifies it in full otherwise; and the copy's part the file is written
#: as (``volume_fulls.STORE_LAYOUT``; null for a file of no such layout): the worker takes its bytes as that part when
#: its rule holds the table so (:func:`_store_part_file`); and, for a writer's per-run piece, its side file (null for
#: none), whose footer carries the piece's run list (:func:`_side_run_list`)
_PART_FILES: Final = pa.schema(
    [
        ("file", pa.string()),
        ("rows", pa.int64()),
        ("bytes", pa.int64()),
        ("starts", pa.list_(pa.int64())),
        ("lengths", pa.list_(pa.int64())),
        ("checked", CHECKED_FILE_TYPE),
        ("part", pa.string()),
        ("side", pa.string()),
    ]
)

#: a part file's ranges a change takes (:data:`_PART_FILES`): each range's first row and its rows, ascending; None for
#: the whole file
_Ranges = tuple[np.ndarray, np.ndarray] | None


def part_files_page(
    table: str,
    file: str,
    rows: int,
    nbytes: int,
    *,
    starts: Any = None,
    lengths: Any = None,
    checked: CheckedFile | None = None,
    part: str | None = None,
    side: str | None = None,
) -> ChangePage:
    """a page naming one of a full's part files (``volume_fulls``): the apply worker maps the file and loads its rows
    as they are, a part at a time (:func:`_loaded_as_is`), so the serving process never reads them.

    **Why** (0.96.2, cobalt prod 2026-12-01): the serving process read every zstd part of a table into its own memory
    and held them until the table's apply (2.6-3 GB of lsf_projections; measured 1.4 GiB at 9,000,000 rows of its
    shape, ``test_volume_full_load``), then handed them to the worker through the store, a second copy.

    :param table: the table
    :ptype table: str
    :param file: the part's file, absolute
    :ptype file: str
    :param rows: the rows its manifest says it holds
    :ptype rows: int
    :param nbytes: its bytes on the volume
    :ptype nbytes: int
    :param starts: the first row of each range of it the change takes, ascending; None takes the whole file
    :ptype starts: pyarrow.Array | None
    :param lengths: each range's rows (with ``starts``)
    :ptype lengths: pyarrow.Array | None
    :param checked: the file as the start's plan verified it: the worker skips its hash while it is still that file
        (``delta_files.checked_volume_body``); None verifies it
    :ptype checked: CheckedFile | None
    :param part: the copy's part the file is written as (``volume_fulls.STORE_LAYOUT``); None for none
    :ptype part: str | None
    :param side: with ``part``, a writer's piece's side file, absolute, whose footer carries the piece's run list (order
        C11); None for none
    :ptype side: str | None
    :return: the page
    :rtype: ChangePage
    :raises ValueError: when ``starts`` and ``lengths`` are not given together, of one length
    """
    if (starts is None) != (lengths is None) or (starts is not None and len(starts) != len(lengths)):
        raise ValueError("a part file's ranges name a first row and a length each, both or neither")
    ranges = (
        (pa.nulls(1, pa.list_(pa.int64())), pa.nulls(1, pa.list_(pa.int64())))
        if starts is None
        else (
            pa.ListArray.from_arrays(pa.array([0, len(starts)], pa.int32()), pa.array(starts, pa.int64())),
            pa.ListArray.from_arrays(pa.array([0, len(lengths)], pa.int32()), pa.array(lengths, pa.int64())),
        )
    )
    identity = pa.array([None if checked is None else checked.as_row()], CHECKED_FILE_TYPE)
    named = pa.Table.from_arrays(
        [
            pa.array([file], pa.string()),
            pa.array([rows], pa.int64()),
            pa.array([nbytes], pa.int64()),
            *ranges,
            identity,
            pa.array([part], pa.string()),
            pa.array([side], pa.string()),
        ],
        schema=_PART_FILES,
    )
    return ChangePage(PARTS, table, named)


@dataclass(frozen=True, slots=True)
class AppliedTables:
    """what a change did, as :class:`ApplyHooks` sees it in the worker, and the version with the change applied, read
    in place (:meth:`table`): a pinned handle of the worker's own, never a DuckDB connection in the serving process.

    :ivar root: the store's directory
    :ivar version: the version the change applied to; None for the first
    :ivar rows: each changed table's rows the change upserted (a key once, its last row); rows
        :class:`LeaveOutHooks` left out are among them, in no part of the version
    :ivar deleted: each changed table's keys the change deleted
    :ivar parts: each changed table's parts as the change leaves them, by name (held parts mapped, rewritten parts as
        written, mapped back from the result); a part the change dropped is absent
    :ivar reloaded: the tables a reload's publish replaced (:meth:`SharedCopyBackend.publish_reload`), whole or by
        scope: their parts are here, their reloaded rows are not in ``rows`` (only the changes applied over them)
    :ivar deleted_rows: each changed table's rows the change deleted and wrote not again, as the version held them
        (every column): a table replaced whole names none (it is read whole, :meth:`table`)
    :ivar whole: the tables the change replaced whole (a whole change's, a whole reload's): read them from
        :meth:`table`, their ``rows`` are only the change's
    :ivar touched: the part names of the scope values the change wrote, deleted or reloaded, of every split table
        (``copy_parts.part_name``: a plain value is its own name); None for every scope (a whole settle,
        :meth:`SharedCopyBackend.settle_whole`)
    :ivar files: the version's files with the reloads in place, before the change's own writes (read by :meth:`table`)
    :ivar rules: each table's rule
    :ivar schemas: each table's columns
    """

    root: str
    version: str | None
    rows: Mapping[str, pa.Table]
    deleted: Mapping[str, pa.Table]
    parts: Mapping[str, Mapping[str, pa.Table]]
    reloaded: frozenset[str] = frozenset()
    deleted_rows: Mapping[str, pa.Table] = EMPTY
    whole: frozenset[str] = frozenset()
    touched: frozenset[str] | None = frozenset()
    files: Mapping[str, Any] = EMPTY
    rules: Mapping[str, PartRule] = EMPTY
    schemas: Mapping[str, pa.Schema] = EMPTY

    def table(self, table: str, scopes: Collection[str] | None = None, runs: pa.Array | None = None) -> pa.Table:
        """a table's rows as the version holds them with the change applied: its parts as the change leaves them,
        mapped (never read into this process's memory but for the parts the change wrote).

        With ``runs`` (a per-run table's), only those runs' rows, read from only the parts whose run lists name one of
        them (``design-copy-writes-only-what-changed.md`` 2.7, order C7): each asked state's per-run parts are found by
        their footer lists (:func:`_parts_naming_runs`), never by the run range a name carries, and no other part is
        mapped. A pack, and a split table's one part, are mapped and filtered as for ``scopes``.

        WHY: a product's retention (reports' settle) lets go of a few runs of a state, yet read the whole touched state
        to find their rows: every part of it mapped, each run's rows then filtered out of all of them.

        :param table: the table
        :ptype table: str
        :param scopes: the scope values' part names whose rows are read (:attr:`touched`, say) of a split table; a
            table held as one part by its rule is read whole. None for every row
        :ptype scopes: Collection[str] | None
        :param runs: the runs whose rows are read, of a table with a run column (``PartRule.run_column``); None for
            every run
        :ptype runs: pa.Array | None
        :return: the rows, in the table's schema
        :rtype: pa.Table
        :raises KeyError: for a table the copy does not hold
        :raises ValueError: for ``runs`` of a table with no run column, or a per-run part of an asked state that
            carries no run list (:func:`_refused_listless`)
        """
        schema = self.schemas[table]
        rule = self.rules[table]
        if table in self.parts:
            held: Mapping[str, Any] = self.parts[table]
        else:
            held = _parts_of(self.files, table)
        wanted = None if scopes is None or not rule.split else frozenset(scopes)
        asked: pa.Array | None = None
        listed: frozenset[str] | None = None
        if runs is not None:
            if rule.run_column is None:
                raise ValueError(f"{table} holds no run column, so its rows are not read by run")
            asked = pc.unique(pc.cast(runs, pa.int64()).drop_null())
            if rule.split:
                # each asked state (every held state for no scopes) paired with each asked run: one pair a state and run
                states = sorted(
                    wanted if wanted is not None else {s for part in held if (s := tier_scope(part)) is not None}
                )
                listed = _parts_naming_runs(
                    rule,
                    held,
                    pa.array(np.repeat(np.array(states, dtype=object), len(asked)), pa.string()),
                    pa.array(np.tile(asked.to_numpy(), len(states)), pa.int64()),
                )
        chunks: list[pa.Table] = []
        for part, source in sorted(held.items()):
            # a pack holds many scopes, and so does a split table's one part (it crossed the floor and is re-cut by its
            # next change): only the asked scopes' rows of either
            many = is_pack(part) or part == WHOLE_PART
            if wanted is not None and not many and _scope_part(part) not in wanted:
                continue
            if listed is not None and not many and tier_scope(part) is not None and part not in listed:
                continue
            rows = source if isinstance(source, pa.Table) else _map(source, schema)
            if wanted is not None and many:
                rows = rows.filter(pc.is_in(parts_of_keys(rule, rows), value_set=pa.array(sorted(wanted), pa.string())))
            if asked is not None:
                rows = rows.filter(pc.is_in(pc.cast(rows[str(rule.run_column)], pa.int64()), value_set=asked))
            chunks.append(rows.select(schema.names).cast(schema))
        return pa.concat_tables(chunks) if chunks else schema.empty_table()


@dataclass(frozen=True, slots=True)
class LetGoRows:
    """rows a product's hook lets go of a table (a retention letting runs go): every held row equal to one of
    :attr:`rows` on each of its columns (a null equal to a null) is deleted.

    The columns are any of the table's: its whole key (rows let go by key), its scope column and run column (a run's
    rows, a whole tier), or more (a run's rows of one group). A split table's parts are found by the scope column (and
    the run column, a per-run table's) when the rows hold them, through its locator when they hold that, else every
    part is matched. A part is rewritten without the matched rows, other rows of it kept (a pack's other scopes, a
    tier's other runs); a part every row of which is let go is dropped.

    :ivar table: the table
    :ivar rows: the columns rows are matched on, a row a match
    """

    table: str
    rows: pa.Table


@dataclass(frozen=True, slots=True)
class DerivedPages:
    """what :class:`ApplyHooks` derives from a change.

    :ivar pages: pages to tables the change did not carry (a product's derived tables), applied into the change's own
        result, so they land in its publish; a page to a table the change carried is dropped (its rows stand)
    :ivar whole: the derived tables the pages replace whole (every row of them not in the pages goes)
    :ivar let_go: rows let go (:class:`LetGoRows`) of any table, the change's own among them, published as a version
        of their own right after the change's (a change's pages never wait on its let-go), under the same apply turn:
        no change or merge lands between. A whole settle's are in its one publish (:meth:`SharedCopyBackend.
        settle_whole`)
    """

    pages: Sequence[ChangePage] = ()
    whole: frozenset[str] = frozenset()
    let_go: Sequence[LetGoRows] = ()


class ApplyHooks(Protocol):
    """a product's behaviour on each change, run in the apply worker (a module-level object, pickled by name).

    ``derive`` returns pages of further changes to tables the change did not carry (a product's derived tables),
    applied into the same result, so they land in the change's own publish, and rows to let go after it
    (:class:`DerivedPages`); a plain sequence of pages is a :class:`DerivedPages` of those pages alone. A page to a
    table the change carried is dropped: the change's rows of it stand.
    """

    def derive(self, applied: AppliedTables) -> Sequence[ChangePage] | DerivedPages:
        """the derived tables' pages, and what is let go.

        :param applied: what the change did, and the version with it applied (:meth:`AppliedTables.table`)
        :ptype applied: AppliedTables
        :return: pages to apply after it, or :class:`DerivedPages`
        :rtype: Sequence[ChangePage] | DerivedPages
        """
        ...


@runtime_checkable
class WholeHooks(ApplyHooks, Protocol):
    """hooks that also derive from the whole copy at once (:meth:`SharedCopyBackend.settle_whole`): the first settle
    after a start that read L3 whole, every change before it applied with no ``derive``
    (:meth:`SharedCopyBackend.defer_hooks_until_whole`)."""

    def derive_whole(self, applied: AppliedTables) -> DerivedPages:
        """the derived tables from every scope of the copy.

        :param applied: the current version read whole (:meth:`AppliedTables.table`; ``touched`` None, no rows)
        :ptype applied: AppliedTables
        :return: the derived tables' pages, those replaced whole, and what is let go (in the same publish)
        :rtype: DerivedPages
        """
        ...


@runtime_checkable
class LeaveOutHooks(ApplyHooks, Protocol):
    """hooks that also name, before a change is written, the change's own rows its ``derive`` would let go in that
    same change (a retention letting go an older run a backfill brings): those rows are never written.

    WHY (reports, a whole LSF load newest first, 2026-12-06): a backfill's older feed rows were written by the change
    and let go by retention in the very next step, published as a version of its own. 8.54M rows written then let go
    (1.58 GiB of their own bytes), the let-go version itself ~3 GiB and 105 s; on the 13 changes that derived nothing,
    2,017 MiB written for 286 MiB of rows, every one let go in the same change; in the live load the let-go step's time
    grew ~30x from the first third to the last. L3 keeps every run all the same: only the copy leaves them out.

    Run in the apply worker on each change ``derive`` runs on (never a reload's publish), after its rows are settled and
    their columns computed (:class:`ColumnHooks`), before anything is written. ``change`` is as
    :meth:`ColumnHooks.compute` sees it, every table at once: ``rows`` the change's upserted rows (computed), ``deleted``
    its deleted keys, ``touched`` the scopes they write or name, ``whole`` the tables it replaces whole, and
    ``table(name, scopes=)`` the version as it is before the change (``parts`` and ``deleted_rows`` are empty).

    The rows named are left out of the write, their keys still named by the change: a held row of such a key goes, as
    it would when the change's row replaced it and was let go. So the copy holds after the change exactly what the
    write and its let-go would leave. ``derive`` still sees every row the change brought in ``AppliedTables.rows``; the
    version it reads (:meth:`AppliedTables.table`) holds none of the rows left out.
    """

    def leave_out(self, change: AppliedTables) -> Sequence[LetGoRows]:
        """the change's own rows never to write, by each table's whole key.

        :param change: the change settled, and the version before it (:meth:`AppliedTables.table`)
        :ptype change: AppliedTables
        :return: each table's rows left out, matched on the table's key columns; none for none
        :rtype: Sequence[LetGoRows]
        """
        ...


@dataclass(frozen=True, slots=True)
class ComputedRows:
    """what :class:`ColumnHooks` computes of one table's change.

    :ivar rows: the change's upserted rows (``AppliedTables.rows[table]``) one for one, in their order, with the
        columns computed: every column of the table
    :ivar held: rows the version holds whose computed value the change moves (another row of the same group came, or
        went), with the value computed again: written with the change, as rows it upserts. None for none. A held row
        naming a key the change writes or deletes is refused (the change's own row stands)
    """

    rows: pa.Table
    held: pa.Table | None = None


class ColumnHooks(Protocol):
    """a product's columns computed over a change's rows before the change is written, in the apply worker (a
    module-level object, pickled by name): columns the copy holds and L3 does not, so a row read from L3 lacks them
    (reports' snapshots' ``most_recent_ind``: each row's upload ranked newest first among its group's, over the rows
    the change brings and those the copy holds).

    Run on every change to a table it names (:attr:`computed`): a change's, a reload's as it stages and as it publishes,
    a derived table's, a whole settle's. A rows page may lack the computed columns (they are null until computed).
    """

    @property
    def computed(self) -> Mapping[str, Collection[str]]:
        """each table whose columns are computed, and those columns (never a key column)."""
        ...

    def compute(self, table: str, change: AppliedTables) -> ComputedRows:
        """the columns of one table's change computed.

        ``change`` is the change settled, before it is written: ``rows[table]`` its upserted rows (a key once, its
        last row), ``deleted[table]`` its deleted keys, ``deleted_rows[table]`` the rows those keys name as the version
        holds them (absent for none), ``touched`` the part names of the scope values it writes or deletes (a split
        table's), ``whole`` the table when the change replaces it whole (its held rows go: compute over ``rows``
        alone). ``table(name, scopes=)`` reads the version as it is before the change (``parts`` is empty), mapped:
        the held rows of the groups the change touches, read by its touched scopes.

        :param table: the table
        :ptype table: str
        :param change: the change, and the version before it (:meth:`AppliedTables.table`)
        :ptype change: AppliedTables
        :return: the change's rows computed, and the held rows whose value moved
        :rtype: ComputedRows
        """
        ...


@runtime_checkable
class PartitionedColumns(ColumnHooks, Protocol):
    """column hooks that also declare, per table, over what rows its computed columns are computed: a partition named
    by columns (reports' AP snapshots: each row's upload ranked among its partition's). Hooks without ``partition``
    are row-local: each row's value from that row alone (:func:`computed_reach`).

    WHY: the writer's fold is to compute a table's columns per run piece, each piece's rows on their own (the stable
    piece cut, reports' build plan "a full is the previous full plus what was added", section A). A value computed
    over a partition that spans pieces would see part of its rows and come out wrong. A partition that holds the run
    column never spans pieces (a run's rows are in one piece), so it is safe; one without it is refused when the fold
    is configured (:func:`computed_reach`).
    """

    def partition(self, table: str) -> Sequence[str]:
        """the columns whose values name the rows one computed value is computed over; empty for row-local.

        :param table: a table the hooks compute columns of (:attr:`ColumnHooks.computed`)
        :ptype table: str
        :return: the partition's columns, empty for row-local
        :rtype: Sequence[str]
        """
        ...


@dataclass(frozen=True, slots=True)
class ComputedReach:
    """over what rows one table's computed columns are computed (:func:`computed_reach`).

    :ivar partition: the partition's columns, as declared (:meth:`PartitionedColumns.partition`); empty for row-local
    :ivar per_piece: whether a piece cut by run holds every row of each partition: row-local, or a partition that
        holds the run column. False means computing per piece would be wrong: the fold refuses it
    """

    partition: tuple[str, ...]
    per_piece: bool


def computed_reach(hooks: ColumnHooks, table: str, run_column: str | None) -> ComputedReach:
    """over what rows ``hooks`` compute ``table``'s columns, and whether that is safe per run piece; read once when
    the fold is configured, never per change.

    Row-local when the hooks declare no partition (no :meth:`PartitionedColumns.partition`, or an empty one), or
    compute none of the table's columns.

    :param hooks: the product's column hooks
    :ptype hooks: ColumnHooks
    :param table: the table
    :ptype table: str
    :param run_column: the table's run column, by which its pieces are cut; None for a table not cut by run, where
        only row-local is per piece
    :ptype run_column: str | None
    :return: the partition and whether it is per piece
    :rtype: ComputedReach
    """
    if table not in hooks.computed or not isinstance(hooks, PartitionedColumns):
        return ComputedReach(partition=(), per_piece=True)
    partition = tuple(hooks.partition(table))
    per_piece = not partition or (run_column is not None and run_column in partition)
    return ComputedReach(partition=partition, per_piece=per_piece)


#: a merge policy's view of a scope's held runs (:class:`RunTimes`): each run once, by run, with its newest time
#: (seconds since the epoch) and the model it was made by (null for none)
RUNS_SCHEMA: Final = pa.schema(
    [
        pa.field("run", pa.int64(), nullable=False),
        pa.field("at", pa.float64(), nullable=False),
        pa.field("model", pa.string()),
    ]
)


@dataclass(frozen=True, slots=True)
class RunTimes:
    """where a copy's runs' times and models are held, so a :class:`MergePolicy` sees them: a table of the copy (a
    product's held runs), a row a (scope value, run) and its time, maybe more than one (the newest wins).

    :ivar table: the table
    :ivar scope_column: its column of the scope value (as the per-run tables' scope column holds it)
    :ivar run_column: its column of the run (an integer)
    :ivar time_column: its column of the run's time: a timestamp, or an instant as text in any ISO spelling
        (``arrow_keys.stored_instants``; one with no offset is read as UTC)
    :ivar model_column: its column of the run's model; None for none
    """

    table: str
    scope_column: str
    run_column: str
    time_column: str
    model_column: str | None = None


class MergePolicy(Protocol):
    """which of a scope's per-run parts merge next (a module-level object, pickled by name)."""

    def due(
        self, rule: PartRule, parts: Sequence[tuple[int, int, int, str]], runs: pa.Table | None
    ) -> tuple[int, Sequence[str]] | None:
        """the level merged from and its parts, neighbours of one level in name order; None when none is due.

        :param rule: the table's rule
        :ptype rule: PartRule
        :param parts: one scope's parts: each one's first run, last run, level and name, by first run
        :ptype parts: Sequence[tuple[int, int, int, str]]
        :param runs: the scope's held runs (:data:`RUNS_SCHEMA`: each run's newest time and its model, by run), as the
            version's :class:`RunTimes` table holds them; empty when it holds none of the scope's; None when the copy
            names no such table
        :ptype runs: pa.Table | None
        :return: the level and the group, or None
        :rtype: tuple[int, Sequence[str]] | None
        """
        ...


@dataclass(frozen=True, slots=True)
class ByCount:
    """merge the first ``fan_out`` neighbouring parts of one level into one of the next; the scope's newest run is
    always a part of its own (a change to the newest run rewrites that run alone). Moved from reports
    (``follower_parts._counted_due``).

    :ivar fan_out: the parts a merge takes
    """

    fan_out: int = _FAN_OUT

    def due(
        self, rule: PartRule, parts: Sequence[tuple[int, int, int, str]], runs: pa.Table | None = None
    ) -> tuple[int, Sequence[str]] | None:
        """the first ``fan_out`` neighbours of one level, the newest run aside.

        :param rule: the table's rule (not read)
        :ptype rule: PartRule
        :param parts: one scope's parts, by first run
        :ptype parts: Sequence[tuple[int, int, int, str]]
        :param runs: the scope's held runs (not read: merged by count)
        :ptype runs: pa.Table | None
        :return: the level and the group, or None
        :rtype: tuple[int, Sequence[str]] | None
        """
        group: list[str] = []
        level = -1
        for _first, _last, part_level, part in parts[:-1]:
            if part_level != level:
                group, level = [], part_level
            group.append(part)
            if len(group) == self.fan_out:
                return level, tuple(group)
        return None


@dataclass(frozen=True, slots=True)
class Applied:
    """what one change published.

    :ivar version: the version published
    :ivar parts: each table's parts written (True) or dropped (False); every other part is the base's own file
    :ivar rows: the rows upserted
    :ivar written_bytes: the bytes of the parts written
    :ivar worker: the process the apply ran in
    :ivar files: the files the version holds
    :ivar merge_due: whether a merge is due after it: small parts to pack, or more files than the bound
    :ivar let_go: what the hooks let go of it, published right after it (:class:`DerivedPages`'s ``let_go``); None for
        nothing let go, or a let-go that failed (said at ERROR: the copy keeps those rows until a later settle lets
        them go again)
    """

    version: str
    parts: Mapping[str, Mapping[str, bool]]
    rows: int
    written_bytes: int
    worker: int
    files: int = 0
    merge_due: bool = False
    let_go: LetGone | None = None
    #: the tables whose rule the copy's declaration changed after this publish (a per-run table crossing
    #: ``copy_parts.TIER_FLOOR_BYTES``): the next change to each cuts it in its new shape
    rules_changed: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class LetGone:
    """what a change's hooks let go (:class:`DerivedPages`'s ``let_go``), published as a version of its own.

    :ivar version: the version published; None when nothing held matched
    :ivar parts: each table's parts written (True) or dropped (False)
    :ivar rows: each table's rows the copy lost
    """

    version: str | None
    parts: Mapping[str, Mapping[str, bool]]
    rows: Mapping[str, int]


@dataclass(frozen=True, slots=True)
class Merged:
    """one tier merge published.

    :ivar version: the version published
    :ivar table: the table
    :ivar into: the merged part (a tier merge's), or the first part written (a packing's)
    :ivar parts: the parts merged into it, dropped
    :ivar written: every part written: ``into`` alone for a tier merge, the packs and parts a packing wrote
    """

    version: str
    table: str
    into: str
    parts: tuple[str, ...]
    written: tuple[str, ...] = ()


class ReloadStale(LookupError):
    """a per-scope reload staged under a table's rule that is not its rule now (the table crossed the size floor).
    No longer raised: such a reload is re-cut under the rule now; kept for callers that name it."""


@dataclass(frozen=True, slots=True)
class ReloadScope:
    """the scope values a per-scope reload replaces of its table: their rows, and nothing else of it.

    :ivar column: the table's declared scope column (its rule's ``scope_column`` when the table is split)
    :ivar values: the values, as text
    """

    column: str
    values: frozenset[str]


@dataclass(frozen=True, slots=True)
class Reloaded:
    """one table a reload staged (:meth:`SharedCopyBackend.stage_reload`), as its publish is told it: the files the
    reload worker wrote, never their rows.

    :ivar table: the table
    :ivar parts: each part staged and its file in the store (a claimed result's, held until the publish)
    :ivar located: its locator's file (:data:`_LOCATED_PREFIX`); None for none
    :ivar scope: the scope values it replaces; None for the whole table
    :ivar rule: the rule it was cut by
    :ivar packed: its packs index's file (:data:`_PACKED_PREFIX`), a whole reload's; None for none
    """

    table: str
    parts: tuple[tuple[str, str], ...]
    located: str | None
    scope: ReloadScope | None
    rule: PartRule
    packed: str | None = None


@dataclass(frozen=True, slots=True)
class ApplyPlan:
    """what :func:`apply_job` is told beside the pages it is handed: names and schemas, never rows.

    :ivar root: the store's directory
    :ivar schemas: each table and its columns (pairs: a mapping proxy does not pickle)
    :ivar rules: each table and its parts
    :ivar pages: each handed page's kind and table, in order: page ``n`` is handed as ``p<n>``
    :ivar whole: the tables the change replaces whole
    :ivar hooks: the product's hooks; None for none
    :ivar merges: the tier merges a per-run table's whole change lands in (:class:`MergePolicy`)
    :ivar instants: each table and its key columns holding an instant as text, kept in one spelling
        (``arrow_keys.stored_instants``)
    :ivar reloads: the tables a reload staged, put in place of the version's before the pages apply over them
        (:meth:`SharedCopyBackend.publish_reload`); none for a change
    :ivar pack_below: a split table's scope value under this many bytes is packed (the copy's ``pack_below``,
        :class:`SharedCopyBackend`, when it asks for packs); 0 packs none
    :ivar pack_target: a pack is filled to this many bytes (``copy_parts.PACK_TARGET_BYTES``)
    :ivar unpacked: tables cut without packs (a per-scope reload's staging: its parts swap in by scope)
    :ivar canonical: each table and its key columns held as text in one spelling, with their SQL types
        (``arrow_keys.canonical_texts``)
    :ivar run_times: where the runs' times the merges see are held (:class:`RunTimes`); None for none
    :ivar columns: the product's computed columns (:class:`ColumnHooks`); None for none
    :ivar places: each handed page's places (:attr:`ChangePage.places`), in order; empty when none has any
    :ivar landing: tables whose whole change this job lands a state at a time (:meth:`SharedCopyBackend._land_by_state`):
        its part files' states written and each such state's other held parts dropped, every other state left as held,
        no packs index or locator written
    :ivar landed: tables whose whole change earlier jobs landed a state at a time, each with the parts they wrote: the
        version holds them, so this job writes none of them, drops every other part the table holds, and gives the
        hooks the landed parts as the change
    :ivar publish: the copy's publish this job's version will be (``c-<publish>``): the mark of each arrival part it
        writes (``copy_parts.tier_part``'s ``seq``), so two parts sharing a run range keep two names
    """

    root: str
    schemas: tuple[tuple[str, pa.Schema], ...]
    rules: tuple[tuple[str, PartRule], ...]
    pages: tuple[tuple[str, str], ...]
    whole: frozenset[str]
    hooks: ApplyHooks | None
    merges: MergePolicy = ByCount()
    instants: tuple[tuple[str, frozenset[str]], ...] = ()
    reloads: tuple[Reloaded, ...] = ()
    pack_below: int = 0
    pack_target: int = PACK_TARGET_BYTES
    unpacked: frozenset[str] = frozenset()
    canonical: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = ()
    run_times: RunTimes | None = None
    columns: ColumnHooks | None = None
    places: tuple[tuple[tuple[int, int], ...], ...] = ()
    landing: frozenset[str] = frozenset()
    landed: tuple[tuple[str, frozenset[str]], ...] = ()
    publish: int = 0


@dataclass(frozen=True, slots=True)
class _Outcome:
    """what the apply worker gives back: each part written (its result table's name) or dropped (None), and each part
    a reload staged that the publish links as it is (its file), and whether a packing of its small parts is due."""

    parts: tuple[tuple[str, str, str | None], ...]
    rows: int
    written_bytes: int
    worker: int
    staged: tuple[tuple[str, str, str], ...] = ()
    pack_due: bool = False
    #: each table's rows the hooks let go, held in the result as this name (never published as a part): what the
    #: let-go publish after the change matches (:func:`_let_go_job`)
    let_go: tuple[tuple[str, str], ...] = ()
    #: each table's rows the copy lost to a let-go applied in this job (a whole settle's)
    lost: tuple[tuple[str, int], ...] = ()
    #: part files of a full this job put in key order as it loaded them (an older writer's, a delta named as the part:
    #: :func:`_loaded_as_is`); none for a full the writer wrote in key order
    resorted: int = 0
    #: part files of a full this job took as the parts they are written as (:meth:`_Result.adopt`)
    adopted: int = 0
    #: per-run pieces this job took as is, their run list read from their side file / made from their run column
    lists_from_side: int = 0
    lists_from_rows: int = 0
    #: each table written: (table, bytes, rows written, parts, rows carried) (:meth:`_Result.figures`)
    tables: tuple[tuple[str, int, int, int, int], ...] = ()
    #: the bytes of let-go rows held in the result for the job after (:meth:`_Result.hold`), within ``written_bytes``
    held_bytes: int = 0
    #: the held parts whose rows this job's changes read (:attr:`_Result.read`)
    read: int = 0


@dataclass(frozen=True, slots=True)
class _MergePlan:
    root: str
    rules: tuple[tuple[str, PartRule], ...]
    policy: MergePolicy
    schemas: tuple[tuple[str, pa.Schema], ...] = ()
    pack_below: int = 0
    pack_target: int = PACK_TARGET_BYTES
    max_files: int = _MAX_VERSION_FILES
    run_times: RunTimes | None = None


@dataclass(frozen=True, slots=True)
class _LetGoPlan:
    """what :func:`_let_go_job` is told: the tables, and each table's let-go rows' file (the change's result's, held
    open until this job is done)."""

    root: str
    schemas: tuple[tuple[str, pa.Schema], ...]
    rules: tuple[tuple[str, PartRule], ...]
    instants: tuple[tuple[str, frozenset[str]], ...]
    canonical: tuple[tuple[str, tuple[tuple[str, str], ...]], ...]
    let_go: tuple[tuple[str, str], ...]
    pack_below: int = 0
    pack_target: int = PACK_TARGET_BYTES


@dataclass(frozen=True, slots=True)
class _MergeOutcome:
    """one merge the merge job wrote: a tier merge's one part, or a packing's packs and parts.

    :ivar table: the table
    :ivar written: each part written and its result's name
    :ivar dropped: the parts it replaces
    :ivar index: the packs index's result name; None for the index as it was
    :ivar index_dropped: the packs index is dropped (nothing of the table is packed now)
    """

    table: str
    written: tuple[tuple[str, str], ...]
    dropped: tuple[str, ...]
    index: str | None = None
    index_dropped: bool = False


@dataclass(frozen=True, slots=True)
class _Tables:
    """a job's tables, read-only, made in the worker from its plan's pairs."""

    schemas: Mapping[str, pa.Schema]
    rules: Mapping[str, PartRule]
    whole: frozenset[str]
    merges: MergePolicy = ByCount()
    instants: Mapping[str, frozenset[str]] = EMPTY
    pack_below: int = 0
    pack_target: int = PACK_TARGET_BYTES
    unpacked: frozenset[str] = frozenset()
    canonical: Mapping[str, Mapping[str, str]] = EMPTY
    #: where the runs' times are held; None for none
    run_times: RunTimes | None = None
    #: the product's computed columns; None for none
    columns: ColumnHooks | None = None
    #: tables whose whole change this job lands a state at a time (:attr:`ApplyPlan.landing`)
    landing: frozenset[str] = frozenset()
    #: tables earlier jobs landed a state at a time, and the parts they wrote (:attr:`ApplyPlan.landed`)
    landed: Mapping[str, frozenset[str]] = EMPTY
    #: the publish this job's version will be (:attr:`ApplyPlan.publish`)
    publish: int = 0

    def unread(self, table: str) -> Collection[str]:
        """``table``'s columns computed in the worker (:class:`ColumnHooks`), which a rows page may lack."""
        return () if self.columns is None else self.columns.computed.get(table, ())

    def packing(self, table: str) -> bool:
        """whether ``table``'s small scopes are packed as it is cut."""
        return self.rules[table].split and self.pack_below > 0 and table not in self.unpacked


@dataclass(frozen=True, slots=True)
class _Merges:
    """a merge policy and the runs' times it sees, by scope part name (None for no :class:`RunTimes`)."""

    policy: MergePolicy
    times: Mapping[str, pa.Table] | None = None

    def due(
        self, rule: PartRule, scope: str, parts: Sequence[tuple[int, int, int, str]]
    ) -> tuple[int, Sequence[str]] | None:
        """the policy's merge due among a scope's parts, with its runs' times."""
        runs = None if self.times is None else self.times.get(scope, RUNS_SCHEMA.empty_table())
        return self.policy.due(rule, parts, runs)


@dataclass(frozen=True, slots=True)
class _Settled:
    """a table's change settled: its rows upserted, its keys deleted, and every key it names (both)."""

    rows: pa.Table
    deleted: pa.Table
    named: pa.Table


def file_name(table: str, part: str) -> str:
    """the name a version gives a part's file (a key of ``shared_arrow.version_files``).

    :param table: the table
    :ptype table: str
    :param part: the part
    :ptype part: str
    :return: ``<table>@<part>.arrow``
    :rtype: str
    """
    return f"{table}{_PART_SEPARATOR}{part}{_TABLE_SUFFIX}"


def held_parts(root: Path | str, version: str, table: str) -> Mapping[str, Path]:
    """the parts of ``table`` a version holds, with their files (hold the version while they are read).

    :param root: the store's directory
    :ptype root: Path | str
    :param version: the version
    :ptype version: str
    :param table: the table
    :ptype table: str
    :return: part -> its file, read-only
    :rtype: Mapping[str, Path]
    """
    return _parts_of(version_files(root, version), table)


def _parts_of(files: Mapping[str, Any], table: str) -> Mapping[str, Path]:
    """the parts of ``table`` among a version's files (``version_files``' answer), the schema file aside."""
    prefix = f"{table}{_PART_SEPARATOR}"
    return frozen(
        (name[len(prefix) : -len(_TABLE_SUFFIX)], held.path)
        for name, held in files.items()
        if name.startswith(prefix) and name.endswith(_TABLE_SUFFIX) and len(name) > len(prefix) + len(_TABLE_SUFFIX)
    )


def _map(path: Path, schema: pa.Schema | None = None) -> pa.Table:
    """a part's file, mapped (its pages the store's, shared, never read into this process's memory); with ``schema``,
    under its metadata (a file's own carries its column tokens, ``shared_arrow.stamped``), so it joins the change's
    rows."""
    with pa.memory_map(str(path), "r") as source:
        rows = ipc.open_file(source).read_all()
    if schema is not None and not rows.schema.equals(schema, check_metadata=True):
        rows = rows.replace_schema_metadata(schema.metadata)
    return rows


# -- the change, settled -------------------------------------------------------------------------------------------


def _respelled(page: pa.Table, instants: Collection[str], canonical: Mapping[str, str] = EMPTY) -> pa.Table:
    """a page with each of its instant key columns in its stored spelling (``arrow_keys.stored_instants``) and each
    canonical key column in its type's one spelling (``arrow_keys.canonical_texts``)."""
    for column in sorted(instants):
        if column in page.column_names:
            page = page.set_column(page.column_names.index(column), column, stored_instants(page[column]))
    for column, cast in sorted(canonical.items()):
        if column in page.column_names:
            page = page.set_column(page.column_names.index(column), column, canonical_texts(page[column], cast))
    return page


def _settled(
    schema: pa.Schema,
    key: Sequence[str],
    pages: Sequence[tuple[str, pa.Table]],
    instants: Collection[str] = frozenset(),
    canonical: Mapping[str, str] = EMPTY,
    unread: Collection[str] = (),
) -> _Settled:
    """a table's pages, in order, as the rows they leave upserted and the keys deleted: each key's last page wins, and
    a key whose last page is a leave page (:data:`LEAVE`) is neither: the change leaves it as held.

    An instant in the key (``instants``) is kept in one spelling, of the rows and of the keys alike, so a key a change
    record names (``key_text``: ``2026-11-03T23:59:00.000000+00:00``) finds the row the rail wrote
    (``2026-11-03T23:59:00Z``).

    :param schema: the table's columns
    :ptype schema: pa.Schema
    :param key: its key
    :ptype key: Sequence[str]
    :param pages: each page's kind and rows, in order
    :ptype pages: Sequence[tuple[str, pa.Table]]
    :param instants: its key columns holding an instant as text
    :ptype instants: Collection[str]
    :param canonical: its key columns held as text in one spelling, and their SQL types
    :ptype canonical: Mapping[str, str]
    :param unread: its columns computed in the worker (:class:`ColumnHooks`): a rows page lacking one holds it null
    :ptype unread: Collection[str]
    :return: the change settled
    :rtype: _Settled
    """
    key_schema = pa.schema([schema.field(column) for column in key])
    rows: list[pa.Table] = []
    events: list[pa.Table] = []
    offset = 0
    for kind, page in pages:
        if not page.num_rows:
            continue
        page = _respelled(page, instants, canonical)
        keys = page.select(list(key)).cast(key_schema)
        if kind == ROWS:
            for column in unread:
                if column not in page.column_names:
                    page = page.append_column(column, pa.nulls(page.num_rows, schema.field(column).type))
            rows.append(page.select(schema.names).cast(schema))
            at = pa.array(np.arange(offset, offset + page.num_rows, dtype=np.int64))
            offset += page.num_rows
        else:
            at = pa.nulls(page.num_rows, pa.int64())
        left = pa.array(np.full(page.num_rows, kind == LEAVE, dtype=np.bool_))
        events.append(keys.append_column(_ROW, at).append_column(_LEFT, left))
    if not events:
        empty = key_schema.empty_table()
        return _Settled(schema.empty_table(), empty, empty)
    if rows and len(rows) == len(events) and _keys_distinct(events, key):
        # rows alone, each key once: the rows as staged, never taken again (the pages' own memory, mapped from the
        # hand-off). Why: the take held a private copy of a whole change (1.47 GB of a 1.10 GB table, 2026-12-01)
        written = pa.concat_tables(rows)
        return _Settled(rows=written, deleted=key_schema.empty_table(), named=written.select(list(key)))
    happened = pa.concat_tables(events).combine_chunks()
    final = happened.take(pa.array(last_rows(happened, key)))
    final = final.filter(pc.invert(final[_LEFT])).drop_columns([_LEFT])
    upserted = pc.is_valid(final[_ROW])
    written = pa.concat_tables(rows) if rows else schema.empty_table()
    return _Settled(
        rows=written.take(final[_ROW].filter(upserted)),
        deleted=final.filter(pc.invert(upserted)).select(list(key)),
        named=final.select(list(key)),
    )


def _keys_distinct(events: Sequence[pa.Table], key: Sequence[str]) -> bool:
    """whether the pages' keys name each key once (:func:`last_rows` keeps every row).

    :param events: each page's keys (and its row and leave columns)
    :ptype events: Sequence[pa.Table]
    :param key: the key's columns
    :ptype key: Sequence[str]
    :return: whether
    :rtype: bool
    """
    keys = pa.concat_tables([event.select(list(key)) for event in events])
    return bool(len(last_rows(keys, key)) == keys.num_rows)


def _settled_by_scope(
    schema: pa.Schema,
    key: Sequence[str],
    scope_column: str,
    pages: Sequence[tuple[str, pa.Table]],
    instants: Collection[str] = frozenset(),
    canonical: Mapping[str, str] = EMPTY,
    unread: Collection[str] = (),
) -> _Settled:
    """:func:`_settled` a scope value at a time, for a split table whose key holds its scope column (no key is of two
    scopes, so each scope's pages settle alone): a page of one scope is that scope's as it stands (a full's part is
    one state), a page of many is filtered by scope. Each scope's rows staged each key once are its pages' own
    (:func:`_settled`), so a whole change's settled rows are the hand-off's pages, never a private copy; only a scope
    whose keys repeat is taken, and only its own rows.

    **Why** (0.96.2): settled whole, a whole change's keys were combined and hashed as one (scratch the size of the
    table's key columns, several times over) and its rows taken into a private copy (1.47 GB of a 1.10 GB, 9.0M-row
    table, measured 2026-12-01); a scope at a time the scratch is one scope's.

    :return: the change settled, its rows a scope after another
    :rtype: _Settled
    """
    by_scope: dict[Any, list[tuple[str, pa.Table]]] = {}  # function-local: a scope's pages, in order
    for kind, page in pages:
        if not page.num_rows:
            continue
        column = page[scope_column]
        values = pc.unique(column).to_pylist()  # one a scope, never one a row
        if len(values) == 1:
            by_scope.setdefault(values[0], []).append((kind, page))
            continue
        for value, rows in _by_value(page, column, values):
            by_scope.setdefault(value, []).append((kind, rows))
    if not by_scope:
        return _settled(schema, key, (), instants, canonical, unread)
    each = [
        _settled(schema, key, scope_pages, instants, canonical, unread)
        for _, scope_pages in sorted(by_scope.items(), key=lambda item: (item[0] is None, str(item[0])))
    ]
    return _Settled(
        rows=pa.concat_tables([one.rows for one in each]),
        deleted=pa.concat_tables([one.deleted for one in each]),
        named=pa.concat_tables([one.named for one in each]),
    )


def _by_value(page: pa.Table, column: pa.ChunkedArray, values: Sequence[Any]) -> list[tuple[Any, pa.Table]]:
    """``page``'s rows of each of ``values`` (its ``column``'s distinct values, nulls among them), each value's rows in
    the page's order: one stable sort of the rows' value codes, then a take a value.

    **Why** (0.96.2): a filter a value compared every row once a value: a page of the night's 51 states compared its
    1,024,590 rows' state 51 times, 140 ms of a 193 ms whole settle (``_settled`` at once: 68 ms), and the start of the
    night's runs passed its 1.5x of the table held whole (test_copy_tier_bound, 1.6-2.0x on two pool hosts, 1.1-1.3x
    on 0.96.1). One code a row and one sort read the rows once, and the values' rows are taken a block at a time
    (:func:`_block_end`), never a take a value.

    :param page: the rows
    :ptype page: pa.Table
    :param column: their scope column
    :ptype column: pa.ChunkedArray
    :param values: its distinct values, as :func:`pyarrow.compute.unique` gives them
    :ptype values: Sequence[Any]
    :return: each value and its rows, in ``values``' order
    :rtype: list[tuple[Any, pa.Table]]
    """
    # each row's value as its place in ``values``; a null row matches the null value (skip_nulls=False)
    codes = pc.index_in(column, value_set=pa.array(values, column.type), skip_nulls=False)
    each = np.asarray(codes.to_numpy(zero_copy_only=False), dtype=np.int64)
    order = np.argsort(each, kind="stable")
    stops = np.searchsorted(each[order], np.arange(1, len(values) + 1), side="left")
    row_bytes = page.nbytes / max(page.num_rows, 1)
    found: list[tuple[Any, pa.Table]] = []
    block: tuple[int, int, pa.Table] | None = None  # the values' rows taken together last (_block_end)
    for at, value in enumerate(values):
        start, stop = (int(stops[at - 1]) if at else 0), int(stops[at])
        if block is None or not block[0] <= start < block[1]:
            end = _block_end(stops, at, row_bytes)
            block = (start, end, page.take(pa.array(order[start:end])))
        found.append((value, block[2].slice(start - block[0], stop - start)))
    return found


# -- each row's and each key's part --------------------------------------------------------------------------------


def _tiers(
    table: str, held: Mapping[str, Any], scope: str | None = None
) -> Mapping[str, tuple[tuple[int, int, str], ...]]:
    """each scope value's held per-run parts (``scope``'s alone, when given): first run, last run and name, by first
    run. A part is found by its name's scope (``copy_parts.tier_scope``, every form ``tier_part`` writes), its runs
    from its name's range, or, for a name that dropped its range (a marked name of a scope over 60 characters), from
    its footer run list's lowest and highest run (no page of rows read; a part with no list refused,
    :func:`_refused_listless`).

    **Why** (2026-12-07): found by ``tier_of`` alone, a scope over 60 characters whose parts were all arrival parts
    (range-less names) showed no part: the stretch at ``copy_parts.TIER_LIMIT`` found no newest part and the bound
    merge none to merge, so such a state took a part more with each change, past the limit, without bound.

    :param table: the table (named in a refusal)
    :ptype table: str
    :param held: the table's held parts, files by name (read-only)
    :ptype held: Mapping[str, Any]
    :param scope: the one scope wanted; None for every scope
    :ptype scope: str | None
    :return: each scope's parts, by first run
    :rtype: Mapping[str, tuple[tuple[int, int, str], ...]]
    :raises ValueError: for a range-less part with no run list
    """
    by_scope: dict[str, list[tuple[int, int, str]]] = {}  # function-local: one entry a part
    for part in held:
        owner = tier_scope(part)
        if owner is None or (scope is not None and owner != scope):
            continue
        tier = tier_of(part)
        if tier is not None:
            by_scope.setdefault(owner, []).append((tier[2], tier[3], part))
            continue
        listed = _run_list_at(Path(held[part]))
        if listed is None or not listed.num_rows:
            raise _refused_listless(table, part)
        runs = listed.column("run")
        by_scope.setdefault(owner, []).append((int(pc.min(runs).as_py()), int(pc.max(runs).as_py()), part))
    return frozen((owner, tuple(sorted(parts))) for owner, parts in by_scope.items())


def _whole_tiers(scope: str, runs: np.ndarray, rows: np.ndarray, row_bytes: float) -> list[tuple[int, int, int, str]]:
    """a scope's every run of a whole change (a cold start, a reload, a whole settle, a re-cut) cut by the shared
    planner (``run_pieces.whole_cut``, ``design-copy-writes-only-what-changed.md`` 2.4): runs in order, filled oldest
    first to their class's cap (``run_pieces.YOUNG_PIECE_BYTES``, ``SETTLED_PIECE_BYTES``, ``PIECE_ROWS``), a run never
    split. Each part's rows are written with their run list (:meth:`_Result.write`), so the state is routed by its run
    index from its first change on.

    **Order by run.** The copy is told no run's time (:func:`_with_runs`' ``-inf``), so every run is of one class and
    the cut orders them by number: each part is a run range, the ranges disjoint and ascending, and
    :func:`_scope_tiers` slices a scope's key-ordered rows by them.

    **Names and levels.** A part is named by its range (``copy_parts.tier_part``, unmarked: the ranges of one cut never
    overlap, and the cut replaces every part of its scope). Its level is its rank from the newest (the newest 0, the
    oldest the highest), so no two neighbours share a level and no merge by level (:class:`ByCount`) is due after it:
    the merges by size band replace that in order C8.

    **Why** (replacing ``_merged_tiers`` and ``_folded``): the merge policy's tiers and the byte-sized fold cut a scope
    by the old range merges, at most ``copy_parts.TIER_TARGET`` (8) tiers of about ``TIER_BYTES`` (2 MiB) each; the
    planner's cut is the one the writer's pieces and the copy's merges by band share (order C1), so a start, a merge and
    a fold leave one shape. At run 16's end (about 186,000 ``lsf_projections`` rows a state, about 245 bytes a row: 45
    MB) that is 6 parts a state of the young cap's 8 MiB, against 8 tiers.

    :param scope: the scope value's part name
    :ptype scope: str
    :param runs: its runs, ascending, each once
    :ptype runs: np.ndarray
    :param rows: each run's rows
    :ptype rows: np.ndarray
    :param row_bytes: a row's bytes (the change's ``nbytes`` over its rows)
    :ptype row_bytes: float
    :return: the parts, each its first run, last run, level and name, by first run (function-local: one a part)
    :rtype: list[tuple[int, int, int, str]]
    """
    counts = np.asarray(rows, dtype=np.int64)
    cut = whole_cut(
        pa.table(
            dict(
                zip(
                    HELD_COLUMNS,
                    (
                        pa.array(np.asarray(runs, dtype=np.int64), pa.int64()),
                        pa.array(counts, pa.int64()),
                        pa.array(np.ceil(counts * row_bytes).astype(np.int64), pa.int64()),
                        pa.array(np.full(len(counts), -np.inf), pa.float64()),
                    ),
                    strict=True,
                )
            )
        ),
        None,
    )
    order = np.argsort(cut.first, kind="stable")
    count = len(order)
    parts = []  # function-local: one a part
    for rank, at in enumerate(order.tolist()):
        first, last, level = int(cut.first[at]), int(cut.last[at]), min(count - 1 - rank, _TOP_LEVEL)
        parts.append((first, last, level, tier_part(scope, level, first, last)))
    return parts


@dataclass(frozen=True, slots=True)
class _RunPairs:
    """the (scope value, run) pairs a table's rows or keys name, each once, by scope then run, in Arrow and NumPy.

    :ivar runs: each pair's run
    :ivar rows: each pair's rows
    :ivar at: each row's pair (an index into the pairs)
    :ivar scopes: each scope value's part name, once (the scopes' Python objects, one a scope)
    :ivar bounds: each scope's pairs: ``bounds[i]`` to ``bounds[i + 1]``
    """

    runs: np.ndarray
    rows: np.ndarray
    at: np.ndarray
    scopes: tuple[str, ...]
    bounds: np.ndarray


def _run_pairs(scopes: pa.Array, runs: pa.Array) -> _RunPairs:
    """the pairs ``scopes`` and ``runs`` name (:class:`_RunPairs`): one code a pair, hashed (Arrow's ``unique`` and
    ``index_in``, never a sort of every row: ``np.unique``'s was 40 ms of a 1M-row whole change), and one sort of the
    distinct pairs; never a Python object a row or a pair."""
    pairs = pa.table({"scope": pc.fill_null(scopes, _NO_SCOPE), "run": pc.cast(runs, pa.int64())})
    (codes,) = key_codes([pairs], ["scope", "run"])
    coded = pa.array(codes)
    distinct_codes = pc.unique(coded)
    inverse = pc.index_in(coded, value_set=distinct_codes).to_numpy()
    # each distinct pair's first row: index_in over the rows finds a value's first place among them
    first = pc.index_in(distinct_codes, value_set=coded)
    counts = np.bincount(inverse, minlength=len(distinct_codes))
    distinct = pairs.take(first)
    order = pc.sort_indices(distinct, sort_keys=[("scope", "ascending"), ("run", "ascending")]).to_numpy()
    rank = np.empty_like(order)
    rank[order] = np.arange(len(order))
    distinct = distinct.take(pa.array(order))
    encoded = pc.run_end_encode(distinct["scope"].combine_chunks())
    return _RunPairs(
        runs=distinct["run"].to_numpy(),
        rows=counts[order],
        at=rank[inverse],
        scopes=tuple(encoded.values.to_pylist()),
        bounds=np.concatenate([[0], encoded.run_ends.to_numpy()]),
    )


def _named_pairs(pairs: _RunPairs, names: Sequence[str], chosen: np.ndarray) -> pa.Array:
    """each row's part: its pair's entry of ``names`` (``chosen``, -1 for none: null), one take, no Python object a
    row."""
    picked = pa.array(chosen, pa.int64(), mask=chosen < 0)
    named: pa.Array = pa.array(names, pa.string()).take(picked).take(pa.array(pairs.at))
    return named


def _whole_run_parts(scopes: pa.Array, runs: pa.Array, row_bytes: float) -> pa.Array:
    """each row's part of a whole change (nothing held): the parts the shared planner cuts its scope's runs into
    (:func:`_whole_tiers`).

    :param scopes: each row's scope value as text
    :ptype scopes: pa.Array
    :param runs: each row's run
    :ptype runs: pa.Array
    :param row_bytes: a row's bytes
    :ptype row_bytes: float
    :return: each row's part
    :rtype: pa.Array
    """
    pairs = _run_pairs(scopes, runs)
    names: list[str] = []
    chosen = np.full(len(pairs.runs), -1, dtype=np.int64)
    for at, scope in enumerate(pairs.scopes):
        if scope == _NO_SCOPE:
            continue
        start, end = int(pairs.bounds[at]), int(pairs.bounds[at + 1])
        scope_runs = pairs.runs[start:end]
        tiers = _whole_tiers(scope, scope_runs, pairs.rows[start:end], row_bytes)
        firsts = np.array([tier[0] for tier in tiers], dtype=np.int64)
        chosen[start:end] = len(names) + np.searchsorted(firsts, scope_runs, side="right") - 1
        names.extend(tier[3] for tier in tiers)
    return _named_pairs(pairs, names, chosen)


#: a packs index's columns (:data:`_PACKED_PREFIX`): each packed scope value's part name and its pack, a locator's shape
_INDEX: Final = Locator().located.schema
_INDEX_SCOPE: Final = _INDEX.names[0]
_INDEX_PACK: Final = _INDEX.names[1]


def _index_of(files: Mapping[str, Any], table: str) -> pa.Table:
    """a split table's packs index as a version holds it; empty for none."""
    held = _parts_of(files, f"{_PACKED_PREFIX}{table}")
    return _map(held[WHOLE_PART]).cast(_INDEX) if WHOLE_PART in held else _INDEX.empty_table()


def _routed(names: pa.Array, scopes: pa.Array, index: pa.Table | None) -> pa.Array:
    """each row's part with a packed scope's rows in its pack (``index``), whatever their run; every other's as
    ``names`` names it. One hash lookup, no Python object a row."""
    if index is None or not index.num_rows:
        return names
    at = pc.index_in(scopes, value_set=index[_INDEX_SCOPE].combine_chunks())
    packs = index[_INDEX_PACK].combine_chunks().take(at)
    routed: pa.Array = pc.if_else(pc.is_valid(packs), packs, names)
    return routed


def _row_parts(
    rule: PartRule,
    rows: pa.Table,
    held: Collection[str],
    whole: bool = False,
    index: pa.Table | None = None,
    row_bytes: float | None = None,
) -> tuple[pa.Array, Mapping[str, str]]:
    """each row's part, by its own columns (a split table's rows hold its scope column): a per-run table's whole
    change (``whole``) in the shared planner's parts (:func:`_whole_run_parts`, a row taken at ``row_bytes``, None for
    ``rows``' own); a packed scope's in its pack (``index``). A per-run table's change that is not whole is placed by
    its run index (:func:`_placed`), never here: refused. Nothing is renamed here (the second value is empty)."""
    if not rule.split:
        return pa.repeat(pa.scalar(WHOLE_PART, pa.string()), rows.num_rows), EMPTY
    scopes = parts_of_keys(rule, rows)
    names = scopes
    renamed: Mapping[str, str] = EMPTY
    if rule.run_column is not None:
        if not whole:
            raise ValueError(f"{rule.table}: a per-run table's change is placed by its run index, never by run range")
        runs = rows[rule.run_column].combine_chunks()
        each = rows.nbytes / max(rows.num_rows, 1) if row_bytes is None else row_bytes
        names = _whole_run_parts(scopes, runs, each)
    return _routed(names, scopes, index), renamed


@dataclass(frozen=True, slots=True)
class _KeyRoute:
    """where a change's keys are held (:func:`_key_route`).

    :ivar parts: each key's held part; null for none
    :ivar found: each key's part as its state's run index found it (``design-copy-writes-only-what-changed.md`` 2.3
        step 3); null for a key the index found in no part (``run_pieces.ARRIVAL``) and for a key no index routed (a
        state routed by run range, a table with no run column)
    :ivar probed: the held parts whose rows were read to find the keys
    :ivar routed: per key, whether its state's run index routed it (a key routed and not found is
        ``run_pieces.ARRIVAL``'s); none for a table routed with no index
    """

    parts: pa.Array
    found: pa.Array
    probed: frozenset[str]
    routed: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=bool))

    def rows_of(self, rows: pa.Table, keys: pa.Table, key: Sequence[str]) -> tuple[pa.Array, np.ndarray]:
        """each of ``rows``' part as the run index found its key among ``keys`` (null for none), and whether each row
        is an arrival row: its key routed by its state's run index and found in no part (a run the state never held,
        or a key of a held run no part holds: ``run_pieces.ARRIVAL``). One coding of both sides' keys, no Python object
        a row.

        :param rows: the rows (a change's rows written; their keys are among ``keys``)
        :ptype rows: pa.Table
        :param keys: the keys this route was made for, in its order
        :ptype keys: pa.Table
        :param key: the key's columns
        :ptype key: Sequence[str]
        :return: each row's found part (or null), and each row's arrival flag
        :rtype: tuple[pa.Array, np.ndarray]
        """
        nothing = pa.nulls(rows.num_rows, pa.string()), np.zeros(rows.num_rows, dtype=bool)
        if not rows.num_rows or not len(self.routed) or not self.routed.any():
            return nothing
        row_codes, named_codes = key_codes([rows, keys], key)
        at = pc.index_in(pa.array(row_codes), value_set=pa.array(named_codes))
        if at.null_count:
            raise ValueError(f"{at.null_count} rows of a change hold a key the change does not name")
        places = at.to_numpy()
        found: pa.Array = self.found.take(at)
        arrival = self.routed[places] & ~np.asarray(pc.is_valid(found).to_numpy(zero_copy_only=False), dtype=bool)
        return found, arrival


def _run_list_at(path: Path) -> pa.Table | None:
    """a part file's run list, from its footer alone (``copy_parts.run_list_of``): no page of rows is read; None for a
    part written without one."""
    with pa.memory_map(str(path), "r") as source:
        return run_list_of(ipc.open_file(source).schema.metadata)


def _run_columns(rules: Mapping[str, PartRule]) -> Mapping[str, str]:
    """each per-run table cut by scope and run (its parts carry run lists) and its run column; one entry a table."""
    return frozen(
        (table, rule.run_column) for table, rule in rules.items() if rule.split and rule.run_column is not None
    )


def _with_runs(rows: pa.Table, run_column: str, held: Path | None) -> pa.Table:
    """a per-run part's rows carrying their run list (``copy_parts.with_run_list``), made from the rows themselves:
    each run once, its rows counted. A run's time is the held part's list's (``held``, the version's file of the same
    part; its footer alone is read) where that list names the run, else ``-inf``.

    **Why ``-inf``**: the copy is told no time column per table (a product's ``RunTimes`` names one table's); a run's
    time comes from a writer's piece's list, which a rewrite keeps. ``run_pieces``' classes read it from C8 on, when the
    copy is given its tables' horizons.

    Arrow and NumPy: one sort of the run column (``copy_parts.run_list``), one hash lookup of the held list's runs;
    one value a run, never a Python object a row.

    :param rows: the part's rows, as written
    :ptype rows: pa.Table
    :param run_column: the table's run column
    :ptype run_column: str
    :param held: the version's file of the part; None for a part the write makes new
    :ptype held: Path | None
    :return: the rows with their list in their schema's metadata (any list they carried replaced)
    :rtype: pa.Table
    """
    runs = run_list(rows, run_column, None)
    before = None if held is None else _run_list_at(held)
    if before is not None and before.num_rows and runs.num_rows:
        at = pc.index_in(runs.column("run"), value_set=before.column("run").combine_chunks())
        times = pc.fill_null(before.column("at").combine_chunks().take(at), -np.inf)
        runs = runs.set_column(runs.schema.get_field_index("at"), "at", times)
    return with_run_list(rows, runs)


def _merged_listed(root: str, version: str, table: str, group: Sequence[str], files: Mapping[str, Any]) -> Any:
    """a merge's rows (``shared_arrow.merged_rows``), carrying the union of its parts' run lists
    (``copy_parts.united_run_lists``) when every part of the group carries one: the merged part keeps its state routed
    by run index (:func:`_indexed`), never by range. Footers alone are read; the rows stream as before.

    :return: a ``pyarrow.RecordBatchReader`` of the group's rows
    :rtype: pa.RecordBatchReader
    """
    reader = merged_rows(root, version, table, group)()
    lists = [_run_list_at(files[file_name(table, part)].path) for part in group]
    held = [listed for listed in lists if listed is not None]
    if len(held) < len(lists):
        return reader
    metadata = with_run_list(reader.schema.empty_table(), united_run_lists(held)).schema.metadata
    return pa.RecordBatchReader.from_batches(reader.schema.with_metadata(metadata), reader)


def _refused_listless(table: str, part: str) -> ValueError:
    """the error a per-run part with no run list in its footer is refused with (``design-copy-writes-only-what-
    changed.md`` section 3): every part the copy writes or adopts carries its list, so one without is a bug, never a
    cue to read the state and rebuild an index."""
    return ValueError(
        f"{table}'s per-run part {part!r} carries no run list in its footer: every per-run part the copy writes or "
        "adopts carries one (copy_parts.with_run_list), so the copy refuses it rather than read its state to rebuild one"
    )


def _parts_naming_runs(rule: PartRule, held: Mapping[str, Any], scopes: pa.Array, runs: pa.Array) -> frozenset[str]:
    """the per-run parts of a split table whose run lists name one of the asked (scope, run) pairs: each asked state's
    run index (the union of its parts' footer lists, ``design-copy-writes-only-what-changed.md`` 2.1) read from the
    footers alone, so a run's rows are found in every part holding them, wherever they sit (2.7). No page of rows is
    read, and no part is found by the run range its name carries: arrival parts' ranges overlap (order C5), so the
    part a range covers is not the part holding a run.

    A held part given as rows (a part a change wrote, :attr:`AppliedTables.parts`) is matched by its own run column;
    a part file by its footer list, and one with no list is refused (:func:`_refused_listless`). A null scope names no
    part. Python objects one a state and one a part; rows and runs Arrow and NumPy.

    :param rule: the table's rule, split and per run
    :ptype rule: PartRule
    :param held: the table's held parts, files or rows, by name (read-only)
    :ptype held: Mapping[str, Any]
    :param scopes: each asked pair's scope part name (null for none)
    :ptype scopes: pa.Array
    :param runs: each asked pair's run
    :ptype runs: pa.Array
    :return: the parts holding an asked pair's run in its state
    :rtype: frozenset[str]
    :raises ValueError: for a per-run part file of an asked state that carries no run list
    """
    if not len(scopes):
        return frozenset()
    pairs = _run_pairs(scopes, runs)
    by_scope: dict[str, list[str]] = {}  # function-local: each state's per-run parts, one entry a part
    for part in held:
        scope = tier_scope(part)
        if scope is not None:
            by_scope.setdefault(scope, []).append(part)
    found: list[str] = []  # function-local: one entry a part
    for at, scope in enumerate(pairs.scopes):
        if scope == _NO_SCOPE:
            continue
        asked = pairs.runs[int(pairs.bounds[at]) : int(pairs.bounds[at + 1])]
        for part in sorted(by_scope.get(scope, ())):
            source = held[part]
            if isinstance(source, pa.Table):
                listed = np.asarray(pc.cast(source.column(str(rule.run_column)), pa.int64()).to_numpy(), dtype=np.int64)
            else:
                listing = _run_list_at(Path(source))
                if listing is None:
                    raise _refused_listless(rule.table, part)
                listed = listing.column("run").to_numpy()
            if np.isin(listed, asked).any():
                found.append(part)
    return frozenset(found)


def _indexed(
    rule: PartRule,
    keys: pa.Table,
    scopes: pa.Array,
    runs: pa.Array,
    held: Mapping[str, Path],
    packed: Collection[str] = frozenset(),
) -> tuple[pa.Array, np.ndarray, frozenset[str]]:
    """each key routed by its state's run index (``design-copy-writes-only-what-changed.md`` 2.3 steps 1, 3, 4): the
    union of the state's parts' footer run lists (``run_pieces.route``), each key of a run the index holds looked for
    (``arrow_keys.rows_named``) in only the parts whose list names its run. A key found is held in that part; a key of
    a run no list names, or not found, is held in none (``run_pieces.ARRIVAL``): no part whose list does not name the
    key's run is opened. A key never changes runs (the run column is a key column: ``copy_parts.PartRule`` refuses any
    other), so a key's held row is in a part whose list names its run.

    **A part with no run list is refused** (the design's section 3, order C6): every per-run part the copy writes
    carries its list (:meth:`_Result.write`, :meth:`_Result.adopt`), so a part without one is a bug, and the apply
    fails loudly naming it (:func:`_refused_listless`). It never reads the state to rebuild an index, and never routes
    the state by run range (a part's range is informative only: arrival parts' ranges overlap). A state holding no
    part is routed too: its every key is held in none. A packed scope (``packed``) is not routed here: its keys are in
    its pack (:func:`_routed`); and a key naming no scope (a located key the locator never placed) is held in none.

    Python objects one a state or a part; keys and runs Arrow and NumPy.

    :param rule: the table's rule, per run
    :ptype rule: PartRule
    :param keys: the keys
    :ptype keys: pa.Table
    :param scopes: each key's scope part name (null for none)
    :ptype scopes: pa.Array
    :param runs: each key's run
    :ptype runs: pa.Array
    :param held: the table's held parts and their files
    :ptype held: Mapping[str, Path]
    :param packed: the scope part names the table's packs hold (read-only)
    :ptype packed: Collection[str]
    :return: each key's part found (null for none), whether each key was routed here, and the parts probed
    :rtype: tuple[pa.Array, np.ndarray, frozenset[str]]
    :raises ValueError: for a per-run part of a routed state that carries no run list
    """
    count = keys.num_rows
    chosen = np.full(count, ARRIVAL, dtype=np.int64)
    routed = np.zeros(count, dtype=bool)
    names: list[str] = []  # function-local: the routed states' parts, one entry a part
    probed: list[str] = []  # function-local: one entry a part
    by_scope: dict[str, list[str]] = {}  # function-local: each state's per-run parts, one entry a part
    for part in held:
        scope = tier_scope(part)
        if scope is not None:
            by_scope.setdefault(scope, []).append(part)
    encoded = pc.dictionary_encode(scopes)
    codes = np.asarray(pc.fill_null(encoded.indices, -1).to_numpy(zero_copy_only=False), dtype=np.int64)
    order = np.argsort(codes, kind="stable")
    ordered = codes[order]
    numbers = np.asarray(pc.cast(runs, pa.int64()).to_numpy(zero_copy_only=False), dtype=np.int64)
    # a key naming no scope is held in no part: routed, found in none
    routed[codes < 0] = True
    for code, scope in enumerate(encoded.dictionary.to_pylist()):
        if scope in packed:
            continue  # its keys are in its pack (_routed)
        own = sorted(by_scope.get(scope, ()))
        held_lists: list[pa.Table] = []  # function-local: one run list a part
        for part in own:
            listed = _run_list_at(held[part])
            if listed is None:
                raise _refused_listless(rule.table, part)
            held_lists.append(listed)
        at = order[np.searchsorted(ordered, code, side="left") : np.searchsorted(ordered, code, side="right")]
        routed[at] = True
        if not own:
            continue  # a state holding no part: every key of it is held in none
        index = pa.table(
            {
                "part": pa.array(
                    np.repeat(np.arange(len(own), dtype=np.int32), [listed.num_rows for listed in held_lists])
                ),
                "run": pa.array(np.concatenate([listed.column("run").to_numpy() for listed in held_lists])),
            }
        )
        state_runs = numbers[at]
        way = route(index, state_runs)
        found = np.full(len(at), ARRIVAL, dtype=np.int64)
        asked = np.flatnonzero(way.held)
        for place in way.probe.tolist():
            mine = asked[np.isin(state_runs[asked], held_lists[place].column("run").to_numpy())]
            wanted = keys.take(pa.array(at[mine])).select(list(rule.key))
            part_rows = _map(held[own[place]])
            probed.append(own[place])
            hits = rows_named(part_rows, wanted, rule.key)
            if len(hits):
                got = rows_named(wanted, part_rows.select(list(rule.key)).take(pa.array(hits)), rule.key)
                found[mine[got]] = place
            del part_rows
        places = way.places(found)
        chosen[at] = np.where(places != ARRIVAL, len(names) + places, ARRIVAL)
        names.extend(own)
    picked: pa.Array = pa.array(names, pa.string()).take(pa.array(chosen, pa.int64(), mask=chosen == ARRIVAL))
    return picked, routed, frozenset(probed)


def _key_route(
    rule: PartRule, keys: pa.Table, held: Mapping[str, Path], locator: Locator, index: pa.Table | None = None
) -> _KeyRoute:
    """each key's held part: by its scope column, or its locator value's part as the version held it, a packed scope's
    in its pack (``index``); a per-run table's by its state's run index (:func:`_indexed`), never by run range."""
    nothing = pa.nulls(keys.num_rows, pa.string())
    if not rule.split:
        return _KeyRoute(pa.repeat(pa.scalar(WHOLE_PART, pa.string()), keys.num_rows), nothing, frozenset())
    scopes = parts_of_keys(rule, keys, locator)
    if rule.run_column is None or not keys.num_rows:
        return _KeyRoute(_routed(scopes, scopes, index), nothing, frozenset())
    runs = keys[rule.run_column].combine_chunks()
    packed = frozenset() if index is None else frozenset(index[_INDEX_SCOPE].to_pylist())  # one a packed scope
    found, routed, probed = _indexed(rule, keys, scopes, runs, held, packed)
    return _KeyRoute(_routed(found, scopes, index), found, probed, routed)


def _key_parts(
    rule: PartRule, keys: pa.Table, held: Mapping[str, Path], locator: Locator, index: pa.Table | None = None
) -> pa.Array:
    """each key's held part (:func:`_key_route`); null for none."""
    return _key_route(rule, keys, held, locator, index).parts


def _sliced(rows: pa.Table, names: pa.Array) -> Mapping[str, pa.Table]:
    """rows by part, each part's rows a slice in their order in ``rows``: one stable sort of each row's part's name
    and one run-end encoding."""
    if names.null_count:
        raise ValueError(f"{names.null_count} rows name no part")
    # the names as codes of their few distinct values, ordered by one stable sort of the codes: a string sort of a
    # whole change's every row was 80 ms of a 1M-row per-run table's start (2026-11-29)
    encoded = pc.dictionary_encode(names)
    codes = encoded.indices.to_numpy()
    order = np.argsort(codes, kind="stable")
    ordered = rows.take(pa.array(order))
    sorted_codes = codes[order]
    ends = np.flatnonzero(np.diff(sorted_codes)) + 1
    starts = np.concatenate([[0], ends])
    stops = np.concatenate([ends, [len(sorted_codes)]])
    parts = encoded.dictionary.take(pa.array(sorted_codes[starts])).to_pylist()
    return frozen(
        (str(part), ordered.slice(int(start), int(stop - start)))
        for part, start, stop in zip(parts, starts, stops, strict=True)
    )


def _cut(
    rule: PartRule,
    rows: pa.Table,
    held: Collection[str],
    whole: bool = False,
    row_bytes: float | None = None,
) -> Mapping[str, pa.Table]:
    """a whole change's rows by part (:func:`_sliced`; a scope's part, or for a per-run table, ``whole``, the shared
    planner's parts of its scope, a row taken at ``row_bytes``, None: ``rows``' own)."""
    if not rows.num_rows:
        return EMPTY
    return _sliced(rows, _row_parts(rule, rows, held, whole, None, row_bytes)[0])


def _arrival_parts(
    scopes: pa.Array, runs: pa.Array, row_bytes: float, publish: int, held: Mapping[str, Any], table: str = ""
) -> tuple[pa.Array, Mapping[str, str]]:
    """each arrival row's part (``design-copy-writes-only-what-changed.md`` 2.3 steps 2-3, 5): a state's arrival rows
    of one change (rows of runs the state never held, and keys of held runs no part holds) land in the change's
    arrival part of that state, whatever their runs' numbers, never in a held part. Its name is marked with the publish
    making it (``copy_parts.tier_part``'s ``c<publish>.<ordinal>``), its range its runs' lowest and highest (read by
    no router: a state with arrival parts is routed by run list). One part a state, unless the arrival passes its
    class's cap (``run_pieces.arrival_cut``, a run never split: then a part a cap, the ordinal its place).

    **Classes**: a run's time is ``-inf`` to the copy (:func:`_with_runs`), so every arrival run is one class and the
    young cap (``run_pieces.YOUNG_PIECE_BYTES``) bounds a part; run 16's late pass brought about 2,700
    ``lsf_projections`` rows a state, about 0.7 MB, one part.

    **At the tier limit** (``copy_parts.TIER_LIMIT``, 24 parts a scope, Pace 2026-11-29: the files a version holds
    bound a replica's start): a state whose arrival parts would take it past the limit takes its arrival rows into
    its newest part (the last by first run) instead, rewritten under a name stretched to cover them (its held name
    dropped), as the copy did at the limit before arrival parts. That rewrite is the carry, and only at the limit: the
    copy's merges between changes (the bound merge at ``copy_parts.TIER_MERGE_AT``, 20, back to ``TIER_TARGET``, 8)
    bring a state back under it. Order C8's merges by size band replace this.

    Python objects one a state and one a part; rows and runs Arrow and NumPy.

    :param scopes: each arrival row's scope part name
    :ptype scopes: pa.Array
    :param runs: each arrival row's run
    :ptype runs: pa.Array
    :param row_bytes: a row's bytes (the change's ``nbytes`` over its rows)
    :ptype row_bytes: float
    :param publish: the publish making the parts (:attr:`ApplyPlan.publish`)
    :ptype publish: int
    :param held: the table's held parts, files by name (a state at the limit reads its range-less parts' footers)
    :ptype held: Mapping[str, Any]
    :param table: the table (named in a refusal)
    :ptype table: str
    :return: each row's part, and each held part a state at the limit renamed (its new name -> its held name)
    :rtype: tuple[pa.Array, Mapping[str, str]]
    :raises ValueError: for an arrival part's name the version holds already (a publish counted twice)
    """
    pairs = _run_pairs(scopes, runs)
    names: list[str] = []  # function-local: one name a part
    renamed: list[tuple[str, str]] = []  # function-local: one a state at the limit
    chosen = np.full(len(pairs.runs), -1, dtype=np.int64)
    counts_held: dict[str, int] = {}  # function-local: each state's per-run parts, one entry a state
    for part in held:
        if (owner := tier_scope(part)) is not None:
            counts_held[owner] = counts_held.get(owner, 0) + 1
    for at, scope in enumerate(pairs.scopes):
        if scope == _NO_SCOPE:
            raise ValueError("an arrival row names no scope")
        start, end = int(pairs.bounds[at]), int(pairs.bounds[at + 1])
        counts = pairs.rows[start:end].astype(np.int64)
        cut = arrival_cut(
            pa.table(
                dict(
                    zip(
                        HELD_COLUMNS,
                        (
                            pa.array(pairs.runs[start:end], pa.int64()),
                            pa.array(counts, pa.int64()),
                            pa.array(np.ceil(counts * row_bytes).astype(np.int64), pa.int64()),
                            pa.array(np.full(end - start, -np.inf), pa.float64()),
                        ),
                        strict=True,
                    )
                )
            ),
            -np.inf,
            None,
        )
        at_limit = counts_held.get(scope, 0) + len(cut.first) > TIER_LIMIT
        own = _tiers(table, held, scope).get(scope, ()) if at_limit else ()
        if own:
            first, last, newest = own[-1]
            level = _level(newest)
            low, high = int(pairs.runs[start:end].min()), int(pairs.runs[start:end].max())
            into = tier_part(scope, level, min(first, low), max(last, high))
            if into != newest and into in held:
                into = tier_part(scope, level, min(first, low), max(last, high), origin="c", seq=publish, ordinal=0)
            chosen[start:end] = len(names)
            names.append(into)
            if into != newest:
                renamed.append((into, newest))
            continue
        chosen[start:end] = len(names) + cut.group
        for ordinal, (first, last) in enumerate(zip(cut.first.tolist(), cut.last.tolist(), strict=True)):
            name = tier_part(scope, 0, first, last, origin="c", seq=publish, ordinal=ordinal)
            if name in held:
                raise ValueError(f"an arrival part {name!r} is held already: publish {publish} was counted twice")
            names.append(name)
    return _named_pairs(pairs, names, chosen), frozen(renamed)


def _placed(
    rule: PartRule,
    rows: pa.Table,
    held: Mapping[str, Any],
    index: pa.Table | None = None,
    found: pa.Array | None = None,
    arrival: np.ndarray | None = None,
    publish: int = 0,
) -> tuple[Mapping[str, pa.Table], Mapping[str, str]]:
    """a change's rows by the part each lands in over ``held`` (:func:`_sliced`), and each held tier they rename (its
    new name -> its held name, at the tier limit: :func:`_arrival_parts`).

    A row of a state its run index routed (:class:`_KeyRoute`) lands in the part holding its key (``found``), so the
    change's row replaces the held one there; an arrival row (``arrival``: routed, found in no part) in its state's
    arrival part (:func:`_arrival_parts`), so no held part is opened for it (at the tier limit, its newest part,
    renamed). A per-run table's every other row is a packed scope's, in its pack (``index``); a row neither routed nor
    packed is refused, never placed by run range (order C6: a range is informative only). A table with no run index
    as :func:`_row_parts` places it.

    :param rule: the table's rule
    :ptype rule: PartRule
    :param rows: the change's rows
    :ptype rows: pa.Table
    :param held: the table's held parts
    :ptype held: Collection[str]
    :param index: the table's packs index; None for none
    :ptype index: pa.Table | None
    :param found: each row's part found by the run index (null for none); None for no run index
    :ptype found: pa.Array | None
    :param arrival: each row's arrival flag; None for none
    :ptype arrival: np.ndarray | None
    :param publish: the publish making arrival parts (:attr:`ApplyPlan.publish`)
    :ptype publish: int
    :return: the rows by part, and each held tier renamed
    :rtype: tuple[Mapping[str, pa.Table], Mapping[str, str]]
    :raises ValueError: for a per-run table's row neither routed by its state's run index nor in a pack
    """
    count = rows.num_rows
    if not count:
        return EMPTY, EMPTY
    if not rule.split or rule.run_column is None:
        names, by_range = _row_parts(rule, rows, held, False, index)
        return _sliced(rows, names), by_range
    hit = (
        np.zeros(count, dtype=bool) if found is None else np.asarray(pc.is_valid(found).to_numpy(zero_copy_only=False))
    )
    arriving = np.zeros(count, dtype=bool) if arrival is None else arrival
    rest = ~(hit | arriving)
    pieces: list[pa.Array] = []  # function-local: three arrays at most
    where = np.empty(count, dtype=np.int64)
    renamed: dict[str, str] = {}  # function-local: one entry a renamed part
    taken = 0
    for kind, mask in (("found", hit), ("arrival", arriving), ("rest", rest)):
        rows_at = np.flatnonzero(mask)
        if not len(rows_at):
            continue
        if kind == "found" and found is not None:
            piece: pa.Array = found.take(pa.array(rows_at))
        elif kind == "arrival":
            arrived = rows.take(pa.array(rows_at))
            piece, stretched = _arrival_parts(
                parts_of_keys(rule, arrived),
                arrived[rule.run_column].combine_chunks(),
                rows.nbytes / count,
                publish,
                held,
                rule.table,
            )
            renamed.update(stretched)
        else:
            scopes = parts_of_keys(rule, rows.take(pa.array(rows_at)))
            piece = _routed(pa.nulls(len(rows_at), pa.string()), scopes, index)
            if piece.null_count:
                raise ValueError(
                    f"{rule.table}: {piece.null_count} rows of a change neither routed by their state's run index nor "
                    "in a pack: a per-run table's row is never placed by run range"
                )
        where[rows_at] = taken + np.arange(len(rows_at))
        taken += len(rows_at)
        pieces.append(piece.cast(pa.string()))
    names = pa.concat_arrays(pieces).take(pa.array(where))
    for now, was in renamed.items():
        # a found row of a part renamed at the limit lands in it under its new name
        names = pc.if_else(pc.equal(names, was), now, names)
    return _sliced(rows, names), frozen(renamed)


def _packed_cut(rule: PartRule, rows: pa.Table, tables: _Tables) -> tuple[Mapping[str, pa.Table], pa.Table]:
    """a split table's rows cut afresh with its small scopes packed: each scope value under ``tables.pack_below``
    bytes (all its runs) filled into a pack, in their part names' order, until the pack holds ``tables.pack_target``;
    every other scope cut as a whole change's (for a per-run table, the shared planner's parts). A pack of one scope is
    that scope's own part.

    One stable sort of the scope's part names and one run-end encoding, each scope a slice; Python objects one a scope.

    :param rule: the table's rule, split
    :ptype rule: PartRule
    :param rows: the rows
    :ptype rows: pa.Table
    :param tables: the job's tables (the pack bounds, the merges)
    :ptype tables: _Tables
    :return: the parts by name, and the packs index (each packed scope's part name and its pack)
    :rtype: tuple[Mapping[str, pa.Table], pa.Table]
    """
    if not rows.num_rows:
        return EMPTY, _INDEX.empty_table()
    scopes = parts_of_keys(rule, rows)
    order = pc.sort_indices(scopes)
    ordered = rows.take(order)
    runs = pc.run_end_encode(scopes.take(order))
    ends = runs.run_ends.to_numpy()
    values = runs.values
    own: list[pa.Table] = []
    packs: list[list[tuple[str, pa.Table]]] = []
    filling: list[tuple[str, pa.Table]] = []
    filled = 0
    start = 0
    for at, end in enumerate(ends):
        scope_rows = ordered.slice(start, int(end) - start)
        start = int(end)
        size = scope_rows.nbytes
        if size >= tables.pack_below:
            own.append(scope_rows)
            continue
        filling.append((str(values[at].as_py()), scope_rows))
        filled += size
        if filled >= tables.pack_target:
            packs.append(filling)
            filling, filled = [], 0
    if filling:
        packs.append(filling)
    parts: list[tuple[str, pa.Table]] = []
    packed_scopes: list[str] = []
    packed_into: list[str] = []
    for pack in packs:
        if len(pack) == 1:
            own.append(pack[0][1])
            continue
        name = pack_name(pack[0][0])
        parts.append((name, pa.concat_tables([scope_rows for _, scope_rows in pack])))
        packed_scopes.extend(scope for scope, _ in pack)
        packed_into.extend([name] * len(pack))
    if own:
        parts.extend(_cut(rule, pa.concat_tables(own), (), True).items())
    index = pa.Table.from_arrays(
        [pa.array(packed_scopes, pa.string()), pa.array(packed_into, pa.string())], schema=_INDEX
    )
    return frozen(sorted(parts)), index


def _misshapen(rule: PartRule, held: Collection[str]) -> bool:
    """whether a table's held parts are not the shape its rule names now (it crossed the size floor, say). A split
    table's packs are its shape at every rule but one part."""
    if not held:
        return False
    if not rule.split:
        return set(held) != {WHOLE_PART}
    own = [part for part in held if not is_pack(part)]
    # a per-run part in any name form copy_parts.tier_part writes (marked, ranged or not): a range is informative only
    tiered = [tier_scope(part) is not None for part in own]
    return WHOLE_PART in held or (bool(own) and any(tiered) != (rule.run_column is not None)) or len(set(tiered)) > 1


def _packing_due(sizes: Mapping[str, int], below: int, target: int) -> tuple[int, int, tuple[str, ...]]:
    """what packing a split table's small parts would leave: the files they are now, the files they would be, and the
    parts. A small unit is a scope value whose own parts hold under ``below`` bytes, or a pack under ``target``; they
    are filled into packs in name order as :func:`_packed_cut` fills them (a group of one stays as it is).

    :param sizes: each part of the table and its file's bytes
    :ptype sizes: Mapping[str, int]
    :param below: a scope under this is small
    :ptype below: int
    :param target: a pack is filled to this
    :ptype target: int
    :return: the files now, the files after, the parts packed
    :rtype: tuple[int, int, tuple[str, ...]]
    """
    by_scope: dict[str, list[str]] = {}
    units: list[tuple[str, int, tuple[str, ...]]] = []
    for part in sorted(sizes):
        if part == WHOLE_PART:
            continue
        if is_pack(part):
            if sizes[part] < target:
                units.append((part[len(pack_name("")) :], sizes[part], (part,)))
            continue
        by_scope.setdefault(_scope_part(part), []).append(part)
    for scope, scope_parts in by_scope.items():
        size = sum(sizes[part] for part in scope_parts)
        if size < below:
            units.append((scope, size, tuple(scope_parts)))
    units.sort()
    now = sum(len(parts) for _, _, parts in units)
    after = 0
    group: list[tuple[str, ...]] = []
    filled = 0
    for _, size, parts in units:
        group.append(parts)
        filled += size
        if filled >= target:
            after += 1 if len(group) > 1 else len(group[0])
            group, filled = [], 0
    if group:
        after += 1 if len(group) > 1 else len(group[0])
    return now, after, tuple(part for _, _, parts in units for part in parts)


# -- a part's rows (moved from reports' follower_parts) ------------------------------------------------------------


def _ascending(rows: pa.Table, key: Sequence[str]) -> bool:
    """whether rows are in key order already, each key once: a sort leaves them as they are. A pass over the key
    columns; a null in the key is never in order here (the sort places it). The writer's own comparison
    (``delta_files.in_key_order``)."""
    return in_key_order(rows, key)


def _in_key_order(rows: pa.Table, key: Sequence[str]) -> pa.Table:
    """a part's rows in its table's key order, then by every other column, as every write of the part puts them.

    **Why** (reports' replay diagnostics, 2026-11-12 and 13): a rewrite keeps a column's token only position by position
    (``shared_arrow.stamped``). A part rewritten as its kept rows then the change's rows moved every column of it,
    the static ones too, and every query reading them ran again on each vote-only change; in key order a row keeps
    its place. A key naming many rows breaks its tie by the other columns, so the same rows written again keep their
    order.
    """
    if not key or rows.num_rows < 2 or _ascending(rows, key):
        return rows
    rest = [
        field.name
        for field in rows.schema
        if field.name not in key and not pa.types.is_nested(field.type) and not pa.types.is_dictionary(field.type)
    ]
    return rows.sort_by([(column, "ascending") for column in (*key, *rest)])


def _keys_once(ordered: pa.Table, key: Sequence[str]) -> bool:
    """whether rows in key order hold each key once."""
    count = ordered.num_rows
    same: Any = None
    if count > 1:
        for column in key:
            values = ordered.column(column)
            equal = pc.equal(values.slice(1), values.slice(0, count - 1))
            same = equal if same is None else pc.and_(same, equal)
    return same is None or not pc.any(same).as_py()


def _without(held: pa.Table, rows: np.ndarray) -> pa.Table:
    """a part's rows but some, in the part's order."""
    kept = np.ones(held.num_rows, dtype=bool)
    kept[rows] = False
    return held.filter(pa.array(kept))


def _in_place(held: pa.Table, hits: np.ndarray, written: pa.Table, key: Sequence[str]) -> pa.Table | None:
    """a part's rows with each written row in the place of the held row of its key, when the change replaces held
    rows one for one; None otherwise (the caller sorts the part).

    **Why** (reports' apply profile, 2026-11-17, a laptop): sorted again, 28k-row parts cost 8 ms of a 44 ms 382-row change; a column the
    change leaves as held is the held column itself, never copied (copying the part cost ~1.6 ms a 28k-row part).
    """
    found = None
    if len(hits) == written.num_rows:
        ordered = written.take(pc.sort_indices(written, [(column, "ascending") for column in key])).combine_chunks()
        at = held.take(pa.array(hits))
        if _keys_once(ordered, key) and all(at.column(c).equals(ordered.column(c)) for c in key):
            index = np.arange(held.num_rows)
            index[hits] = held.num_rows + np.arange(len(hits))
            taken = pa.array(index)
            found = pa.Table.from_arrays(
                [
                    values
                    if at.column(i).equals(ordered.column(i))
                    else pa.concat_arrays([*values.chunks, *ordered.column(i).chunks]).take(taken)
                    for i, values in enumerate(held.columns)
                ],
                schema=held.schema,
            )
    return found


def _part_rows(
    schema: pa.Schema, held: pa.Table | None, written: pa.Table | None, key: Sequence[str], named: pa.Table | None
) -> pa.Table | None:
    """a part's rows with a change applied: its held rows but those whose keys the change names, and the rows it
    writes, in key order; written in place when the change replaces held rows one for one (:func:`_in_place`).

    :param schema: the table's columns
    :ptype schema: pa.Schema
    :param held: the part's rows as the version holds them; None for a part the change makes new
    :ptype held: pa.Table | None
    :param written: the rows the change writes to it; None for none
    :ptype written: pa.Table | None
    :param key: the table's key
    :ptype key: Sequence[str]
    :param named: the keys the change names; None for none
    :ptype named: pa.Table | None
    :return: the rows; None for a held part the change leaves as it is
    :rtype: pa.Table | None
    """
    hits = None
    if held is not None and named is not None and held.num_rows and named.num_rows:
        found = rows_named(held, named, key)
        hits = found if len(found) else None
    rows: pa.Table | None = None
    if held is not None and hits is not None and written is not None:
        rows = _in_place(held, hits, written, key)
    if rows is None and (hits is not None or written is not None or held is None):
        pieces: list[pa.Table] = []
        if held is not None:
            pieces.append(held if hits is None else _without(held, hits))
        if written is not None:
            pieces.append(written)
        rows = _in_key_order(pa.concat_tables(pieces), key) if pieces else schema.empty_table()
    return rows


# -- the apply, in the worker --------------------------------------------------------------------------------------


@dataclass(slots=True)
class _Result:
    """one job's writes into its result slot, named ``p<n>`` in the order written: local to the job, never shared.

    Each part is written stamped with its column tokens against ``base``'s same part (``shared_arrow.stamped``): a
    column the write leaves as the version held it keeps its token, every other column a fresh one.

    **Why** (reports R-1, 2026-11-25): reports' page memo (``build_memo``) runs again only the statements reading a
    column whose token moved. Written unstamped, a part held no tokens and printed as its file, so every vote-only
    change ran every statement reading the part's static columns too.
    """

    step: Any
    parts: list[tuple[str, str, str | None]]
    #: the version's files the job's writes are made from (``version_files``), each part stamped against its own
    base: Mapping[str, Any] = EMPTY
    written_bytes: int = 0
    #: each part written and its file's bytes, the last write's
    sizes: dict[tuple[str, str], int] = field(default_factory=dict)
    #: the rows held that are no part (:meth:`hold`)
    held: int = 0
    #: part files of a full put in key order as they loaded (:func:`_loaded_as_is`)
    resorted: int = 0
    #: part files of a full taken as the parts they are written as (:meth:`adopt`)
    adopted: int = 0
    #: per-run pieces taken as is with their run list read from their side file / made from their run column
    #: (:attr:`_Scanned.lists_from_side`, :attr:`_Scanned.lists_from_rows`)
    lists_from_side: int = 0
    lists_from_rows: int = 0
    #: each table's [bytes, rows, parts] written and rows brought (:meth:`bring`): keyed by table, never a row or key
    by_table: dict[str, list[int]] = field(default_factory=dict)
    #: the bytes of the rows held that are no part (:meth:`hold`), within ``written_bytes``
    held_bytes: int = 0
    #: the held parts whose rows the job's changes read (probed for their keys, or rewritten): what a change cost in
    #: reads, which routing by run index holds to the parts holding its runs (``_key_route``)
    read: int = 0
    #: each per-run table and its run column (:func:`_run_columns`): every part of it this result writes carries its
    #: run list (:meth:`write`)
    run_columns: Mapping[str, str] = EMPTY

    def bring(self, table: str, rows: int) -> None:
        """count rows the job brought to ``table`` (a change's, a full's): the rest of its rows written are carried,
        held rows copied as their part was rewritten.

        WHY (reports, 2026-12-06): a load wrote ~27 GiB into a 3.9 GiB copy and its log said one total; per table,
        brought against carried, says which tables and which cause wrote the bytes."""
        self.by_table.setdefault(table, [0, 0, 0, 0])[3] += rows

    def counts(self) -> Mapping[str, tuple[int, ...]]:
        """each table's counts so far, for :meth:`figures` ``since``."""
        return frozen((table, tuple(counted)) for table, counted in self.by_table.items())

    def figures(self, since: Mapping[str, tuple[int, ...]] = EMPTY) -> tuple[tuple[str, int, int, int, int], ...]:
        """each table written (since ``counts``): its bytes, rows written, parts written and rows carried."""
        out: list[tuple[str, int, int, int, int]] = []
        for table in sorted(self.by_table):
            was = since.get(table, (0, 0, 0, 0))
            wrote, rows, parts, brought = (now - then for now, then in zip(self.by_table[table], was, strict=True))
            if parts:
                out.append((table, wrote, rows, parts, max(rows - brought, 0)))
        return tuple(out)

    def _count(self, table: str, wrote: int, rows: int) -> None:
        counted = self.by_table.setdefault(table, [0, 0, 0, 0])
        counted[0] += wrote
        counted[1] += rows
        counted[2] += 1

    def adopt(
        self, table: str, part: str, file: str, body: pa.Buffer, digest: bytes, runs: pa.Table | None = None
    ) -> pa.Table:
        """take a full's part file, written as the store holds ``part``, as that part: its IPC bytes copied into the
        result as they are (``WriteStep.copy``), hashed as they pass and held to the digest its trailer carries. No
        row is decoded or written again, and its column tokens are the writer's (fresh for the file's own content).

        A writer's per-run piece (``runs``, its side file's run list, :func:`_side_run_list`) is written with that list
        in its footer instead: its bytes hashed and held to the digest first, then its one mapped record batch written
        under the list (``copy_parts.with_run_list``; the writer's column tokens kept). No row is decoded, cast, sorted
        or cut; each buffer is copied once from the mapped file.

        **Why rewrite the adopted bytes** (``design-copy-writes-only-what-changed.md`` 2.4, the C11 correction): the
        copy routes a state by its parts' footer run lists and refuses a part without one (:func:`_refused_listless`),
        but the writer keeps the list in the side file's footer, not the store file's: in the store file it grew the
        planner's store-byte sizes and broke three fold tests (an Arrow file holds its schema metadata twice: 1,136
        bytes a 1-run file, 49,088 a 1,000-run file, measured 2026-12-07). Copied as they are, the bytes would carry
        no list. Writing the list into the copy's own file costs the same copy of the bytes as before plus one hash
        pass over the mapped file before it (the hash was done as the bytes passed): one piece at a time, its pages
        the volume's, never the table's or a state's at once, in the apply worker.

        :param table: the table
        :ptype table: str
        :param part: the part
        :ptype part: str
        :param file: the file, for an error
        :ptype file: str
        :param body: its IPC bytes, mapped, not verified yet
        :ptype body: pyarrow.Buffer
        :param digest: the sha256 its trailer carries
        :ptype digest: bytes
        :param runs: a per-run piece's run list (its side file's footer), written into the part's footer; None copies
            the bytes as they are
        :ptype runs: pa.Table | None
        :return: the part as written, mapped back from the result
        :rtype: pa.Table
        :raises DeltaFileUnreadableError: when its bytes do not match its checksum (the job fails: nothing is kept)
        """
        step = self.step
        if not isinstance(step, WriteStep):
            raise TypeError("a part file is taken as is only by a result's write step")
        name = f"p{len(self.parts)}"
        hashed = hashlib.sha256()
        if runs is None:
            wrote = step.copy(name, body, hashed.update)
        else:
            hashed.update(memoryview(body))
        if hashed.digest() != digest:
            raise DeltaFileUnreadableError(f"{file}: its bytes do not match its checksum: the file is damaged")
        if runs is not None:
            # the mapped batch's buffers, written once under the list; nothing decoded (its pages the volume's)
            wrote = step({name: with_run_list(ipc.open_file(pa.BufferReader(body)).read_all(), runs)})
        self.written_bytes += wrote
        self.sizes[(table, part)] = wrote
        self.parts.append((table, part, name))
        self.adopted += 1
        mapped: pa.Table = step.mapped(name)
        self._count(table, wrote, mapped.num_rows)
        self.bring(table, mapped.num_rows)
        return mapped

    def write(self, table: str, part: str, rows: pa.Table) -> pa.Table:
        """write one part's rows into the result, stamped against the version's same part; a per-run table's part
        (:attr:`run_columns`, a pack aside) with its run list in its footer, made from the rows written
        (:func:`_with_runs`).

        **Why every write** (``design-copy-writes-only-what-changed.md``, the C4 correction): a part rewritten from
        mapped rows lost its list (:func:`_map` puts the table's metadata over the file's), and a state with one part
        lacking a list is refused (:func:`_refused_listless`, order C6), and routing by run range with arrival parts'
        ranges overlapping would find the wrong part. A list made from the rows written can never be another part's.

        :param table: the table
        :ptype table: str
        :param part: the part
        :ptype part: str
        :param rows: the part's rows
        :ptype rows: pa.Table
        :return: the rows as written, mapped back from the result (the store's pages, never this process's memory)
            where the step can map them, else ``rows``
        :rtype: pa.Table
        """
        name = f"p{len(self.parts)}"
        # one record batch a file: a reader maps each batch as arrays of its own, and letting a version go frees
        # every array (``_MAX_VERSION_FILES``' why); a pack's scopes, concatenated, were a batch a scope
        held = self.base.get(file_name(table, part))
        run_column = self.run_columns.get(table)
        if run_column is not None and not is_pack(part):
            rows = _with_runs(rows, run_column, None if held is None else held.path)
        wrote = self.step({name: stamped(rows.combine_chunks(), None if held is None else held.path)})
        self.written_bytes += wrote
        self.sizes[(table, part)] = wrote
        self._count(table, wrote, rows.num_rows)
        self.parts.append((table, part, name))
        if isinstance(self.step, WriteStep):
            # the part as the hooks see it: mapped, so a whole change's parts are never all held privately at once
            mapped: pa.Table = self.step.mapped(name)
            return mapped.replace_schema_metadata(rows.schema.metadata)
        return rows

    def drop(self, table: str, part: str) -> None:
        """take one part out of the version: nothing written, the part recorded as gone.

        :param table: the table
        :ptype table: str
        :param part: the part
        :ptype part: str
        """
        self.parts.append((table, part, None))

    def hold(self, rows: pa.Table) -> str:
        """write rows into the result that are no part of the version (a let-go's rows, for the job after); their
        name in the result."""
        name = f"g{self.held}"
        self.held += 1
        wrote = self.step({name: rows.combine_chunks()})
        self.held_bytes += wrote
        self.written_bytes += wrote
        return name


@dataclass(frozen=True, slots=True)
class _TableApplied:
    """one table's change as the hooks see it: its parts written (as written), the rows it deleted as they were held,
    and the scope part names it touched."""

    parts: Mapping[str, pa.Table]
    deleted_rows: pa.Table
    touched: frozenset[str]


def _touched(rule: PartRule, rows: pa.Table, keys: pa.Table | None, locator: Locator) -> frozenset[str]:
    """the scope part names a split table's change writes (``rows``) or names (``keys``); none for a table held as one
    part. One unique of each, never a Python object a row."""
    if not rule.split:
        return frozenset()
    found: set[str] = set()
    if rows.num_rows:
        found.update(pc.unique(parts_of_keys(rule, rows).drop_null()).to_pylist())
    if keys is not None and keys.num_rows:
        found.update(pc.unique(parts_of_keys(rule, keys, locator).drop_null()).to_pylist())
    return frozenset(found)


def _deleted_of(held: pa.Table, deleted: pa.Table, key: Sequence[str]) -> pa.Table | None:
    """the held rows a change's deleted keys name (one hash match, by row number); None for none."""
    if not deleted.num_rows or not held.num_rows:
        return None
    found = rows_named(held, deleted, key)
    return held.take(pa.array(found)) if len(found) else None


def _apply_table(
    tables: _Tables,
    table: str,
    change: _Settled,
    files: Mapping[str, Any],
    result: _Result,
    locators: Mapping[str, Locator] = EMPTY,
) -> _TableApplied:
    """one table's change, its parts written into the result; its parts as the change leaves them, the rows it deleted
    as they were held and the scopes it touched, for the hooks. ``locators`` names a table's locator in place of its
    file's (a per-scope reload's, over the version's).

    **Why** each part is kept as :meth:`_Result.write` maps it back, its private rows let go as it is written
    (0.96.6): kept as built, every part the change rewrote was held privately in the apply worker until the hooks
    finished, beside the same bytes in the store, so a change cost its written bytes twice. Measured in a reports load
    (2026-12-06): the worker's private peak was ~430 MiB at its base, 1,096 MiB at the median and 1,698 MiB at most
    with rows; late changes a median 1,289 MiB against 480 MiB written. Mapped, a part is the result slot's pages,
    counted once; the slot is this job's own until it publishes, so nothing sweeps it while the hooks read it (a
    failed job's slot unlinked under a map keeps its pages until the map is let go, as with every part mapped here)."""
    rule, schema = tables.rules[table], tables.schemas[table]
    key = rule.key
    held = _parts_of(files, table)
    located = _parts_of(files, f"{_LOCATED_PREFIX}{table}")
    packed = f"{_PACKED_PREFIX}{table}"
    index = _index_of(files, table) if rule.split else _INDEX.empty_table()
    locator = _locator_of(files, table, locators)
    named = change.named if change.named.num_rows else None
    written = change.rows if change.rows.num_rows else None
    result.bring(table, change.rows.num_rows)
    after: dict[str, pa.Table] = {}
    gone: list[pa.Table] = []
    touched = _touched(rule, change.rows, named, locator)
    if table in tables.whole and rule.split:
        # a whole change of a split table: cut and written a scope value at a time (_whole_by_scope)
        cut_whole, fresh_index = _whole_by_scope(tables, table, change.rows, result)
        for part in sorted(set(held) - set(cut_whole)):
            result.drop(table, part)
        _write_index(result, packed, fresh_index)
        fresh = Locator() if rule.locator is None else Locator().extended(rule, change.rows)
        _write_locator(result, table, located, Locator(), fresh, whole=True)
        return _TableApplied(cut_whole, _concat(schema, gone), touched)
    if table in tables.whole or _misshapen(rule, held):
        # the table in its rule's shape now: its rows (the change's alone, for a whole change) cut afresh, every part
        # held before dropped or rewritten
        before = None
        if held and table not in tables.whole:
            before = pa.concat_tables([_map(path, schema) for _, path in sorted(held.items())])
            result.read += len(held)
            if (found := _deleted_of(before, change.deleted, key)) is not None:
                gone.append(found)
        rows = change.rows if before is None else (_part_rows(schema, before, written, key, named) or before)
        # a per-run table's runs land in the shared planner's parts (_whole_tiers), never a part a run; small scopes
        # land in packs
        if tables.packing(table):
            cut, fresh_index = _packed_cut(rule, rows, tables)
        else:
            cut, fresh_index = _cut(rule, rows, (), True), _INDEX.empty_table()
        cut_names, pending = tuple(cut), dict(cut)  # function-local: each part's rows until it is written
        del cut
        for part in cut_names:
            # a part's private rows let go as it is written; the hooks see it mapped (:func:`_apply_table`'s why)
            after[part] = result.write(table, part, _in_key_order(pending.pop(part), key))
        for part in sorted(set(held) - set(cut_names)):
            result.drop(table, part)
        _write_index(result, packed, fresh_index)
        located_rows = rows if rule.locator is not None and rule.split else None
        fresh = Locator() if located_rows is None else Locator().extended(rule, located_rows)
        _write_locator(result, table, located, Locator(), fresh, whole=True)
        return _TableApplied(frozen(after), _concat(schema, gone), touched)
    # a held tier the change's new runs land in past copy_parts.TIER_LIMIT is renamed to cover them: its rows are
    # read under its held name, written under its new one, and the held name dropped (a state routed by range alone)
    # the change's keys found by their state's run index first (_key_route): a row whose key is found lands in the
    # part holding it; a row routed and found in no part in its state's arrival part, no held part opened for it
    keyed = None if named is None else _key_route(rule, named, held, locator, index)
    found_rows, arrival_rows = (None, None) if keyed is None else keyed.rows_of(change.rows, named, key)
    by_part, renamed = _placed(rule, change.rows, held, index, found_rows, arrival_rows, tables.publish)
    #: the index pairs of packs this change made new or cut again
    recut: list[pa.Table] = []
    if tables.packing(table):
        by_part, fresh = _new_scopes_packed(rule, by_part, held, tables)
        if fresh.num_rows:
            recut.append(fresh)
    targets = set(by_part)
    #: the held parts whose rows this change read: probed for its keys, or rewritten
    opened = set(() if keyed is None else keyed.probed)
    if keyed is not None:
        moved = {was: now for now, was in renamed.items()}
        targets |= {moved.get(part, part) for part in set(pc.unique(keyed.parts.drop_null()).to_pylist()) & set(held)}
    #: the packs this change emptied or cut again
    repacked: list[str] = []
    for part in sorted(targets):
        source = renamed.get(part, part)
        held_rows = _map(held[source], schema) if source in held else None
        if held_rows is not None:
            opened.add(source)
        if source != part:
            result.drop(table, source)
        if held_rows is not None and (found := _deleted_of(held_rows, change.deleted, key)) is not None:
            gone.append(found)
        rows = _part_rows(schema, held_rows, by_part.get(part), key, named)
        if rows is None:
            continue
        if not rows.num_rows:
            if part in held:
                result.drop(table, part)
            if is_pack(part):
                repacked.append(part)
            continue
        if is_pack(part) and tables.packing(table) and rows.nbytes >= tables.pack_target + tables.pack_below:
            # a pack outgrown: cut again as it is rewritten anyway, its big scopes to parts of their own
            cut, cut_index = _packed_cut(rule, rows, tables)
            cut_names, pending = tuple(cut), dict(cut)
            del cut
            for name in cut_names:
                after[name] = result.write(table, name, _in_key_order(pending.pop(name), key))
            if part not in cut_names:
                result.drop(table, part)
            repacked.append(part)
            recut.append(cut_index)
            continue
        after[part] = result.write(table, part, rows)
        del rows  # its private rows let go now, never beside the next part's
    result.read += len(opened)
    if repacked or recut:
        kept = index.filter(pc.invert(pc.is_in(index[_INDEX_PACK], value_set=pa.array(repacked, pa.string()))))
        _write_index(result, packed, pa.concat_tables([kept, *recut]))
    if rule.locator is not None and rule.split and written is not None:
        _write_locator(result, table, located, locator, locator.extended(rule, change.rows))
    return _TableApplied(frozen(after), _concat(schema, gone), touched)


def _scope_tiers(rule: PartRule, rows: pa.Table, row_bytes: float) -> list[tuple[str, pa.Table]] | None:
    """one scope's rows of a whole change in the tiers :func:`_whole_run_parts` gives them, each in key order, for a
    per-run table whose key runs scope, then run: the scope's rows put in key order once, each tier then a slice of
    them (its runs are a range, and key order is run order within a scope). None for any other table, which
    :func:`_cut` cuts.

    **Why** (0.96.2): a scope at a time, :func:`_cut` named every row's part as text (the scope's text, a code a
    (scope, run) pair, a name a row), hashed the names again to slice them (a take), and each part was sorted (a second
    take): a start of the night's 2,009 runs (1,024,590 rows, 51 states) ran 1.33-1.6x the table held whole against
    0.96.1's 1.08-1.31x (``test_copy_tier_bound``), the table held whole having lost its own take (:func:`_settled`'s
    rows as staged). Here the runs alone are read, as numbers, and the rows are taken once.

    :param rule: the table's rule
    :ptype rule: PartRule
    :param rows: one scope's rows (every row the same scope value)
    :ptype rows: pa.Table
    :param row_bytes: a row's bytes over the whole change (:func:`_whole_run_parts`)
    :ptype row_bytes: float
    :return: each tier's name and rows, in key order; None where :func:`_cut` cuts
    :rtype: list[tuple[str, pa.Table]] | None
    """
    scope_column, run_column, key = rule.scope_column, rule.run_column, list(rule.key)
    if not rule.split or scope_column is None or run_column is None or not rows.num_rows:
        return None
    if scope_column not in key or [column for column in key if column != scope_column][:1] != [run_column]:
        return None
    runs_column = rows[run_column]
    if runs_column.null_count:
        return None
    scope = str(parts_of_keys(rule, rows.slice(0, 1).select([scope_column]))[0].as_py())
    ordered = _in_key_order(rows, key)
    runs = np.asarray(pc.cast(ordered[run_column], pa.int64()).to_numpy(), dtype=np.int64)
    distinct, counts = np.unique(runs, return_counts=True)
    tiers = _whole_tiers(scope, distinct, counts, row_bytes)
    firsts = np.array([tier[0] for tier in tiers], dtype=np.int64)
    bounds = np.searchsorted(runs, firsts, side="left").tolist() + [len(runs)]
    if bounds[0] != 0:
        return None  # a run before the first tier: no part, as _cut refuses it
    return [
        (tier[3], ordered.slice(start, stop - start))
        for tier, start, stop in zip(tiers, bounds, bounds[1:], strict=False)
        if stop > start
    ]


#: the most bytes of a whole change's scopes taken together out of rows that interleave them (:func:`_block_end`)
_SCOPE_BLOCK_BYTES: Final[int] = 128 << 20


def _block_end(stops: np.ndarray, at: int, row_bytes: float) -> int:
    """where a take of interleaved scopes' rows beginning at scope ``at`` ends: whole scopes, up to
    :data:`_SCOPE_BLOCK_BYTES` (one scope at least), as an end in the scope-ordered rows.

    **Why** (0.96.2): a take of one scope's rows out of rows interleaving every scope reads across all of them, so a
    take a scope read the change once a scope: the night's 2,009 runs (1,024,590 rows, 51 states interleaved by run)
    cut in 169 ms against a whole cut's 88 ms, and their start passed its 1.5x of the table held whole
    (``test_copy_tier_bound``: 1.6-2.0x; 1.1-1.3x on 0.96.1). Scopes taken together a block at a time read the change
    once a block, and hold one block's rows beside a scope's, never a whole private copy.

    :param stops: each scope's end in the scope-ordered rows
    :ptype stops: np.ndarray
    :param at: the first scope of the block
    :ptype at: int
    :param row_bytes: a row's bytes
    :ptype row_bytes: float
    :return: the block's end
    :rtype: int
    """
    begin = int(stops[at - 1]) if at else 0
    rows_bound = begin + max(int(_SCOPE_BLOCK_BYTES / max(row_bytes, 1.0)), 1)
    last = max(int(np.searchsorted(stops, rows_bound, side="right")) - 1, at)
    return int(stops[last])


def _whole_by_scope(
    tables: _Tables, table: str, rows: pa.Table, result: _Result
) -> tuple[Mapping[str, pa.Table], pa.Table]:
    """a split table's whole change cut and written a scope value at a time, in its part names' order: each scope's
    rows taken out (one scope's copy), cut (for a per-run table, the shared planner's parts), each part put in key
    order, written and mapped back, then let go before the next scope. Small scopes are packed as :func:`_packed_cut`
    packs them (a pack filled to ``pack_target``, a pack of one its scope's own part), each pack written once full.

    **Why** (0.96.2, cobalt prod 2026-12-01): cut whole, a whole change held three private copies of the table at once
    in the apply worker (``_settled``'s rows, :func:`_sliced`'s re-order by part, every part's key-order sort kept for
    the hooks: 3.72 GB of a 1.10 GB, 9.0M-row table, measured 2026-12-01; 9.1 GiB sampled in prod for lsf_projections'
    2.13 GB); the pod hit its 24 GiB limit. A scope at a time the worker holds one scope's rows, a few times over
    (``test_copy_apply_peak``: 9,000,000 rows under 1 GiB of private memory).

    :param tables: the job's tables
    :ptype tables: _Tables
    :param table: the table, split
    :ptype table: str
    :param rows: the change's rows (the whole table)
    :ptype rows: pa.Table
    :param result: the job's result
    :ptype result: _Result
    :return: each part as written (mapped), and the packs index
    :rtype: tuple[Mapping[str, pa.Table], pa.Table]
    """
    rule = tables.rules[table]
    if not rows.num_rows:
        return EMPTY, _INDEX.empty_table()
    # each row's scope's part name as codes of its few distinct values, in name order: one stable sort of the codes,
    # never a string sort of every row, and the same rows of a scope in the order the change holds them
    encoded = pc.dictionary_encode(parts_of_keys(rule, rows))
    if encoded.indices.null_count:
        raise ValueError(f"{encoded.indices.null_count} rows name no part")
    names = encoded.dictionary.to_pylist()  # one a scope, never one a row
    rank = np.argsort(np.asarray(names, dtype=object), kind="stable")
    by_name = np.empty(len(rank), dtype=np.int64)
    by_name[rank] = np.arange(len(rank))
    codes = by_name[encoded.indices.to_numpy(zero_copy_only=False)]
    order = np.argsort(codes, kind="stable")
    ends = np.flatnonzero(np.diff(codes[order])) + 1
    starts = np.concatenate([[0], ends])
    stops = np.concatenate([ends, [len(order)]])
    # a row's bytes over the whole change, as a whole cut of every scope together sees them (_whole_run_parts)
    row_bytes = rows.nbytes / rows.num_rows
    packing = tables.packing(table)
    after: list[tuple[str, pa.Table]] = []
    packed_scopes: list[str] = []
    packed_into: list[str] = []
    filling: list[tuple[str, pa.Table]] = []
    filled = 0

    def own(scope_rows: pa.Table) -> None:
        tiered = _scope_tiers(rule, scope_rows, row_bytes)
        if tiered is not None:
            for part, part_rows in tiered:
                after.append((part, result.write(table, part, part_rows)))
            return
        for part, part_rows in _cut(rule, scope_rows, (), True, row_bytes).items():
            after.append((part, result.write(table, part, _in_key_order(part_rows, rule.key))))

    def pack(group: list[tuple[str, pa.Table]]) -> None:
        if len(group) == 1:
            own(group[0][1])
            return
        name = pack_name(group[0][0])
        joined = pa.concat_tables([scope_rows for _, scope_rows in group])
        after.append((name, result.write(table, name, _in_key_order(joined, rule.key))))
        packed_scopes.extend(scope for scope, _ in group)
        packed_into.extend([name] * len(group))

    block: tuple[int, int, pa.Table] | None = None  # the scopes' rows taken together last: first, end, rows
    for at, (start, stop) in enumerate(zip(starts.tolist(), stops.tolist(), strict=True)):
        scope = str(names[int(rank[codes[order[start]]])])
        first, last = int(order[start]), int(order[stop - 1])
        # a scope whose rows lie together, in order (a full's part a state, staged in order): a slice of the change's
        # own rows, never taken again
        if last - first == stop - start - 1:
            scope_rows = rows.slice(first, stop - start)
        else:
            if block is None or not block[0] <= start < block[1]:
                end = _block_end(stops, at, row_bytes)
                block = (start, end, rows.take(pa.array(order[start:end])))
            scope_rows = block[2].slice(start - block[0], stop - start)
        size = scope_rows.nbytes
        if not packing or size >= tables.pack_below:
            own(scope_rows)
            continue
        filling.append((scope, scope_rows))
        filled += size
        if filled >= tables.pack_target:
            pack(filling)
            filling, filled = [], 0
    if filling:
        pack(filling)
    index = pa.Table.from_arrays(
        [pa.array(packed_scopes, pa.string()), pa.array(packed_into, pa.string())], schema=_INDEX
    )
    return frozen(sorted(after)), index


def _concat(schema: pa.Schema, tables: Sequence[pa.Table]) -> pa.Table:
    """tables of one schema together; empty for none."""
    return pa.concat_tables(tables) if tables else schema.empty_table()


def _new_scopes_packed(
    rule: PartRule, by_part: Mapping[str, pa.Table], held: Collection[str], tables: _Tables
) -> tuple[Mapping[str, pa.Table], pa.Table]:
    """a change's rows by part with the scope values it brings new (held in no pack and no part of their own) cut as
    :func:`_packed_cut` cuts them: its small new scopes packed together in its own publish, never a file each, and no
    held part read for it. A single new scope keeps its own part (a later merge packs it with others).

    :return: the rows by part, and the new packs' index pairs
    :rtype: tuple[Mapping[str, pa.Table], pa.Table]
    """
    scopes = {_scope_part(part) for part in held if not is_pack(part)}
    new = sorted(part for part in by_part if part not in held and not is_pack(part) and _scope_part(part) not in scopes)
    if len({_scope_part(part) for part in new}) < 2:
        return by_part, _INDEX.empty_table()
    cut, index = _packed_cut(rule, pa.concat_tables([by_part[part] for part in new]), tables)
    if not index.num_rows:
        return by_part, index
    kept = [(part, rows) for part, rows in by_part.items() if part not in set(new)]
    return frozen(sorted([*kept, *cut.items()])), index


def _write_index(result: _Result, packed: str, index: pa.Table) -> None:
    """a table's packs index written, or dropped when it packs nothing (a drop of an index never held is left out)."""
    if index.num_rows:
        result.write(packed, WHOLE_PART, index.combine_chunks())
    else:
        result.drop(packed, WHOLE_PART)


def _sizes_after(files: Mapping[str, Any], table: str, result: _Result) -> Mapping[str, int]:
    """each part of ``table`` and its file's bytes as the job leaves it: the version's, then the job's writes and drops."""
    sizes = {part: files[file_name(table, part)].nbytes for part in _parts_of(files, table)}
    for written, part, name in result.parts:
        if written != table:
            continue
        if name is None:
            sizes.pop(part, None)
        else:
            sizes[part] = result.sizes[(table, part)]
    return frozen(sizes.items())


def _settled_table(tables: _Tables, table: str, pages: Sequence[tuple[str, pa.Table]], whole: bool) -> _Settled:
    """one table's pages settled: a whole change of a table split by a key column a scope at a time
    (:func:`_settled_by_scope`), every other change at once (:func:`_settled`)."""
    rule = tables.rules[table]
    schema, key = tables.schemas[table], rule.key
    instants, canonical = tables.instants.get(table, frozenset()), tables.canonical.get(table, EMPTY)
    if whole and rule.scope_column is not None and rule.scope_column in key:
        return _settled_by_scope(schema, key, rule.scope_column, pages, instants, canonical, tables.unread(table))
    return _settled(schema, key, pages, instants, canonical, tables.unread(table))


def _apply_pages(
    tables: _Tables,
    files: Mapping[str, Any],
    pages: Sequence[tuple[str, str, pa.Table]],
    result: _Result,
    locators: Mapping[str, Locator] = EMPTY,
    *,
    root: str = "",
    version: str | None = None,
    leave_out: LeaveOutHooks | None = None,
) -> tuple[Mapping[str, _Settled], Mapping[str, _TableApplied]]:
    """each table's pages settled, its computed columns computed (:class:`ColumnHooks`), and applied into the result.
    ``root`` and ``version`` name the store and the version ``files`` are, as the column hooks see them. Given
    ``leave_out`` (:class:`LeaveOutHooks`), the rows it names are not written; the changes returned hold them still.

    A table a whole change loads from a full's part files (:data:`PARTS`) is loaded as they are, a part at a time
    (:func:`_loaded_as_is`), never settled; one that cannot be (:func:`_loads_as_is`) has its files read into rows
    pages here, in the worker, and is settled as any change."""
    by_table: dict[str, list[tuple[str, pa.Table]]] = {}
    for kind, table, rows in pages:
        if table not in tables.rules:
            raise ValueError(f"a change to {table!r}, a table the copy does not hold")
        if table in tables.landed:
            raise ValueError(f"a change to {table!r}, a table its earlier jobs landed whole a state at a time")
        by_table.setdefault(table, []).append((kind, rows))
    for table in tables.whole - frozenset(tables.landed):
        by_table.setdefault(table, [])
    as_is = frozenset(table for table, table_pages in by_table.items() if _loads_as_is(tables, table, table_pages))
    adopting = isinstance(result.step, WriteStep)
    # a table whose columns the copy computes is loaded as it is only when every part is taken as the writer wrote it
    # (its computed columns in it): any other is read and settled, so they are computed
    as_is = frozenset(
        table for table in as_is if not tables.unread(table) or _all_taken(tables, table, by_table[table], adopting)
    )
    # a per-run table's pieces added to what the copy holds (a start's back fill): taken as its parts as they are when
    # each is the copy's tier, none overlaps a tier it holds and no other file of the change is of its state; the
    # change's other files (an older writer's state, by its runs' ranges) are read and settled beside them
    added: dict[str, tuple[_Scanned, list[tuple[str, pa.Table]]]] = {}  # function-local: a table's pieces and rest
    for table, table_pages in sorted(by_table.items()):
        if not (adopting and table not in as_is and _adds_as_is(tables, table, table_pages)):
            continue
        pieces, others = _split_pieces(table_pages)
        if tables.unread(table) and not _all_taken(tables, table, pieces, adopting):
            continue  # its computed columns are in no piece it cannot take as is: read and settled, so computed
        scanned = _scanned(tables, table, pieces, adopting=True)
        result.lists_from_side += scanned.lists_from_side
        result.lists_from_rows += scanned.lists_from_rows
        rest = _files_read(others)
        if _adds_apart(tables, table, scanned, files, _row_scopes(tables.rules[table], rest)):
            added[table] = (scanned, rest)
    settled = frozen(
        (
            table,
            _settled_table(
                tables, table, added[table][1] if table in added else _files_read(table_pages), table in tables.whole
            ),
        )
        for table, table_pages in sorted(by_table.items())
        if table not in as_is and (table not in added or added[table][1])
    )
    if tables.columns is not None:
        settled = _computing(tables, tables.columns, files, settled, locators, root, version)
    writing = settled if leave_out is None else _left_out(tables, leave_out, files, settled, locators, root, version)
    scans = frozen((table, _scanned(tables, table, by_table[table], adopting=adopting)) for table in sorted(as_is))
    result.lists_from_side += sum(scan.lists_from_side for scan in scans.values())
    result.lists_from_rows += sum(scan.lists_from_rows for scan in scans.values())
    loaded = frozen(
        [
            *((table, _loaded_as_is(tables, table, scans[table], files, result)) for table in sorted(as_is)),
            *((table, _landed_table(tables, table, parts, files, result)) for table, parts in tables.landed.items()),
        ]
    )
    applied = frozen(
        (table, _apply_table(tables, table, change, files, result, locators)) for table, change in writing.items()
    )
    pieced = frozen((table, _added_as_is(tables, table, scanned, result)) for table, (scanned, _) in added.items())
    after = frozen(
        [
            *((table, done) for table, done in applied.items() if table not in pieced),
            *((table, done) for table, (_, done) in loaded.items()),
            *((table, _joined_applied(applied.get(table), done)) for table, (_, done) in pieced.items()),
        ]
    )
    changes = frozen(
        [
            *((table, change) for table, change in settled.items() if table not in pieced),
            *((table, change) for table, (change, _) in loaded.items()),
            *((table, _joined_settled(settled.get(table), change)) for table, (change, _) in pieced.items()),
        ]
    )
    return changes, after


def _split_pieces(
    pages: Sequence[tuple[str, pa.Table]],
) -> tuple[list[tuple[str, pa.Table]], list[tuple[str, pa.Table]]]:
    """a change's part-file pages split into its pieces (whole files naming a tier) and its other files, each kept
    in its page's order (a flag a file, never one a row)."""
    pieces: list[tuple[str, pa.Table]] = []
    others: list[tuple[str, pa.Table]] = []
    for kind, page in pages:
        flags = pa.array(
            [
                ranges is None and part is not None and tier_scope(part) is not None
                for _file, _rows, ranges, _checked, part, _side in _part_files(page)
            ],
            pa.bool_(),
        )
        if pc.any(flags).as_py():
            pieces.append((kind, page.filter(flags)))
        if not pc.all(flags).as_py():
            others.append((kind, page.filter(pc.invert(flags))))
    return pieces, others


def _row_scopes(rule: PartRule, pages: Sequence[tuple[str, pa.Table]]) -> frozenset[str]:
    """the scope values' part names of a change's rows pages (each page's distinct values, in Arrow)."""
    found: set[str] = set()
    for _kind, rows in pages:
        if rows.num_rows:
            found.update(str(name) for name in pc.unique(parts_of_keys(rule, rows)).to_pylist())
    return frozenset(found)


def _joined_applied(settled: _TableApplied | None, pieced: _TableApplied) -> _TableApplied:
    """a table's pieces added as they are and the rest of its change settled, as one change applied to it."""
    if settled is None:
        return pieced
    return _TableApplied(
        frozen(sorted({**settled.parts, **pieced.parts}.items())),
        settled.deleted_rows,
        settled.touched | pieced.touched,
    )


def _joined_settled(settled: _Settled | None, pieced: _Settled) -> _Settled:
    """a table's pieces' rows and the rest of its change's, as the hooks see one change."""
    if settled is None:
        return pieced
    return _Settled(
        rows=pa.concat_tables([settled.rows, pieced.rows.select(settled.rows.schema.names)], promote_options="default"),
        deleted=settled.deleted,
        named=pa.concat_tables([settled.named, pieced.named], promote_options="default"),
    )


# -- a full's part files, loaded as they are (0.96.2) --------------------------------------------------------------


def _loads_as_is(tables: _Tables, table: str, pages: Sequence[tuple[str, pa.Table]]) -> bool:
    """whether a table's change loads a full's part files as they are (:func:`_loaded_as_is`): a whole change of part
    files alone, of a table split by a scope column its key holds, kept with no locator, no computed column and no key
    column respelled (an instant, a canonical text: the writer ordered the rail's spelling). Any other change reads the
    files into rows pages (:func:`_files_read`) and settles them.

    A table with computed columns loads so only when every file names the copy's part it was written as (the writer
    computed them, ``delta_fold.FoldedTable.computed``); :func:`_apply_pages` then settles it after all unless every
    file is taken as is (:func:`_store_part_file`), since a part converted here would hold them null."""
    rule = tables.rules[table]
    return (
        bool(pages)
        and all(kind == PARTS for kind, _ in pages)
        and table in tables.whole
        and rule.split
        and rule.scope_column in rule.key
        and rule.locator is None
        and (not tables.unread(table) or _names_parts(pages))
        and not tables.instants.get(table)
        and not tables.canonical.get(table)
    )


def _all_taken(tables: _Tables, table: str, pages: Sequence[tuple[str, pa.Table]], adopting: bool) -> bool:
    """whether every file of a change's part-file pages is taken as the part it names (:func:`_store_part_file`,
    from its footer alone): a table with computed columns is loaded as it is only then."""
    return adopting and all(
        ranges is None
        and part is not None
        and _store_part_file(tables, table, file, rows, part, _side_run_list(part, side, rows)) is not None
        for _, page in pages
        for file, rows, ranges, _checked, part, side in _part_files(page)
    )


def _names_parts(pages: Sequence[tuple[str, pa.Table]]) -> bool:
    """whether every file of a change's part-file pages is a whole file naming the copy's part it was written as."""
    return all(
        ranges is None and part is not None
        for _, page in pages
        for _file, _rows, ranges, _checked, part, _side in _part_files(page)
    )


def _adds_as_is(tables: _Tables, table: str, pages: Sequence[tuple[str, pa.Table]]) -> bool:
    """whether a change may add a per-run table's pieces as they are (:func:`_added_as_is`): not whole, part files
    alone, one at least a whole file naming a tier of the copy's (``volume_fulls.FullPiece``), the table cut in tiers
    with nothing located, computed, packed or respelled. From the pages alone, no file read."""
    rule = tables.rules[table]
    return (
        bool(pages)
        and table not in tables.whole
        and all(kind == PARTS for kind, _ in pages)
        and rule.split
        and rule.run_column is not None
        and rule.scope_column in rule.key
        and rule.locator is None
        and not tables.packing(table)
        and (not tables.unread(table) or _names_parts(pages))
        and not tables.instants.get(table)
        and not tables.canonical.get(table)
        and any(
            ranges is None and part is not None and tier_scope(part) is not None
            for _, page in pages
            for _file, _rows, ranges, _checked, part, _side in _part_files(page)
        )
    )


def _adds_apart(
    tables: _Tables, table: str, scanned: _Scanned, files: Mapping[str, Any], others: frozenset[str] = frozenset()
) -> bool:
    """whether every scanned piece is taken as is (its run list read from its side file's footer) and holds no run its
    state's run index holds, nor one another piece holds: then adding its file adds exactly its rows, since a run no
    part of the state lists has no held row (a key never changes runs). The check is by run list, exact, never by run
    range: a piece whose range overlaps a held part's but whose runs are new is adopted
    (``design-copy-writes-only-what-changed.md`` 2.4). A table held in another shape (_misshapen) never is: its next
    change re-cuts it. The state's index is its parts' footers alone (:func:`_run_list_at`), no row read; a held part
    with no list is refused (:func:`_refused_listless`).

    One Python object a part, never one a row or a run: the runs are Arrow and NumPy."""
    rule = tables.rules[table]
    held = _parts_of(files, table)
    if _misshapen(rule, held) or any(part.as_part is None or part.runs is None for part in scanned.parts):
        return False
    pieces: dict[str, list[np.ndarray]] = {}  # function-local: each state's pieces' runs, one entry a piece
    for part in scanned.parts:
        scope = None if part.as_part is None else tier_scope(part.as_part)
        if scope is None or part.as_part in held or scope in others or part.runs is None:
            # a state the change's other files write too would be settled over held parts that miss its pieces
            return False
        pieces.setdefault(scope, []).append(np.asarray(part.runs.column("run").to_numpy(), dtype=np.int64))
    for scope, lists in pieces.items():
        runs = np.concatenate(lists)
        if len(np.unique(runs)) != len(runs):
            return False  # two pieces share a run
        listed: list[np.ndarray] = []  # function-local: one a held part of the state
        for name, path in held.items():
            if tier_scope(name) != scope:
                continue
            held_list = _run_list_at(path)
            if held_list is None:
                raise _refused_listless(table, name)
            listed.append(np.asarray(held_list.column("run").to_numpy(), dtype=np.int64))
        if listed and np.isin(runs, np.concatenate(listed)).any():
            return False  # a run the state holds: its keys may be held, so the piece is settled, not added
    return True


def _added_as_is(tables: _Tables, table: str, scanned: _Scanned, result: _Result) -> tuple[_Settled, _TableApplied]:
    """a per-run table's pieces added as the parts they are (:func:`_adds_apart`): each file's bytes copied into the
    result as its tier, hashed as they pass; every part the copy holds kept. Why (Pace, 2026-12-02): a start's back
    fill of writer-cut pieces otherwise read, settled and re-cut every row it added.

    :return: the change as the hooks see it (its rows the pieces as written, mapped) and the table as applied
    """
    schema, key = tables.schemas[table], tables.rules[table].key
    after: list[tuple[str, pa.Table]] = []
    touched: set[str] = set()
    for part in scanned.parts:
        assert part.as_part is not None  # noqa: S101 -- _adds_apart took only these
        touched.add(_scope_part(part.as_part))
        after.append((part.as_part, result.adopt(table, part.as_part, part.file, part.body, part.digest, part.runs)))
    rows = _concat(schema, [part_rows for _, part_rows in sorted(after)])
    change = _Settled(
        rows=rows, deleted=pa.schema([schema.field(c) for c in key]).empty_table(), named=rows.select(list(key))
    )
    return change, _TableApplied(frozen(sorted(after)), schema.empty_table(), frozenset(touched))


def _part_files(page: pa.Table) -> list[tuple[str, int, _Ranges, CheckedFile | None, str | None, str | None]]:
    """a page of part files' paths, their manifests' rows, the ranges of each the change takes, each as the start's
    plan verified it, the copy's part each is written as and its side file (one Python object a file, its ranges numpy
    arrays: never one a row or a run)."""
    found: list[tuple[str, int, _Ranges, CheckedFile | None, str | None, str | None]] = []
    starts, lengths = page.column("starts").combine_chunks(), page.column("lengths").combine_chunks()
    identities = page.column("checked").to_pylist()  # one a file
    as_parts = page.column("part").to_pylist()  # one a file
    sides = page.column("side").to_pylist()  # one a file
    for at, (file, rows) in enumerate(
        zip(page.column("file").to_pylist(), page.column("rows").to_pylist(), strict=True)
    ):
        ranges: _Ranges = None
        if starts[at].is_valid:
            ranges = (
                starts.values.slice(starts.offsets[at].as_py(), len(starts[at])).to_numpy(),
                lengths.values.slice(lengths.offsets[at].as_py(), len(lengths[at])).to_numpy(),
            )
        said = identities[at]
        found.append((file, rows, ranges, None if said is None else CheckedFile(**said), as_parts[at], sides[at]))
    return found


def _part_read(
    file: str, rows: int, body: pa.Buffer | None = None, ranges: _Ranges = None, checked: CheckedFile | None = None
) -> pa.Table:
    """one part file's rows, or the ranges of them a change takes: its checksum verified (unless ``body``, its bytes
    checked already, is given, or ``checked`` says this start verified it and the file is still that one:
    ``delta_files.checked_volume_body``), mapped in place when uncompressed, decoded when zstd, its manifest's count of
    rows held to. A range is a slice of the mapped rows (no row copied), the ranges in the part's order.

    :raises FileNotFoundError: when it is not on the volume (a newer full swept it: the start looks again)
    :raises DeltaFileUnreadableError: when it is damaged
    :raises ValueError: when it holds other than the rows its manifest says, or a range is past its rows
    """
    read = part_rows_of(checked_volume_body(Path(file), checked) if body is None else body)
    if read.num_rows != rows:
        raise ValueError(f"part {file} holds {read.num_rows} rows, its manifest says {rows}")
    if ranges is None:
        return read
    starts, lengths = ranges
    if len(starts) and (int(starts.min()) < 0 or int((starts + lengths).max()) > rows):
        raise ValueError(f"part {file}: a range past its {rows} rows")
    # one slice a range (a run's rows): a Python object a run, never a row
    return pa.concat_tables(
        [read.slice(int(start), int(length)) for start, length in zip(starts, lengths, strict=True)]
        or [read.schema.empty_table()]
    )


def _files_read(pages: Sequence[tuple[str, pa.Table]]) -> list[tuple[str, pa.Table]]:
    """the pages with each page of part files read into a rows page a file, in the worker: a change that is not loaded
    as it is (a state's reload beside a keys stage, a table whose rows are computed or respelled)."""
    if all(kind != PARTS for kind, _ in pages):
        return list(pages)
    read: list[tuple[str, pa.Table]] = []
    for kind, page in pages:
        if kind != PARTS:
            read.append((kind, page))
            continue
        read.extend(
            (ROWS, _part_read(file, rows, ranges=ranges, checked=checked))
            for file, rows, ranges, checked, _part, _side in _part_files(page)
        )
    return read


@dataclass(frozen=True, slots=True)
class _ScannedPart:
    """one part file of a full as :func:`_scanned` found it."""

    file: str
    rows: int
    #: its IPC bytes, checksum verified and mapped (the volume's pages, never this process's memory)
    body: pa.Buffer
    #: its scope values' part names, in key order
    scopes: tuple[str, ...]
    #: its rows' bytes in the table's columns
    nbytes: int
    #: whether its writer wrote it in the table's key order, each key once (``delta_files.ORDERED_METADATA``)
    ordered: bool
    #: the ranges of it the change takes; None for the whole file
    ranges: _Ranges = None
    #: the rows the change takes of it: its rows, or its ranges'
    taken: int = 0
    #: the copy's part it is byte for byte (:func:`_store_part_file`): its bytes become that part, verified against
    #: ``digest`` as they are copied (``body`` is then not verified yet: no row of it is read); None to convert it
    as_part: str | None = None
    #: with ``as_part``, the sha256 its trailer carries
    digest: bytes = b""
    #: with ``as_part`` of a per-run table, the piece's run list, from its side file's footer (:func:`_side_run_list`):
    #: the adopted part carries it (:meth:`_Result.adopt`); None for any other part
    runs: pa.Table | None = None


@dataclass(frozen=True, slots=True)
class _Scanned:
    """a table's part files, each scanned once before any is written: what the cut needs of the whole table (a row's
    bytes over it and each scope's size), a part's rows at a time. No run's time is collected here: the copy's run
    lists carry their own (order C6), and the merges read the :class:`RunTimes` table from the version they merge."""

    parts: tuple[_ScannedPart, ...]
    #: per-run pieces taken as is whose run list was read from their side file's footer (:func:`_side_run_list`)
    lists_from_side: int = 0
    #: per-run pieces taken as is whose run list was made from their own run column (an older writer's piece with no
    #: list, :func:`_store_part_file`): it falls to 0 once the writer has written every piece in the newer layout
    lists_from_rows: int = 0


def _in_columns(rows: pa.Table, schema: pa.Schema) -> pa.Table:
    """a part's rows as the table's columns: selected, and cast only where a type differs (none for the writer's
    rail types, so no column is copied)."""
    rows = rows.select(schema.names)
    return rows if rows.schema.equals(schema) else rows.cast(schema)


def _side_run_list(part: str | None, side: str | None, rows: int) -> pa.Table | None:
    """a writer's per-run piece's run list, read from its side file's footer (order C11 writes it there,
    ``volume_fulls.write_state_pieces``): the mapped file's footer alone, no row and no page of rows read. None for a
    part that is no per-run piece, a piece with no side file, or a side file with no list (a piece written before C11):
    the copy then makes the list from the piece's own run column as it adopts it (:func:`_store_part_file`).

    :param part: the copy's part the piece is written as; None for none
    :ptype part: str | None
    :param side: the piece's side file, absolute; None for none
    :ptype side: str | None
    :param rows: the piece's rows, as its manifest says
    :ptype rows: int
    :return: the run list (``copy_parts.RUN_LIST_SCHEMA``), or None
    :rtype: pa.Table | None
    :raises ValueError: when the list's rows are not the piece's (a list that is not the piece's own is never adopted)
    :raises FileNotFoundError: when the side file is not on the volume
    :raises DeltaFileUnreadableError: when it carries no checksum trailer
    """
    if part is None or side is None or tier_scope(part) is None:
        return None
    body, _digest = unverified_volume_body(Path(side))
    listed = run_list_of(ipc.open_file(pa.BufferReader(body)).schema.metadata)
    if listed is None:
        return None
    counted = int(pc.sum(listed.column("rows")).as_py() or 0)
    if counted != rows:
        raise ValueError(f"piece {part!r}: its side file's run list counts {counted} rows, its manifest {rows}")
    return listed


def _store_part_file(
    tables: _Tables, table: str, file: str, rows: int, part: str, runs: pa.Table | None = None
) -> tuple[pa.Buffer, bytes, int, pa.Table | None] | None:
    """a whole part file its writer wrote as the copy's store holds ``part`` (``volume_fulls.STORE_LAYOUT``), when this
    copy holds the table so: its IPC bytes (mapped, their checksum not verified yet: they are hashed as they are
    copied, :meth:`_Result.adopt`), the digest its trailer carries, its rows' bytes and, for a per-run piece, its run
    list; None to convert it as any part.

    Judged from the file's footer and the copy's own rules alone, no row read: the table cut a part a scope value (no
    pack), the file one record batch of the manifest's rows, its columns the table's (names, order, types and nulls),
    in the table's key order, its first row's scope value naming ``part``. Why each: a part a copy cuts otherwise
    (packs) is not one file of the writer's; a file of other columns would be cast, which is a copy of them; and a
    file a copy's key order or part could not trust is never served as that part. A per-run piece (a name of any form
    ``copy_parts.tier_part`` writes) is taken with its run list: its side file's (``runs``, :func:`_side_run_list`),
    its first row's run one the list names; or, for a piece with none (an older writer's, ``volume_fulls.
    PIECES_LAYOUT``, still on prod's volume), one made from the piece's own run column. A per-run part the copy holds
    always carries its list (:func:`_refused_listless`).

    **Why make the list, not convert the piece** (owner, 2026-12-07): a start from a volume holding older pieces would
    otherwise read, cut and write every row of them again. Made here, the list costs one pass over the mapped piece's
    run column (8 bytes a row: about 280 KB for a 35,000-row piece) and a sort of it, in the apply worker, a piece at a
    time; no other column is read and no row converted. Its times are ``-inf``, as the copy's own lists'
    (:func:`_with_runs`). Exact: the list is the piece's own runs, its rows each run's count.

    :raises DeltaFileUnreadableError: when it carries no checksum trailer
    :raises FileNotFoundError: when it is not on the volume
    """
    rule, schema = tables.rules[table], tables.schemas[table]
    scope = tier_scope(part)
    # a per-run state's piece only into a table the copy holds per run, a state's part only into one it holds a part a
    # state: a part of another shape would be re-cut by the next change (_misshapen)
    if not rule.split or (rule.run_column is None) != (scope is None) or tables.packing(table):
        return None
    body, digest = unverified_volume_body(Path(file))
    try:
        reader = ipc.open_file(pa.BufferReader(body))
        said = (reader.schema.metadata or {}).get(ORDERED_METADATA)
        batch = reader.get_batch(0) if reader.num_record_batches == 1 else None  # the mapped file's buffers
    except pa.ArrowInvalid:
        # NOSILENT: a footer that does not read is converted as any part, whose checksum is verified first: a damaged
        # file then fails the load as unreadable
        return None
    if (
        batch is None
        or not reader.schema.equals(schema)
        or said is None
        or tuple(json.loads(said)) != tuple(rule.key)
        or batch.num_rows != rows
        or not rows
    ):
        return None
    # its first row alone is read (the writer held every row to one scope value, and a piece to its run list)
    first = pa.Table.from_batches([batch.slice(0, 1)])
    if str(parts_of_keys(rule, first)[0].as_py()) != (part if scope is None else scope):
        return None
    if scope is None or rule.run_column is None:
        return body, digest, int(batch.nbytes), None
    if runs is None:
        # the piece's own runs: its run column alone, mapped (no other column's pages read), one sort
        runs = run_list(pa.Table.from_batches([batch]).select([rule.run_column]), rule.run_column, None)
    elif not pc.any(pc.equal(runs.column("run"), pc.cast(first[rule.run_column][0], pa.int64()))).as_py():
        return None
    return body, digest, int(batch.nbytes), runs


def _scanned(tables: _Tables, table: str, pages: Sequence[tuple[str, pa.Table]], *, adopting: bool = False) -> _Scanned:
    """each part file of a table's whole change checked (its checksum, its rows' count) and looked at once: its scopes,
    its bytes, and whether its writer ordered it by the table's key. Mapped, a part's columns are the volume's pages; a zstd part (an older writer's) is decoded and let go.

    With ``adopting`` (the job's result can take a file's bytes, ``WriteStep.copy``), a file written as the copy's
    store holds a part (:func:`_store_part_file`) is judged from its footer alone and taken as is by
    :func:`_loaded_as_is`; its checksum is verified as it is copied.

    :raises ValueError: when a part holds other rows than its manifest says
    """
    rule, schema = tables.rules[table], tables.schemas[table]
    found: list[_ScannedPart] = []
    from_side = from_rows = 0
    for _, page in pages:
        for file, count, ranges, checked, as_part, side in _part_files(page):
            taking = adopting and as_part is not None and ranges is None
            listed = _side_run_list(as_part, side, count) if taking and rule.run_column is not None else None
            store = _store_part_file(tables, table, file, count, as_part, listed) if taking and as_part else None
            if store is not None and as_part is not None:
                body, digest, nbytes, runs = store
                if runs is not None:
                    # counted in the apply's log: how many pieces still lack a list of the writer's (an older layout)
                    from_side, from_rows = from_side + (listed is not None), from_rows + (listed is None)
                found.append(
                    _ScannedPart(file, count, body, (as_part,), nbytes, True, None, count, as_part, digest, runs)
                )
                continue
            # once a start: a part its plan verified is hashed again only if the file is no longer that one
            body = checked_volume_body(Path(file), checked)
            read = _part_read(file, count, body, ranges)
            said = (read.schema.metadata or {}).get(ORDERED_METADATA)
            ordered = said is not None and tuple(json.loads(said)) == tuple(rule.key)
            rows = _in_columns(read, schema)
            scopes = tuple(str(name) for name in pc.unique(parts_of_keys(rule, rows)).to_pylist())
            found.append(
                _ScannedPart(file, count, body, tuple(sorted(scopes)), rows.nbytes, ordered, ranges, rows.num_rows)
            )
    first = {part.file: part.scopes[0] if part.scopes else "" for part in found}
    return _Scanned(
        parts=tuple(sorted(found, key=lambda part: first[part.file])),
        lists_from_side=from_side,
        lists_from_rows=from_rows,
    )


def _by_scope_in_order(rule: PartRule, rows: pa.Table) -> list[tuple[str, pa.Table]]:
    """a part's rows by scope value, each scope's rows in the part's order: the part itself for a part of one scope
    (a full's part is a state's), slices where each scope's rows lie together, a stable take of each otherwise (one
    part's rows, never the table's)."""
    names = parts_of_keys(rule, rows)
    names = names.combine_chunks() if isinstance(names, pa.ChunkedArray) else names
    if not len(names):
        return []
    encoded = pc.run_end_encode(names)
    values = [str(value) for value in encoded.values.to_pylist()]  # one a run of scopes, never one a row
    if len(values) == 1:
        return [(values[0], rows)]
    if len(set(values)) == len(values):
        ends = encoded.run_ends.to_numpy()
        starts = np.concatenate([[0], ends[:-1]])
        return [
            (value, rows.slice(int(start), int(end - start)))
            for value, start, end in zip(values, starts, ends, strict=True)
        ]
    return sorted(_sliced(rows, names).items())


def _cut_in_order(rule: PartRule, rows: pa.Table, row_bytes: float) -> list[tuple[str, pa.Table]]:
    """a scope's rows, in key order, cut into its parts as a whole change's are (:func:`_cut`: a tier a run range for a
    per-run table): slices where each part's rows lie together (a per-run table keyed by its run after its scope), a
    stable take of each otherwise. Either way each part's rows keep the key order they came in."""
    names = _row_parts(rule, rows, (), True, None, row_bytes)[0]
    names = names.combine_chunks() if isinstance(names, pa.ChunkedArray) else names
    encoded = pc.run_end_encode(names)
    values = [str(value) for value in encoded.values.to_pylist()]  # one a part, never one a row
    if len(set(values)) != len(values):
        return sorted(_sliced(rows, names).items())
    ends = encoded.run_ends.to_numpy()
    starts = np.concatenate([[0], ends[:-1]])
    return [
        (value, rows.slice(int(start), int(end - start)))
        for value, start, end in zip(values, starts, ends, strict=True)
    ]


def _loaded_as_is(
    tables: _Tables, table: str, scanned: _Scanned, files: Mapping[str, Any], result: _Result
) -> tuple[_Settled, _TableApplied]:
    """a whole change of a full's part files loaded as they are, a part at a time: each part mapped (an older writer's
    zstd part decoded), its key order checked, cut into its parts by slices (a tier a run range, small scopes packed as
    a whole change packs them), each written into the result, mapped back, and let go before the next part.

    **Why** (0.96.2, approach approved by Pace 2026-12-01): a full's part is final rows, each key once, in key order
    (``volume_fulls.write_full_part``); settling, re-ordering and sorting them redid the writer's work, each a private
    copy (a whole change held three copies of the table at once in 0.96.1: 3.72 GB of a 1.10 GB, 9.0M-row table). Here
    the worker holds about a part privately (``test_volume_full_load``: 9,000,000 rows of lsf_projections' shape).

    **Order is checked, never silently made.** A part its writer said is in the table's key order and is not fails the
    load: the writer broke its word, and a copy that sorted it would hide that. A part that says nothing (an older
    writer's, a delta named as the part, decision 16) is put in key order (one part's sort) and counted in the apply's
    log (``resorted``).

    :param tables: the job's tables, the runs' times read
    :ptype tables: _Tables
    :param table: the table
    :ptype table: str
    :param scanned: its part files, scanned
    :ptype scanned: _Scanned
    :param files: the version's files
    :ptype files: Mapping[str, Any]
    :param result: the job's result
    :ptype result: _Result
    :return: the change as the hooks see it (its rows the parts as written, mapped) and the table as applied
    :rtype: tuple[_Settled, _TableApplied]
    :raises ValueError: when a part its writer ordered is not in key order, or a part names a key twice
    """
    rule, schema = tables.rules[table], tables.schemas[table]
    key = rule.key
    total = sum(part.taken for part in scanned.parts)
    # a row's bytes over the whole change, as a whole cut of every scope together sees them (_whole_run_parts)
    row_bytes = sum(part.nbytes for part in scanned.parts) / max(total, 1)
    packing = tables.packing(table)
    after: list[tuple[str, pa.Table]] = []
    packed_scopes: list[str] = []
    packed_into: list[str] = []
    filling: list[tuple[str, pa.Table]] = []
    filled = 0
    touched: set[str] = set()

    def own(scope_rows: pa.Table) -> None:
        for part, part_rows in _cut_in_order(rule, scope_rows, row_bytes):
            after.append((part, result.write(table, part, part_rows)))

    def pack(group: list[tuple[str, pa.Table]]) -> None:
        if len(group) == 1:
            own(group[0][1])
            return
        name = pack_name(group[0][0])
        # small scopes (under pack_below each, pack_target together): put in key order as one, as a whole cut packs
        joined = _in_key_order(pa.concat_tables([scope_rows for _, scope_rows in group]), key)
        after.append((name, result.write(table, name, joined)))
        packed_scopes.extend(scope for scope, _ in group)
        packed_into.extend([name] * len(group))

    for scanned_part in scanned.parts:
        if scanned_part.as_part is not None:
            # written as the store holds this part: its bytes are the part, copied once and hashed as they are; no
            # row decoded, checked, cut, cast or written again (Pace, 2026-12-02)
            touched.add(_scope_part(scanned_part.as_part))
            after.append(
                (
                    scanned_part.as_part,
                    result.adopt(
                        table,
                        scanned_part.as_part,
                        scanned_part.file,
                        scanned_part.body,
                        scanned_part.digest,
                        scanned_part.runs,
                    ),
                )
            )
            continue
        rows = _in_columns(
            _part_read(scanned_part.file, scanned_part.rows, scanned_part.body, scanned_part.ranges), schema
        )
        result.bring(table, rows.num_rows)
        if rows.num_rows > 1 and not _ascending(rows, key):
            if scanned_part.ordered:
                raise ValueError(
                    f"{table}'s part {scanned_part.file} says it is in key order {list(key)} and is not: its writer "
                    "broke the order a copy loads it by; the copy never re-sorts a part silently"
                )
            rows = _in_key_order(rows, key)
            if not _keys_once(rows, key):
                raise ValueError(f"{table}'s part {scanned_part.file} names a key more than once")
            result.resorted += 1
        for scope, scope_rows in _by_scope_in_order(rule, rows):
            touched.add(scope)
            size = scope_rows.nbytes
            if not packing or size >= tables.pack_below:
                own(scope_rows)
                continue
            filling.append((scope, scope_rows))
            filled += size
            if filled >= tables.pack_target:
                pack(filling)
                filling, filled = [], 0
        del rows
    if filling:
        pack(filling)
    held = _parts_of(files, table)
    written = {part for part, _ in after}
    if table in tables.landing:
        # a state at a time (:meth:`SharedCopyBackend._land_by_state`): this part's states switch whole -- each one's
        # held parts it did not write again go with it (a tier the new cut has not) -- and every other state stays
        for part in sorted(set(held) - written):
            if _scope_part(part) in touched:
                result.drop(table, part)
    else:
        for part in sorted(set(held) - written):
            result.drop(table, part)
        index = pa.Table.from_arrays(
            [pa.array(packed_scopes, pa.string()), pa.array(packed_into, pa.string())], schema=_INDEX
        )
        _write_index(result, f"{_PACKED_PREFIX}{table}", index)
        located = _parts_of(files, f"{_LOCATED_PREFIX}{table}")
        _write_locator(result, table, located, Locator(), Locator(), whole=True)
    loaded = _concat(schema, [part_rows for _, part_rows in sorted(after)])
    change = _Settled(
        rows=loaded, deleted=pa.schema([schema.field(c) for c in key]).empty_table(), named=loaded.select(list(key))
    )
    return change, _TableApplied(frozen(sorted(after)), schema.empty_table(), frozenset(touched))


def _landed_table(
    tables: _Tables, table: str, landed: frozenset[str], files: Mapping[str, Any], result: _Result
) -> tuple[_Settled, _TableApplied]:
    """a whole change earlier jobs landed a state at a time (:meth:`SharedCopyBackend._land_by_state`), finished: the
    version holds every part they wrote, so none is written again; every other part the table holds (a state the
    full no longer has) is dropped, and its packs index and locator are written as a whole load writes them. The hooks
    see the landed parts, mapped from the version, as the change's rows (no row read into this process's memory).

    :param tables: the job's tables
    :ptype tables: _Tables
    :param table: the table
    :ptype table: str
    :param landed: the parts the earlier jobs wrote
    :ptype landed: frozenset[str]
    :param files: the version's files (the last landing's version)
    :ptype files: Mapping[str, Any]
    :param result: the job's result
    :ptype result: _Result
    :return: the change as the hooks see it and the table as applied
    :rtype: tuple[_Settled, _TableApplied]
    """
    rule, schema = tables.rules[table], tables.schemas[table]
    held = _parts_of(files, table)
    for part in sorted(set(held) - landed):
        result.drop(table, part)
    _write_index(result, f"{_PACKED_PREFIX}{table}", _INDEX.empty_table())
    located = _parts_of(files, f"{_LOCATED_PREFIX}{table}")
    _write_locator(result, table, located, Locator(), Locator(), whole=True)
    after = [(part, _map(held[part], schema)) for part in sorted(landed) if part in held]
    loaded = _concat(schema, [part_rows.select(schema.names).cast(schema) for _, part_rows in after])
    change = _Settled(
        rows=loaded,
        deleted=pa.schema([schema.field(c) for c in rule.key]).empty_table(),
        named=loaded.select(list(rule.key)),
    )
    touched = frozenset(_scope_part(part) for part in landed)
    return change, _TableApplied(frozen(after), schema.empty_table(), touched)


def _locator_of(files: Mapping[str, Any], table: str, locators: Mapping[str, Locator] = EMPTY) -> Locator:
    """a table's locator: ``locators``' (a per-scope reload's), else the version's locator parts mapped together (each
    a scope's values, so no value is in two; their pages the store's, never copied), else none."""
    if table in locators:
        return locators[table]
    located = _parts_of(files, f"{_LOCATED_PREFIX}{table}")
    if not located:
        return Locator()
    return Locator(pa.concat_tables([_map(path, _INDEX) for _, path in sorted(located.items())]))


def _write_locator(
    result: _Result, table: str, held: Collection[str], before: Locator, after: Locator, *, whole: bool = False
) -> None:
    """a split table's locator parts (:data:`_LOCATED_PREFIX`) as ``after`` places its values: with ``whole``, or over
    a locator held as one part, every scope's part written and every other held part dropped; else only the parts
    whose values moved (a value new, or placed in another scope than ``before`` placed it: its new scope's part and its
    old), each written with its scope's values or dropped when none is left (a drop of a part the version never held
    is left out of its publish). One hash lookup and a filter a part written, never a Python object a value.

    :param result: the job's result
    :ptype result: _Result
    :param table: the table
    :ptype table: str
    :param held: the locator parts the version holds
    :ptype held: Collection[str]
    :param before: the locator before the change
    :ptype before: Locator
    :param after: the locator after it
    :ptype after: Locator
    :param whole: whether every part is written afresh
    :ptype whole: bool
    """
    name = f"{_LOCATED_PREFIX}{table}"
    placed = after.located[_INDEX_PACK].combine_chunks()
    if whole or WHOLE_PART in held:
        affected = frozenset(pc.unique(placed).to_pylist()) | frozenset(held)
    else:
        values = after.located[_INDEX_SCOPE].combine_chunks()
        at = pc.index_in(values, value_set=before.located[_INDEX_SCOPE].combine_chunks())
        was = before.located[_INDEX_PACK].combine_chunks().take(at)
        moved = pc.fill_null(pc.not_equal(was, placed), True)
        affected = frozenset(pc.unique(placed.filter(moved)).to_pylist()) | frozenset(
            pc.unique(was.filter(moved).drop_null()).to_pylist()
        )
    for part in sorted(affected):
        rows = after.located.filter(pc.equal(placed, part))
        if rows.num_rows:
            result.write(name, part, rows.combine_chunks())
        else:
            result.drop(name, part)


def _held_named(tables: _Tables, table: str, keys: pa.Table, files: Mapping[str, Any], locator: Locator) -> pa.Table:
    """the rows the version holds of ``keys``: only the parts the keys' parts name mapped, each matched by one hash
    match (:func:`_deleted_of`); empty for none."""
    rule, schema = tables.rules[table], tables.schemas[table]
    held = _parts_of(files, table)
    if not keys.num_rows or not held:
        return schema.empty_table()
    index = _index_of(files, table) if rule.split else _INDEX.empty_table()
    named = _key_parts(rule, keys, held, locator, index)
    found: list[pa.Table] = []
    for part in sorted(set(pc.unique(named.drop_null()).to_pylist()) & set(held)):
        if (rows := _deleted_of(_map(held[part], schema), keys, rule.key)) is not None:
            found.append(rows)
    return _concat(schema, found)


def _computing(
    tables: _Tables,
    hooks: ColumnHooks,
    files: Mapping[str, Any],
    settled: Mapping[str, _Settled],
    locators: Mapping[str, Locator],
    root: str,
    version: str | None,
) -> Mapping[str, _Settled]:
    """each settled change to a table the hooks compute columns of, with them computed (:class:`ColumnHooks`): the
    change's rows as the hooks give them back, and the held rows whose value moved upserted with them."""
    computed = hooks.computed
    done: list[tuple[str, _Settled]] = []
    for table, change in settled.items():
        if table not in computed or not change.named.num_rows:
            done.append((table, change))
            continue
        rule, schema = tables.rules[table], tables.schemas[table]
        whole = table in tables.whole
        locator = _locator_of(files, table, locators)
        named = change.named if change.named.num_rows else None
        gone = schema.empty_table() if whole else _held_named(tables, table, change.deleted, files, locator)
        view = AppliedTables(
            root=root,
            version=version,
            rows=frozen([(table, change.rows)]),
            deleted=frozen([(table, change.deleted)]),
            parts=EMPTY,
            deleted_rows=frozen([(table, gone)] if gone.num_rows else []),
            whole=frozenset([table]) if whole else frozenset(),
            touched=_touched(rule, change.rows, named, locator),
            files=files,
            rules=tables.rules,
            schemas=tables.schemas,
        )
        done.append((table, _with_computed(table, schema, rule.key, change, hooks.compute(table, view))))
    return frozen(done)


def _left_out(
    tables: _Tables,
    hooks: LeaveOutHooks,
    files: Mapping[str, Any],
    settled: Mapping[str, _Settled],
    locators: Mapping[str, Locator],
    root: str,
    version: str | None,
) -> Mapping[str, _Settled]:
    """each settled change without the rows the hooks leave out (:class:`LeaveOutHooks`), the version before the change
    seen. A row left out is dropped from the change's rows; its key stays named, so a held row of it goes as the write
    and its let-go would leave it. Arrow alone: one hash match a table named.

    :raises ValueError: for rows of a table the change does not write, or not matched on its key
    """
    if not any(change.rows.num_rows for change in settled.values()):
        return settled
    touched: set[str] = set()
    for table, change in settled.items():
        named = change.named if change.named.num_rows else None
        touched |= _touched(tables.rules[table], change.rows, named, _locator_of(files, table, locators))
    view = AppliedTables(
        root=root,
        version=version,
        rows=frozen((table, change.rows) for table, change in settled.items()),
        deleted=frozen((table, change.deleted) for table, change in settled.items()),
        parts=EMPTY,
        whole=tables.whole,
        touched=frozenset(touched),
        files=files,
        rules=tables.rules,
        schemas=tables.schemas,
    )
    began = time.monotonic()
    named_out = hooks.leave_out(view)
    if not named_out:
        return settled
    out: dict[str, list[pa.Table]] = {}  # function-local: each table's rows left out, Arrow
    for gone in named_out:
        if gone.table not in settled:
            raise ValueError(f"rows left out of {gone.table!r}, a table the change does not write")
        key = list(tables.rules[gone.table].key)
        if sorted(gone.rows.column_names) != sorted(key):
            raise ValueError(
                f"rows left out of {gone.table} are matched on its key {key}, not {gone.rows.column_names}"
            )
        out.setdefault(gone.table, []).append(gone.rows)
    left: dict[str, int] = {}  # function-local: rows left out a table, for the line
    done: list[tuple[str, _Settled]] = []
    for table, change in settled.items():
        if table not in out or not change.rows.num_rows:
            done.append((table, change))
            continue
        key = list(tables.rules[table].key)
        keep = np.ones(change.rows.num_rows, dtype=np.bool_)
        for gone_rows in out[table]:
            keep[rows_named(change.rows, gone_rows, key)] = False
        if keep.all():
            done.append((table, change))
            continue
        left[table] = int(change.rows.num_rows - int(keep.sum()))
        done.append((table, replace(change, rows=change.rows.filter(pa.array(keep)))))
    log.info(
        "a change's rows its hooks would let go at once were left out of its write",
        extra={
            "extra_data": {
                "version": version,
                "left_out": dict(sorted(left.items())),
                "seconds": round(time.monotonic() - began, 3),
            }
        },
    )
    return frozen(done)


def _with_computed(
    table: str, schema: pa.Schema, key: Sequence[str], change: _Settled, computed: ComputedRows
) -> _Settled:
    """a settled change with its rows as the column hooks computed them, and the held rows they computed again
    upserted beside them.

    :raises ValueError: for rows that are not the change's one for one in its order, or held rows naming a key the
        change writes or deletes
    """
    rows = computed.rows.select(schema.names).cast(schema)
    if rows.num_rows != change.rows.num_rows or not rows.select(list(key)).equals(change.rows.select(list(key))):
        raise ValueError(f"{table}'s computed columns must give back the change's rows one for one, in their order")
    held = computed.held
    if held is None or not held.num_rows:
        return replace(change, rows=rows)
    held = held.select(schema.names).cast(schema)
    held = held.take(pa.array(last_rows(held, key)))
    if len(rows_named(held, change.named, key)):
        raise ValueError(f"{table}'s computed columns give back held rows of keys the change writes or deletes")
    return _Settled(
        rows=pa.concat_tables([rows, held]),
        deleted=change.deleted,
        named=pa.concat_tables([change.named, held.select(list(key))]),
    )


# -- the runs' times a merge policy sees ---------------------------------------------------------------------------


def _run_times(files: Mapping[str, Any], spec: RunTimes | None) -> Mapping[str, pa.Table] | None:
    """each scope's held runs as a version's :class:`RunTimes` table holds them, by the scope's part name; None for no
    such table named. Its parts mapped, the columns read in Arrow."""
    if spec is None:
        return None
    held = _parts_of(files, spec.table)
    if not held:
        return EMPTY
    columns = [spec.scope_column, spec.run_column, spec.time_column]
    if spec.model_column is not None:
        columns.append(spec.model_column)
    return _runs_by_scope(pa.concat_tables([_map(path).select(columns) for _, path in sorted(held.items())]), spec)


def _runs_by_scope(rows: pa.Table, spec: RunTimes) -> Mapping[str, pa.Table]:
    """rows of a :class:`RunTimes` table as each scope's runs (:data:`RUNS_SCHEMA`): a run once, its newest time and
    that row's model, by run. One sort and one run-end encoding; a Python object a scope, never a run or a row."""
    if not rows.num_rows:
        return EMPTY
    scoping = PartRule(spec.table, (spec.scope_column,), scope_column=spec.scope_column)
    model = (
        pc.cast(rows[spec.model_column], pa.string())
        if spec.model_column is not None
        else pa.nulls(rows.num_rows, pa.string())
    )
    runs = pa.table(
        {
            "scope": parts_of_keys(scoping, rows),
            "run": pc.cast(rows[spec.run_column], pa.int64()),
            "at": instant_seconds(rows[spec.time_column]),
            "model": model,
        }
    )
    runs = runs.filter(pc.and_(pc.and_(pc.is_valid(runs["scope"]), pc.is_valid(runs["run"])), pc.is_valid(runs["at"])))
    if not runs.num_rows:
        return EMPTY
    ordered = runs.sort_by([("scope", "ascending"), ("run", "ascending"), ("at", "ascending")])
    newest = ordered.take(pa.array(last_rows(ordered, ["scope", "run"]))).combine_chunks()
    encoded = pc.run_end_encode(newest["scope"].combine_chunks())
    ends = encoded.run_ends.to_numpy()
    values = encoded.values
    found: list[tuple[str, pa.Table]] = []
    start = 0
    for at, end in enumerate(ends):
        scope_runs = newest.slice(start, int(end) - start).select(RUNS_SCHEMA.names).cast(RUNS_SCHEMA)
        found.append((str(values[at].as_py()), scope_runs))
        start = int(end)
    return frozen(found)


#: a part's runs as :func:`part_runs_job` finds them: each run once, in the part's order, with its newest time
#: (seconds since the epoch; -inf for none), its first row and its rows in the part, and whether it holds some key's
#: newest row (the key without its run column, by the rows' time)
PART_RUNS_SCHEMA: Final = pa.schema(
    [
        pa.field("run", pa.int64(), nullable=False),
        pa.field("at", pa.float64(), nullable=False),
        pa.field("start", pa.int64(), nullable=False),
        pa.field("length", pa.int64(), nullable=False),
        pa.field("newest", pa.bool_(), nullable=False),
    ]
)


def part_runs_job(
    file: str, rows: int, key: tuple[str, ...], run_column: str, time_column: str, *newest_by: str
) -> tuple[tuple[int, int, int, int, int, bytes] | None, bytes | None]:
    """a per-run table's part's runs (:data:`PART_RUNS_SCHEMA`), as Arrow IPC stream bytes, in the copy's worker
    process: what a start from the volume plans its steps by (``volume_fulls.VolumeFulls.stage``). The part mapped
    (its checksum verified), only its key and time columns read; a Python object a run at most, never a row. With them,
    the part as it was verified (``delta_files.CheckedFile.as_plain``: a job answers plain data): the plan carries it to
    every step's page, so the start
    hashes each part once, here, and a step re-verifies a file only when it is no longer this one.

    A run's rows are one range of the part when its writer ordered it by a key whose run column follows its scope
    column (``volume_fulls.write_full_part``). A run's time is its rows' newest; a run is ``newest`` when one of its
    rows is its group's newest (the key without the run column, with ``newest_by``: ``copy_parts.newest_runs``), ties
    all newest, so the runs flagged hold every group's newest row: what a reader of each group's newest sees in full.

    :param file: the part's file, absolute
    :ptype file: str
    :param rows: the rows its manifest says it holds
    :ptype rows: int
    :param key: the table's key columns
    :ptype key: tuple[str, ...]
    :param run_column: its run column (a key column)
    :ptype run_column: str
    :param time_column: its column of the run's time
    :ptype time_column: str
    :param newest_by: columns besides the key each value of which keeps its own newest run
        (``FollowedTable.runs[2:]``)
    :ptype newest_by: str
    :return: the part as verified (None when it changed while it was read), and the runs (None when a run's rows are
        not one range of the part: it is then loaded whole)
    :rtype: tuple[tuple[int, int, int, int, int, bytes] | None, bytes | None]
    :raises FileNotFoundError: when it is not on the volume
    :raises DeltaFileUnreadableError: when it is damaged
    :raises ValueError: when it holds other than the rows its manifest says
    """
    body, identity = checked_volume_file(Path(file))
    checked = None if identity is None else identity.as_plain()
    read = _part_read(file, rows, body)
    sink = pa.BufferOutputStream()
    if not read.num_rows:
        with ipc.new_stream(sink, PART_RUNS_SCHEMA) as writer:
            writer.write_table(PART_RUNS_SCHEMA.empty_table())
        return checked, bytes(sink.getvalue())
    runs = pc.cast(read.column(run_column).combine_chunks(), pa.int64())
    encoded = pc.run_end_encode(runs)
    values = encoded.values
    if len(pc.unique(values)) != len(values):
        return checked, None
    ends = encoded.run_ends.to_numpy().astype(np.int64)
    starts = np.concatenate([[0], ends[:-1]]).astype(np.int64)
    at = pc.fill_null(instant_seconds(read.column(time_column)), -np.inf)
    holding = newest_runs(
        read.set_column(read.schema.get_field_index(run_column), run_column, runs), key, run_column, at, newest_by
    )
    # each run's newest time over its one range of rows (each run is one range: checked above), in ``values``' order,
    # never an Acero ``group_by`` (a plan run can answer a null table: threetears.core.arrow_keys). ``fmax`` passes
    # over a NaN as Acero's ``max`` does; ``at`` holds no null (filled with -inf)
    times = np.fmax.reduceat(np.asarray(at.to_numpy(zero_copy_only=False), dtype=np.float64), starts)
    found = pa.table(
        {
            "run": values,
            "at": pa.array(times, pa.float64()),
            "start": pa.array(starts),
            "length": pa.array(ends - starts),
            "newest": pc.is_in(values, value_set=holding),
        }
    ).cast(PART_RUNS_SCHEMA)
    with ipc.new_stream(sink, PART_RUNS_SCHEMA) as writer:
        writer.write_table(found)
    return checked, bytes(sink.getvalue())


# -- what a product's hooks let go ---------------------------------------------------------------------------------


def _derived(value: Sequence[ChangePage] | DerivedPages) -> DerivedPages:
    """a hook's answer as :class:`DerivedPages`: a plain sequence of pages is its pages alone."""
    return value if isinstance(value, DerivedPages) else DerivedPages(pages=tuple(value))


def _let_go_by_table(tables: _Tables, let_go: Sequence[LetGoRows]) -> tuple[tuple[str, pa.Table], ...]:
    """a hook's let-go rows, each table's together (one set of columns a table), each a table the copy holds and
    columns of it.

    :raises ValueError: for a table the copy does not hold, a column it does not hold, or one table's rows naming
        different columns
    """
    by_table: dict[str, list[pa.Table]] = {}
    for gone in let_go:
        if gone.table not in tables.rules:
            raise ValueError(f"rows let go of {gone.table!r}, a table the copy does not hold")
        stray = sorted(set(gone.rows.column_names) - set(tables.schemas[gone.table].names))
        if stray or not gone.rows.column_names:
            raise ValueError(f"rows let go of {gone.table} are matched on its columns, not {stray or 'none'}")
        if gone.rows.num_rows:
            by_table.setdefault(gone.table, []).append(gone.rows)
    found: list[tuple[str, pa.Table]] = []
    for table, pieces in sorted(by_table.items()):
        names = pieces[0].column_names
        if any(piece.column_names != names for piece in pieces):
            raise ValueError(f"rows let go of {table} name one set of columns")
        schema = pa.schema([tables.schemas[table].field(column) for column in names])
        found.append((table, pa.concat_tables([piece.cast(schema) for piece in pieces]).combine_chunks()))
    return tuple(found)


def _let_go_parts(
    rule: PartRule, gone: pa.Table, held: Mapping[str, Path], files: Mapping[str, Any], table: str
) -> frozenset[str]:
    """the held parts a table's let-go rows may match (:class:`LetGoRows`): by their scope column (and run, a per-run
    table's), else their locator, a packed scope's pack among them; every part when they name no scope. A split
    table's one part (it crossed the floor and is re-cut by its next change, as :meth:`AppliedTables.table` reads it)
    holds every scope's rows: always among them while it is held.

    Why: a replica rebuilt from L3 holds each table its whole read wrote as one part, and its whole settle's let-go of
    a split table's runs matched no part, keeping every run it let go (reports R-2, 2026-11-25)."""
    if not rule.split:
        return frozenset(held) & {WHOLE_PART}
    return _let_go_split_parts(rule, gone, held, files, table) | (frozenset(held) & {WHOLE_PART})


def _let_go_split_parts(
    rule: PartRule, gone: pa.Table, held: Mapping[str, Path], files: Mapping[str, Any], table: str
) -> frozenset[str]:
    """:func:`_let_go_parts` for a split table's cut parts: by scope column, else locator, a packed scope's pack among
    them; every part when the rows name no scope. Rows naming the run column too (a per-run table's) find their parts
    by their states' run index (:func:`_parts_naming_runs`, ``design-copy-writes-only-what-changed.md`` 2.7, order
    C7): only the parts whose footer lists name a let-go run of their state are mapped and matched.

    **Why by run list, never by run range** (run 16, 2026-12-07): since order C5 a new run, and a key of a held run no
    part holds, lands in an arrival part whose range overlaps the state's other parts. The let-go found a run's part
    as the one tier whose range covered it, so a run held both in a range-named part and in an arrival part kept the
    rows of the part it did not find, past their retention; and when the run sat elsewhere the covering part was
    mapped and matched for nothing."""
    columns = set(gone.column_names)
    scopes: pa.Array | None = None
    if rule.scope_column in columns:
        scopes = parts_of_keys(rule, gone)
    elif rule.locator is not None and rule.locator in columns:
        scopes = parts_of_keys(rule, gone.select([rule.locator]), _locator_of(files, table))
    if scopes is None:
        return frozenset(held)
    index = _index_of(files, table)
    named = frozenset(pc.unique(scopes.drop_null()).to_pylist())  # one a state
    packs = index.filter(pc.is_in(index[_INDEX_SCOPE], value_set=pa.array(sorted(named), pa.string())))
    packed = frozenset(packs[_INDEX_PACK].to_pylist())  # one a pack
    if rule.run_column is not None and rule.run_column in columns:
        # a packed scope's rows are in its pack, whatever their run: the pack is matched, never routed by run
        unpacked = pc.invert(pc.fill_null(pc.is_in(scopes, value_set=packs[_INDEX_SCOPE].combine_chunks()), False))
        runs = gone[rule.run_column].combine_chunks()
        own = _parts_naming_runs(rule, held, scopes.filter(unpacked), runs.filter(unpacked))
        return (own | packed) & frozenset(held)
    own = frozenset(part for part in held if not is_pack(part) and _scope_part(part) in named)
    return (own | packed) & frozenset(held)


def _let_go_table(tables: _Tables, table: str, gone: pa.Table, files: Mapping[str, Any], result: _Result) -> int:
    """one table's let-go rows let go into the result (:class:`LetGoRows`): each part they may match mapped and
    matched by its columns (``arrow_keys.rows_named``, a null equal to a null), rewritten without the matched rows in
    its order, or dropped when every row of it matched (a pack's index then without it). Returns the rows lost."""
    rule, schema = tables.rules[table], tables.schemas[table]
    held = _parts_of(files, table)
    if not held or not gone.num_rows:
        return 0
    gone = _respelled(gone, tables.instants.get(table, frozenset()), tables.canonical.get(table, EMPTY))
    columns = gone.column_names
    gone = gone.cast(pa.schema([schema.field(column) for column in columns]))
    lost = 0
    emptied: list[str] = []
    for part in sorted(_let_go_parts(rule, gone, held, files, table)):
        rows = _map(held[part], schema)
        result.read += 1
        hits = rows_named(rows, gone, columns)
        if not len(hits):
            continue
        lost += len(hits)
        if len(hits) == rows.num_rows:
            result.drop(table, part)
            if is_pack(part):
                emptied.append(part)
        else:
            result.write(table, part, _without(rows, hits))
    if emptied:
        index = _index_of(files, table)
        kept = index.filter(pc.invert(pc.is_in(index[_INDEX_PACK], value_set=pa.array(emptied, pa.string()))))
        _write_index(result, f"{_PACKED_PREFIX}{table}", kept)
    return lost


def _let_go(
    tables: _Tables, files: Mapping[str, Any], let_go: Sequence[tuple[str, pa.Table]], result: _Result
) -> tuple[tuple[str, int], ...]:
    """each table's let-go rows let go into the result; each table's rows lost."""
    lost = ((table, _let_go_table(tables, table, gone, files, result)) for table, gone in let_go)
    return tuple((table, count) for table, count in lost if count)


def _tables_of(plan: ApplyPlan) -> _Tables:
    """a job's tables, made in the worker from its plan's pairs."""
    return _Tables(
        schemas=frozen(plan.schemas),
        rules=frozen(plan.rules),
        whole=plan.whole,
        merges=plan.merges,
        instants=frozen(plan.instants),
        pack_below=plan.pack_below,
        pack_target=plan.pack_target,
        unpacked=plan.unpacked,
        canonical=frozen((table, frozen(columns)) for table, columns in plan.canonical),
        run_times=plan.run_times,
        columns=plan.columns,
        landing=plan.landing,
        landed=frozen(plan.landed),
        publish=plan.publish,
    )


def _pack_due(tables: _Tables, files: Mapping[str, Any], result: _Result) -> bool:
    """whether a job's writes leave a split table's small parts due a packing."""
    touched = sorted({table for table, _, _ in result.parts if table in tables.rules and tables.packing(table)})
    due = False
    for table in touched:
        now, packed, _ = _packing_due(_sizes_after(files, table, result), tables.pack_below, tables.pack_target)
        due = due or packed < now
    return due


def _let_go_job(context: JobContext, plan: _LetGoPlan) -> _Outcome:
    """what a change's hooks let go (:class:`DerivedPages`'s ``let_go``), let go from the change's published version
    (``context.version``) into the job's result: only the parts the rows may match read, those they match rewritten
    or dropped. The rows are mapped from the change's result, where :func:`apply_job` held them.

    :param context: the change's version and the job's result slot
    :ptype context: JobContext
    :param plan: the tables, and each table's let-go rows' file
    :ptype plan: _LetGoPlan
    :return: each part written or dropped, the rows lost by table
    :rtype: _Outcome
    """
    if context.version is None or not isinstance(context.result, (PiecedSlot, SegmentSlot)):
        raise ValueError("a let-go reads a version and writes into a result slot")
    files = version_files(plan.root, context.version.name)
    tables = _Tables(
        schemas=frozen(plan.schemas),
        rules=frozen(plan.rules),
        whole=frozenset(),
        instants=frozen(plan.instants),
        canonical=frozen((table, frozen(columns)) for table, columns in plan.canonical),
        pack_below=plan.pack_below,
        pack_target=plan.pack_target,
    )
    with context.result.writing() as step:
        result = _Result(step, [], files, run_columns=_run_columns(tables.rules))
        lost = _let_go(tables, files, [(table, _map(Path(path))) for table, path in plan.let_go], result)
        due = _pack_due(tables, files, result)
    parts, _ = _settled_parts(files, (), result.parts)
    return _Outcome(
        parts=parts,
        rows=0,
        written_bytes=result.written_bytes,
        worker=os.getpid(),
        pack_due=due,
        lost=lost,
        tables=result.figures(),
        read=result.read,
    )


def _settle_whole_job(context: JobContext, plan: ApplyPlan) -> _Outcome:
    """the whole copy settled in the apply worker (:meth:`SharedCopyBackend.settle_whole`): the hooks'
    ``derive_whole`` reads every scope of the current version in place (:class:`AppliedTables` with ``touched``
    None), its derived pages are applied into the job's result, and what it lets go into the same result: one
    publish, nothing reading the derived rows before their let-go.

    :param context: the current version and the job's result slot
    :ptype context: JobContext
    :param plan: the tables and the hooks (:class:`WholeHooks`)
    :ptype plan: ApplyPlan
    :return: each part written or dropped, the derived rows, the rows lost by table
    :rtype: _Outcome
    :raises ValueError: for hooks with no ``derive_whole``, or a whole settle deriving rows of a table it lets go of
    """
    hooks = plan.hooks
    if not isinstance(hooks, WholeHooks):
        raise ValueError("a whole settle needs hooks with derive_whole (WholeHooks)")
    if context.version is None or not isinstance(context.result, (PiecedSlot, SegmentSlot)):
        raise ValueError("a whole settle reads a version and writes into a result slot")
    version = context.version.name
    files = version_files(plan.root, version)
    tables = replace(_tables_of(plan), whole=frozenset())
    with context.result.writing() as step:
        result = _Result(step, [], files, run_columns=_run_columns(tables.rules))
        applied = AppliedTables(
            root=plan.root,
            version=version,
            rows=EMPTY,
            deleted=EMPTY,
            parts=EMPTY,
            touched=None,
            files=files,
            rules=tables.rules,
            schemas=tables.schemas,
        )
        derived = whole_read(
            hooks.derive_whole(applied),
            kind="cold_start",
            reason="a start not wholly from a checkpoint (a first start, one at another schema digest, or the delta-files volume's fulls) derives every scope of the pod's own copy once, reading no L3",
            ruling="Pace 2026-11-26: a pod start from the delta-files volume may rebuild the derived tables whole at every start, a CPU pass over the pod's own copy with no L3 read, counted as a cold start",
            proof="packages/core/tests/unit/collections/test_copy_stages.py::test_the_whole_settle_job_runs_once_at_a_start_not_wholly_from_a_checkpoint_never_on_a_pass",
            speed="packages/core/tests/unit/collections/test_copy_settle_hooks.py::test_a_whole_settle_of_100k_rows_keeps_its_budget",
        )
        let_go = _let_go_by_table(tables, derived.let_go)
        written = {page.table for page in derived.pages} | set(derived.whole)
        both = sorted(written & {table for table, _ in let_go})
        if both:
            raise ValueError(f"a whole settle derives rows of tables it lets go of: {both}")
        settled, _ = _apply_pages(
            replace(tables, whole=frozenset(derived.whole)),
            files,
            [(page.kind, page.table, page.rows) for page in derived.pages],
            result,
            root=plan.root,
            version=version,
        )
        lost = _let_go(tables, files, let_go, result)
        due = _pack_due(tables, files, result)
    parts, _ = _settled_parts(files, (), result.parts)
    return _Outcome(
        parts=parts,
        rows=sum(change.rows.num_rows for change in settled.values()),
        written_bytes=result.written_bytes,
        worker=os.getpid(),
        pack_due=due,
        lost=lost,
    )


def _as_staged(
    pages: Sequence[tuple[str, str, pa.Table]], places: Sequence[tuple[tuple[int, int], ...]]
) -> list[tuple[str, str, pa.Table]]:
    """the pages as their change staged them: each run of neighbouring pages with places (:attr:`ChangePage.places`)
    sliced back into its places (zero-copy) and put in place order; every other page where it stands.

    :param pages: each handed page's kind, table and rows, in order
    :ptype pages: Sequence[tuple[str, str, pa.Table]]
    :param places: each page's places, in the same order
    :ptype places: Sequence[tuple[tuple[int, int], ...]]
    :return: the pages, in order
    :rtype: list[tuple[str, str, pa.Table]]
    """
    ordered: list[tuple[str, str, pa.Table]] = []
    run: list[tuple[int, str, str, pa.Table]] = []
    for (kind, table, rows), held in zip(pages, places, strict=True):
        if not held:
            ordered.extend((kind, table, sliced) for _place, kind, table, sliced in sorted(run, key=_place_of))
            run = []
            ordered.append((kind, table, rows))
            continue
        offset = 0
        for place, count in held:
            run.append((place, kind, table, rows.slice(offset, count)))
            offset += count
    ordered.extend((kind, table, sliced) for _place, kind, table, sliced in sorted(run, key=_place_of))
    return ordered


def _place_of(placed: tuple[int, str, str, pa.Table]) -> int:
    return placed[0]


def _by_table(figures: Sequence[tuple[str, int, int, int, int]]) -> dict[str, dict[str, int]]:
    """a job's per-table figures (:meth:`_Result.figures`) as a log field: a table, a few dozen at most."""
    return {
        table: {"bytes": wrote, "rows_written": rows, "parts": parts, "rows_carried": carried}
        for table, wrote, rows, parts, carried in figures
    }


def _log_let_go(version: str, outcome: _Outcome) -> None:
    """a change's let-go job's writes (published as the version after ``version``), per table.

    WHY (reports, 2026-12-06): a let-go rewrites each part its rows sit in, every other row of it carried; the change's
    line timed it and no line said what it wrote."""
    log.info(
        "a change's let-go written",
        extra={
            "extra_data": {
                "after_version": version,
                "written_bytes": outcome.written_bytes,
                "parts": len(outcome.parts),
                # held parts the let-go mapped and matched (order C7: only those whose run lists name a let-go run)
                "parts_read": outcome.read,
                "rows_lost": dict(outcome.lost),
                "written_by_table": _by_table(outcome.tables),
            }
        },
    )


def apply_job(context: JobContext, plan: ApplyPlan) -> _Outcome:
    """a change applied in the apply worker (:class:`SharedCopyBackend`): its pages mapped from the hand-off, the
    version it applies to mapped, and each part it rewrites written into the job's result, then the hooks' derived
    tables into the same result. A reload's publish (``plan.reloads``) first puts each reloaded table's staged parts in
    place of the version's (:func:`_reloaded`), and its pages (the changes applied since the reload was given) apply
    over them.

    :param context: the job's version (None for the first change), its pages (``p<n>``) and its result slot
    :ptype context: JobContext
    :param plan: the tables' schemas and rules, the pages' kinds and tables, the tables replaced whole, the hooks
    :ptype plan: ApplyPlan
    :return: each part written or dropped, the rows upserted, the bytes written, this process
    :rtype: _Outcome
    """
    version = None if context.version is None else context.version.name
    base: Mapping[str, Any] = EMPTY if version is None else version_files(plan.root, version)
    mapped = EMPTY if context.tables is None else context.tables.tables
    pages = _as_staged(
        [(kind, table, mapped[f"p{at}"]) for at, (kind, table) in enumerate(plan.pages)],
        plan.places or ((),) * len(plan.pages),
    )
    tables = _tables_of(plan)
    slot = context.result
    if not isinstance(slot, (PiecedSlot, SegmentSlot)):
        raise ValueError("a change's apply writes into a result slot")
    rows = 0
    let_go: tuple[tuple[str, str], ...] = ()
    with slot.writing() as step:
        # stamped against the version itself, a reloaded table's parts too: a column the reload and the pages over it
        # leave as the version held it keeps the token its readers last saw
        result = _Result(step, [], base, run_columns=_run_columns(tables.rules))
        view = _reloaded(tables, base, plan.reloads, result)
        files = view.files
        # the change's own rows its hooks would let go at once, never written (a reload's publish settles whole)
        leave_out = plan.hooks if isinstance(plan.hooks, LeaveOutHooks) and not plan.reloads else None
        settled, after = _apply_pages(
            tables,
            files,
            [*view.pages, *pages],
            result,
            view.locators,
            root=plan.root,
            version=version,
            leave_out=leave_out,
        )
        rows += sum(change.rows.num_rows for change in settled.values())
        if plan.hooks is not None:
            applied = _applied_tables(plan, version, tables, files, settled, after, view, result)
            began = time.monotonic()
            derived = _derived(plan.hooks.derive(applied))
            hooked = time.monotonic()
            ahead = result.counts()  # the change's own writes, taken off the derived pages' figures
            pages_derived = [(p.kind, p.table, p.rows) for p in derived.pages if p.table not in settled]
            replaced = frozenset(derived.whole) - frozenset(settled)
            if pages_derived or replaced:
                more, _ = _apply_pages(
                    replace(tables, whole=replaced),
                    files,
                    pages_derived,
                    result,
                    view.locators,
                    root=plan.root,
                    version=version,
                )
                rows += sum(change.rows.num_rows for change in more.values())
            # held in the result for the let-go's own publish after this one, never a part of this version
            let_go = tuple((table, result.hold(gone)) for table, gone in _let_go_by_table(tables, derived.let_go))
            # WHY (cobalt prod 2026-12-03): a whole newest-first step's apply ran ~60 s after its settle hooks returned
            # and no line timed it; this one does, beside the hooks' own seconds
            log.info(
                "a change's derived pages applied after its settle hooks",
                extra={
                    "extra_data": {
                        "version": version,
                        "hooks_seconds": round(hooked - began, 3),
                        "pages_seconds": round(time.monotonic() - hooked, 3),
                        "pages": len(pages_derived),
                        "page_rows": sum(page.num_rows for _kind, _table, page in pages_derived),
                        "replaced": sorted(replaced),
                        "written_by_table": _by_table(result.figures(ahead)),
                    }
                },
            )
        due = _pack_due(tables, files, result)
    parts, staged = _settled_parts(base, view.swaps, result.parts)
    return _Outcome(
        parts=parts,
        rows=rows,
        written_bytes=result.written_bytes,
        worker=os.getpid(),
        staged=staged,
        pack_due=due,
        let_go=let_go,
        resorted=result.resorted,
        adopted=result.adopted,
        lists_from_side=result.lists_from_side,
        lists_from_rows=result.lists_from_rows,
        tables=result.figures(),
        held_bytes=result.held_bytes,
        read=result.read,
    )


def _applied_tables(
    plan: ApplyPlan,
    version: str | None,
    tables: _Tables,
    files: Mapping[str, Any],
    settled: Mapping[str, _Settled],
    after: Mapping[str, _TableApplied],
    view: _ReloadView,
    result: _Result,
) -> AppliedTables:
    """what a change did as the hooks see it, and the version with it applied (:class:`AppliedTables`)."""
    left = {**dict.fromkeys(view.tables, EMPTY), **{table: done.parts for table, done in after.items()}}
    touched = set().union(*(done.touched for done in after.values())) if after else set()
    for table, part, _ in view.swaps:
        if table in tables.rules and tables.rules[table].split and not is_pack(part):
            touched.add(_scope_part(part))
    whole = tables.whole | frozenset(reload.table for reload in plan.reloads if reload.scope is None)
    return AppliedTables(
        root=plan.root,
        version=version,
        rows=frozen((table, change.rows) for table, change in settled.items()),
        deleted=frozen((table, change.deleted) for table, change in settled.items()),
        parts=frozen((table, _as_left(_parts_of(files, table), parts, result, table)) for table, parts in left.items()),
        reloaded=view.tables,
        deleted_rows=frozen((table, done.deleted_rows) for table, done in after.items() if done.deleted_rows.num_rows),
        whole=whole,
        touched=frozenset(touched),
        files=files,
        rules=tables.rules,
        schemas=tables.schemas,
    )


def _reload_job(
    context: JobContext, plan: ApplyPlan, scopes: tuple[tuple[str, ReloadScope], ...], check: Any
) -> _Outcome:
    """a reload staged in the reload worker (:meth:`SharedCopyBackend.stage_reload`): each reloaded table's rows cut
    into its parts as a whole change's are (:func:`apply_job` with ``plan.whole``, over no version), written into the
    job's result, which is held until its publish. A per-scope table's rows must all be of its scope values.

    :param context: the job's pages (``p<n>``) and its result slot; no version
    :ptype context: JobContext
    :param plan: the reload's tables, every one of them whole, and no hooks
    :ptype plan: ApplyPlan
    :param scopes: each per-scope table and the values it replaces
    :ptype scopes: tuple[tuple[str, ReloadScope], ...]
    :param check: the product's hooks run over the staged tables in this worker (:class:`ApplyHooks`; what they derive
        is the publish's, never staged); None for none
    :ptype check: ApplyHooks | None
    :return: each part written, the rows, the bytes written, this process
    :rtype: _Outcome
    :raises ValueError: for a per-scope table's row outside its scope values
    """
    mapped = EMPTY if context.tables is None else context.tables.tables
    for table, scope in scopes:
        allowed = pa.array(sorted(scope.values), pa.string())
        for at, (_kind, paged) in enumerate(plan.pages):
            if paged != table:
                continue
            values = pc.cast(mapped[f"p{at}"][scope.column], pa.string())
            outside = pc.sum(pc.invert(pc.fill_null(pc.is_in(values, value_set=allowed), False))).as_py()
            if outside:
                raise ValueError(f"a reload of {table}'s {sorted(scope.values)} holds {outside} rows of other values")
    # a per-scope reload's parts swap in by scope, so they are staged unpacked; its publish packs what lands in a pack
    unpacked = plan.unpacked | frozenset(table for table, _ in scopes)
    return apply_job(context, replace(plan, hooks=None if check is None else _Checked(check), unpacked=unpacked))


@dataclass(frozen=True, slots=True)
class _Checked:
    """a product's hooks run over a reload as it stages: what they derive is dropped (derived tables are the
    publish's, over the version it publishes on)."""

    hooks: Any

    def derive(self, applied: AppliedTables) -> Sequence[ChangePage]:
        """run the product's hooks over the reload's tables as staged, so a reload they refuse fails; drop what they
        derive.

        :param applied: the tables as the reload staged them
        :ptype applied: AppliedTables
        :return: no pages
        :rtype: Sequence[ChangePage]
        """
        self.hooks.derive(applied)
        return ()


@dataclass(frozen=True, slots=True)
class _ReloadView:
    """a version's files with a reload's staged tables in place: what a reload's publish applies its pages over.

    :ivar files: the version's files, each reloaded table's replaced (whole, or its scope's parts)
    :ivar swaps: each part put in (its staged file) or taken out (None) of the version
    :ivar pages: pages applied first: a per-scope reload of a table held as one part, as a change (its held rows of
        those values deleted, the reload's rows upserted)
    :ivar locators: each per-scope reloaded table's locator, the reload's over the version's
    :ivar tables: the tables reloaded
    """

    files: Mapping[str, Any]
    swaps: tuple[tuple[str, str, str | None], ...] = ()
    pages: tuple[tuple[str, str, pa.Table], ...] = ()
    locators: Mapping[str, Locator] = EMPTY
    tables: frozenset[str] = frozenset()


def _scope_part(part: str) -> str:
    """the scope value's part name a part is of: a per-run part's scope (any name form ``copy_parts.tier_part``
    writes, marked or not, ranged or not), else the part's own name."""
    scope = tier_scope(part)
    return part if scope is None else scope


def _held_scope_keys(
    files: Mapping[str, Any], table: str, rule: PartRule, schema: pa.Schema, scope: ReloadScope
) -> pa.Table:
    """the keys of every row ``files`` hold of ``table`` in ``scope``'s values, whatever shape the table is held in
    (one part, a part a value or its tiers, packs): the parts named by the values read whole, a whole part or a pack
    filtered by the scope column. No other part is read.

    :param files: the version's files
    :ptype files: Mapping[str, Any]
    :param table: the table
    :ptype table: str
    :param rule: its rule now (its key)
    :ptype rule: PartRule
    :param schema: its columns
    :ptype schema: pyarrow.Schema
    :param scope: the reload's scope
    :ptype scope: ReloadScope
    :return: the keys, in the key's columns
    :rtype: pyarrow.Table
    """
    asked = pa.array(sorted(scope.values), pa.string())
    names = {part_name(value) for value in scope.values}
    found: list[pa.Table] = []
    for part, path in sorted(_parts_of(files, table).items()):
        if part == WHOLE_PART or is_pack(part):
            rows = _map(path, schema)
            found.append(rows.filter(pc.is_in(pc.cast(rows[scope.column], pa.string()), value_set=asked)))
        elif _scope_part(part) in names:
            found.append(_map(path, schema))
    key = list(rule.key)
    if not found:
        return schema.empty_table().select(key)
    return pa.concat_tables([rows.select(key) for rows in found])


def _reloaded(tables: _Tables, files: Mapping[str, Any], reloads: Sequence[Reloaded], result: _Result) -> _ReloadView:
    """``files`` with each reloaded table's staged parts in place (:class:`_ReloadView`): a whole reload's every held
    part out and its staged parts in; a per-scope reload of a split table its scope values' parts alike; a per-scope
    reload of a table held as one part a change applied first. A per-scope locator is the reload's over the
    version's, written into the result.

    A per-scope reload staged under a rule that is not the table's now is re-cut under it, as a change.

    :raises ValueError: for a per-scope reload naming a scope column that is not its split table's
    """
    if not reloads:
        return _ReloadView(files=files)
    view = dict(files)
    swaps: list[tuple[str, str, str | None]] = []
    pages: list[tuple[str, str, pa.Table]] = []
    locators: list[tuple[str, Locator]] = []
    for reload in reloads:
        table, scope = reload.table, reload.scope
        rule, schema = tables.rules[table], tables.schemas[table]
        held = _parts_of(files, table)
        located_name = f"{_LOCATED_PREFIX}{table}"
        packed_name = f"{_PACKED_PREFIX}{table}"
        if scope is not None and rule != reload.rule:
            # staged under a rule the table no longer has (it crossed the tier floor meanwhile): its staged rows are
            # re-cut under the rule now, applied as a change (the scope values' held rows deleted by key, the staged
            # rows upserted), never thrown away. Why: this raised ReloadStale, and the reload was read again from the
            # volume. The cost is the scope values' own held rows, read for their keys
            pages.append((KEYS, table, _held_scope_keys(files, table, rule, schema, scope)))
            pages.extend((ROWS, table, _map(Path(path), schema)) for _, path in sorted(reload.parts))
            continue
        if scope is not None and not rule.split:
            if WHOLE_PART in held:
                rows = _map(held[WHOLE_PART], schema)
                values = pc.cast(rows[scope.column], pa.string())
                gone = rows.filter(pc.is_in(values, value_set=pa.array(sorted(scope.values), pa.string())))
                pages.append((KEYS, table, gone.select(list(rule.key))))
            pages.extend((ROWS, table, _map(Path(path), schema)) for _, path in sorted(reload.parts))
            continue
        if scope is not None and scope.column != rule.scope_column:
            raise ValueError(f"{table} is split by {rule.scope_column!r}, not {scope.column!r}")
        names = None if scope is None else {part_name(value) for value in scope.values}
        stray = sorted(part for part, _ in reload.parts if names is not None and _scope_part(part) not in names)
        if stray:
            raise ValueError(f"a reload of {table} staged parts outside its scope: {stray}")
        # a per-scope reload's scopes held in packs: each pack loses their rows by a keys page, and their staged rows
        # land in it as rows pages (the pack is rewritten, the other scopes it holds kept)
        in_packs: frozenset[str] = frozenset()
        if names is not None:
            index = _index_of(files, table)
            asked = pa.array(sorted(names), pa.string())
            hit = index.filter(pc.is_in(index[_INDEX_SCOPE], value_set=asked))
            in_packs = frozenset(hit[_INDEX_SCOPE].to_pylist())
            for pack in sorted(set(hit[_INDEX_PACK].to_pylist()) & set(held)):
                rows = _map(held[pack], schema)
                gone = rows.filter(pc.is_in(parts_of_keys(rule, rows), value_set=asked))
                pages.append((KEYS, table, gone.select(list(rule.key))))
        for part in sorted(held):
            if names is None or (not is_pack(part) and _scope_part(part) in names):
                del view[file_name(table, part)]
                swaps.append((table, part, None))
        for part, path in reload.parts:
            if _scope_part(part) in in_packs:
                pages.append((ROWS, table, _map(Path(path), schema)))
                continue
            view[file_name(table, part)] = VersionFile(Path(path), Path(path).stat().st_size)
            swaps.append((table, part, path))
        if scope is None:
            # a whole reload's packs index is its own
            if WHOLE_PART in _parts_of(files, packed_name):
                del view[file_name(packed_name, WHOLE_PART)]
                swaps.append((packed_name, WHOLE_PART, None))
            if reload.packed is not None:
                path = reload.packed
                view[file_name(packed_name, WHOLE_PART)] = VersionFile(Path(path), Path(path).stat().st_size)
                swaps.append((packed_name, WHOLE_PART, path))
        held_located = _parts_of(files, located_name)
        staged_locator = Locator() if reload.located is None else Locator(_map(Path(reload.located), _INDEX))
        if scope is None:
            # a whole reload's locator is its own, staged as one file and published a part a scope
            for part in sorted(held_located):
                del view[file_name(located_name, part)]
            if staged_locator.located.num_rows or held_located:
                _write_locator(result, table, held_located, Locator(), staged_locator, whole=True)
            locators.append((table, staged_locator))
        elif reload.located is not None:
            now = _locator_of(files, table)
            merged = now.overlaid(staged_locator)
            _write_locator(result, table, held_located, now, merged)
            locators.append((table, merged))
    return _ReloadView(
        files=frozen(view.items()),
        swaps=tuple(swaps),
        pages=tuple(pages),
        locators=frozen(locators),
        tables=frozenset(reload.table for reload in reloads),
    )


def _settled_parts(
    base: Mapping[str, Any],
    swaps: Sequence[tuple[str, str, str | None]],
    written: Sequence[tuple[str, str, str | None]],
) -> tuple[tuple[tuple[str, str, str | None], ...], tuple[tuple[str, str, str], ...]]:
    """each part's last word: a reload's swap, then what the job wrote or dropped over it. A part dropped that the
    version never held is left out (a staged part the changes over it emptied).

    :return: the parts written (their result names) or dropped, and the staged parts linked as they are (their files)
    """
    last: dict[tuple[str, str], tuple[bool, str | None]] = {}
    for table, part, path in swaps:
        last[(table, part)] = (True, path)
    for table, part, name in written:
        last[(table, part)] = (False, name)
    parts: list[tuple[str, str, str | None]] = []
    staged: list[tuple[str, str, str]] = []
    for (table, part), (swapped, ref) in last.items():
        if ref is None:
            if file_name(table, part) in base:
                parts.append((table, part, None))
        elif swapped:
            staged.append((table, part, ref))
        else:
            parts.append((table, part, ref))
    return tuple(parts), tuple(staged)


def _as_left(
    held: Mapping[str, Path], written: Mapping[str, pa.Table], result: _Result, table: str
) -> Mapping[str, pa.Table]:
    """a table's parts as a change leaves them: the held ones it did not touch, mapped, and those it wrote."""
    dropped = {part for name, part, out in result.parts if name == table and out is None}
    kept = ((part, _map(path)) for part, path in sorted(held.items()) if part not in written and part not in dropped)
    return frozen([*kept, *sorted(written.items())])


def _level(part: str) -> int:
    """a per-run part's level (a part :func:`_tiers` found): its name's range form's, else 0 (a range-less name is a
    marked arrival part's, ``copy_parts.tier_part``'s level 0); -1 for no per-run part."""
    tier = tier_of(part)
    if tier is not None:
        return tier[1]
    return 0 if tier_scope(part) is not None else -1


def _recut(context: JobContext, plan: _MergePlan, files: Mapping[str, Any]) -> _MergeOutcome | None:
    """the first per-run table held in another shape than its rule names (it crossed ``copy_parts.TIER_FLOOR_BYTES``
    as a reload or a publish landed, its rule tiered after), cut afresh in its rule's shape as a publish of its own,
    so no change of the night pays for it (reports' change-cost night: the first LSF run after a start rewrote all
    91,233 ``lsf_projections`` rows, 2026-11-28). Its rows mapped once and cut as a whole change's, into the parts the
    shared planner cuts (:func:`_whole_tiers`); None when every table is in its shape. A table with packs or a locator
    is left to its next change (none is per-run).

    :param context: the job's version and result slot
    :ptype context: JobContext
    :param plan: the tables' rules and the merge policy
    :ptype plan: _MergePlan
    :param files: the version's files
    :ptype files: Mapping[str, Any]
    :return: what it wrote; None when none is due
    :rtype: _MergeOutcome | None
    """
    if not isinstance(context.result, (PiecedSlot, SegmentSlot)):
        raise ValueError("a re-cut writes into a result slot")
    schemas = frozen(plan.schemas)
    for table, rule in sorted(plan.rules):
        held = _parts_of(files, table)
        if rule.run_column is None or rule.locator is not None or any(is_pack(part) for part in held):
            continue
        if not _misshapen(rule, held):
            continue
        rows = pa.concat_tables([_map(path, schemas[table]) for _, path in sorted(held.items())])
        cut = _cut(rule, rows, (), True)
        written: list[tuple[str, str]] = []
        with context.result.writing() as step:
            for at, (part, part_rows) in enumerate(cut.items()):
                listed = _with_runs(_in_key_order(part_rows, rule.key), rule.run_column, None)
                step({f"m{at}": stamped(listed.combine_chunks(), None)})
                written.append((part, f"m{at}"))
        return _MergeOutcome(table=table, written=tuple(written), dropped=tuple(sorted(set(held) - set(cut))))
    return None


def _bound_due(
    rule: PartRule, scope: str, tiers: Sequence[tuple[int, int, str]], sizes: Mapping[str, int]
) -> tuple[str, ...]:
    """the tiers of a scope holding ``copy_parts.TIER_MERGE_AT`` or more that one merge takes to leave it
    ``copy_parts.TIER_TARGET``: the neighbouring run of them, its newest aside, holding the fewest bytes (the least a
    merge copies); none for a scope under the mark.

    :param rule: the table's rule
    :ptype rule: PartRule
    :param scope: the scope value's part name
    :ptype scope: str
    :param tiers: its held tiers, each its first run, last run and name, by first run
    :ptype tiers: Sequence[tuple[int, int, str]]
    :param sizes: each held part's file bytes
    :ptype sizes: Mapping[str, int]
    :return: the group, by first run; empty for none due
    :rtype: tuple[str, ...]
    """
    if len(tiers) < TIER_MERGE_AT:
        return ()
    width = len(tiers) - TIER_TARGET + 1
    older = np.array([sizes[name] for _, _, name in tiers[:-1]], dtype=np.int64)
    windows = np.convolve(older, np.ones(width, dtype=np.int64), mode="valid")
    at = int(np.argmin(windows))
    group = tuple(name for _, _, name in tiers[at : at + width])
    if len(group) < 2:
        raise ValueError(f"{rule.table}: {scope}'s bound merge takes two tiers at least, not {list(group)}")
    return group


def _bound_job(context: JobContext, plan: _MergePlan, files: Mapping[str, Any]) -> _MergeOutcome | None:
    """the merge that brings a per-run table's scopes back under ``copy_parts.TIER_MERGE_AT`` tiers, whatever its
    merge policy: every such scope of the first table holding one, each its group (:func:`_bound_due`) merged into one
    tier one level above its highest, the group's rows copied once from their mapped files
    (``shared_arrow.merged_rows``), as one publish. None when no scope is over the mark.

    **Why** (Pace, 2026-11-29): a policy merging none of a scope's runs (reports' merge by age, inside its window) left
    the copy a part a run; a change past ``copy_parts.TIER_LIMIT`` lands its runs in a held tier, and this merge, on
    the copy's own clock (the lane's turn after a change), is what keeps a scope under the limit, so no change pays it.

    :param context: the job's version and result slot
    :ptype context: JobContext
    :param plan: the tables' rules
    :ptype plan: _MergePlan
    :param files: the version's files
    :ptype files: Mapping[str, Any]
    :return: what it wrote; None when none is due
    :rtype: _MergeOutcome | None
    """
    if context.version is None or not isinstance(context.result, (PiecedSlot, SegmentSlot)):
        raise ValueError("a merge reads a version and writes into a result slot")
    for table, rule in sorted(plan.rules):
        if rule.run_column is None or not rule.split:
            continue
        held = _parts_of(files, table)
        sizes = frozen((part, files[file_name(table, part)].nbytes) for part in held)
        by_scope = _tiers(table, held)
        groups = [
            group for scope, tiers in sorted(by_scope.items()) if (group := _bound_due(rule, scope, tiers, sizes))
        ]
        if not groups:
            continue
        written: list[tuple[str, str]] = []
        with context.result.writing() as step:
            extents = frozen((name, (first, last)) for tiers in by_scope.values() for first, last, name in tiers)
            for at, group in enumerate(groups):
                level = min(max(_level(part) for part in group) + 1, _TOP_LEVEL)
                into = tier_part(
                    str(tier_scope(group[0])),
                    level,
                    min(extents[part][0] for part in group),
                    max(extents[part][1] for part in group),
                )
                # stamped fresh as it streams (its rows are never held to compare), as a tier merge's
                step({f"m{at}": stamped(_merged_listed(plan.root, context.version.name, table, group, files), None)})
                written.append((into, f"m{at}"))
        return _MergeOutcome(
            table=table, written=tuple(written), dropped=tuple(part for group in groups for part in group)
        )
    return None


def _merge_job(context: JobContext, plan: _MergePlan) -> _MergeOutcome | None:
    """one merge due, written into the job's result: a per-run table re-cut in its rule's shape (:func:`_recut`), else
    the merge bringing a table's scopes back under the tier bound (:func:`_bound_job`), else a tier merge of the
    policy's, the lowest level first (the group's rows copied once from their mapped files, ``shared_arrow.
    merged_rows``, as ``m``), else the packing of one table's small parts (:func:`_pack_job`). Nothing else is read.

    :param context: the job's version and result slot
    :ptype context: JobContext
    :param plan: the tables' rules, the merge policy and the pack bounds
    :ptype plan: _MergePlan
    :return: what it wrote; None when none is due
    :rtype: _MergeOutcome | None
    """
    if context.version is None or not isinstance(context.result, (PiecedSlot, SegmentSlot)):
        raise ValueError("a merge reads a version and writes into a result slot")
    version = context.version.name
    files = version_files(plan.root, version)
    best: tuple[int, str, tuple[str, ...]] | None = None
    per_run = any(rule.run_column is not None and rule.split for _, rule in plan.rules)
    merges = _Merges(plan.policy, _run_times(files, plan.run_times) if per_run else None)
    recut = _recut(context, plan, files)
    if recut is not None:
        return recut
    # a scope over the tier bound first: it is what keeps every change's new runs a part of their own
    bound = _bound_job(context, plan, files)
    if bound is not None:
        return bound
    for table, rule in sorted(plan.rules):
        if rule.run_column is None or not rule.split:
            continue
        for scope, tiers in sorted(_tiers(table, _parts_of(files, table)).items()):
            parts = [(first, last, _level(name), name) for first, last, name in tiers]
            due = merges.due(rule, scope, parts)
            if due is not None and (best is None or due[0] < best[0]):
                best = (due[0], table, tuple(due[1]))
    if best is None:
        return _pack_job(context, plan, files)
    level, table, group = best
    extents = frozen(
        (name, (first, last))
        for tiers in _tiers(table, _parts_of(files, table)).values()
        for first, last, name in tiers
    )
    into = tier_part(
        str(tier_scope(group[0])),
        level + 1,
        min(extents[part][0] for part in group),
        max(extents[part][1] for part in group),
    )
    # stamped fresh as it streams (its rows are never held to compare), so the next change to it keeps tokens
    context.result.write({"m": stamped(_merged_listed(plan.root, version, table, group, files), None)})
    return _MergeOutcome(table=table, written=((into, "m"),), dropped=tuple(group))


def _pack_job(context: JobContext, plan: _MergePlan, files: Mapping[str, Any]) -> _MergeOutcome | None:
    """the packing of the split table whose small parts it saves the most files of (:func:`_packing_due`): their rows
    mapped, cut afresh with :func:`_packed_cut`, written as ``m<n>``, and the table's packs index rewritten as ``i``.
    A version over ``plan.max_files`` packs every scope under ``plan.pack_target``, not only those under
    ``plan.pack_below``. Only the small parts are read and written, never the table.

    :param context: the job's version and result slot
    :ptype context: JobContext
    :param plan: the tables, the merge policy and the pack bounds
    :ptype plan: _MergePlan
    :param files: the version's files
    :ptype files: Mapping[str, Any]
    :return: what it wrote; None when no packing saves a file
    :rtype: _MergeOutcome | None
    """
    if plan.pack_below <= 0 or not isinstance(context.result, (PiecedSlot, SegmentSlot)):
        return None
    below = plan.pack_target if len(files) > plan.max_files else plan.pack_below
    rules = frozen(plan.rules)
    best: tuple[int, str, tuple[str, ...]] | None = None
    for table, rule in sorted(rules.items()):
        if not rule.split:
            continue
        sizes = frozen((part, files[file_name(table, part)].nbytes) for part in _parts_of(files, table))
        now, after, small = _packing_due(sizes, below, plan.pack_target)
        if after < now and (best is None or now - after > best[0]):
            best = (now - after, table, small)
    if best is None:
        return None
    _, table, small = best
    rule, schema = rules[table], frozen(plan.schemas)[table]
    held = _parts_of(files, table)
    rows = pa.concat_tables([_map(held[part], schema) for part in small])
    tables = _Tables(
        schemas=frozen(plan.schemas),
        rules=rules,
        whole=frozenset(),
        merges=plan.policy,
        pack_below=below,
        pack_target=plan.pack_target,
        run_times=plan.run_times,
    )
    cut, cut_index = _packed_cut(rule, rows, tables)
    if len(cut) >= len(small):
        return None
    index = _index_of(files, table)
    dropped_packs = pa.array([part for part in small if is_pack(part)], pa.string())
    kept = index.filter(pc.invert(pc.is_in(index[_INDEX_PACK], value_set=dropped_packs)))
    fresh = pa.concat_tables([kept, cut_index]).combine_chunks()
    written: list[tuple[str, str]] = []
    with context.result.writing() as step:
        for at, (part, part_rows) in enumerate(cut.items()):
            held_file = files.get(file_name(table, part))
            step(
                {
                    f"m{at}": stamped(
                        _in_key_order(part_rows, rule.key).combine_chunks(),
                        None if held_file is None else held_file.path,
                    )
                }
            )
            written.append((part, f"m{at}"))
        if fresh.num_rows:
            step({"i": fresh})
    held_index = WHOLE_PART in _parts_of(files, f"{_PACKED_PREFIX}{table}")
    return _MergeOutcome(
        table=table,
        written=tuple(written),
        dropped=tuple(part for part in small if part not in cut),
        index="i" if fresh.num_rows else None,
        index_dropped=not fresh.num_rows and held_index,
    )


# -- the serving process's side ------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StagedReload:
    """a reload staged by the reload worker (:meth:`SharedCopyBackend.reload_run`): its tables' parts written into the
    store, held there until :meth:`SharedCopyBackend.publish_reload` links them or :meth:`close` lets them go.

    :ivar reloads: each table staged, its files
    :ivar rows: the rows staged
    :ivar written_bytes: the bytes written
    :ivar worker: the process that staged it
    :ivar segment: the staged files, held; None for a reload of no rows
    """

    reloads: tuple[Reloaded, ...]
    rows: int
    written_bytes: int
    worker: int
    segment: MappedSegment | None

    async def close(self) -> None:
        """let the staged files go (once published, the version holds them). Harmless twice.

        :return: nothing
        :rtype: None
        """
        if self.segment is not None:
            await asyncio.to_thread(self.segment.close)


async def _staged(
    running: Coroutine[Any, Any, JobResult], rules: Mapping[str, PartRule], scopes: Mapping[str, ReloadScope]
) -> StagedReload:
    """a reload's staging awaited, and its result held as a :class:`StagedReload`."""
    done = await running
    outcome: _Outcome = done.value
    files = EMPTY if done.segment is None else done.segment.files
    staged: dict[str, list[tuple[str, str]]] = {}
    for table, part, name in outcome.parts:
        if name is not None:
            staged.setdefault(table, []).append((part, str(files[name])))
    reloads = tuple(
        Reloaded(
            table=table,
            parts=tuple(sorted(staged.get(table, ()))),
            located=dict(staged.get(f"{_LOCATED_PREFIX}{table}", ())).get(WHOLE_PART),
            scope=scopes.get(table),
            rule=rule,
            packed=dict(staged.get(f"{_PACKED_PREFIX}{table}", ())).get(WHOLE_PART),
        )
        for table, rule in sorted(rules.items())
    )
    return StagedReload(
        reloads=reloads,
        rows=outcome.rows,
        written_bytes=outcome.written_bytes,
        worker=outcome.worker,
        segment=done.segment,
    )


class SharedCopyBackend:
    """a copy's tables in a shared Arrow store, each change applied in the copy's apply worker and published as a new
    version that shares every part the change did not touch.

    Make it as the pod starts, or on a thread: its pool starts the fork server its worker is forked by. One change or
    merge at a time; each publishes one version (``c-<n>``).

    :param store: the store the versions are published in
    :ptype store: SharedArrowStore
    :param schemas: each table's columns
    :ptype schemas: Mapping[str, pa.Schema]
    :param rules: each table's parts (``copy_parts.part_rules``)
    :ptype rules: Mapping[str, PartRule]
    :param hooks: a product's behaviour on each change (:class:`ApplyHooks`); None for none
    :ptype hooks: ApplyHooks | None
    :param merges: which tiers merge (:class:`MergePolicy`)
    :ptype merges: MergePolicy
    :param private_bytes: the apply worker is replaced after a change leaving it more private memory than this
    :ptype private_bytes: int
    :param preload: modules the worker holds from its start (the hooks' among them)
    :ptype preload: Sequence[str]
    :param instants: each table's key columns holding an instant as text (a ``timestamptz`` the copy keeps as its
        text): kept in one spelling, of rows and keys alike (``arrow_keys.stored_instants``), so a key named in any
        ISO spelling finds its row
    :ptype instants: Mapping[str, Collection[str]]
    :param canonical: each table's key columns held as text whose type has one spelling, and that type
        (``arrow_keys.CANONICAL_CASTS``: a ``NUMERIC``, a UUID): kept in it, of rows and keys alike, as each change is
        applied (``copy_reads.canonical_keys`` names them from the followed tables), so a lookup spells only its keys
    :ptype canonical: Mapping[str, Mapping[str, str]]
    :param pack_below: a split table's scope value under this many bytes (Arrow ``nbytes``, all its runs) is packed
        with others (``copy_parts.pack_name``), not held in parts of its own; 0, the default, packs none, so a change
        rewrites only its own scopes' rows (Pace, 2026-11-29: a change to a packed scope rewrites its whole pack).

        **The size to give, measured** (decision 2b; ``research-shared-arrow-free.md``, 2026-11-25): **1 MiB**
        (``1 << 20``). Freeing a version's files frees each file's arrays' small C++ objects, and glibc consolidated
        the pile of them in one ``free()`` under the GIL: 35-37 ms on Linux for the replay's 2,240 files of ~200
        arrays, 12.9 ms for 500 such files, 2.6 ms for 100 (the stall grows with the arrays freed, never the bytes).
        Reports' long tables were a part a state, 51 parts, most of a few hundred KB (a 17 MiB table over 52 states
        averages 330 KB), and per-run tables a part a state and run. A part's rebuild costs its bytes (measured
        2026-11-25, ``scripts/measure-copy-part-floor.py``: 0.74 MB 1.35 ms, 1.5 MB 3.23 ms, 3.8 MB 7.59 ms), so a
        scope under 1 MiB held alone saves a change at most ~2 ms over a pack of ``copy_parts.PACK_TARGET_BYTES``,
        and costs every version a file and every read a chunk (0.9-1.9 ms a read for 51 chunks against one, the same
        table)
    :ptype pack_below: int
    :param pack_target: a pack is filled to this many bytes (``copy_parts.PACK_TARGET_BYTES``)
    :ptype pack_target: int
    :param max_files: a version holding more files than this makes a merge due (:data:`_MAX_VERSION_FILES`)
    :ptype max_files: int
    :param run_times: where the runs' times and models are held (:class:`RunTimes`), so ``merges`` sees them; None
        for none (``MergePolicy.due`` is given None)
    :ptype run_times: RunTimes | None
    :param declared: the tables' declared parts (``copy_parts.PartDeclaration``): after each change's publish the copy
        sizes its tables from the version's manifest and holds each by the rule its size names now (a per-run table
        crossing ``copy_parts.TIER_FLOOR_BYTES`` is cut in tiers from the next change to it). None keeps ``rules``
        until :meth:`use_rules`
    :ptype declared: PartDeclaration | None
    :param columns: columns computed over each change's rows in the apply worker before it is written
        (:class:`ColumnHooks`); None for none
    :ptype columns: ColumnHooks | None
    :raises ValueError: for a rule of a table with no schema, a schema missing a rule's column, an instant or canonical
        column that is not a text key column of its table, a canonical type with no one spelling, or a computed column
        that is not a non-key column of a table the copy holds
    """

    def __init__(
        self,
        store: SharedArrowStore,
        schemas: Mapping[str, pa.Schema],
        rules: Mapping[str, PartRule],
        *,
        hooks: ApplyHooks | None = None,
        merges: MergePolicy | None = None,
        private_bytes: int = _APPLY_PRIVATE_BYTES,
        preload: Sequence[str] = (),
        instants: Mapping[str, Collection[str]] = EMPTY,
        canonical: Mapping[str, Mapping[str, str]] = EMPTY,
        pack_below: int = 0,
        pack_target: int = PACK_TARGET_BYTES,
        max_files: int = _MAX_VERSION_FILES,
        run_times: RunTimes | None = None,
        declared: PartDeclaration | None = None,
        columns: ColumnHooks | None = None,
    ) -> None:
        if pack_below < 0 or pack_target <= 0 or max_files <= 0:
            raise ValueError(f"pack bounds and a file bound are positive: {pack_below}, {pack_target}, {max_files}")
        self._schemas = frozen(schemas)
        self._rules = _checked(self._schemas, rules)
        self._instants = _instant_keys(self._schemas, self._rules, instants)
        self._canonical = _canonical_keys(self._schemas, self._rules, canonical)
        self._pack_below = pack_below
        self._pack_target = pack_target
        self._max_files = max_files
        #: whether the last version published was over ``max_files`` (said once a crossing)
        self._over = False
        self._store = store
        self._hooks = hooks
        self._merges = ByCount() if merges is None else merges
        if run_times is not None:
            spec = self._rules.get(run_times.table)
            named = [run_times.scope_column, run_times.run_column, run_times.time_column, run_times.model_column]
            if spec is None or not {c for c in named if c is not None} <= set(self._schemas[run_times.table].names):
                raise ValueError(
                    f"the runs' times are held in {run_times.table!r}: a table the copy holds, with its columns"
                )
        self._run_times = run_times
        self._declared = declared
        #: the per-run tables whose start brought writer-cut pieces (tier parts, ``volume_fulls.FullPiece``): held in
        #: tiers at any size, so the writer's cut is taken as it is, never re-cut below the tier floor
        #: (:meth:`_tiered_before`, :meth:`_regrown`). Replaced whole on the loop, under the apply turn
        self._pieced: frozenset[str] = frozenset()
        if columns is not None:
            _check_computed(self._schemas, self._rules, columns)
        self._columns = columns
        #: whether a whole settle is due (:meth:`defer_hooks_until_whole`): until it publishes, changes apply with no
        #: ``derive``
        self._whole_due = False
        #: each table's rows the hooks let go since the copy started (:attr:`let_go`): replaced whole on the loop
        self._let_go: Mapping[str, int] = EMPTY
        self._pool = SharedArrowPool(
            store,
            workers=1,
            private_bytes=private_bytes,
            name="copy apply",
            preload=(__name__, *preload),
            process_name=_APPLY_PROCESS_NAME,
        )
        self._applying = asyncio.Lock()
        current = store.current
        found = None if current is None else _VERSION.match(current.name)
        self._next = 0 if found is None else int(found["n"]) + 1

    @property
    def worker_private_peak(self) -> int:
        """the apply worker's peak private memory while its last job ran (``SharedArrowPool.last_private``): what a
        change, a merge or a settle cost the worker, a diagnostic.

        :return: bytes; 0 before any job
        :rtype: int
        """
        return self._pool.last_private

    @property
    def let_go(self) -> Mapping[str, int]:
        """each table's rows the hooks let go since the copy started (``shared_copy_let_go_rows_total``), read-only.

        :return: table -> rows; a table appears once any of its rows was let go
        :rtype: Mapping[str, int]
        """
        return self._let_go

    def _count_let_go(self, gone: LetGone | None) -> None:
        """add what a publish let go to :attr:`let_go` and :data:`_LET_GO_ROWS`. On the event loop: a count a table."""
        if gone is None or not gone.rows:
            return
        for table, rows in gone.rows.items():
            if rows:
                _LET_GO_ROWS.labels(table=table).inc(int(rows))
        self._let_go = frozen(
            (table, self._let_go.get(table, 0) + int(gone.rows.get(table, 0)))
            for table in sorted({*self._let_go, *gone.rows})
        )

    @property
    def rules(self) -> Mapping[str, PartRule]:
        """each table's parts, read-only.

        :return: table -> its rule
        :rtype: Mapping[str, PartRule]
        """
        return self._rules

    @property
    def derives_whole(self) -> bool:
        """whether the hooks derive from the whole copy at once (:class:`WholeHooks`): a whole settle may be deferred
        to (:meth:`defer_hooks_until_whole`).

        :return: True for :class:`WholeHooks`
        :rtype: bool
        """
        return isinstance(self._hooks, WholeHooks)

    @property
    def schemas(self) -> Mapping[str, pa.Schema]:
        """each table's columns, read-only.

        :return: table -> its schema
        :rtype: Mapping[str, pa.Schema]
        """
        return self._schemas

    def use_rules(self, rules: Mapping[str, PartRule]) -> None:
        """hold the tables by these rules from the next change on: a table whose held parts are of another shape is
        rewritten whole in its new one as the change touching it lands.

        :param rules: each table's parts
        :ptype rules: Mapping[str, PartRule]
        :return: nothing
        :rtype: None
        :raises ValueError: as the constructor's
        """
        self._rules = _checked(self._schemas, rules)

    @property
    def store(self) -> SharedArrowStore:
        """the store the versions are published in.

        :return: the store
        :rtype: SharedArrowStore
        """
        return self._store

    def _unknown(self, pages: Sequence[ChangePage], whole: Collection[str]) -> None:
        unknown = sorted(
            {page.table for page in pages if page.table not in self._rules} | (set(whole) - set(self._rules))
        )
        if unknown:
            raise ValueError(f"a change to tables the copy does not hold: {unknown}")

    def _plan(
        self, pages: Sequence[ChangePage], whole: Collection[str], reloads: tuple[Reloaded, ...] = ()
    ) -> ApplyPlan:
        return ApplyPlan(
            root=str(self._store.root),
            schemas=tuple(self._schemas.items()),
            rules=tuple(self._rules.items()),
            pages=tuple((page.kind, page.table) for page in pages),
            places=tuple(page.places for page in pages) if any(page.places for page in pages) else (),
            whole=frozenset(whole),
            # a whole settle due derives every scope at once: a change's own derive before it is work thrown away
            hooks=None if self._whole_due else self._hooks,
            merges=self._merges,
            instants=self._instants,
            reloads=reloads,
            pack_below=self._pack_below,
            pack_target=self._pack_target,
            canonical=self._canonical,
            run_times=self._run_times,
            columns=self._columns,
            # the version this plan's job publishes, read under the apply turn the job runs in: each job's publish
            # takes ``c-<_next>`` and only then counts on
            publish=self._next,
        )

    async def apply(
        self, pages: Sequence[ChangePage], *, whole: Collection[str] = (), mark: int | None = None
    ) -> Applied:
        """apply a change in the apply worker and publish it: each part it lands in rewritten, every other part the
        version before's own file.

        :param pages: the change's pages, in the order staged
        :ptype pages: Sequence[ChangePage]
        :param whole: the tables the change replaces whole
        :ptype whole: Collection[str]
        :param mark: the change's mark, published beside it (:data:`MARK_TABLE`); None for none
        :ptype mark: int | None
        :return: what it published
        :rtype: Applied
        :raises Exception: what the apply raised; ``BrokenProcessPool`` when its worker died. Nothing is published
        """
        with self._measured():
            self._unknown(pages, whole)
            return await self._applied(pages, whole, mark, ())

    async def _tiered_before(self, pages: Sequence[ChangePage], whole: Collection[str]) -> None:
        """tier each per-run table this change takes over the tier floor (``declared``) before the change is cut, so
        the change that crosses is the one that cuts the table in tiers: a start's warm, never the first change of the
        night after it (reports' change-cost night: the first LSF run after the start rewrote all 91,264
        ``lsf_projections`` rows, 2026-11-28). Sized from the version's manifest (on a thread) and the change's pages'
        ``nbytes``: no row read. Only a table held untiered is looked at; :meth:`_regrown` untiers after a publish."""
        if self._declared is None:
            return
        runs = self._declared.runs
        named = {page.table for page in pages if page.kind in (ROWS, PARTS)} | set(whole)
        # a start's pieces the writer cut in tiers (a part file naming a tier): the table is held in tiers whatever its
        # size, so its pieces are taken as cut (Pace, 2026-12-02: the pod accepts the writer's cut for small tables
        # too); a table whose files name no tier keeps the floor's rule
        pieced = frozenset(
            page.table
            for page in pages
            if page.kind == PARTS
            and page.table in runs
            and any(part is not None and tier_scope(part) is not None for part in page.rows.column("part").to_pylist())
        )
        if pieced - self._pieced:
            self._pieced = self._pieced | pieced
        candidates = sorted(t for t in named if t in runs and t in self._rules and self._rules[t].run_column is None)
        if not candidates:
            return
        sizes = dict.fromkeys(candidates, 0)
        current = self._store.current
        if current is not None and any(table not in whole for table in candidates):
            files = await asyncio.to_thread(version_files, self._store.root, current.name)
            held = _table_bytes(files, candidates)
            sizes = {table: 0 if table in whole else int(held[table]) for table in candidates}
        for page in pages:
            if page.table in sizes and page.kind in (ROWS, PARTS):
                # a page of a full's part files counts the bytes its files hold (copy_pieces.paged_bytes)
                sizes[page.table] += paged_bytes(page)
        now = self._with_pieced(self._declared.rules(sizes, held=self._rules))
        changed = {table: now[table] for table in candidates if now[table] != self._rules[table]}
        if changed:
            self._rules = _checked(self._schemas, {**self._rules, **changed})
            log.info(
                "copied per-run tables a change takes over the tier floor: the change cuts each in tiers",
                extra={"extra_data": {"tables": sorted(changed)}},
            )

    async def publish_reload(
        self,
        staged: StagedReload,
        pages: Sequence[ChangePage] = (),
        *,
        whole: Collection[str] = (),
        mark: int | None = None,
    ) -> Applied:
        """publish a reload the reload worker staged (:meth:`stage_reload`) on the version current now, in the apply
        worker: each reloaded table's staged parts in place of the version's (whole, or its scope values' parts),
        ``pages`` (the changes to those tables applied since the reload was given) applied over them, then the
        hooks, all in one version. A table in ``whole`` (a change since the reload replaced it whole) keeps that
        change's rows, not the reload's. The staged parts are linked, never copied; ``staged`` stays its owner's to
        close.

        :param staged: the reload
        :ptype staged: StagedReload
        :param pages: the changes applied over it, in order
        :ptype pages: Sequence[ChangePage]
        :param whole: the tables those changes replaced whole
        :ptype whole: Collection[str]
        :param mark: the mark published beside it; None keeps the version's
        :ptype mark: int | None
        :return: what it published (its rows: the reload's and the changes')
        :rtype: Applied
        :raises ValueError: as :func:`_reloaded`'s. Nothing is published on any failure; a per-scope reload staged under
            a rule that is not its table's now is re-cut under it, never refused
        """
        with self._measured():
            self._unknown(pages, whole)
            reloads = tuple(reload for reload in staged.reloads if reload.table not in set(whole))
            applied = await self._applied(pages, whole, mark, reloads)
        return replace(applied, rows=applied.rows + staged.rows)

    @contextmanager
    def _measured(self) -> Iterator[None]:
        """count a change's failure by why (:data:`_APPLY_FAILURES`) and set the store's room after it, failed or not
        (:data:`_STORE_ROOM`). On the event loop: the room is the store's own tallies, no file read."""
        try:
            yield
        except Exception as exc:
            _APPLY_FAILURES.labels(why="died" if isinstance(exc, BrokenProcessPool) else "failed").inc()
            raise
        finally:
            _STORE_ROOM.set(self._store.max_bytes - int(self._store.status()["held_bytes"]))

    async def _applied(
        self, pages: Sequence[ChangePage], whole: Collection[str], mark: int | None, reloads: tuple[Reloaded, ...]
    ) -> Applied:
        sent = [page for page in pages if page.rows.num_rows]
        let_gone: LetGone | None = None
        # each phase's seconds, said on one line once published (why: replay run 20's applies took 20-36 s a pass and
        # the logs could not say where)
        began = time.monotonic()
        async with self._applying:
            turn = time.monotonic()
            await self._tiered_before(sent, whole)
            tiered = time.monotonic()
            sent, landed, landed_bytes = await self._land_by_state(sent, whole, reloads)
            landing = time.monotonic()
            current = self._store.current
            base = None if current is None else current.name
            done = await self._pool.run(
                apply_job,
                replace(self._plan(sent, whole, reloads), landed=landed),
                read=False if base is None else base,
                tables={f"p{at}": page.rows for at, page in enumerate(sent)} or None,
                result_pieces=apply_piece_bytes(self._store.max_bytes, sent, self._held_largest(base, sent)),
                result_minimum=APPLY_PIECE_MINIMUM_BYTES,
                result_grow_to=APPLY_PIECE_BYTES,
            )
            outcome: _Outcome = done.value
            worked = time.monotonic()
            version = f"c-{self._next}"
            let_went = worked
            try:
                files = await asyncio.to_thread(self._publish_change, version, base, outcome, done.segment, mark)
                published = let_went = time.monotonic()
                self._next += 1
                over = self._said_over(version, files)
                if outcome.let_go and done.segment is not None:
                    # the let-go's rows are files of this change's result: held open until its publish is done
                    let_gone, let_go_due = await self._let_go_after(version, outcome.let_go, done.segment)
                    over = over or let_go_due
                    let_went = time.monotonic()
            finally:
                if done.segment is not None:
                    await asyncio.to_thread(done.segment.close)
            closed = time.monotonic()
            changed = await self._regrown()
            regrown = time.monotonic()
        log.info(
            "copy applied a change",
            extra={
                "extra_data": {
                    "version": version,
                    "rows": outcome.rows,
                    "pages": len(sent),
                    "page_rows": sum(page.rows.num_rows for page in sent),
                    # part files of a full put in key order as they loaded (an older writer's: 0.96.2)
                    "parts_resorted": outcome.resorted,
                    # part files of a full taken as the parts they are written as, no row converted (Pace, 2026-12-02)
                    "parts_adopted": outcome.adopted,
                    # per-run pieces taken as is: their run list read from the writer's side file (order C11), or
                    # made from their own run column (an older writer's piece, no list): the second falls to 0 once
                    # the writer has rewritten every piece in the newer layout
                    "pieces_listed_from_side": outcome.lists_from_side,
                    "pieces_listed_from_rows": outcome.lists_from_rows,
                    "parts_written": len(outcome.parts) + len(outcome.staged),
                    # held parts whose rows the change read, probed for its keys or rewritten (order C4: only the
                    # parts whose run lists name the change's runs)
                    "parts_read": outcome.read,
                    "written_bytes": outcome.written_bytes + landed_bytes,
                    # the job's own writes (no landed bytes): with held_bytes they sum to its written bytes
                    "written_by_table": _by_table(outcome.tables),
                    "held_bytes": outcome.held_bytes,
                    "files": files,
                    # states a whole change landed a publish each before this one (_land_by_state)
                    "states_landed": sum(len(parts) for _, parts in landed),
                    # the apply worker's peak private memory while the change applied (0.96.2: judged during a job)
                    "worker_private_peak": self._pool.last_private,
                    "seconds": {
                        "waited_turn": round(turn - began, 3),
                        "tiered_before": round(tiered - turn, 3),
                        "landed_by_state": round(landing - tiered, 3),
                        "worker": round(worked - landing, 3),
                        "publish": round(published - worked, 3),
                        "let_go": round(let_went - published, 3),
                        "close": round(closed - let_went, 3),
                        "regrown": round(regrown - closed, 3),
                        "total": round(regrown - began, 3),
                    },
                }
            },
        )
        parts: dict[str, dict[str, bool]] = {}
        for table, part, _path in outcome.staged:
            parts.setdefault(table, {})[part] = True
        for table, part, name in outcome.parts:
            parts.setdefault(table, {})[part] = name is not None
        for table, landed_parts in landed:
            # written by the landing's own publishes, before this version: the change's parts all the same
            for part in landed_parts:
                parts.setdefault(table, {}).setdefault(part, True)
        self._count_let_go(let_gone)
        return Applied(
            version=version,
            parts=frozen((table, frozen(done_parts)) for table, done_parts in parts.items()),
            rows=outcome.rows,
            written_bytes=outcome.written_bytes + landed_bytes,
            worker=outcome.worker,
            files=files,
            merge_due=outcome.pack_due or over or bool(changed),
            let_go=let_gone,
            rules_changed=changed,
        )

    async def _land_by_state(
        self, pages: Sequence[ChangePage], whole: Collection[str], reloads: tuple[Reloaded, ...]
    ) -> tuple[list[ChangePage], tuple[tuple[str, frozenset[str]], ...], int]:
        """land each whole change of a table the version holds, loaded from a full's part files as they are, a part
        file at a time: one apply job and one publish each, on the version current then, the store settled after it
        (the superseded version retired, its replaced parts' files removed) before the next part is written. What is
        left of the change -- its other pages, the hooks, the mark, the table's leftover parts dropped -- applies after
        (:attr:`ApplyPlan.landed`).

        **Why** (Pace, 2026-12-01: approved, provided no state is ever served partial): a whole change wrote every new
        part into its result while the version it replaces held every old one, so a whole-table republish held two whole
        copies of the table in shared memory (2 x 2.5-3 GB at LSF size). A part at a time it holds the copy and one
        part's states (``test_whole_republish_holds_one_state_beside_the_copy``). A reader meanwhile may find some
        states new and some old, never a state partly either: each publish switches a part file's states whole, their
        held parts it did not write again dropped in the same publish.

        Only a change :func:`_loads_as_is` loads (part files, a split table keyed by its scope, nothing computed or
        respelled) of a table held a part a state (no pack, not held whole) is landed so, and only when it names more
        than one part file: a first load holds no old copy, and any other shape applies in one job as before. A failure
        part way leaves the states landed so far new and the rest as held (stale, never missing); the change raises.

        :param pages: the change's pages
        :ptype pages: Sequence[ChangePage]
        :param whole: the tables it replaces whole
        :ptype whole: Collection[str]
        :param reloads: a reload's staged tables (none landed so)
        :ptype reloads: tuple[Reloaded, ...]
        :return: the pages left to apply, each table landed with the parts its jobs wrote, and the bytes they wrote
        :rtype: tuple[list[ChangePage], tuple[tuple[str, frozenset[str]], ...], int]
        """
        current = self._store.current
        if current is None or reloads or not whole:
            return list(pages), (), 0
        candidates = [table for table in sorted(set(whole)) if self._lands_as_is(table, pages)]
        if not candidates:
            return list(pages), (), 0
        files = await asyncio.to_thread(version_files, self._store.root, current.name)
        stepping = [table for table in candidates if _held_by_state(_parts_of(files, table))]
        landed: list[tuple[str, frozenset[str]]] = []
        wrote = 0
        for table in stepping:
            written: set[str] = set()  # function-local: a part name a state's part, never a row
            for page in (page for page in pages if page.table == table):
                for at in range(page.rows.num_rows):
                    parts, size = await self._landed_part(table, ChangePage(PARTS, table, page.rows.slice(at, 1)))
                    written.update(parts)
                    wrote += size
            landed.append((table, frozenset(written)))
        done = frozenset(table for table, _ in landed)
        return [page for page in pages if page.table not in done], tuple(landed), wrote

    def _lands_as_is(self, table: str, pages: Sequence[ChangePage]) -> bool:
        """whether a whole change of ``table`` loads as is (:func:`_loads_as_is`, from the backend's own declarations:
        no row read) and names more than one part file."""
        rule = self._rules.get(table)
        mine = [page for page in pages if page.table == table]
        return (
            rule is not None
            and bool(mine)
            and all(page.kind == PARTS for page in mine)
            and sum(page.rows.num_rows for page in mine) > 1
            # a state's pieces land together, never a job a piece (each job switches its states whole)
            and not any(
                part is not None and tier_scope(part) is not None
                for page in mine
                for part in page.rows.column("part").to_pylist()
            )
            and rule.split
            and rule.scope_column in rule.key
            and rule.locator is None
            and self._pack_below == 0
            and not (self._columns is not None and self._columns.computed.get(table))
            and not any(name == table and columns for name, columns in self._instants)
            and not any(name == table and columns for name, columns in self._canonical)
        )

    async def _landed_part(self, table: str, page: ChangePage) -> tuple[frozenset[str], int]:
        """one part file of a whole change landed (:meth:`_land_by_state`): applied in the apply worker on the version
        current now, published as the next version, and the store settled; the parts written and their bytes."""
        current = self._store.current
        base = None if current is None else current.name
        plan = replace(self._plan([page], {table}), hooks=None, landing=frozenset({table}))
        done = await self._pool.run(
            apply_job,
            plan,
            read=False if base is None else base,
            tables={"p0": page.rows},
            result_pieces=apply_piece_bytes(self._store.max_bytes, [page], self._held_largest(base, [page])),
            result_minimum=APPLY_PIECE_MINIMUM_BYTES,
            result_grow_to=APPLY_PIECE_BYTES,
        )
        outcome: _Outcome = done.value
        version = f"c-{self._next}"
        try:
            await asyncio.to_thread(self._publish_change, version, base, outcome, done.segment, None)
            self._next += 1
        finally:
            if done.segment is not None:
                await asyncio.to_thread(done.segment.close)
        # the version it superseded retired and the replaced parts' files gone before the next part is written
        await asyncio.to_thread(self._store.settle)
        written = frozenset(part for name, part, out in outcome.parts if name == table and out is not None)
        return written, outcome.written_bytes

    async def _let_go_after(
        self, version: str, let_go: tuple[tuple[str, str], ...], segment: MappedSegment
    ) -> tuple[LetGone | None, bool]:
        """what a change's hooks let go, let go from its version in the apply worker and published right after it,
        under the same apply turn (the caller holds ``_applying``). A failure publishes nothing more and is said at
        ERROR: the change is published, and the copy keeps the rows until a later settle lets them go again.

        :return: what was let go (None on a failure), and whether a merge is due after it (small parts to pack, or
            more files than the bound)
        """
        files = segment.files
        plan = _LetGoPlan(
            root=str(self._store.root),
            schemas=tuple(self._schemas.items()),
            rules=tuple(self._rules.items()),
            instants=self._instants,
            canonical=self._canonical,
            let_go=tuple((table, str(files[name])) for table, name in let_go),
            pack_below=self._pack_below,
            pack_target=self._pack_target,
        )
        try:
            done = await self._pool.run(
                _let_go_job,
                plan,
                read=version,
                # as a merge: a piece of the least, each rewritten file growing its own, never a GiB held for the run
                result_pieces=APPLY_PIECE_MINIMUM_BYTES,
                result_minimum=APPLY_PIECE_MINIMUM_BYTES,
                result_grow_to=APPLY_PIECE_BYTES,
            )
        except Exception as exc:  # prawduct:allow prawduct/broad-except -- the change is published; what it let go waits for a later settle
            contain(
                exc,
                log=log,
                what="letting go what a change's settle let go failed; the copy keeps those rows until a later one",
                extra={"version": version, "tables": sorted(table for table, _ in let_go)},
                level="error",
            )
            return None, False
        outcome: _Outcome = done.value
        _log_let_go(version, outcome)
        published: str | None = None
        over = False
        try:
            if outcome.parts:
                published = f"c-{self._next}"
                count = await asyncio.to_thread(self._publish_change, published, version, outcome, done.segment, None)
                self._next += 1
                over = self._said_over(published, count)
        finally:
            if done.segment is not None:
                await asyncio.to_thread(done.segment.close)
        parts: dict[str, dict[str, bool]] = {}
        for table, part, name in outcome.parts:
            parts.setdefault(table, {})[part] = name is not None
        return (
            LetGone(
                version=published,
                parts=frozen((table, frozen(done_parts)) for table, done_parts in parts.items()),
                rows=frozen(outcome.lost),
            ),
            outcome.pack_due or over,
        )

    def _with_pieced(self, rules: Mapping[str, PartRule]) -> Mapping[str, PartRule]:
        """the declared rules, each pieced table (:attr:`_pieced`) held in tiers whatever its size: its rule at the
        floor."""
        declared = self._declared
        assert declared is not None  # noqa: S101 -- asked only with a declaration
        small = sorted(table for table in self._pieced if table in rules and rules[table].run_column is None)
        if not small:
            return rules
        tiered = declared.rules(dict.fromkeys(small, declared.floor), held=self._rules)
        return frozen({**rules, **{table: tiered[table] for table in small}}.items())

    async def _regrown(self) -> frozenset[str]:
        """hold the tables by the rules their sizes name now (``declared``), sized from the current version's manifest
        on a thread (no row read); the tables whose rule changed. Under the apply turn, so no change lands between."""
        if self._declared is None or self._store.current is None:
            return frozenset()
        current = self._store.current.name
        files = await asyncio.to_thread(version_files, self._store.root, current)
        now = self._with_pieced(self._declared.rules(_table_bytes(files, self._schemas), held=self._rules))
        changed = frozenset(table for table, rule in now.items() if table in self._rules and self._rules[table] != rule)
        if changed:
            self._rules = _checked(self._schemas, {**self._rules, **{table: now[table] for table in changed}})
            log.info(
                "copied per-run tables crossed the tier floor: each is cut in its new shape by the next change to it",
                extra={"extra_data": {"tables": {t: now[t].run_column is not None for t in sorted(changed)}}},
            )
        return changed

    @property
    def whole_settle_due(self) -> bool:
        """whether a whole settle is due (:meth:`defer_hooks_until_whole`), changes applying with no ``derive`` until
        it publishes.

        :return: True until :meth:`settle_whole` publishes
        :rtype: bool
        """
        return self._whole_due

    def defer_hooks_until_whole(self) -> None:
        """a whole settle follows (a start that read L3 whole, no checkpoint): until :meth:`settle_whole` publishes,
        each change applies with no ``derive``. The whole settle derives every scope from the copy as it then is, so a
        change's own derive before it is work thrown away (reports' first change after such a start is every row of
        the copy, and its settle was a whole settle of its own: 6-7 s at prod's size, measured 2026-11-17).

        :return: nothing
        :rtype: None
        :raises ValueError: for hooks with no ``derive_whole`` (:class:`WholeHooks`)
        """
        if not isinstance(self._hooks, WholeHooks):
            raise ValueError("a whole settle needs hooks with derive_whole (WholeHooks)")
        self._whole_due = True

    async def settle_whole(self) -> Applied | None:
        """settle the whole copy: in the apply worker, over every scope of the current version read in place, the
        hooks' ``derive_whole`` computes the derived tables, published with what it lets go as one version, under the
        apply turn, so no change lands between. Every change after it is derived as it applies.

        :return: what it published; None when the copy holds no version yet
        :rtype: Applied | None
        :raises ValueError: for hooks with no ``derive_whole``, or a settle deriving rows of a table it lets go of
        """
        with self._measured():
            return await self._settled_whole()

    async def _settled_whole(self) -> Applied | None:
        hooks = self._hooks
        if not isinstance(hooks, WholeHooks):
            raise ValueError("a whole settle needs hooks with derive_whole (WholeHooks)")
        async with self._applying:
            current = self._store.current
            if current is None:
                return None
            done = await self._pool.run(
                _settle_whole_job,
                replace(self._plan((), ()), hooks=hooks),
                read=current.name,
                # which derived tables it writes is the hooks' to find: a piece of the least, each file growing its
                # own (:data:`~threetears.core.collections.copy_pieces._APPLY_STORE_SHARE`'s why), never a GiB held for the settle's whole run
                result_pieces=APPLY_PIECE_MINIMUM_BYTES,
                result_minimum=APPLY_PIECE_MINIMUM_BYTES,
                result_grow_to=APPLY_PIECE_BYTES,
            )
            outcome: _Outcome = done.value
            version = f"c-{self._next}"
            try:
                files = await asyncio.to_thread(
                    self._publish_change, version, current.name, outcome, done.segment, None
                )
            finally:
                if done.segment is not None:
                    await asyncio.to_thread(done.segment.close)
            self._next += 1
            self._whole_due = False
            over = self._said_over(version, files)
            changed = await self._regrown()
        parts: dict[str, dict[str, bool]] = {}
        for table, part, name in outcome.parts:
            parts.setdefault(table, {})[part] = name is not None
        let_gone = LetGone(version=version, parts=EMPTY, rows=frozen(outcome.lost)) if outcome.lost else None
        self._count_let_go(let_gone)
        return Applied(
            version=version,
            parts=frozen((table, frozen(done_parts)) for table, done_parts in parts.items()),
            rows=outcome.rows,
            written_bytes=outcome.written_bytes,
            worker=outcome.worker,
            files=files,
            merge_due=outcome.pack_due or over or bool(changed),
            let_go=let_gone,
            rules_changed=changed,
        )

    def _held_largest(self, base: str | None, pages: Sequence[ChangePage]) -> Mapping[str, int]:
        """each table ``pages`` change and the largest file ``base`` holds of it (a part, its locator, its packs
        index), from the store's manifest: no file read. Empty for no base."""
        if base is None:
            return EMPTY
        return frozen(
            (
                table,
                self._store.largest_file_bytes(base, (table, f"{_LOCATED_PREFIX}{table}", f"{_PACKED_PREFIX}{table}")),
            )
            for table in sorted({page.table for page in pages})
        )

    def _said_over(self, version: str, files: int) -> bool:
        """whether a merge is due for a version holding more files than the bound: said at WARNING as the copy crosses
        it, and due only for a copy that packs (``pack_below``): one that packs none has no merge to make of it."""
        over = files > self._max_files
        if over and not self._over:
            log.warning(
                "the copy's version holds more files than its bound"
                + (": a merge packs its small parts" if self._pack_below > 0 else "; it packs none"),
                extra={"extra_data": {"version": version, "files": files, "max_files": self._max_files}},
            )
        self._over = over
        return over and self._pack_below > 0

    def reload_run(
        self,
        pool: SharedArrowPool,
        pages: Sequence[ChangePage],
        *,
        tables: Collection[str],
        scopes: Mapping[str, ReloadScope] = EMPTY,
        check: ApplyHooks | None = None,
    ) -> Coroutine[Any, Any, StagedReload]:
        """a reload's staging in ``pool``'s worker (the reload lane's, never the apply worker): ``tables``' rows cut
        into parts by their rules now, written into the store and held there until :meth:`publish_reload`.

        Returns the staging to await, holding the pages only until they are handed over: the caller lets its own go
        before awaiting it, so the serving process holds none of a reload's rows while it stages.

        :param pool: the reload lane's pool, over this backend's store
        :ptype pool: SharedArrowPool
        :param pages: the reload's rows pages
        :ptype pages: Sequence[ChangePage]
        :param tables: the tables it reloads (a table with no page is reloaded empty)
        :ptype tables: Collection[str]
        :param scopes: each table reloaded by scope and its values; every other is reloaded whole
        :ptype scopes: Mapping[str, ReloadScope]
        :param check: hooks run in the reload worker over the staged tables (what they derive is dropped)
        :ptype check: ApplyHooks | None
        :return: the staging
        :rtype: Coroutine[Any, Any, StagedReload]
        :raises ValueError: for a table the copy does not hold, a keys page, a page of a table not reloaded, or a
            scope of a table not reloaded or with no scope column
        """
        named = frozenset(tables)
        self._unknown(pages, named)
        wrong = sorted({page.table for page in pages if page.kind not in (ROWS, PARTS) or page.table not in named})
        if wrong:
            raise ValueError(f"a reload is rows pages of the tables it reloads, not pages of {wrong}")
        if scopes and any(page.kind == PARTS for page in pages):
            # a reload by scope checks each row's scope value (_reload_job); a full's part files load whole
            raise ValueError("a reload by scope is rows pages; a full's part files are reloaded whole")
        for table, scope in scopes.items():
            if table not in named:
                raise ValueError(f"a scope for {table!r}, a table the reload does not reload")
            if scope.column not in self._schemas[table].names:
                raise ValueError(f"{table} has no column {scope.column!r} to reload by")
        sent = [page for page in pages if page.rows.num_rows]
        plan = replace(self._plan(sent, named), hooks=None)
        rules = frozen((table, self._rules[table]) for table in sorted(named))
        running = pool.run(
            _reload_job,
            plan,
            tuple(sorted(scopes.items())),
            check,
            read=False,
            tables={f"p{at}": page.rows for at, page in enumerate(sent)} or None,
            result_pieces=reload_piece_bytes(self._store.max_bytes, sent),
            result_minimum=APPLY_PIECE_MINIMUM_BYTES,
            result_grow_to=APPLY_PIECE_BYTES,
        )
        return _staged(running, rules, frozen(scopes))

    def _publish_change(
        self, version: str, base: str | None, outcome: _Outcome, segment: MappedSegment | None, mark: int | None
    ) -> int:
        """publish a change's result on its base (a thread's: IO alone, each written part linked, never copied; a
        reload's staged parts linked from where it staged them); the files the version holds."""
        files = EMPTY if segment is None else segment.files
        by_table: dict[str, dict[str, Path | None]] = {}
        for table, part, path in outcome.staged:
            by_table.setdefault(table, {})[part] = Path(path)
        for table, part, name in outcome.parts:
            by_table.setdefault(table, {})[part] = None if name is None else files[name]
        if base is None:
            for table in self._schemas:
                by_table.setdefault(table, {})
        tables: dict[str, Any] = {
            table: Parts(schema=self._schema_of(table), parts=parts) for table, parts in by_table.items()
        }
        if mark is not None:
            tables[MARK_TABLE] = pa.table({"mark": pa.array([int(mark)], pa.int64())})
        self._store.publish(version, tables, base=base)
        return len(version_files(self._store.root, version))

    def _schema_of(self, table: str) -> pa.Schema:
        if table.startswith(_LOCATED_PREFIX):
            return Locator().located.schema
        if table.startswith(_PACKED_PREFIX):
            return _INDEX
        return self._schemas[table]

    async def merge(self) -> Merged | None:
        """one merge due, written in the apply worker and published as a version of its own, never between a change
        and the version showing it: a tier merge (:class:`MergePolicy`), the lowest level first, else the packing of
        one split table's small parts (a scope that came new and small, a pack a change emptied or a version over
        the file bound: ``copy_parts.pack_name``).

        :return: what it merged; None when none is due
        :rtype: Merged | None
        """
        if not any(rule.split for rule in self._rules.values()):
            return None
        began = time.monotonic()
        async with self._applying:
            current = self._store.current
            if current is None:
                return None
            done = await self._pool.run(
                _merge_job,
                _MergePlan(
                    root=str(self._store.root),
                    rules=tuple(self._rules.items()),
                    policy=self._merges,
                    schemas=tuple(self._schemas.items()),
                    pack_below=self._pack_below,
                    pack_target=self._pack_target,
                    max_files=self._max_files,
                    run_times=self._run_times,
                ),
                read=current.name,
                # which table merges is the worker's to find: a piece of the least, each merged file growing its own
                # to its rows (a pack's target, a tier's parts), never a GiB held for the merge's whole run
                result_pieces=APPLY_PIECE_MINIMUM_BYTES,
                result_minimum=APPLY_PIECE_MINIMUM_BYTES,
                result_grow_to=APPLY_PIECE_BYTES,
            )
            if done.value is None:
                if done.segment is not None:
                    await asyncio.to_thread(done.segment.close)
                return None
            outcome: _MergeOutcome = done.value
            table = outcome.table
            version = f"c-{self._next}"
            segment = done.segment
            if segment is None:
                raise RuntimeError(f"a merge of {table!r} wrote nothing")
            try:
                parts: dict[str, Path | None] = {
                    **dict.fromkeys(outcome.dropped),
                    **{part: segment.files[name] for part, name in outcome.written},
                }
                tables: dict[str, Parts] = {table: Parts(self._schemas[table], parts)}
                if outcome.index is not None or outcome.index_dropped:
                    index = None if outcome.index is None else segment.files[outcome.index]
                    tables[f"{_PACKED_PREFIX}{table}"] = Parts(_INDEX, {WHOLE_PART: index})
                await asyncio.to_thread(self._store.publish, version, tables, base=current.name)
                files = await asyncio.to_thread(lambda: len(version_files(self._store.root, version)))
            finally:
                await asyncio.to_thread(segment.close)
            self._next += 1
            self._said_over(version, files)
        written = tuple(part for part, _ in outcome.written)
        log.info(
            "copy merge",
            extra={
                "extra_data": {
                    "table": table,
                    "written": len(written),
                    "parts": len(outcome.dropped),
                    "files": files,
                    "seconds": round(time.monotonic() - began, 3),
                }
            },
        )
        return Merged(version=version, table=table, into=written[0], parts=outcome.dropped, written=written)

    async def close(self) -> None:
        """stop the apply worker.

        :return: nothing
        :rtype: None
        """
        await self._pool.close()


def _held_by_state(held: Collection[str]) -> bool:
    """whether a split table's held parts are each of one state (a scope's part, or a tier of one): none a pack or
    the table held whole, so a state's parts switch whole by its own parts alone (:meth:`SharedCopyBackend.
    _land_by_state`). False for a table held as nothing (a first load holds no old copy to bound)."""
    return bool(held) and WHOLE_PART not in held and not any(is_pack(part) for part in held)


def _table_bytes(files: Mapping[str, VersionFile], schemas: Collection[str]) -> Mapping[str, int]:
    """each table's bytes in a version: its parts' files' (``shared_arrow.version_files``' ``nbytes``), its schema
    file and the copy's own tables (a locator, a packs index, the mark) aside; 0 for a table holding none."""
    sizes = dict.fromkeys(schemas, 0)
    for name, held in files.items():
        table, separator, rest = name.partition(_PART_SEPARATOR)
        if separator and table in sizes and rest != _TABLE_SUFFIX:
            sizes[table] += held.nbytes
    return frozen(sizes.items())


def _instant_keys(
    schemas: Mapping[str, pa.Schema], rules: Mapping[str, PartRule], instants: Mapping[str, Collection[str]]
) -> tuple[tuple[str, frozenset[str]], ...]:
    """each table's instant key columns, as the plan carries them, each a text key column of a table the copy holds."""
    found: list[tuple[str, frozenset[str]]] = []
    for table, columns in sorted(instants.items()):
        if table not in rules:
            raise ValueError(f"instant columns for {table!r}, a table the copy does not hold")
        wrong = sorted(
            column
            for column in columns
            if column not in rules[table].key
            or not (
                pa.types.is_string(schemas[table].field(column).type)
                or pa.types.is_large_string(schemas[table].field(column).type)
            )
        )
        if wrong:
            raise ValueError(f"{table}: an instant kept in one spelling is a text key column, not {wrong}")
        if columns:
            found.append((table, frozenset(columns)))
    return tuple(found)


def _canonical_keys(
    schemas: Mapping[str, pa.Schema], rules: Mapping[str, PartRule], canonical: Mapping[str, Mapping[str, str]]
) -> tuple[tuple[str, tuple[tuple[str, str], ...]], ...]:
    """each table's canonical key columns and their types, as the plan carries them: each a text key column of a table
    the copy holds, of a type with one spelling (``arrow_keys.CANONICAL_CASTS``)."""
    found: list[tuple[str, tuple[tuple[str, str], ...]]] = []
    for table, columns in sorted(canonical.items()):
        if table not in rules:
            raise ValueError(f"canonical key columns for {table!r}, a table the copy does not hold")
        wrong = sorted(
            column
            for column, cast in columns.items()
            if column not in rules[table].key
            or cast not in CANONICAL_CASTS
            or not (
                pa.types.is_string(schemas[table].field(column).type)
                or pa.types.is_large_string(schemas[table].field(column).type)
            )
        )
        if wrong:
            raise ValueError(
                f"{table}: a key kept in one spelling is a text key column of type {sorted(CANONICAL_CASTS)}, not "
                f"{wrong}"
            )
        if columns:
            found.append((table, tuple(sorted(columns.items()))))
    return tuple(found)


def _check_computed(schemas: Mapping[str, pa.Schema], rules: Mapping[str, PartRule], columns: ColumnHooks) -> None:
    """refuse computed columns that are not non-key columns of a table the copy holds.

    :raises ValueError: for one
    """
    wrong = sorted(
        f"{table}.{column}"
        for table, names in columns.computed.items()
        for column in names
        if table not in rules or column not in schemas[table].names or column in rules[table].key
    )
    if wrong:
        raise ValueError(f"computed columns must be non-key columns of tables the copy holds: {wrong}")


def _checked(schemas: Mapping[str, pa.Schema], rules: Mapping[str, PartRule]) -> Mapping[str, PartRule]:
    """the rules, read-only, each of a table with a schema holding its columns."""
    for table, rule in rules.items():
        if table not in schemas:
            raise ValueError(f"a rule for {table!r}, a table with no schema")
        named = [*rule.key, *(c for c in (rule.scope_column, rule.locator, rule.run_column) if c is not None)]
        missing = sorted(set(named) - set(schemas[table].names))
        if missing:
            raise ValueError(f"{table}: its rule names columns its schema does not hold: {missing}")
    unruled = sorted(set(schemas) - set(rules))
    if unruled:
        raise ValueError(f"tables with no rule: {unruled}")
    return frozen(rules)
