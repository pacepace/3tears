"""file sets for the browser: one cut of one set's full, deltas and bundles, written on the shared volume at every
version, in a worker process.

**Why.** A report page loads its data whole in the browser and then stays current from small immutable files, so no
filter click reaches a pod and the edge holds every file (``design-frontend-full-and-delta-loads.md``; PLAN 2 chunk 06).
The pod writes them on every data move from the rows its copy already staged, never by re-querying. The format, the
merges, the names on the volume and why each is so are in :mod:`~threetears.core.collections.file_set_files`, the
worker's half; this is what a serving process calls.

**What a caller says.** A set's name and a cut (the reports pod: a report, and a state's code or ``whole``), and each
table's declared Arrow schema, key columns, merge kind (``newest`` or ``sequence``) and, for a sequence, its order
column (:class:`FileSetTable`); the tiering (:class:`FileSetSpec`: fan-out, default 10; one or two bundle levels; a new
full at 50% of the last one's bytes). Then, once, the cut's every row at its first version (:meth:`FileSetWriter.
write_full`; again after a reset's clear, so nothing names pre-reset data), and at every later version that version's
changed rows and deleted keys per table (:meth:`FileSetWriter.write_version`).

**CPU in a worker, Arrow across in shared memory.** Merges and Arrow writes are CPU, so they run in the caller's
:class:`~threetears.core.process_workers.ProcessWorkers`; the rows cross through the caller's
:class:`~threetears.core.shared_arrow.SharedArrowStore` hand-off (:meth:`~threetears.core.shared_arrow.SharedArrowStore.
hand`: written with the interpreter lock released, mapped read-only by the worker), never pickled. The serving process
only hands and waits; the hand-off is released whichever way the job ends.

**What it answers.** Each call answers the version's record (:class:`FileSetVersion`): the files it wrote and the live
chain (the newest full and every file after it), which :func:`live_files` gives in the SDK's ``files`` block shape.
Each file has its gzip stored beside it, made in the same job; :func:`file_set_gzip_path` names it for a server, which
sends it as is and never compresses per request.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from threetears.core.collections.file_set_files import (
    DELETED_COLUMN,
    MergeKind,
    TablePlan,
    file_set_dir,
    file_set_gzip_path,
    read_live_record,
    read_version_record,
    write_file_set_full_job,
    write_file_set_version_job,
)
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import HandedTables, SharedArrowStore

try:
    import pyarrow as pa

    _PYARROW = True
except ImportError:  # NOSILENT: the arrow extra is optional; a file set refuses without it, saying so
    _PYARROW = False

__all__ = ["FileSetSpec", "FileSetTable", "FileSetVersion", "FileSetWriter", "file_set_gzip_path", "live_files"]

#: a bundle's group, by default (the design's: at most 18 catch-up files at one level)
_FAN_OUT: Final = 10
#: a new full once the deltas since the last reach this share of its bytes, by default (the design's)
_FULL_SHARE: Final = 0.5
#: the columns no declared table may carry: the delete marker is the writer's, the most-recent flag the browser's
_RESERVED: Final = frozenset({DELETED_COLUMN, "most_recent_ind"})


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

    :ivar set_name: the set (reports: a report id); letters, digits, ``-``, ``_``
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
    :ivar live: the live chain at it, ``{version, files}``, each file as ``written``'s
    """

    version: int
    previous: int | None
    written: tuple[Mapping[str, Any], ...]
    live: Mapping[str, Any]

    @classmethod
    def decode(cls, raw: str) -> FileSetVersion:
        """a record as the worker answered it.

        :param raw: the record, JSON
        :ptype raw: str
        :return: the record
        :rtype: FileSetVersion
        """
        body = json.loads(raw)
        previous = body["previous"]
        return cls(
            version=int(body["version"]),
            previous=None if previous is None else int(previous),
            written=tuple(body["written"]),
            live=body["live"],
        )


def live_files(live: Mapping[str, Any], url_prefix: str) -> dict[str, Any]:
    """a live chain in the SDK's ``files`` block shape (``files.ts``' ``ReportFiles``), ``{version, files: [{kind,
    from, to, path}]}``: each path is ``<url_prefix>/<kind>/<from>-<to>``, which names the file
    ``<kind>/<from>-<to>.arrow`` under the cut's directory.

    :param live: a record's live chain (:attr:`FileSetVersion.live`, or :meth:`FileSetWriter.live`)
    :ptype live: Mapping[str, Any]
    :param url_prefix: where the cut's files are served, without a trailing ``/``
    :ptype url_prefix: str
    :return: the entry
    :rtype: dict[str, Any]
    """
    return {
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

    async def _run(self, tables: Mapping[str, Any], job: Any, *args: Any) -> FileSetVersion:
        handed: HandedTables | None = None
        if tables:
            handed = await asyncio.to_thread(self._handoff.hand, tables)
        try:
            plain = (
                None if handed is None else (handed.root, handed.handoff_id, tuple(handed.tables), int(handed.nbytes))
            )
            raw = await self._workers.run(job, *args, plain)
        finally:
            if handed is not None:
                await asyncio.to_thread(self._handoff.release, handed)
        return FileSetVersion.decode(raw)

    async def write_full(self, spec: FileSetSpec, version: int, rows: Mapping[str, Any]) -> FileSetVersion:
        """write the cut's full from every row it holds at ``version`` (its first version, or after a reset's clear),
        and make it the live chain alone. A table left out is empty.

        :param spec: the set's cut
        :ptype spec: FileSetSpec
        :param version: the version the rows are at, after the live one
        :ptype version: int
        :param rows: table -> every row (``pyarrow.Table`` of its declared columns)
        :ptype rows: Mapping[str, pyarrow.Table]
        :return: the version's record
        :rtype: FileSetVersion
        :raises ValueError: when the version is not after the live one
        """
        _check_known(spec, rows)
        names = {name: f"f{index}" for index, name in enumerate(sorted(rows))}
        handed = {names[name]: table for name, table in rows.items()}
        job_tables = tuple(sorted(names.items()))
        return await self._run(
            handed, write_file_set_full_job, str(self._root), spec.set_name, spec.cut, version, spec.plans(), job_tables
        )

    async def write_version(
        self, spec: FileSetSpec, version: int, rows: Mapping[str, Any], deletes: Mapping[str, Any]
    ) -> FileSetVersion:
        """write ``version``'s delta, and the bundle and full it fills; a version already written is answered as it
        stands, nothing written again.

        :param spec: the set's cut
        :ptype spec: FileSetSpec
        :param version: the version, after the live one
        :ptype version: int
        :param rows: table -> the rows the version wrote (``pyarrow.Table`` of its declared columns)
        :ptype rows: Mapping[str, pyarrow.Table]
        :param deletes: table -> the keys it deleted (``pyarrow.Table`` of its key columns)
        :ptype deletes: Mapping[str, pyarrow.Table]
        :return: the version's record
        :rtype: FileSetVersion
        :raises LookupError: when the cut has no full yet
        :raises ValueError: when the version is not after the live one, or a key is both written and deleted
        """
        _check_known(spec, {**rows, **deletes})
        handed: dict[str, Any] = {}
        changes: list[tuple[str, str | None, str | None]] = []
        for index, name in enumerate(sorted({*rows, *deletes})):
            written = rows.get(name)
            deleted = deletes.get(name)
            rows_name = deletes_name = None
            if written is not None and written.num_rows:
                rows_name = f"r{index}"
                handed[rows_name] = written
            if deleted is not None and deleted.num_rows:
                deletes_name = f"x{index}"
                handed[deletes_name] = deleted
            if rows_name is not None or deletes_name is not None:
                changes.append((name, rows_name, deletes_name))
        return await self._run(
            handed,
            write_file_set_version_job,
            str(self._root),
            spec.set_name,
            spec.cut,
            version,
            spec.plans(),
            tuple(changes),
            spec.fan_out,
            spec.levels,
            spec.full_share,
        )

    async def record(self, set_name: str, cut: str, version: int) -> FileSetVersion | None:
        """a version's record as written: the files it wrote and the live chain at it, or None when it has none. Every
        version's record is kept, so an older one still names the files it wrote.

        :param set_name: the set
        :ptype set_name: str
        :param cut: the cut
        :ptype cut: str
        :param version: the version
        :ptype version: int
        :return: the record
        :rtype: FileSetVersion | None
        """
        body = await asyncio.to_thread(read_version_record, self._root, set_name, cut, version)
        return None if body is None else FileSetVersion.decode(json.dumps(body))

    async def live(self, set_name: str, cut: str) -> Mapping[str, Any] | None:
        """the cut's live chain, or None before its first full: what :func:`live_files` shapes for the index.

        :param set_name: the set
        :ptype set_name: str
        :param cut: the cut
        :ptype cut: str
        :return: ``{version, files}``
        :rtype: Mapping[str, Any] | None
        """
        return await asyncio.to_thread(read_live_record, self._root, set_name, cut)


def _check_known(spec: FileSetSpec, tables: Mapping[str, Any]) -> None:
    unknown = sorted(set(tables) - set(spec.tables))
    if unknown:
        raise ValueError(f"file set {spec.set_name}/{spec.cut} declares no table {unknown}")
    for name, table in tables.items():
        if not isinstance(table, pa.Table):
            raise TypeError(
                f"file set {spec.set_name}/{spec.cut}: table {name!r} is given as Arrow rows, a pyarrow Table"
            )
