"""A copy follower's backend over the copy's worker backend: the follower's stages held as the pages of a change, and
each change applied in the apply worker (:class:`~threetears.core.collections.shared_copy.SharedCopyBackend`) through
its apply lane, a reload staged in the reload worker and published through the same lane.

**Why an adapter** (``design-copy-worker-backend.md``: the step the 3T-2 changelog left for later). A
:class:`~threetears.core.collections.copy_follower.CopyFollower` stages a change by name, page by page, beside the copy
(``stage_rows``, ``stage_keys``, ``unstage_keys``, ``copy_stage_keys``, ``move_stage``, ``drop_stage``) from a dozen sites in the follower, its checkpoint
load and the volume's fulls, then applies what it staged as one change (``apply_staged``). The worker backend takes a
change as its pages, in the order staged (:class:`~threetears.core.collections.shared_copy.ChangePage`), with the same
semantics as the staging tables it was moved from: a key's last page wins. So a stage here is its pages, held as given
(Arrow, the follower's own pages; nothing copied, cast or filtered in this process: the apply worker casts each page to
its table's columns and settles it), and an apply hands them over in order. The follower's staging sites stay as they
are, and so do the backends a test drives the follower over.

**A change's pages, in order.** Each :class:`~threetears.cache.duckdb.StagedChange` gives its keys stage's pages, then
its rows stage's: the in-process copy's apply deleted the keys staged, then inserted the rows staged, so a row staged for
a key named in the keys stage stands. Within a stage, pages keep the order they were staged in:

- ``stage_keys(rows_stage=)`` takes those keys' rows out of the rows stage: a keys page in it, after the rows it
  undoes (the keys are in the keys stage too, so a key not staged again is deleted, as before);
- ``unstage_keys`` takes keys out of the stages named: a leave page in each (``shared_copy.LEAVE``), so the change
  leaves those keys as the copy holds them. The follower names every stage of the change (``_leave_out``).

A table a whole change replaces (``whole``) is its rows stage's pages, the table replaced in the same version.

**Order and bounds** are the apply lane's (:class:`~threetears.core.collections.copy_lane.ApplyLane`): one change at a
time, in the order given, bounded, a dead worker replaced and its change given once more. A change that fails keeps its
stages, so the follower applies it again; one whose stages are gone raises ``LookupError`` (the follower reads it again).

**A reload from the volume** (decision 52; ``CopyFollower._reload_from_volume``) stages outside the pass lock and
swaps under it. :meth:`SharedCopyStages.prepare_staged` gives its pages to the reload lane
(:class:`~threetears.core.collections.copy_reload.ReloadLane`), held: they are cut into parts in the reload worker
while the apply lane applies every other table's changes, and the stage lets them go (the serving process holds none of
a reload's rows while it stages). The swap's :meth:`apply_staged` then lets it publish with the mark the follower took
under the lock: its staged parts linked in place of the table's, with any change given to the table since applied over
them, in one version. A reload the reload worker could not stage, or that was cancelled, has no stages left: the swap
raises ``LookupError`` and the follower looks for the full again. A per-state reload (a keys stage and a rows stage, not
whole) and any change the reload lane cannot take apply as an ordinary change through the apply lane, under the lock.

**A whole settle after a start that read L3 whole** (``copy_follower._SettlesWhole``). With hooks that derive whole
(``shared_copy.WholeHooks``), the follower's start tells this backend it read L3 whole
(:meth:`SharedCopyStages.defer_settles_until_whole`): the backend applies each change with nothing derived
(``SharedCopyBackend.defer_hooks_until_whole``) until the follower's first pass labelled with one stamp asks
:meth:`SharedCopyStages.settle_whole`, which derives every scope at once in the apply worker as one publish, a step of
the apply lane in its place in the order (``ApplyLane.settle_whole``).

**Calls and state.** The staging methods are called on threads (the follower's ``asyncio.to_thread``); they replace
the stages, a read-only mapping of read-only stages, whole under a lock, and nothing else: no CPU, no IO. The apply and
the reload's prepare are coroutines on the event loop the lanes serve. The prepared reloads are a tuple replaced whole
under the same lock; a stage dropped on a thread cancels its reload on the loop.
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, Any, Final

import pyarrow as pa

from threetears.core.cache.duckdb import STAGE_PREFIX, StagedChange
from threetears.core.collections.copy_follower import is_reload_stage
from threetears.core.collections.copy_key_work import (
    MERGED_PIECE_BYTES,
    StagedFullParts,
    merged_slot_of,
    merged_slot_plain,
)
from threetears.core.collections.copy_lane import ApplyLane
from threetears.core.collections.copy_key_work import RECORD_BUCKET, RecordSpec
from threetears.core.collections.copy_pieces import APPLY_PIECE_BYTES
from threetears.core.collections.copy_reload import Reload, ReloadLane
from threetears.core.collections.delta_files import CheckedFile
from threetears.core.declared import whole_read_block
from threetears.core.collections.shared_copy import (
    DROPS,
    KEYS,
    LEAVE,
    PARTS,
    ROWS,
    STORED,
    TRIM,
    Applied,
    ApplyHooks,
    ChangePage,
    ReloadScope,
    SharedCopyBackend,
    part_files_page,
    reload_of_states,
    ruled_schema,
)
from threetears.core.frozen_state import EMPTY, frozen, with_entry, without_entries
from threetears.core.process_memory import ArrowHeld, HolderSize, register_holder, unregister_holders
from threetears.core.shared_arrow import SharedLease
from threetears.interfaces.keyed.rows import DeclaredKey
from threetears.observe import get_logger

__all__ = ["SharedCopyStages"]

log = get_logger(__name__)

#: the hex digits of a table's schema digest (the checkpoint protocol's ``schema_digest``): the in-process copy's length
_DIGEST_CHARS: Final = 16


@dataclass(frozen=True, slots=True)
class _Stage:
    """one stage: its table and its pages, in the order staged; ``prepared`` once its pages went to the reload lane."""

    table: str
    pages: tuple[ChangePage, ...] = ()
    prepared: bool = False


@dataclass(frozen=True, slots=True)
class _Prepared:
    """a reload given to the reload lane held, for the stages it was staged from.

    :ivar stages: every stage naming it: those it was staged from, and each state's not yet published
    :ivar reload: the reload
    :ivar loop: the loop it was given on
    :ivar column: for a reload landed state by state (:meth:`SharedCopyStages.prepare_landing`), its table's scope
        column; None for a reload published whole
    :ivar states: each state's stage not yet published, and the scope value it names
    """

    stages: frozenset[str]
    reload: Reload
    loop: asyncio.AbstractEventLoop
    column: str | None = None
    states: Mapping[str, str] = EMPTY


def _named(stage: str) -> str:
    if not stage.startswith(STAGE_PREFIX):
        raise ValueError(f"a stage's name begins with {STAGE_PREFIX!r}, not {stage!r}")
    return stage


class SharedCopyStages:
    """a :class:`~threetears.core.collections.copy_follower.CopyFollower`'s backend (``FollowerBackend``,
    ``PreparesStaged``, and ``copy_checkpoint``'s checkpoint protocol) over ``backend``: each change applied in its apply
    worker through an apply lane of its own, each reload from the volume staged in a reload worker of its own (the
    module's docstring). The follower's ``queries`` read the store ``backend`` publishes in.

    Make it on the event loop it serves, as the pod starts or on a thread: the reload lane starts its fork server.

    :param backend: the copy's worker backend; every change and merge reaches it through this object's lane
    :ptype backend: SharedCopyBackend
    :param check: hooks run in the reload worker over each reload's staged tables (``ReloadLane(check=)``)
    :ptype check: ApplyHooks | None
    :param preload: modules the reload worker holds from its start (the check's among them)
    :ptype preload: Sequence[str]
    :param lane: the apply lane; None makes one over ``backend`` with its default bounds
    :ptype lane: ApplyLane | None
    :param reloads: the reload lane, over ``lane``; None makes one
    :ptype reloads: ReloadLane | None
    """

    def __init__(
        self,
        backend: SharedCopyBackend,
        *,
        check: ApplyHooks | None = None,
        preload: Sequence[str] = (),
        lane: ApplyLane | None = None,
        reloads: ReloadLane | None = None,
    ) -> None:
        self._backend = backend
        self._lane = ApplyLane(backend) if lane is None else lane
        self._reloads = ReloadLane(backend, self._lane, check=check, preload=preload) if reloads is None else reloads
        self._lock = threading.Lock()
        #: each stage held: replaced whole, under ``_lock``
        self._stages: Mapping[str, _Stage] = EMPTY
        #: the reloads given held, each for its stages: replaced whole, under ``_lock``
        self._prepared: tuple[_Prepared, ...] = ()
        #: the next place a change's first page takes (``ChangePage.places``): rising, so the changes a reload's watch
        #: keeps stay in order when applied over it together. On the loop alone
        self._places = 0
        #: each table kept across scopes the publishes since :meth:`take_derived_keys` last took them derived rows of,
        #: onto the key batches they named (``Applied.derived_keys``): replaced whole, on the loop alone
        self._derived_keys: Mapping[str, tuple[pa.Table, ...]] = EMPTY
        #: what the stages' pages keep alive, measured on the memory report's thread alone (:meth:`_pages_size`)
        self._measure = ArrowHeld()
        register_holder(self, "copy_stages.pages", SharedCopyStages._pages_size)

    def _pages_size(self) -> HolderSize:
        """the stages' pages held until their change is applied: the bytes they keep alive (each root buffer once:
        a page over a file of the shared store keeps its mapping, a page over a worker's answer keeps the answer), the
        pages, and the table holding most. One lookup a page seen before, never a walk of its rows.

        :return: its size
        :rtype: HolderSize
        """
        stages = self._stages
        tables = {stage.table for stage in stages.values()}
        found = self._measure.measure_by(
            (table, tuple(page.rows for stage in stages.values() if stage.table == table for page in stage.pages))
            for table in tables
        )
        pages = sum(len(stage.pages) for stage in stages.values())
        best = max(found.items(), key=lambda item: (item[1], item[0]), default=None)
        return HolderSize(nbytes=sum(found.values()), count=pages, top=None if best is None or not best[1] else best[0])

    @property
    def backend(self) -> SharedCopyBackend:
        """the copy's worker backend.

        :return: the backend
        :rtype: SharedCopyBackend
        """
        return self._backend

    @property
    def lane(self) -> ApplyLane:
        """the apply lane (its ``status()``).

        :return: the lane
        :rtype: ApplyLane
        """
        return self._lane

    @property
    def reloads(self) -> ReloadLane:
        """the reload lane (its ``status()``).

        :return: the lane
        :rtype: ReloadLane
        """
        return self._reloads

    async def start(self) -> None:
        """publish the copy's first version, every table empty and no mark, when the store holds none: the follower's
        reads (``queries``) then find a version before its first change, as they found the in-process copy's empty
        tables. On the event loop.

        :return: nothing
        :rtype: None
        """
        if self._backend.store.current is None:
            self._heard(await self._lane.apply(()))

    def _heard(self, applied: Applied | None) -> Applied | None:
        """count a publish's keys of the tables kept across scopes (``Applied.derived_keys``) for
        :meth:`take_derived_keys`. On the loop.

        :param applied: what a publish published; None for none
        :ptype applied: Applied | None
        :return: ``applied``
        :rtype: Applied | None
        """
        if applied is not None and applied.derived_keys:
            held = dict(self._derived_keys)  # function-local: the snapshot replaced whole below
            for table, keys in applied.derived_keys.items():
                held[table] = (*held.get(table, ()), keys)
            self._derived_keys = frozen(held)
        return applied

    def take_derived_keys(self) -> Mapping[str, pa.Table]:
        """the keys each table kept across scopes (``FollowedTable.across_scopes``) had rows derived, replaced or
        deleted by since the last call, by every publish of this copy (a change's, a reload's, a whole settle's), and
        forget them: what the follower's checkpoint patches each such table's one part by. On the loop: called by the
        follower right after the apply that published them, no await between.

        :return: each such table and its keys (its key columns as text, a key perhaps more than once), read-only;
            empty for none
        :rtype: Mapping[str, pyarrow.Table]
        """
        taken, self._derived_keys = self._derived_keys, EMPTY
        return frozen((table, pa.concat_tables(batches)) for table, batches in sorted(taken.items()))

    # -- staging: on a thread, the stages replaced whole --------------------------------------------------------------

    def _known(self, table: str) -> None:
        if table not in self._backend.schemas:
            raise ValueError(f"unknown table {table!r}")

    def _added(self, stage: str, table: str, pages: Sequence[ChangePage]) -> None:
        """``pages`` added to ``stage`` (made on first use), under the lock."""
        held = self._stages.get(stage)
        if held is None:
            held = _Stage(table)
        elif held.table != table:
            raise ValueError(f"stage {stage!r} is of {held.table!r}, not {table!r}")
        kept = tuple(page for page in pages if page.rows.num_rows)
        self._stages = with_entry(self._stages, stage, _Stage(table, held.pages + kept, held.prepared))

    def stage_rows(
        self,
        stage: str,
        table: str,
        rows: Any,
        key: Annotated[Sequence[str], DeclaredKey],
        *,
        unique_keys: bool = False,
    ) -> int:
        """add rows of ``table`` to ``stage``, made on first use: a rows page of the change, as given (the apply worker
        casts it to the table's columns and keeps each key's last row).

        :param stage: the stage, named with ``STAGE_PREFIX``
        :ptype stage: str
        :param table: the table
        :ptype table: str
        :param rows: the rows
        :ptype rows: pyarrow.Table
        :param key: the table's key columns
        :ptype key: Annotated[Sequence[str], DeclaredKey]
        :param unique_keys: no key repeats among the rows (not read: the worker settles every page alike)
        :ptype unique_keys: bool
        :return: the rows staged
        :rtype: int
        :raises ValueError: for an unknown table, a stage of another table or a name not a stage's
        """
        self._known(table)
        with self._lock:
            self._added(_named(stage), table, [ChangePage(ROWS, table, rows)] if rows.num_rows else [])
        return int(rows.num_rows)

    def stage_stored_rows(self, stage: str, table: str, rows: Any, key: Annotated[Sequence[str], DeclaredKey]) -> int:
        """add rows of ``table`` the pod reads back from its own files (a checkpoint's part) to ``stage``: a page of
        stored rows (``shared_copy.STORED``), applied as a rows page is with its text as stored. Why (owner's ruling,
        2026-12-14): only rows newly written take an instant's one spelling; a start loading what it holds pays no pass
        over a column for it.

        :param stage: the stage, named with ``STAGE_PREFIX``
        :ptype stage: str
        :param table: the table
        :ptype table: str
        :param rows: the rows
        :ptype rows: pyarrow.Table
        :param key: the table's key columns
        :ptype key: Annotated[Sequence[str], DeclaredKey]
        :return: the rows staged
        :rtype: int
        :raises ValueError: for an unknown table, a stage of another table or a name not a stage's
        """
        self._known(table)
        with self._lock:
            self._added(_named(stage), table, [ChangePage(STORED, table, rows)] if rows.num_rows else [])
        return int(rows.num_rows)

    def stage_part_file(
        self,
        stage: str,
        table: str,
        path: Path,
        *,
        rows: int,
        nbytes: int,
        starts: Any = None,
        lengths: Any = None,
        checked: CheckedFile | None = None,
        part: str | None = None,
        side: str | None = None,
    ) -> int:
        """add one of a full's part files to ``stage`` (as ``VolumeFulls.stage`` asks a backend that can): a page naming the
        file (``shared_copy.part_files_page``), never its rows. The apply worker maps the file and loads it as it is, a part
        at a time; the serving process reads none of it.

        Why (0.96.2, cobalt prod 2026-12-01): staged as rows, every zstd part of a table was decoded here and held
        until the table's apply (2.6-3 GB of lsf_projections), then written to the store again for the worker; at
        9,000,000 rows of its shape the serving process grew 1.4 GiB private (``test_volume_full_load``).

        :param stage: the stage, named with ``STAGE_PREFIX``
        :ptype stage: str
        :param table: the table
        :ptype table: str
        :param path: the part's file on the delta-files volume
        :ptype path: Path
        :param rows: the rows its manifest says it holds
        :ptype rows: int
        :param nbytes: its bytes on the volume
        :ptype nbytes: int
        :param starts: the first row of each range of it to take, ascending (a start's runs, ``volume_fulls``); None
            takes the whole file
        :ptype starts: pyarrow.Array | None
        :param lengths: each range's rows (with ``starts``)
        :ptype lengths: pyarrow.Array | None
        :param checked: the file as the start's plan verified it: the apply worker skips its hash while the file is
            still that one (``delta_files.checked_volume_body``); None verifies it
        :ptype checked: CheckedFile | None
        :param part: the copy's part the file is written as (``volume_fulls.STORE_LAYOUT``): the apply worker takes its
            bytes as that part when its rule holds the table so; None converts it
        :ptype part: str | None
        :param side: with ``part``, the piece's side file, absolute, whose footer carries its run list: the apply
            worker adopts a per-run piece by that list, and converts one with none (``shared_copy._side_run_list``)
        :ptype side: str | None
        :return: the rows staged
        :rtype: int
        :raises ValueError: for an unknown table, a stage of another table or a name not a stage's
        """
        self._known(table)
        page = part_files_page(
            table,
            str(path.absolute()),
            rows,
            nbytes,
            starts=starts,
            lengths=lengths,
            checked=checked,
            part=part,
            side=side,
        )
        with self._lock:
            self._added(_named(stage), table, [page])
        return int(rows) if lengths is None else int(pa.array(lengths, pa.int64()).to_numpy().sum())

    def stage_delta_file(
        self, stage: str, table: str, path: Path, *, rows: int, nbytes: int, checked: CheckedFile | None = None
    ) -> int:
        """add a delta file applied as it is (``copy_key_work.as_is_of``: its rows whole, each key once) to ``stage``:
        a page naming the file (``shared_copy.part_files_page``), after the stage's pages, its rows upserted. The apply
        worker reads it (its hash skipped while it is the file ``checked`` names); the serving process reads none of it.

        :param stage: the stage, named with ``STAGE_PREFIX``
        :ptype stage: str
        :param table: the table
        :ptype table: str
        :param path: the file on the delta-files volume
        :ptype path: Path
        :param rows: its rows (it holds no delete marker)
        :ptype rows: int
        :param nbytes: its bytes on the volume
        :ptype nbytes: int
        :param checked: the file as the as-is job verified it; None verifies it
        :ptype checked: CheckedFile | None
        :return: the rows staged
        :rtype: int
        :raises ValueError: for an unknown table, a stage of another table or a name not a stage's
        """
        self._known(table)
        page = part_files_page(table, str(path.absolute()), rows, nbytes, checked=checked)
        with self._lock:
            self._added(_named(stage), table, [page])
        return int(rows)

    def merged_rows_slot(self) -> tuple[str, str, int, int, str, bytes, int]:
        """a slot of the copy's store for one table's pass, as plain data (``copy_key_work.merged_slot_plain``): the
        copy's worker merges the pass there and writes its stage into it (``copy_key_work.merged_job`` with
        ``staging``); claimed by :meth:`merged_rows`, or let go by :meth:`discard_merged_rows`. Reserved a piece at a
        time (``SharedArrowStore.reserve_pieces``): counted against the store's bound as it grows. Blocking (a sweep):
        on a thread.

        Why the store (cobalt prod 2026-12-06, ``diagnosis-serving-cold-start-memory-2026-12-06``): the merge's rows
        came back to the serving process as one pickled ``bytes`` and were cut and held here until the apply: one pass
        of 1.44M rows took the serving process from 2.9 to 4.96 GiB for three minutes.

        :return: the slot
        :rtype: tuple[str, str, int, int, str, bytes, int]
        :raises SharedArrowFullError: when the store has no room for its first piece
        """
        slot = self._backend.store.reserve_pieces(MERGED_PIECE_BYTES, grow_to=APPLY_PIECE_BYTES)
        return merged_slot_plain(slot)

    def merged_rows_version(self) -> SharedLease:
        """the copy's current version, leased for one table's pass: the copy's worker reads the copy's rows of the
        pass's keys off it, by key (``copy_key_work.merged_job`` with ``held_at``), in the store its slot is in
        (:meth:`merged_rows_slot`). The caller releases it once the job is over or no longer awaited. Blocking (the
        version's lock taken): on a thread.

        Why (a whole load, 2026-12-06): the serving process read those rows and copied them to the worker; on a warm
        copy they are as many as the merged rows, and it held 3.1-3.9 GiB private, 2-2.7 GiB in blocks of 64 MiB or
        more.

        :return: the lease; ``lease.version.name`` names the version, ``self.backend.store.root`` its store
        :rtype: SharedLease
        :raises LookupError: when nothing is published
        """
        return self._backend.store.lease()

    def merged_rows(self, slot: tuple[str, str, int, int, str, bytes, int]) -> Mapping[str, Any]:
        """a merged slot's tables (``copy_key_work.merged_job``), claimed and mapped: each a table over the store's
        files, never read into this process. The claim is let go at once: a table staged from it keeps its files (the
        store counting them, ``MappedSegment``) until the stage lets it go, and the store's next sweep then removes
        them. Blocking (the files mapped): on a thread.

        :param slot: the slot (:meth:`merged_rows_slot`)
        :ptype slot: tuple[str, str, int, int, str, bytes, int]
        :return: its tables, by name
        :rtype: Mapping[str, pyarrow.Table]
        :raises LookupError: when the worker wrote nothing into it
        """
        segment = self._backend.store.claim(merged_slot_of(slot))
        if segment is None:
            raise LookupError(f"merged slot {slot[1]} holds nothing: its pass is read again")
        try:
            return frozen(dict(segment.tables))
        finally:
            segment.close()

    def discard_merged_rows(self, slot: tuple[str, str, int, int, str, bytes, int]) -> None:
        """let a merged slot go unclaimed (its job failed, was abandoned, or its worker died): whatever it holds goes.
        Harmless on a slot claimed already. Blocking (a sweep): on a thread.

        :param slot: the slot (:meth:`merged_rows_slot`)
        :ptype slot: tuple[str, str, int, int, str, bytes, int]
        :return: nothing
        :rtype: None
        """
        self._backend.store.discard(merged_slot_of(slot))

    def stage_keys(
        self,
        stage: str,
        table: str,
        key: Annotated[Sequence[str], DeclaredKey],
        keys: Any,
        *,
        rows_stage: str | None = None,
    ) -> int:
        """add keys of ``table`` to ``stage``, made on first use: a keys page (deleted, unless a row is staged for
        them); with ``rows_stage``, the rows it holds of them leave it (a keys page there too, after them).

        :param stage: the keys stage
        :ptype stage: str
        :param table: the table
        :ptype table: str
        :param key: its key columns
        :ptype key: Annotated[Sequence[str], DeclaredKey]
        :param keys: the keys, a column per key column, as text or typed
        :ptype keys: pyarrow.Table
        :param rows_stage: a rows stage of ``table`` to take these keys' rows out of; None for none
        :ptype rows_stage: str | None
        :return: the keys staged
        :rtype: int
        :raises ValueError: for an unknown table, a stage of another table or a name not a stage's
        """
        self._known(table)
        page = [ChangePage(KEYS, table, keys.select(list(key)))] if keys.num_rows else []
        with self._lock:
            self._added(_named(stage), table, page)
            if rows_stage is not None:
                self._added(_named(rows_stage), table, page)
        return int(keys.num_rows)

    def stage_drops(self, stage: str, table: str, key: Annotated[Sequence[str], DeclaredKey], keys: Any) -> int:
        """add keys of ``table`` a writer's copy-only drop removed to ``stage``, after its pages: a drops page
        (``shared_copy.DROPS``), deleted as a keys page is, each held row it deletes counted as let go by the apply
        (``SharedCopyBackend.let_go``). A later page writing a key again (a rows page) is the last word on it.

        :param stage: the stage, named with ``STAGE_PREFIX``
        :ptype stage: str
        :param table: the table
        :ptype table: str
        :param key: its key columns
        :ptype key: Annotated[Sequence[str], DeclaredKey]
        :param keys: the keys, a column per key column, as text or typed
        :ptype keys: pyarrow.Table
        :return: the keys staged
        :rtype: int
        :raises ValueError: for an unknown table, a stage of another table or a name not a stage's
        """
        self._known(table)
        page = [ChangePage(DROPS, table, keys.select(list(key)))] if keys.num_rows else []
        with self._lock:
            self._added(_named(stage), table, page)
        return int(keys.num_rows)

    def record_spec(self, table: str) -> RecordSpec | None:
        """what a merge builds ``table``'s record of recent deletes by (``SharedCopyBackend.record_spec``); None for a
        table the backend keeps no record of (``records=``).

        :param table: the table
        :ptype table: str
        :return: the spec, or None
        :rtype: RecordSpec | None
        """
        return self._backend.record_spec(table)

    def stage_record(self, stage: str, table: str, rows: Any) -> int:
        """add rows of ``table``'s record of recent deletes (``SharedCopyBackend.record_page``'s, built where the
        merge ran) to ``stage``, a stage of ``table``, after its pages: a rows page of the record table, so the record
        and the deletes it names publish in one change.

        :param stage: the stage, named with ``STAGE_PREFIX``
        :ptype stage: str
        :param table: the table the record is of
        :ptype table: str
        :param rows: the record's rows
        :ptype rows: pyarrow.Table
        :return: the rows staged
        :rtype: int
        :raises ValueError: for a table the backend keeps no record of, a stage of another table or a name not a
            stage's
        """
        name = self._backend.record_table(table)
        page = [ChangePage(ROWS, name, rows)] if rows.num_rows else []
        with self._lock:
            self._added(_named(stage), table, page)
        return int(rows.num_rows)

    def stage_record_trim(self, stage: str, table: str, minute: int) -> None:
        """add to ``stage``, a stage of ``table``, the trim of its record of recent deletes: every minute bucket wholly
        below ``minute`` is let go whole in the same change (``shared_copy.TRIM``), read off the version's manifest in
        the apply worker. One row, no row of the record read.

        :param stage: the stage, named with ``STAGE_PREFIX``
        :ptype stage: str
        :param table: the table the record is of
        :ptype table: str
        :param minute: the floor's wall minute: buckets below it go, its own stays
        :ptype minute: int
        :return: nothing
        :rtype: None
        :raises ValueError: for a table the backend keeps no record of, a stage of another table or a name not a
            stage's
        """
        name = self._backend.record_table(table)
        page = ChangePage(TRIM, name, pa.table({RECORD_BUCKET: pa.array([minute], pa.int64())}))
        with self._lock:
            self._added(_named(stage), table, [page])

    def unstage_keys(
        self, stages: Sequence[str], table: str, key: Annotated[Sequence[str], DeclaredKey], keys: Any
    ) -> int:
        """take keys out of these stages of ``table``: a leave page in each held (the change leaves them as the copy
        holds them, whatever the stage's pages before it said), the rest of each kept. A stage not held is skipped.

        :param stages: the stages
        :ptype stages: Sequence[str]
        :param table: the table
        :ptype table: str
        :param key: its key columns
        :ptype key: Annotated[Sequence[str], DeclaredKey]
        :param keys: the keys, a column per key column, as text or typed
        :ptype keys: pyarrow.Table
        :return: the keys given
        :rtype: int
        :raises ValueError: for an unknown table or a name not a stage's
        """
        self._known(table)
        named = [_named(stage) for stage in stages]
        if not keys.num_rows or not named:
            return 0
        page = ChangePage(LEAVE, table, keys.select(list(key)))
        with self._lock:
            for stage in named:
                if stage in self._stages:
                    self._added(stage, table, [page])
        return int(keys.num_rows)

    def copy_stage_keys(
        self,
        source: str,
        into: str,
        table: str,
        key: Annotated[Sequence[str], DeclaredKey],
        keys: Any,
        others: Any,
    ) -> int:
        """make ``into`` hold ``source``'s pages of ``keys`` alone, replacing what ``into`` held: the same pages, as
        references (no row copied), then a leave page of ``others``, ``source``'s other keys, so a change applied from
        ``into`` leaves them as the copy holds them. A ``source`` not held leaves ``into`` dropped. A stage given to the
        reload lane is never copied.

        **Why by the others here, and by the keys in DuckDB.** A stage here is page references, and this process does
        no CPU on rows (module docstring): filtering each page to ``keys`` would read every row of the stage. Naming
        the others costs one leave page and reads none, and is the path the replay proved. The in-process copy copies
        rows, so it copies only ``keys`` (``DuckDBBackend.copy_stage_keys``); both take both, so the follower has one
        call.

        :param source: the stage copied from
        :ptype source: str
        :param into: the stage made
        :ptype into: str
        :param table: the table
        :ptype table: str
        :param key: its key columns
        :ptype key: Annotated[Sequence[str], DeclaredKey]
        :param keys: the keys ``into`` keeps (DuckDB's way to the same stage); unused here
        :ptype keys: pyarrow.Table
        :param others: ``source``'s other keys, which ``into`` leaves, a column per key column, as text or typed
        :ptype others: pyarrow.Table
        :return: the keys kept
        :rtype: int
        :raises ValueError: for an unknown table, a name not a stage's, or a stage given to the reload lane
        """
        self._known(table)
        named, made = _named(source), _named(into)
        page = [ChangePage(LEAVE, table, others.select(list(key)))] if others.num_rows else []
        with self._lock:
            held = self._stages.get(named)
            if held is None:
                self._stages = without_entries(self._stages, (made,))
                return 0
            if held.prepared:
                raise ValueError(f"stage {source!r} went to the reload lane: it is never copied")
            self._stages = with_entry(self._stages, made, _Stage(held.table, held.pages))
            self._added(made, table, page)
        return int(keys.num_rows)

    def move_stage(self, source: str, into: str) -> None:
        """make ``source`` the stage ``into``: its pages under the new name (no row copied), replacing what ``into``
        held, and ``source`` gone; a ``source`` not held leaves ``into`` dropped. A stage given to the reload lane is
        never moved.

        :param source: the stage moved
        :ptype source: str
        :param into: its new name
        :ptype into: str
        :return: nothing
        :rtype: None
        :raises ValueError: for a name not a stage's, or a stage given to the reload lane
        """
        named, made = _named(source), _named(into)
        with self._lock:
            held = self._stages.get(named)
            if held is None:
                self._stages = without_entries(self._stages, (made,))
                return
            if held.prepared:
                raise ValueError(f"stage {source!r} went to the reload lane: it is never moved")
            self._stages = with_entry(without_entries(self._stages, (named,)), made, held)

    def drop_stage(self, *stages: str) -> None:
        """drop these stages (one not held is no error), and cancel a reload prepared from them.

        :param stages: the stages
        :ptype stages: str
        :return: nothing
        :rtype: None
        """
        dropped = frozenset(_named(stage) for stage in stages)
        with self._lock:
            cancelled = tuple(held for held in self._prepared if held.stages & dropped)
            # a reload cancelled takes every stage naming it (a reload landed by state is dropped by its states')
            gone = dropped.union(*(held.stages for held in cancelled))
            self._stages = without_entries(self._stages, gone)
            self._prepared = tuple(held for held in self._prepared if not held.stages & dropped)
        for held in cancelled:
            held.loop.call_soon_threadsafe(held.reload.cancel)

    def staged_stages(self) -> list[str]:
        """every stage held.

        :return: their names
        :rtype: list[str]
        """
        with self._lock:
            return sorted(self._stages)

    def schema_digest(self, table: str) -> str:
        """a digest of ``table``'s columns and their Arrow types, in order: a checkpoint part written under another is
        not loaded.

        :param table: the table
        :ptype table: str
        :return: the hex digest
        :rtype: str
        :raises ValueError: for an unknown table
        """
        self._known(table)
        schema = self._backend.schemas[table]
        text = "\n".join(f"{field.name}:{field.type}" for field in schema)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:_DIGEST_CHARS]

    # -- the apply and a reload's prepare: on the loop ------------------------------------------------------------------

    def _held(self, changes: Sequence[StagedChange]) -> list[tuple[StagedChange, _Stage | None, _Stage | None]]:
        """each change with its keys and rows stages, under the lock; ``LookupError`` for a stage not held."""
        with self._lock:
            stages = self._stages
        held: list[tuple[StagedChange, _Stage | None, _Stage | None]] = []
        for change in changes:
            self._known(change.table)
            found: list[_Stage | None] = []
            for name in (change.keys, change.rows):
                stage = None if name is None else stages.get(name)
                if name is not None and stage is None:
                    raise LookupError(f"stage {name!r} of {change.table!r} is not held: its change is read again")
                found.append(stage)
            held.append((change, found[0], found[1]))
        return held

    async def prepare_staged(self, changes: Sequence[StagedChange]) -> None:
        """give a reload's changes (each whole, staged under a reload stage, rows pages alone) to the reload lane held:
        cut into parts in the reload worker now, published by the :meth:`apply_staged` that swaps them in. Their stages
        let the pages go. Changes the reload lane cannot take (a per-state reload's keys, a stage not a reload's) are
        left staged, applied as any change.

        :param changes: the reload's changes
        :ptype changes: Sequence[StagedChange]
        :return: nothing
        :rtype: None
        :raises LookupError: when a stage is not held
        """
        held = self._held(changes)
        names = frozenset(stage for change in changes for stage in (change.keys, change.rows) if stage is not None)
        reloadable = bool(held) and all(
            change.whole
            and change.rows is not None
            and is_reload_stage(change.rows)
            and rows is not None
            and not rows.prepared
            and all(page.kind in (ROWS, STORED, PARTS) for page in rows.pages)
            for change, _keys, rows in held
        )
        if not reloadable:
            return
        pages = tuple(page for _change, _keys, rows in held if rows is not None for page in rows.pages)
        tables = frozenset(change.table for change in changes)
        reload = await self._reloads.reload(pages, tables=tables, held=True)
        with self._lock:
            # the pages are the reload lane's now; the stages say so, and are still the change's
            self._stages = _let_pages_go(self._stages, names)
            self._prepared = (*self._prepared, _Prepared(names, reload, asyncio.get_running_loop()))

    def lands_by_state(self, table: str, column: str) -> bool:
        """whether a reload of ``table`` can be published a state at a time (:meth:`prepare_landing`): this copy splits
        it by ``column`` with no locator, a part a scope value, so one value's parts swap in alone.

        :param table: the table
        :ptype table: str
        :param column: the table's scope column
        :ptype column: str
        :return: whether it can
        :rtype: bool
        """
        rule = self._backend.rules.get(table)
        return rule is not None and rule.scope_column == column and rule.locator is None

    async def prepare_landing(
        self, change: StagedChange, column: str, states: Mapping[str, str], *, states_only: bool = False
    ) -> bool:
        """give a whole table's reload (one whole change, staged under a reload stage, rows pages alone) to the reload
        lane held, to be published a state at a time: each state's stage (``states``, the stage named and the scope
        value it lands) is a change of its own to :meth:`apply_staged`, which publishes that state's staged parts with
        the rest of its call in one version (:meth:`_published`). Staged unpacked, a part a scope value. Taken by state
        only for a table this copy splits by ``column`` with no locator (:meth:`lands_by_state`); any other is prepared
        whole (:meth:`prepare_staged`) and ``False`` is answered: its change is the reload's own stage. Why (the owner's
        ruling of 2026-12-14): a copy follower lands each state of a reload in the pass that finds it quiet.

        ``states_only``: ``change`` holds the full's parts of ``states``' values alone (a reload of some states: a
        covered or lost file's, one held past the cap; order 5 of the label fix), staged under a reload stage with the
        copy's keys of them, which this does not take (the parts of a value published replace the version's parts of
        it whole). Only ever published by state: a table that cannot be is refused, never published whole (that would
        replace the table with those states alone).

        :param change: the reload's change
        :ptype change: StagedChange
        :param column: the table's scope column
        :ptype column: str
        :param states: each state's stage and the scope value it publishes
        :ptype states: Mapping[str, str]
        :param states_only: the change holds those states' parts alone
        :ptype states_only: bool
        :return: whether it is published state by state
        :rtype: bool
        :raises LookupError: when a stage is not held
        :raises ValueError: for a reload of some states of a table not landed by state, or naming none
        """
        by_state = bool(states) and self.lands_by_state(change.table, column)
        if not by_state:
            if states_only:
                raise ValueError(
                    f"the reload of some states of {change.table!r} cannot be published a state at a time: it is "
                    "never published whole"
                )
            await self.prepare_staged([change])
            return False
        ((_, _keys, rows),) = self._held([change])
        if not (
            (change.whole or states_only)
            and change.rows is not None
            and is_reload_stage(change.rows)
            and rows is not None
            and not rows.prepared
            and all(page.kind in (ROWS, STORED, PARTS) for page in rows.pages)
        ):
            raise LookupError(f"the reload of {change.table!r} is not a whole reload's rows: it is read again")
        named = frozenset(_named(stage) for stage in states)
        reload = await self._reloads.reload(
            rows.pages, tables=frozenset({change.table}), held=True, unpacked=frozenset({change.table})
        )
        with self._lock:
            self._stages = _let_pages_go(self._stages, (change.rows,))
            self._prepared = (
                *self._prepared,
                _Prepared(
                    frozenset({change.rows}) | named,
                    reload,
                    asyncio.get_running_loop(),
                    column=column,
                    states=frozen(states.items()),
                ),
            )
        return True

    async def staged_full_parts(self, stage: str, table: str, values: Collection[str] | None = None) -> StagedFullParts:
        """``table``'s full as the reload :meth:`prepare_staged` gave the reload lane from ``stage`` staged it, once
        staged (awaited here), and before it publishes: its parts' files in the store with the rule they were cut by,
        as plain data for a worker to read by key (``copy_key_work.merged_job``'s ``staged_full``). So the changes the
        table heard after its full fold onto the full before it is shown (owner's ruling of 2026-12-14). The reload
        holds the files until it publishes or ends. On the event loop.

        Why the reload's own parts: the reload worker cut the full into the store's layout already, in key order, a
        part a scope; read there by binary search they cost the changed keys, as a published version's do
        (``copy_key_work._held_in_version``). Before this they were reachable only by the publish.

        :param stage: the reload's rows stage (the name the follower staged the full under), or a state's stage of a
            reload landed state by state (:meth:`prepare_landing`)
        :ptype stage: str
        :param table: the table
        :ptype table: str
        :param values: only these scope values' parts (those of a reload landed state by state not yet published);
            None for every part
        :ptype values: Collection[str] | None
        :return: the staged parts, plain
        :rtype: tuple
        :raises LookupError: when no reload prepared from ``stage`` waits to publish, or it ended without staging (the
            follower reads its full again, never the copy's rows in its place)
        """
        with self._lock:
            prepared = next((held for held in self._prepared if stage in held.stages), None)
        if prepared is None:
            raise LookupError(f"no reload of {table!r} prepared from stage {stage!r} waits to publish")
        staged = await asyncio.shield(prepared.reload.staged)
        if staged is None:
            raise LookupError(f"the reload of {table!r} from stage {stage!r} ended without staging")
        reloaded = next((each for each in staged.reloads if each.table == table), None)
        if reloaded is None or reloaded.scope is not None:
            raise LookupError(f"the reload from stage {stage!r} staged no whole full of {table!r}")
        if values is not None:
            if prepared.column is None:
                raise LookupError(f"the reload of {table!r} from stage {stage!r} is not landed by state")
            # the parts of the values asked alone, by name: never another state's
            reloaded = reload_of_states(reloaded, ReloadScope(prepared.column, frozenset(values)))
        columns = ruled_schema(self._backend.schemas[table], reloaded.rule)
        return (reloaded.parts, reloaded.located, reloaded.packed, columns.serialize().to_pybytes())

    async def apply_staged(self, changes: Sequence[StagedChange], *, mark: int | None = None) -> int:
        """apply every change staged as one change, published as one version with ``mark``: through the apply lane,
        or, when the call names a reload :meth:`prepare_staged` or :meth:`prepare_landing` gave the reload lane (its
        stage, or some of its states' stages), that reload's publish with every other change of the call applied over
        it in the same version (:meth:`_published`). Its stages are dropped once applied.

        :param changes: each table's change
        :ptype changes: Sequence[StagedChange]
        :param mark: the change's mark, published beside it; None for none
        :ptype mark: int | None
        :return: the rows applied
        :rtype: int
        :raises LookupError: when a stage is gone (never staged, dropped, or its reload not staged): nothing applied,
            and the follower reads the change again
        :raises Exception: why the apply failed; its stages are kept, for the change to be applied again
        """
        names = frozenset(stage for change in changes for stage in (change.keys, change.rows) if stage is not None)
        with self._lock:
            # a prepared reload whose stages the call names: published with the rest of the call (order 4 of the
            # label fix's landing: a reload lands in the version of the pass that lands it)
            found = tuple(held for held in self._prepared if held.stages & names)
        if len(found) > 1:
            raise LookupError("a change names two prepared reloads: the change is read again")
        rest = changes
        if found:
            rest = [
                change
                for change in changes
                if not {stage for stage in (change.keys, change.rows) if stage is not None} & found[0].stages
            ]
        held = self._held(rest)
        if any(stage is not None and stage.prepared for _change, *stages in held for stage in stages):
            raise LookupError("a reload's stages went to the reload lane without it: the change is read again")
        pages: list[ChangePage] = []
        whole: set[str] = set()
        for change, keys, rows in held:
            if change.whole:
                # the table its whole change replaces, marked under the declared whole read that staged it, as the
                # in-process copy's apply empties it (DuckDBBackend.apply_staged): a StagedChange is whole only with
                # that kind (its __post_init__), set only where the follower, the checkpoint or the volume's full
                # declares the read. A keyed change marks nothing. The mark is the declared statement itself (the gate
                # covers a whole_read_block's body)
                if change.whole_kind == "schema_change":
                    with whole_read_block(
                        kind="schema_change",
                        reason="a schema change's complete rows replace the shared copy's table, so it is marked whole",
                        ruling="Pace 2026-11-12: a schema change reads whole; coordinator 2026-11-26: the shared copy's apply marks it whole under the same kind",
                        proof="packages/core/tests/unit/collections/test_copy_stages.py::test_the_apply_marks_a_table_whole_only_for_a_whole_change_never_on_a_keyed_pass",
                        speed="packages/core/tests/integration/test_copy_follower_whole_reads_live.py::test_stage_whole_speed_at_real_size",
                    ):
                        whole.add(change.table)
                elif change.whole_kind == "recovery":
                    with whole_read_block(
                        kind="recovery",
                        reason="a running copy's reload of one table from the writer's full on the volume replaces the shared copy's table, so it is marked whole",
                        ruling="Pace 2026-11-26: recovery reloads stay, but are never silent; the shared copy's apply marks the reloaded table whole under the same kind",
                        proof="packages/core/tests/unit/collections/test_copy_stages.py::test_the_apply_marks_a_table_whole_only_for_a_whole_change_never_on_a_keyed_pass",
                        speed="packages/core/tests/unit/collections/test_copy_follower_reset_from_volume.py::test_a_reload_from_the_volume_keeps_its_budget",
                    ):
                        whole.add(change.table)
                elif change.whole_kind == "rolling_upgrade":
                    with whole_read_block(
                        kind="rolling_upgrade",
                        reason="an older writer's whole record read mid-roll replaces the shared copy's table, so it is marked whole",
                        until="0.98.0",
                        ruling="Pace 2026-11-12: rolling_upgrade until 0.98.0 (moved from 0.96.0 to 0.97.0 by Pace 2026-11-30: 0.96.0 was an emergency minor for public API; to 0.98.0 by Pace 2026-12-02: a hub on 3tears older than 0.96.4 still records a migration this way mid-roll; kept in 0.97.0, derived 2026-12-03 from the 2026-11-12 rolling_upgrade ruling: a 0.97.0 copy reads what a 0.96.3 hub announces); coordinator 2026-11-26: the shared copy's apply marks it whole under the same kind",
                        proof="packages/core/tests/unit/collections/test_copy_stages.py::test_the_apply_marks_a_table_whole_only_for_a_whole_change_never_on_a_keyed_pass",
                        speed="packages/core/tests/integration/test_copy_follower_whole_reads_live.py::test_stage_whole_speed_at_real_size",
                    ):
                        whole.add(change.table)
                else:
                    with whole_read_block(
                        kind="cold_start",
                        reason="a cold start's or an operator's reset's complete rows replace the shared copy's table, so it is marked whole",
                        ruling="Pace 2026-11-12: the one full load is a true no-data cold start; coordinator 2026-11-26: the shared copy's apply marks it whole under the same kind, a reset being an operator's action",
                        proof="packages/core/tests/unit/collections/test_copy_stages.py::test_the_apply_marks_a_table_whole_only_for_a_whole_change_never_on_a_keyed_pass",
                        speed="packages/core/tests/integration/test_copy_follower_whole_reads_live.py::test_stage_whole_speed_at_real_size",
                    ):
                        whole.add(change.table)
            elif keys is not None:
                pages.extend(keys.pages)
            if rows is not None:
                pages.extend(rows.pages)
        if found:
            return await self._published(found[0], names, pages, frozenset(whole), mark)
        first, self._places = self._places, self._places + len(pages)
        applied = await self._lane.apply(_joined(pages, first), whole=whole, mark=mark)
        self._heard(applied)
        self._dropped(names)
        return int(applied.rows)

    # -- the whole settle after a start that read L3 whole: on the loop ------------------------------------------------

    def defer_settles_until_whole(self) -> bool:
        """the follower's start read L3 whole (``copy_follower._SettlesWhole``): until :meth:`settle_whole` publishes,
        each change applies with nothing derived (``SharedCopyBackend.defer_hooks_until_whole``). Whether a whole
        settle is due: False when the backend's hooks derive nothing whole.

        :return: whether :meth:`settle_whole` is due
        :rtype: bool
        """
        if not self._backend.derives_whole:
            return False
        self._backend.defer_hooks_until_whole()
        return True

    async def settle_whole(self) -> Applied | None:
        """settle the whole copy in the apply worker as one publish (``SharedCopyBackend.settle_whole``), as a step of
        the apply lane (``ApplyLane.settle_whole``): after the changes given before it, before those given after it,
        and a tier merge it makes due run before the next change, as a change's. On the event loop.

        :return: what it published; None when the copy holds no version yet
        :rtype: Applied | None
        :raises ValueError: as ``SharedCopyBackend.settle_whole``
        """
        return self._heard(await self._lane.settle_whole())

    async def _published(
        self,
        prepared: _Prepared,
        names: frozenset[str],
        pages: Sequence[ChangePage],
        whole: frozenset[str],
        mark: int | None,
    ) -> int:
        """a prepared reload's publish, with ``mark`` and the rest of its call (``pages``, ``whole``) over it in the
        same version; the call's stages dropped however it ends (the reload's pages went with it). A reload landed state
        by state publishes the states the call names; the others stay staged, the reload with them, until the last.

        :raises LookupError: when a reload landed by state is named by none of its states' stages, or its publish
            failed (its full is read again)
        """
        states = None
        last = True
        left: Mapping[str, str] = EMPTY
        if prepared.column is not None:
            landing = frozenset(value for stage, value in prepared.states.items() if stage in names)
            if not landing:
                raise LookupError(f"the reload of {sorted(prepared.reload.tables)} is landed by state: none was named")
            (table,) = prepared.reload.tables
            states = frozen([(table, ReloadScope(prepared.column, landing))])
            left = frozen((stage, value) for stage, value in prepared.states.items() if stage not in names)
            last = not left
        with self._lock:
            others = tuple(held for held in self._prepared if held is not prepared)
            self._prepared = (
                others if last else (*others, replace(prepared, stages=prepared.stages - names, states=left))
            )
        first, self._places = self._places, self._places + len(pages)
        try:
            try:
                applied = await asyncio.shield(
                    prepared.reload.publish(mark, pages=_joined(pages, first), whole=whole, states=states, last=last)
                )
                self._heard(applied)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                raise LookupError(
                    f"the reload of {sorted(prepared.reload.tables)} was not published ({type(exc).__name__}: {exc}); "
                    "its full is read again"
                ) from exc
        finally:
            # the reload's own stages go once its last state is published
            self._dropped(names | prepared.stages if last else names)
        return int(applied.rows)

    def _dropped(self, names: Collection[str]) -> None:
        with self._lock:
            self._stages = without_entries(self._stages, names)

    async def close(self) -> None:
        """stop the reload lane, the apply lane (applying what is queued) and the backend's worker.

        :return: nothing
        :rtype: None
        """
        with self._lock:
            prepared, self._prepared = self._prepared, ()
        for held in prepared:
            held.reload.cancel()
        await self._reloads.close()
        await self._lane.close()
        await self._backend.close()
        unregister_holders(self)


def _joined(pages: Sequence[ChangePage], first: int) -> tuple[ChangePage, ...]:
    """``pages`` joined by kind, table and columns, each joined page naming its pages' places (``ChangePage.places``,
    from ``first`` up, in the order given): the same change, crossing to the apply worker as a few pages.

    Why: each page crosses as a file of its own (``SharedArrowPool.run``'s hand-off), and the follower stages a big
    change a page of keys and a page of rows at a time: a commit of 25,000 keys in pages of 50 was some 1,900 files,
    past the process's open files. A joined page is its pages' chunks under one table: zero-copy, no row touched in
    this process; the worker slices it back into its places.

    :param pages: the change's pages, in order
    :ptype pages: Sequence[ChangePage]
    :param first: the first page's place: past every place a change before it was given
    :ptype first: int
    :return: the joined pages
    :rtype: tuple[ChangePage, ...]
    """
    groups: list[tuple[ChangePage, list[tuple[int, ChangePage]]]] = []
    for place, page in enumerate(pages, start=first):
        group = next(
            (
                held
                for lead, held in groups
                if (lead.kind, lead.table) == (page.kind, page.table) and lead.rows.schema.equals(page.rows.schema)
            ),
            None,
        )
        if group is None:
            groups.append((page, [(place, page)]))
        else:
            group.append((place, page))
    return tuple(
        ChangePage(
            lead.kind,
            lead.table,
            pa.concat_tables([page.rows for _place, page in held]),
            places=tuple((place, page.rows.num_rows) for place, page in held),
            # its pages' sizes summed, never measured here: a joined page is a chunk for each page it joined
            # (ChangePage's why). Arrow's nbytes counts each chunk's buffers, so the sum is the joined page's own
            nbytes=sum(page.nbytes for _place, page in held),
            file_bytes=sum(page.file_bytes for _place, page in held),
        )
        for lead, held in groups
    )


def _let_pages_go(stages: Mapping[str, _Stage], names: Collection[str]) -> Mapping[str, _Stage]:
    """``stages`` with each of ``names`` held marked prepared, its pages let go (the reload lane holds them)."""
    for name in names:
        stage = stages.get(name)
        if stage is not None:
            stages = with_entry(stages, name, _Stage(stage.table, (), prepared=True))
    return stages
