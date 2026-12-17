"""file sets for the browser: one cut of one set's full, deltas and bundles, written on the shared volume at every
version, in a worker process.

**Why.** A report page loads its data whole in the browser and then stays current from small immutable files, so no
filter click reaches a pod and the edge holds every file (``design-frontend-full-and-delta-loads.md``; PLAN 2 chunk 06).
The pod writes them on every data move from the rows its copy already staged, never by re-querying. The format, the
merges, the names on the volume and why each is so are in :mod:`~threetears.core.collections.file_set_files`, the
worker's half; this is what a serving process calls.

**What a caller says.** A set's name and a cut (the reports pod: ``<category>/<report_set>/<report>``, and a state's
code or ``whole``; a name is one to four plain segments joined by ``/``, each set in its own directory,
:func:`~threetears.core.collections.file_set_files.file_set_dir`), and each
table's declared Arrow schema, key columns, merge kind (``newest`` or ``sequence``) and, for a sequence, its order
column (:class:`FileSetTable`); the tiering (:class:`FileSetSpec`: fan-out, default 10; one or two bundle levels; a new
full at 50% of the last one's bytes). Then, once, the cut's every row at its first version (:meth:`FileSetWriter.
write_full`; again after a reset's clear, so nothing names pre-reset data), and at every later version that version's
changed rows and deleted keys per table, and the key prefixes it cleared (every key starting with given values gone,
written before its rows; :meth:`FileSetWriter.write_version`'s ``cleared``), each with the time of its data
(``data_time``, aware; the record and the live chain carry it under ``data_time``, :func:`~threetears.core.collections.
file_set_files.file_set_time`). Optionally, once a version is live, its first view (:meth:`FileSetWriter.write_first`):
the caller's own small tables of a page's default view, which the live chain lists while that version is live.

**CPU in a worker, Arrow across in shared memory.** Merges and Arrow writes are CPU, so they run in the caller's
:class:`~threetears.core.process_workers.ProcessWorkers`; the rows cross through the caller's
:class:`~threetears.core.shared_arrow.SharedArrowStore` hand-off (:meth:`~threetears.core.shared_arrow.SharedArrowStore.
hand`: written with the interpreter lock released, mapped read-only by the worker), never pickled. The serving process
only hands and waits; the hand-off is released whichever way the call ends, a cancel at any of its awaits included
(the call ends only once it is).

**Rows already in shared memory are lent, never copied again.** A caller whose rows are a worker's result it claimed
(a :class:`~threetears.core.shared_arrow.MappedSegment`) gives them as :class:`SegmentRows`: the writer's worker maps
the result's own files (:meth:`~threetears.core.shared_arrow.MappedSegment.lend`), so the rows are written once, by
the worker that made them, and the serving process writes nothing and runs no thread for them. Handed, they were
copied into a hand-off on a thread first: every written row twice (audit 2026-12-02, the reports pod's browser files).
Plain tables and lent rows mix in one call; only the plain ones are handed.

**What it answers.** Each call answers the version's record (:class:`FileSetVersion`): the files it wrote and the live
chain (the newest full and every file after it, and the live version's first view, or the newest older one it
carries), which :func:`live_files` gives in
the SDK's ``files`` block shape. Each file has its gzip stored beside it, made in the same job; :func:`file_set_gzip_path`
names it. Each cut keeps an index over its versions' times, in immutable blocks named from ``live.json``
(:meth:`FileSetWriter.live` with ``with_times``, shaped by :func:`live_files`), so a reader finds the files for a
chosen time with at most two fetches of immutable files and no server work; a write's answer carries that index as the
write left it (:attr:`FileSetVersion.times`), so a caller never reads ``live.json`` back after a write.
:meth:`FileSetWriter.record_at` answers the record that was live at a given time for tooling, from the records
themselves.

**What the write cost** (:attr:`FileSetVersion.costs`). A record a write answers (:meth:`FileSetWriter.write_full`,
:meth:`~FileSetWriter.write_version`, :meth:`~FileSetWriter.write_first`) carries the
:class:`~threetears.core.process_workers.JobCost` of the one worker job that wrote it, measured in the worker (CPU
seconds, wall seconds, peak memory added), so a caller accounts for its write stage without running the job itself. The
pool's own metrics count that job once, as any job (``ProcessWorkers.run_costed``): the cost here is the same measure,
handed on, never a second count. A write that raises carries its job's cost on the error
(``process_workers.job_cost``); one that fails before its job (a check, the hand-off) ran none. A record read back
(:meth:`~FileSetWriter.record`, :meth:`~FileSetWriter.record_at`) ran no job and carries none.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final


from threetears.core.collections.file_set_files import (
    ALREADY_EXISTED_KEY,
    DATA_TIME_KEY,
    DELETED_COLUMN,
    FILE_SET_KINDS,
    FileSetPositions,
    LentRows,
    MergeKind,
    PositionPairs,
    WRITTEN_BYTES_KEY,
    WRITTEN_GZIP_BYTES_KEY,
    TablePlan,
    VersionOvertakenError,
    file_set_dir,
    file_set_gzip_path,
    file_set_time,
    read_live_positions,
    read_live_record,
    read_record_at,
    read_version_record,
    write_file_set_first_job,
    write_file_set_full_job,
    write_file_set_version_job,
    written_totals,
)
from threetears.core.process_workers import JobCost, ProcessWorkers
from threetears.core.shared_arrow import HandedTables, MappedSegment, SharedArrowStore, result_grow_to

if TYPE_CHECKING:
    # the copy's type only: ``moved_rows`` imports this module, so this names it for the checker alone
    from threetears.core.collections.moved_rows import CopyAt

try:
    import pyarrow as pa

    from threetears.core.arrow_keys import PREFIX_WIDTH, KeyPrefixError, prefix_widths
    from threetears.core.collections.cut_fulls import (
        CutFull,
        CutFullRead,
        CutFullSpent,
        cut_full_rows_job,
        cut_own_bytes,
        read_columns,
    )

    _PYARROW = True
except ImportError:  # NOSILENT: the arrow extra is optional; a file set refuses without it, saying so
    _PYARROW = False

__all__ = [
    "FILE_SET_KINDS",
    "FileSetPositions",
    "FileSetSpec",
    "FileSetTable",
    "FileSetVersion",
    "FileSetWriter",
    "SegmentRows",
    "file_set_gzip_path",
    "live_files",
]

#: a bundle's group, by default (the design's: at most 18 catch-up files at one level)
_FAN_OUT: Final = 10
#: a new full once the deltas since the last reach this share of its bytes, by default (the design's)
_FULL_SHARE: Final = 0.5
#: the columns no declared table may carry: the delete marker is the writer's, the most-recent flag the browser's
_RESERVED: Final = frozenset({DELETED_COLUMN, "most_recent_ind"})
#: the most sources one file's positions name, and the most characters a source's name or a position has. Why: the
#: positions ride in every file's entry of ``live.json``, which every reader of a set fetches (a chain is up to about
#: 20 files), so they are bounded like the rest of it: a reports cut has a few pipeline tables, each position
#: ``{incarnation}:{N}`` about 60 characters, far inside both. A caller past them is passing data, not positions.
_POSITIONS_MAX: Final = 64
_POSITION_TEXT_MAX: Final = 128
#: room a full's read result takes beyond the bytes of the part files it may read (its IPC framing, a table of no
#: part): the reports pod's own spare for the same slot (``browser_files._SLOT_SPARE_BYTES``), lifted with it
_SLOT_SPARE_BYTES: Final = 1 << 20
#: the epoch, aware, that a read's newest instant in microseconds counts from
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class SegmentRows:
    """a table's rows given to the writer where they already are: one table of a worker's result the caller claimed
    (the module's "Rows already in shared memory are lent"). The writer's worker maps the result's file; nothing is
    copied.

    **Who holds the result.** The caller: it claimed the result and closes it, as ever, and keeps it open until the
    writer's call returns (the writer checks it is open, and lends it, :meth:`~threetears.core.shared_arrow.
    MappedSegment.lend`; it never closes it). The writer's worker holds the result's shared lock while it reads, so a
    caller cancelled mid-write may close the result at once: its files stay until the worker lets go and the first
    sweep after removes them; a result closed before the worker maps it fails that write, nothing written.

    :ivar segment: the claimed result
    :ivar table: the table's name in it
    """

    segment: MappedSegment
    table: str

    @property
    def rows(self) -> Any:
        """the rows as the caller's mapping holds them, for the writer's checks (counts, columns): no row is read.

        :return: the rows
        :rtype: pyarrow.Table
        :raises KeyError: when the result holds no such table, or is closed (a closed result holds none)
        """
        held = self.segment.tables.get(self.table)
        if held is None:
            raise KeyError(f"shared Arrow result {self.segment.name!r} holds no table {self.table!r} (or is closed)")
        return held


def _arrow_of(given: Any) -> Any:
    """a given table's rows: a ``pyarrow.Table`` as it is, lent rows as their result maps them (for checks only)."""
    return given.rows if isinstance(given, SegmentRows) else given


@dataclass(frozen=True, slots=True)
class FileSetTable:
    """one table of a set, as its files merge it (SDK ``merge.ts``' ``TableRule``).

    :ivar schema: its columns, declared: every row given is cast to it, never inferred
    :ivar key: the columns that name a row, sequence tables too
    :ivar kind: ``newest`` (the latest row per key) or ``sequence`` (every row kept, in ``order``'s order)
    :ivar order: a sequence's order column; None for a newest-value table
    """

    schema: Any
    key: tuple[str, ...]
    kind: MergeKind
    order: str | None = None

    def __post_init__(self) -> None:
        names = set(self.schema.names)
        if not self.key or not set(self.key) <= names:
            raise ValueError(f"a file set table's key {self.key!r} must name columns it has")
        if self.kind not in ("newest", "sequence"):
            raise ValueError(f"a file set table merges as 'newest' or 'sequence', not {self.kind!r}")
        if self.kind == "sequence" and (self.order is None or self.order not in names):
            raise ValueError("a sequence table names its order column, one it has")
        if names & _RESERVED:
            raise ValueError(f"a file set table may not declare {sorted(names & _RESERVED)}: the writer's or browser's")


@dataclass(frozen=True, slots=True)
class FileSetSpec:
    """one cut of one set, and how its files tier.

    :ivar set_name: the set (reports: ``<category>/<report_set>/<report>``): one to four segments joined by ``/``,
        each letters, digits, ``-``, ``_``; two names never share a directory (:func:`~threetears.core.collections.
        file_set_files.file_set_dir`)
    :ivar cut: the cut (reports: a state's code, or ``whole``); the same characters
    :ivar tables: table -> its declaration
    :ivar fan_out: files a bundle merges
    :ivar levels: bundle levels, 1 or 2
    :ivar full_share: a new full once the deltas since the last reach this share of its bytes
    """

    set_name: str
    cut: str
    tables: Mapping[str, FileSetTable]
    fan_out: int = _FAN_OUT
    levels: int = 1
    full_share: float = _FULL_SHARE
    _plans: tuple[TablePlan, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        file_set_dir(Path("."), self.set_name, self.cut)  # the names are checked where they become directories
        if self.fan_out < 2:
            raise ValueError("a bundle merges at least two files")
        if self.levels not in (1, 2):
            raise ValueError("a file set has one or two bundle levels")
        if not 0 < self.full_share:
            raise ValueError("a full's share is positive")
        if not self.tables:
            raise ValueError("a file set has a table")
        plans = tuple(
            (name, table.key, table.kind, table.order, bytes(table.schema.serialize().to_pybytes()))
            for name, table in sorted(self.tables.items())
        )
        object.__setattr__(self, "_plans", plans)

    def plans(self) -> tuple[TablePlan, ...]:
        """every table as it crosses to the worker: plain data.

        :return: the plans
        :rtype: tuple[TablePlan, ...]
        """
        return self._plans


@dataclass(frozen=True, slots=True)
class FileSetVersion:
    """one version's record: what it wrote, and the live chain at it.

    :ivar version: the version
    :ivar previous: the version before it, None for the first
    :ivar written: the files it wrote, each ``{kind, from, to, name, bytes, gzip_bytes}``: ``gzip_bytes`` is the
        stored gzip's size (:func:`file_set_gzip_path`), absent from a record written before gzips were stored
    :ivar live: the live chain at it, ``{version, data_time, files}``, each file as ``written``'s; a first view
        (:meth:`FileSetWriter.write_first`) last in both once one is written for the version; until then, the first
        view the chain carries from an older version (``to`` before ``version``), last in ``files`` only, when it
        carries one (:mod:`~threetears.core.collections.file_set_files`, "A first view carried")
    :ivar data_time: the time of the version's data, UTC (``data_time`` in the record and its live chain); None for a
        record written before times were recorded
    :ivar positions: the source positions the version starts from and reaches, as its writer gave them (each file in
        ``written`` and the live chain carries its own, :meth:`FileSetPositions.of`); both None when not recorded
    :ivar costs: what the worker job that wrote it cost, measured in the worker (module docstring, "What the write
        cost"): one for a write's answer, a version already written answered as it stands included (its job read it);
        none for a record read back. Not part of the record: never in its equality
    :ivar already_existed: whether this call found the record already written by another writer (another replica
        finished exactly this version, or its first view, first) and wrote no record itself: True then, False when
        this call wrote it (the default, and what a record read back answers). Why (owner's ruling 2026-12-04): a
        found record was answered as if written, so a caller counted a file it did not write as written. It describes
        the call, not the record: never stored (no record or ``live.json`` holds it) and never in its equality
    :ivar written_bytes: the total ``bytes`` of ``written``, its first view's included when it holds one: summed once
        in the worker as a write's answer is made (:data:`~threetears.core.collections.file_set_files.
        WRITTEN_BYTES_KEY`), and by :meth:`decode` for a record or answer that does not carry it (one read back, or a
        worker from before it). Why (2026-12-06): a caller tallying what a write wrote walked ``written`` itself.
        Derived from ``written``, so never in its equality; 0 for a record built by hand without it
    :ivar written_gzip_bytes: the total ``gzip_bytes`` of ``written`` likewise; an entry written before gzips were
        stored adds none
    :ivar times: the cut's time index as ``live.json`` holds it once the write ends, ``{blocks, open}`` exactly as
        :meth:`FileSetWriter.live` with ``with_times`` answers it under ``times`` (each block ``{kind: "times", from,
        to, name, bytes, gzip_bytes, earliest}``, each open entry ``{version, data_time}``, oldest first): made by the
        write from what it had in hand, so a caller hands a cut's chain on with its index, ``{**record.live, "times":
        record.times}`` for :func:`live_files`, and never reads ``live.json`` back. A write that moved nothing (its
        version already overtaken by a newer one, or a first view) answers the index it found there, which for an
        overtaken version is the newer version's. None for a record read back (:meth:`FileSetWriter.record`,
        :meth:`~FileSetWriter.record_at`): it describes the moment of a write, not the record, so it is never stored
        and never in its equality
    """

    version: int
    previous: int | None
    written: tuple[Mapping[str, Any], ...]
    live: Mapping[str, Any]
    data_time: datetime | None = None
    positions: FileSetPositions = field(default_factory=FileSetPositions)
    costs: tuple[JobCost, ...] = field(default=(), compare=False)
    already_existed: bool = field(default=False, compare=False)
    written_bytes: int = field(default=0, compare=False)
    written_gzip_bytes: int = field(default=0, compare=False)
    times: Mapping[str, Any] | None = field(default=None, compare=False)

    @classmethod
    def decode(cls, raw: str) -> FileSetVersion:
        """a record as the worker answered it; its written totals as the answer says them, else summed here.

        :param raw: the record, JSON
        :ptype raw: str
        :return: the record
        :rtype: FileSetVersion
        """
        body = json.loads(raw)
        previous = body["previous"]
        held = body.get(DATA_TIME_KEY)
        totals = (
            body if WRITTEN_BYTES_KEY in body and WRITTEN_GZIP_BYTES_KEY in body else written_totals(body["written"])
        )
        return cls(
            version=int(body["version"]),
            previous=None if previous is None else int(previous),
            written=tuple(body["written"]),
            live=body["live"],
            data_time=None if held is None else datetime.fromisoformat(held),
            positions=FileSetPositions.of(body),
            already_existed=bool(body.get(ALREADY_EXISTED_KEY, False)),
            written_bytes=int(totals[WRITTEN_BYTES_KEY]),
            written_gzip_bytes=int(totals[WRITTEN_GZIP_BYTES_KEY]),
            # a write's answer only: a stored record holds no index
            times=body.get("times"),
        )

    @property
    def first_view(self) -> Mapping[str, Any] | None:
        """the version's first view's entry (:meth:`FileSetWriter.write_first`), last in ``written`` once one is
        written, else None: what a caller tallying a first view's write counts, without walking ``written``.

        :return: ``{kind: "first", from, to, name, bytes, gzip_bytes}``, or None
        :rtype: Mapping[str, Any] | None
        """
        last = self.written[-1] if self.written else None
        return last if last is not None and last["kind"] == "first" else None


def live_files(live: Mapping[str, Any], url_prefix: str) -> dict[str, Any]:
    """a live chain in the SDK's ``files`` block shape (``files.ts``' ``ReportFiles``), ``{version, files: [{kind,
    from, to, path}]}``: each path is ``<url_prefix>/<kind>/<from>-<to>``, which names the file
    ``<kind>/<from>-<to>.arrow`` under the cut's directory.

    :param live: a record's live chain (:attr:`FileSetVersion.live`, or :meth:`FileSetWriter.live`)
    :ptype live: Mapping[str, Any]
    When ``live`` carries the time index (:meth:`FileSetWriter.live` with ``with_times``), the entry carries it too,
    under ``times``: ``{blocks: [{kind: "times", from, to, path, earliest}], open: [{version, data_time}]}``, each
    block's path ``<url_prefix>/times/<from>-<to>``, naming ``times/<from>-<to>.json`` (its gzip beside it,
    :func:`file_set_gzip_path` with kind ``times``). A reader finds a time's version from it with at most one block's
    fetch, then that version's record, ``versions/<v>.json``, names its chain
    (:mod:`~threetears.core.collections.file_set_files`, "The time index").

    :param live: a record's live chain (:attr:`FileSetVersion.live`, or :meth:`FileSetWriter.live`)
    :ptype live: Mapping[str, Any]
    :param url_prefix: where the cut's files are served, without a trailing ``/``: the caller's, one per set and cut
        (two sets of one report are served from two prefixes, as their files are two directories)
    :ptype url_prefix: str
    :return: the entry
    :rtype: dict[str, Any]
    """
    shaped: dict[str, Any] = {
        "version": str(live["version"]),
        "files": [
            {
                "kind": entry["kind"],
                "from": entry["from"],
                "to": entry["to"],
                "path": f"{url_prefix}/{str(entry['name']).removesuffix('.arrow')}",
            }
            for entry in live["files"]
        ],
    }
    times = live.get("times")
    if times is not None:
        shaped["times"] = {
            "blocks": [
                {
                    "kind": block["kind"],
                    "from": block["from"],
                    "to": block["to"],
                    "path": f"{url_prefix}/{str(block['name']).removesuffix('.json')}",
                    "earliest": block["earliest"],
                }
                for block in times["blocks"]
            ],
            "open": [{"version": entry["version"], DATA_TIME_KEY: entry[DATA_TIME_KEY]} for entry in times["open"]],
        }
    return shaped


class FileSetWriter:
    """writes file sets under one root, in the caller's workers, rows handed through the caller's shared store.

    :param root: the delta files' root, the shared volume (``delta_files_root()``)
    :ptype root: Path
    :param workers: the worker processes the merges and writes run in
    :ptype workers: ProcessWorkers
    :param handoff: the shared-memory store the rows cross through
    :ptype handoff: SharedArrowStore
    """

    def __init__(self, root: Path, *, workers: ProcessWorkers, handoff: SharedArrowStore) -> None:
        if not _PYARROW:
            raise RuntimeError("a file set needs pyarrow: install 3tears with the arrow extra")
        self._root = root
        self._workers = workers
        self._handoff = handoff

    async def _run(
        self, tables: Mapping[str, Any], job: Any, *args: Any, after: tuple[Any, ...] = ()
    ) -> FileSetVersion:
        """``job`` in a worker over ``tables`` (the job's name -> a ``pyarrow.Table`` or :class:`SegmentRows`): the
        plain tables handed (one hand-off, released whichever way the job ends), the lent ones crossing as their
        results' names alone (:data:`~threetears.core.collections.file_set_files.LentRows`), never copied. ``after``
        follows the rows' arguments (the positions), so the jobs' earlier arguments keep their places."""
        plain_tables = {name: table for name, table in tables.items() if not isinstance(table, SegmentRows)}
        lent = _lent({name: table for name, table in tables.items() if isinstance(table, SegmentRows)})
        handed: HandedTables | None = None
        if plain_tables:
            # the hand runs on a thread a cancel cannot stop: a caller cancelled meanwhile waits for it, and for the
            # release of what it made, before the cancel goes on. Awaited bare, the cancel left at once and the
            # hand-off the thread then made was never released: held in the store's room until the process ended
            handing = asyncio.ensure_future(asyncio.to_thread(self._handoff.hand, plain_tables))
            try:
                try:
                    await _wait_out(handing)
                except asyncio.CancelledError:
                    if handing.exception() is None:
                        await self._release(handing.result())
                    raise
                handed = handing.result()
            finally:
                # it holds the hand's error, which raises through this frame: let go, or the two are a cycle only a
                # full collection frees (frames_released's WHY)
                del handing
        try:
            plain = (
                None if handed is None else (handed.root, handed.handoff_id, tuple(handed.tables), int(handed.nbytes))
            )
            raw, cost = await self._workers.run_costed(job, *args, plain, lent, *after)
        finally:
            if handed is not None:
                await self._release(handed)
        return replace(FileSetVersion.decode(raw), costs=(cost,))

    async def _release(self, handed: HandedTables) -> None:
        """release a hand-off on a thread, to its end: a caller cancelled meanwhile waits for it, then the cancel goes
        on (:func:`_wait_out`), so a writer's call never returns, however it ends, with its hand-off unreleased. A
        worker still mapping it (its caller cancelled mid-job) keeps its files until it lets go
        (:meth:`~threetears.core.shared_arrow.SharedArrowStore.release`)."""
        releasing = asyncio.ensure_future(asyncio.to_thread(self._handoff.release, handed))
        try:
            try:
                await _wait_out(releasing)
            except asyncio.CancelledError:
                releasing.result()
                raise
            releasing.result()
        finally:
            # it holds the release's error, which raises through this frame: let go, or the two are a cycle only a
            # full collection frees (frames_released's WHY)
            del releasing

    async def write_full(
        self,
        spec: FileSetSpec,
        version: int,
        rows: Mapping[str, Any],
        *,
        data_time: datetime,
        reached: Mapping[str, str] | None = None,
        data_version: int | None = None,
    ) -> FileSetVersion:
        """write the cut's full from every row it holds at ``version`` (its first version, or after a reset's clear),
        and make it the live chain alone. A table left out is empty.

        :param spec: the set's cut
        :ptype spec: FileSetSpec
        :param version: the version the rows are at, after the live one
        :ptype version: int
        :param rows: table -> every row (``pyarrow.Table`` of its declared columns, or :class:`SegmentRows` lent
            from a claimed result)
        :ptype rows: Mapping[str, pyarrow.Table | SegmentRows]
        :param data_time: the time of the version's data, aware (held as UTC)
        :ptype data_time: datetime
        :param reached: source -> the opaque position the rows are at (:class:`FileSetPositions`), listed on the
            full, its record and the live chain; None lists none. A full has no ``start``: it holds every row.
        :ptype reached: Mapping[str, str] | None
        :param data_version: the caller's version of the data the rows were read at
            (:attr:`FileSetPositions.data_version`), listed on the full, its record and the live chain; None lists
            none. Apart from ``version``: a caller may list files at a number that names no data (a hand rebuild's)
        :ptype data_version: int | None
        :return: the version's record
        :rtype: FileSetVersion
        :raises VersionOvertakenError: (a ``ValueError``, from
            :mod:`~threetears.core.collections.file_set_files`) when the version is not after the live one
        :raises ValueError: when the time is naive, a position is not a short string (:func:`_crossing_positions`), or
            the data version is below 0
        :raises TypeError: when the data version is not an int
        """
        stamp = file_set_time(data_time)
        _check_known(spec, rows)
        reached_pairs = _crossing_positions(spec, "reached", reached)
        read_at = _crossing_data_version(spec, data_version)
        names = {name: f"f{index}" for index, name in enumerate(sorted(rows))}
        handed = {names[name]: table for name, table in rows.items()}
        job_tables = tuple(sorted(names.items()))
        return await self._run(
            handed,
            write_file_set_full_job,
            str(self._root),
            spec.set_name,
            spec.cut,
            version,
            stamp,
            spec.plans(),
            job_tables,
            # the data version only when given, so a full without one crosses to the worker as it always did
            after=(reached_pairs,) if read_at is None else (reached_pairs, read_at),
        )

    async def write_cut_full(
        self,
        spec: FileSetSpec | Callable[[], FileSetSpec],
        version: int,
        copy: CopyAt,
        tables: Sequence[tuple[str, str | None]],
        *,
        scope: str | None,
        time_columns: Sequence[str] = (),
        group_column: str | None = None,
        produce: Callable[[tuple[str, ...]], Awaitable[Mapping[str, Any]]] | None = None,
        last_time: datetime | None = None,
        reached: Mapping[str, str] | None = None,
        data_version: int | None = None,
    ) -> CutFull:
        """write a cut's full from the copy's own parts (a true cold start, or the rewrite after a reset's clear): the
        cut's rows of each copy table read by its scope in a worker (:func:`~threetears.core.collections.cut_fulls.
        cut_full_rows_job`), the caller's own tables made for the groups those rows name (``produce``), then
        :meth:`write_full` of them all, its rows lent where the read left them. The live chain moves to the full
        alone, as :meth:`write_full` moves it; the caller tells its readers from the record, as after any write.

        **Why one call** (the reports owner's ruling, 2026-12-11 22:33Z): a full is the one whole write of a cut, and
        its read is the store's layout; a consumer that read the parts itself kept a whole read and a write of its
        own. Here it says which tables, by which scope column, and what its own derived tables are.

        **Memory.** The read's worker holds one table's rows of the cut at a time (each written into the result slot
        before the next is read; :attr:`~threetears.core.collections.cut_fulls.CutFullRead.most_rows_held`), never
        another scope's part of a table split by the scope; the write's worker maps the result where it is and writes
        the cut's full as :meth:`write_full` does. So a call holds the cut's rows, bounded by its largest scope; calls
        at once are the caller's (one a worker). Nothing is spilled: the only file written is the full on the volume.

        **A spec learnt from ``produce``.** A caller may know its own tables' columns only once it has made them (the
        reports pod learns a derived table's schema from its first recompute): ``spec`` may then be a callable,
        evaluated before the read (the copy tables' columns, which it must not change) and again once ``produce`` has
        returned (the spec the full is written under). WHY a callable on the same parameter, not ``produce`` answering
        a spec too: the spec is the caller's state, so asking for it after ``produce`` adds no new answer shape to the
        call, and a caller holding a fixed spec passes it as before.

        **A crash part way.** Nothing is listed until :meth:`write_full`'s job renames ``live.json``: a call that
        fails or dies before leaves the cut's old version live and served (its result slot discarded or swept, a full
        file written once under its own name stands unlisted), and the next call for the version completes it (the
        version's full or record already there is taken as written, ``file_set_files``' write-once names).

        :param spec: the set's cut, or a callable answering it (evaluated before the read and after ``produce``)
        :ptype spec: FileSetSpec | Callable[[], FileSetSpec]
        :param version: the version the full is at, after the cut's live one
        :ptype version: int
        :param copy: the copy at the version the rows are read at, leased by the caller (``moved_rows.CopyAt``: its
            store's root, its version, each table's columns); its store is this writer's hand-off store
        :ptype copy: CopyAt
        :param tables: each copy table the cut holds (a table of ``spec``, its columns the spec's) and the column the
            cut slices it by, or None for a table shipped whole in every cut (a shared lookup)
        :ptype tables: Sequence[tuple[str, str | None]]
        :param scope: the cut's scope value (a state's code); None for a cut of every scope
        :ptype scope: str | None
        :param time_columns: the columns whose newest instant among the cut's rows is the version's data time
        :ptype time_columns: Sequence[str]
        :param group_column: the column whose distinct values in the cut's rows ``produce`` is given
        :ptype group_column: str | None
        :param produce: the caller's own tables of the cut (``spec``'s tables not in ``tables``: a pyarrow.Table or
            :class:`SegmentRows` each, kept open by the caller until this call returns), made for the groups the
            cut's rows name; None for none
        :ptype produce: Callable[[tuple[str, ...]], Awaitable[Mapping[str, Any]]] | None
        :param last_time: the cut's live data time, None before its first full: a version's data time is never before
            it
        :ptype last_time: datetime | None
        :param reached: source -> the position the rows are at (:meth:`write_full`'s)
        :ptype reached: Mapping[str, str] | None
        :param data_version: the caller's version of the data the rows are read at (:meth:`write_full`'s); None lists
            none
        :ptype data_version: int | None
        :return: the record, what the read answered and cost, and the data time written
        :rtype: CutFull
        :raises VersionOvertakenError: when the version is not after the live one (:meth:`write_full`); it and a
            ``VersionListedOtherwiseError`` carry the read's answer and cost (``cut_fulls.CutFullSpent.on``)
        :raises ValueError: when a table is not the spec's, ``produce`` answers a copy table or a table the spec
            (as evaluated after it) declares no table for, or the spec changed a copy table's columns meanwhile
        """
        before = spec() if callable(spec) else spec
        plain = []
        for name, scope_column in tables:
            declared = before.tables.get(name)
            if declared is None:
                raise ValueError(f"file set {before.set_name}/{before.cut}: {name!r} is not a table of its cut")
            columns = tuple(declared.schema.names)
            plain.append(
                (name, read_columns(columns, copy.schemas[name], scope_column, time_columns), columns, scope_column)
            )
        store = self._handoff
        # the read's result in pieces: the first sized to the cut's own parts, grown as the read writes past it (a
        # table's rows of a pack or an unsplit table, ``cut_own_bytes``' why), never every scope's files reserved up
        # front. A file past ``result_grow_to`` (a quarter of the store), or a store with no room for what is really
        # written, is refused loudly, naming the bytes it needed; nothing is written and the caller's cut stays as it
        # was
        cut_bytes = await asyncio.to_thread(cut_own_bytes, copy.root, copy.version, list(tables), scope)
        first = cut_bytes + _SLOT_SPARE_BYTES
        slot = await store.areserve_pieces(first, grow_to=result_grow_to(store.max_bytes, first))
        try:
            answer, read_cost = await self._workers.run_costed(
                cut_full_rows_job,
                copy.root,
                copy.version,
                tuple(plain),
                scope,
                tuple(time_columns),
                group_column,
                slot.plain(),
            )
        except BaseException:
            await store.adiscard(slot)
            raise
        read = CutFullRead.of(answer)
        segment = await store.aclaim(slot)
        reserved = 0 if segment is None else segment.reserved_bytes
        written_bytes = 0 if segment is None else segment.nbytes
        try:
            rows: dict[str, Any] = {}
            if segment is not None:
                rows.update((table, SegmentRows(segment, name)) for table, name in read.entries)
            own = {} if produce is None else dict(await produce(read.groups))
            copied = sorted(set(own) & {name for name, _scope in tables})
            if copied:
                raise ValueError(
                    f"file set {before.set_name}/{before.cut}: {copied} are copy tables, read here, not made"
                )
            rows.update(own)
            after = spec() if callable(spec) else spec
            _check_same_copy_tables(before, after, plain)
            data_time = _full_time(read.newest_micros, last_time)
            try:
                record = await self.write_full(
                    after, version, rows, data_time=data_time, reached=reached, data_version=data_version
                )
            except VersionOvertakenError as refused:
                # the refusal is the write's own, caught by its type as before; the read it follows still ran
                CutFullSpent(read, read_cost).onto(refused)
                raise
        finally:
            if segment is not None:
                await segment.aclose()
        return CutFull(
            record=record,
            read=read,
            read_cost=read_cost,
            data_time=data_time,
            reserved_bytes=reserved,
            written_bytes=written_bytes,
        )

    async def write_version(
        self,
        spec: FileSetSpec,
        version: int,
        rows: Mapping[str, Any],
        deletes: Mapping[str, Any],
        *,
        data_time: datetime,
        start: Mapping[str, str] | None = None,
        reached: Mapping[str, str] | None = None,
        cleared: Mapping[str, Sequence[Any]] | None = None,
        data_version: int | None = None,
    ) -> FileSetVersion:
        """write ``version``'s delta, and the bundle and full it fills; a version already written is answered as it
        stands, nothing written again.

        **A cleared prefix.** ``cleared`` says, per table, that every key starting with given values is gone: the
        change removed a key range whose keys the caller can no longer list (they are no longer in its copy). Each
        prefix is the key's first ``k`` columns, one prefix a row (``arrow_keys.checked_prefixes``' form); each table
        given holds one width's prefixes, so a table clearing two widths gives two. A table of no column is the empty
        prefix: every row of the table is cleared (a reset), and ``rows`` are the rows the change wrote after it. A
        version applies its clears, then its deletes, then its upserts, so ``rows`` may hold keys under a cleared
        prefix (the range written again) and a key both deleted and written ends written. The delta is
        listed as ``md`` (a bundle over it ``mb1``/``mb2``), which a reader from before clears refuses rather than
        mis-applies (:mod:`~threetears.core.collections.file_set_files`, "A file with clears is listed under a marked
        kind"): every reader of the set must know clears before a caller passes one. The file's bytes are the rows'
        and the prefixes', never the table's other rows.

        :param spec: the set's cut
        :ptype spec: FileSetSpec
        :param version: the version, after the live one
        :ptype version: int
        :param rows: table -> the rows the version wrote (``pyarrow.Table`` of its declared columns, or
            :class:`SegmentRows`)
        :ptype rows: Mapping[str, pyarrow.Table | SegmentRows]
        :param deletes: table -> the keys it deleted (``pyarrow.Table`` of its key columns, or :class:`SegmentRows`)
        :ptype deletes: Mapping[str, pyarrow.Table | SegmentRows]
        :param data_time: the time of the version's data, aware (held as UTC)
        :ptype data_time: datetime
        :param start: source -> the opaque position the version's changes start from (:class:`FileSetPositions`);
            None lists none. Every source it names, ``reached`` names too
        :ptype start: Mapping[str, str] | None
        :param reached: source -> the position they reach; None lists none. Both are listed on the delta, the
            bundle and full it fills (a full, ``reached`` only), the record and the live chain; a version already
            written is answered as it stands, with the positions its first writer listed
        :ptype reached: Mapping[str, str] | None
        :param cleared: table -> the key prefixes the version cleared from it, each a ``pyarrow.Table`` or
            :class:`SegmentRows` of the key's first ``k`` columns (any column order), one prefix a row, or of no
            column (every row), or of several widths (``arrow_keys.prefix_table_schema``, a delta file's cleared
            prefixes as ``delta_files.read_delta_key_rows`` answers them, given as they are); None clears none
        :ptype cleared: Mapping[str, Sequence[pyarrow.Table | SegmentRows]] | None
        :param data_version: the caller's version of the data the version's rows were read at
            (:attr:`FileSetPositions.data_version`), listed on every file the version writes, its record and the live
            chain; None lists none
        :ptype data_version: int | None
        :return: the version's record
        :rtype: FileSetVersion
        :raises LookupError: when the cut has no full yet
        :raises VersionOvertakenError: (a ``ValueError``, from
            :mod:`~threetears.core.collections.file_set_files`) when the version is not after the live one
        :raises ValueError: when the time is naive, a position is not a short string, ``start`` names a source ``reached`` does not, or a cleared
            prefix's columns are not a leading slice of its table's key or it holds a null
            (:class:`~threetears.core.arrow_keys.KeyPrefixError` for the first)
        """
        stamp = file_set_time(data_time)
        _check_known(spec, {**rows, **deletes})
        clears = _check_cleared(spec, cleared or {})
        start_pairs = _crossing_positions(spec, "start", start)
        reached_pairs = _crossing_positions(spec, "reached", reached)
        read_at = _crossing_data_version(spec, data_version)
        if start_pairs is not None:
            missing = sorted(set(dict(start_pairs)) - set(dict(reached_pairs or ())))
            if missing:
                raise ValueError(
                    f"file set {spec.set_name}/{spec.cut}: a delta that starts from sources {missing} says where "
                    "it reaches for them (reached)"
                )
        handed: dict[str, Any] = {}
        changes: list[tuple[str, str | None, str | None]] = []
        clear_names: list[tuple[str, tuple[str, ...]]] = []
        for index, name in enumerate(sorted({*rows, *deletes, *clears})):
            written = rows.get(name)
            deleted = deletes.get(name)
            rows_name = deletes_name = None
            if written is not None and _arrow_of(written).num_rows:
                rows_name = f"r{index}"
                handed[rows_name] = written
            if deleted is not None and _arrow_of(deleted).num_rows:
                deletes_name = f"x{index}"
                handed[deletes_name] = deleted
            prefix_names = [f"c{index}_{part}" for part in range(len(clears.get(name, ())))]
            handed.update(zip(prefix_names, clears.get(name, ()), strict=True))
            if prefix_names:
                clear_names.append((name, tuple(prefix_names)))
            if rows_name is not None or deletes_name is not None or prefix_names:
                changes.append((name, rows_name, deletes_name))
        return await self._run(
            handed,
            write_file_set_version_job,
            str(self._root),
            spec.set_name,
            spec.cut,
            version,
            stamp,
            spec.plans(),
            tuple(changes),
            spec.fan_out,
            spec.levels,
            spec.full_share,
            # the clears and the data version only when given, so a version without them crosses to the worker as it
            # always did
            after=(
                (start_pairs, reached_pairs, tuple(clear_names), read_at)
                if read_at is not None
                else (start_pairs, reached_pairs, tuple(clear_names))
                if clear_names
                else (start_pairs, reached_pairs)
            ),
        )

    async def write_first(self, spec: FileSetSpec, version: int, tables: Mapping[str, Any]) -> FileSetVersion:
        """write the live version's first view: ``first/<v>-<v>.arrow``, the caller's tables as a full's format (one
        plain IPC stream per table, in name order, rows as given, no ``_deleted``), its gzip beside it, written once. The
        version's record names it from then on, and the live chain lists it while the version is live; a newer version
        that writes none of its own carries it on, by name, in its chain (:mod:`~threetears.core.collections.
        file_set_files`, "A first view carried"), until one writes its own. A first view already written for
        the version stands and is the answer. Its entry reaches where its version's record does (``reached``, taken
        from the record: a first view takes no positions of its own, so it cannot disagree with its version).

        :param spec: the set's cut (its declared tables play no part: a first view's tables are the caller's)
        :ptype spec: FileSetSpec
        :param version: the live version
        :ptype version: int
        :param tables: table -> its rows (``pyarrow.Table``, or :class:`SegmentRows`; at least one column, no
            ``_deleted`` or ``most_recent_ind``)
        :ptype tables: Mapping[str, pyarrow.Table | SegmentRows]
        :return: the version's record, the first view in it
        :rtype: FileSetVersion
        :raises LookupError: when the cut has no full yet
        :raises ValueError: when the version is not the live one, or the tables are none or not well formed
        :raises TypeError: when a table is not a ``pyarrow.Table`` or :class:`SegmentRows`
        """
        _check_first(spec, tables)
        names = {name: f"v{index}" for index, name in enumerate(sorted(tables))}
        handed = {names[name]: table for name, table in tables.items()}
        return await self._run(
            handed,
            write_file_set_first_job,
            str(self._root),
            spec.set_name,
            spec.cut,
            version,
            tuple(sorted(names.items())),
        )

    async def record(self, set_name: str, cut: str, version: int) -> FileSetVersion | None:
        """a version's record as written: the files it wrote and the live chain at it, or None when it has none. Every
        version's record is kept, so an older one still names the files it wrote.

        :param set_name: the set, one to four plain segments joined by ``/``
        :ptype set_name: str
        :param cut: the cut
        :ptype cut: str
        :param version: the version
        :ptype version: int
        :return: the record
        :rtype: FileSetVersion | None
        :raises ValueError: when the set's name or the cut is not well formed
        """
        body = await asyncio.to_thread(read_version_record, self._root, set_name, cut, version)
        return None if body is None else FileSetVersion.decode(json.dumps(body))

    async def live(self, set_name: str, cut: str, *, with_times: bool = False) -> Mapping[str, Any] | None:
        """the cut's live chain, or None before its first full: what :func:`live_files` shapes for the index.

        :param set_name: the set, one to four plain segments joined by ``/``
        :ptype set_name: str
        :param cut: the cut
        :ptype cut: str
        :param with_times: add the cut's time index under ``times``, from the same read
            (:func:`~threetears.core.collections.file_set_files.read_live_record`)
        :ptype with_times: bool
        :return: ``{version, data_time, files}``, and ``times`` with ``with_times``
        :rtype: Mapping[str, Any] | None
        :raises ValueError: when the set's name or the cut is not well formed
        """
        return await asyncio.to_thread(read_live_record, self._root, set_name, cut, with_times=with_times)

    async def live_positions(self, set_name: str, cut: str) -> FileSetPositions | None:
        """where the cut's live chain stands per source: its newest ``reached`` (and a delta version's ``start``), from
        ``live.json`` alone, no data file opened (:func:`~threetears.core.collections.file_set_files.
        read_live_positions`); None before the cut's first full, both None when not recorded.

        :param set_name: the set, one to four plain segments joined by ``/``
        :ptype set_name: str
        :param cut: the cut
        :ptype cut: str
        :return: the positions
        :rtype: FileSetPositions | None
        :raises ValueError: when the set's name or the cut is not well formed
        """
        return await asyncio.to_thread(read_live_positions, self._root, set_name, cut)

    async def record_at(self, set_name: str, cut: str, at: datetime) -> FileSetVersion | None:
        """the record of the version that was live at ``at``: the newest version whose data's time is at or before
        it, or None when there is none. Reads the version records newest first until one fits, not the time index
        (:func:`~threetears.core.collections.file_set_files.read_record_at`, which says the cost). For tooling only,
        never a request path: a reader finds a time from the index :func:`live_files` gives.

        :param set_name: the set, one to four plain segments joined by ``/``
        :ptype set_name: str
        :param cut: the cut
        :ptype cut: str
        :param at: the time, aware
        :ptype at: datetime
        :return: the record, its first view in it when one was written
        :rtype: FileSetVersion | None
        :raises ValueError: when ``at`` is naive, or the set's name or the cut is not well formed
        """
        file_set_time(at)
        body = await asyncio.to_thread(read_record_at, self._root, set_name, cut, at)
        return None if body is None else FileSetVersion.decode(json.dumps(body))


def _full_time(newest_micros: int | None, last: datetime | None) -> datetime:
    """a full's data time: its rows' newest instant, never before the cut's last; the last with none; this moment with
    neither (the reports pod's ``browser_files._data_time``, lifted with the full)."""
    found = None if newest_micros is None else _EPOCH + timedelta(microseconds=newest_micros)
    moments = [moment for moment in (found, last) if moment is not None]
    return max(moments) if moments else datetime.now(UTC)


def _check_same_copy_tables(before: FileSetSpec, after: FileSetSpec, plain: Sequence[tuple[Any, ...]]) -> None:
    """refuse a spec evaluated after ``produce`` that changed a copy table's columns from those the read wrote (its
    rows were read in the first spec's columns): a caller's spec may learn its own tables, never move the copy's."""
    moved = sorted(
        name
        for name, _read, columns, _scope in plain
        if name not in after.tables or tuple(after.tables[name].schema.names) != columns
    )
    if moved:
        raise ValueError(f"file set {after.set_name}/{after.cut}: the spec changed copy tables {moved} during the full")


def _check_known(spec: FileSetSpec, tables: Mapping[str, Any]) -> None:
    unknown = sorted(set(tables) - set(spec.tables))
    if unknown:
        raise ValueError(f"file set {spec.set_name}/{spec.cut} declares no table {unknown}")
    for name, table in tables.items():
        if not isinstance(_arrow_of(table), pa.Table):
            raise TypeError(
                f"file set {spec.set_name}/{spec.cut}: table {name!r} is given as Arrow rows, a pyarrow Table or "
                "SegmentRows"
            )


def _check_cleared(spec: FileSetSpec, cleared: Mapping[str, Sequence[Any]]) -> dict[str, tuple[Any, ...]]:
    """the prefixes a version clears, checked before any job from their columns alone (no row read): each a table the
    set declares, given as Arrow rows whose columns are a leading slice of its key (none: the empty prefix); prefix
    tables with columns and no row left out.
    The worker checks the values (:func:`~threetears.core.arrow_keys.checked_prefixes`, and no null)."""
    if not isinstance(cleared, Mapping):
        raise TypeError(f"file set {spec.set_name}/{spec.cut}: cleared maps a table to its prefixes")
    kept: dict[str, tuple[Any, ...]] = {}
    for name, named in cleared.items():
        if isinstance(named, (pa.Table, SegmentRows)) or not isinstance(named, Sequence):
            raise TypeError(
                f"file set {spec.set_name}/{spec.cut}: table {name!r}'s cleared prefixes are a sequence of tables, "
                "one a width or one of several widths"
            )
        # a table of several widths (``arrow_keys.prefix_table_schema``: a delta file's cleared prefixes as
        # ``read_delta_key_rows`` answers them, or a slice of them) is split into one a width here: a filter by the
        # width and a select, no value respelled or cast
        given = [
            each
            for prefixes in named
            for each in (
                prefix_widths(_arrow_of(prefixes))
                if isinstance(_arrow_of(prefixes), pa.Table) and PREFIX_WIDTH in _arrow_of(prefixes).column_names
                else (prefixes,)
            )
        ]
        for prefixes in given:
            _check_known(spec, {name: prefixes})
            key = spec.tables[name].key
            columns = _arrow_of(prefixes).column_names
            if len(columns) > len(key) or set(columns) != set(key[: len(columns)]):
                raise KeyPrefixError(
                    f"file set {spec.set_name}/{spec.cut}: a prefix cleared from {name!r} names the key's first "
                    f"columns {list(key)} and no other, got {columns}"
                )
        # a table of no column is the empty prefix whatever its row count; any other with no row clears nothing
        held = tuple(
            prefixes for prefixes in given if _arrow_of(prefixes).num_rows or not _arrow_of(prefixes).num_columns
        )
        if held:
            kept[name] = held
    return kept


def _crossing_positions(spec: FileSetSpec, what: str, given: Mapping[str, str] | None) -> PositionPairs | None:
    """source positions as they cross to the worker (sorted pairs), checked: at most :data:`_POSITIONS_MAX` sources,
    each name and position a non-empty string of at most :data:`_POSITION_TEXT_MAX` characters. None stays None (no
    positions listed). Checked here, before any job, so a refused call writes nothing."""
    if given is None:
        return None
    where = f"file set {spec.set_name}/{spec.cut}: {what}"
    if not isinstance(given, Mapping):
        raise TypeError(f"{where} is a mapping of source -> position, got {type(given).__name__}")
    if len(given) > _POSITIONS_MAX:
        raise ValueError(f"{where} names {len(given)} sources, more than {_POSITIONS_MAX}")
    for source, position in given.items():
        for part, text in (("source", source), ("position", position)):
            if not isinstance(text, str):
                raise TypeError(f"{where}: a {part} is a string, got {type(text).__name__} ({source!r})")
            if not 0 < len(text) <= _POSITION_TEXT_MAX:
                raise ValueError(f"{where}: a {part} is 1 to {_POSITION_TEXT_MAX} characters, got {len(text)}")
    return tuple(sorted(given.items()))


def _crossing_data_version(spec: FileSetSpec, given: int | None) -> int | None:
    """the caller's data version as it crosses to the worker, checked: a whole number, not below 0 (a ``bool`` is no
    version). None stays None (none listed). Checked here, before any job, so a refused call writes nothing."""
    if given is None:
        return None
    if isinstance(given, bool) or not isinstance(given, int):
        raise TypeError(f"file set {spec.set_name}/{spec.cut}: data_version is an int, got {type(given).__name__}")
    if given < 0:
        raise ValueError(f"file set {spec.set_name}/{spec.cut}: data_version is not below 0, got {given}")
    return given


async def _wait_out(work: asyncio.Future[Any]) -> None:
    """wait for ``work`` (a thread's, which a cancel cannot stop) to end, through any cancel of the waiter, then raise
    that cancel, if one came. ``asyncio.wait``, not ``shield``: it never cancels ``work`` and never raises its error,
    which the caller reads from ``work``; a caller catches the cancel only to let go what ``work`` made, and re-raises
    it. Each further cancel while waiting nests one more wait, so the cancel always leaves, and only once ``work`` has
    ended."""
    try:
        await asyncio.wait({work})
    except asyncio.CancelledError:
        await _wait_out(work)
        raise


def _lent(tables: Mapping[str, SegmentRows]) -> LentRows:
    """lent rows as they cross: per result (in slot order), each job name and its table there, the result lent
    (:meth:`~threetears.core.shared_arrow.MappedSegment.lend`, which refuses a closed one or a table it lacks)."""
    by_slot: dict[str, tuple[MappedSegment, list[tuple[str, str]]]] = {}
    for name, given in sorted(tables.items()):
        by_slot.setdefault(given.segment.name, (given.segment, []))[1].append((name, given.table))
    crossing = []
    for slot_id, (segment, names) in sorted(by_slot.items()):
        lent = segment.lend({table for _, table in names})
        crossing.append((lent.root, slot_id, tuple(names)))
    return tuple(crossing)


def _check_first(spec: FileSetSpec, tables: Mapping[str, Any]) -> None:
    if not tables:
        raise ValueError(f"file set {spec.set_name}/{spec.cut}: a first view has a table")
    for name, table in tables.items():
        if not isinstance(name, str) or not name:
            raise ValueError(f"file set {spec.set_name}/{spec.cut}: a first view's table is named, got {name!r}")
        table = _arrow_of(table)
        if not isinstance(table, pa.Table):
            raise TypeError(
                f"file set {spec.set_name}/{spec.cut}: first view table {name!r} is given as Arrow rows, a pyarrow Table"
            )
        if not table.num_columns:
            raise ValueError(f"file set {spec.set_name}/{spec.cut}: first view table {name!r} has no columns")
        reserved = sorted(set(table.column_names) & _RESERVED)
        if reserved:
            raise ValueError(
                f"file set {spec.set_name}/{spec.cut}: first view table {name!r} may not carry {reserved}: "
                "the writer's or browser's"
            )
