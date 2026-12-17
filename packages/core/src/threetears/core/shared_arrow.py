"""Shared-memory Arrow between a serving process and its worker processes: one physical copy, no pickle, no disk.

**Why.** CPU work in a serving process belongs in worker processes, never on threads: a thread running Python holds
the interpreter lock and the event loop waits behind it. Two things then cost memory and time. A worker cannot read
the serving process's data (its DuckDB, say), and a copy in each worker multiplies the pod's memory by its workers.
And a worker's answer -- a table of rows -- comes back pickled, copied through a pipe and copied again. Both are
solved by writing Arrow IPC files into a memory-backed directory (``/dev/shm``, or a Kubernetes ``emptyDir`` with
``medium: Memory``: RAM, never a disk -- a pod has no scratch disk and must never spill to one) and memory-mapping
them: every process mapping a file shares its pages, and a mapped Arrow column IS the file's bytes.

**Three hand-offs, one owner.** The serving process owns the directory through one :class:`SharedArrowStore`:

- *Down, versions*: :meth:`SharedArrowStore.publish` writes a data version's tables once; workers map it read-only
  (:func:`read_version`) and run DuckDB over it without copying (:meth:`MappedTables.connect`). Each version is a
  directory holding a manifest that names its files, staged under a hidden name and renamed into place whole; the
  newest is current. The files themselves live in the parts directory, one directory per publish holding the files it
  wrote, never written again, and a version made from another (``base=``) names the other's files it keeps: a publish
  writes the files it changes and one manifest, whatever the version holds besides (:func:`version_files`).
- *Up, results*: :meth:`SharedArrowStore.reserve` gives a job a :class:`SegmentSlot` -- a small value that pickles
  over whatever channel hands the job to its worker -- the worker writes its result tables into it
  (:meth:`SegmentSlot.write`), and the serving process maps them (:meth:`SharedArrowStore.claim`): no row is pickled
  and none copied. The serving process owns every slot from reservation to release: it claims it, or discards it
  when the job failed, was abandoned or its worker died.

- *Down, per job*: :meth:`SharedArrowStore.hand` writes one job's input tables (a change's rows, say) into a hand-off
  of their own and gives back a :class:`HandedTables` -- the hand-off's name, its tables' names and its bytes, which
  pickle in a few hundred bytes however many rows it holds -- and the worker maps them read-only
  (:meth:`HandedTables.mapped`), no row copied. Handing tables through a ``ProcessPoolExecutor`` instead pickles them
  whole in one call on its feeder thread, which never lets the interpreter lock go: the serving process's event loop
  waits behind it (74-165 ms a change on cobalt prod, 2026-10-31). The write is Arrow IPC (pyarrow writes each batch
  with the lock released) and runs on the caller's thread, never the loop. The hand-off is released when the worker
  acknowledges -- its job's future is done, whether it returned, raised or its worker died
  (:meth:`SharedArrowStore.release`) -- and its files go once the worker no longer maps them.

**Nothing leaks, judged by state, never by time.** A reader of a version -- the serving process's lease
(:meth:`SharedArrowStore.lease`) handed with a job, and the worker while it maps the files -- holds a shared
``flock`` on the version's lock file, a worker mapping a hand-off holds one on the hand-off's, and a worker writing a
slot holds an exclusive one on its staging lock. The
operating system drops a lock when its holder closes it or dies. A sweep, after every publish, release, claim and
discard, deletes every version that is not current and that no reader holds, every result whose slot nobody owns, every
hand-off released that no worker maps, and every staging directory whose writer is gone. A part file goes when the
last version naming it is retired: a reader holding a version holds every file its manifest names. A new store removes
whatever the directory held that no live process holds (a container restarted in the same pod keeps its
``emptyDir``), part files no version it kept names among it, and a version written before manifests (a directory
holding its files itself) is read, kept while held and removed as any other. There is no timer and no TTL.

**A publish does what it changes.** The sweep a publish leaves -- superseded versions retired, their files removed --
runs after it returns, on the store's own thread: one at a time, a publish meanwhile asking for one
more, never a pile (:meth:`SharedArrowStore.settle` waits for it). A publish that finds no room sweeps first itself.

**Bounded.** A store is given the bytes it may hold, every version, result and hand-off together (``max_bytes``, set
below the volume's own limit, since a pod whose ``emptyDir`` passes its ``sizeLimit`` is evicted). An open slot counts at the
most it may take (its ``max_bytes``), and a hand-off being written at its own bound; a publish, a reservation or a
hand-off that would pass the bound, after a sweep, is refused
with :class:`SharedArrowFullError` and leaves nothing behind, and a worker's write that would pass its slot's bytes
is refused in the worker.

**Worker processes.** :class:`SharedArrowPool` runs jobs ``job(context, *args)`` in long-lived workers forked by
multiprocessing's fork server (:func:`threetears.core.processes.start_worker_server`, started as the pool is made),
never by the serving process: a serving process runs threads, whose locks a fork copies mid-hold, and a spawn is a
``fork_exec`` of the whole serving process under the interpreter lock, a loop stall as long as the process is large.
Each worker exits when the serving process dies. Each job may read a version, leased for the job's whole run, may be
handed tables (``tables=``, mapped as ``context.tables``), and may write a result, claimed back as a
:class:`MappedSegment`. A worker keeps the version it read last mapped between jobs and lets it go after any job that
finds a newer one current. A worker whose private memory (its anonymous pages: the mapped files are shared and not its
own) passes the pool's bound while a job runs hands what it freed back in place after the job; one still past the
bound then has its pool replaced, so what it allocated goes back to the system: the fresh workers start on a thread
while the old ones keep taking jobs, so no job waits for a start while a usable worker is left. A
reader's job (``reader=True``) is given the next free worker ahead of every background job waiting, and an ordinary
background job ahead of every whole rewrite's job waiting (:class:`JobKind`, set by :func:`job_kind`), first come first
served within each.

Guide: ``docs/shared-arrow.md``.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import contextvars
import ctypes
import enum
import fcntl
import functools
import gc
import hashlib
import json
import multiprocessing
import multiprocessing.connection
import os
import queue
import resource
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import Any, Final, Protocol, cast

from threetears.core.frozen_state import EMPTY, SortedMap, frozen, sorted_map, with_entries, with_entry, without_entries
from threetears.core.held_files import HeldFiles, directory_bytes, directory_files, files_batch, files_bytes
from threetears.core.eviction import (
    BUDGET_BYTES,
    EVICTED_AGE_SECONDS,
    EVICTED_BYTES,
    EVICTIONS,
    HELD_BYTES,
    HELD_ENTRIES,
    HITS,
    MISSES,
    REFUSALS,
    SIZING_FAILURES,
    Declared,
    Policy,
    Tier,
    policy_declare,
)
from threetears.core.loop_turns import LoopTurns
from threetears.core.process_workers import (
    JobCost,
    JobMeter,
    PlainCost,
    meter_job_cost,
    trace_job_allocations,
    with_job_cost,
)
from threetears.core._process_pool_internals import a_worker_died, kill_live_workers
from threetears.core.process_memory import (
    REPORT_SECONDS,
    HolderSize,
    job_name,
    job_running,
    register_holder,
    rss_anon_kib,
    start_memory_report,
    unregister_holders,
)
from threetears.core.processes import exit_with_parent, freeze_start_heap, name_process, start_worker_server
from threetears.interfaces.errors import PicklesWhole, sendable_error
from threetears.observe import (
    BuildOnce,
    FrozenWeakKeys,
    FrozenWeakSet,
    contain,
    frames_released,
    get_logger,
    remove_tree,
    slow_path,
)
from threetears.observe.metrics import counter, gauge, histogram


# pyarrow alone carries the store, its slots and hand-offs, and the pool: a process that never opens DuckDB (the hub,
# offloading its broker's work) needs no duckdb, and only the calls that open it say so
try:
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.ipc as ipc

    _ARROW_EXTRA: ImportError | None = None
except ImportError as exc:  # NOSILENT: the snapshot extra is optional; using shared Arrow says so
    _ARROW_EXTRA = exc

try:
    import duckdb

    from threetears.core.utils.duckdb_module import release_default_threads

    release_default_threads()

    # DuckDB scans a registered Arrow table through pyarrow.dataset's Scanner, importing the module (and what it
    # imports) at the first scan in the process, 25-70 ms inside a worker's first query; imported here, at boot
    import pyarrow.dataset  # noqa: F401

    _DUCKDB_EXTRA: ImportError | None = None
except ImportError as exc:  # NOSILENT: DuckDB over shared Arrow is optional; the calls that open it say so
    _DUCKDB_EXTRA = exc

__all__ = [
    "COLUMN_TOKENS_KEY",
    "FileTokens",
    "FollowingPin",
    "HandedTables",
    "JobContext",
    "JobKind",
    "JobResult",
    "MappedSegment",
    "MappedTables",
    "MappedVersion",
    "PartNamesUnknownError",
    "Parts",
    "RUN_LIST_KEY",
    "RUN_LIST_SCHEMA",
    "PiecedSlot",
    "PlainSlot",
    "ResultFileTooBigError",
    "SegmentGoneError",
    "SegmentSlot",
    "SharedArrowFullError",
    "SharedArrowPool",
    "SharedArrowStore",
    "SharedLease",
    "SegmentTables",
    "SharedVersion",
    "TablePartFiles",
    "TablePartNames",
    "TableParts",
    "VersionFile",
    "WriteStep",
    "column_print",
    "epochs_version",
    "serving_fallback_counted",
    "file_tokens",
    "in_pieces",
    "job_kind",
    "merge_parts",
    "merged_rows",
    "parts_apart",
    "plain_name",
    "private_bytes",
    "query_batches",
    "read_version",
    "result_grow_to",
    "run_list_of",
    "slot_of_plain",
    "stamped",
    "stamping",
    "table_parts",
    "version_files",
    "version_parts",
]

log = get_logger(__name__)

#: the store's four parts: published versions (each a manifest), the files they name, workers' results, and the tables
#: handed to one job each
_VERSIONS_DIR: Final = "versions"
_PARTS_DIR: Final = "parts"
_SEGMENTS_DIR: Final = "segments"
_HANDOFFS_DIR: Final = "handoffs"

#: the file in each version's directory naming its files: a header line, then one line a file,
#: ``{file name}\t{its directory under the parts directory}\t{its bytes}``
_MANIFEST_FILE: Final = "MANIFEST"
_MANIFEST_HEADER: Final = "shared-arrow manifest 1\n"

#: what a hand-off's bound adds to its tables' bytes when the caller names none: the file's schema and footer, and
#: per record batch its message and each buffer's padding (Arrow IPC pads every buffer to 8 bytes)
_HANDOFF_FILE_BYTES: Final = 64 << 10
_HANDOFF_BATCH_BYTES: Final = 4 << 10
_HANDOFF_COLUMN_BYTES: Final = 512

#: the file in each version's directory its readers hold a shared ``flock`` on, and in each staging directory its
#: writer holds an exclusive one on
_LOCK_FILE: Final = ".lock"

#: the file in each version's directory a reader that keeps the version mapped only for its next read (an idle
#: worker, :class:`_KeptVersions`) holds a shared ``flock`` on in place of :data:`_LOCK_FILE`: what tells a sweep the
#: version is held only as a cache, which the store revokes as soon as the version is superseded
#: (:meth:`SharedArrowStore.sweep`). Its modification time is when it stopped being current (:func:`_stamp_superseded`)
_CACHED_FILE: Final = ".cached"

#: the file in each version's directory the store holds an exclusive ``flock`` on while the version is current; each
#: reader keeping it mapped runs a thread waiting for a shared lock on it, and moves its mapping onto the current
#: version when it gets one: the store closes its lock once a sweep finds the version superseded and held only cached
_REVOKE_FILE: Final = ".revoke"

#: the file in each version's directory a publish that holds exactly its base's data writes, naming that base
#: (:meth:`SharedArrowStore.publish`'s ``same_data``: a copy's tier merges and packings, ``SharedCopyBackend.merge``,
#: and nothing else). Written in the version's own directory before it takes its name, so it is never carried into a
#: later version as a base's table or part would be: a version holds it only when its own publish said so. What a
#: :class:`FollowingPin` steps along. A version written by a build before this file existed has none, and is never
#: followed: a pin on it stays where it is, as every pin did before
_SAME_DATA_FILE: Final = ".same-data"

#: the newest publishes whose same-data chain the store remembers (:class:`FollowingPin`, ``follow``): a pin asked for
#: a version a publish or two old (the moment between a caller naming the current version and its follow) is moved at
#: the take onto the current version when the two hold the same data. A fixed few, whatever the publishes or the pins
_CHAIN_KEPT: Final = 16

#: the file in the versions directory naming the current version
_CURRENT_FILE: Final = "CURRENT"


class _Entry(enum.StrEnum):
    """each kind of entry a store holds, by what it is doing: what its eviction policy is declared for
    (:data:`_EVICTION`)."""

    CURRENT_VERSION = "current_version"
    VERSION_BEING_PUBLISHED = "version_being_published"
    VERSION_IN_USE = "version_in_use"
    VERSION_CACHED = "version_cached"
    VERSION_UNHELD = "version_unheld"
    PART_FILE = "part_file"
    OPEN_SLOT = "open_slot"
    CLAIMED_RESULT = "claimed_result"
    UNCLAIMED_RESULT = "unclaimed_result"
    HANDOFF = "handoff"
    STAGING = "staging"


#: every kind of entry's eviction policy, in the one vocabulary of the cache tiers (``threetears.core.eviction``;
#: Pace, 2026-11-15: eviction depends on what an entry is doing, and there is no default, as with the L1). Declared as
#: the module is imported (:func:`~threetears.core.eviction.policy_declare`): a kind with no policy here fails the import,
#: never taken as KEEP; ``test_shared_arrow_eviction`` lists every kind and its policy (``policies_declared(Tier.SHARED)``).
#: The store evicts only kinds declared EVICTABLE.
_EVICTION: Final[Mapping[_Entry, Declared]] = MappingProxyType(
    {
        _Entry.CURRENT_VERSION: Declared(
            Policy.KEEP, "readers resolve CURRENT to it; every new lease and job reads it"
        ),
        _Entry.VERSION_BEING_PUBLISHED: Declared(Policy.KEEP, "its writer is mid-publish; it becomes current next"),
        _Entry.VERSION_IN_USE: Declared(Policy.KEEP, "a lease or a read holds it, and reads it as complete"),
        _Entry.VERSION_CACHED: Declared(
            Policy.EVICTABLE, "superseded, held only by idle workers until they move onto the current version"
        ),
        _Entry.VERSION_UNHELD: Declared(
            Policy.EVICTABLE, "superseded and nobody holds it: retired at once by the sweep"
        ),
        _Entry.PART_FILE: Declared(Policy.KEEP, "it goes with the last version naming it, never on its own"),
        _Entry.OPEN_SLOT: Declared(Policy.KEEP, "a worker is writing a result into it, and its owner will claim it"),
        _Entry.CLAIMED_RESULT: Declared(
            Policy.KEEP, "its owner maps it, and tables taken from it are read as complete"
        ),
        _Entry.UNCLAIMED_RESULT: Declared(
            Policy.KEEP, "a slot owns it until claimed or discarded; a discard removes it"
        ),
        _Entry.HANDOFF: Declared(Policy.KEEP, "a worker maps it as its job's complete input until it is released"),
        _Entry.STAGING: Declared(Policy.KEEP, "a writer is writing it; a dead writer's is swept, never evicted"),
    }
)
policy_declare(Tier.SHARED, _Entry, _EVICTION)

#: the prefix of a version or a result being written, and of a directory being removed
_STAGING_PREFIX: Final = ".staging-"
_RETIRING_PREFIX: Final = ".retiring-"

#: each table's file: Arrow IPC, file format (random access, so a reader maps it), uncompressed (so a mapped buffer
#: IS the column, never a decompressed copy of it)
_TABLE_SUFFIX: Final = ".arrow"

#: between a table held in parts and a part's name in its file's name (``{table}@{part}.arrow``): a character no name
#: holds, so a file names its table unambiguously. The part named ``""`` (``{table}@.arrow``) holds the table's schema
#: and no rows, so a table of no parts still has its columns.
_PART_SEPARATOR: Final = "@"

#: between a slot's name and its piece's number, in a piece's directory name (:class:`PiecedSlot`)
_PIECE_SEPARATOR: Final = ".p"

#: the least room a piece is reserved at when the caller names none: about one part's bound
_PIECE_MINIMUM_BYTES: Final = 64 << 20

#: a piece grown for a file that passed it (:meth:`SharedArrowStore.reserve_pieces`' ``grow_to``) is grown to the
#: bytes the file then needs and this share more, so a file written in many batches asks again only as it passes that
#: too. A copy's part is one batch (``shared_copy._Result.write``): it asks once
_PIECE_GROWTH_DIVISOR: Final = 8
#: the connections the piece server's socket queues while it answers one (``listen``'s backlog). WHY not
#: ``multiprocessing.connection.Listener``'s default of 1 (reports, 2026-12-14): the server answers one worker at a
#: time, and two process workers writing pieced results at once (a cold start's derived jobs, two a move) found the
#: queue full; macOS refuses a connect to a full Unix socket queue at once (``ConnectionRefusedError``: the cut's file
#: failed), where Linux blocks it. Each worker has at most one ask open, so this covers every worker of a pod's pools
_PIECE_BACKLOG: Final = 128

#: one pool job's result file may grow its piece to at most this share of the store's ``max_bytes``
#: (:func:`result_grow_to`).
#:
#: **Why** (reports' County Types diagnosis, 2026-12-08 replay). A job writing its result in fixed pieces with no
#: leave to grow lost a whole result to 1,087 bytes: California's County Types table, one file of 16,778,303 bytes,
#: against a 16,777,216-byte piece. Growth reserves only what the file needs (and :data:`_PIECE_GROWTH_DIVISOR`'s
#: share more), so a small result holds nothing extra; the bound is the store's own room, the share the copy gives
#: each of its own result pieces (``copy_pieces._APPLY_STORE_SHARE`` and ``_RELOAD_STORE_SHARE``, measured
#: 2026-11-25), so one large file never takes the room versions and hand-offs live in. Reports' store (``values.yaml``
#: ``maxBytes`` 8 GiB) lets one file grow to 2 GiB, over a hundred times the largest result measured
_RESULT_STORE_SHARE: Final = 4

#: what a version's and a table's name may hold: one path segment, never hidden
_NAME_CHARS: Final = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.")
_NAME_MAX: Final = 128

#: the rows of each record batch :meth:`SharedArrowStore.publish_query` reads from DuckDB at a time
DEFAULT_BATCH_ROWS: Final = 64 * 1024

#: the prefix a mapped table is registered under before its view is made (:meth:`MappedTables.connect`)
_REGISTERED_PREFIX: Final = "__shared_"


def _require_arrow() -> None:
    """raise, naming the extra, when pyarrow could not be imported: the store, its slots, hand-offs and pool need it.

    :return: nothing
    :rtype: None
    :raises ImportError: when pyarrow is not installed
    """
    if _ARROW_EXTRA is not None:
        raise ImportError(f"shared Arrow needs pyarrow: install 3tears[snapshot] ({_ARROW_EXTRA})")


def _require_duckdb() -> None:
    """raise, naming the extra, when duckdb or pyarrow could not be imported: the calls that open DuckDB over the
    mapped tables (:meth:`MappedTables.connect`, :meth:`SharedArrowStore.publish_query`) need both.

    :return: nothing
    :rtype: None
    :raises ImportError: when the snapshot extra is not installed
    """
    missing = _ARROW_EXTRA or _DUCKDB_EXTRA
    if missing is not None:
        raise ImportError(f"shared Arrow needs duckdb and pyarrow: install 3tears[snapshot] ({missing})")


def plain_name(name: str) -> bool:
    """whether ``name`` may name a version, a table or a part as it is: one visible path segment of
    ``[A-Za-z0-9._-]``, at most 128 long, and not reserved.

    :param name: the name
    :ptype name: str
    :return: True when it may
    :rtype: bool
    """
    return (
        0 < len(name) <= _NAME_MAX and not name.startswith(".") and set(name) <= _NAME_CHARS and name != _CURRENT_FILE
    )


def _valid_name(name: str, what: str) -> str:
    """``name`` when it is one visible path segment of :data:`_NAME_CHARS`, at most :data:`_NAME_MAX` long.

    :param name: the name
    :ptype name: str
    :param what: what it names, for the error
    :ptype what: str
    :return: the name
    :rtype: str
    :raises ValueError: when it is not
    """
    if not plain_name(name):
        raise ValueError(
            f"a shared Arrow {what} name must be 1-{_NAME_MAX} of [A-Za-z0-9._-], not hidden, not {_CURRENT_FILE!r}: "
            f"{name!r}"
        )
    return name


def _quoted(identifier: str) -> str:
    """a DuckDB identifier, double-quoted.

    :param identifier: the name
    :ptype identifier: str
    :return: the quoted name
    :rtype: str
    """
    return '"' + identifier.replace('"', '""') + '"'


def epochs_version(epochs: Mapping[str, int]) -> str:
    """a version name for the data at ``epochs`` (scope -> epoch): the same epochs always
    name the same version, and any epoch moving names another.

    :param epochs: scope -> epoch
    :ptype epochs: Mapping[str, int]
    :return: the name
    :rtype: str
    """
    text = "\n".join(f"{scope}\t{int(epoch)}" for scope, epoch in sorted(epochs.items()))
    return "e-" + hashlib.sha256(text.encode()).hexdigest()[:32]


class SharedArrowFullError(RuntimeError):
    """a write or a reservation would pass the bytes it may take (the store's, or its own bound); nothing of it was
    kept."""


class ResultFileTooBigError(PicklesWhole, SharedArrowFullError):
    """one file of a result needs more than one piece may grow to: refused whatever room the store has, so no retry
    of the same result fits. A :class:`SharedArrowFullError`, so a caller catching that still does; typed, so a caller
    tells a result too big for its bound from a store without room, and it crosses the pool as itself.

    :ivar needs: the bytes the file needed
    :ivar bound: the most bytes one piece may grow to
    """

    def __init__(self, what: str, needs: int, bound: int) -> None:
        """record what was refused.

        :param what: what the file holds
        :ptype what: str
        :param needs: the bytes the file needed
        :ptype needs: int
        :param bound: the most bytes one piece may grow to
        :ptype bound: int
        :return: nothing
        :rtype: None
        """
        super().__init__(f"{what} needs {needs} bytes, more than one piece of {bound} bytes")
        self.needs = needs
        self.bound = bound


class SegmentGoneError(LookupError):
    """a lent result (:class:`SegmentTables`) closed by its lender and its files removed before the worker mapped it:
    the lender broke the lending's lifetime rule (keep the result open until the job has its answer). A
    ``LookupError``, as a hand-off released too soon is, so a caller catching that still does; typed, so a job over
    lent tables tells a lender gone from anything else it looks up, and it crosses the pool as itself."""


class PartNamesUnknownError(PicklesWhole, LookupError):
    """the store cannot name a version's parts (:meth:`SharedArrowStore.part_names`): it holds no manifest of the
    version (never published here, retired, or written before manifests), or the version holds no such table. Raised,
    never answered as no parts: an empty answer would say no part holds a row of a version or table the store cannot
    see, and a consumer would leave out scopes that hold rows.

    :ivar version: the version asked
    :ivar tables: the tables the version does not hold, in name order; empty when the version itself is not held
    """

    def __init__(self, version: str, tables: Sequence[str] = ()) -> None:
        """record what was refused.

        :param version: the version asked
        :ptype version: str
        :param tables: the tables it does not hold; empty when the store holds no manifest of the version
        :ptype tables: Sequence[str]
        :return: nothing
        :rtype: None
        """
        what = (
            f"version {version!r} holds no table {list(tables)}"
            if tables
            else f"the store holds no manifest of version {version!r}"
        )
        super().__init__(f"{what}: its parts cannot be named")
        self.version = version
        self.tables = tuple(tables)


def _locked(path: Path, operation: int, lock_file: str = _LOCK_FILE, *, verify: bool = True) -> int | None:
    """an open descriptor on ``path``'s lock file holding ``operation`` (``LOCK_SH`` or ``LOCK_EX``, never waiting),
    or None when another holder's lock refuses it or the directory is gone.

    A lock taken on a file whose directory was renamed out of its name meanwhile is let go and None returned: a
    retirement takes the exclusive lock, renames the directory and lets go, so a reader that opened the file before
    the rename and locks it after holds a lock on a directory being removed. Checked by the file's identity under its
    name, after the lock, so a reader racing a retirement or an eviction from another process gets the directory
    whole or a clean miss, never a part of it. A caller that cannot race one (it holds another lock on the directory,
    or takes this under the store's ``_state``, which every retirement takes) skips the check (``verify=False``): two
    syscalls, about 6 us of a lease's 60 on macOS (2026-11-15).

    :param path: the directory
    :ptype path: Path
    :param operation: ``fcntl.LOCK_SH`` or ``fcntl.LOCK_EX``
    :ptype operation: int
    :param lock_file: the lock file's name in the directory
    :ptype lock_file: str
    :param verify: check the locked file still has its name (a shared lock that may race a retirement)
    :ptype verify: bool
    :return: the descriptor, or None
    :rtype: int | None
    """
    try:
        descriptor = os.open(path / lock_file, os.O_RDONLY)
    except FileNotFoundError:
        # NOSILENT: the directory is gone (retired, or never written whole): the caller says what that means
        return None
    try:
        fcntl.flock(descriptor, operation | fcntl.LOCK_NB)
    except BlockingIOError:
        # NOSILENT: another holder's lock refuses it, which is the answer the caller asked for
        os.close(descriptor)
        return None
    if not verify or operation == fcntl.LOCK_EX:
        # an exclusive lock is taken only by this process's store, which alone renames its directories
        return descriptor
    try:
        named = os.stat(path / lock_file)
    except FileNotFoundError:
        # NOSILENT: renamed out of its name between the open and the lock: a miss, as if it were gone
        named = None
    held = os.fstat(descriptor)
    if named is None or (named.st_dev, named.st_ino) != (held.st_dev, held.st_ino):
        os.close(descriptor)
        return None
    return descriptor


def _retiring(path: Path) -> Path | None:
    """rename a directory out of its name, so nothing opens it again: the caller removes what this returns, outside
    any lock (removing a version's files takes longer than renaming it).

    :param path: the directory
    :ptype path: Path
    :return: its new name, or None when it was gone already
    :rtype: Path | None
    """
    gone = path.with_name(f"{_RETIRING_PREFIX}{path.name}-{uuid.uuid7().hex[-8:]}")
    try:
        os.rename(path, gone)
    except FileNotFoundError:
        # NOSILENT: already gone, which is what was wanted
        return None
    return gone


def _retire(path: Path, gone: list[tuple[Path, Path]]) -> None:
    """rename ``path`` out of its name (:func:`_retiring`) and add it to ``gone`` with the name it had, to be removed
    after the lock.

    :param path: the directory
    :ptype path: Path
    :param gone: what to remove: (the name it had, its name now)
    :ptype gone: list[tuple[Path, Path]]
    :return: nothing
    :rtype: None
    """
    renamed = _retiring(path)
    if renamed is not None:
        gone.append((path, renamed))


def _retire_unless_held(entry: Path, gone: list[tuple[Path, Path]]) -> str | None:
    """retire a directory (into ``gone``) unless a reader holds its shared lock: a version a lease or a worker reads,
    a hand-off a worker maps; or, for a version, a reader keeps it mapped for its next read (:data:`_CACHED_FILE`). A
    directory with no lock file is no reader's and goes.

    The two locks are taken in the order a reader moves between them the other way (a kept mapping takes the cached
    lock before it lets the read lock go, and the read lock before it lets the cached one go), so a reader moving
    between them is always seen holding one.

    :param entry: the directory
    :ptype entry: Path
    :param gone: what to remove (:func:`_retire`)
    :ptype gone: list[tuple[Path, Path]]
    :return: None when it was retired; ``"read"`` when a reader holds it, ``"cached"`` when it is held only by
        readers keeping it for their next read
    :rtype: str | None
    """
    descriptor = _locked(entry, fcntl.LOCK_EX)
    if descriptor is None and (entry / _LOCK_FILE).is_file():
        return "read"
    try:
        cached = _locked(entry, fcntl.LOCK_EX, _CACHED_FILE)
        if cached is None and (entry / _CACHED_FILE).is_file():
            return "cached"
        try:
            _retire(entry, gone)
        finally:
            if cached is not None:
                os.close(cached)
    finally:
        if descriptor is not None:
            os.close(descriptor)
    return None


def _table_of(file_name: str) -> str | None:
    """the table a version's file holds (all of it, or one part), or None for a file that is not a table's.

    :param file_name: the file's name
    :ptype file_name: str
    :return: the table's name, or None
    :rtype: str | None
    """
    if not file_name.endswith(_TABLE_SUFFIX) or file_name.startswith("."):
        return None
    return file_name[: -len(_TABLE_SUFFIX)].split(_PART_SEPARATOR, 1)[0]


@dataclass(frozen=True)
class Parts:
    """a table published as named parts (a scope's rows each, say), so a later version can rewrite only the parts that
    changed and share every other one with the version it was published from (:meth:`SharedArrowStore.publish`,
    ``base=``). Readers see one table: its parts' rows, in part-name order, no row copied.

    :ivar schema: the table's columns; every part written must have exactly these
    :ivar parts: part name -> its rows (as a table may be given to :meth:`SharedArrowStore.publish`), the ``Path`` of
        an Arrow IPC file already in the store's directory (a claimed result's, :meth:`MappedSegment.files`) to link
        as the part, or None to drop that part of the base version's
    """

    schema: Any
    parts: Mapping[str, Any]


def _batches(source: Any) -> tuple[Any, Iterator[Any]]:
    """a table's schema and its record batches, from a ``pyarrow.Table``, a ``pyarrow.RecordBatchReader``, or a
    callable taking no argument that returns either (opened only now, as the write reaches the table: a DuckDB
    cursor holds one answer at a time).

    :param source: the table, the reader, or what opens one
    :ptype source: pa.Table | pa.RecordBatchReader | Callable[[], pa.Table | pa.RecordBatchReader]
    :return: the schema and the batches
    :rtype: tuple[pa.Schema, Iterator[pa.RecordBatch]]
    :raises TypeError: for any other source
    """
    if callable(source) and not isinstance(source, (pa.Table, pa.RecordBatchReader)):
        source = source()
    if isinstance(source, pa.Table):
        return source.schema, iter(source.to_batches())
    if isinstance(source, pa.RecordBatchReader):
        return source.schema, iter(source)
    raise TypeError(f"a shared Arrow table is a pyarrow Table or RecordBatchReader, not {type(source).__name__}")


def _write_file(
    path: Path,
    schema: Any,
    batches: Iterator[Any],
    room: Callable[[], int],
    *,
    what: str,
    reclaim: Callable[[Callable[[], bool]], object] | None = None,
    full: Callable[[Path, int, str], Path] | None = None,
) -> os.stat_result:
    """write one uncompressed Arrow IPC file, refusing a batch that would pass ``room`` (asked before each batch: a
    store's room shrinks while a publish writes, as results are reserved beside it).

    :param path: the file
    :ptype path: Path
    :param schema: its columns; a batch with others is refused
    :ptype schema: pa.Schema
    :param batches: its record batches
    :ptype batches: Iterator[pa.RecordBatch]
    :param room: the bytes it may take, now
    :ptype room: Callable[[], int]
    :param what: what it holds, for an error
    :ptype what: str
    :param reclaim: called once when a batch would pass ``room``, before the batch is refused, with what says whether
        the batch fits now (a sweep: what a publish left to the store's thread may not have gone yet; then what the
        store holds only cached, let go until it fits); None to refuse at once
    :ptype reclaim: Callable[[Callable[[], bool]], object] | None
    :param full: called when a batch would still pass ``room``, with the file's path, the bytes it would then hold
        and ``what``: it moves the open file where it has more room (a slot's next piece) and returns its new path,
        or raises; None to refuse at once
    :ptype full: Callable[[Path, int, str], Path] | None
    :return: the file written, as ``os.stat`` reads it
    :rtype: os.stat_result
    :raises SharedArrowFullError: when it would take more than ``room``
    :raises ValueError: when a batch's columns are not ``schema``
    """
    options = ipc.IpcWriteOptions(compression=None)
    with pa.OSFile(str(path), "wb") as sink, ipc.new_file(sink, schema, options=options) as writer:
        for batch in batches:
            if not batch.schema.equals(schema):
                raise ValueError(f"{what}: a batch's columns are not the table's ({batch.schema} vs {schema})")
            if sink.tell() + batch.nbytes > room():
                if reclaim is not None:
                    reclaim(lambda: sink.tell() + batch.nbytes <= room())
                while sink.tell() + batch.nbytes > room():
                    if full is None:
                        raise SharedArrowFullError(f"{what} would pass the bytes it may take")
                    # the open file moves (a rename keeps the descriptor writing it), the room then is its new place's
                    path = full(path, sink.tell() + batch.nbytes, what)
            writer.write_batch(batch)
    return os.stat(path)


#: the bytes :func:`_copy_file` passes through at a time: a chunk's room asked before it is written, as a batch's is
_COPY_CHUNK_BYTES: Final = 8 << 20


def _copy_file(
    path: Path,
    body: Any,
    room: Callable[[], int],
    *,
    what: str,
    full: Callable[[Path, int, str], Path] | None = None,
    seen: Callable[[memoryview], object] | None = None,
) -> os.stat_result:
    """write ``body``'s bytes to ``path`` as they are, a chunk at a time, refusing a chunk that would pass ``room`` as
    :func:`_write_file` refuses a batch (``full`` moves the open file where there is more).

    :param path: the file
    :ptype path: Path
    :param body: the bytes
    :ptype body: pyarrow.Buffer
    :param room: the bytes it may take, now
    :ptype room: Callable[[], int]
    :param what: what it holds, for an error
    :ptype what: str
    :param full: moves the open file to more room and returns its new path, or raises; None to refuse at once
    :ptype full: Callable[[Path, int, str], Path] | None
    :param seen: shown each chunk as it is written
    :ptype seen: Callable[[memoryview], object] | None
    :return: the file written, as ``os.stat`` reads it
    :rtype: os.stat_result
    :raises SharedArrowFullError: when it would take more than ``room``
    """
    view = memoryview(body)
    size = len(view)
    with open(path, "wb") as sink:
        at = 0
        while at < size:
            chunk = view[at : at + _COPY_CHUNK_BYTES]
            while at + len(chunk) > room():
                if full is None:
                    raise SharedArrowFullError(f"{what} would pass the bytes it may take")
                # the open file moves (a rename keeps the descriptor writing it), the room then is its new place's
                path = full(path, at + len(chunk), what)
            sink.write(chunk)
            if seen is not None:
                seen(chunk)
            at += len(chunk)
    return os.stat(path)


def _file_schema(path: Path) -> Any:
    """the columns of an Arrow IPC file.

    :param path: the file
    :ptype path: Path
    :return: the schema
    :rtype: pa.Schema
    """
    with pa.memory_map(str(path), "r") as mapped:
        return ipc.open_file(mapped).schema


@functools.lru_cache(maxsize=256)
def _held_schema(path: str) -> Any:
    """the columns of a part directory's table schema file, read once: a part file is written once under a directory
    named for the publish that wrote it (a fresh ``uuid7``) and never written again, so what a path holds never
    changes. Every publish on a base checks its table's columns against the base's schema file; read each time, that
    is an open, a map and a parse of the same bytes (about 40 us on macOS, 2026-11-16) on every publish.

    :param path: the schema file
    :ptype path: str
    :return: the schema
    :rtype: pa.Schema
    """
    return _file_schema(Path(path))


class _Place:
    """where a write's files go and the bytes they may take together: one directory under one bound (a result's
    slot, a hand-off). A slot in pieces is a place of its own (:class:`_Pieces`) whose files move to the next piece.

    :param directory: the directory
    :ptype directory: Path
    :param room: the bytes every file written here together may take, now
    :ptype room: Callable[[], int]
    """

    #: what moves a file that would pass the room to more of it; None: refused
    full: Callable[[Path, int, str], Path] | None = None

    def __init__(self, directory: Path, room: Callable[[], int]) -> None:
        self._directory = directory
        self._room = room
        self.written = 0

    def left(self) -> int:
        """the bytes the next file may take.

        :return: bytes
        :rtype: int
        """
        return self._room() - self.written

    def file(self, file_name: str) -> Path:
        """the path a new file of the place's takes.

        :param file_name: its name
        :ptype file_name: str
        :return: the path
        :rtype: Path
        """
        return self._directory / file_name

    def path_of(self, file_name: str) -> Path:
        """where a file of the place's written whole is now (a piece's file stays where it was written until the
        place ends).

        :param file_name: its name
        :ptype file_name: str
        :return: the path
        :rtype: Path
        """
        return self._directory / file_name

    def wrote(self, size: int) -> None:
        """a file was written whole: its bytes count against the room.

        :param size: its bytes
        :ptype size: int
        :return: nothing
        :rtype: None
        """
        self.written += size


class WriteStep:
    """a result's write step (:meth:`SegmentSlot.writing`, :meth:`PiecedSlot.writing`): called with tables, it writes
    them and returns the bytes written; :meth:`mapped` maps a table it wrote whole back, read-only, its pages the
    store's.

    Why (0.96.2): the copy's apply kept every part it wrote as its own private rows for the hooks after it (3.72 GB of
    a 1.10 GB table's whole change, measured 2026-12-01); mapped back, a part written is the store's pages, never the
    worker's memory.

    :param place: where the step writes
    :ptype place: _Place
    """

    def __init__(self, place: _Place) -> None:
        self._place = place
        #: the names written so far: this step's own, one writer (the worker's job)
        self._names: set[str] = set()

    def __call__(self, tables: Mapping[str, Any]) -> int:
        _once_each(self._names, tables)
        return _write_tables(self._place, tables)

    @property
    def wrote_any(self) -> bool:
        """whether any step wrote a table.

        :return: whether
        :rtype: bool
        """
        return bool(self._names)

    def copy(self, name: str, body: Any, seen: Callable[[memoryview], object] | None = None) -> int:
        """write ``body``, the bytes of an Arrow IPC file (an uncompressed one, a table's or a part's whole), as the
        table ``name`` byte for byte: no row decoded or re-encoded, the bytes passed through a chunk at a time, each
        chunk shown to ``seen`` (a hash, say) as it is written; refused, as a table's write is, past the place's room.

        Why (Pace, 2026-12-02): a full's part the writer wrote as the store holds one part is that part; decoded and
        written again, every start re-encoded every row of every table. Its bytes still cross once: the store is this
        pod's memory, the part's file a network disk's, and a hard link cannot cross the two.

        :param name: the table's name in the result
        :ptype name: str
        :param body: the file's bytes (a ``pyarrow.Buffer``, mapped)
        :ptype body: pyarrow.Buffer
        :param seen: called with each chunk as it is written; None for none
        :ptype seen: Callable[[memoryview], object] | None
        :return: the bytes written
        :rtype: int
        :raises SharedArrowFullError: when they would take more than the place's room
        :raises ValueError: when the step wrote ``name`` already, or it is not a plain name
        """
        _valid_name(name, "table")
        _once_each(self._names, {name: None})
        stat = _copy_file(
            self._place.file(f"{name}{_TABLE_SUFFIX}"),
            body,
            self._place.left,
            what=f"table {name!r}",
            full=self._place.full,
            seen=seen,
        )
        self._place.wrote(stat.st_size)
        return int(stat.st_size)

    def mapped(self, name: str) -> Any:
        """a table this step wrote whole, mapped read-only: call it right after the step that wrote it (a piece's
        files keep their place until the next piece begins; the map outlives a move).

        :param name: the table's name in the result
        :ptype name: str
        :return: its rows
        :rtype: pyarrow.Table
        """
        with pa.memory_map(str(self._place.path_of(f"{name}{_TABLE_SUFFIX}")), "r") as source:
            return ipc.open_file(source).read_all()


def _write_tables(place: _Place, tables: Mapping[str, Any]) -> int:
    """write each table as uncompressed Arrow IPC in ``place`` (a result's or a hand-off's: a directory holding its
    files itself), refusing a batch that would pass its room.

    A table given whole is one file; one given as :class:`Parts` is a schema file and a file per part (a part given as
    None is no file).

    :param place: where, and the bytes its files may take
    :ptype place: _Place
    :param tables: name -> a table, a reader of its batches, what opens either, or :class:`Parts`
    :ptype tables: Mapping[str, Any]
    :return: the bytes written
    :rtype: int
    :raises SharedArrowFullError: when they would take more than the place's room
    :raises ValueError: when a table or part name is not one plain path segment, or a part's columns are not its
        table's
    """
    written = 0

    def wrote(stat: os.stat_result) -> None:
        nonlocal written
        written += stat.st_size
        place.wrote(stat.st_size)

    for name, source in tables.items():
        _valid_name(name, "table")
        if isinstance(source, Parts):
            # every writer's parts checked here, the worker's slot as the serving process's publish
            for part in source.parts:
                _valid_name(part, "part")
            schema_file = f"{name}{_PART_SEPARATOR}{_TABLE_SUFFIX}"
            wrote(_write_file(place.file(schema_file), source.schema, iter(()), place.left, what=name, full=place.full))
            for part, rows in source.parts.items():
                if rows is None:
                    continue
                file_name = f"{name}{_PART_SEPARATOR}{part}{_TABLE_SUFFIX}"
                if isinstance(rows, Path):
                    # a file already in the store (a worker's result): linked, its pages never copied
                    if not _file_schema(rows).equals(source.schema):
                        raise ValueError(f"table {name!r} part {part!r}: its columns are not the table's")
                    os.link(rows, place.file(file_name))
                    continue
                part_schema, batches = _batches(rows)
                if not part_schema.equals(source.schema):
                    raise ValueError(f"table {name!r} part {part!r}: its columns are not the table's")
                what = f"table {name!r} part {part!r}"
                wrote(
                    _write_file(place.file(file_name), source.schema, batches, place.left, what=what, full=place.full)
                )
        else:
            schema, batches = _batches(source)
            path = place.file(f"{name}{_TABLE_SUFFIX}")
            wrote(_write_file(path, schema, batches, place.left, what=f"table {name!r}", full=place.full))
    return written


@dataclass(frozen=True)
class _Manifest:
    """a version's files as its ``MANIFEST`` names them, held by the store for every version it holds: per table, each
    file's line (``{file name}\\t{its part directory}\\t{its bytes}\\n``), those lines joined, and the bytes its files
    hold. A version made from another shares every table it leaves alone with it -- the same mappings, never copied --
    so a publish copies only the tables it changes, and a sweep compares only the tables that differ.

    :ivar lines: table -> file name -> its line
    :ivar text: table -> its lines, joined in the order of ``lines``
    :ivar nbytes: table -> the bytes its files hold
    :ivar file_bytes: the bytes of the ``MANIFEST`` file itself
    """

    lines: Mapping[str, Mapping[str, str]]
    text: Mapping[str, str]
    nbytes: Mapping[str, int]
    file_bytes: int = 0

    def joined(self) -> str:
        """the ``MANIFEST`` file's text: the header, then every table's lines.

        :return: the text
        :rtype: str
        """
        return _MANIFEST_HEADER + "".join(self.text.values())


def _line_of(file_name: str, part_dir: str, size: int) -> str:
    """a manifest's line for one file.

    :param file_name: the file's name, as a version names it (``{table}@{part}.arrow``, ``{table}.arrow``)
    :ptype file_name: str
    :param part_dir: its directory under the parts directory
    :ptype part_dir: str
    :param size: its bytes
    :ptype size: int
    :return: the line
    :rtype: str
    """
    return f"{file_name}\t{part_dir}\t{size}\n"


def _line_fields(line: str) -> tuple[str, str, int]:
    """a manifest line's file name, part directory and bytes.

    :param line: the line
    :ptype line: str
    :return: (file name, part directory, bytes)
    :rtype: tuple[str, str, int]
    """
    name, part_dir, size = line.rstrip("\n").split("\t")
    return name, part_dir, int(size)


def _line_rel(line: str) -> str:
    """the file a manifest line names, as a path under the parts directory (``{part dir}/{file name}``).

    :param line: the line
    :ptype line: str
    :return: the path, relative to the parts directory
    :rtype: str
    """
    name, part_dir, _ = _line_fields(line)
    return f"{part_dir}/{name}"


def _parsed_manifest(text: str) -> _Manifest:
    """a ``MANIFEST`` file's text as the store holds it.

    :param text: the text, its header first
    :ptype text: str
    :return: the manifest
    :rtype: _Manifest
    :raises ValueError: for a line naming a file that is no table's
    """
    lines: dict[str, dict[str, str]] = {}
    nbytes: dict[str, int] = {}
    for line in text.splitlines(keepends=True)[1:]:
        name, _, size = _line_fields(line)
        table = _table_of(name)
        if table is None:
            raise ValueError(f"a shared Arrow manifest names a file that is no table's: {name!r}")
        lines.setdefault(table, {})[name] = line
        nbytes[table] = nbytes.get(table, 0) + size
    joined = {table: "".join(held.values()) for table, held in lines.items()}
    return _Manifest(lines=lines, text=joined, nbytes=nbytes, file_bytes=len(text))


def _manifest_text(path: Path) -> str | None:
    """the text of a version directory's ``MANIFEST``, or None for a directory holding its files itself (a result, a
    hand-off, a version written before manifests) or gone.

    :param path: the directory
    :ptype path: Path
    :return: the text, or None
    :rtype: str | None
    :raises ValueError: for a manifest this code does not read
    """
    try:
        text = (path / _MANIFEST_FILE).read_text()
    except FileNotFoundError:
        # NOSILENT: no manifest is a directory holding its files itself (or one gone): the caller lists it
        return None
    if not text.startswith(_MANIFEST_HEADER):
        raise ValueError(f"shared Arrow manifest {path / _MANIFEST_FILE} is not one this code reads")
    return text


def _mapped_files(path: Path) -> list[tuple[str, str, Any]]:
    """the table files of a directory, in name order: each one's name, its path, and what identifies it among mapped
    files (:attr:`MappedTables.by_inode`): its manifest line for a version's file (a line names one file, never
    reused), its (device, inode) for a file the directory holds itself.

    :param path: the directory
    :ptype path: Path
    :return: (file name, path, identity), sorted by name
    :rtype: list[tuple[str, str, Any]]
    """
    text = _manifest_text(path)
    if text is None:
        # every file of a directory is on its device; a directory entry carries its inode (no stat a file)
        device = path.stat().st_dev
        with os.scandir(path) as listing:
            return sorted(
                (entry.name, entry.path, (device, entry.inode()))
                for entry in listing
                if _table_of(entry.name) is not None
            )
    parts = f"{path.parent.parent / _PARTS_DIR}{os.sep}"
    files: list[tuple[str, str, Any]] = []
    for line in text.splitlines(keepends=True)[1:]:
        name, part_dir, _ = _line_fields(line)
        files.append((name, f"{parts}{part_dir}{os.sep}{name}", line))
    # names are unique: the sort never compares further
    files.sort(key=lambda file: file[0])
    return files


@dataclass(frozen=True)
class VersionFile:
    """one file a version holds (:func:`version_files`).

    :ivar path: the file, to map or open read-only; never written, renamed or removed by a reader
    :ivar nbytes: its bytes
    """

    path: Path
    nbytes: int


def _files_of(path: Path) -> dict[str, VersionFile]:
    """the table files of a version's directory (:func:`version_files`), by the name the version gives each.

    :param path: the directory
    :ptype path: Path
    :return: file name -> the file
    :rtype: dict[str, VersionFile]
    """
    text = _manifest_text(path)
    if text is None:
        with os.scandir(path) as listing:
            return {
                entry.name: VersionFile(Path(entry.path), entry.stat().st_size)
                for entry in listing
                if _table_of(entry.name) is not None
            }
    parts = path.parent.parent / _PARTS_DIR
    files: dict[str, VersionFile] = {}
    for line in text.splitlines(keepends=True)[1:]:
        name, part_dir, size = _line_fields(line)
        files[name] = VersionFile(parts / part_dir / name, size)
    return files


def version_files(root: Path | str, version: str) -> dict[str, VersionFile]:
    """every table file a version holds, by the name the version gives it: ``{table}.arrow`` for a table written whole,
    ``{table}@.arrow`` (its columns, no rows) and ``{table}@{part}.arrow`` for one in :class:`Parts`.

    A version names its files in a manifest: each file is where the publish that wrote it put it, under the store's
    parts directory, and a version made from another names the other's files it keeps, so the version's own directory
    holds no table file. Read a version's files through this, never by listing its directory. Hold the version while
    the files are read (a lease, :func:`read_version`, a :class:`MappedVersion`): a file goes once no version held names
    it. A version written before manifests holds its files itself, and is listed.

    :param root: the store's directory
    :ptype root: Path | str
    :param version: the version
    :ptype version: str
    :return: file name -> the file
    :rtype: dict[str, VersionFile]
    :raises FileNotFoundError: when the version is gone
    """
    return _files_of(Path(root) / _VERSIONS_DIR / _valid_name(version, "version"))


@dataclass(frozen=True)
class TablePartFiles:
    """one table's files in a version (:func:`version_parts`), read from the version's names so no caller parses them.

    **Why.** The names (``{table}.arrow``, ``{table}@.arrow``, ``{table}@{part}.arrow``) are the store's layout; a
    reader that wants a table's parts (a state's, say) or the parts two versions do not share had to split them
    itself, and the reports pod did so twice over (``browser_files``, ``first_views``; audit 2026-12-02).

    :ivar whole: the table's one file when it was written whole (not in :class:`Parts`); None when in parts
    :ivar parts: part name -> its file, for a table in :class:`Parts`; empty for one written whole
    :ivar columns: its columns-only file (no rows), for a table in :class:`Parts`; None for one written whole
    """

    whole: VersionFile | None = None
    parts: Mapping[str, VersionFile] = field(default_factory=lambda: EMPTY)
    columns: VersionFile | None = None


@dataclass(frozen=True)
class TablePartNames:
    """one table's parts in a version by name alone (:meth:`SharedArrowStore.part_names`), from the manifest the store
    holds in memory: no file read.

    In a version a part is named only while it holds rows of the table as a writer cut them; a writer that leaves a
    part no row drops it from the version (a copy's does, ``collections.shared_copy``). So the names say which parts
    hold rows without a row read.

    :ivar whole: True for a table written whole (one file, not in :class:`Parts`): it has no parts, and its one file
        holds every row
    :ivar parts: the names of its parts (its columns-only file not one); empty for a table written whole, and for one
        in parts holding none
    """

    whole: bool
    parts: frozenset[str]


def _part_of_file(table: str, file_name: str) -> str | None:
    """the part a version's file of ``table`` holds: its name for ``{table}@{part}.arrow``, ``""`` for the
    columns-only file ``{table}@.arrow``, None for ``{table}.arrow`` (the table written whole). Reads nothing.

    :param table: the table (:func:`_table_of` of the name)
    :ptype table: str
    :param file_name: the file's name, as a version names it
    :ptype file_name: str
    :return: the part, ``""``, or None
    :rtype: str | None
    """
    _, separator, part = file_name[len(table) : -len(_TABLE_SUFFIX)].partition(_PART_SEPARATOR)
    return part if separator else None


def table_parts(files: Mapping[str, VersionFile]) -> dict[str, TablePartFiles]:
    """each table's files among a version's (:func:`version_files`' answer), by table; a name that is no table's file
    is left out. Reads nothing.

    :param files: file name -> the file, as :func:`version_files` answers
    :ptype files: Mapping[str, VersionFile]
    :return: table -> its files
    :rtype: dict[str, TablePartFiles]
    """
    whole: dict[str, VersionFile] = {}
    parts: dict[str, dict[str, VersionFile]] = {}
    columns: dict[str, VersionFile] = {}
    for name, held in files.items():
        table = _table_of(name)
        if table is None or not table:
            continue
        _, separator, part = name[: -len(_TABLE_SUFFIX)].partition(_PART_SEPARATOR)
        if not separator:
            whole[table] = held
        elif part:
            parts.setdefault(table, {})[part] = held
        else:
            columns[table] = held
    return {
        table: TablePartFiles(
            whole=whole.get(table),
            parts=MappingProxyType(dict(sorted(parts.get(table, {}).items()))),
            columns=columns.get(table),
        )
        for table in sorted({*whole, *parts, *columns})
    }


def version_parts(root: Path | str, version: str) -> dict[str, TablePartFiles]:
    """each table's files in a version, by table: :func:`version_files` (the version's manifest, no listing of a
    directory beyond what it does) split by :func:`table_parts`. Hold the version while the files are read, as
    :func:`version_files` says.

    :param root: the store's directory
    :ptype root: Path | str
    :param version: the version
    :ptype version: str
    :return: table -> its files
    :rtype: dict[str, TablePartFiles]
    :raises FileNotFoundError: when the version is gone
    """
    return table_parts(version_files(root, version))


def parts_apart(now: TablePartFiles | None, before: TablePartFiles | None) -> tuple[TablePartFiles, TablePartFiles]:
    """a table's files that differ between two versions: what ``now`` holds that ``before`` does not hold in the same
    file, and what ``before`` holds that ``now`` does not. A part both hold in one file is in neither: a version made
    from another (``base=``) names the other's file for every part it did not rewrite, and a file is never rewritten,
    so the same path is the same rows. The columns-only file holds no rows and is in neither.

    **Why.** A reader diffing two versions by their part files (the rows a change wrote are in the parts it rewrote,
    nowhere else) reads only what changed; comparing paths is the store's own identity, which only it can promise.

    :param now: the table's files in the newer version (:func:`version_parts`); None when it does not hold the table
    :ptype now: TablePartFiles | None
    :param before: the table's files in the older version; None when it did not hold it
    :ptype before: TablePartFiles | None
    :return: (the newer version's files the older lacks, the older version's files the newer lacks)
    :rtype: tuple[TablePartFiles, TablePartFiles]
    """
    empty = TablePartFiles()
    now = now or empty
    before = before or empty

    def lacking(held: TablePartFiles, other: TablePartFiles) -> TablePartFiles:
        whole = held.whole if held.whole is not None and _path_of(other.whole) != held.whole.path else None
        parts = {part: file for part, file in held.parts.items() if _path_of(other.parts.get(part)) != file.path}
        return TablePartFiles(whole=whole, parts=MappingProxyType(parts))

    return lacking(now, before), lacking(before, now)


def _path_of(held: VersionFile | None) -> Path | None:
    return None if held is None else held.path


#: the schema metadata key a file's column tokens are held under (:func:`stamped`)
COLUMN_TOKENS_KEY: Final = b"threetears.column_tokens"

#: the most files whose tokens a process keeps (:func:`file_tokens`), the least recently read let go first
_TOKENED_FILES: Final = 65_536


@dataclass(frozen=True)
class FileTokens:
    """a file's column tokens (:func:`stamped`): which columns a write moved, known without reading a row.

    Every column holding a token holds exactly the content the token was minted for: a token is minted fresh, or kept
    only from a column equal to it position by position in a file of as many rows. So two reads whose files' (file,
    row token, tokens of the columns read) are equal read the same relation over those columns, in the same order.

    :ivar rows: moves whenever the file's row count moves
    :ivar columns: column -> its token
    """

    rows: str
    columns: Mapping[str, str]


def _fresh_token() -> str:
    """a token equal to no other.

    :return: the token
    :rtype: str
    """
    return uuid.uuid7().hex


def _tokens_of(schema: Any) -> FileTokens | None:
    """the tokens a schema's metadata holds.

    :param schema: the schema
    :ptype schema: pa.Schema
    :return: the tokens; None for none, or for metadata not in the shape :func:`stamped` writes
    :rtype: FileTokens | None
    """
    raw = (schema.metadata or {}).get(COLUMN_TOKENS_KEY)
    held: Any = None
    if raw is not None:
        try:
            held = json.loads(raw)
        except ValueError:
            # NOSILENT: tokens not in the shape written here: the file prints as its identity (column_print)
            held = None
    tokens: FileTokens | None = None
    if isinstance(held, dict) and isinstance(held.get("rows"), str) and isinstance(held.get("columns"), dict):
        tokens = FileTokens(held["rows"], MappingProxyType({str(k): str(v) for k, v in held["columns"].items()}))
    return tokens


def stamped(table: Any, base: Path | None, same: Collection[str] | None = None) -> Any:
    """``table`` with its column tokens in its schema's metadata (:data:`COLUMN_TOKENS_KEY`, JSON
    ``{"rows": token, "columns": {column: token}}``): a column takes the token of ``base``'s same-named column only
    when ``base`` holds tokens, as many rows, and that column equal to it (``ChunkedArray.equals``: values and nulls
    position by position, the same type); the row token is kept when the row count is. Every other token is fresh, and
    every token is fresh when ``base`` is None, holds no tokens, or cannot be read. Other metadata is kept. A
    ``RecordBatchReader`` (a merge's rows, streamed once into its file: :func:`merged_rows`) is stamped fresh whatever
    ``base`` is, its rows never held to compare: a file written from it holds tokens, so a later write of the same
    part keeps those of the columns it leaves.

    The compare is Arrow's own over the memory-mapped base: no Python per value. Run it where the file is written (a
    worker, :func:`stamping`), never on a serving process's loop.

    ``same`` names the columns the writer proved equal to ``base``'s, position by position, from the rows it changed
    alone (a copy's apply writing a few rows in place, ``collections.shared_copy``): those keep ``base``'s tokens and
    every other column takes a fresh one, no column compared. **Why** (2026-12-02): compared whole, a 5-key change to a
    1,000,000-row copy compared 117,624 values to keep tokens its own rows had already decided; the column compare is
    a cost of the part, never of the change.

    :param table: the rows as they are written
    :ptype table: pa.Table | pa.RecordBatchReader
    :param base: the file holding the same rows in the version this one is made from; None when there is none
    :ptype base: Path | None
    :param same: the columns proven equal to ``base``'s (each keeps its token when ``base`` holds as many rows), every
        other fresh, none compared; None compares each column
    :ptype same: Collection[str] | None
    :return: the rows, stamped
    :rtype: pa.Table | pa.RecordBatchReader
    """
    _require_arrow()
    if isinstance(table, pa.RecordBatchReader):
        fresh = {name: _fresh_token() for name in table.schema.names}
        held_metadata = dict(table.schema.metadata or {})
        held_metadata[COLUMN_TOKENS_KEY] = json.dumps(
            {"rows": _fresh_token(), "columns": fresh}, sort_keys=True
        ).encode()
        return pa.RecordBatchReader.from_batches(table.schema.with_metadata(held_metadata), table)
    rows = _fresh_token()
    columns = {name: _fresh_token() for name in table.column_names}
    if base is not None:
        try:
            with pa.memory_map(str(base), "r") as source:
                reader = ipc.open_file(source)
                held = _tokens_of(reader.schema)
                if held is not None:
                    before = reader.read_all()
                    if before.num_rows == table.num_rows:
                        rows = held.rows
                        for name in table.column_names:
                            token = held.columns.get(name)
                            if (
                                token is not None
                                and name in before.column_names
                                and (
                                    name in same if same is not None else before.column(name).equals(table.column(name))
                                )
                            ):
                                columns[name] = token
        except OSError, pa.ArrowInvalid:
            # NOSILENT: a base gone with its version (or not an Arrow file) keeps nothing: every token is fresh
            log.debug(
                "a base file could not be read; its column tokens are fresh", extra={"extra_data": {"base": str(base)}}
            )
    metadata = dict(table.schema.metadata or {})
    metadata[COLUMN_TOKENS_KEY] = json.dumps({"rows": rows, "columns": columns}, sort_keys=True).encode()
    return table.replace_schema_metadata(metadata)


def stamping(
    write: Callable[[Mapping[str, Any]], int], base_of: Callable[[str], Path | None]
) -> Callable[[Mapping[str, Any]], int]:
    """a slot's write step (:meth:`SegmentSlot.writing`) that stamps every table it is given whole (:func:`stamped`,
    against ``base_of(name)``), where the write runs (the worker). Anything else -- a reader, an opener, a file, parts
    -- is written with no tokens: a reader's schema, and what an opener opens, are cleared of any tokens they carry
    from the file they were read from; a ``Path`` (linked, its tokens its own) and :class:`Parts` pass as given.

    :param write: the step
    :ptype write: Callable[[Mapping[str, Any]], int]
    :param base_of: a written name's file in the base version, or None
    :ptype base_of: Callable[[str], Path | None]
    :return: the stamping step
    :rtype: Callable[[Mapping[str, Any]], int]
    """

    def step(tables: Mapping[str, Any]) -> int:
        return write(
            {
                name: stamped(rows, base_of(name)) if isinstance(rows, pa.Table) else _unstamped(rows)
                for name, rows in tables.items()
            }
        )

    return step


def _without_tokens(schema: Any) -> Any:
    """``schema`` without column tokens.

    :param schema: the schema
    :ptype schema: pa.Schema
    :return: the schema, its other metadata kept
    :rtype: pa.Schema
    """
    metadata = {k: v for k, v in (schema.metadata or {}).items() if k != COLUMN_TOKENS_KEY}
    return schema.with_metadata(metadata) if metadata else schema.remove_metadata()


def _unstamped(rows: Any) -> Any:
    """rows given otherwise than as a table, carrying no column tokens (:func:`stamping`).

    :param rows: what a write step was given for one name
    :ptype rows: Any
    :return: the same rows, carrying no tokens
    :rtype: Any
    """
    made: Any = rows
    if isinstance(rows, pa.RecordBatchReader):
        made = pa.RecordBatchReader.from_batches(_without_tokens(rows.schema), rows)
    elif isinstance(rows, pa.Table):
        made = rows.replace_schema_metadata(_without_tokens(rows.schema).metadata)
    elif callable(rows):
        made = functools.partial(_opened_unstamped, rows)
    return made


def _opened_unstamped(opener: Callable[[], Any]) -> Any:
    """what ``opener`` opens, carrying no column tokens.

    :param opener: what opens a table or a reader
    :ptype opener: Callable[[], pa.Table | pa.RecordBatchReader]
    :return: the table or reader
    :rtype: pa.Table | pa.RecordBatchReader
    """
    return _unstamped(opener())


def _file_identity(path: Path) -> tuple[str, int, int, int]:
    """a file's identity: where it is, its inode, size and modification time (a store's files are never written
    again: a new file at the same name is another inode).

    :param path: the file
    :ptype path: Path
    :return: (path, inode, bytes, modified ns)
    :rtype: tuple[str, int, int, int]
    """
    status = os.stat(path, follow_symlinks=False)
    return (str(path), status.st_ino, status.st_size, status.st_mtime_ns)


@functools.lru_cache(maxsize=_TOKENED_FILES)
def _tokens_at(identity: tuple[str, int, int, int]) -> FileTokens | None:
    """the tokens of the file ``identity`` names, read from its footer once per process (:func:`file_tokens`).

    :param identity: the file's identity (:func:`_file_identity`)
    :ptype identity: tuple[str, int, int, int]
    :return: its tokens, or None
    :rtype: FileTokens | None
    """
    with pa.memory_map(identity[0], "r") as source:
        return _tokens_of(ipc.open_file(source).schema)


def file_tokens(path: Path) -> FileTokens | None:
    """the column tokens a file's footer holds (its schema, memory-mapped: no page of rows read); None for none.
    Kept per process by the file's identity (path, inode, bytes, modified), the least recently read of
    65,536 let go first. Blocking (a stat, a footer read): off the loop.

    :param path: the file
    :ptype path: Path
    :return: its tokens, or None
    :rtype: FileTokens | None
    """
    _require_arrow()
    return _tokens_at(_file_identity(path))


def column_print(path: Path, columns: Collection[str]) -> str:
    """the print of ``columns`` of one file: ``"<rows token>|column=token;..."`` (columns sorted; a column the file
    holds no token for prints empty). A file holding no tokens prints as its identity
    (``"file:<path>:<inode>:<bytes>:<modified ns>"``): any write moves it.

    :param path: the file
    :ptype path: Path
    :param columns: the columns read
    :ptype columns: Collection[str]
    :return: the print
    :rtype: str
    """
    tokens = file_tokens(path)
    if tokens is None:
        name, inode, size, modified = _file_identity(path)
        printed = f"file:{name}:{inode}:{size}:{modified}"
    else:
        printed = tokens.rows + "|" + ";".join(f"{c}={tokens.columns.get(c, '')}" for c in sorted(columns))
    return printed


def _part_file_schema(schema: Any, part_schema: Any) -> Any:
    """the schema a part given as rows is written with: the table's columns, and the table's metadata with every key
    the part's own schema carries over it (a part's run list, :data:`RUN_LIST_KEY`, is in its own footer, as a part
    linked as a file keeps its). A part carrying no metadata is written with the table's schema exactly, as before.
    Column tokens (:data:`COLUMN_TOKENS_KEY`) are never carried: they are minted for one file's columns
    (:func:`stamped`), and a part cut from a stamped table holds other rows.

    :param schema: the table's schema (:attr:`Parts.schema`)
    :ptype schema: pa.Schema
    :param part_schema: the part's rows' schema, the same columns
    :ptype part_schema: pa.Schema
    :return: the schema to write the part's file with
    :rtype: pa.Schema
    """
    carried = {key: value for key, value in (part_schema.metadata or {}).items() if key != COLUMN_TOKENS_KEY}
    if not carried:
        return schema
    return schema.with_metadata({**(schema.metadata or {}), **carried})


def _rows_as_listed(batches: Iterator[Any], listed: Any, what: str) -> Iterator[Any]:
    """``batches``, refused at their end unless they hold exactly the rows their run list counts.

    WHY: rows filtered or taken from a part keep its schema metadata, and so its run list (pyarrow keeps a table's
    metadata through ``filter``, ``take`` and ``slice``). A part published from them with that list would carry
    another part's runs in its footer, and every reader routes by the footer. A list whose rows do not sum to the
    part's is such a stale list. The count is one sum over the list (one value a run) and one add a batch, never a
    look at a row.

    :param batches: the part's record batches
    :ptype batches: Iterator[pa.RecordBatch]
    :param listed: the part's run list (:data:`RUN_LIST_SCHEMA`)
    :ptype listed: pa.Table
    :param what: the table and part, for the error
    :ptype what: str
    :return: the same batches
    :rtype: Iterator[pa.RecordBatch]
    :raises ValueError: once they are spent, when they hold other than the list's rows
    """
    expected = pc.sum(listed.column("rows")).as_py() or 0
    held = 0
    for batch in batches:
        held += batch.num_rows
        yield batch
    if held != expected:
        raise ValueError(
            f"{what}: its run list counts {expected} rows and it holds {held}: a list kept from the rows it was cut"
            " from; give the part its own list (copy_parts.with_run_list)"
        )


def _write_parts(
    part_dir: Path,
    tables: Mapping[str, Any],
    base: _Manifest | None,
    room: Callable[[], int],
    reclaim: Callable[[Callable[[], bool]], object],
) -> tuple[_Manifest, dict[str, os.stat_result], int]:
    """write a version's new files into ``part_dir`` (made only when a file is written) and make its manifest: the
    files ``tables`` names, and every file of ``base`` they do not replace, named as the base names it.

    A table given whole is one file; one given as :class:`Parts` is a schema file and a file per part, and with a base
    holding it in parts keeps every base part ``Parts`` does not name. A table of the base that ``tables`` does not
    name is kept whole. What is kept is the base's own lines: no file is touched for it, and a table left alone is the
    base's own mapping.

    :param part_dir: the publish's own directory under the parts directory
    :ptype part_dir: Path
    :param tables: name -> a table, a reader of its batches, what opens either, or :class:`Parts`
    :ptype tables: Mapping[str, Any]
    :param base: the manifest of the version to keep what is not replaced from, or None
    :ptype base: _Manifest | None
    :param room: the bytes every new file together may take, now (asked before each batch)
    :ptype room: Callable[[], int]
    :param reclaim: called before a batch past ``room`` is refused (:func:`_write_file`)
    :ptype reclaim: Callable[[Callable[[], bool]], object]
    :return: the manifest, each file written or linked into ``part_dir`` by name, and the bytes written
    :rtype: tuple[_Manifest, dict[str, os.stat_result], int]
    :raises SharedArrowFullError: when they would take more than ``room``
    :raises ValueError: when a part's columns are not its table's, or a table in parts changed its columns from the
        base's (publish it without a base)
    """
    made: dict[str, os.stat_result] = {}
    written = 0

    def left() -> int:
        return room() - written

    def placed(file_name: str) -> Path:
        if not made and not part_dir.is_dir():
            part_dir.mkdir()
        return part_dir / file_name

    def recorded(table_lines: dict[str, str], file_name: str, stat: os.stat_result) -> int:
        # the file's line in its table, replacing the base's: what the table's bytes grow by
        made[file_name] = stat
        before = table_lines.get(file_name)
        table_lines[file_name] = _line_of(file_name, part_dir.name, stat.st_size)
        return stat.st_size - (0 if before is None else _line_fields(before)[2])

    lines: dict[str, Mapping[str, str]] = {} if base is None else dict(base.lines)
    text: dict[str, str] = {} if base is None else dict(base.text)
    nbytes: dict[str, int] = {} if base is None else dict(base.nbytes)
    for name, source in tables.items():
        _valid_name(name, "table")
        table_lines: dict[str, str] = {}
        size = 0
        if isinstance(source, Parts):
            for part in source.parts:
                _valid_name(part, "part")
            schema_file = f"{name}{_PART_SEPARATOR}{_TABLE_SUFFIX}"
            held = None if base is None else base.lines.get(name)
            if held is not None and schema_file in held:
                _, held_dir, _ = _line_fields(held[schema_file])
                held_schema = _held_schema(str(part_dir.parent / held_dir / schema_file))
                if not held_schema.equals(source.schema):
                    raise ValueError(f"table {name!r} changed its columns from the base version's; publish it whole")
                # the base's schema file names the same columns: kept as its line, as an unchanged part is, never
                # written again (an empty Arrow file's create, write and stat: about 80 us of a 2 ms publish of four
                # changed parts on macOS, 2026-11-16)
                table_lines = dict(held)
                size = nbytes[name]
                if not held_schema.equals(source.schema, check_metadata=True):
                    # the same columns saying something new of the table (a copy's rule its parts were cut by,
                    # ``shared_copy.ruled_schema``): written again with the parts it describes, in the same publish
                    stat = _write_file(placed(schema_file), source.schema, iter(()), left, what=name, reclaim=reclaim)
                    written += stat.st_size
                    size += recorded(table_lines, schema_file, stat)
            else:
                path = placed(schema_file)
                stat = _write_file(path, source.schema, iter(()), left, what=name, reclaim=reclaim)
                written += stat.st_size
                size += recorded(table_lines, schema_file, stat)
            for part, rows in source.parts.items():
                file_name = f"{name}{_PART_SEPARATOR}{part}{_TABLE_SUFFIX}"
                if rows is None:
                    dropped = table_lines.pop(file_name, None)
                    size -= 0 if dropped is None else _line_fields(dropped)[2]
                    continue
                path = placed(file_name)
                if isinstance(rows, Path):
                    # a file already in the store (a worker's result): linked, its pages never copied
                    if not _file_schema(rows).equals(source.schema):
                        raise ValueError(f"table {name!r} part {part!r}: its columns are not the table's")
                    os.link(rows, path)
                    size += recorded(table_lines, file_name, os.stat(path))
                    continue
                part_schema, batches = _batches(rows)
                if not part_schema.equals(source.schema):
                    raise ValueError(f"table {name!r} part {part!r}: its columns are not the table's")
                listed = run_list_of(part_schema.metadata)
                if listed is not None:
                    batches = _rows_as_listed(batches, listed, f"table {name!r} part {part!r}")
                stat = _write_file(
                    path,
                    _part_file_schema(source.schema, part_schema),
                    batches,
                    left,
                    what=f"table {name!r} part {part!r}",
                    reclaim=reclaim,
                )
                written += stat.st_size
                size += recorded(table_lines, file_name, stat)
        else:
            schema, batches = _batches(source)
            file_name = f"{name}{_TABLE_SUFFIX}"
            stat = _write_file(placed(file_name), schema, batches, left, what=f"table {name!r}", reclaim=reclaim)
            written += stat.st_size
            size += recorded(table_lines, file_name, stat)
        lines[name] = table_lines
        text[name] = "".join(table_lines.values())
        nbytes[name] = size
    return _Manifest(lines=lines, text=text, nbytes=nbytes), made, written


def _imported(flat: Path, part_dir: Path) -> _Manifest:
    """a version written before manifests (its directory holding its files itself) as a manifest: each of its files
    linked into ``part_dir``, once, so a version made from it names them as any other. Only a store started over such
    a directory, held by a reader that outlived the process before, ever meets one.

    :param flat: the version's directory
    :ptype flat: Path
    :param part_dir: a directory of its own under the parts directory
    :ptype part_dir: Path
    :return: the manifest
    :rtype: _Manifest
    """
    part_dir.mkdir()
    lines: list[str] = []
    with os.scandir(flat) as listing:
        for entry in sorted(listing, key=lambda each: each.name):
            if _table_of(entry.name) is not None:
                os.link(entry.path, part_dir / entry.name)
                lines.append(_line_of(entry.name, part_dir.name, entry.stat().st_size))
    return _parsed_manifest(_MANIFEST_HEADER + "".join(lines))


def _shared_files(path: Path, mapped: Mapping[Any, Any]) -> Mapping[Any, Any]:
    """the mapped files that the version directory ``path`` holds too (:func:`_mapped_files` identifies each): what a
    mapping of it may take.

    :param path: a version's directory
    :ptype path: Path
    :param mapped: files mapped already, by identity
    :ptype mapped: Mapping[Any, pa.Table]
    :return: those of them ``path`` holds, read-only; empty when it is gone
    :rtype: Mapping[Any, pa.Table]
    """
    try:
        text = _manifest_text(path)
        if text is None:
            device = path.stat().st_dev
            with os.scandir(path) as listing:
                held: set[Any] = {(device, entry.inode()) for entry in listing}
        else:
            held = set(text.splitlines(keepends=True))
    except FileNotFoundError:
        # NOSILENT: the version is gone already: nothing to lend its first read
        return EMPTY
    return frozen((identity, table) for identity, table in mapped.items() if identity in held)


class _Pin:
    """a shared lock on a directory, let go when the last mapped file holding it is freed: what keeps a store
    counting a directory's files while any buffer taken from them lives (:class:`MappedTables`, ``pin=True``).

    Each mapped file's holder (:class:`_PinnedMap`) holds this object, so it is freed (and the lock let go) when the
    mapping holding it is closed and the last buffer over each of its files is freed, whatever thread frees it. It
    takes no lock of its own: a finalizer may run inside any code, a store's own locked sections included.

    :param descriptor: the open lock file holding the shared lock
    :ptype descriptor: int
    """

    __slots__ = ("__weakref__",)

    def __init__(self, descriptor: int) -> None:
        weakref.finalize(self, os.close, descriptor)


class _PinnedMap:
    """what one pinned file's buffers rest on: the file's whole map and its directory's pin. Every buffer read from the
    file is a slice of a foreign buffer whose base is this object, so it is freed -- the map unmapped, the pin let
    go -- only when the last of them is.

    :param whole: the file's whole map (a ``pa.memory_map`` buffer, which keeps the map once its file is closed)
    :ptype whole: pa.Buffer
    :param pin: the directory's lock
    :ptype pin: _Pin
    """

    __slots__ = ("pin", "whole")

    def __init__(self, whole: Any, pin: _Pin) -> None:
        self.whole = whole
        self.pin = pin


def _map_pinned(path: str, pin: _Pin | None) -> Any:
    """one Arrow IPC file mapped read-only, whose buffers keep the map alive: the map, and with it ``pin``, is freed
    only once no buffer over the file lives (a table, a slice, a cast that shares them).

    Mapped by Arrow (``pa.memory_map``), never by Python's ``mmap``: CPython's ``mmap.mmap`` calls
    ``fcntl(F_FULLFSYNC)`` on every file it maps on macOS (bpo-11277), a flush of the drive's cache each time, ~5 ms a
    file while another process writes (test_shared_arrow_claim_cost.py: 81-148x mapping bare, 1.1-1.2x now). A reports
    full start's claim of one result (2240 files, 1.98 GB) took 8.45-11.2 s that way, 7.9 s of it the fsync, where
    Arrow maps the same files in 0.49-0.51 s (2026-11-17). Linux (``/dev/shm`` in prod) flushes nothing either way:
    there the two maps are the same ``mmap(PROT_READ, MAP_SHARED)``. The map is taken whole, its file closed at once
    (the map holds its pages, not a descriptor), and the table read over a foreign buffer resting on the map and the
    pin together (:class:`_PinnedMap`), so the pin lives exactly as long as the last buffer over the file, as it did
    with a Python ``mmap`` under a ``py_buffer``.

    :param path: the file
    :ptype path: str
    :param pin: the directory's lock, held while the file is mapped; None for none
    :ptype pin: _Pin | None
    :return: the file's table
    :rtype: pa.Table
    """
    mapped = pa.memory_map(path, "r")
    try:
        whole = mapped.read_buffer()
    finally:
        mapped.close()
    if pin is not None:
        whole = pa.foreign_buffer(whole.address, whole.size, base=_PinnedMap(whole, pin))
    return ipc.open_file(pa.BufferReader(whole)).read_all()


class _Closes(Protocol):
    """what a job keeps over a mapping (:meth:`MappedTables.kept`): closed with the mapping."""

    def close(self) -> None:
        """let go of what it holds over the mapping (its connection, and through it the mapped tables).

        :return: nothing
        :rtype: None
        """


def _serving_loop() -> asyncio.AbstractEventLoop | None:
    """the event loop running on the calling thread; None off any loop.

    :return: the loop, or None
    :rtype: asyncio.AbstractEventLoop | None
    """
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        # NOSILENT: a let-go off any loop (a script, a worker) has no loop to hand its turns to; it sleeps them
        return None


def _turns_with(loop: asyncio.AbstractEventLoop | None) -> LoopTurns:
    """the turns a let-go takes with ``loop``: handed to it from any other thread; slept on its own thread, which a
    turn handed to itself would only stall (it waits for a callback its own thread cannot run meanwhile).

    :param loop: the serving loop, or None
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: the turns
    :rtype: LoopTurns
    """
    return LoopTurns(None if loop is None or _serving_loop() is loop else loop)


#: the C library's ``malloc_trim``, where it has one (glibc), called through ``ctypes.CDLL``, which lets the interpreter
#: lock go for the call; None elsewhere (musl, macOS), where :func:`_free_in_turns` frees without it
_MALLOC_TRIM: Final[Any] = getattr(ctypes.CDLL(None), "malloc_trim", None)

#: the tables :func:`_free_in_turns` frees between two of its allocator reliefs (:data:`_MALLOC_TRIM`)
_TABLES_A_RELIEF: Final = 64


def _free_in_turns(held: list[Any], loop: asyncio.AbstractEventLoop | None = None) -> None:
    """let go of ``held``'s tables one at a time, last first, emptying the list, the thread handing the serving loop
    a turn whenever it has held the interpreter lock its share (:class:`~threetears.core.loop_turns.LoopTurns`).

    Freeing a table frees every array it is the last to hold in one cascade of deallocations in C, during which no
    other thread runs; a dictionary of tables freed whole is one cascade for all of them, as long as every array of a
    version (its files times their columns). One table at a time is one cascade a table. The caller drops its own
    references first, so each table goes here, never with the mapping that held it.

    WHY the turns: between two tables the waiting event loop was left to CPython's switch interval, and on a busy
    host it is often not the thread handed the lock: an idle reader letting its 2236 lent files of 200 columns go held
    the loop 20-31 ms past the host's own lateness, each free 0.05 ms (a 10-core Apple host, 2026-11-21; the bound is
    20 ms). Handed over every half millisecond, no stretch of the let-go held it past 8 ms there.

    WHY the loop (2026-11-26): with no loop to hand to, a turn is a 0.2 ms sleep that only offers the lock, which a
    loaded host often does not schedule the loop's thread within (:class:`~threetears.core.loop_turns.LoopTurns`). A
    let-go run on another thread than the loop it serves passes that loop (``MappedTables.close(loop=)``) and each
    turn is handed: the let-go waits for the loop to have run.

    WHY the allocator's relief (2026-11-26): the frees' small blocks wait in glibc's fast bins, and a later free that
    needs them merged merges all of them at once, inside the free, the interpreter lock held: one table of an idle
    reader's 2237 lent ones took 25-117 ms to free (one near the end, whichever it is), so the let-go held the loop
    19-33 ms past the host's on every runner the pool scheduled it on (Linux containers on arm64 and x86 hosts), and
    109 ms on a 24-core x86 host, against the 20 ms bound of the in-process reader's let-go test (a reader since
    removed; the frees are every let-go's). ``malloc_trim`` every :data:`_TABLES_A_RELIEF` tables merges them a few at a time, the lock let go:
    measured 1.0-3.3 ms past the host, the let-go's whole time a third longer.

    :param held: the tables, the one to free first last; emptied
    :ptype held: list[pa.Table]
    :param loop: the serving loop to hand the turns to; None to sleep them (no loop to hand to)
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: nothing
    :rtype: None
    """
    turns = _turns_with(loop)
    while held:
        held.pop()
        if _MALLOC_TRIM is not None and len(held) % _TABLES_A_RELIEF == 0:
            _MALLOC_TRIM(ctypes.c_size_t(0))
        turns.take()


#: the schema metadata key a part of a per-run table carries its run list under, in its own file's footer
#: (design-copy-writes-only-what-changed.md 2.1): the bytes of an Arrow IPC stream of one :data:`RUN_LIST_SCHEMA`
#: table. Written once with the part and never apart from it, so a part and its list cannot disagree. The one key:
#: ``copy_parts`` writes it (``with_run_list``) and re-exports it under its own name
RUN_LIST_KEY: Final = b"threetears.runs"

#: a part's run list: each run the part holds, once, by run; its rows in the part; its newest time (seconds since the
#: epoch, ``-inf`` for none, as ``shared_copy.part_runs_job``). None only in a process without pyarrow, which maps
#: nothing
RUN_LIST_SCHEMA: Final[Any] = (
    None
    if _ARROW_EXTRA is not None
    else pa.schema(
        [
            pa.field("run", pa.int64(), nullable=False),
            pa.field("rows", pa.int64(), nullable=False),
            pa.field("at", pa.float64(), nullable=False),
        ]
    )
)


def run_list_of(metadata: Mapping[bytes, bytes] | None) -> Any:
    """a part's run list from its file's footer (:data:`RUN_LIST_KEY`): the schema metadata of the opened file
    (``ipc.open_file(...).schema.metadata``, which reads the footer and no page of rows). What a mapping decodes once
    for each part it maps (:class:`MappedTables`, ``runs=``). None for a part written without one (today's parts, a
    writer's piece before the list, a part under the tier floor): never an error here.

    :param metadata: the schema's metadata, or None for none
    :ptype metadata: Mapping[bytes, bytes] | None
    :return: the run list (:data:`RUN_LIST_SCHEMA`), one chunk a column; None when the part carries none
    :rtype: pa.Table | None
    :raises ValueError: when the key holds no run list as ``copy_parts.with_run_list`` writes it (not Arrow, other
        columns, types or nullability, or runs not distinct and in order)
    """
    raw = None if metadata is None else metadata.get(RUN_LIST_KEY)
    if raw is None:
        return None
    try:
        held = ipc.open_stream(pa.py_buffer(raw)).read_all()
    except pa.ArrowInvalid as error:
        raise ValueError(f"a part's run list ({len(raw)} bytes) is not Arrow: {error}") from error
    if not held.schema.equals(RUN_LIST_SCHEMA):
        raise ValueError(f"a part's run list holds {held.schema}, not {RUN_LIST_SCHEMA}")
    held = held.combine_chunks()
    runs = held.column("run").combine_chunks()
    if len(runs) > 1 and not pc.all(pc.greater(runs.slice(1), runs.slice(0, len(runs) - 1))).as_py():
        raise ValueError("a part's run list holds its runs out of order or twice")
    return held


@dataclass(frozen=True)
class TableParts:
    """one table's parts in a mapping (:attr:`MappedTables.parts`), each by its name, with the run list its footer
    carries (:data:`RUN_LIST_KEY`), decoded once as the mapping was made. Read-only: a mapping holds one per table
    held in parts, built whole and never changed.

    What it holds is bounded by the table's parts, never by its rows or keys: one name, one reference to the part's
    mapped table (the same table the mapping's :attr:`MappedTables.tables` concatenates, no buffer of its own), and
    one small run list a part (about 24 bytes a run). A table's schema file (part ``""``, no rows) is not a part here.

    :ivar names: every part's name, sorted, so a caller finds a scope's parts by bisecting
    :ivar rows: part name -> the part's mapped rows
    :ivar runs: part name -> its decoded run list ``(run, rows, at)``; a part that carries none is absent
    :ivar columns: the table's columns file's schema (part ``""``, no rows), its metadata as written (a copy records
        the rule its parts were cut by there, ``copy_parts.recorded_rule_of``); None when the mapping holds none
    """

    names: tuple[str, ...]
    rows: Mapping[str, Any]
    runs: Mapping[str, Any]
    columns: Any = None


class MappedTables:
    """Arrow tables memory-mapped read-only from a directory: every process mapping it shares its pages, and no row
    is copied into this one. Close it when done; a table kept past :meth:`close` keeps its pages mapped, and, mapped
    with ``pin=True``, its directory's shared lock too, so a store keeps counting the files until the last buffer
    over them is freed. Without ``pin`` it keeps neither the lock nor its files' place in the store.

    A version made from another (``base=``) names most of the other's files as its own: given the other's
    mapped files (``reuse``, its :attr:`by_inode`), a file that is the same file (its manifest line, or for a directory
    holding its files itself its device and inode) is taken from it as
    it is, never mapped again, so a version's first read maps only what changed. The pages are the same either way: a
    file is never written once it is in place. The caller keeps every file it lends linked or mapped while this is
    made (a lease, a lock, or the mapping itself, which keeps an unlinked file's inode, and so its number, in use).

    :param name: the directory's name (a version's, a result's slot)
    :ptype name: str
    :param path: the directory
    :ptype path: Path
    :param lock: whether to hold a shared lock on the directory while mapped
    :ptype lock: bool
    :param reuse: another mapping's files by identity (:attr:`by_inode`), taken as they are where they are the same
        files
    :ptype reuse: Mapping[Any, pa.Table] | None
    :param pin: hold the directory's shared lock (when it has a lock file) until :meth:`close` AND the last buffer
        over its files is freed, not only until :meth:`close`; each file's buffers then rest on its map and the pin
        together (:func:`_map_pinned`), zero-copy as ever
    :ptype pin: bool
    :param only: map these tables alone (a few tables of a result holding many, :meth:`SegmentTables.mapped`); None
        for every table the directory holds
    :ptype only: Collection[str] | None
    :param runs: decodes a part's run list from its file's schema metadata (:func:`run_list_of`, the footer the copy
        writes), called once for each part this maps that ``reuse_runs`` does not hold already, never per read
    :ptype runs: Callable[[Mapping[bytes, bytes] | None], pa.Table | None]
    :param reuse_runs: another mapping's decoded run lists by file identity (:attr:`runs_by_inode`), taken for the
        same files as they are, never decoded again
    :ptype reuse_runs: Mapping[Any, pa.Table | None] | None
    :ivar name: the directory's name
    :ivar tables: table name -> the mapped table (a table in parts: its parts' rows side by side, in file-name order)
    :ivar parts: table name -> its parts by name with their run lists (:class:`TableParts`), for each table held in
        parts; a table held whole has none
    """

    def __init__(
        self,
        name: str,
        path: Path,
        *,
        lock: bool,
        reuse: Mapping[Any, Any] | None = None,
        pin: bool = False,
        only: Collection[str] | None = None,
        runs: Callable[[Mapping[bytes, bytes] | None], Any] = run_list_of,
        reuse_runs: Mapping[Any, Any] | None = None,
    ) -> None:
        self.name = name
        self._path = path
        # set before anything is mapped, so a constructor that fails part way unmaps what it mapped (:meth:`_unmap`)
        # and raises its own error; unset, the unmap raised AttributeError in its place (a runner out of descriptors
        # mapping a version's 2240 files was reported as a missing attribute, 2026-11-21)
        self.tables: Mapping[str, Any] = EMPTY
        self.parts: Mapping[str, TableParts] = EMPTY
        self._by_inode: Mapping[Any, Any] = EMPTY
        self._runs_by_inode: Mapping[Any, Any] = EMPTY
        self._maps: list[Any] = []
        self._descriptor: int | None = None
        #: guards :attr:`_connections`, :attr:`_states` and :attr:`_closed` against a job's own threads and the
        #: kept-version thread that closes an idle mapping (:class:`_KeptVersions`). Reentrant: a state's ``make``
        #: calls :meth:`connect`, which takes it too
        self._state_lock = threading.RLock()
        #: every connection :meth:`connect` made that is still alive, closed with this (:meth:`close`); held weakly,
        #: replaced whole under ``_state_lock``, so a job's own closed and dropped connection is not kept
        self._connections: FrozenWeakSet[Any] = FrozenWeakSet()
        #: a job's per-mapping state by its key (:meth:`kept`), closed with this; read-only, replaced whole under
        #: ``_state_lock``
        self._states: Mapping[str, _Closes] = EMPTY
        self._closed = False
        #: the cached lock a kept mapping holds in place of the read lock while it waits for its next read
        #: (:meth:`MappedVersion.park`)
        self._parked: int | None = None
        if lock:
            self._descriptor = _locked(path, fcntl.LOCK_SH)
            if self._descriptor is None:
                raise LookupError(f"shared Arrow {name!r} is gone")
        #: the pinned directory's lock, freed once this is closed and the last buffer over its files is
        pinned: _Pin | None = None
        if pin:
            descriptor = _locked(path, fcntl.LOCK_SH)
            pinned = None if descriptor is None else _Pin(descriptor)
        #: each file's table, by the file's identity (:func:`_mapped_files`), for a later version's mapping to take
        #: (``reuse``): ``_by_inode``, set above
        held = reuse or EMPTY
        held_runs = reuse_runs or EMPTY
        by_inode: dict[Any, Any] = {}
        runs_by_inode: dict[Any, Any] = {}
        pieces: dict[str, list[Any]] = {}
        # function-local while built; each table's turns read-only in its TableParts below
        named: dict[str, dict[str, Any]] = {}
        named_runs: dict[str, dict[str, Any]] = {}
        named_columns: dict[str, Any] = {}
        try:
            # sorted, so a table's schema file (``{table}@.arrow``) comes before its parts, and parts in name order
            for name, file, identity in _mapped_files(path):
                table = _table_of(name)
                if table is not None and (only is None or table in only):
                    piece = held.get(identity)
                    if piece is None and pin:
                        piece = _map_pinned(file, pinned)
                    elif piece is None:
                        mapped = pa.memory_map(file, "r")
                        self._maps.append(mapped)
                        piece = ipc.open_file(mapped).read_all()
                    by_inode[identity] = piece
                    pieces.setdefault(table, []).append(piece)
                    split = name[: -len(_TABLE_SUFFIX)].split(_PART_SEPARATOR, 1)
                    if len(split) == 2:
                        # a table in parts; its schema file (part "") marks it so, and holds no part
                        table_parts = named.setdefault(table, {})
                        table_runs = named_runs.setdefault(table, {})
                        part = split[1]
                        if not part:
                            # the columns file's schema, its metadata whole: what a keyed read of the mapping reads
                            # the table's recorded rule from, no file opened again
                            named_columns[table] = piece.schema
                        if part:
                            # decoded once a file: taken from the mapping this one reuses when it decoded it already
                            run_list = held_runs[identity] if identity in held_runs else runs(piece.schema.metadata)
                            runs_by_inode[identity] = run_list
                            table_parts[part] = piece
                            if run_list is not None:
                                table_runs[part] = run_list
        except BaseException:
            self._by_inode = MappingProxyType(by_inode)
            self._unmap()
            raise
        # read-only once built, never changed in place: a later version's mapping takes it (:attr:`by_inode`)
        self._by_inode = MappingProxyType(by_inode)
        self._runs_by_inode = MappingProxyType(runs_by_inode)
        # a table in parts is its parts' chunks side by side: concatenating tables copies no buffer
        tables = {name: held[0] if len(held) == 1 else pa.concat_tables(held) for name, held in pieces.items()}
        self.tables = MappingProxyType(tables)
        # file-name order is not part-name order ("a.arrow" sorts after "a-x.arrow"): the names are sorted again
        self.parts = MappingProxyType(
            {
                table: TableParts(
                    tuple(sorted(rows)),
                    MappingProxyType(rows),
                    MappingProxyType(named_runs[table]),
                    named_columns.get(table),
                )
                for table, rows in named.items()
            }
        )

    @property
    def by_inode(self) -> Mapping[Any, Any]:
        """each mapped file's table by the file's identity -- a version's file by its manifest line (a line names one
        file, never reused), a file its directory holds itself by (device, inode) -- what a later version's mapping
        takes (``reuse``).

        :return: (device, inode) -> the file's table; empty once closed
        :rtype: Mapping[Any, pa.Table]
        """
        return self._by_inode

    @property
    def runs_by_inode(self) -> Mapping[Any, Any]:
        """each mapped part's decoded run list (None for a part carrying none) by the file's identity, as
        :attr:`by_inode` keys it: what a later version's mapping takes (``reuse_runs``) so a file is decoded once.

        :return: file identity -> its run list or None; empty once closed
        :rtype: Mapping[Any, pa.Table | None]
        """
        return self._runs_by_inode

    def connect(self, *, schema: str | None = None, config: Mapping[str, Any] | None = None) -> Any:
        """a new in-memory DuckDB connection with every table as a view over its mapped Arrow, no row copied.

        :param schema: the schema the views are made in; None for the connection's default
        :ptype schema: str | None
        :param config: DuckDB settings (``threads``, ``memory_limit``)
        :ptype config: Mapping[str, Any] | None
        :return: the connection; close it when done. :meth:`close` closes it if it is still open then, because its
            views hold the mapped tables, and so the files' maps, past the mapping's close: the store, which sees only
            the lock, would retire the version and unlink its files under it (reports' compute workers held 2.1 GiB
            of deleted files that way, 2026-12-06). A connection a job keeps across jobs at the same version belongs
            in :meth:`kept`
        :rtype: duckdb.DuckDBPyConnection
        :raises ImportError: when duckdb is not installed
        """
        _require_duckdb()
        connection = duckdb.connect(":memory:", config=dict(config or {}))
        with self._state_lock:
            self._connections = self._connections.with_item(connection)
        if schema is not None:
            connection.execute(f"CREATE SCHEMA IF NOT EXISTS {_quoted(schema)}")
        for name, table in self.tables.items():
            registered = f"{_REGISTERED_PREFIX}{name}"
            connection.register(registered, table)
            qualified = _quoted(name) if schema is None else f"{_quoted(schema)}.{_quoted(name)}"
            connection.execute(f"CREATE VIEW {qualified} AS SELECT * FROM {_quoted(registered)}")
        return connection

    def kept[S: _Closes](self, key: str, make: Callable[[MappedTables], S]) -> S:
        """a job's own state over this mapping (a connection, views, functions over them): ``make(self)``, built once
        per mapping, the same object handed to every later job that reads this mapping, and closed with it
        (:meth:`close`), before its files are unmapped.

        WHY on the mapping (2026-12-06): a worker keeps a version mapped between jobs and moves it onto each newer
        version as it is published (:class:`_KeptVersions`), closing the old mapping. State a job kept in its own
        module over the old mapping outlived that close, held the version's tables, and so its files' maps after the
        store had unlinked them. Kept here, the state goes when the version goes, and a job never sees state over
        another version: a new mapping starts with none.

        :param key: names the state; one key, one kind of state
        :ptype key: str
        :param make: builds the state from this mapping, called at most once per key while the mapping is open. It
            may call :meth:`connect` (and should, for a connection), but not :meth:`kept` for the same key
        :ptype make: Callable[[MappedTables], S]
        :return: the state
        :rtype: S
        :raises ValueError: when this mapping is closed
        """
        with self._state_lock:
            if self._closed:
                raise ValueError(f"shared Arrow {self.name!r} is closed: no state is kept over it")
            state = self._states.get(key)
            if state is None:
                state = make(self)
                self._states = with_entries(self._states, {key: state})
            # the state under a key is the one ``make`` for that key built
            return cast("S", state)

    def close(self, *, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """close every state kept over this mapping (:meth:`kept`) and every connection :meth:`connect` made that is
        still open, then unmap the files and let the lock go. Harmless twice.

        :param loop: the serving loop the tables' let-go hands its turns to (:func:`_free_in_turns`); None for none
        :ptype loop: asyncio.AbstractEventLoop | None
        :return: nothing
        :rtype: None
        """
        # taken out whole under the lock, closed outside it: a state's close may take a while, and nothing reaches
        # them once they are out
        with self._state_lock:
            self._closed = True
            states, self._states = self._states, EMPTY
            connections, self._connections = tuple(self._connections), FrozenWeakSet()
        # the states first (each may close its own connections), then whatever connection is left open, before any
        # table is freed or file unmapped. One that fails is said and the rest are closed: the maps must go
        for state in (*states.values(), *connections):
            try:
                state.close()
            except Exception as exc:  # noqa: BLE001 -- a close that fails must not keep the version's files mapped; contained, so it is counted
                contain(exc, log=log, what="a state or connection kept over a shared Arrow mapping failed to close")
        # freed in turns, a joined table before the parts it joins (:func:`_free_in_turns`): a part freed while a
        # joined table still holds its arrays frees nothing, and the joined table freed last would free them all at once
        held = [*self._by_inode.values(), *self.tables.values()]
        self.tables = EMPTY
        # the parts by name hold the same mapped tables: dropped with them, so none keeps a file mapped past the close
        self.parts = EMPTY
        self._runs_by_inode = EMPTY
        self._by_inode = EMPTY
        _free_in_turns(held, loop)
        for mapped in self._maps:
            mapped.close()
        self._maps = []
        for descriptor in (self._descriptor, self._parked):
            if descriptor is not None:
                os.close(descriptor)
        self._descriptor = self._parked = None

    def _unmap(self) -> None:
        """:meth:`MappedTables.close`, for a constructor that failed part way.

        :return: nothing
        :rtype: None
        """
        MappedTables.close(self)

    def __enter__(self) -> MappedTables:
        return self

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        self.close()


class MappedVersion(MappedTables):
    """a published version mapped in a worker, holding the version's shared lock while mapped.

    :param root: the store's directory
    :ptype root: Path | str
    :param version: the version
    :ptype version: str
    :param reuse: another version's mapped files by identity (:attr:`MappedTables.by_inode`), taken where they are the
        same files
    :ptype reuse: Mapping[Any, pa.Table] | None
    :param runs: decodes a part's run list from its file's schema metadata, once a part (:class:`MappedTables`)
    :ptype runs: Callable[[Mapping[bytes, bytes] | None], pa.Table | None]
    :param reuse_runs: another version's decoded run lists by identity (:attr:`MappedTables.runs_by_inode`)
    :ptype reuse_runs: Mapping[Any, pa.Table | None] | None
    :raises LookupError: when the version is gone
    """

    def __init__(
        self,
        root: Path | str,
        version: str,
        *,
        reuse: Mapping[Any, Any] | None = None,
        runs: Callable[[Mapping[bytes, bytes] | None], Any] = run_list_of,
        reuse_runs: Mapping[Any, Any] | None = None,
    ) -> None:
        name = _valid_name(version, "version")
        super().__init__(
            name, Path(root) / _VERSIONS_DIR / name, lock=True, reuse=reuse, runs=runs, reuse_runs=reuse_runs
        )

    def park(self) -> bool:
        """hold the version as a cache between reads: its cached lock taken, then its read lock let go. A sweep then
        sees a version held only for a next read, which the store revokes once it is superseded
        (:class:`_KeptVersions`).

        :return: whether it was parked; False when it holds no read lock, or the version has no cached lock file (one
            written before eviction), and then it keeps its read lock as it is
        :rtype: bool
        """
        if self._descriptor is None or self._parked is not None:
            return False
        # it holds the read lock, so the version cannot be retired between: no identity check
        cached = _locked(self._path, fcntl.LOCK_SH, _CACHED_FILE, verify=False)
        if cached is None:
            return False
        os.close(self._descriptor)
        self._descriptor, self._parked = None, cached
        return True

    def unpark(self) -> bool:
        """read the parked version again: its read lock taken, then its cached lock let go.

        :return: whether it holds its read lock now; False when it could not be taken (the version is being retired),
            and then it is still parked, for the caller to close
        :rtype: bool
        """
        if self._parked is None:
            return self._descriptor is not None
        # it holds the cached lock, so the version cannot be retired between: no identity check
        reading = _locked(self._path, fcntl.LOCK_SH, verify=False)
        if reading is None:
            return False
        os.close(self._parked)
        self._descriptor, self._parked = reading, None
        return True


def _stamp_superseded(path: Path) -> None:
    """stamp the moment a version stops being current: its cached lock file's modification time, one ``utime`` (no
    lock, no write of the version), read only when a write short of room waits for the version's let-go, for the age
    it reports (``threetears_cache_evicted_age_seconds``).

    :param path: the version's directory
    :ptype path: Path
    :return: nothing
    :rtype: None
    """
    with contextlib.suppress(FileNotFoundError):  # NOSILENT: a version written before eviction, or retired: no age
        os.utime(path / _CACHED_FILE)


def _current_name(root: str) -> str | None:
    """the version a store's directory names current (:meth:`SharedArrowStore._write_current`), read by a worker.

    :param root: the store's directory
    :ptype root: str
    :return: the version; None when nothing is current (the store restarted, or is gone)
    :rtype: str | None
    """
    try:
        return (Path(root) / _VERSIONS_DIR / _CURRENT_FILE).read_text().strip() or None
    except FileNotFoundError:
        # NOSILENT: nothing current (the store restarted): the caller keeps nothing
        return None


#: how often a switch onto the current version tries again when the version it read as current was retired before it
#: was mapped (superseded twice meanwhile): each try reads the newer name
_SWITCH_TRIES: Final = 3


class _KeptVersions:
    """a worker process's mapped version per store directory: the one it read last, kept between reads, and moved
    onto each newer version as soon as the store publishes it.

    Kept, a mapping holds its version's cached lock, not its read lock (:meth:`MappedVersion.park`), and a thread of
    this process waits for the store to revoke it (:data:`_REVOKE_FILE`). The store revokes a version as soon as a
    sweep finds it superseded and held only cached (:meth:`SharedArrowStore.sweep`); the thread then maps the current
    version, taking every file the two share from the kept mapping (``reuse``), so it maps only the files that changed,
    and lets the superseded one go. A mapping taken back for a read holds its read lock again first, so a version a
    job reads is never revoked from under it; a mapping a job held while it was superseded is moved on as the job
    ends (:meth:`give_back`), before its lease goes.

    Why move at once (Pace, 2026-11-26), not only when the store is short of room as before (2026-11-15): an idle
    worker kept the version it read last until its next job or an eviction, so every pod held one superseded version
    more than it reads -- the files of every change since that worker's last job, bounded by nothing but the store's
    budget. Moved at once, a pod holds only what is current and what a job is reading. The move costs the worker what
    its next job's map would have cost anyway (the changed files; the rest reused), paid on its own thread while it is
    idle: measured on macOS 2026-11-26 (``scratchpad/letgo/bench.py``, a version of 2240 files of 20 columns, one
    part changed, median of 7), the move maps in 8.7 ms and the superseded mapping closes in 1.2 ms, against 502 ms to
    map the version afresh -- what the next job paid before whenever a busy worker's superseded mapping was let go.

    What a kept read costs, measured on macOS 2026-11-15 (``scratchpad/au1/bench.py``, a 50-table version, best of
    7 x 2000): a lease and a kept read 80 us before, 106 us now -- the six syscalls of moving between the two locks (5
    us each on macOS, about 1 on Linux) -- against a pool job's 325 us round trip; a lease alone 62 us before and now.
    The alternative, telling idle from busy holders by the serving process's own leases, costs nothing per job but
    blocks a let-go behind any reader that holds no lease, for as long as it reads.

    :ivar hits: reads that found their version kept
    :ivar misses: reads that mapped it (another version, or none, was kept)
    """

    def __init__(self) -> None:
        #: a read-only snapshot replaced whole under ``_lock`` (decision 41); one entry per store
        self._kept: Mapping[str, MappedVersion] = EMPTY
        self._lock = threading.Lock()
        #: held by a read taking its mapping and by a thread moving a kept mapping onto the current version, so a job
        #: arriving mid-move waits for the moved mapping instead of mapping the version a second time. Taken before
        #: ``_lock``, never while holding it
        self._switching = threading.Lock()
        #: the kept mappings a thread waits to revoke, each once however often it is kept again; held weakly, replaced
        #: whole under ``_lock``
        self._watched: FrozenWeakSet[MappedVersion] = FrozenWeakSet()
        self.hits = 0
        self.misses = 0

    def take(self, root: str, version: str) -> MappedVersion:
        """the kept mapping of ``version``, or a fresh one (any other kept mapping let go first).

        :param root: the store's directory
        :ptype root: str
        :param version: the version
        :ptype version: str
        :return: the mapping, no longer kept until :meth:`give_back`
        :rtype: MappedVersion
        :raises LookupError: when the version is gone
        """
        with self._switching:
            with self._lock:
                kept = self._kept.get(root)
                self._kept = without_entries(self._kept, (root,))
                if kept is not None and kept.name == version and kept.unpark():
                    self.hits += 1
                    return kept
                self.misses += 1
            if kept is not None and kept.name != version:
                # the new version's files that are the kept one's are taken from it, never mapped again
                try:
                    return MappedVersion(root, version, reuse=kept.by_inode, reuse_runs=kept.runs_by_inode)
                finally:
                    kept.close()
            if kept is not None:
                # the same version, but its read lock could not be taken again (it is being retired)
                kept.close()
            return MappedVersion(root, version)

    def give_back(self, root: str, mapped: MappedVersion) -> None:
        """keep ``mapped`` for the next read while it is the current version. One a job read as it was superseded is
        moved onto the current version here, as the job ends (:meth:`_switch`): before the job's lease goes, so the
        sweep its release runs retires the superseded version at once. Let go when nothing is current.

        The move is paid on the job's way out, not by the next job: it maps only the changed files where the next job
        would have mapped the whole version afresh (nothing was kept), and frees what the let-go of the superseded
        mapping freed here before.

        :param root: the store's directory
        :ptype root: str
        :param mapped: the mapping
        :ptype mapped: MappedVersion
        :return: nothing
        :rtype: None
        """
        current = _current_name(root)
        if current is not None and current != mapped.name:
            with self._switching:
                self._switch(root, mapped)
            return
        self._keep(root, mapped, current)

    def _keep(self, root: str, mapped: MappedVersion, current: str | None) -> None:
        """park ``mapped`` and watch it for its revoke, kept for the next read; let it go when nothing is current, or
        another mapping is kept already.

        :param root: the store's directory
        :ptype root: str
        :param mapped: the mapping, holding its read lock
        :ptype mapped: MappedVersion
        :param current: the version the store names current, as read by the caller
        :ptype current: str | None
        :return: nothing
        :rtype: None
        """
        with self._lock:
            keep = current is not None and root not in self._kept
            # parked and watched under the lock the revoking thread takes, so it never sees a mapping half kept;
            # the current version with no cached lock file (written before eviction) is kept holding its read lock,
            # as before, and a superseded one is let go (nothing would move it on)
            if keep:
                parked = mapped.park()
                if (parked and not self._watch(root, mapped)) or (not parked and current != mapped.name):
                    keep = False
            if keep:
                self._kept = with_entries(self._kept, {root: mapped})
        if not keep:
            mapped.close()

    def counts(self) -> tuple[int, int]:
        """the hits and misses so far.

        :return: (hits, misses)
        :rtype: tuple[int, int]
        """
        with self._lock:
            return self.hits, self.misses

    def _watch(self, root: str, mapped: MappedVersion) -> bool:
        """start the thread that moves ``mapped`` on when the store revokes its version, once per mapping. Called
        under ``_lock``.

        :param root: the store's directory
        :ptype root: str
        :param mapped: the parked mapping
        :ptype mapped: MappedVersion
        :return: whether a thread watches it; False when its version has no revoke file or no thread could start, and
            then it must not be kept (nothing would let it go)
        :rtype: bool
        """
        if mapped in self._watched:
            return True
        try:
            descriptor = os.open(Path(root) / _VERSIONS_DIR / mapped.name / _REVOKE_FILE, os.O_RDONLY)
        except FileNotFoundError:
            # NOSILENT: retired meanwhile, or written before eviction: not kept
            return False
        waiter = threading.Thread(
            target=self._revoked,
            args=(descriptor, root, weakref.ref(mapped)),
            name="shared-arrow-kept-revoke",
            daemon=True,
        )
        try:
            waiter.start()
        except RuntimeError as exc:
            # NOSILENT: no thread to be had (the interpreter shutting down): the mapping is let go, not kept
            os.close(descriptor)
            contain(exc, log=log, what="a kept shared Arrow version's revoking thread could not start; let go")
            return False
        self._watched = self._watched.with_item(mapped)
        return True

    def _revoked(self, descriptor: int, root: str, ref: weakref.ref[MappedVersion]) -> None:
        """wait until the store revokes a kept version (lets go of its exclusive lock on the revoke file: the version
        superseded, or the store gone), then, if the mapping is still kept, move it onto the current version
        (:meth:`_switch`). The kept mapping's thread, in the worker's process: the mapping is never the event loop's.

        :param descriptor: the open revoke file
        :ptype descriptor: int
        :param root: the store's directory
        :ptype root: str
        :param ref: the mapping
        :ptype ref: weakref.ref[MappedVersion]
        :return: nothing
        :rtype: None
        """
        try:
            # blocks until the store lets go: the store's process dying lets go too, and every kept mapping then goes
            fcntl.flock(descriptor, fcntl.LOCK_SH)
        except OSError as exc:
            contain(exc, log=log, what="a kept shared Arrow version's revoke wait failed; its mapping is let go")
        finally:
            os.close(descriptor)
        mapped = ref()
        if mapped is None:
            return
        with self._switching:
            with self._lock:
                kept = self._kept.get(root) is mapped
                if kept:
                    self._kept = without_entries(self._kept, (root,))
                self._watched = self._watched.without_item(mapped)
            if kept:
                try:
                    self._switch(root, mapped)
                except Exception as exc:  # noqa: BLE001 -- a thread has no caller to raise to; contained, so it is counted
                    contain(exc, log=log, what="a kept shared Arrow version could not move onto the current one")

    def _switch(self, root: str, old: MappedVersion) -> None:
        """move a kept mapping onto the version the store names current: the current version mapped, every file the
        two share taken from ``old`` as it is (``reuse``), the new mapping kept in its place (:meth:`_keep`), and only
        then ``old`` let go. ``old`` is only let go when nothing else is current (the store gone or restarted).
        Called under ``_switching``, with ``old`` no longer kept.

        The new mapping is parked before ``old``'s cached lock goes, so the store's sweep after the let-go
        (:meth:`SharedArrowStore._await_let_go`) sees it held only cached: were it published over meanwhile, that sweep
        revokes it in turn, where one that found it read-held mid-map would have left it kept.

        :param root: the store's directory
        :ptype root: str
        :param old: the superseded mapping, parked
        :ptype old: MappedVersion
        :return: nothing
        :rtype: None
        """
        moved: MappedVersion | None = None
        try:
            for _ in range(_SWITCH_TRIES):
                current = _current_name(root)
                if current is None or current == old.name:
                    break
                try:
                    moved = MappedVersion(root, current, reuse=old.by_inode, reuse_runs=old.runs_by_inode)
                    break
                except LookupError:
                    # NOSILENT: superseded again and retired between the name's read and its map: read the newer one
                    continue
            if moved is not None:
                self._keep(root, moved, moved.name)
        finally:
            old.close()


#: the versions this worker process keeps mapped between reads
_KEPT_VERSIONS = _KeptVersions()


@contextlib.contextmanager
def read_version(root: Path | str, version: str) -> Iterator[MappedVersion]:
    """a worker's read of a version: the mapping it kept from its last read when that is the version, else a fresh
    one (the kept one's files reused, and it let go). After the block the mapping is kept for the next read, and
    moved onto each newer version the store publishes as it is published (:class:`_KeptVersions`), so an idle worker
    holds only the current version.

    The serving process must hold a lease on the version (:meth:`SharedArrowStore.lease`) until the read is done, so
    it is not retired between the hand-off and the mapping. One read at a time per process and store.

    :param root: the store's directory
    :ptype root: Path | str
    :param version: the version
    :ptype version: str
    :return: the mapped version
    :rtype: Iterator[MappedVersion]
    :raises LookupError: when the version is gone
    """
    mapped = _KEPT_VERSIONS.take(str(root), version)
    try:
        yield mapped
    finally:
        _KEPT_VERSIONS.give_back(str(root), mapped)


def _table_files(directory: Path, table: str) -> tuple[dict[str, Path], Path | None]:
    """each part of ``table`` a version (or a result) directory holds, by part name, and its schema file, which is not
    a part.

    :param directory: the directory
    :ptype directory: Path
    :param table: the table
    :ptype table: str
    :return: part name -> its file, and the schema file (None when the directory holds the table in no parts)
    :rtype: tuple[dict[str, Path], Path | None]
    """
    prefix = f"{table}{_PART_SEPARATOR}"
    schema_name = f"{prefix}{_TABLE_SUFFIX}"
    files = _files_of(directory)
    parts = {
        name[len(prefix) : -len(_TABLE_SUFFIX)]: held.path
        for name, held in files.items()
        if name.startswith(prefix) and name.endswith(_TABLE_SUFFIX) and name != schema_name
    }
    schema = files.get(schema_name)
    return parts, None if schema is None else schema.path


def merged_rows(root: Path | str, version: str, table: str, names: Sequence[str]) -> Callable[[], Any]:
    """what opens the rows of ``names`` (parts of ``table`` in ``version``) as one reader, in part-name order.

    For :class:`Parts` (a merged part :meth:`SharedArrowStore.publish` writes as it reaches it) and for a worker's
    :meth:`SegmentSlot.write`: the reader maps each part's file and hands on its record batches, so the merge copies
    each byte of the group once, into the new file, and reads nothing else. While the reader is open it holds a
    shared ``flock`` on the version, as any reader of it does, so no sweep retires the version under it.

    :param root: the store's directory
    :ptype root: Path | str
    :param version: the version holding the parts
    :ptype version: str
    :param table: the table held in parts
    :ptype table: str
    :param names: the parts to merge
    :ptype names: Sequence[str]
    :return: a callable taking no argument that returns a ``pyarrow.RecordBatchReader`` of their rows
    :rtype: Callable[[], pa.RecordBatchReader]
    """
    path = Path(root) / _VERSIONS_DIR / _valid_name(version, "version")
    _valid_name(table, "table")
    ordered = sorted(_valid_name(name, "part") for name in names)

    def held() -> int:
        descriptor = _locked(path, fcntl.LOCK_SH)
        if descriptor is None:
            raise LookupError(f"shared Arrow version {version!r} is gone")
        return descriptor

    def opened() -> Any:
        descriptor = held()
        try:
            files, schema_file = _table_files(path, table)
            missing = [name for name in ordered if name not in files]
            if missing or schema_file is None:
                raise LookupError(f"shared Arrow version {version!r} holds no part {missing} of table {table!r}")
            schema = _file_schema(schema_file)
        finally:
            os.close(descriptor)

        def batches() -> Iterator[Any]:
            # held again from the first batch to the last: a reader never read takes no lock and leaves none behind
            again = held()
            try:
                for name in ordered:
                    with pa.memory_map(str(files[name]), "r") as mapped:
                        reader = ipc.open_file(mapped)
                        for index in range(reader.num_record_batches):
                            yield reader.get_batch(index)
            finally:
                os.close(again)

        return pa.RecordBatchReader.from_batches(schema, batches())

    return opened


def merge_parts(store: SharedArrowStore, version: str, table: str, names: Sequence[str], into: str) -> Parts:
    """the :class:`Parts` that merge ``names`` (parts of ``table`` in ``version``) into one part, ``into``.

    Publish them on the version (``store.publish(new, {table: merge_parts(...)}, base=version)``): every part of the
    base outside the group is kept as the base's own file, each part of the group is dropped, and ``into`` is written from the group's
    mapped files (:func:`merged_rows`), so the merge writes the group's bytes once and nothing else. A reader sees the
    same rows in the same order before and after: the group must be a run of neighbours in part-name order, and
    ``into`` must sort into the run's place (``f"{first}.1"`` after the first part's name ``first``, say), so no other
    part falls between. ``into`` may be one of ``names``.

    Run it where the store is owned (the serving process, on a thread: the write is Arrow IPC and releases the
    interpreter lock). A worker process merges into a result instead, through :func:`merged_rows` and
    :meth:`SegmentSlot.write`, and the serving process links the claimed file as the part (:class:`Parts`).

    :param store: the store holding ``version``
    :ptype store: SharedArrowStore
    :param version: the version to merge in
    :ptype version: str
    :param table: the table held in parts
    :ptype table: str
    :param names: the parts to merge, at least two
    :ptype names: Sequence[str]
    :param into: the merged part's name
    :ptype into: str
    :return: the table's parts for :meth:`SharedArrowStore.publish`: ``into`` -> the merged rows, each other name -> None
    :rtype: Parts
    :raises ValueError: for fewer than two parts, a name that is not one plain path segment, a group that is not a run
        of neighbours, or an ``into`` that would sort past another part
    :raises LookupError: when the version is not held, or holds no such part
    """
    group = sorted({_valid_name(name, "part") for name in names})
    _valid_name(into, "part")
    if len(group) < 2:
        raise ValueError(f"a merge takes at least two parts of {table!r}, not {group}")
    with store.lease(version) as held:
        files, schema_file = _table_files(held.path, _valid_name(table, "table"))
        schema = _file_schema(schema_file) if files and schema_file is not None else None
    missing = [name for name in group if name not in files]
    if schema is None or missing:
        raise LookupError(f"shared Arrow version {version!r} holds no part {missing or group} of table {table!r}")
    others = sorted(set(files) - set(group))
    low, high = group[0], group[-1]
    between = [name for name in others if min(low, into) < name < max(high, into)]
    if between:
        raise ValueError(
            f"merging {group} of {table!r} into {into!r} would move parts {between} past merged rows: merge neighbours, "
            f"into a name that sorts in their place"
        )
    return Parts(schema=schema, parts={**dict.fromkeys(group), into: merged_rows(store.root, version, table, group)})


@dataclass(frozen=True)
class SegmentSlot:
    """a place reserved for one job's result: pickled to the worker, which writes into it once.

    :ivar root: the store's directory
    :ivar slot_id: the slot
    :ivar max_bytes: the most its tables may take
    """

    root: str
    slot_id: str
    max_bytes: int

    def write(self, tables: Mapping[str, Any]) -> int:
        """write the result's tables (in the worker): staged under a lock this process holds while it writes, then
        renamed into the slot whole. A writer that dies leaves a staging directory the store removes.

        :param tables: name -> a ``pyarrow.Table`` or a ``pyarrow.RecordBatchReader``
        :ptype tables: Mapping[str, pa.Table | pa.RecordBatchReader]
        :return: the bytes written
        :rtype: int
        :raises SharedArrowFullError: when they would pass the slot's ``max_bytes``; nothing is kept
        :raises FileExistsError: when the slot was written already
        """
        with self._staged() as (staging, target):
            written = _write_tables(_Place(staging, lambda: self.max_bytes), tables)
            os.rename(staging, target)
        return written

    @contextlib.contextmanager
    def writing(self) -> Iterator[WriteStep]:
        """write the result's tables in steps (in the worker): each step's tables written as it is given, so the
        worker holds one step's rows at a time, never the whole result's. Staged as :meth:`write` stages, the slot's
        ``max_bytes`` bounding every step together, and renamed into the slot whole as the block ends; a block that
        raises keeps nothing, and one whose steps wrote no table leaves the slot unwritten (its claim is None).

        :return: a context manager yielding the step: ``write(tables)`` (as :meth:`write` takes them), returning the
            bytes the step wrote
        :rtype: Iterator[Callable[[Mapping[str, Any]], int]]
        :raises SharedArrowFullError: when the steps together would pass the slot's ``max_bytes``; nothing is kept
        :raises ValueError: when a step names a table an earlier step wrote
        :raises FileExistsError: when the slot was written already
        """
        with self._staged() as (staging, target):
            step = WriteStep(_Place(staging, lambda: self.max_bytes))
            yield step
            if step.wrote_any:
                os.rename(staging, target)
            else:
                remove_tree(staging, log=log, what="an empty result's staging directory")

    @contextlib.contextmanager
    def _staged(self) -> Iterator[tuple[Path, Path]]:
        """a staging directory for the slot's result, held under an exclusive lock while it is written: the caller
        writes into it and renames it to the target; one the caller leaves (it raised) is removed.

        :return: a context manager yielding the staging directory and the slot's directory
        :rtype: Iterator[tuple[Path, Path]]
        :raises FileExistsError: when the slot was written already
        :raises RuntimeError: when its staging directory could not be locked
        """
        _require_arrow()
        segments = Path(self.root) / _SEGMENTS_DIR
        target = segments / self.slot_id
        if target.exists():
            raise FileExistsError(f"slot {self.slot_id} is written once")
        staging, descriptor = _locked_staging(segments, self.slot_id)
        try:
            yield staging, target
        except BaseException:
            remove_tree(staging, log=log, what="a failed result's staging directory")
            raise
        finally:
            os.close(descriptor)


def _once_each(names: set[str], tables: Mapping[str, Any]) -> None:
    """record a step's tables among those a slot's earlier steps wrote, refusing one written already.

    :param names: the tables written so far, added to
    :ptype names: set[str]
    :param tables: the step's
    :ptype tables: Mapping[str, Any]
    :return: nothing
    :rtype: None
    :raises ValueError: when the step names a table an earlier step wrote
    """
    again = sorted(names & set(tables))
    if again:
        raise ValueError(f"a slot's tables are written once each, and {again} were written already")
    names.update(tables)


def _piece_name(slot_id: str, index: int) -> str:
    """the directory a slot's piece is written as (:class:`PiecedSlot`).

    :param slot_id: the slot
    :ptype slot_id: str
    :param index: the piece, from 0
    :ptype index: int
    :return: the name
    :rtype: str
    """
    return f"{slot_id}{_PIECE_SEPARATOR}{index}"


def _locked_staging(segments: Path, owner: str) -> tuple[Path, int]:
    """a new staging directory for ``owner`` (a slot or a slot's piece) under ``segments``, with its lock file, held
    under an exclusive lock: a sweep leaves a locked staging directory alone, and removes it once its writer is gone.

    :param segments: the store's results directory
    :ptype segments: Path
    :param owner: the slot or piece it is staged for
    :ptype owner: str
    :return: the directory and the lock's descriptor (the caller closes it)
    :rtype: tuple[Path, int]
    :raises RuntimeError: when it could not be locked
    """
    staging = segments / f"{_STAGING_PREFIX}{owner}-{uuid.uuid7().hex[-8:]}"
    staging.mkdir()
    (staging / _LOCK_FILE).touch()
    descriptor = _locked(staging, fcntl.LOCK_EX)
    if descriptor is None:
        # never written unlocked: a sweep would take it from under the write
        remove_tree(staging, log=log, what="an unlockable staging directory")
        raise RuntimeError(f"{owner}'s staging directory {staging.name} could not be locked")
    return staging, descriptor


def _ask_store(address: str, authkey: bytes, request: Mapping[str, Any]) -> dict[str, Any]:
    """ask the serving process's store (its piece server, :meth:`SharedArrowStore.reserve_pieces`), and wait for
    the answer.

    :param address: the server's socket
    :ptype address: str
    :param authkey: the key it takes
    :ptype authkey: bytes
    :param request: what is asked
    :ptype request: Mapping[str, Any]
    :return: the answer
    :rtype: dict[str, Any]
    """
    with multiprocessing.connection.Client(address, family="AF_UNIX", authkey=authkey) as connection:
        connection.send(dict(request))
        answer: dict[str, Any] = connection.recv()
    return answer


def result_grow_to(max_bytes: int, piece_bytes: int) -> int:
    """the most a pool job's one result file may grow its piece to (``SharedArrowPool.run``'s ``result_grow_to``,
    ``reserve_pieces``' ``grow_to``): a quarter of the store's ``max_bytes`` (:data:`_RESULT_STORE_SHARE`'s why), never
    under ``piece_bytes``. The piece is still reserved at ``piece_bytes``; it grows only for a file that needs it, to
    what that file needs and an eighth more, the store's room checked again then. A file past this is refused
    (``SharedArrowFullError``).

    :param max_bytes: the store's bound (``SharedArrowStore.max_bytes``)
    :ptype max_bytes: int
    :param piece_bytes: the bytes the job's pieces are reserved at (its ``result_pieces``)
    :ptype piece_bytes: int
    :return: bytes
    :rtype: int
    :raises ValueError: when either is not positive
    """
    if max_bytes <= 0 or piece_bytes <= 0:
        raise ValueError(f"max_bytes and piece_bytes must be positive, not {max_bytes} and {piece_bytes}")
    return max(piece_bytes, max_bytes // _RESULT_STORE_SHARE)


@dataclass(frozen=True)
class PiecedSlot:
    """a place reserved for one job's result that grows a piece at a time (:meth:`SharedArrowStore.reserve_pieces`):
    pickled to the worker, which writes into it once, as it writes a :class:`SegmentSlot`. Each piece is reserved
    against the store's room as the one before it fills, never the whole result's bound at once; the store maps
    every piece as one result when it is claimed, so a publish of it is one version, never part of one.

    A file that would pass its piece moves, open, to the next piece, which the worker asks the serving process for
    (``address``): no row is written twice. A file that would pass a piece it is the only file of grows the piece in
    place, the store's room checked again, up to ``grow_to``. A file bigger than that fails the result; so does a
    store with no room for the next piece or the growth (counted in ``refused``).

    :ivar root: the store's directory
    :ivar slot_id: the slot
    :ivar piece_bytes: the bytes each piece is reserved at
    :ivar first_bytes: the first piece's bytes (the room there was for it, at most ``piece_bytes``)
    :ivar address: the serving process's piece server
    :ivar authkey: the key it takes
    :ivar grow_to: the most one piece may grow to for a file of its own: the bound on one file; ``piece_bytes`` (or
        less) for none
    """

    root: str
    slot_id: str
    piece_bytes: int
    first_bytes: int
    address: str
    authkey: bytes = field(repr=False)
    grow_to: int = 0

    def plain(self) -> tuple[str, str, int, int, str, bytes, int]:
        """the slot as plain data, what crosses to a ``process_workers`` job (it hands nothing else); :meth:`of_plain`
        makes it again in the worker.

        :return: its fields, in order
        :rtype: tuple[str, str, int, int, str, bytes, int]
        """
        return (self.root, self.slot_id, self.piece_bytes, self.first_bytes, self.address, self.authkey, self.grow_to)

    @classmethod
    def of_plain(cls, plain: tuple[str, str, int, int, str, bytes, int]) -> PiecedSlot:
        """:meth:`plain`'s slot again, in the worker.

        :param plain: its fields, in order
        :ptype plain: tuple[str, str, int, int, str, bytes, int]
        :return: the slot
        :rtype: PiecedSlot
        """
        root, slot_id, piece_bytes, first_bytes, address, authkey, grow_to = plain
        return cls(
            root=root,
            slot_id=slot_id,
            piece_bytes=piece_bytes,
            first_bytes=first_bytes,
            address=address,
            authkey=authkey,
            grow_to=grow_to,
        )

    def write(self, tables: Mapping[str, Any]) -> int:
        """write the result's tables (in the worker), as :meth:`SegmentSlot.write` does, a piece at a time.

        :param tables: name -> a ``pyarrow.Table``, a ``pyarrow.RecordBatchReader``, what opens either, or
            :class:`Parts`
        :ptype tables: Mapping[str, Any]
        :return: the bytes written
        :rtype: int
        :raises SharedArrowFullError: when a file is bigger than one piece, or the store has no room for the next
            piece; nothing is kept
        """
        with self.writing() as step:
            return step(tables)

    @contextlib.contextmanager
    def writing(self) -> Iterator[WriteStep]:
        """write the result's tables in steps (in the worker), as :meth:`SegmentSlot.writing` does, a piece at a time.
        A block that raises keeps nothing; one whose steps wrote no table leaves the slot unwritten.

        :return: a context manager yielding the step: ``write(tables)``, returning the bytes the step wrote
        :rtype: Iterator[Callable[[Mapping[str, Any]], int]]
        :raises SharedArrowFullError: when a file is bigger than one piece, or the store has no room for the next
            piece; nothing is kept
        :raises ValueError: when a step names a table an earlier step wrote
        """
        _require_arrow()
        pieces = _Pieces(self)
        try:
            step = WriteStep(pieces)
            yield step
            pieces.finish(written=step.wrote_any)
        except BaseException:
            pieces.abandon()
            raise


#: a result slot as plain data, what crosses to a ``process_workers`` job (it hands nothing else): one slot's root, id
#: and bytes, or a slot in pieces' fields (:meth:`PiecedSlot.plain`)
PlainSlot = tuple[str, str, int] | tuple[str, str, int, int, str, bytes, int]


def slot_of_plain(plain: PlainSlot) -> SegmentSlot | PiecedSlot:
    """a result slot again, in the worker, from its plain data: one slot's ``(root, id, bytes)``, or a slot in pieces'
    :meth:`PiecedSlot.plain`. One helper for every job a caller's own workers run, so a job takes either.

    WHY (reports' file cuts, 2026-12-14): the jobs took one slot reserved at their worst case; they now take a slot in
    pieces sized to what they write (:meth:`SharedArrowStore.areserve_pieces`), and a test may still hand one slot.

    :param plain: the slot's plain data
    :ptype plain: PlainSlot
    :return: the slot
    :rtype: SegmentSlot | PiecedSlot
    :raises ValueError: when it is neither shape
    """
    if len(plain) == 3:
        root, slot_id, max_bytes = plain
        return SegmentSlot(root=root, slot_id=slot_id, max_bytes=max_bytes)
    if len(plain) == 7:
        return PiecedSlot.of_plain(plain)
    raise ValueError(f"a plain result slot has 3 or 7 fields, not {len(plain)}")


class _Pieces(_Place):
    """a :class:`PiecedSlot`'s place in the worker: the piece being written, staged under its lock, and the move to
    the next one when a file would pass it.

    :param slot: the slot
    :ptype slot: PiecedSlot
    """

    def __init__(self, slot: PiecedSlot) -> None:
        self._slot = slot
        self._segments = Path(slot.root) / _SEGMENTS_DIR
        self._index = 0
        self._bytes = slot.first_bytes
        #: the bytes the result's earlier pieces' files hold: with :attr:`written`, what it wrote before a refusal
        self._before = 0
        #: files begun in this piece (the one being written among them)
        self._begun = 0
        staging, descriptor = _locked_staging(self._segments, _piece_name(slot.slot_id, 0))
        self._descriptor: int | None = descriptor
        super().__init__(staging, lambda: self._bytes)
        self.full = self._next

    def file(self, file_name: str) -> Path:
        """the path a new file takes, in the piece being written.

        :param file_name: its name
        :ptype file_name: str
        :return: the path
        :rtype: Path
        """
        self._begun += 1
        return super().file(file_name)

    def _next(self, path: Path, needs: int, what: str) -> Path:
        """the file at ``path`` would pass the piece: the piece ends without it, the next one is asked for, and the
        file moves there, open.

        :param path: the file
        :ptype path: Path
        :param needs: the bytes it would then hold
        :ptype needs: int
        :param what: what it holds
        :ptype what: str
        :return: its path in the next piece
        :rtype: Path
        :raises ResultFileTooBigError: when it is the piece's only file and bigger than a piece may grow to
        :raises SharedArrowFullError: when it is the piece's only file and bigger than the room the store had for this
            one, or the store has no room for another piece
        """
        if self._begun <= 1:
            most = max(self._slot.piece_bytes, self._slot.grow_to)
            if needs <= most and self._slot.grow_to > self._slot.piece_bytes:
                return self._grown(path, needs, what)
            # past the bound itself, whatever room the piece was given: the refusal names the bound, never the room
            # (a file past ``grow_to`` in a piece reserved small once read as a store short of room)
            if self._bytes >= most or needs > most:
                raise ResultFileTooBigError(what, needs, most)
            raise SharedArrowFullError(
                f"{what} needs {needs} bytes, more than the {self._bytes} bytes the store had room for"
            )
        answer = _ask_store(
            self._slot.address,
            self._slot.authkey,
            {"slot": self._slot.slot_id, "piece": self._index, "staging": self._directory.name, "carried": path.name},
        )
        if "piece" not in answer:
            # the bytes really needed, beside the store's answer: the file's own, and what the result wrote before it
            raise SharedArrowFullError(
                f"{what} needs {needs} bytes past the {self._before + self.written} the result wrote before it: "
                f"{answer.get('refused', 'the slot is gone')}"
            )
        index = self._index + 1
        staging, descriptor = _locked_staging(self._segments, _piece_name(self._slot.slot_id, index))
        moved = staging / path.name
        try:
            os.rename(path, moved)
            os.rename(self._directory, self._segments / _piece_name(self._slot.slot_id, self._index))
        except BaseException:
            os.close(descriptor)
            remove_tree(staging, log=log, what="a failed result piece's staging directory")
            raise
        self._unlock()
        self._directory, self._descriptor = staging, descriptor
        self._index, self._bytes, self._begun = index, int(answer["piece"]), 1
        self._before += self.written
        self.written = 0
        return moved

    def _grown(self, path: Path, needs: int, what: str) -> Path:
        """the piece's only file would pass it: the store is asked to grow the piece, in place, to what the file
        needs (and :data:`_PIECE_GROWTH_DIVISOR`'s share more, up to ``grow_to``); the file stays where it is.

        :param path: the file
        :ptype path: Path
        :param needs: the bytes it would then hold
        :ptype needs: int
        :param what: what it holds
        :ptype what: str
        :return: its path, the same
        :rtype: Path
        :raises SharedArrowFullError: when the store has no room for the growth
        """
        answer = _ask_store(
            self._slot.address,
            self._slot.authkey,
            {"slot": self._slot.slot_id, "piece": self._index, "grow": needs},
        )
        if "piece" not in answer:
            # the piece's only file: what the result wrote before it is its earlier pieces' files
            raise SharedArrowFullError(
                f"{what} needs {needs} bytes past the {self._before} the result wrote before it: "
                f"{answer.get('refused', 'the slot is gone')}"
            )
        self._bytes = int(answer["piece"])
        return path

    def finish(self, *, written: bool) -> None:
        """the block ended: the piece being written takes its name (or, nothing written at all, goes).

        :param written: whether any step wrote a table
        :ptype written: bool
        :return: nothing
        :rtype: None
        """
        if written:
            os.rename(self._directory, self._segments / _piece_name(self._slot.slot_id, self._index))
        else:
            remove_tree(self._directory, log=log, what="an empty result's staging directory")
        self._unlock()

    def abandon(self) -> None:
        """the block raised: the piece being written goes; the store's discard takes the pieces before it.

        :return: nothing
        :rtype: None
        """
        try:
            remove_tree(self._directory, log=log, what="a failed result piece's staging directory")
        finally:
            self._unlock()

    def _unlock(self) -> None:
        """let go of the piece's lock, once.

        :return: nothing
        :rtype: None
        """
        descriptor, self._descriptor = self._descriptor, None
        if descriptor is not None:
            os.close(descriptor)


#: the share of a piece a part of :func:`in_pieces` leaves to its file's framing, which ``Table.nbytes`` does not
#: count: the IPC schema message, each batch's message, each buffer's padding to 8 bytes and the footer. A few KiB for
#: the few-column keys and rows these results hold; an eighth of a 16 MiB piece is 2 MiB, far past it
_PART_FRAMING_DIVISOR: Final = 8


def in_pieces(rows: Any, slot: SegmentSlot | PiecedSlot) -> Any:
    """a result table as a job writes it into ``slot`` (in the worker): whole when it fits one of the slot's pieces,
    else as :class:`Parts` of its rows in order, each within a piece, so the table takes more pieces and never a bigger
    one. Readers see one table either way (:class:`MappedTables`: its parts' rows end to end, in part-name order, no
    row copied), the same rows in the same order; a lender lends it by its name (:meth:`MappedSegment.lend`).

    **Why** (reports' dev replay 17, 2026-12-12). A set pass's moved keys are a table a cut (``moved_keys_job``), each
    one file, and a file may not pass its piece. Files moves of 300 to 1,700 s made one pass cover about 26 minutes of
    the night, and one state's keys were one file of 17,314,809 bytes against a 16,777,216-byte piece: every cut of
    11 report sets failed at every move from then on (1,100 errors in nine minutes), each later range longer. In parts,
    a range of any length is more pieces: the result's bytes are the range's distinct keys, as before, and no one file
    grows with the range.

    A slot that is one segment (:class:`SegmentSlot`) is bound as a whole: the table is given back as it is. Rows are
    never cut below one a part (a single row past a piece is refused by the slot, as ever).

    :param rows: the table
    :ptype rows: pyarrow.Table
    :param slot: the job's result slot (``JobContext.result``)
    :ptype slot: SegmentSlot | PiecedSlot
    :return: the table, or its parts
    :rtype: pyarrow.Table | Parts
    """
    _require_arrow()
    fitted = rows
    if isinstance(slot, PiecedSlot):
        cut = _within(rows, slot.piece_bytes - slot.piece_bytes // _PART_FRAMING_DIVISOR)
        if len(cut) > 1:
            # zero-padded to one width, so file-name order is row order
            width = len(str(len(cut) - 1))
            fitted = Parts(rows.schema, {f"{at:0{width}d}": part for at, part in enumerate(cut)})
    return fitted


def _within(rows: Any, budget: int) -> list[Any]:
    """``rows`` as slices in order, each's ``nbytes`` (which counts a slice's own range of its buffers) at most
    ``budget`` or one row: an even cut by the bytes, a slice still past it (its rows wider than the rest) cut again.
    Slices only, no row copied."""
    count = -(-rows.nbytes // budget)
    held = [rows]
    if count > 1 and rows.num_rows > 1:
        size = -(-rows.num_rows // count)
        held = [part for start in range(0, rows.num_rows, size) for part in _within(rows.slice(start, size), budget)]
    return held


@dataclass(frozen=True)
class HandedTables:
    """one job's input tables, written by the serving process into a hand-off of their own
    (:meth:`SharedArrowStore.hand`): what crosses to the worker in place of the tables -- a few names and numbers,
    however many rows they hold.

    :ivar root: the store's directory
    :ivar handoff_id: the hand-off
    :ivar tables: its tables' names
    :ivar nbytes: the bytes its files hold
    """

    root: str
    handoff_id: str
    tables: tuple[str, ...]
    nbytes: int

    def mapped(self) -> MappedTables:
        """map the tables read-only (in the worker), holding the hand-off's shared lock until closed: its files are
        not removed while it is open, even once the serving process has released it. Close it before the job
        returns; a context manager closes it on exit.

        :return: the mapped tables
        :rtype: MappedTables
        :raises LookupError: when the hand-off is gone (released before the worker mapped it)
        """
        _require_arrow()
        path = Path(self.root) / _HANDOFFS_DIR / _valid_name(self.handoff_id, "hand-off")
        try:
            return MappedTables(self.handoff_id, path, lock=True)
        except FileNotFoundError as exc:
            # its lock taken as a sweep renamed it away: gone all the same
            raise LookupError(f"shared Arrow hand-off {self.handoff_id!r} is gone") from exc


@dataclass(frozen=True)
class SegmentTables:
    """some tables of a claimed worker result (:meth:`MappedSegment.lend`), for another job's worker to map where they
    are: what crosses in place of the rows, as :class:`HandedTables` does for a hand-off.

    **Why.** A serving process that claimed a worker's result and hands some of its tables to the next job would
    otherwise copy them into a hand-off (:meth:`SharedArrowStore.hand`), on a thread: every row written twice, once
    by the worker and again by the serving process, for rows already in shared memory (the reports pod's browser
    files, every written row, audit 2026-12-02). Lent, the next worker maps the result's own files: nothing copied,
    nothing written by the serving process.

    **Who holds what.** The serving process's :class:`MappedSegment` stays its caller's: it lends, it never gives
    up the result, and it closes it as ever. The worker holds the result's shared lock while it maps the tables
    (:meth:`mapped`), so a close of the result meanwhile (its caller cancelled) leaves the files until the worker lets
    go, and the first sweep after removes them. A result closed before the worker maps it is gone to the worker
    (:class:`SegmentGoneError`, a ``LookupError``), as a hand-off released too soon is.

    :ivar root: the store's directory
    :ivar slot_id: the result's slot
    :ivar tables: the tables lent, by their names in the result
    """

    root: str
    slot_id: str
    tables: tuple[str, ...]

    def mapped(self) -> MappedTables:
        """map the lent tables read-only (in the worker), no others of the result, holding the result's shared lock
        until closed. Close it before the job returns; a context manager closes it on exit.

        :return: the mapped tables
        :rtype: MappedTables
        :raises SegmentGoneError: when the result is gone (closed and swept before the worker mapped it)
        :raises KeyError: when a lent table is not in it
        """
        _require_arrow()
        path = Path(self.root) / _SEGMENTS_DIR / _valid_name(self.slot_id, "slot")
        try:
            mapped = MappedTables(self.slot_id, path, lock=True, only=frozenset(self.tables))
        except (FileNotFoundError, LookupError) as exc:
            # its directory removed (LookupError: no lock to take), or its lock taken as a sweep renamed it away:
            # gone all the same, and said as the lender's, typed
            raise SegmentGoneError(
                f"shared Arrow result {self.slot_id!r} is gone: its lender closed it before this job mapped it"
            ) from exc
        missing = sorted(set(self.tables) - set(mapped.tables))
        if missing:
            mapped.close()
            raise KeyError(f"shared Arrow result {self.slot_id!r} holds no table {missing}")
        return mapped


def _handoff_bound(tables: Mapping[str, Any]) -> int:
    """the most a hand-off of ``tables`` may take: their bytes, and the file's own per table, batch and column.

    :param tables: name -> a ``pyarrow.Table``
    :ptype tables: Mapping[str, Any]
    :return: bytes
    :rtype: int
    :raises ValueError: for a table that is not a ``pyarrow.Table`` (its bytes are not known before it is written)
    """
    total = 0
    for name, table in tables.items():
        if not isinstance(table, pa.Table):
            raise ValueError(f"hand-off table {name!r} is not a pyarrow Table: name its max_bytes")
        batches = max((column.num_chunks for column in table.columns), default=1) or 1
        total += (
            table.nbytes
            + _HANDOFF_FILE_BYTES
            + batches * (_HANDOFF_BATCH_BYTES + _HANDOFF_COLUMN_BYTES * max(1, table.num_columns))
        )
    return total


@dataclass(frozen=True)
class SharedVersion:
    """one version the store holds.

    :ivar name: the version's name
    :ivar path: its directory
    :ivar tables: its tables' names
    :ivar nbytes: the bytes its files hold, counting the files it shares with other versions (:class:`Parts`)
    """

    name: str
    path: Path
    tables: tuple[str, ...]
    nbytes: int


def _described(path: Path) -> SharedVersion:
    """a version's directory as a :class:`SharedVersion`.

    :param path: the directory
    :ptype path: Path
    :return: the version
    :rtype: SharedVersion
    """
    files = [entry for entry in path.iterdir() if _table_of(entry.name) is not None]
    return SharedVersion(
        name=path.name,
        path=path,
        tables=tuple(sorted({name for entry in files if (name := _table_of(entry.name)) is not None})),
        nbytes=sum(entry.stat().st_size for entry in files),
    )


class SharedLease:
    """a version held for a reader: not retired until released. A context manager releases it on exit;
    :meth:`release` again is harmless.

    :ivar version: the version held
    """

    def __init__(self, version: SharedVersion, descriptor: int, on_release: Callable[[], object]) -> None:
        self.version = version
        self._descriptor: int | None = descriptor
        self._on_release = on_release
        self._lock = threading.Lock()

    def release(self) -> None:
        """let the version go; the store retires it now when it is not current and nobody else holds it.

        :return: nothing
        :rtype: None
        """
        with self._lock:
            descriptor, self._descriptor = self._descriptor, None
        if descriptor is not None:
            os.close(descriptor)
            self._on_release()

    async def arelease(self) -> None:
        """:meth:`release` from the event loop: run on a thread, so the loop runs while the store sweeps its directory
        (a version no longer current and held by nobody is retired: its files removed). Harmless twice.

        WHY here (2026-12-09): a consumer lets go of its pins inside its own passes (reports' scope versions, default
        views and compute workers), and its rule keeps the hand-off of a release to a thread out of its product code;
        the let-go is the store's, run off the loop as :meth:`MappedSegment.aclose` runs a result's.

        A release that fails is raised here. A caller cancelled while it runs leaves it to finish on its thread, and a
        failure then is logged and counted (nobody is left to raise it to), as a cancelled result's let-go is.

        :return: nothing
        :rtype: None
        """
        await _off_loop_awaited(self.release, what="a cancelled shared Arrow version lease's release failed")

    def __enter__(self) -> SharedVersion:
        return self.version

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        self.release()


class FollowingPin:
    """a version held for a promise about its data (an answer at an index value reads data consistent with it),
    moved onto each newer version the store publishes as holding exactly the same data, and only those
    (:meth:`SharedArrowStore.follow`).

    **What "the same data" is.** A version whose own directory holds :data:`_SAME_DATA_FILE` naming its base: written
    only by a publish with ``same_data`` (a copy's tier merges and packings, ``SharedCopyBackend.merge``, which rewrite
    parts and change no row a read answers), read by key from that one version's directory, never inherited and never
    a manifest read. Not the copy's mark: a version landing a whole change a state at a time, a let-go's and a whole
    settle's each change rows and keep their base's mark. A pin steps from its version to the version just published
    when that one names it as its base; a publish that is not a same-data one (a change, a let-go, a landing, a
    settle) leaves the pin where it is, exactly as a plain lease, and a pin left so never moves again. A chain of
    merges (one a second after a change on a busy night) is followed a step a publish: the work is one keyed read of
    the record and, for each pin on the base (two at most in a pod), one lease taken and one let go.

    **The move.** The newer version is leased first, then the older let go: never a moment with no pin. A reader that
    took its version from the pin (:meth:`lease`) holds its own lease, so a move never takes a version from under a
    read in flight; it keeps what it took until it lets it go.

    **Why** (owner ruling 2026-12-14, "the tools' pin moves forward onto newer versions of the same data"): on cobalt
    dev both reports pods refused every change from 10:46:10Z, "no room to grow a piece to 50,045,252 bytes in
    8,589,934,592 bytes" (the store's bound). 1.9 GiB of it was one superseded version kept on each pod by the cache
    tools' index pin, taken at an index move on the first tier merge after a change; the merges published after it
    (about one a second) rewrote whole parts, and the pin kept every part they replaced. Following same-data versions,
    the pin holds no superseded file once the merges are published, and the promise it keeps is unchanged.

    :ivar steps: the moves made, each onto a newer version of the same data
    """

    def __init__(self, store: SharedArrowStore, lease: SharedLease, unfollow: Callable[[FollowingPin], None]) -> None:
        self._store = store
        #: the store's, called as the pin is let go: it is no longer moved
        self._unfollow = unfollow
        #: the lease held now; None once let go. Replaced with ``_name`` under ``_lock``
        self._lease: SharedLease | None = lease
        #: the version held, read without the lock by the store's publish (which alone moves it, one at a time)
        self._name: str = lease.version.name
        self._lock = threading.Lock()
        self.steps = 0

    @property
    def version(self) -> str:
        """the version held now.

        :return: its name
        :rtype: str
        """
        return self._name

    def lease(self) -> SharedLease:
        """a reader's own lease of the version held now: kept by the reader until it lets it go, however far the pin
        moves meanwhile. Blocking (the store's lock): off the event loop, or :meth:`alease`.

        :return: the lease
        :rtype: SharedLease
        :raises LookupError: when the pin was let go
        """
        with self._lock:
            if self._lease is None:
                raise LookupError("the following pin was let go")
            # taken while the pin's own lease holds the version, so it cannot be retired in between
            return self._store.lease(self._name)

    async def alease(self) -> SharedLease:
        """:meth:`lease` from the event loop, on a thread; a caller cancelled meanwhile has the lease, once taken,
        released there.

        :return: the lease
        :rtype: SharedLease
        :raises LookupError: when the pin was let go
        """
        return await _off_loop_awaited(
            self.lease, what="a cancelled following pin's lease failed", let_go=SharedLease.release
        )

    def step_onto(self, newer: SharedLease) -> SharedLease:
        """hold ``newer`` in place of the version held: what to let go is returned (the older lease, or ``newer``
        itself when the pin was let go meanwhile), the caller releasing it after. The store's to call, as it publishes
        a version holding the pinned one's data (:meth:`SharedArrowStore.publish`).

        :param newer: a lease of the version just published
        :ptype newer: SharedLease
        :return: the lease to let go
        :rtype: SharedLease
        """
        with self._lock:
            older = self._lease
            if older is None:
                return newer
            self._lease, self._name = newer, newer.version.name
            self.steps += 1
            return older

    def release(self) -> None:
        """let the pin go: no longer followed, its version retired once nothing else holds it. Harmless twice.
        Blocking: off the event loop, or :meth:`arelease`.

        :return: nothing
        :rtype: None
        """
        with self._lock:
            held, self._lease = self._lease, None
        self._unfollow(self)
        if held is not None:
            held.release()

    async def arelease(self) -> None:
        """:meth:`release` from the event loop, on a thread.

        :return: nothing
        :rtype: None
        """
        await _off_loop_awaited(self.release, what="a cancelled following pin's release failed")


def _same_data_of(directory: Path) -> str | None:
    """the base a version's directory says it holds the data of (:data:`_SAME_DATA_FILE`); None when it says none
    (any publish but a same-data one, or a version written before the file existed). One small read by key.

    :param directory: the version's directory
    :ptype directory: Path
    :return: the base's name, or None
    :rtype: str | None
    """
    try:
        return (directory / _SAME_DATA_FILE).read_text().strip() or None
    except FileNotFoundError:
        # NOSILENT: a version that holds no same-data record is never followed
        return None


class MappedSegment(MappedTables):
    """a worker's result, claimed by the serving process and mapped here: its files are the store's until
    :meth:`close` and until the last buffer taken from them is freed (``pin``): a table kept past the close (a slice
    of it, a cast sharing its buffers) keeps the files, and the store counts them, so ``max_bytes`` bounds what the
    store's files hold in memory however long a caller keeps a result. The first sweep after both removes them.

    :ivar nbytes: the bytes its files hold
    :ivar reserved_bytes: the most bytes its slot held of the store's room while it was written: a slot's
        ``max_bytes``, or a slot in pieces' pieces together at their peak (each reserved as the one before filled, or
        grown for its file). Beside :attr:`nbytes`, what a caller logs to show its reservation is sized to what it
        wrote, never its worst case
    :ivar files: table name -> its Arrow IPC file, for a publish that links it as a part (:class:`Parts`) while
        the segment is open: the version then holds the file after :meth:`close`
    """

    def __init__(self, slot_id: str, path: Path, on_close: Callable[[str], object], *, reserved_bytes: int = 0) -> None:
        super().__init__(slot_id, path, lock=False, pin=True)
        self._on_close: Callable[[str], object] | None = on_close
        self.nbytes = directory_bytes(path)
        self.reserved_bytes = reserved_bytes
        self.files: Mapping[str, Path] = MappingProxyType(
            {entry.name[: -len(_TABLE_SUFFIX)]: entry for entry in path.iterdir() if entry.name.endswith(_TABLE_SUFFIX)}
        )

    def lend(self, tables: Collection[str]) -> SegmentTables:
        """some of the result's tables, for another job's worker to map where they are (:class:`SegmentTables`: why,
        and who holds what). The result stays this one's, open until :meth:`close`; keep it open until the job has
        its answer.

        :param tables: the tables, by their names in the result
        :ptype tables: Collection[str]
        :return: what crosses to the worker
        :rtype: SegmentTables
        :raises ValueError: when the result is closed
        :raises KeyError: when a table is not in it
        """
        if self._on_close is None:
            raise ValueError(f"shared Arrow result {self.name!r} is closed: nothing of it can be lent")
        missing = sorted(set(tables) - set(self.tables))
        if missing:
            raise KeyError(f"shared Arrow result {self.name!r} holds no table {missing}")
        return SegmentTables(str(self._path.parent.parent), self.name, tuple(sorted(set(tables))))

    def close(self, *, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """let the result go: its files are removed at once when no table taken from it is held, else by the first
        sweep after the last is freed. Harmless twice.

        :param loop: the serving loop the tables' let-go hands its turns to; None for none
        :ptype loop: asyncio.AbstractEventLoop | None
        :return: nothing
        :rtype: None
        """
        super().close(loop=loop)
        on_close, self._on_close = self._on_close, None
        if on_close is not None:
            on_close(self.name)

    async def aclose(self) -> None:
        """:meth:`close` from the event loop: run on a thread, handed the running loop so the tables' let-go gives it
        its turns (:func:`_free_in_turns`), so the loop runs while the files are unmapped and removed. Harmless twice.

        WHY here (2026-12-09): a consumer lets go of results inside its own passes, and its rule keeps the hand-off of
        a close to a thread out of its product code; the let-go is the store's, run as the store's own closes are.

        A close that fails is raised here. A caller cancelled while it runs leaves it to finish on its thread, and a
        failure then is logged and counted (nobody is left to raise it to), as an abandoned result's discard is.

        :return: nothing
        :rtype: None
        """
        await _off_loop_awaited(
            functools.partial(self.close, loop=asyncio.get_running_loop()),
            what="a cancelled shared Arrow result's let-go failed",
        )


def query_batches(
    cursor: Any, sql: str, params: Sequence[Any] = (), *, batch_rows: int = DEFAULT_BATCH_ROWS
) -> Callable[[], Any]:
    """what opens a query's answer over a DuckDB ``cursor`` as a reader of record batches, only when a write reaches
    it (a cursor holds one answer at a time): a table to give :meth:`SharedArrowStore.publish`.

    :param cursor: the DuckDB cursor
    :ptype cursor: duckdb.DuckDBPyConnection
    :param sql: the query
    :ptype sql: str
    :param params: its parameters
    :ptype params: Sequence[Any]
    :param batch_rows: rows per batch
    :ptype batch_rows: int
    :return: the opener
    :rtype: Callable[[], pa.RecordBatchReader]
    """

    def opened() -> Any:
        answer = cursor.execute(sql, list(params))
        # to_arrow_reader from DuckDB 1.4; fetch_record_batch before it (deprecated since). Batches of batch_rows
        # (64k by default), streamed, not made one table (cache.duckdb.fetch_arrow_sized): a publish writes them
        # into the version's files and drops each at once, so no batch's buffers outlive the write, and fewer, larger
        # batches make fewer IPC record batches in the files
        reader = getattr(answer, "to_arrow_reader", None) or answer.fetch_record_batch
        return reader(batch_rows)

    return opened


@dataclass
class _OpenPieces:
    """an open slot in pieces, as its store keeps it.

    :ivar piece_bytes: the bytes each piece is reserved at
    :ivar minimum: the least room a piece is reserved at
    :ivar names: its pieces so far, in order; replaced whole (under the store's lock) as a piece is added
    :ivar grow_to: the most one piece may grow to for a file of its own; ``piece_bytes`` or less for none
    :ivar most_bytes: the most bytes its pieces were counted at together, at any one time (:meth:`note`): what the
        result held of the store's room at its peak, said on the claimed result (``MappedSegment.reserved_bytes``)
    """

    piece_bytes: int
    minimum: int
    names: tuple[str, ...]
    grow_to: int = 0
    most_bytes: int = 0

    def note(self, slots: Mapping[str, int]) -> None:
        """count the pieces' bytes now (``slots``, the store's open slots and pieces) toward :attr:`most_bytes`.
        Called under the store's lock, after each change to a piece's count.

        :param slots: the store's open slots and pieces, by name, at their counted bytes
        :ptype slots: Mapping[str, int]
        :return: nothing
        :rtype: None
        """
        self.most_bytes = max(self.most_bytes, sum(slots.get(name, 0) for name in self.names))


def _serve_pieces(answer: weakref.WeakMethod[Callable[[Mapping[str, Any]], dict[str, Any]]], listener: Any) -> None:
    """answer workers asking for their slot's next piece (:meth:`SharedArrowStore._next_piece`), one at a time, until
    the store is gone; on a thread of its own. Each answer is a few dictionary entries under the store's lock.

    :param answer: the store's answer to a request, weakly: the server never keeps the store alive
    :ptype answer: weakref.WeakMethod[Callable[[Mapping[str, Any]], dict[str, Any]]]
    :param listener: the listening socket
    :ptype listener: multiprocessing.connection.Listener
    :return: nothing
    :rtype: None
    """
    try:
        while True:
            try:
                connection = listener.accept()
            except (EOFError, multiprocessing.AuthenticationError) as exc:
                # one caller that failed the handshake: the next is served
                contain(exc, log=log, what="a shared Arrow piece request could not be accepted", level="warning")
                continue
            except OSError as exc:
                # the socket itself failed: the server stops, and the store's next slot in pieces starts another
                if answer() is not None:
                    contain(exc, log=log, what="the shared Arrow piece server stopped")
                return
            with connection:
                answering = answer()
                if answering is None:
                    return
                try:
                    said = answering(connection.recv())
                except Exception as exc:  # noqa: BLE001 -- answered, so the worker fails the result instead of waiting
                    contain(exc, log=log, what="a shared Arrow piece request failed", level="warning")
                    said = {"refused": f"{type(exc).__name__}: {exc}"}
                del answering
                # NOSILENT: a worker gone before its answer has nothing to hear
                with contextlib.suppress(OSError):
                    connection.send(said)
    finally:
        listener.close()


def _wake_server(address: str, authkey: bytes) -> None:
    """connect to a piece server and hang up, so its accept returns and it finds its store gone: a connect and the
    server's handshake, blocking IO, run on the process's stopper thread (:class:`_Stopper`).

    :param address: the server's socket
    :ptype address: str
    :param authkey: its key
    :ptype authkey: bytes
    :return: nothing
    :rtype: None
    """
    # NOSILENT: a server already stopped is what this asks for
    with contextlib.suppress(OSError, EOFError, multiprocessing.AuthenticationError):
        multiprocessing.connection.Client(address, family="AF_UNIX", authkey=authkey).close()


def _wake_servers(wakes: queue.SimpleQueue[tuple[str, bytes]]) -> None:
    """the stopper thread: wake each gone store's piece server as its finalizer asks, one after another, for ever (a
    daemon, it goes with the process).

    :param wakes: each server to wake, its socket and key
    :ptype wakes: queue.SimpleQueue[tuple[str, bytes]]
    :return: nothing
    :rtype: None
    """
    while True:
        address, authkey = wakes.get()
        _wake_server(address, authkey)


class _Stopper:
    """one process's stopper: a daemon thread that wakes gone stores' piece servers, and the queue their finalizers
    hand it each server on.

    **Why a thread of its own, started ahead.** A store's finalizer runs on whichever thread frees the store, a
    serving event loop's among them, so it may do nothing that blocks: no wake there (a connect and the server's
    handshake held a loop 0.268 s, 2026-11-29), and no thread started there either, since ``Thread.start`` waits for
    the new thread to run (0.15-0.72 s of a loop turn under load, reports' change-cost test, 2026-11-29). So the
    stopper is started with a piece server (:func:`_stopper_wakes`), a moment that starts a thread already, and the
    finalizer only puts on its queue: ``SimpleQueue.put`` never blocks and is safe from a finalizer or a collection.

    :ivar pid: the process the thread runs in
    :ivar wakes: the servers to wake
    """

    __slots__ = ("pid", "wakes")

    def __init__(self) -> None:
        self.pid = os.getpid()
        self.wakes: queue.SimpleQueue[tuple[str, bytes]] = queue.SimpleQueue()
        threading.Thread(target=_wake_servers, args=(self.wakes,), name="shared-arrow-pieces-stop", daemon=True).start()


#: this process's stopper, built once a process: a forked child inherits its parent's, whose thread it does not have,
#: so one started in another pid is no longer current and the child's first piece server starts its own
_stopper: BuildOnce[None, _Stopper] = BuildOnce(is_current=lambda stopper: stopper.pid == os.getpid())


def _stopper_wakes() -> queue.SimpleQueue[tuple[str, bytes]]:
    """this process's stopper's queue, starting the stopper when the process has none (its first piece server, or
    the first after a fork).

    Checked by pid on use rather than reset by an ``os.register_at_fork`` hook: a fork (the pools' forkserver and
    fork both) is seen by the next piece server however the child was made, and nothing runs in the child at fork
    time.

    :return: the queue a finalizer puts a server's socket and key on
    :rtype: queue.SimpleQueue[tuple[str, bytes]]
    """
    return _stopper.get(None, _Stopper).wakes


def _stop_serving(
    wakes: queue.SimpleQueue[tuple[str, bytes]], address: str, authkey: bytes, listener: Any, server: threading.Thread
) -> None:
    """wake a gone store's piece server so it stops (it finds the store gone).

    A finalizer, run on whichever thread freed the store, so it does nothing there that can block: it hands the wake
    (a connect and the server's handshake, :func:`_wake_server`) to the process's stopper thread (:class:`_Stopper`)
    with a put that never blocks. On the server's own thread (its answer held the store last, or a collection there
    freed it) the listener is closed instead, and the server's next accept stops it. At interpreter shutdown a put
    whose reader is gone is harmless, and the daemon server goes with the process.

    :param wakes: the stopper's queue, from the process that started the server
    :ptype wakes: queue.SimpleQueue[tuple[str, bytes]]
    :param address: the server's socket
    :ptype address: str
    :param authkey: its key
    :ptype authkey: bytes
    :param listener: the server's listening socket
    :ptype listener: multiprocessing.connection.Listener
    :param server: the server's thread
    :ptype server: threading.Thread
    :return: nothing
    :rtype: None
    """
    if threading.current_thread() is server:
        listener.close()
        return
    wakes.put((address, authkey))


class _PieceServer:
    """the serving process's answer to workers writing results in pieces: a Unix socket (multiprocessing's, keyed)
    a thread of the store's listens on. A worker cannot be handed a pipe through a process pool's call queue, and the
    store's room book is in this process, so the worker connects here for each next piece.

    :param store: the store
    :ptype store: SharedArrowStore
    :param answer: the store's answer to a request (its own bound method, held weakly)
    :ptype answer: Callable[[Mapping[str, Any]], dict[str, Any]]
    :ivar address: the socket's path
    :ivar authkey: the key a worker connects with
    """

    def __init__(self, store: SharedArrowStore, answer: Callable[[Mapping[str, Any]], dict[str, Any]]) -> None:
        # the stopper starts here, with the server's own thread, never in the finalizer (:class:`_Stopper`)
        wakes = _stopper_wakes()
        self.authkey = os.urandom(32)
        listener = multiprocessing.connection.Listener(family="AF_UNIX", backlog=_PIECE_BACKLOG, authkey=self.authkey)
        self.address: str = listener.address
        self._thread = threading.Thread(
            target=_serve_pieces, args=(weakref.WeakMethod(answer), listener), name="shared-arrow-pieces", daemon=True
        )
        self._thread.start()
        stopping = weakref.finalize(store, _stop_serving, wakes, self.address, self.authkey, listener, self._thread)
        # at exit the daemon thread goes with the process; waking it there would only wait on it
        stopping.atexit = False

    @property
    def serving(self) -> bool:
        """whether the server still answers.

        :return: True while its thread runs
        :rtype: bool
        """
        return self._thread.is_alive()


#: the store's tier in the cache metric family (``threetears.core.eviction``), one ``name`` per store: its budget,
#: what it holds by policy (kept and evictable), its evictions and refusals, and its workers' hits and misses. The
#: autosize gauges (``threetears.core.shm_autosize``) are the same family and tier: together they say whether a pod's
#: shared memory is short of room (refusals, or evictions of what is still in use) and by how much.
_TIER: Final = Tier.SHARED.value

#: work a consumer ran in its serving process because its shared Arrow workers could not take it, by what it was
_SERVING_FALLBACKS = counter(
    "threetears_cache_serving_fallbacks",
    description="work a consumer ran in its serving process because its shared-memory workers could not take it",
    label_names=("tier", "name"),
)


def serving_fallback_counted(what: str, rows: int = 0) -> None:
    """count work run in the serving process because its shared Arrow workers could not take it (no room, a dead
    worker, the version gone): the consumer's side of the shared-memory metrics, beside the store's own refusals.

    It is a slow path like any other, so it is also :func:`~threetears.observe.slow_path` at site
    ``shared_arrow.serving.<what>``: one mechanism counts and logs every fallback, this family keeps its own metric.

    :param what: the work, a short fixed name (``"report_compute"``); never a value per request
    :ptype what: str
    :param rows: the rows the work carried, when the caller knows them
    :ptype rows: int
    :return: nothing
    :rtype: None
    """
    _SERVING_FALLBACKS.labels(tier=_TIER, name=what).inc()
    slow_path(f"shared_arrow.serving.{what}", rows, "the shared arrow workers could not take it")


def _weakly(method: Callable[[int], object]) -> Callable[[int], object]:
    """a call of ``method`` through a weak reference to its object: what an object it owns calls back on, so the two
    make no reference cycle (which reference counting never frees; only a full collection does). Once the object is
    gone the call does nothing.

    :param method: a bound method
    :ptype method: Callable[[int], object]
    :return: the call
    :rtype: Callable[[int], object]
    """
    ref = weakref.WeakMethod(method)

    def call(value: int) -> object:
        bound = ref()
        return None if bound is None else bound(value)

    return call


class _RevokeFiles:
    """a store's open revoke files, version -> descriptor, in a holder of their own: the store's finalizer is handed
    the holder (never the store), and reads whichever snapshot it holds as the store is collected.

    :ivar held: the snapshot, replaced whole under the store's ``_state``
    """

    __slots__ = ("held",)

    def __init__(self) -> None:
        self.held: Mapping[str, int] = EMPTY


def _close_all(revoke_files: _RevokeFiles) -> None:
    """close a store's revoke locks as it is collected, so the threads waiting on them let their kept mappings go.

    :param revoke_files: version -> its open revoke file
    :ptype revoke_files: _RevokeFiles
    :return: nothing
    :rtype: None
    """
    descriptors, revoke_files.held = revoke_files.held, EMPTY
    for descriptor in descriptors.values():
        with contextlib.suppress(OSError):  # NOSILENT: closed already
            os.close(descriptor)


def _await_cached(descriptor: int, name: str, awaited: weakref.WeakMethod[Callable[[str, bool], None]]) -> None:
    """a revoked version's let-go awaited: block until no idle worker holds its cached lock (each has moved its
    mapping onto the current version, :class:`_KeptVersions`), then have the store sweep it away. The store's thread
    for the version (:meth:`SharedArrowStore._await_let_go`); it holds the store weakly, so a store let go meanwhile is
    collected.

    :param descriptor: the version's open cached lock file
    :ptype descriptor: int
    :param name: the version
    :ptype name: str
    :param awaited: the store's :meth:`SharedArrowStore._awaited`, held weakly
    :ptype awaited: weakref.WeakMethod[Callable[[str, bool], None]]
    :return: nothing
    :rtype: None
    """
    try:
        # blocks until the last idle worker keeping it lets go; a worker that dies lets go too
        fcntl.flock(descriptor, fcntl.LOCK_EX)
    except OSError as exc:
        contain(exc, log=log, what="a superseded shared Arrow version's let-go wait failed; the next sweep retires it")
    finally:
        os.close(descriptor)
    told = awaited()
    if told is not None:
        told(name, True)


class SharedArrowStore:
    """the serving process's shared-memory Arrow: the versions it publishes for workers to read, and the results
    workers hand back. One store per directory, in one process.

    Blocking: call :meth:`publish`, :meth:`claim`, :meth:`sweep` and :meth:`settle` from a worker thread, never the
    event loop.

    :param root: the directory, on a memory-backed filesystem
    :ptype root: Path | str
    :param max_bytes: the most the directory may hold, every version and result together
    :ptype max_bytes: int
    :param name: the store's name in its metrics (``store``); None for the directory's name
    :ptype name: str | None
    """

    def __init__(self, root: Path | str, *, max_bytes: int, name: str | None = None) -> None:
        _require_arrow()
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        self._root = Path(root)
        self._name = name or self._root.name
        self._kept_gauge = HELD_BYTES.labels(tier=_TIER, name=self._name, policy=Policy.KEEP.value)
        self._evictable_gauge = HELD_BYTES.labels(tier=_TIER, name=self._name, policy=Policy.EVICTABLE.value)
        self._kept_entries = HELD_ENTRIES.labels(tier=_TIER, name=self._name, policy=Policy.KEEP.value)
        self._evictable_entries = HELD_ENTRIES.labels(tier=_TIER, name=self._name, policy=Policy.EVICTABLE.value)
        BUDGET_BYTES.labels(tier=_TIER, name=self._name).set(max_bytes)
        self._versions = self._root / _VERSIONS_DIR
        self._parts = self._root / _PARTS_DIR
        self._segments = self._root / _SEGMENTS_DIR
        self._handoffs = self._root / _HANDOFFS_DIR
        self._versions.mkdir(parents=True, exist_ok=True)
        self._parts.mkdir(parents=True, exist_ok=True)
        self._segments.mkdir(parents=True, exist_ok=True)
        self._handoffs.mkdir(parents=True, exist_ok=True)
        self._max_bytes = max_bytes
        #: held while the current version, the slots or the claims are read or moved, and while the directory is
        #: swept: briefly, never while a table is written
        self._state = threading.Lock()
        #: one publish at a time, so the room each is given is exact
        self._publishing = threading.Lock()
        self._current: SharedVersion | None = None
        #: the version staging directory being written now, and the version being published, which a sweep leaves alone
        self._staging: str | None = None
        self._pending: str | None = None
        #: slots reserved and not yet claimed or discarded, with the bytes each may take; a slot in pieces
        #: (:meth:`reserve_pieces`) is here a piece at a time, each written piece at the bytes it holds
        self._slots: Mapping[str, int] = EMPTY
        #: each open slot in pieces: its bounds and its pieces, in order (each piece also in ``_slots``)
        self._pieces: Mapping[str, _OpenPieces] = EMPTY
        #: pieces claimed, every result's together
        self._pieces_used = 0
        #: pieces grown for a file of their own (:meth:`reserve_pieces`' ``grow_to``)
        self._pieces_grown = 0
        #: what serves a worker the next piece of its slot, started with the first slot in pieces
        self._piece_server: _PieceServer | None = None
        self._serving = threading.Lock()
        #: results claimed and not yet closed
        self._claimed: frozenset[str] = frozenset()
        #: each claimed result's bytes, counted once at its claim, until its files are gone (a publish's room)
        self._claimed_bytes: Mapping[str, int] = EMPTY
        #: hand-offs being written, with the bytes each may take; and hand-offs written and not yet released
        self._handing: Mapping[str, int] = EMPTY
        self._handed: frozenset[str] = frozenset()
        #: each written hand-off's bytes, counted once as its write ends, until its files are gone (a publish's room)
        self._handed_bytes: Mapping[str, int] = EMPTY
        self._handoffs_made = 0
        #: the bytes every hand-off made wrote, summed: what serving processes copied into shared memory to hand jobs
        #: their tables (a lent table costs none, :class:`SegmentTables`), read by :meth:`status`
        self._handoff_bytes_made = 0
        self._published = 0
        #: the pins that follow same-data versions (:class:`FollowingPin`), replaced whole under ``_state``: two at
        #: most in a reports pod, whatever its readers
        self._following: tuple[FollowingPin, ...] = ()
        #: the newest publishes, each with the first version of the same-data chain it is in (itself when its publish
        #: was not a same-data one), :data:`_CHAIN_KEPT` at most, replaced whole under ``_state``
        self._chain: tuple[tuple[str, str], ...] = ()
        self._pins_moved = 0
        #: the base the version being written holds the data of (``publish``'s ``same_data``), set under
        #: ``_publishing`` for the one write; None for any other
        self._same_data_of: str | None = None
        self._retired = 0
        self._refused = 0
        #: what the directories' files hold, kept by every write and removal so :meth:`status` never walks them
        self._held = HeldFiles(self._versions, self._handoffs)
        # weakly: the tally is the store's, so a bound method there made the two a reference cycle, which only a full
        # collection frees once the store is let go
        self._held.on_view = _weakly(self._held_changed)
        #: each version's revoke lock, held exclusive while it is current (:data:`_REVOKE_FILE`): closed once a sweep
        #: finds it superseded and held only cached, and as it is retired
        self._revokers = _RevokeFiles()
        weakref.finalize(self, _close_all, self._revokers)
        #: the versions held only cached (EVICTABLE: :data:`_Entry.VERSION_CACHED`) as of the last sweep, with the bytes
        #: each would free
        self._evictable: Mapping[str, int] = EMPTY
        self._evictions = 0
        self._evicted_bytes = 0
        #: the manifest of every version the directory holds under its name, by name: what a publish on it starts
        #: from, and what a sweep compares a retired version's with to find the part files no version names any more
        self._manifests: Mapping[str, _Manifest] = EMPTY
        #: each part directory's files (by its name under the parts directory) as an immutable Arrow batch of name,
        #: device and inode: what the tally drops as a file is removed; the mapping replaced whole, a directory's batch
        #: with it (references per directory, never an object per file)
        self._part_keys: Mapping[str, Any] = EMPTY
        #: part files a sweep could not remove (under the parts directory), retried by the next
        self._unremoved: tuple[str, ...] = ()
        #: the sweep a publish leaves, on a thread of its own: due once more, and the thread running it (one at most)
        self._settling = threading.Condition()
        self._settle_due = False
        self._settler: threading.Thread | None = None
        #: superseded versions revoked whose idle workers are letting them go, each awaited by a thread of its own
        #: (:meth:`_await_let_go`), and those threads still running (their sweep included): replaced whole, and
        #: counted, under ``_settling``, which :meth:`settle` and a write short of room wait on
        self._letting_go: frozenset[str] = frozenset()
        self._awaiting = 0
        #: the let-go threads ended so far (their sweeps included), under ``_settling``: what a write short of room
        #: read before its room check, so one that ended between the check and the look at what is in flight is seen
        #: (:meth:`_let_go_for_room`)
        self._let_gos_ended = 0
        with contextlib.suppress(FileNotFoundError):  # NOSILENT: nothing current is the start's state either way
            (self._versions / _CURRENT_FILE).unlink()
        self._load_manifests()
        self.sweep()
        self._sweep_parts_on_disk()
        self._adopt()
        held = self._held.bytes
        if held > max_bytes:
            # what a container before this one left mapped by its still-live workers (KEEP: nothing evicts a held
            # version) passes this store's budget: a budget set below what the pod already holds, never an eviction
            SIZING_FAILURES.labels(tier=_TIER, name=self._name).inc()
            log.error(
                "shared Arrow store starts holding more than its budget: what it must keep alone passes max_bytes",
                extra={"extra_data": {"held_bytes": held, "max_bytes": max_bytes, "store": self._name}},
            )

    @property
    def published(self) -> int:
        """versions published: a diagnostic, also in :meth:`status`, written only by this object.

        :return: the count
        :rtype: int
        """
        return self._published

    @property
    def retired(self) -> int:
        """versions retired: a diagnostic, also in :meth:`status`, written only by this object.

        :return: the count
        :rtype: int
        """
        return self._retired

    @property
    def refused(self) -> int:
        """publishes and slots refused for room: a diagnostic, also in :meth:`status`, written only by this object.

        :return: the count
        :rtype: int
        """
        return self._refused

    @property
    def name(self) -> str:
        """the store's name in its metrics (``store``).

        :return: the name
        :rtype: str
        """
        return self._name

    @property
    def root(self) -> Path:
        """the directory.

        :return: the path
        :rtype: Path
        """
        return self._root

    @property
    def max_bytes(self) -> int:
        """the most the directory may hold.

        :return: bytes
        :rtype: int
        """
        return self._max_bytes

    @property
    def current(self) -> SharedVersion | None:
        """the version published last, or None before the first.

        :return: the version
        :rtype: SharedVersion | None
        """
        return self._current

    def versions(self) -> tuple[str, ...]:
        """every version the directory holds now, current and retained, by name.

        :return: the names, sorted
        :rtype: tuple[str, ...]
        """
        return tuple(
            sorted(
                entry.name
                for entry in self._versions.iterdir()
                if entry.is_dir() and not entry.name.startswith(".") and (entry / _LOCK_FILE).is_file()
            )
        )

    def segments(self) -> tuple[str, ...]:
        """every result the directory holds now (written, claimed or not yet), by slot.

        :return: the slots, sorted
        :rtype: tuple[str, ...]
        """
        return tuple(sorted(entry.name for entry in self._segments.iterdir() if not entry.name.startswith(".")))

    def handoffs(self) -> tuple[str, ...]:
        """every hand-off the directory holds now (open, or released and still mapped by its worker), by name.

        :return: the names, sorted
        :rtype: tuple[str, ...]
        """
        return tuple(sorted(entry.name for entry in self._handoffs.iterdir() if not entry.name.startswith(".")))

    def largest_file_bytes(self, version: str, tables: Collection[str]) -> int:
        """the bytes of the largest file any of ``tables`` holds in ``version``, read from the manifest the store
        holds for it (no file read): what a job rewriting those tables' files may write as one file, before what it
        adds. 0 for a version the store holds no manifest of (one written before manifests, or gone) or tables it
        does not hold.

        :param version: the version
        :ptype version: str
        :param tables: its tables
        :ptype tables: Collection[str]
        :return: bytes
        :rtype: int
        """
        manifest = self._manifests.get(version)
        if manifest is None:
            return 0
        return max(
            (_line_fields(line)[2] for table in tables for line in manifest.lines.get(table, EMPTY).values()),
            default=0,
        )

    def part_names(self, version: str, tables: Collection[str]) -> dict[str, TablePartNames]:
        """each of ``tables``' parts in ``version`` by name, read from the manifest the store holds for it, as
        :meth:`largest_file_bytes` reads it: no file opened, mapped or listed, and no manifest read from disk.

        **Why** (owner's ruling 2026-12-13): a copy's consumer asks, once a move, which scopes of the version it pinned
        hold rows; a copy drops every part a change leaves no row (``collections.shared_copy``), so the part names
        answer it with no row read. The store already holds every held version's manifest by table
        (:attr:`_manifests`), so the work is the asked tables' files alone, never the version's (about 9,600 files at
        reports' night size, ``test_shared_arrow_part_names``).

        Never answers empty for what it cannot see: unlike :meth:`largest_file_bytes` (0 there), a version it holds no
        manifest of, or a table the version does not hold, is refused.

        :param version: the version (held by the caller: a lease, a pin)
        :ptype version: str
        :param tables: the tables asked
        :ptype tables: Collection[str]
        :return: table -> its part names, for each table asked
        :rtype: dict[str, TablePartNames]
        :raises PartNamesUnknownError: for a version the store holds no manifest of, or a table the version does not
            hold
        """
        # the mapping is replaced whole on a publish or a sweep, never changed in place: one read of it is one version
        manifest = self._manifests.get(version)
        if manifest is None:
            raise PartNamesUnknownError(version)
        missing = sorted(table for table in tables if table not in manifest.lines)
        if missing:
            raise PartNamesUnknownError(version, missing)
        found: dict[str, TablePartNames] = {}
        for table in tables:
            # a Python object a file of the asked table (a part a scope, or a tier), never one a row
            named = [_part_of_file(table, name) for name in manifest.lines[table]]
            found[table] = TablePartNames(whole=None in named, parts=frozenset(part for part in named if part))
        return found

    def held_bytes(self) -> int:
        """the bytes the directory's files hold now, staged ones included, a file shared by versions once.

        :return: bytes
        :rtype: int
        """
        seen: set[tuple[int, int]] = set()
        return sum(
            directory_bytes(entry, seen)
            for half in (self._versions, self._parts, self._segments, self._handoffs)
            for entry in half.iterdir()
            if entry.is_dir()
        )

    def status(self) -> dict[str, Any]:
        """what the store holds, as plain JSON values: read from the store's own tallies, never the file system and
        never waiting on a lock, so an event loop may call it (walking the directories took a serving loop 50-56 ms a
        call on cobalt dev, 2026-11-07, and a lock is held by sweeps and room checks that walk them).

        ``versions``, ``handoffs_held`` and ``held_bytes`` are what :meth:`versions`, :meth:`handoffs` and
        :meth:`held_bytes` would find, but for what is still being written: a version's or a hand-off's staged files
        count once it takes its name (a hand-off being written counts in ``handoffs_open``), and a worker's result
        once it is claimed (an open slot counts in ``slots_open``). Each value is read on its own: one taken while
        another thread changes the store may be a step behind another.

        :return: the values
        :rtype: dict[str, Any]
        """
        current = self._current
        held_bytes, versions, held_handoffs = self._held.view
        evictable = min(held_bytes, sum(self._evictable.values()))
        return {
            "current": None if current is None else current.name,
            "versions": list(versions),
            "slots_open": len(self._slots),
            "pieces_open": sum(len(each.names) for each in self._pieces.values()),
            # the bytes open slots, their pieces and hand-offs being written are counted at (each map is replaced whole)
            "reserved_bytes": sum(self._slots.values()) + sum(self._handing.values()),
            "pieces_used": self._pieces_used,
            "pieces_grown": self._pieces_grown,
            "segments_claimed": len(self._claimed),
            "handoffs_open": len(self._handing) + len(self._handed),
            # in the directory: the open ones, and those released that a worker still maps
            "handoffs_held": held_handoffs,
            "handoffs_made": self._handoffs_made,
            # the bytes those hand-offs wrote, summed: what handing jobs their tables copied (lending copies none)
            "handoff_bytes_made": self._handoff_bytes_made,
            "held_bytes": held_bytes,
            # of held_bytes, what superseded versions held only by idle workers hold (EVICTABLE), and the rest (KEEP)
            "evictable_bytes": evictable,
            "kept_bytes": held_bytes - evictable,
            "max_bytes": self._max_bytes,
            "evictions": self._evictions,
            "evicted_bytes": self._evicted_bytes,
            "published": self._published,
            # the pins following same-data versions, and their moves so far (:class:`FollowingPin`)
            "pins_following": len(self._following),
            "pins_moved": self._pins_moved,
            "retired": self._retired,
            "refused": self._refused,
        }

    def publish(
        self, version: str, tables: Mapping[str, Any], *, base: str | None = None, same_data: bool = False
    ) -> SharedVersion:
        """write ``tables`` as ``version`` and make it current; a version already present is made current as it is.

        With ``base``, the new version starts as that version: every table of it not named in ``tables`` is kept, and
        a table given as :class:`Parts` keeps every part of the base's it does not name. What is kept is the base's
        own files, named in the new version's manifest: no file is touched for it and its pages are counted once, so
        a change to one part costs one part's write and one manifest's, however many parts the version holds.

        It returns once the version is current. What it leaves -- its readers told (:meth:`reader`), every version
        superseded and unheld retired and the files only those named removed -- runs after, on the store's own thread
        (:meth:`settle` waits for it). A write that would pass ``max_bytes`` sweeps at once before it is refused.

        :param version: the version's name (:func:`epochs_version`)
        :ptype version: str
        :param tables: name -> a ``pyarrow.Table``, a ``pyarrow.RecordBatchReader`` of its rows, or a callable taking no
            argument that returns either, called only as the write reaches the table (never when the version is
            present already); or :class:`Parts` of those
        :ptype tables: Mapping[str, Any]
        :param base: a version the store holds to keep what ``tables`` does not replace from; None to write every
            table whole
        :ptype base: str | None
        :param same_data: the version holds exactly ``base``'s data (its parts rewritten, no row a read answers
            changed: a copy's tier merge or packing). Recorded in the version's own directory (:data:`_SAME_DATA_FILE`),
            and each pin following ``base`` (:meth:`follow`) moves onto it. Any other publish leaves pins where they are
        :ptype same_data: bool
        :return: the version
        :rtype: SharedVersion
        :raises SharedArrowFullError: when it would pass ``max_bytes``; nothing of it is kept
        :raises ValueError: for a version, table or part name that is not one plain path segment, or a part whose
            columns are not its table's; or a same-data publish with no base
        :raises LookupError: when ``base`` is not held
        """
        name = _valid_name(version, "version")
        for table, source in tables.items():
            _valid_name(table, "table")
            if isinstance(source, Parts):
                for part in source.parts:
                    _valid_name(part, "part")
        if same_data and base is None:
            raise ValueError("a same-data publish names the base whose data it holds")
        target = self._versions / name
        with self._publishing, contextlib.ExitStack() as held:
            # named before the write, so no sweep (a lease released on another thread) retires the version between its
            # rename into place and its being made current
            with self._state:
                self._pending = name
            moving: tuple[FollowingPin, ...] = ()
            try:
                if not (target / _LOCK_FILE).is_file():
                    # the base is held until the version is current, so no sweep retires it while it is named; let
                    # go, it leaves its sweep to the store's thread with the rest of the publish's
                    base_path = None if base is None else held.enter_context(self._lease(base, self._settle_soon)).path
                    # read by the write (under this lock, one publish at a time), so ``_write_version``'s call stays
                    # the one a store's subclass overrides
                    self._same_data_of = base if same_data else None
                    try:
                        self._write_version(name, tables, base_path)
                    finally:
                        self._same_data_of = None
                # the version's own record, read by key: what a pin steps along, never the flag alone
                same_as = _same_data_of(target)
                with self._state:
                    published = self._described(target)
                    self._write_current(name)
                    previous = self._current
                    if previous is not None and previous.name != name:
                        # superseded now: the age a write short of room reports, should it wait for its let-go
                        _stamp_superseded(previous.path)
                    self._current = published
                    self._published += 1
                    moving = self._chained(name, previous, same_as)
            finally:
                with self._state:
                    self._pending = None
            # under the publish lock: pins move in publish order, one publish at a time
            self._move_pins(moving, name)
        self._settle_soon()
        log.info(
            "shared Arrow version published",
            extra={"extra_data": {"version": name, "bytes": published.nbytes, "held_bytes": self._held.view[0]}},
        )
        return published

    def publish_query(
        self, version: str, cursor: Any, queries: Mapping[str, str], *, batch_rows: int = DEFAULT_BATCH_ROWS
    ) -> SharedVersion:
        """write each query's answer over a DuckDB ``cursor`` as a table of ``version``, a batch at a time: no table
        is ever held whole in this process.

        :param version: the version's name
        :ptype version: str
        :param cursor: a DuckDB connection or cursor, held still for the publish (a read transaction's cursor)
        :ptype cursor: duckdb.DuckDBPyConnection
        :param queries: table name -> the SQL whose answer it holds
        :ptype queries: Mapping[str, str]
        :param batch_rows: rows per batch read from DuckDB
        :ptype batch_rows: int
        :return: the version
        :rtype: SharedVersion
        :raises SharedArrowFullError: as :meth:`publish`
        :raises ImportError: when duckdb is not installed
        """
        _require_duckdb()
        return self.publish(
            version, {table: query_batches(cursor, sql, batch_rows=batch_rows) for table, sql in queries.items()}
        )

    def lease(self, version: str | None = None) -> SharedLease:
        """hold a version for a reader: the current one, or one named that the directory still holds.

        :param version: the version; None for the current one
        :ptype version: str | None
        :return: the lease; release it (or use it as a context manager) when the reader is done
        :rtype: SharedLease
        :raises LookupError: when nothing is current, or the version named is gone
        """
        return self._lease(version, self.sweep)

    async def alease(self, version: str | None = None) -> SharedLease:
        """:meth:`lease` from the event loop, on a thread (:func:`_off_loop_awaited`): the same version held, the same
        error. A caller cancelled meanwhile has the lease, once taken, released there.

        :param version: the version; None for the current one
        :ptype version: str | None
        :return: the lease; release it (:meth:`SharedLease.arelease`) when the reader is done
        :rtype: SharedLease
        :raises LookupError: when nothing is current, or the version named is gone
        """
        return await _off_loop_awaited(
            functools.partial(self.lease, version),
            what="a cancelled shared Arrow version lease failed",
            let_go=SharedLease.release,
        )

    def _lease(self, version: str | None, on_release: Callable[[], object]) -> SharedLease:
        """:meth:`lease`, calling ``on_release`` as the lease is released.

        :param version: the version; None for the current one
        :ptype version: str | None
        :param on_release: what the release calls (a sweep now, or one left to the store's thread)
        :ptype on_release: Callable[[], object]
        :return: the lease
        :rtype: SharedLease
        :raises LookupError: when nothing is current, or the version named is gone
        """
        with self._state:
            held, descriptor = self._read_locked(version)
        if descriptor is None:
            raise LookupError(f"shared Arrow version {held.name!r} is being retired")
        return SharedLease(held, descriptor, on_release)

    def _read_locked(self, version: str | None) -> tuple[SharedVersion, int | None]:
        """a version and its read lock's descriptor (None when it is being retired). Called under ``_state``, which
        every retirement takes: the version cannot go between the check and the lock.

        :param version: the version; None for the current one
        :ptype version: str | None
        :return: the version, and the descriptor or None
        :rtype: tuple[SharedVersion, int | None]
        :raises LookupError: when nothing is current, or the version named is gone
        """
        if version is None:
            if self._current is None:
                raise LookupError("no shared Arrow version is published yet")
            held = self._current
        else:
            path = self._versions / _valid_name(version, "version")
            if self._current is not None and self._current.name == version:
                held = self._current
            elif (path / _LOCK_FILE).is_file():
                held = self._described(path)
            else:
                raise LookupError(f"shared Arrow version {version!r} is not held")
        return held, _locked(held.path, fcntl.LOCK_SH, verify=False)

    def follow(self, version: str | None = None) -> FollowingPin:
        """hold a version for a promise about its data, moved onto each newer version published as holding the same
        data (:class:`FollowingPin`). ``version`` a publish or two old whose data the current version holds (the
        moment between a caller naming the current version and this call) is followed from the current one at once;
        any other version named is held where it is, as a lease. Blocking: off the event loop, or :meth:`afollow`.

        :param version: the version; None for the current one
        :ptype version: str | None
        :return: the pin; release it when the promise ends
        :rtype: FollowingPin
        :raises LookupError: when nothing is current, or the version named is gone
        """
        with self._state:
            current = self._current
            if version is not None and current is not None and version != current.name:
                heads = dict(self._chain)  # function-local: the few newest publishes, never more
                head = heads.get(version)
                if head is not None and head == heads.get(current.name):
                    version = None
            held, descriptor = self._read_locked(version)
            if descriptor is None:
                raise LookupError(f"shared Arrow version {held.name!r} is being retired")
            # registered under the lock the publish makes a version current under: no publish falls between
            pin = FollowingPin(self, SharedLease(held, descriptor, self._settle_soon), self._unfollow)
            self._following = (*self._following, pin)
        return pin

    async def afollow(self, version: str | None = None) -> FollowingPin:
        """:meth:`follow` from the event loop, on a thread; a caller cancelled meanwhile has the pin, once taken,
        released there.

        :param version: the version; None for the current one
        :ptype version: str | None
        :return: the pin
        :rtype: FollowingPin
        :raises LookupError: as :meth:`follow`
        """
        return await _off_loop_awaited(
            functools.partial(self.follow, version),
            what="a cancelled shared Arrow following pin failed",
            let_go=FollowingPin.release,
        )

    def _unfollow(self, pin: FollowingPin) -> None:
        """stop moving ``pin`` (:meth:`FollowingPin.release`).

        :param pin: the pin
        :ptype pin: FollowingPin
        :return: nothing
        :rtype: None
        """
        with self._state:
            self._following = tuple(held for held in self._following if held is not pin)

    def _chained(self, name: str, previous: SharedVersion | None, same_as: str | None) -> tuple[FollowingPin, ...]:
        """record a publish in the same-data chain and name the pins it moves: those on the version it superseded,
        when its own record says it holds that version's data. Called under ``_state`` as ``name`` is made current.
        Constant work: the few newest publishes and the pins (two at most in a pod), never a version's files.

        :param name: the version made current
        :ptype name: str
        :param previous: the version it superseded; None for none
        :ptype previous: SharedVersion | None
        :param same_as: the base its record names (:func:`_same_data_of`); None for none
        :ptype same_as: str | None
        :return: the pins to move onto it
        :rtype: tuple[FollowingPin, ...]
        """
        follows = same_as is not None and previous is not None and previous.name == same_as
        head = name
        if follows and same_as is not None:
            head = dict(self._chain).get(same_as, same_as)  # function-local: the few newest publishes
        self._chain = (*self._chain, (name, head))[-_CHAIN_KEPT:]
        if not follows:
            return ()
        return tuple(pin for pin in self._following if pin.version == same_as)

    def _move_pins(self, moving: tuple[FollowingPin, ...], name: str) -> None:
        """move each pin onto ``name``, just published as holding its version's data: the newer version leased first,
        then the older let go (its sweep left to the store's thread). Under the publish lock.

        :param moving: the pins
        :ptype moving: tuple[FollowingPin, ...]
        :param name: the version
        :ptype name: str
        :return: nothing
        :rtype: None
        """
        for pin in moving:
            try:
                newer = self._lease(name, self._settle_soon)
            except LookupError as exc:
                # NOSILENT: not reached (the version is current under the publish lock); the pin stays where it is
                contain(exc, log=log, what="a following pin could not take the version just published; it stays")
                continue
            pin.step_onto(newer).release()
            with self._state:
                self._pins_moved += 1

    def reserve(self, max_bytes: int) -> SegmentSlot:
        """reserve a slot for one worker's result, counted at ``max_bytes`` until it is claimed or discarded.

        :param max_bytes: the most the result's tables may take
        :ptype max_bytes: int
        :return: the slot, to hand to the worker
        :rtype: SegmentSlot
        :raises SharedArrowFullError: when the store has no room for it, after a sweep
        """
        if max_bytes <= 0:
            raise ValueError("a slot's max_bytes must be positive")
        self.sweep()

        def reserved() -> str | None:
            if self._committed_bytes() + max_bytes > self._max_bytes:
                return None
            made = f"s-{uuid.uuid7().hex}"
            self._slots = with_entries(self._slots, {made: max_bytes})
            return made

        slot_id = self._with_room(reserved)
        if slot_id is None:
            self._refuse()
            log.warning(
                "shared Arrow result slot refused: it would pass the store's bytes",
                extra={"extra_data": {"slot_bytes": max_bytes, "max_bytes": self._max_bytes}},
            )
            raise SharedArrowFullError(f"no room for a {max_bytes}-byte result in {self._max_bytes} bytes")
        return SegmentSlot(root=str(self._root), slot_id=slot_id, max_bytes=max_bytes)

    async def areserve(self, max_bytes: int) -> SegmentSlot:
        """:meth:`reserve` from the event loop, on a thread (:func:`_off_loop_awaited`; a reserve sweeps the store's
        directory first): the same slot, the same error. A caller cancelled meanwhile has the slot, once reserved,
        discarded there.

        :param max_bytes: the most the result's tables may take
        :ptype max_bytes: int
        :return: the slot, to hand to the worker
        :rtype: SegmentSlot
        :raises SharedArrowFullError: when the store has no room for it, after a sweep
        """
        return await _off_loop_awaited(
            functools.partial(self.reserve, max_bytes),
            what="a cancelled shared Arrow result slot's reserve failed",
            let_go=self.discard,
        )

    def reserve_pieces(self, piece_bytes: int, *, minimum: int | None = None, grow_to: int | None = None) -> PiecedSlot:
        """reserve a slot for one worker's result that grows a piece at a time: one piece of ``piece_bytes`` (or the
        room there is, when less) now, each next one as the one before it fills, checked against the store's room
        then. However big the result, the store is never asked for more than one piece's room at once, and a small
        result in a store with less room than a piece still lands. Claimed (:meth:`claim`) as one result; discarded
        (:meth:`discard`) whole.

        With ``grow_to``, a piece is reserved at what the caller expects one file to take, not its bound: a file that
        would pass a piece it is the only file of grows that piece in place, the room checked again, up to
        ``grow_to``. So a slot holds the room its result needs, never its worst case, and a large file still fits.

        :param piece_bytes: the bytes each piece is reserved at; without ``grow_to``, the bound on one file (a table
            given whole, or one part)
        :ptype piece_bytes: int
        :param minimum: the least room a piece is reserved at; less refuses it (counted in ``refused``). None for
            64 MiB, or ``piece_bytes`` when that is less
        :ptype minimum: int | None
        :param grow_to: the most one piece may grow to for a file of its own (the bound on one file); None for no
            growth
        :ptype grow_to: int | None
        :return: the slot, to hand to the worker
        :rtype: PiecedSlot
        :raises SharedArrowFullError: when the store has less room than ``minimum``, after a sweep
        :raises ValueError: when ``piece_bytes`` is not positive, ``minimum`` is not within 1..``piece_bytes``, or
            ``grow_to`` is under ``piece_bytes``
        """
        if piece_bytes <= 0:
            raise ValueError("a slot's piece_bytes must be positive")
        least = min(piece_bytes, _PIECE_MINIMUM_BYTES) if minimum is None else minimum
        if not 0 < least <= piece_bytes:
            raise ValueError(f"a slot's minimum must be within 1..{piece_bytes} bytes, not {least}")
        if grow_to is not None and grow_to < piece_bytes:
            raise ValueError(f"a slot's grow_to must be at least its piece_bytes ({piece_bytes}), not {grow_to}")
        most = piece_bytes if grow_to is None else grow_to
        server = self._served()
        self.sweep()
        slot_id = f"s-{uuid.uuid7().hex}"

        def reserved() -> int | None:
            room = self._piece_room(piece_bytes, least)
            if room is not None:
                piece = _piece_name(slot_id, 0)
                self._slots = with_entries(self._slots, {piece: room})
                opened = _OpenPieces(piece_bytes=piece_bytes, minimum=least, names=(piece,), grow_to=most)
                opened.note(self._slots)
                self._pieces = with_entries(self._pieces, {slot_id: opened})
            return room

        first = self._with_room(reserved)
        if first is None:
            self._refuse()
            log.warning(
                "shared Arrow result slot refused: no room for its first piece",
                extra={"extra_data": {"minimum_bytes": least, "max_bytes": self._max_bytes}},
            )
            raise SharedArrowFullError(f"no room for a {least}-byte piece of a result in {self._max_bytes} bytes")
        return PiecedSlot(
            root=str(self._root),
            slot_id=slot_id,
            piece_bytes=piece_bytes,
            first_bytes=first,
            address=server.address,
            authkey=server.authkey,
            grow_to=most,
        )

    async def areserve_pieces(
        self, piece_bytes: int, *, minimum: int | None = None, grow_to: int | None = None
    ) -> PiecedSlot:
        """:meth:`reserve_pieces` from the event loop, on a thread (:func:`_off_loop_awaited`; a reserve sweeps the
        store's directory first, and starts its piece server once): the same slot, the same errors. A caller cancelled
        meanwhile has the slot, once reserved, discarded there.

        WHY (reports' file cuts, 2026-12-14): a job run in the caller's own worker processes (not this store's pool,
        whose ``run`` reserves pieces itself) reserved one slot at its worst case, and a cut whose whole read the
        store could not hold beside its versions was refused every move. In pieces it holds what it writes.

        :param piece_bytes: as :meth:`reserve_pieces`
        :ptype piece_bytes: int
        :param minimum: as :meth:`reserve_pieces`
        :ptype minimum: int | None
        :param grow_to: as :meth:`reserve_pieces`
        :ptype grow_to: int | None
        :return: the slot, to hand to the worker
        :rtype: PiecedSlot
        :raises SharedArrowFullError: when the store has less room than ``minimum``, after a sweep
        :raises ValueError: as :meth:`reserve_pieces`
        """
        return await _off_loop_awaited(
            functools.partial(self.reserve_pieces, piece_bytes, minimum=minimum, grow_to=grow_to),
            what="a cancelled shared Arrow result's pieces' reserve failed",
            let_go=self.discard,
        )

    def _piece_room(self, piece_bytes: int, least: int) -> int | None:
        """the bytes a slot's next piece is reserved at: ``piece_bytes``, or the room there is when less; None when the
        room is under ``least`` (the caller evicts, then counts the refusal). Called under ``_state``.

        :param piece_bytes: the most a piece may take
        :ptype piece_bytes: int
        :param least: the least it may be reserved at
        :ptype least: int
        :return: bytes, or None
        :rtype: int | None
        """
        room = self._max_bytes - self._committed_bytes()
        if room < least:
            return None
        return min(piece_bytes, room)

    def _served(self) -> _PieceServer:
        """the store's piece server, started on its first use.

        :return: the server
        :rtype: _PieceServer
        """
        with self._serving:
            if self._piece_server is None or not self._piece_server.serving:
                self._piece_server = _PieceServer(self, self._next_piece)
            return self._piece_server

    def _next_piece(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """a worker's piece is full (:class:`PiecedSlot`): it now holds what its files hold, but the one moving on
        (``carried``), and the next piece is reserved -- the room checked again -- or refused. On the piece
        server's thread.

        :param request: ``slot``, ``piece`` (the full one's number), ``staging`` (its staging directory's name) and
            ``carried`` (the file moving on); or ``slot``, ``piece`` and ``grow`` (:meth:`_grown_piece`)
        :ptype request: Mapping[str, Any]
        :return: ``{"piece": bytes}``, or ``{"refused": why}``
        :rtype: dict[str, Any]
        """
        if "grow" in request:
            return self._grown_piece(str(request["slot"]), int(request["piece"]), int(request["grow"]))
        slot_id = str(request["slot"])
        index = int(request["piece"])
        staging = str(request["staging"])
        carried = str(request["carried"])
        self.sweep()
        with self._state:
            pieces = self._pieces.get(slot_id)
            full = _piece_name(slot_id, index)
            if pieces is None or pieces.names[-1] != full or _slot_of(staging) != full:
                return {"refused": f"slot {slot_id} piece {index} is not open"}
            path = self._segments / staging
            with os.scandir(path) as listing:
                held = sum(entry.stat().st_size for entry in listing if entry.is_file() and entry.name != carried)
            self._slots = with_entries(self._slots, {full: held})
            least = pieces.minimum

        def reserved() -> int | None:
            if self._pieces.get(slot_id) is not pieces or pieces.names[-1] != full:
                return -1  # discarded meanwhile
            room = self._piece_room(pieces.piece_bytes, least)
            if room is not None:
                following = _piece_name(slot_id, index + 1)
                self._slots = with_entries(self._slots, {following: room})
                pieces.names = (*pieces.names, following)
                pieces.note(self._slots)
            return room

        room = self._with_room(reserved)
        if room == -1:
            return {"refused": f"slot {slot_id} piece {index} is not open"}
        answer: dict[str, Any] = (
            {"refused": f"no room for a {least}-byte piece in {self._max_bytes} bytes"}
            if room is None
            else {"piece": room}
        )
        if room is None:
            self._refuse()
            log.warning(
                "shared Arrow result piece refused: no room for the next piece",
                extra={"extra_data": {"minimum_bytes": least, "max_bytes": self._max_bytes, "pieces": index + 1}},
            )
        return answer

    def _grown_piece(self, slot_id: str, index: int, needs: int) -> dict[str, Any]:
        """a worker's piece is too small for the one file it holds (:class:`PiecedSlot`'s ``grow_to``): the piece is
        reserved again at what the file needs and :data:`_PIECE_GROWTH_DIVISOR`'s share more (at most ``grow_to``,
        at most the room there is), the room checked again -- cached versions evicted for it as for any reservation
        -- or refused. On the piece server's thread.

        :param slot_id: the slot
        :ptype slot_id: str
        :param index: the piece's number
        :ptype index: int
        :param needs: the bytes its file would then hold
        :ptype needs: int
        :return: ``{"piece": bytes}``, or ``{"refused": why}``
        :rtype: dict[str, Any]
        """
        self.sweep()
        name = _piece_name(slot_id, index)

        def reserved() -> int | None:
            pieces = self._pieces.get(slot_id)
            if pieces is None or pieces.names[-1] != name or needs > pieces.grow_to:
                return -1
            held = self._slots.get(name, 0)
            room = self._max_bytes - self._committed_bytes() + held
            if room < needs:
                return None
            grown = min(pieces.grow_to, needs + needs // _PIECE_GROWTH_DIVISOR, room)
            self._slots = with_entries(self._slots, {name: grown})
            pieces.note(self._slots)
            self._pieces_grown += 1
            return grown

        room = self._with_room(reserved)
        if room == -1:
            return {"refused": f"slot {slot_id} piece {index} is not open, or may not grow to {needs} bytes"}
        if room is None:
            self._refuse()
            log.warning(
                "shared Arrow result piece refused: no room to grow it for its file",
                extra={"extra_data": {"needs_bytes": needs, "max_bytes": self._max_bytes}},
            )
            return {"refused": f"no room to grow a piece to {needs} bytes in {self._max_bytes} bytes"}
        return {"piece": room}

    def claim(self, slot: SegmentSlot | PiecedSlot) -> MappedSegment | None:
        """map a slot's result here, the serving process's from now until it is closed. A slot in pieces is mapped as
        one result: every piece's files together.

        :param slot: the slot
        :ptype slot: SegmentSlot | PiecedSlot
        :return: the result; None when the worker wrote nothing (the slot is closed)
        :rtype: MappedSegment | None
        :raises KeyError: when the slot is not open (claimed or discarded already)
        """
        with self._state:
            if isinstance(slot, PiecedSlot):
                reserved = self._join_pieces(slot.slot_id)
            elif slot.slot_id not in self._slots:
                raise KeyError(f"slot {slot.slot_id} is not open")
            else:
                reserved = self._slots[slot.slot_id]
                self._slots = without_entries(self._slots, (slot.slot_id,))
            path = self._segments / slot.slot_id
            written = path.is_dir()
            if written:
                files = directory_files(path)
                self._claimed = self._claimed | {slot.slot_id}
                self._claimed_bytes = with_entries(self._claimed_bytes, {slot.slot_id: files_bytes(files)})
                self._held.add(path, files)
        if not written:
            self.sweep()
            return None
        try:
            return MappedSegment(slot.slot_id, path, self._released, reserved_bytes=reserved)
        except BaseException:
            self._released(slot.slot_id)
            raise

    async def aclaim(self, slot: SegmentSlot | PiecedSlot) -> MappedSegment | None:
        """:meth:`claim` from the event loop, on a thread (:func:`_off_loop_awaited`; a claim maps the result's files):
        the same result, the same error. A caller cancelled meanwhile has the result, once mapped, closed there, as
        the pool's own claim is (:func:`_close_claimed`).

        :param slot: the slot
        :ptype slot: SegmentSlot | PiecedSlot
        :return: the result; None when the worker wrote nothing (the slot is closed)
        :rtype: MappedSegment | None
        :raises KeyError: when the slot is not open (claimed or discarded already)
        """
        return await _off_loop_awaited(
            functools.partial(self.claim, slot),
            what="a cancelled shared Arrow result's claim failed",
            let_go=_closed_if_claimed,
        )

    def _join_pieces(self, slot_id: str) -> int:
        """a slot in pieces is claimed: its pieces' files are joined under the slot's own name (renamed, never
        copied) and the pieces closed. Called under ``_state``, so no sweep sees a piece between.

        :param slot_id: the slot
        :ptype slot_id: str
        :return: the most bytes its pieces were counted at together (:attr:`_OpenPieces.most_bytes`)
        :rtype: int
        :raises KeyError: when the slot is not open
        """
        opened = self._pieces.get(slot_id)
        if opened is None:
            raise KeyError(f"slot {slot_id} is not open")
        self._pieces = without_entries(self._pieces, (slot_id,))
        pieces = opened.names
        self._slots = without_entries(self._slots, pieces)
        target = self._segments / slot_id
        written = [self._segments / piece for piece in pieces if (self._segments / piece).is_dir()]
        if not written:
            return opened.most_bytes
        os.rename(written[0], target)
        for joined in written[1:]:
            for entry in joined.iterdir():
                if entry.name != _LOCK_FILE:
                    os.rename(entry, target / entry.name)
            (joined / _LOCK_FILE).unlink(missing_ok=True)
            joined.rmdir()
        self._pieces_used += len(pieces)
        _SLOT_PIECES.inc(len(pieces))
        return opened.most_bytes

    def discard(self, slot: SegmentSlot | PiecedSlot) -> None:
        """close a slot nobody will claim (its job failed, was abandoned, or its worker died): whatever it holds goes,
        every piece of a slot in pieces. Harmless on a slot already claimed or discarded.

        :param slot: the slot
        :ptype slot: SegmentSlot | PiecedSlot
        :return: nothing
        :rtype: None
        """
        with self._state:
            opened = self._pieces.get(slot.slot_id)
            self._pieces = without_entries(self._pieces, (slot.slot_id,))
            self._slots = without_entries(self._slots, (slot.slot_id, *(() if opened is None else opened.names)))
        self.sweep()

    async def adiscard(self, slot: SegmentSlot | PiecedSlot) -> None:
        """:meth:`discard` from the event loop, on a thread (:func:`_off_loop_awaited`; a discard sweeps the store's
        directory). Harmless twice. A caller cancelled meanwhile leaves it to finish there.

        :param slot: the slot
        :ptype slot: SegmentSlot | PiecedSlot
        :return: nothing
        :rtype: None
        """
        await _off_loop_awaited(
            functools.partial(self.discard, slot), what="a cancelled shared Arrow result slot's discard failed"
        )

    def hand(self, tables: Mapping[str, Any], *, max_bytes: int | None = None) -> HandedTables:
        """write one job's input tables into a hand-off of their own, for a worker to map (:meth:`HandedTables.mapped`):
        what crosses to it is the :class:`HandedTables` alone. Blocking: on a thread, never the event loop (pyarrow
        writes each batch with the interpreter lock released, so the loop runs meanwhile).

        The hand-off counts against the store's ``max_bytes`` at its own bound while it is written, then at what its
        files hold until they are gone. Release it (:meth:`release`) once its worker is done with it, or use
        :meth:`handing`.

        :param tables: name -> a ``pyarrow.Table``, a ``pyarrow.RecordBatchReader`` or what opens either (then name
            ``max_bytes``)
        :ptype tables: Mapping[str, Any]
        :param max_bytes: the most its files may take; None for its tables' bytes and the file's own. Tables all of
            known size (``pyarrow.Table``) are held at the lesser of it and their own bound
        :ptype max_bytes: int | None
        :return: the hand-off, to pass to the worker
        :rtype: HandedTables
        :raises SharedArrowFullError: when the store has no room for it, after a sweep, or its write passes its bound;
            nothing of it is kept
        :raises ValueError: for a table name that is not one plain path segment, or a table that is not a
            ``pyarrow.Table`` with no ``max_bytes``
        """
        for name in tables:
            _valid_name(name, "table")
        if max_bytes is not None and max_bytes <= 0:
            raise ValueError("a hand-off's max_bytes must be positive")
        # tables of known size are held at what they hand, never more than a named bound: a large bound named for
        # the worst case must not refuse a small hand-off in a store with room for it
        if max_bytes is None:
            bound = _handoff_bound(tables)
        elif all(isinstance(table, pa.Table) for table in tables.values()):
            bound = min(max_bytes, _handoff_bound(tables))
        else:
            bound = max_bytes
        if bound <= 0:
            raise ValueError("a hand-off's max_bytes must be positive")
        self.sweep()
        handoff_id = f"h-{uuid.uuid7().hex}"

        def reserved() -> bool | None:
            if self._committed_bytes() + bound > self._max_bytes:
                return None
            self._handing = with_entries(self._handing, {handoff_id: bound})
            return True

        if self._with_room(reserved) is None:
            self._refuse()
            log.warning(
                "shared Arrow hand-off refused: it would pass the store's bytes",
                extra={"extra_data": {"handoff_bytes": bound, "max_bytes": self._max_bytes}},
            )
            raise SharedArrowFullError(f"no room for a {bound}-byte hand-off in {self._max_bytes} bytes")
        staging = self._handoffs / f"{_STAGING_PREFIX}{handoff_id}-{uuid.uuid7().hex[-8:]}"
        try:
            staging.mkdir()
            written = _write_tables(_Place(staging, lambda: bound), tables)
            (staging / _LOCK_FILE).touch()
            files = directory_files(staging)
            os.rename(staging, self._handoffs / handoff_id)
            with self._state:
                # in _handing until here, so no sweep retires it before it is recorded
                self._held.add(self._handoffs / handoff_id, files)
        except BaseException:
            remove_tree(staging, log=log, what="a failed hand-off's staging directory")
            with self._state:
                self._handing = without_entries(self._handing, (handoff_id,))
            raise
        with self._state:
            self._handing = without_entries(self._handing, (handoff_id,))
            self._handed = self._handed | {handoff_id}
            self._handed_bytes = with_entries(self._handed_bytes, {handoff_id: written})
            self._handoffs_made += 1
            self._handoff_bytes_made += written
        return HandedTables(root=str(self._root), handoff_id=handoff_id, tables=tuple(tables), nbytes=written)

    async def ahand(self, tables: Mapping[str, Any], *, max_bytes: int | None = None) -> HandedTables:
        """:meth:`hand` from the event loop, on a thread (:func:`_off_loop_awaited`): the same hand-off, the same error
        (a refused or failed one keeps nothing). A caller cancelled meanwhile has the hand-off, once written, released
        there.

        :param tables: as :meth:`hand`
        :ptype tables: Mapping[str, Any]
        :param max_bytes: as :meth:`hand`
        :ptype max_bytes: int | None
        :return: the hand-off, to pass to the worker; release it (:meth:`arelease`) once its worker is done
        :rtype: HandedTables
        :raises SharedArrowFullError: as :meth:`hand`
        :raises ValueError: as :meth:`hand`
        """
        return await _off_loop_awaited(
            functools.partial(self.hand, tables, max_bytes=max_bytes),
            what="a cancelled shared Arrow hand-off failed",
            let_go=self.release,
        )

    def release(self, handed: HandedTables) -> None:
        """the worker is done with a hand-off (its job returned or raised, or its worker died): it goes now, or as soon
        as no worker maps it. Harmless twice.

        A worker that still maps it holds its shared lock: a reader finishing, or a worker that died while another
        process still holds its lock (a child that inherited its descriptors; or, in a spawned executor, which hears
        a death as the worker's pipe closes, an exit that has not yet closed the lock). Then
        a thread of the store's waits on the lock and sweeps once it is free, so the hand-off never waits for some
        later, unrelated sweep to go.

        :param handed: the hand-off
        :ptype handed: HandedTables
        :return: nothing
        :rtype: None
        """
        with self._state:
            self._handed = self._handed - {handed.handoff_id}
        self.sweep()
        entry = self._handoffs / handed.handoff_id
        if entry.exists():
            waiter = threading.Thread(
                target=self._sweep_when_let_go, args=(entry,), name="shared-arrow-handoff-wait", daemon=True
            )
            waiter.start()

    async def arelease(self, handed: HandedTables) -> None:
        """:meth:`release` from the event loop, on a thread (:func:`_off_loop_awaited`; a release sweeps the store's
        directory). Harmless twice. A caller cancelled meanwhile leaves it to finish there.

        :param handed: the hand-off
        :ptype handed: HandedTables
        :return: nothing
        :rtype: None
        """
        await _off_loop_awaited(
            functools.partial(self.release, handed), what="a cancelled shared Arrow hand-off's release failed"
        )

    def _sweep_when_let_go(self, entry: Path) -> None:
        """wait until no reader holds ``entry``'s lock, then sweep: a released hand-off's last mapping let go.

        :param entry: the hand-off's directory
        :ptype entry: Path
        :return: nothing
        :rtype: None
        """
        try:
            descriptor = os.open(entry / _LOCK_FILE, os.O_RDONLY)
        except FileNotFoundError:
            # NOSILENT: already swept away
            return
        try:
            # blocks until every shared holder is gone: its readers closed, or its dead worker's exit closed them
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        finally:
            os.close(descriptor)
        try:
            self.sweep()
        except Exception as exc:  # noqa: BLE001 -- a thread has no caller to raise to; contained, so it is counted
            contain(exc, log=log, what="a released shared Arrow hand-off could not be swept once let go")

    @contextlib.contextmanager
    def handing(self, tables: Mapping[str, Any], *, max_bytes: int | None = None) -> Iterator[HandedTables]:
        """:meth:`hand` for a block, released (:meth:`release`) as it ends whichever way: wait in it for the job the
        hand-off is given to, so a worker that died releases it as surely as one that answered.

        :param tables: as :meth:`hand`
        :ptype tables: Mapping[str, Any]
        :param max_bytes: as :meth:`hand`
        :ptype max_bytes: int | None
        :return: the hand-off
        :rtype: Iterator[HandedTables]
        """
        handed = self.hand(tables, max_bytes=max_bytes)
        try:
            yield handed
        finally:
            self.release(handed)

    def sweep(self) -> list[str]:
        """remove every version neither current nor held, the part files only those named, every result no open slot
        or claim owns, every hand-off released that no worker maps, and every staging directory whose writer is gone.
        Now, on the caller's thread, beside any sweep a publish left to the store's thread (:meth:`settle`).

        :return: the versions retired
        :rtype: list[str]
        """
        gone: list[tuple[Path, Path]] = []
        with self._state:
            retired, cached = self._sweep_versions(gone)
            revokers = self._revokers.held
            # a superseded version held only cached is revoked now, its idle workers moving onto the current one
            # (:class:`_KeptVersions`): closed with the retired versions' locks
            self._revokers.held = without_entries(revokers, [*retired, *cached])
            for name in (*retired, *cached):
                revoker = revokers.get(name)
                if revoker is not None:
                    os.close(revoker)
            # a version's manifest leaves with the version: the files it alone named go with it
            manifests = self._manifests
            self._manifests = without_entries(manifests, retired)
            dying = self._freed([manifests[name] for name in retired if name in manifests])
            if cached or self._evictable:
                # nothing cached before or now (the usual sweep) changes no gauge: no work on a lease's release
                self._evictable = frozen((name, self._only_named(name)) for name in cached)
                self._held_changed(self._held.bytes)
            dying.extend(self._unremoved)
            self._unremoved = ()
            self._sweep_segments(gone)
            self._sweep_handoffs(gone)
            self._retired += len(retired)
            for old, new in gone:
                self._held.moved(old, new)
        # renamed out of their names under the lock (nothing opens them again); their files go after it, and the
        # tally forgets them once they are gone: what a removal left (a later sweep retries it) is counted still.
        # What is left is listed under the lock: two sweeps may remove the same directory, and a listing taken
        # before the other's removal and recorded after its forgetting would count files that are gone
        for _, path in gone:
            remove_tree(path, log=log, what="a retired shared Arrow directory (a later sweep retries it)")
            with self._state:
                left = directory_files(path)
                if left.num_rows:
                    self._held.add(path, left)
                else:
                    self._held.forget(path)
        self._remove_parts(dying)
        with self._state:
            # a closed result's bytes count in a publish's room until its files are gone (a sweep after the last
            # table taken from it is freed, for one kept past its close)
            gone_claims = [
                each
                for each in self._claimed_bytes
                if each not in self._claimed and not (self._segments / each).exists()
            ]
            self._claimed_bytes = without_entries(self._claimed_bytes, gone_claims)
        if cached:
            self._await_let_go(cached)
        if retired:
            log.info("shared Arrow versions retired", extra={"extra_data": {"versions": retired}})
        return retired

    def settle(self) -> None:
        """wait until the sweep a publish left to the store's thread has run, and every superseded version it revoked
        has been let go by its idle workers and swept: its readers told, superseded versions retired and their files
        removed (:meth:`publish`). What the directory holds is then what the store's state says it may: a caller that
        asks right after a publish (a test, a measure) reads that, not the step before.

        :return: nothing
        :rtype: None
        """
        with self._settling:
            while self._settler is not None or self._awaiting:
                self._settling.wait()

    def _await_let_go(self, names: Sequence[str]) -> None:
        """for each superseded version just revoked (:meth:`sweep`), a thread that waits until its idle workers have
        let it go -- the version's cached lock free, each worker's mapping moved onto the current version
        (:class:`_KeptVersions`) -- and then sweeps, retiring it. One thread a version, however many sweeps find it.

        :param names: the versions held only cached
        :ptype names: Sequence[str]
        :return: nothing
        :rtype: None
        """
        with self._settling:
            new = [name for name in names if name not in self._letting_go]
            self._letting_go = self._letting_go | frozenset(new)
            self._awaiting += len(new)
        for name in new:
            try:
                descriptor = os.open(self._versions / name / _CACHED_FILE, os.O_RDONLY)
            except FileNotFoundError:
                # NOSILENT: retired since the sweep, which is what was awaited
                self._awaited(name, False)
                continue
            waiter = threading.Thread(
                target=_await_cached,
                args=(descriptor, name, weakref.WeakMethod(self._awaited)),
                name="shared-arrow-let-go",
                daemon=True,
            )
            try:
                waiter.start()
            except RuntimeError as exc:
                # NOSILENT: no thread to be had (the interpreter shutting down): the next sweep retires it
                os.close(descriptor)
                contain(exc, log=log, what="a superseded shared Arrow version's let-go could not be awaited")
                self._awaited(name, False)

    def _awaited(self, name: str, sweep: bool) -> None:
        """a superseded version's let-go awaited (:func:`_await_cached`): it is no longer being awaited, ``sweep``
        retires it, and then :meth:`settle` and a write short of room are told.

        :param name: the version
        :ptype name: str
        :param sweep: whether to sweep (it was awaited; not when its wait could not start)
        :ptype sweep: bool
        :return: nothing
        :rtype: None
        """
        with self._settling:
            # out of the set before the sweep, so a sweep that finds it cached again (a worker took it meanwhile)
            # awaits it again
            self._letting_go = self._letting_go - {name}
        try:
            if sweep:
                self.sweep()
        except Exception as exc:  # noqa: BLE001 -- a thread has no caller to raise to; contained, so it is counted
            contain(
                exc, log=log, what="a shared Arrow sweep after a version's let-go failed; the next sweep retries it"
            )
        finally:
            with self._settling:
                self._awaiting -= 1
                self._let_gos_ended += 1
                self._settling.notify_all()

    def _settle_soon(self) -> None:
        """have the store's thread tell the readers and sweep, after the caller returns: one thread at a time, a
        request while it runs making it run once more, never a pile of them.

        :return: nothing
        :rtype: None
        """
        with self._settling:
            self._settle_due = True
            if self._settler is not None:
                return
            self._settler = threading.Thread(target=self._settle_all, name="shared-arrow-settle", daemon=True)
            settler = self._settler
        try:
            settler.start()
        except RuntimeError as exc:
            # NOSILENT: no thread to be had (the interpreter shutting down): the caller sweeps, said
            contain(
                exc, log=log, what="the shared Arrow store's sweeping thread could not start; swept on the caller's"
            )
            self._settle_all()

    def _settle_all(self) -> None:
        """tell the readers and sweep while a publish asked for it since the last time: the store's sweeping thread.

        :return: nothing
        :rtype: None
        """
        while True:
            with self._settling:
                if not self._settle_due:
                    self._settler = None
                    self._settling.notify_all()
                    return
                self._settle_due = False
            try:
                self.sweep()
            except Exception as exc:  # noqa: BLE001 -- a thread has no caller to raise to; contained, so it is counted
                contain(exc, log=log, what="a shared Arrow sweep after a publish failed; the next sweep retries it")

    def _write_current(self, name: str) -> None:
        """name ``name`` the current version in the directory, for workers (:func:`read_version`): written under a
        staging name and renamed over the last, so a reader reads one whole name. The directory is memory-backed and
        a new store removes the file at its start, so nothing is synced. Called under ``_state``.

        :param name: the version
        :ptype name: str
        :return: nothing
        :rtype: None
        """
        staged = self._versions / f"{_STAGING_PREFIX}{_CURRENT_FILE}-{uuid.uuid7().hex[-8:]}"
        try:
            staged.write_text(name)
            os.replace(staged, self._versions / _CURRENT_FILE)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):  # NOSILENT: never written, or renamed already
                staged.unlink()
            raise

    def _described(self, path: Path) -> SharedVersion:
        """a version's directory as a :class:`SharedVersion`: from its manifest the store holds, no file read.

        :param path: the directory
        :ptype path: Path
        :return: the version
        :rtype: SharedVersion
        """
        manifest = self._manifests.get(path.name) if path.parent == self._versions else None
        if manifest is None:
            return _described(path)
        return SharedVersion(
            name=path.name,
            path=path,
            tables=tuple(sorted(manifest.lines)),
            nbytes=sum(manifest.nbytes.values()) + manifest.file_bytes,
        )

    def _freed(self, retired: Sequence[_Manifest]) -> list[str]:
        """the part files the manifests of versions just retired name and no version the store holds does: each as
        a path under the parts directory. A table a version holds as the retired one did (the same mapping, left alone
        by every publish between) costs nothing; a table it changed costs a comparison of its lines, in C. Called under
        ``_state``.

        :param retired: the retired versions' manifests, out of :attr:`_manifests`
        :ptype retired: Sequence[_Manifest]
        :return: the files to remove
        :rtype: list[str]
        """
        live = list(self._manifests.values())
        lines: set[str] = set()
        for manifest in retired:
            for table, held in manifest.lines.items():
                others = [each.lines[table] for each in live if table in each.lines]
                if any(other is held for other in others):
                    continue
                candidates = set(held.values())
                for other in others:
                    candidates.difference_update(other.values())
                lines |= candidates
        return [_line_rel(line) for line in lines]

    def _remove_parts(self, files: Sequence[str]) -> None:
        """remove part files no version names (:meth:`_freed`), outside the store's lock, and drop each from the tally;
        a part directory whose last file went goes too. A file that would not go is retried by the next sweep.

        :param files: the files, as paths under the parts directory
        :ptype files: Sequence[str]
        :return: nothing
        :rtype: None
        """
        if not files:
            return
        removed: list[str] = []
        failed: list[str] = []
        # the thread hands the interpreter lock over whenever it has held it its share (LoopTurns), as a let-go's frees
        # do (_free_in_turns): an unlink lets the lock go only for its system call, and the thread takes it straight back
        turns = LoopTurns()
        for rel in files:
            turns.take()
            try:
                os.unlink(self._parts / rel)
            except FileNotFoundError:
                # NOSILENT: gone already, which is what was wanted
                pass
            except OSError as exc:
                contain(exc, log=log, what="a shared Arrow part file could not be removed (the next sweep retries it)")
                failed.append(rel)
                continue
            removed.append(rel)
        emptied: list[Path] = []
        # the files removed, by part directory, in Arrow: a sweep's removals are as many as the files it frees
        rels = pc.split_pattern(pa.array(removed, pa.string()), "/", max_splits=1)
        dir_names = pc.list_element(rels, 0)
        file_names = pc.list_element(rels, 1)
        # function-local: the directories' tallies as changed, replaced in the store's map once. Why: replaced a
        # directory at a time, the map was copied once a directory, and a version's 2,236 part directories held the
        # loop 36-73 ms in one stretch (its late span matched this call's, pool hosts 2026-11-25)
        kept_by_dir: dict[str, Any] = {}
        cleared: list[str] = []
        with self._state:
            self._unremoved = (*self._unremoved, *failed)
            part_keys = self._part_keys
            for dir_name in pc.unique(dir_names).to_pylist():
                turns.take()
                recorded = part_keys.get(dir_name)
                if recorded is None:
                    continue
                gone = pc.is_in(recorded["name"], value_set=file_names.filter(pc.equal(dir_names, dir_name)))
                if not pc.any(gone).as_py():
                    continue
                kept = recorded.filter(pc.invert(gone))
                if kept.num_rows:
                    kept_by_dir[dir_name] = kept
                else:
                    cleared.append(dir_name)
                directory = self._parts / dir_name
                if self._held.drop(directory, recorded.filter(gone)["inode"]) == 0:
                    emptied.append(directory)
            self._part_keys = without_entries(with_entries(part_keys, kept_by_dir), cleared)
        for directory in emptied:
            turns.take()
            try:
                os.rmdir(directory)
            except FileNotFoundError:
                # NOSILENT: gone already
                pass
            except OSError as exc:
                contain(exc, log=log, what="an emptied shared Arrow part directory could not be removed")
                continue
            with self._state:
                self._held.forget(directory)

    def _recorded_parts(self, part_dir: Path, made: Mapping[str, os.stat_result]) -> None:
        """record the files a publish wrote or linked into its part directory in the tally. Called under ``_state``.

        :param part_dir: the directory
        :ptype part_dir: Path
        :param made: each file by name, as ``os.stat`` read it
        :ptype made: Mapping[str, os.stat_result]
        :return: nothing
        :rtype: None
        """
        if not made:
            return
        names = list(made)
        stats = list(made.values())
        devices = [stat.st_dev for stat in stats]
        inodes = [stat.st_ino for stat in stats]
        named = pa.record_batch(
            [pa.array(names, pa.string()), pa.array(devices, pa.uint64()), pa.array(inodes, pa.uint64())],
            names=["name", "device", "inode"],
        )
        recorded = self._part_keys.get(part_dir.name)
        if recorded is not None:
            # recorded again (a name written anew replaces its row; the rest stay)
            others = recorded.filter(pc.invert(pc.is_in(recorded["name"], value_set=named["name"])))
            named = pa.Table.from_batches([others, named]).combine_chunks().to_batches()[0]
        self._part_keys = with_entries(self._part_keys, {part_dir.name: named})
        files = files_batch(devices, inodes, [stat.st_size for stat in stats], [stat.st_nlink for stat in stats])
        self._held.add(part_dir, files)

    def _load_manifests(self) -> None:
        """read the manifest of every version the directory holds at the start: a version a reader of an earlier
        process still holds is kept, and names the part files that are kept with it.

        :return: nothing
        :rtype: None
        """
        for entry in self._versions.iterdir():
            if not entry.is_dir() or entry.name.startswith(".") or not (entry / _LOCK_FILE).is_file():
                continue
            text = _manifest_text(entry)
            if text is not None:
                self._manifests = with_entries(self._manifests, {entry.name: _parsed_manifest(text)})
            # a version kept from an earlier process: revocable as any, once nothing of that process waits on it
            revoker = _locked(entry, fcntl.LOCK_EX, _REVOKE_FILE)
            if revoker is not None:
                self._revokers.held = with_entries(self._revokers.held, {entry.name: revoker})

    def _sweep_parts_on_disk(self) -> None:
        """at the start, after the first sweep: remove every part file no version kept names (a publish that died
        mid-write, or a version removed whose files a crash left), and every part directory left empty.

        :return: nothing
        :rtype: None
        """
        named = {
            _line_rel(line)
            for manifest in self._manifests.values()
            for held in manifest.lines.values()
            for line in held.values()
        }
        for directory in list(self._parts.iterdir()):
            if not directory.is_dir():
                directory.unlink()
                continue
            left = False
            for entry in list(directory.iterdir()):
                if f"{directory.name}/{entry.name}" in named:
                    left = True
                elif entry.is_dir():
                    remove_tree(entry, log=log, what="a stray directory among shared Arrow part files")
                else:
                    entry.unlink()
            if not left:
                os.rmdir(directory)

    def _adopt(self) -> None:
        """record what the directory holds at the start that no sweep could remove (a version or a hand-off a live
        worker of an earlier process still maps), so the tally starts exact. Staging directories are left out: a
        live writer's, from another process, counts once it takes its name, as at any time.

        :return: nothing
        :rtype: None
        """
        for half in (self._versions, self._segments, self._handoffs):
            for entry in half.iterdir():
                if not entry.is_dir() or entry.name.startswith("."):
                    continue
                if half == self._versions and not (entry / _LOCK_FILE).is_file():
                    continue
                files = directory_files(entry)
                with self._state:
                    if entry not in self._held:
                        self._held.add(entry, files)
        for directory in self._parts.iterdir():
            with os.scandir(directory) as listing:
                made = {entry.name: entry.stat() for entry in listing}
            with self._state:
                self._recorded_parts(directory, made)

    def _released(self, slot_id: str) -> None:
        """a claimed result was closed: its files go.

        :param slot_id: the slot
        :ptype slot_id: str
        :return: nothing
        :rtype: None
        """
        with self._state:
            self._claimed = self._claimed - {slot_id}
        # its bytes are forgotten by the sweep that removes its files: a publish's room grows only once they are gone
        self.sweep()

    def _committed_bytes(self) -> int:
        """the bytes the directory may be holding: what its files hold, except an open slot's and a hand-off's being
        written, each counted at its bound however much it has written. Called under ``_state``.

        What the tally records (every version, part file, claimed result and written hand-off, a file once) is read
        from it, never walked: a version's parts are as many as it holds, and counting them took a stat each, every
        publish. The few directories it does not record are walked: a result written and not claimed, a staging
        directory, one a sweep is removing.

        :return: bytes
        :rtype: int
        """
        held = self._held.bytes
        for half, owned in ((self._versions, ()), (self._segments, self._slots), (self._handoffs, self._handing)):
            for entry in half.iterdir():
                if entry.is_dir() and entry not in self._held and _slot_of(entry.name) not in owned:
                    held += directory_bytes(entry)
        return held + self._reserved_bytes()

    def _reserved_bytes(self) -> int:
        """the bytes open slots and hand-offs being written are counted at. Called under ``_state``.

        :return: bytes
        :rtype: int
        """
        return sum(self._slots.values()) + sum(self._handing.values())

    def _held_changed(self, held: int) -> None:
        """set the held gauges, kept and evictable, from what the store holds and what of it is cached. Called under
        ``_state``.

        :param held: the bytes held
        :ptype held: int
        :return: nothing
        :rtype: None
        """
        evictable = min(held, sum(self._evictable.values()))
        self._evictable_gauge.set(evictable)
        self._kept_gauge.set(held - evictable)
        # entries: each version, claimed result and hand-off the store holds, and each open slot
        _, versions, handoffs = self._held.view
        cached = len(self._evictable)
        self._evictable_entries.set(cached)
        self._kept_entries.set(max(0, len(versions) - cached) + handoffs + len(self._claimed) + len(self._slots))

    def _refuse(self) -> None:
        """count a refusal: a publish, a slot, a piece or a hand-off that did not fit with nothing cached left to let
        go.

        :return: nothing
        :rtype: None
        """
        with self._state:
            self._refused += 1
        REFUSALS.labels(tier=_TIER, name=self._name).inc()

    def _with_room[T](self, reserved: Callable[[], T | None]) -> T | None:
        """``reserved()`` under ``_state`` -- a room check and what it reserves, in one hold -- and while it finds no
        room and a superseded version is being let go, that let-go waited for and it asked again: a write is refused
        only when what is in use alone does not fit.

        :param reserved: checks the room and reserves; None when there is none
        :ptype reserved: Callable[[], T | None]
        :return: what it reserved; None when there was no room with nothing superseded left to let go
        :rtype: T | None
        """
        while True:
            seen = self._let_gos_seen()
            with self._state:
                made = reserved()
            if made is not None or not self._let_go_for_room(seen):
                return made

    def _let_gos_seen(self) -> int:
        """the let-go threads ended so far: read before a room check, for :meth:`_let_go_for_room`.

        :return: the count
        :rtype: int
        """
        with self._settling:
            return self._let_gos_ended

    def _let_go_for_room(self, seen: int) -> bool:
        """wait for every superseded version held only cached to be let go (:meth:`_await_let_go`) and retired, for a
        write short of room: a sweep first revokes any the store's thread has not swept yet. What is left is what a
        lease or a read holds, or the current version, none of which is let go.

        Safe across processes by the locks alone: a version a lease or a read holds is never retired (its read lock
        refuses the sweep's), so a job is given a version whole; a reader of another process that races the
        retirement gets it whole or a clean miss (:func:`_locked`). Blocking: it waits for the idle workers' threads
        to move their mappings on, each the changed files' maps (:class:`_KeptVersions`).

        Why evict this way: every superseded version is revoked as a sweep finds it held only cached
        (:meth:`sweep`), so there is no choice of which to let go and nothing kept for later to let go first: what
        the 2026-11-15 eviction let go here, least recently used first, is now let go at every publish (Pace,
        2026-11-26). What is left of eviction is this wait: a write that arrives while idle workers are still moving
        onto the version published just before it (cobalt prod, 2026-11-04: every change refused from 14:16Z for room
        superseded versions held) waits for the let-go in flight instead of being refused.

        WHY it asks again after any wait, and after any let-go that ended since the room check, not only when a
        version it named is gone: a let-go thread takes its version out of ``_letting_go`` and retires it (its
        manifest dropped) under ``_state``, then removes its files and forgets their bytes after the lock. A write
        whose room check landed in that window counted the files still; looking next, it found nothing named to
        await -- only the thread's count, or, the thread done by then, nothing at all -- and was refused with the
        room free: the leased-version eviction test, 12 of 60 runs on monad-1 (2026-11-26). The loop still ends: a
        call with nothing in flight and nothing ended since ``seen`` returns False before any wait.

        :param seen: the let-go threads ended before the caller's room check (:meth:`_let_gos_seen`)
        :ptype seen: int
        :return: whether a let-go was in flight or ended since ``seen``, so the room is worth asking again; False
            when none was
        :rtype: bool
        """
        self.sweep()
        with self._state:
            nbytes = self._evictable
        with self._settling:
            # a version whose let-go just ended is out of _letting_go before its thread's sweep retires it: awaited
            # by what the sweep found cached, and waited for by the threads' count, which drops after their sweeps
            awaited = self._letting_go | frozenset(nbytes)
            if not awaited and not self._awaiting:
                return self._let_gos_ended != seen
        with self._state:
            awaited = frozenset(name for name in awaited if name in self._manifests)
        superseded_ns: dict[str, int] = {}
        for name in awaited:
            with contextlib.suppress(FileNotFoundError):  # NOSILENT: retired meanwhile: no age to report
                superseded_ns[name] = os.stat(self._versions / name / _CACHED_FILE).st_mtime_ns
        with self._settling:
            while self._awaiting:
                self._settling.wait()
        # the awaiting threads sweep as each let-go ends; swept here too, so what they retired is gone on return
        self.sweep()
        with self._state:
            gone = [name for name in awaited if name not in self._manifests]
        now_ns = time.time_ns()
        for name in gone:
            freed = nbytes.get(name, 0)
            age = max(0.0, (now_ns - superseded_ns.get(name, now_ns)) / 1e9)
            with self._state:
                self._evictions += 1
                self._evicted_bytes += freed
            EVICTIONS.labels(tier=_TIER, name=self._name).inc()
            EVICTED_BYTES.labels(tier=_TIER, name=self._name).inc(freed)
            EVICTED_AGE_SECONDS.labels(tier=_TIER, name=self._name).set(age)
            log.info(
                "shared Arrow superseded version let go for room",
                extra={"extra_data": {"version": name, "bytes": freed, "superseded_seconds": round(age, 3)}},
            )
        return True

    def _only_named(self, name: str) -> int:
        """the bytes a version's eviction would free: its own directory's and the part files no other version names.
        A table another version holds as this one does (the same mapping, untouched by the publishes between) costs
        nothing to compare. Called under ``_state``.

        :param name: the version
        :ptype name: str
        :return: bytes
        :rtype: int
        """
        manifest = self._manifests.get(name)
        if manifest is None:
            return 0
        others = [each for other, each in self._manifests.items() if other != name]
        lines: set[str] = set()
        for table, held in manifest.lines.items():
            alike = [each.lines[table] for each in others if table in each.lines]
            if any(other is held for other in alike):
                continue
            alone = set(held.values())
            for other in alike:
                alone.difference_update(other.values())
            lines |= alone
        return sum(_line_fields(line)[2] for line in lines) + manifest.file_bytes

    def _sweep_versions(self, gone: list[tuple[Path, Path]]) -> tuple[list[str], list[str]]:
        """retire every version neither current nor held, and every leftover staging directory: each renamed out of
        its name into ``gone``, for the caller to remove once it lets go of ``_state``. Called under ``_state``.

        :param gone: what to remove (:func:`_retire`)
        :ptype gone: list[tuple[Path, Path]]
        :return: the versions retired, and those kept held only as a cache (by idle workers, for their next read)
        :rtype: tuple[list[str], list[str]]
        """
        retired: list[str] = []
        cached: list[str] = []
        current = None if self._current is None else self._current.name
        for entry in list(self._versions.iterdir()):
            name = entry.name
            if not entry.is_dir() and name.startswith(_STAGING_PREFIX):
                # the current version's name being written (:meth:`_write_current`, under ``_state``): one left is a
                # write that died
                with contextlib.suppress(FileNotFoundError):  # NOSILENT: gone already
                    entry.unlink()
                continue
            if not entry.is_dir() or name in (current, self._staging, self._pending):
                continue
            if name.startswith(_RETIRING_PREFIX):
                gone.append((entry, entry))
                continue
            held = _retire_unless_held(entry, gone)
            if held == "cached":
                cached.append(name)
            if held is not None:
                continue
            if not name.startswith(_STAGING_PREFIX):
                retired.append(name)
        return retired, cached

    def _sweep_segments(self, gone: list[tuple[Path, Path]]) -> None:
        """retire every result no open slot or claim owns, and every staging directory whose writer is gone, into
        ``gone`` (as :meth:`_sweep_versions`). Called under ``_state``.

        :param gone: what to remove (:func:`_retire`)
        :ptype gone: list[tuple[Path, Path]]
        :return: nothing
        :rtype: None
        """
        for entry in list(self._segments.iterdir()):
            name = entry.name
            if name.startswith(_RETIRING_PREFIX):
                gone.append((entry, entry))
            elif name.startswith(_STAGING_PREFIX):
                if _slot_of(name) in self._slots:
                    # an open slot's: its writer makes it, then its lock file, then locks it, and a sweep between
                    # those steps took it from under the write (the local replay of 2026-11-01). It goes with the
                    # slot's claim or discard, as an open hand-off's staging goes with the hand-off
                    continue
                # a writer still writing holds its lock; one that died, or whose write failed, does not
                descriptor = _locked(entry, fcntl.LOCK_EX)
                if descriptor is not None:
                    try:
                        _retire(entry, gone)
                    finally:
                        os.close(descriptor)
                elif not (entry / _LOCK_FILE).exists():
                    _retire(entry, gone)
            elif name not in self._slots and name not in self._claimed:
                # a result closed while a table taken from it is still held keeps its shared lock (``pin``)
                _retire_unless_held(entry, gone)

    def _sweep_handoffs(self, gone: list[tuple[Path, Path]]) -> None:
        """retire every hand-off released that no worker maps, and every staging directory no write of this process
        owns, into ``gone`` (as :meth:`_sweep_versions`); forget the bytes of each that is gone. Called under
        ``_state``.

        :param gone: what to remove (:func:`_retire`)
        :ptype gone: list[tuple[Path, Path]]
        :return: nothing
        :rtype: None
        """
        for entry in list(self._handoffs.iterdir()):
            name = entry.name
            if name.startswith(_RETIRING_PREFIX):
                gone.append((entry, entry))
            elif name.startswith(_STAGING_PREFIX):
                # written by this process on a thread, never a worker: one this process is not writing is a leftover
                if _slot_of(name) not in self._handing:
                    _retire(entry, gone)
            elif name not in self._handed and name not in self._handing:
                # written and renamed into place by a hand() not yet done registering it is in _handing; a worker
                # mapping a released one holds its shared lock; one that finished or died does not
                _retire_unless_held(entry, gone)
        # a hand-off's bytes count in a publish's room until its directory is out of its name (removed just after)
        gone_handoffs = [
            each for each in self._handed_bytes if each not in self._handed and not (self._handoffs / each).exists()
        ]
        self._handed_bytes = without_entries(self._handed_bytes, gone_handoffs)

    def _write_version(self, name: str, tables: Mapping[str, Any], base: Path | None = None) -> None:
        """write a version: its new files into a part directory of its own, its manifest under a staging name, renamed
        into place whole; on any failure keep nothing.

        :param name: the version
        :ptype name: str
        :param tables: its tables
        :ptype tables: Mapping[str, Any]
        :param base: the version directory to keep what ``tables`` does not replace from
        :ptype base: Path | None
        :return: nothing
        :rtype: None
        :raises SharedArrowFullError: when it would pass ``max_bytes``
        """
        staging_name = f"{_STAGING_PREFIX}{name}-{uuid.uuid7().hex[-8:]}"
        staging = self._versions / staging_name
        part_dir = self._parts / uuid.uuid7().hex
        imported: Path | None = None
        revoker: int | None = None
        with self._state:
            self._staging = staging_name
        #: what the directory holds but for open slots and hand-offs being written, as this write starts (its own
        #: files not yet made), and the results claimed and hand-offs written by then
        start: list[Any] = []

        def counted() -> None:
            with self._state:
                start[:] = [
                    self._committed_bytes() - self._reserved_bytes(),
                    set(self._claimed_bytes),
                    set(self._handed_bytes),
                ]

        def room() -> int:
            # asked before every batch: a slot or hand-off reserved while this writes takes its room from this write,
            # never from the bound (each counts what this write has staged so far); a slot claimed or a hand-off
            # written while this writes stops counting at its bound, so its files count from then on instead
            with self._state:
                files, claimed_before, handed_before = start
                claimed = sum(size for slot, size in self._claimed_bytes.items() if slot not in claimed_before)
                handed = sum(size for each, size in self._handed_bytes.items() if each not in handed_before)
                return int(self._max_bytes - files - claimed - handed - self._reserved_bytes())

        def reclaim(fits: Callable[[], bool]) -> None:
            # what a publish left to the store's thread may not have gone yet: swept now, then counted again; then
            # the superseded versions idle workers are still letting go, waited for until the write fits or none is
            self.sweep()
            while True:
                # read before the count, so a let-go that ends after it is seen (:meth:`_let_go_for_room`)
                seen = self._let_gos_seen()
                counted()
                if fits() or not self._let_go_for_room(seen):
                    break

        counted()
        done = False
        try:
            staging.mkdir()
            from_base: _Manifest | None = None
            if base is not None:
                from_base = self._manifests.get(base.name)
                if from_base is None:
                    # a version written before manifests: its files named once, from a part directory of their own
                    imported = self._parts / uuid.uuid7().hex
                    from_base = _imported(base, imported)
            manifest, made, written = _write_parts(part_dir, tables, from_base, room, reclaim)
            text = manifest.joined()
            if len(text) > room() - written:
                reclaim(lambda: len(text) <= room() - written)
                if len(text) > room() - written:
                    raise SharedArrowFullError(f"version {name!r}'s manifest would pass the bytes it may take")
            (staging / _MANIFEST_FILE).write_text(text)
            # made by one create each (a Path.touch is a failed utime first: about 5 us apiece on macOS, 2026-11-16)
            for marker in (_LOCK_FILE, _CACHED_FILE):
                os.close(os.open(staging / marker, os.O_WRONLY | os.O_CREAT, 0o666))
            if self._same_data_of is not None:
                # in the version's own directory before it takes its name: counted with its files, never inherited
                (staging / _SAME_DATA_FILE).write_text(self._same_data_of)
            # made and locked by one open; held from before the version has its name: no reader can keep it mapped
            # before the store can revoke it (nothing else knows the staging name, so the lock is never refused)
            revoker = os.open(staging / _REVOKE_FILE, os.O_RDONLY | os.O_CREAT, 0o666)
            fcntl.flock(revoker, fcntl.LOCK_EX | fcntl.LOCK_NB)
            staged = directory_files(staging)
            kept = {} if imported is None else self._kept_imported(manifest, imported)
            os.rename(staging, self._versions / name)
            with self._state:
                if revoker is not None:
                    self._revokers.held = with_entries(self._revokers.held, {name: revoker})
                    revoker = None
                # the publish's _pending until it is current, so no sweep retires it before it is recorded
                self._manifests = with_entries(self._manifests, {name: replace(manifest, file_bytes=len(text))})
                self._recorded_parts(part_dir, made)
                if imported is not None:
                    self._recorded_parts(imported, kept)
                self._held.add(self._versions / name, staged)
            done = True
        except SharedArrowFullError:
            self._refuse()
            log.warning(
                "shared Arrow version refused: it would pass the store's bytes",
                extra={"extra_data": {"version": name, "max_bytes": self._max_bytes}},
            )
            raise
        finally:
            if revoker is not None:
                os.close(revoker)
            if not done:
                # renamed into place on success, so only a failed write's staging is still here to remove
                remove_tree(staging, log=log, what="a failed version's staging directory")
                remove_tree(part_dir, log=log, what="a failed version's part files")
                if imported is not None:
                    remove_tree(imported, log=log, what="a failed version's part files named from its base")
            with self._state:
                self._staging = None

    @staticmethod
    def _kept_imported(manifest: _Manifest, imported: Path) -> dict[str, os.stat_result]:
        """of the files a version written before manifests was named by (:func:`_imported`), keep those the new
        version names, remove the rest.

        :param manifest: the new version's manifest
        :ptype manifest: _Manifest
        :param imported: the directory its base's files were named from
        :ptype imported: Path
        :return: each file kept, by name, as ``os.stat`` reads it
        :rtype: dict[str, os.stat_result]
        """
        named = {
            name
            for held in manifest.lines.values()
            for name, line in held.items()
            if _line_fields(line)[1] == imported.name
        }
        kept: dict[str, os.stat_result] = {}
        for entry in list(imported.iterdir()):
            if entry.name in named:
                kept[entry.name] = entry.stat()
            else:
                entry.unlink()
        if not kept:
            os.rmdir(imported)
        return kept


#: the pieces each result in pieces took, counted as it is claimed (:meth:`SharedArrowStore.reserve_pieces`)
_SLOT_PIECES = counter(
    "threetears_shared_arrow_slot_pieces",
    description="pieces the shared Arrow results claimed took, every result's together",
)


def _slot_of(name: str) -> str:
    """the owner a result's or a hand-off's directory belongs to (its slot, or its hand-off): its name, or its
    staging name's owner.

    :param name: the directory's name
    :ptype name: str
    :return: the slot or hand-off
    :rtype: str
    """
    if name.startswith(_STAGING_PREFIX):
        return name[len(_STAGING_PREFIX) :].rsplit("-", 1)[0]
    return name


@dataclass(frozen=True)
class JobContext:
    """what a pool's job is handed beside its own arguments.

    :ivar version: the version it reads, mapped; None for a job run with ``read=False``
    :ivar result: the slot it writes its result tables into; None for a job run with no ``result_bytes`` or
        ``result_pieces``
    :ivar tables: the tables it was handed (``tables=``), mapped read-only for the job's run; None for none
    """

    version: MappedVersion | None
    result: SegmentSlot | PiecedSlot | None
    tables: MappedTables | None = None


@dataclass(frozen=True)
class JobResult:
    """what a pool's job gave back.

    :ivar value: what the job returned (pickled back: keep it small)
    :ivar segment: the result tables it wrote, mapped here and the caller's to close; None when it wrote none or was
        given no slot
    :ivar cost: what the job cost its worker, measured there around its run (mapping its version and tables, the job,
        letting them go): CPU and wall seconds and the peak memory it reached
        (:class:`~threetears.core.process_workers.JobCost`). A job that raises carries it on its error
        (:func:`~threetears.core.process_workers.job_cost`)
    :ivar waited_seconds: the seconds the job waited for a worker of its own (its turn, :class:`_Turns`), from its ask
        to the turn given, measured in the calling process; 0 when a worker was free at once. WHY (reports' dev replay,
        2026-12-11): the writer's naming of its drops, about 0.12 s of work a 1,000 rows, waited 5-34 s an update
        behind reader answers, report-data builds and file rewrites on the pod's two shared workers (179 s of a 189 s
        opening load), and no number said so: :attr:`cost` is the worker's side alone
    """

    value: Any
    segment: MappedSegment | None
    cost: JobCost
    waited_seconds: float = 0.0


def private_bytes() -> int:
    """this process's private memory: its anonymous resident pages (Linux ``RssAnon``), never the shared files it
    maps; its peak resident memory where there is no ``/proc`` (a laptop, which counts mapped pages too). What a
    worker over a store is judged by (:class:`SharedArrowPool`'s ``private_bytes``): its resident memory counts every
    shared page it maps, the store's files among them, which are not its own and which replacing it frees nothing of.

    Read through this process's one status reader (:class:`_ProcessStatus`), so a read allocates nothing of size: a
    job's sampler (:class:`_PrivatePeak`) reads through here, the one name a pool's tests replace in a worker.

    :return: bytes
    :rtype: int
    """
    found: int | None = None
    try:
        status = _PROCESS_STATUS.get(None, _ProcessStatus)
    except OSError:
        # NOSILENT: no /proc: the peak below
        pass
    else:
        with status.lock:
            found = status.reader.private_bytes()
    if found is not None:
        return found
    peak = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    return peak if os.uname().sysname == "Darwin" else peak * 1024


#: the status file a Linux process reads its own private memory from (:func:`private_bytes`)
_STATUS_PATH: Final = "/proc/self/status"

#: how much of :data:`_STATUS_PATH` is read: only what comes before ``RssAnon`` matters, and that is the name (64
#: escaped bytes at most), a dozen ids and sizes, and the supplementary groups: about 600 bytes with a few groups
#: (the whole file is about 1.4 KiB; ``Cpus_allowed`` and ``Mems_allowed``, which grow with a big machine, come
#: after it). 4 KiB leaves room for about 300 groups; past that the text read finds it (:meth:`_StatusReader.private_bytes`)
_STATUS_BYTES: Final = 4096


class _StatusReader:
    """reads this process's ``RssAnon`` from :data:`_STATUS_PATH` again and again with nothing of size allocated on
    the Python heap per read: the file opened once (``os.open``, no Python buffer) and read into one small buffer
    made here, parsed where it lies (:func:`~threetears.core.process_memory.rss_anon_kib`).

    Why: :class:`_PrivatePeak` reads it every 20 ms on a thread while a job runs, and a worker made with
    ``trace_allocations=True`` counts a job's allocations with ``tracemalloc``, which traces every thread. A text-mode
    ``open`` makes a 131,072-byte read buffer on Python 3.14 (``io.DEFAULT_BUFFER_SIZE``) and its decoder 8 KiB more:
    an idle 0.2 s job reported 142,385 bytes allocated on a Linux test host, and on a loaded one a 147,606-byte job
    that took over 20 ms reported 213,548 against its test's 200,896 bound (``test_cut_updates``' night-size
    five-key change, 2026-12-08). Read this way, the same idle job reports 1,528 bytes, all but about 80 of them the
    job harness's own (``test_shared_arrow_private_peak``).

    :raises OSError: there is no :data:`_STATUS_PATH` (no ``/proc``)
    """

    __slots__ = ("_buffer", "_fd", "_whole")

    def __init__(self) -> None:
        self._fd: int | None = os.open(_STATUS_PATH, os.O_RDONLY | os.O_CLOEXEC)
        self._buffer = bytearray(_STATUS_BYTES)
        #: the buffer as a read writes into it: made once, so a read makes no view of its own
        self._whole = memoryview(self._buffer)

    def private_bytes(self) -> int | None:
        """the process's private memory now.

        :return: bytes; None when the file has no ``RssAnon`` (a kernel before 4.5)
        :rtype: int | None
        """
        if self._fd is None:
            raise ValueError("the status reader is closed")
        os.lseek(self._fd, 0, os.SEEK_SET)
        length = 0
        # one read returns the whole file (the kernel makes it whole and copies out what fits); a short one is read on
        while length < _STATUS_BYTES:
            got = os.readinto(self._fd, self._whole[length:] if length else self._whole)
            if got == 0:
                break
            length += got
        kib = rss_anon_kib(self._buffer, length)
        if kib is not None:
            return kib * 1024
        if length < _STATUS_BYTES:
            return None
        # past the buffer (hundreds of supplementary groups): the text read, which allocates, finds it
        with open(_STATUS_PATH) as status:
            for line in status:
                if line.startswith("RssAnon:"):
                    return int(line.split()[1]) * 1024
        return None

    def close(self) -> None:
        """close the file; again, nothing.

        :return: nothing
        :rtype: None
        """
        fd, self._fd = self._fd, None
        if fd is not None:
            self._whole.release()
            os.close(fd)


class _ProcessStatus:
    """this process's one :class:`_StatusReader`, made at its first read of its private memory (:func:`private_bytes`),
    and the lock every read takes: the reader's one buffer is read into by whichever thread asks (a job's sampler, the
    job, the worker after it).

    Why one a process rather than one a job's sampler (the v0.96.6 fold, 2026-12-08): the sampler's reads go through
    :func:`private_bytes`, the one name a pool's tests replace in a worker to make it read past its bound, and a read
    there allocates nothing of size (:class:`_StatusReader`'s why). Made by the first job's sampler before its meter
    starts, so no job counts the making. A forked child, whose ``/proc/self`` file is its parent's, makes its own
    (checked by pid on use, as :data:`_stopper` is).

    :raises OSError: there is no :data:`_STATUS_PATH` (no ``/proc``)
    """

    __slots__ = ("lock", "pid", "reader")

    def __init__(self) -> None:
        self.pid = os.getpid()
        self.reader = _StatusReader()
        self.lock = threading.Lock()


#: this process's status reader (:class:`_ProcessStatus`), made once a process
_PROCESS_STATUS: BuildOnce[None, _ProcessStatus] = BuildOnce(is_current=lambda status: status.pid == os.getpid())


#: how often a worker samples its private memory while a job runs (:class:`_PrivatePeak`), seconds
_PEAK_SAMPLE_SECONDS: Final = 0.02


class _PrivatePeak:
    """a job's peak private memory (:func:`private_bytes`), sampled on a thread of the worker while the job runs, so a
    worker is judged by the most it held during the job, never only by what it held after (its scratch let go by
    then, or a job's peak past the pool's bound unseen). Where there is no ``/proc`` the process's peak resident memory
    already is a peak, read once at the end.

    Why (0.96.2, cobalt prod 2026-12-01): the copy's apply worker was judged only after a job; one whole-table apply
    of lsf_projections (7.9M rows) reached 9.1 GiB of private memory within 30 s (per-second ``/proc`` sampling),
    against its 2 GiB bound, and the pod hit its 24 GiB limit before any judgment ran.

    Its samples allocate nothing of size on the Python heap (:func:`private_bytes` reads through the process's one
    :class:`_StatusReader`, made at the first job's start, before its meter), so a worker that traces what a job
    allocates does not count the sampler's reads as the job's: a text-mode read made 142,385 bytes of an idle 0.2 s
    job's figure on Linux.

    :param limit: the private bytes past which the job is said at WARNING as it crosses (once a job); None says none
    :ptype limit: int | None
    """

    def __init__(self, limit: int | None = None) -> None:
        self._limit = limit
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        #: written only by the sampling thread until it is joined (:meth:`peak`), then read; read first here, so the
        #: process's status reader is made before the job's meter starts
        self._seen = private_bytes()
        if os.path.exists(_STATUS_PATH):
            self._thread = threading.Thread(target=self._sample, name="private-peak", daemon=True)
            self._thread.start()

    def _sample(self) -> None:
        said = False
        while not self._stop.wait(_PEAK_SAMPLE_SECONDS):
            now = private_bytes()
            if now > self._seen:
                self._seen = now
            if not said and self._limit is not None and now > self._limit:
                said = True
                log.warning(
                    "a shared Arrow job's worker passed its private memory while the job runs",
                    extra={"extra_data": {"private_bytes": now, "limit": self._limit}},
                )

    def peak(self) -> int:
        """stop sampling: the most private memory seen, the end's own among it.

        :return: bytes
        :rtype: int
        """
        self.close()
        return max(self._seen, private_bytes())

    def close(self) -> None:
        """stop sampling, if :meth:`peak` has not (the job's run ended some other way); again, nothing.

        :return: nothing
        :rtype: None
        """
        self._stop.set()
        if self._thread is not None:
            self._thread.join()


#: how much more private memory a worker may hold after a job than after its last release in place (its first job's
#: end, before one) before it releases again (:func:`_release_private`), bytes: past it the release runs after the job
#: whatever its peak (:func:`_run_job`).
#:
#: Why (2026-12-06): the release ran only after a job whose peak passed its pool's bound (2 GiB for report computes),
#: so what a worker's jobs freed stayed resident. In a live load each compute worker grew from 383 MiB to 1.0-1.3 GiB
#: private, swinging 150-250 MiB a minute: by allocator 566-730 MiB glibc's main heap (an idle worker's 83 MiB),
#: pyarrow's pool 17-24 MiB, DuckDB's 65-172 MiB. Measured in a pool worker on Linux (``test_shared_arrow_worker_heap``:
#: 60 jobs each turning 50,000-200,000 mapped rows into Python rows, JSON text and pickles, tens of MiB, all freed but a
#: small kept answer): the main heap grew 18 -> 50-75 MiB with 1 MiB more in use, the rest (33-58 MiB) freed, held
#: and resident; one release put it back to 16-18 MiB. A release is a full collection and costs 40-390 ms on that
#: worker on a busy machine (gc most of it, ``malloc_trim`` 0.2-14 ms), 71 ms median on an M4 laptop
#: (2026-12-03), so it runs only once the worker grew past this mark: a point query frees little and pays nothing.
#: Growth, not glibc's free count (``mallinfo2``'s ``fordblks``): that count keeps chunks the trim already gave back
#: (19 MiB "free" with the heap resident at its base), so it would release after every job with nothing to give.
#: 16 MiB: under one compute's transients, over a point query's. Not handed back by this: Python's small-object
#: arenas (pymalloc, 1 MiB each), freed but each pinned by one live block (27 -> 84 arenas over 20 such jobs with live
#: bytes unchanged), which no call returns; their growth only moves the mark up with each release.
_HAND_BACK_PAST: Final = 16 << 20


class _Released:
    """what this worker held after its last release in place (:func:`_release_private`), or at its first job's end
    before one: the base :data:`_HAND_BACK_PAST` is counted from. Written only by :func:`_run_job`, which a worker runs
    one job at a time; None in the serving process and before a worker's first job ends.
    """

    def __init__(self) -> None:
        self.held: int | None = None
        #: the release in place running after a job's answer went back (:func:`_release_after_answer`); joined by the
        #: worker's next job before it starts, so ``held`` is only ever read once that thread wrote it. None for none
        self.releasing: threading.Thread | None = None


#: this worker's :class:`_Released`
_RELEASED = _Released()


def _release_after_answer() -> threading.Event:
    """start the release in place on a thread of this worker, so the job's value goes back without waiting for it
    (:func:`_run_job`); the worker's next job joins it first (:func:`_release_done`).

    WHY (hub broker, 2026-12-16): the release ran before the value went back, so every job past
    :data:`_HAND_BACK_PAST` answered after a full collection, Arrow's pool release and glibc's trim (40-390 ms
    measured when the release was added): the broker's 12 MB copy answered 2.5-6.1x its bare copy, and its loop timing
    test failed on every run since that commit. The worker is idle between a job's answer and its next job, so the
    release runs there; the next job waits only for what of it is left.

    :return: what the answer sets as it is pickled to be sent (:class:`_Answer`)
    :rtype: threading.Event
    """
    sent = threading.Event()
    released = threading.Thread(target=_released_meanwhile, args=(sent,), name="shared-arrow-release", daemon=True)
    _RELEASED.releasing = released
    released.start()
    return sent


#: the most the release in place waits for the job's answer to be sent (:class:`_Answer`) before it runs anyway: an
#: answer is a few small values (the job's tables go by the store), sent in microseconds; past this it was never sent
_ANSWER_SENT_WAIT_SECONDS: Final = 1.0

#: how long the release in place lets the worker's main thread run on once the answer is pickled, so the answer's bytes
#: are written to the pipe before the release takes the interpreter: a full collection holds it throughout
_AFTER_SENT_SECONDS: Final = 0.005


class _Answer(tuple[Any, ...]):
    """a job's answer as :func:`_run_job` returns it: a tuple that, as the worker pickles it to send it, tells the
    release in place waiting on it (:func:`_release_after_answer`) that the answer is on its way. The serving process
    gets a plain tuple."""

    sent: threading.Event | None = None

    def __reduce_ex__(self, protocol: object) -> tuple[type[tuple[Any, ...]], tuple[tuple[Any, ...]]]:
        """pickled as a plain tuple; the release waiting on it may start.

        :param protocol: the pickle protocol
        :ptype protocol: object
        :return: how a plain tuple of the same values is rebuilt
        :rtype: tuple[type[tuple[Any, ...]], tuple[tuple[Any, ...]]]
        """
        if self.sent is not None:
            self.sent.set()
        return tuple, (tuple(self),)


def _released_meanwhile(sent: threading.Event) -> None:
    """the thread :func:`_release_after_answer` runs: once the job's answer is pickled to be sent (:class:`_Answer`),
    the release in place, and what the worker holds after it.

    :param sent: set as the answer is pickled
    :ptype sent: threading.Event
    :return: nothing
    :rtype: None
    """
    if sent.wait(_ANSWER_SENT_WAIT_SECONDS):
        time.sleep(_AFTER_SENT_SECONDS)
    _RELEASED.held = _release_private()


def _release_done() -> None:
    """wait for a release in place still running after the last job's answer (:func:`_release_after_answer`), so a
    job never runs beside it and is never measured with it.

    :return: nothing
    :rtype: None
    """
    released, _RELEASED.releasing = _RELEASED.releasing, None
    if released is not None:
        released.join()


def _release_private() -> int:
    """hand back to the system what this worker freed and still holds, in place: Python's cycles collected, Arrow's
    default pool's unused pages released, and glibc's heap trimmed (``malloc_trim(0)``, where the C library has it);
    then what it holds after (:func:`private_bytes`). Run in a worker after a job that peaked past its pool's bound,
    before the pool judges it, and after a job that left it holding more than :data:`_HAND_BACK_PAST` over what it held
    after its last release (its why).

    Why (2026-12-03): a worker judged only by its peak had its pool replaced after every job that
    peaked, every back-fill step of a copy's start among them, and the fresh worker mapped the version again. A
    worker whose freed pages go back here holds no more than a fresh one, so it is kept; one that still holds past the
    bound after this is replaced as before. Where there is no ``/proc`` :func:`private_bytes` is the process's peak,
    which no release lowers, so such a worker is replaced as before.

    :return: the private bytes held after the release
    :rtype: int
    """
    gc.collect()
    if _ARROW_EXTRA is None:
        pa.default_memory_pool().release_unused()
    try:
        trim = ctypes.CDLL(None).malloc_trim
    except AttributeError, OSError:
        # NOSILENT: no glibc (macOS, musl): nothing to trim, and what is held is judged as it is
        trim = None
    if trim is not None:
        trim(0)
    return private_bytes()


def _run_job(
    root: str,
    version: str | None,
    slot: SegmentSlot | PiecedSlot | None,
    job: Callable[..., Any],
    args: tuple[Any, ...],
    handed: HandedTables | None = None,
    private_limit: int | None = None,
) -> tuple[Any, BaseException | None, int, int, int, tuple[int, int], PlainCost]:
    """a worker's job: ``job(context, *args)``, over the version leased for it, the tables handed to it, and with the
    slot reserved for it; measured around the whole run (:class:`~threetears.core.process_workers.JobMeter`).

    :param root: the store's directory
    :ptype root: str
    :param version: the version the serving process leased for the job; None for none
    :ptype version: str | None
    :param slot: the slot reserved for its result; None for none
    :ptype slot: SegmentSlot | PiecedSlot | None
    :param job: the job, a module function
    :ptype job: Callable[..., Any]
    :param args: its arguments after the context
    :ptype args: tuple[Any, ...]
    :param handed: the tables the serving process handed it; None for none
    :ptype handed: HandedTables | None
    :param private_limit: the pool's bound on a worker's private memory, said at WARNING as a job crosses it; None for
        none
    :ptype private_limit: int | None
    :return: its value; what it raised (None for nothing); this worker's peak private bytes while it ran
        (:class:`_PrivatePeak`); what it holds after a peak past ``private_limit`` is released in place
        (:func:`_release_private`), else the peak; its process id;
        whether its version was found kept, as (hits, misses) this job added (the serving process counts them); and
        what the run cost (:meth:`~threetears.core.process_workers.JobMeter.ended`), its error or not
    :rtype: tuple[Any, BaseException | None, int, int, int, tuple[int, int], PlainCost]
    """
    value: Any = None
    error: BaseException | None = None
    # the last job's release in place, if it is still running, ends before this job starts (_release_after_answer)
    _release_done()
    sent: threading.Event | None = None
    hits, misses = _KEPT_VERSIONS.counts()
    watch = _PrivatePeak(private_limit)
    try:
        # the report's job mark outside the meter: its two resident reads are text reads of /proc (a 131,072-byte
        # buffer each on Python 3.14), the worker's report, not the job's cost (the v0.96.6 fold put it inside, and an
        # instant traced job reported 142,892 bytes allocated)
        with job_running(job_name(job)):
            # after the sampler starts, so its reading of the start (the process's status reader made) is not the
            # job's; its samples' CPU is (tens of microseconds every 20 ms)
            meter = JobMeter()
            try:
                with contextlib.ExitStack() as held:
                    tables = None if handed is None else held.enter_context(handed.mapped())
                    mapped = None if version is None else held.enter_context(read_version(root, version))
                    value = job(JobContext(version=mapped, result=slot, tables=tables), *args)
            except Exception as exc:  # prawduct:allow prawduct/broad-except -- sent back and raised in the serving process, which handles it as the job's own failure
                # the error is kept past this block (``error``, returned): its frames are let go first, so the job's
                # locals -- the tables it mapped, its result's pieces, its hand-off -- go as it fails, never at a later
                # collection. WHY (reports' dev pods, 2026-12-14): kept with its traceback, ``error`` is a cycle (this
                # frame -> error -> traceback -> this frame) holding every frame of the failed job, which only a full
                # collection frees. A change's apply refused for room (``SharedArrowFullError``) kept 93 files the
                # store had deleted mapped in the apply worker, 1,632,870,400 bytes of result pieces and 95,125,504
                # of hand-off, until its next attempt: the store's count did not see them, the memory-backed volume
                # did (9,939,296,256 bytes against its 10,737,418,240-byte limit), and each retry (about every 68 s)
                # began with 1.7 GB less room than the store believed it had. Let go before it is logged too: a log
                # handler keeping the record would keep the traceback; where it was raised stays in the log as a note
                frames_released(exc)
                contain(exc, log=log, what="a shared Arrow job failed; raised in the serving process", level="warning")
                # proven to round trip, never only to pickle: one that cannot be rebuilt here breaks the whole pool
                error = sendable_error(exc)
            # before the release in place below: that is the worker's upkeep, not the job's cost
            cost = meter.ended()
        after_hits, after_misses = _KEPT_VERSIONS.counts()
        # the job's peak, sampled while it ran (_PrivatePeak's why)
        peak = watch.peak()
    finally:
        # whatever ended the run (past the job's own errors too), the sampler stops
        watch.close()
    # One past the bound has what it freed handed back in place first, and the pool judges the worker by what it holds
    # after that (_release_private's why); one under the bound is judged by its peak, which is under it, and has what it
    # freed handed back once it holds more than _HAND_BACK_PAST over what it held after its last release (its why). A
    # worker being replaced (no limit) is judged no more, and released no more
    holds = peak
    if private_limit is not None:
        if peak > private_limit:
            holds = _release_private()
            _RELEASED.held = holds
        else:
            now = private_bytes()
            if _RELEASED.held is None:
                _RELEASED.held = now
            elif now > _RELEASED.held + _HAND_BACK_PAST:
                # after the answer, never before it (_release_after_answer's why); the pool judges this job by its peak
                sent = _release_after_answer()
    answer = _Answer((value, error, peak, holds, os.getpid(), (after_hits - hits, after_misses - misses), cost))
    answer.sent = sent
    return answer


def _spawned() -> int:
    """a fresh worker's first task, which makes the pool start it before any job: its process id.

    :return: the process id
    :rtype: int
    """
    return os.getpid()


#: the most a pool's workers take to start, each through its initializer, and answer a trivial job, seconds
#: (:meth:`SharedArrowPool._started_generation`): past it the start fails and the next need starts another. A worker
#: forked by the preloaded fork server starts in 13-147 ms on an M4 laptop (2026-12-03), the hub's two with their
#: imports in 2.5 s on a busy one, so a minute is a start that is broken, not slow (the hub's own start bound)
_START_SECONDS: Final = 60.0

#: this worker's end of the pipe whose close tells its pool it ended (:meth:`SharedArrowPool._watch`): kept for the
#: worker's life, set once as it starts (:func:`_worker_start`); never set in the serving process
_LIFELINE: BuildOnce[None, multiprocessing.connection.Connection] = BuildOnce()

#: what a worker writes on its lifeline as it exits as asked (:func:`_say_goodbye`), before the pipe's end-of-file:
#: an end with it is an exit, an end without it a death (:meth:`SharedArrowPool._watch`)
_GOODBYE: Final = b"goodbye"


def _say_goodbye(lifeline: multiprocessing.connection.Connection) -> None:
    """a worker's last word on its lifeline, as its process exits by its own exit path: registered with ``atexit``
    as the worker starts (:func:`_worker_start`).

    Why ``atexit``, verified against CPython 3.14.9: a worker forked by the fork server (every pool's: the context is
    :func:`~threetears.core.processes.start_worker_server`'s) runs its process from
    ``multiprocessing.forkserver.main``'s child branch, which clears the server's ``atexit`` functions before the
    worker runs and calls ``atexit._run_exitfuncs()`` in its ``finally``, then ``os._exit``. So this runs once the
    executor's ``_process_worker`` returned, which it does on its stop sentinel (``None``), and never for a process
    that is killed (``SIGKILL``, the kernel's out-of-memory kill), dies of a signal (a crash in native code, an
    abort), or calls ``os._exit`` itself (:func:`~threetears.core.processes.exit_with_parent`): those end with no
    goodbye, a death. A job's
    ``sys.exit`` or exception never ends the worker (``_process_worker`` sends every ``BaseException`` back as the
    job's), so it says nothing. The one end that says goodbye and is still abrupt to the executor is an exception
    escaping ``_process_worker`` between jobs (a call item that does not unpickle): it holds no read lock then (the
    queue unpickles after releasing it), and the executor hears the death and fails the pool itself; before close
    the watch takes any end of the current generation for a death anyway (:meth:`SharedArrowPool._watch`).

    One write of a few bytes on a pipe is atomic, and the pool reads it before the end-of-file that follows it. A pool
    that stopped listening (its watch over after a death, or the serving process gone) makes the write fail: nothing
    is left to tell.

    :param lifeline: the worker's end of its lifeline
    :ptype lifeline: multiprocessing.connection.Connection
    :return: nothing
    :rtype: None
    """
    try:
        lifeline.send_bytes(_GOODBYE)
    except OSError:  # NOSILENT: the pool's end is closed (its watch ended, or the serving process died): no one hears
        return


def _worker_start(
    serving: int,
    initializer: Callable[..., object] | None,
    initargs: tuple[Any, ...],
    process_name: str | None = None,
    together: Any = None,
    lifelines: tuple[multiprocessing.connection.Connection, ...] = (),
    role: str = "worker",
    report_seconds: float = REPORT_SECONDS,
    trace_allocations: bool = False,
) -> None:
    """a pool worker's start: it exits when the serving process dies (its parent is the fork server, which outlives
    a killed serving process while any worker lives), names itself, reports its memory under its pool's role
    (:func:`~threetears.core.process_memory.start_memory_report`), traces its jobs' allocations where the pool asks
    (:func:`~threetears.core.process_workers.trace_job_allocations`), runs the pool's own initializer, then waits for
    the rest of its generation and keeps one lifeline of its own; last, it freezes what it holds out of the collector
    (:func:`~threetears.core.processes.freeze_start_heap`).

    Waiting at ``together`` (a barrier of the generation's workers) holds every worker in its start until all are
    up, so no worker answers a job before the last is forked: the executor forks a process per submission while none
    is idle, and the generation's first jobs then fork every worker. Its place at the barrier, one per worker, picks
    the lifeline it keeps; it closes the others, so the pool hears each worker's end alone, as its pipe's end-of-file.
    A worker that exits as asked says goodbye on it first (:func:`_say_goodbye`), so the pool tells an exit from a
    death.

    :param serving: the serving process's pid
    :ptype serving: int
    :param initializer: the pool's initializer; None for none
    :ptype initializer: Callable[..., object] | None
    :param initargs: its arguments
    :ptype initargs: tuple[Any, ...]
    :param process_name: the name the worker gives itself (:func:`~threetears.core.processes.name_process`); None
        to keep the fork server's
    :ptype process_name: str | None
    :param together: the generation's barrier (``multiprocessing`` ``Barrier`` of its workers); None for none
    :ptype together: Any
    :param lifelines: the write ends of the generation's pipes, one per worker
    :ptype lifelines: tuple[multiprocessing.connection.Connection, ...]
    :param role: the role its memory report is labelled by: its pool's (a bounded label, never a pid)
    :ptype role: str
    :param report_seconds: seconds between its memory reports
    :ptype report_seconds: float
    :param trace_allocations: trace what each job allocates (a test's pool)
    :ptype trace_allocations: bool
    :return: nothing
    :rtype: None
    """
    exit_with_parent(serving=serving)
    if process_name is not None:
        name_process(process_name)
    start_memory_report(role, report_seconds=report_seconds)
    if trace_allocations:
        trace_job_allocations()
    if initializer is not None:
        initializer(*initargs)
    if together is not None:
        place = together.wait(_START_SECONDS)
        for at, lifeline in enumerate(lifelines):
            if at != place:
                lifeline.close()
        kept = _LIFELINE.get(None, lambda: lifelines[place])
        atexit.register(_say_goodbye, kept)
    # last, after the initializer: the release in place after a job (_release_private) then walks only what jobs made,
    # never the start heap (115-146 ms a release on a hub broker worker's 755,000 objects; freeze_start_heap's why)
    freeze_start_heap()


def _said_goodbye(reader: multiprocessing.connection.Connection) -> bool:
    """whether a lifeline that ended said goodbye first (:func:`_say_goodbye`): its worker exited as asked. Called once
    the pipe is ready to read: it holds the goodbye (one atomic write, its end-of-file after it), or its end alone.

    :param reader: the lifeline's read end, ready
    :ptype reader: multiprocessing.connection.Connection
    :return: whether it said goodbye
    :rtype: bool
    """
    try:
        return reader.recv_bytes() == _GOODBYE
    except EOFError:  # NOSILENT: the end with no goodbye is the answer: the worker died
        return False


class JobKind(enum.StrEnum):
    """what a pool's background job (one not a reader's) is, for its turn at a worker: an ordinary job ahead of every
    whole rewrite's job waiting, first come first served within each. Set for everything submitted under
    :func:`job_kind`; a job submitted outside it is ordinary, and a reader's job (``run(..., reader=True)``) goes ahead
    of both whatever its kind.

    **Why.** After a reset, a copy's whole rewrite of its file cuts and the live loads shared the pod's two workers,
    first come first served: the rewrite finished 4 of about 21 sets in 26 minutes under load (316.7 s alone) while the
    loads queued behind its jobs. Its jobs now wait while any ordinary job waits; a job already running is never
    stopped, no worker is held back for either (with no ordinary job waiting, every worker serves the rewrite), and
    no worker or memory is added.
    """

    #: a pass, a build, a live load's job: the default
    BACKGROUND = "background"
    #: one job of a whole rewrite (a reset's rewrite of every file cut): served once no reader or ordinary job waits
    REWRITE = "rewrite"


#: the kind every job submitted now is given (:meth:`SharedArrowPool.run` reads it as the job asks for its turn).
#: A context variable, so it travels as the code submitting does: an asyncio task copies its creator's context as it
#: is made (``create_task``, ``ensure_future``, ``gather`` of coroutines, a ``TaskGroup``), ``asyncio.to_thread`` and
#: ``asyncio.run`` from a thread copy the calling thread's, and ``loop.run_in_executor`` copies none (a job submitted
#: from such a thread is ordinary unless it sets the kind there itself)
_JOB_KIND: Final[contextvars.ContextVar[JobKind]] = contextvars.ContextVar(
    "threetears_shared_arrow_job_kind", default=JobKind.BACKGROUND
)

#: the waiting-turn label of a reader's job, beside each :class:`JobKind`'s value
_READER: Final = "reader"

#: jobs waiting for a worker, by the queue they wait in: ``reader``, then each :class:`JobKind` (served in that order)
_JOBS_WAITING = gauge(
    "threetears_shared_arrow_jobs_waiting",
    description="shared Arrow jobs waiting for a worker of their own, by kind: reader, background, rewrite",
    label_names=("pool", "kind"),
)


@contextlib.contextmanager
def job_kind(kind: JobKind) -> Iterator[None]:
    """give every pool job submitted under this block ``kind`` (:class:`JobKind`): the code inside awaits
    :meth:`SharedArrowPool.run`, directly or through what calls it (3tears' moved-keys and moved-rows jobs among
    them), or starts the tasks that do. The kind before is back on exit.

    :param kind: the kind
    :ptype kind: JobKind
    :return: a context manager
    :rtype: Iterator[None]
    """
    token = _JOB_KIND.set(kind)
    try:
        yield
    finally:
        _JOB_KIND.reset(token)


@dataclass(frozen=True, slots=True)
class _Turn:
    """one job's turn at a worker (:meth:`_Turns.ask`): what it waits on, and where it waits.

    :ivar future: done once a worker is the job's
    :ivar label: the queue it waits in: ``reader`` or a :class:`JobKind`'s value
    :ivar ticket: its place in that queue, oldest lowest; -1 for a turn given at once
    """

    future: Future[None]
    label: str
    ticket: int


class _Turns:
    """a pool's workers handed out one job at a time: a reader's job takes the next free worker ahead of every
    background job waiting, an ordinary background job ahead of every whole rewrite's (:class:`JobKind`), first come
    first served within each. Thread-safe: jobs ask from any thread or loop, and a turn comes back from the executor's
    thread as its job ends.

    A job is given to the executor only once it has a worker of its own: an executor queues what it is given in
    submission order, so a reader given to it behind a run of background jobs waited for all of them (reports
    worklist 2026-11-02: a client's first read queued behind the passes). A turn given is never taken back: a job
    running keeps its worker until it ends, whatever arrives meanwhile.

    Each queue is a :class:`~threetears.core.frozen_state.SortedMap` of turns by ticket (the order they asked in),
    replaced whole under the lock as a turn joins or leaves: the oldest is first, a turn whose caller stopped waiting
    is taken out by its ticket, each at log n however many wait, so each queue's length is its waiting jobs
    (:meth:`waiting`).

    :param workers: the turns there are
    :ptype workers: int
    :param name: the pool's name in its metrics (``pool``)
    :ptype name: str
    """

    def __init__(self, workers: int, name: str) -> None:
        self._free = workers
        self._lock = threading.Lock()
        #: the tickets handed out: the next turn to wait takes this one
        self._asked = 0
        empty: SortedMap[int, Future[None]] = sorted_map()
        #: each queue by its label, in the order a free turn is offered: readers, ordinary jobs, a rewrite's
        self._waiting: Mapping[str, SortedMap[int, Future[None]]] = frozen(
            (label, empty) for label in (_READER, *(kind.value for kind in JobKind))
        )
        self._gauges: Mapping[str, Any] = frozen(
            (label, _JOBS_WAITING.labels(pool=name, kind=label)) for label in self._waiting
        )

    def ask(self, reader: bool, kind: JobKind = JobKind.BACKGROUND) -> _Turn:
        """a turn: its future done once a worker is the job's. A caller that stops waiting withdraws it
        (:meth:`withdraw`), and gives it back if it was given meanwhile (:meth:`give_back`).

        :param reader: whether the job is a reader's (ahead of every kind)
        :ptype reader: bool
        :param kind: a background job's kind; read only when ``reader`` is False
        :ptype kind: JobKind
        :return: the turn
        :rtype: _Turn
        """
        future: Future[None] = Future()
        label = _READER if reader else kind.value
        with self._lock:
            if self._free > 0:
                self._free -= 1
                turn = _Turn(future=future, label=label, ticket=-1)
                given = future.set_running_or_notify_cancel()
            else:
                turn = _Turn(future=future, label=label, ticket=self._asked)
                self._asked += 1
                queue = self._waiting[label].set(turn.ticket, future)
                self._waiting = with_entry(self._waiting, label, queue)
                self._gauges[label].set(len(queue))
                given = False
        if given:
            future.set_result(None)
        return turn

    def withdraw(self, turn: _Turn) -> bool:
        """a turn whose caller stopped waiting: cancelled and out of its queue, unless it was given meanwhile.

        :param turn: the turn (:meth:`ask`)
        :ptype turn: _Turn
        :return: whether it was withdrawn; False when it was given, and so is the caller's to give back
        :rtype: bool
        """
        with self._lock:
            withdrawn = turn.future.cancel()
            queue = self._waiting[turn.label]
            if withdrawn and turn.ticket in queue:
                queue = queue.unset(turn.ticket)
                self._waiting = with_entry(self._waiting, turn.label, queue)
                self._gauges[turn.label].set(len(queue))
        return withdrawn

    def give_back(self) -> None:
        """a job done with its worker: the turn goes to the first reader waiting, else the first ordinary background
        job, else the first of a rewrite's jobs, else back to the free ones. A turn whose caller stopped waiting is
        passed over.

        :return: nothing
        :rtype: None
        """
        given: Future[None] | None = None
        with self._lock:
            for label, queue in self._waiting.items():
                left = queue
                while left and given is None:
                    ticket, future = next(iter(left.items()))
                    left = left.unset(ticket)
                    if future.set_running_or_notify_cancel():
                        given = future
                if left is not queue:
                    self._waiting = with_entry(self._waiting, label, left)
                    self._gauges[label].set(len(left))
            if given is None:
                self._free += 1
        if given is not None:
            given.set_result(None)

    def waiting(self) -> dict[str, int]:
        """the jobs waiting for a worker, by queue: ``reader``, then each :class:`JobKind`'s value.

        :return: label -> jobs waiting
        :rtype: dict[str, int]
        """
        with self._lock:
            held = self._waiting
        return {label: len(queue) for label, queue in held.items()}


class _Run:
    """one run's lease, hand-off and slot, each released exactly once whichever way the run ends: the lease and the
    hand-off when the worker is done with them (its job returned or raised, or the worker died), the slot claimed by
    the caller or discarded once the worker is done with it (the job failed, the caller stopped waiting, the worker
    died).

    :param store: the store
    :ptype store: SharedArrowStore
    :param lease: the version's lease; None for none
    :ptype lease: SharedLease | None
    """

    def __init__(self, store: SharedArrowStore, lease: SharedLease | None) -> None:
        self._store = store
        self._lease = lease
        self.slot: SegmentSlot | PiecedSlot | None = None
        self.handed: HandedTables | None = None

    def worker_done(self, _: Future[Any]) -> None:
        """the worker is done with the version and the tables it was handed: the lease and the hand-off go. Run as
        the job's future's callback, on the executor's thread, whichever way the job ended.

        :return: nothing
        :rtype: None
        """
        if self._lease is not None:
            self._lease.release()
        handed = self.handed
        if handed is not None:
            try:
                self._store.release(handed)
            except Exception as exc:  # noqa: BLE001 -- a callback has no caller to raise to; contained, so it is counted
                contain(exc, log=log, what="a shared Arrow hand-off could not be released")

    def abandon(self, future: Future[Any]) -> None:
        """nobody will claim the slot: discarded once the worker is done with it (now, when it already is).

        :param future: the job's future
        :ptype future: Future[Any]
        :return: nothing
        :rtype: None
        """
        slot = self.slot
        if slot is not None:
            future.add_done_callback(lambda _: self._discard(slot))

    def _discard(self, slot: SegmentSlot | PiecedSlot) -> None:
        """discard ``slot``, logging a failure: it runs as a future's callback, where a raise would reach no caller.

        :param slot: the slot
        :ptype slot: SegmentSlot | PiecedSlot
        :return: nothing
        :rtype: None
        """
        try:
            self._store.discard(slot)
        except Exception as exc:  # noqa: BLE001 -- a callback has no caller to raise to; contained, so it is counted
            contain(exc, log=log, what="a shared Arrow result could not be discarded")

    def release_all(self) -> None:
        """release what was taken, the job never submitted.

        :return: nothing
        :rtype: None
        """
        if self._lease is not None:
            self._lease.release()
        if self.handed is not None:
            self._store.release(self.handed)
        if self.slot is not None:
            self._store.discard(self.slot)


def _off_loop(work: Callable[..., object], *args: Any, what: str) -> None:
    """run ``work(*args)`` on a thread, never the event loop this is called on, and log what it raises.

    :param work: the blocking work (a discard sweeps the directory; a close removes files)
    :ptype work: Callable[..., object]
    :param args: its arguments
    :ptype args: Any
    :param what: what failed, for the log
    :ptype what: str
    :return: nothing
    :rtype: None
    """
    running = asyncio.get_running_loop().run_in_executor(None, work, *args)
    running.add_done_callback(functools.partial(_said_if_failed, what=what))


def _said_if_failed(done: asyncio.Future[Any], *, what: str) -> None:
    """contain what a thread's work raised, so a failure is logged and counted, not left to a warning at collection.

    :param done: the work's future, done
    :ptype done: asyncio.Future[Any]
    :param what: what failed
    :ptype what: str
    :return: nothing
    :rtype: None
    """
    failed = None if done.cancelled() else done.exception()
    if isinstance(failed, Exception):
        contain(failed, log=log, what=what)


def _let_go_if_made(done: asyncio.Future[Any], *, let_go: Callable[[Any], object] | None, what: str) -> None:
    """a store call whose caller stopped waiting, done on its thread: a failure is logged and counted
    (:func:`_said_if_failed`), and what it made (a slot, a result, a hand-off, a lease) is let go on a thread
    (``let_go``), as a cancelled claim's result is (:func:`_close_claimed`). Nothing is let go for a call that made
    nothing (a claim of a slot its worker left empty answers None).

    :param done: the call's future, done
    :ptype done: asyncio.Future[Any]
    :param let_go: what lets go of what it made (blocking); None for a call that makes nothing
    :ptype let_go: Callable[[Any], object] | None
    :param what: what failed, for the log
    :ptype what: str
    :return: nothing
    :rtype: None
    """
    _said_if_failed(done, what=what)
    made = None if done.cancelled() or done.exception() is not None else done.result()
    if let_go is not None and made is not None:
        _off_loop(let_go, made, what=f"{what}: what it made could not be let go")


def _closed_if_claimed(segment: MappedSegment | None) -> None:
    """close a claim's result, if it mapped one (:meth:`SharedArrowStore.aclaim`'s let-go when its caller is gone).

    :param segment: the result; None when its worker wrote nothing
    :ptype segment: MappedSegment | None
    :return: nothing
    :rtype: None
    """
    if segment is not None:
        segment.close()


async def _off_loop_awaited[T](work: Callable[[], T], *, what: str, let_go: Callable[[T], object] | None = None) -> T:
    """``work()`` (a blocking store call) on a thread, awaited: the loop runs while it sweeps, maps, writes or removes
    the store's files. The one body of every awaitable store call (:meth:`SharedLease.arelease`,
    :meth:`MappedSegment.aclose`, :meth:`SharedArrowStore.areserve` and its kin): each is its blocking twin run here,
    the same arguments, the same answer, the same error raised.

    A caller cancelled while it runs leaves it to finish on its thread (a thread cannot be stopped, and a store call
    stopped half way would leave its bookkeeping half done); its failure is then logged and counted, and what it made
    is let go (``let_go``), so a cancel never leaves a slot reserved, a result mapped, a hand-off or a version held for
    nobody until the process ends.

    WHY here (2026-12-11, the owner's ruling): a consumer's serving process may await IO but may not hand work to a
    thread itself (reports' rule; its enforcement counts each ``asyncio.to_thread`` of a store call as a breach). The
    hand-off to a thread is the store's, as the pool's own claim (:meth:`SharedArrowPool.run`) and the let-gos
    (:meth:`SharedLease.arelease`, :meth:`MappedSegment.aclose`) already ran it.

    :param work: the blocking call, its arguments bound
    :ptype work: Callable[[], T]
    :param what: what failed, for the log, when the caller is gone
    :ptype what: str
    :param let_go: what lets go of what ``work`` made, when its caller is gone; None for a call that makes nothing
    :ptype let_go: Callable[[T], object] | None
    :return: what ``work`` answers
    :rtype: T
    """
    running = asyncio.ensure_future(asyncio.to_thread(work))
    try:
        made = await asyncio.shield(running)
    except asyncio.CancelledError:
        running.add_done_callback(functools.partial(_let_go_if_made, let_go=let_go, what=what))
        raise
    finally:
        # it holds the call's error, which raises through this frame: let go, or the two are a cycle only a full
        # collection frees (SharedArrowPool.run's let-go)
        del running
    return made


def _abandon_submitted(submitting: asyncio.Future[Any]) -> None:
    """a submission whose caller stopped waiting: once it is done, its slot is discarded when its worker is done.

    :param submitting: the submission, done
    :ptype submitting: asyncio.Future[tuple[_Run, Future[Any], ProcessPoolExecutor]]
    :return: nothing
    :rtype: None
    """
    if not submitting.cancelled() and submitting.exception() is None:
        run, future, _ = submitting.result()
        # a discard sweeps the directory: on a thread, never the event loop this is called on
        _off_loop(run.abandon, future, what="an abandoned shared Arrow result could not be discarded")


async def _abandoned(run: _Run, future: Future[Any]) -> None:
    """a run nobody claims (its job raised, its worker died, or its caller stopped waiting): its slot discarded.

    A job already done -- it raised, or its worker died -- has its slot discarded before :meth:`SharedArrowPool.run`
    raises, on a thread (a discard sweeps the directory). Left to a thread nobody waited on, the caller's next job
    raced it: a copy's apply lane gives a change whose worker died to a fresh one at once, and that job's hand-off
    found the dead job's piece still reserved -- the whole 1 GiB store, before pieces were sized to their change -- and
    was refused ("no room for a 71707-byte hand-off in 1073741824 bytes", 4 of 25 runs of the lane's second-death
    test, 2026-11-25). A job still running (its caller cancelled) has its slot discarded once its worker is done, and a
    caller cancelled while the discard runs leaves it to finish on its thread.

    :param run: the run
    :ptype run: _Run
    :param future: the job's future
    :ptype future: Future[Any]
    :return: nothing
    :rtype: None
    """
    what = "a failed shared Arrow job's result could not be discarded"
    if not future.done():
        _off_loop(run.abandon, future, what=what)
        return
    discarding = asyncio.ensure_future(asyncio.to_thread(run.abandon, future))
    try:
        await asyncio.shield(discarding)
    except asyncio.CancelledError:
        discarding.add_done_callback(functools.partial(_said_if_failed, what=what))
        raise
    except Exception as exc:  # noqa: BLE001 -- the job's own error is what its caller hears; contained, so it is counted
        contain(exc, log=log, what=what)
    finally:
        # it holds the discard's error, whose traceback holds this frame: let go, or the two are a cycle
        # (SharedArrowPool.run's let-go)
        del discarding


def _close_claimed(claiming: asyncio.Future[Any]) -> None:
    """a claim whose caller stopped waiting: once it is done, the result it mapped is closed (its files go).

    :param claiming: the claim, done
    :ptype claiming: asyncio.Future[MappedSegment | None]
    :return: nothing
    :rtype: None
    """
    if not claiming.cancelled() and claiming.exception() is None:
        segment = claiming.result()
        if segment is not None:
            # closing removes its files: on a thread, never the event loop this is called on
            _off_loop(segment.close, what="an abandoned claimed shared Arrow result could not be closed")


#: a pool's worker generations begun, ready and failed (:meth:`SharedArrowPool._start_generation`), the first one
#: included; ready minus begun minus failed is the start in flight (at most one a pool)
_STARTS_BEGUN = counter(
    "threetears_shared_arrow_worker_starts_begun",
    description="shared Arrow worker generations begun: a pool's first, and each replacing one past its bound or dead",
    label_names=("pool",),
)
_STARTS_READY = counter(
    "threetears_shared_arrow_worker_starts_ready",
    description="shared Arrow worker generations whose every worker answered a job, then made current",
    label_names=("pool",),
)
_STARTS_FAILED = counter(
    "threetears_shared_arrow_worker_starts_failed",
    description="shared Arrow worker generations that did not start; the next need begins another",
    label_names=("pool",),
)
#: seconds from a generation's start to its every worker having answered a job (the old generation served meanwhile)
_START_READY_SECONDS = histogram(
    "threetears_shared_arrow_worker_start_seconds",
    description="seconds a shared Arrow worker generation took to start, every worker answering a job",
    label_names=("pool",),
)
#: jobs that waited for a generation's start: no usable worker at all (a pool's first job, or every worker dead).
#: A worker past its bound keeps serving while its replacement starts, so that case adds none
_JOBS_WAITED_FOR_START = counter(
    "threetears_shared_arrow_jobs_waited_for_start",
    description="shared Arrow jobs that waited for workers to start because no usable worker was left",
    label_names=("pool",),
)


class SharedArrowPool:
    """long-lived worker processes running jobs over a store's versions and handing results back through it.

    A job is a module function ``job(context: JobContext, *args)`` whose return value pickles back to the serving
    process (keep it small: tables go back through ``context.result``). A worker whose private memory passes
    ``private_bytes`` while a job runs hands what it freed back in place after the job (:func:`_release_private`);
    one still past the bound then has its pool replaced: a fresh generation of workers starts on a thread at once,
    the old one keeps taking jobs until every new worker has answered one, then the new one takes over and the old
    one finishes what it was given and goes. A pool whose worker died is unusable (the executor fails it whole), so
    its replacement starts as the death is heard, and only jobs that arrive before it is ready wait for it.

    Every worker, the first and every replacement, is forked by the fork server, which the pool starts as it is made
    (:func:`~threetears.core.processes.start_worker_server`): make the pool as the pod starts, or on a thread, since
    the server's own start, once per process, is the one ``fork_exec`` of the serving process left. Each worker exits
    when the process that made the pool dies. At most ``workers`` jobs are given to the workers at once; the rest wait
    their turn, a reader's job (``run(..., reader=True)``) ahead of every background job, an ordinary one ahead of every
    whole rewrite's (:class:`JobKind`, set by :func:`job_kind`), first come first served within each; how many wait of
    each is :attr:`waiting`.

    :param store: the store
    :ptype store: SharedArrowStore
    :param workers: the processes, side by side
    :ptype workers: int
    :param private_bytes: a worker holding more private memory than this after a job, once what it freed is handed
        back in place, is replaced
    :ptype private_bytes: int
    :param name: what the pool works, for its log
    :ptype name: str
    :param initializer: run once in each worker as it starts (to size its thread pools to its CPU share, say)
    :ptype initializer: Callable[..., object] | None
    :param initargs: the initializer's arguments
    :ptype initargs: tuple[Any, ...]
    :param preload: modules the fork server imports as it starts, so each worker it forks holds them already (the
        jobs' modules, and what they import); read only by a server not yet started in this process
    :ptype preload: Sequence[str]
    :param process_name: the name each worker gives itself as it starts, as ``ps`` and ``/proc/<pid>/comm`` say it
        on Linux (:func:`~threetears.core.processes.name_process`, cut to 15 bytes): every worker the fork server
        forks has its command line, so this tells this pool's workers from another's; None keeps the server's
    :ptype process_name: str | None
    :param trace_allocations: each worker traces what its jobs allocate
        (:attr:`~threetears.core.process_workers.JobCost.allocated_bytes`), from its start: a test's pool that bounds a
        job's memory, never production's (``tracemalloc``'s cost: :mod:`threetears.core.process_workers`)
    :ptype trace_allocations: bool
    :param memory_report_seconds: seconds between each worker's memory reports
        (:func:`~threetears.core.process_memory.start_memory_report`, labelled by ``process_name``, else ``name``)
    :ptype memory_report_seconds: float
    """

    def __init__(
        self,
        store: SharedArrowStore,
        *,
        workers: int,
        private_bytes: int,
        name: str,
        initializer: Callable[..., object] | None = None,
        initargs: tuple[Any, ...] = (),
        preload: Sequence[str] = (),
        process_name: str | None = None,
        trace_allocations: bool = False,
        memory_report_seconds: float = REPORT_SECONDS,
    ) -> None:
        if workers < 1:
            raise ValueError("a pool needs a worker")
        self._process_name = process_name
        self._trace_allocations = trace_allocations
        self._memory_report_seconds = memory_report_seconds
        self._store = store
        self._workers = workers
        self._private_bytes = private_bytes
        self._name = name
        self._initializer = initializer
        self._initargs = initargs
        #: the fork server every worker is forked by, started now: never mid-load by a pool's first job
        self._context = start_worker_server(preload)
        #: the process the workers work for: each exits once it is gone
        self._serving = os.getpid()
        self._turns = _Turns(workers, name)
        #: the generation jobs are given to; None before the first is ready, and after close
        self._pool: ProcessPoolExecutor | None = None
        #: the generation being started on its thread (:meth:`_start_generation`), as the future its waiters wait on
        #: and the thread :meth:`close` joins; None when none is: never more than one
        self._starting: Future[None] | None = None
        self._starter: threading.Thread | None = None
        #: the current generation once its replacement is begun, so a retried start counts it replaced once
        self._condemned: ProcessPoolExecutor | None = None
        self._closed = False
        #: held while a thread picks, starts, swaps or shuts a generation: never by the event loop
        self._lock = threading.Lock()
        #: the retired pools a thread is reaping, each once (:meth:`_retire`), the reaping threads :meth:`close`
        #: waits for, the pools whose worker's death was said, each once (:meth:`_broken`), and each pool's
        #: shutdown lock; a lock of their own, since the executor's thread takes it while holding the executor's
        #: lock, which :meth:`_submit` takes under ``_lock``
        self._reaping: FrozenWeakSet[ProcessPoolExecutor] = FrozenWeakSet()
        self._reapers: frozenset[threading.Thread] = frozenset()
        #: each generation's watch on its workers' lifelines (:meth:`_watch`), which :meth:`close` waits for too;
        #: replaced whole under ``_reaping_lock``
        self._watchers: frozenset[threading.Thread] = frozenset()
        self._dead: FrozenWeakSet[ProcessPoolExecutor] = FrozenWeakSet()
        #: one per pool, held across its waiting shutdown, so a retired pool's reaper (:meth:`_reap`) and
        #: :meth:`close` never shut one executor down at once: ``ProcessPoolExecutor.shutdown`` closes its result
        #: queue unlocked, and two at once close the same pipe twice -- ``OSError: [Errno 9] Bad file descriptor``
        #: at best, or another file that took the number in between. Per pool, so a retired pool finishing a long
        #: job holds up no other pool's shutdown. never taken under ``_lock``. These four are held weakly and replaced
        #: whole under ``_reaping_lock``.
        self._shutdown_locks: FrozenWeakKeys[ProcessPoolExecutor, threading.Lock] = FrozenWeakKeys()
        self._reaping_lock = threading.Lock()
        self._jobs = 0
        self._replaced = 0
        self._waited = 0
        self._kept_in_place = 0
        #: the last job's worker's peak private memory while it ran (:class:`_PrivatePeak`): a diagnostic
        self._last_private = 0
        #: the jobs given and not yet answered, and the bytes of their arguments that are bytes (pickled into the
        #: executor's queue as they go), held here while they are out: kept by :meth:`run` on the loop, read by the
        #: process's memory report (:meth:`_in_flight_size`). Tables handed over are in the store's shared memory, not
        #: counted here
        self._in_flight_jobs = 0
        self._in_flight_bytes = 0
        register_holder(self, f"shared_arrow_pool.{name}", SharedArrowPool._in_flight_size)

    def _in_flight_size(self) -> HolderSize:
        """the jobs out with workers: their bytes arguments' bytes, and how many.

        :return: its size
        :rtype: HolderSize
        """
        return HolderSize(nbytes=self._in_flight_bytes, count=self._in_flight_jobs)

    @property
    def jobs(self) -> int:
        """jobs finished: a diagnostic, also in :meth:`status`, written only by this object.

        :return: the count
        :rtype: int
        """
        return self._jobs

    @property
    def max_bytes(self) -> int:
        """the bound of the store its jobs' results are written into (:attr:`SharedArrowStore.max_bytes`): what a
        caller sizes a job's result growth by (:func:`result_grow_to`).

        :return: bytes
        :rtype: int
        """
        return self._store.max_bytes

    @property
    def last_private(self) -> int:
        """the last job's worker's peak private memory while the job ran (:class:`_PrivatePeak`): a diagnostic,
        written only by this object.

        :return: bytes; 0 before any job
        :rtype: int
        """
        return self._last_private

    @property
    def replaced(self) -> int:
        """pools replaced (a worker past its bound, or dead), each counted as its replacement begins, once however
        often that start is tried: a diagnostic, written only by this object.

        :return: the count
        :rtype: int
        """
        return self._replaced

    @property
    def replacing(self) -> bool:
        """whether a generation of workers is being started now (at most one is): a diagnostic.

        :return: whether one is
        :rtype: bool
        """
        return self._starting is not None

    @property
    def name(self) -> str:
        """the pool's name, as its metrics and threads carry it.

        :return: the name
        :rtype: str
        """
        return self._name

    @property
    def generation(self) -> ProcessPoolExecutor | None:
        """the generation jobs are given to now: None before the first is ready, and after close. Named so a test's
        hold (:class:`~threetears.core.testing.unheard_deaths.UnheardDeaths`) picks this pool's executor by identity,
        never another executor alive in the process.

        :return: its executor
        :rtype: ProcessPoolExecutor | None
        """
        return self._pool

    @property
    def waited_for_start(self) -> int:
        """jobs that waited for workers to start, having no usable worker at all (the first job, or every worker
        dead); a worker past its bound serves on while its replacement starts, so that adds none: a diagnostic.

        :return: the count
        :rtype: int
        """
        return self._waited

    @property
    def waiting(self) -> dict[str, int]:
        """jobs waiting for a worker of their own, by kind: ``reader``, then each :class:`JobKind`'s value
        (``background``, ``rewrite``), in the order a free worker serves them; the gauge
        ``threetears_shared_arrow_jobs_waiting`` says the same, labelled ``pool`` and ``kind``.

        :return: kind -> jobs waiting
        :rtype: dict[str, int]
        """
        return self._turns.waiting()

    @property
    def kept_in_place(self) -> int:
        """jobs whose worker peaked past its bound and was kept, what it freed handed back in place
        (:func:`_release_private`): a diagnostic, written only by this object.

        :return: the count
        :rtype: int
        """
        return self._kept_in_place

    async def run(
        self,
        job: Callable[..., Any],
        *args: Any,
        read: bool | str = True,
        result_bytes: int | None = None,
        tables: Mapping[str, Any] | None = None,
        tables_bytes: int | None = None,
        result_pieces: int | None = None,
        result_minimum: int | None = None,
        reader: bool = False,
        result_grow_to: int | None = None,
    ) -> JobResult:
        """run ``job(context, *args)`` in a worker, once one is free for it: a reader's job ahead of every background
        job waiting, an ordinary background job ahead of every whole rewrite's (submitted under
        ``job_kind(JobKind.REWRITE)``, :func:`job_kind`), first come first served within each.

        :param job: the job, a module function (pickled by name)
        :ptype job: Callable[..., Any]
        :param args: its arguments after the context (pickled)
        :ptype args: Any
        :param read: the version it reads: True for the one current when a worker is free for it, a name for that
            one, False for none
        :ptype read: bool | str
        :param result_bytes: the most its result tables may take, reserved for it; None for a job that writes none
            (or writes in pieces)
        :ptype result_bytes: int | None
        :param tables: tables to hand it (:meth:`SharedArrowStore.hand`), mapped read-only as ``context.tables``:
            written on a thread, never pickled; None for none
        :ptype tables: Mapping[str, Any] | None
        :param tables_bytes: the most the handed tables' files may take; None for their bytes and the file's own
        :ptype tables_bytes: int | None
        :param result_pieces: write its result in pieces of at most this many bytes
            (:meth:`SharedArrowStore.reserve_pieces`), in place of one slot of ``result_bytes``; None for none
        :ptype result_pieces: int | None
        :param result_minimum: the least room a piece is reserved at (``reserve_pieces``' ``minimum``)
        :ptype result_minimum: int | None
        :param result_grow_to: the most a piece may grow to for a file of its own (``reserve_pieces``' ``grow_to``);
            None for no growth
        :ptype result_grow_to: int | None
        :param reader: a reader's job (a page a client waits on), given the next free worker ahead of every background
            job (a pass, a build, a rewrite's) waiting, whatever :func:`job_kind` says
        :ptype reader: bool
        :return: its value, and its result tables mapped here (the caller closes them)
        :rtype: JobResult
        :raises LookupError: when nothing is published, or the version named is gone
        :raises SharedArrowFullError: when the store has no room for ``result_bytes``, a piece, or the handed tables
        :raises ValueError: when both ``result_bytes`` and ``result_pieces`` are named
        :raises Exception: what the job raised; ``BrokenProcessPool`` when its worker died (the pool is replaced).
            A pool whose worker died before the job was given to it (idle between jobs, or killed by another's job)
            refuses it, or, its process gone before the executor heard of it, is found dead: the job is given to its
            replacement, waiting for its start
        :raises RuntimeError: when the pool is closed
        """
        if result_bytes is not None and result_pieces is not None:
            raise ValueError("a job's result is one slot (result_bytes) or pieces (result_pieces), not both")
        # the arguments that are bytes, by their length alone (never walked): held while the job is out
        sent = sum(len(arg) for arg in args if isinstance(arg, bytes))
        self._in_flight_jobs += 1
        self._in_flight_bytes += sent
        try:
            pieces = None if result_pieces is None else (result_pieces, result_minimum, result_grow_to)
            # a worker of its own first, waited for off every thread: a caller that stops waiting gives its turn up, or
            # back once given
            # the kind as the job is submitted: this coroutine runs in its caller's task, so the caller's context
            # (job_kind's block, or the task it started inside one) is read here, before any thread hop
            # the wait for a turn, timed (JobResult.waited_seconds): two clock reads a job, no timer
            asked = time.monotonic()
            turn = self._turns.ask(reader, _JOB_KIND.get())
            try:
                await asyncio.wrap_future(turn.future)
            except asyncio.CancelledError:
                if not self._turns.withdraw(turn):
                    self._turns.give_back()
                raise
            waited = time.monotonic() - asked
            # leased, reserved and submitted on a thread: a lease waits on a sweep, and a job with no usable worker at
            # all waits there for a start. A caller that stops waiting meanwhile leaves the thread to finish; what it
            # took is let go then, and the turn given back when the job is done (:meth:`_submit`)
            submitting = asyncio.ensure_future(
                asyncio.to_thread(self._submit, read, result_bytes, job, args, tables, tables_bytes, pieces)
            )
            try:
                run, future, pool = await asyncio.shield(submitting)
            except asyncio.CancelledError:
                submitting.add_done_callback(_abandon_submitted)
                raise
            finally:
                # A future holds its error (its answer, a job's error), and that error raises through this frame:
                # each future this frame holds is let go once it is done with, or error -> traceback -> this frame ->
                # future -> error is a cycle only a full collection frees, holding every local of every frame in it
                # (the job's hand-off, its result's slot) until then. Reports' pods printed "BufferError: Existing
                # exports of data" finalizing such a cycle's pickled call (2026-12, frames_released's WHY)
                del submitting
            # handed over (in the store's shared memory now): the caller's rows are not held here while the job runs, so
            # a caller that lets its own go holds none of them (a copy's reload stages its whole table so,
            # ``copy_reload.ReloadLane``)
            del tables
            claimed = False
            try:
                # a dead worker's BrokenProcessPool is said, and its pool marked for replacing, by the future's own
                # callback (:meth:`_reap_if_broken`), before this await hears it
                value, error, private, held, worker, (hits, misses), plain = await asyncio.wrap_future(future)
                cost = JobCost.of_plain(plain)
                meter_job_cost(self._name, job, cost)
                self._jobs += 1
                self._last_private = private
                if hits:
                    HITS.labels(tier=_TIER, name=self._store.name).inc(hits)
                if misses:
                    MISSES.labels(tier=_TIER, name=self._store.name).inc(misses)
                if held > self._private_bytes:
                    log.info(
                        "shared Arrow worker past its private memory; its pool is replaced",
                        extra={
                            "extra_data": {
                                "pool": self._name,
                                "worker": worker,
                                "private_bytes": private,
                                "held_bytes": held,
                            }
                        },
                    )
                    # its replacement begun on a thread before this returns (``_lock`` is never the loop's), so the
                    # caller finds it counted; the caller's cancel leaves that to finish
                    condemning = asyncio.get_running_loop().run_in_executor(None, self._condemn, pool)
                    condemning.add_done_callback(
                        functools.partial(_said_if_failed, what="a shared Arrow worker's replacement could not begin")
                    )
                    try:
                        await asyncio.shield(condemning)
                    finally:
                        del condemning  # it holds its error (the let-go above)
                elif private > self._private_bytes:
                    # past its bound while the job ran, under it once what it freed went back: kept, its mapped version
                    # with it (_release_private's why)
                    log.info(
                        "shared Arrow worker past its private memory gave it back in place; it is kept",
                        extra={
                            "extra_data": {
                                "pool": self._name,
                                "worker": worker,
                                "private_bytes": private,
                                "held_bytes": held,
                            }
                        },
                    )
                    self._kept_in_place += 1
                if error is not None:
                    try:
                        raise with_job_cost(error, cost)
                    finally:
                        del error  # the let-go above; the future goes below
                segment = None
                if run.slot is not None:
                    # the claim maps the result on a thread; a caller that stops waiting meanwhile has it closed there
                    claiming = asyncio.ensure_future(asyncio.to_thread(self._store.claim, run.slot))
                    try:
                        segment = await asyncio.shield(claiming)
                    except asyncio.CancelledError:
                        claiming.add_done_callback(_close_claimed)
                        raise
                    finally:
                        del claiming  # it holds its error (the let-go above)
                claimed = True
                return JobResult(value=value, segment=segment, cost=cost, waited_seconds=waited)
            finally:
                if not claimed:
                    await _abandoned(run, future)
                del future  # it holds its answer, a job's error among it, or a dead worker's (the let-go above)
        finally:
            self._in_flight_jobs -= 1
            self._in_flight_bytes -= sent

    def _submit(
        self,
        read: bool | str,
        result_bytes: int | None,
        job: Callable[..., Any],
        args: tuple[Any, ...],
        tables: Mapping[str, Any] | None = None,
        tables_bytes: int | None = None,
        pieces: tuple[int, int | None, int | None] | None = None,
    ) -> tuple[
        _Run, Future[tuple[Any, BaseException | None, int, int, int, tuple[int, int], PlainCost]], ProcessPoolExecutor
    ]:
        """lease the version, hand the tables over, reserve the slot and submit the job to the current generation
        (:meth:`_given`); on a thread, the job's turn taken (:class:`_Turns`) and given back once the job is done, or
        now when it is never submitted.

        :param read: as :meth:`run`
        :ptype read: bool | str
        :param result_bytes: as :meth:`run`
        :ptype result_bytes: int | None
        :param job: the job
        :ptype job: Callable[..., Any]
        :param args: its arguments
        :ptype args: tuple[Any, ...]
        :param tables: as :meth:`run`
        :ptype tables: Mapping[str, Any] | None
        :param tables_bytes: as :meth:`run`
        :ptype tables_bytes: int | None
        :param pieces: ``result_pieces``, ``result_minimum`` and ``result_grow_to`` as :meth:`run`; None for no
            result in pieces
        :ptype pieces: tuple[int, int | None, int | None] | None
        :return: the run (its lease, hand-off and slot), the job's future (the lease and the handed tables are
            released when it is done), and the generation it was given to
        :rtype: tuple[_Run, Future[tuple[Any, BaseException | None, int, int, int, tuple[int, int], PlainCost]], ProcessPoolExecutor]
        """
        try:
            lease = None if read is False else self._store.lease(None if read is True else read)
            run = _Run(self._store, lease)
            try:
                if tables is not None:
                    run.handed = self._store.hand(tables, max_bytes=tables_bytes)
                if result_bytes is not None:
                    run.slot = self._store.reserve(result_bytes)
                elif pieces is not None:
                    run.slot = self._store.reserve_pieces(pieces[0], minimum=pieces[1], grow_to=pieces[2])
                given = functools.partial(
                    _run_job,
                    str(self._store.root),
                    None if lease is None else lease.version.name,
                    run.slot,
                    job,
                    args,
                    run.handed,
                )
                pool, future = self._given(given)
            except BaseException:
                run.release_all()
                raise
        except BaseException:
            self._turns.give_back()
            raise
        future.add_done_callback(run.worker_done)
        future.add_done_callback(self._job_done)
        future.add_done_callback(functools.partial(self._reap_if_broken, pool))
        return run, future, pool

    def _job_done(self, _: Future[Any]) -> None:
        """a job's future's callback: its worker is free, and its turn goes to the next job waiting
        (:meth:`_Turns.give_back`).

        :return: nothing
        :rtype: None
        """
        self._turns.give_back()

    def _given(self, given: Callable[..., Any]) -> tuple[ProcessPoolExecutor, Future[Any]]:
        """submit ``given`` to the current generation; with none usable (none yet, or its worker died), wait for the
        one starting (begun now if none is). On a thread.

        A worker past its bound leaves its generation current, and usable, until its replacement is ready
        (:meth:`_condemn`), so a job then never waits for a start. A generation whose worker died is unusable: the
        executor fails it whole (``_ExecutorManagerThread.terminate_broken`` marks it broken, fails every pending
        future with ``BrokenProcessPool`` and terminates its other workers), so a job then waits for the replacement,
        begun as the death was heard (:meth:`_watch`, :meth:`_reap`), for what is left of its start. A death not yet
        heard by any thread is found here, its processes checked before the job is given (:func:`a_worker_died`).

        :param given: the job (:func:`_run_job`), bound to every argument but its ``private_limit``
        :ptype given: Callable[..., Any]
        :return: the generation it was given to, and its future
        :rtype: tuple[ProcessPoolExecutor, Future[Any]]
        :raises BrokenProcessPool: when a fresh generation refused it too
        :raises RuntimeError: when the pool is closed
        :raises Exception: what the start of the generation it waited for raised
        """
        refused = False
        waited = False
        while True:
            with self._lock:
                if self._closed:
                    raise RuntimeError(f"the shared Arrow pool {self._name!r} is closed")
                pool = self._pool
                if pool is not None and not self._retired(pool) and a_worker_died(pool):
                    # dead, and not yet heard by the executor's thread or the watch (each wakes on its own schedule):
                    # the executor would take the job and then fail it whole with BrokenProcessPool, a job that never
                    # ran (CI 2026-12-08, a loaded host). Retired here instead, by the path a heard death takes, and
                    # the job waits for the replacement. A check of the processes' sentinels, never a wait; a worker
                    # that dies after it still fails the job given to it
                    self._broken(pool)
                if pool is not None and not self._retired(pool):
                    # a worker of a generation being replaced is judged no more: it goes once its replacement is up,
                    # what it holds with it. Judging it meant a release after every job (_release_private's full
                    # collection): 71 ms median a job (max 186) on such a worker on an M4 laptop, against 0.6 ms on a
                    # worker under its bound and 12 ms median for a job that waited for a fresh worker (2026-12-03)
                    limit = None if pool is self._condemned else self._private_bytes
                    try:
                        future = pool.submit(given, private_limit=limit)
                    except BrokenProcessPool:
                        # a worker died with none of our jobs pending on it -- idle between jobs, or killed by
                        # another's job before its future failed -- and the executor refuses every submission from
                        # now on. Nothing ran, so the job is given once more, to the replacement; its refusal reaches
                        # the caller
                        self._broken(pool)
                        if refused:
                            raise
                        refused = True
                    else:
                        if waited:
                            self._waited += 1
                            _JOBS_WAITED_FOR_START.labels(pool=self._name).inc()
                        return pool, future
                starting = self._replacement()
            waited = True
            try:
                starting.result()
            finally:
                # it holds a failed start's error, which raises through this frame: let go, or the two are a cycle
                # (SharedArrowPool.run's let-go)
                del starting

    def _retired(self, pool: ProcessPoolExecutor) -> bool:
        """whether ``pool`` is retired: broken (:meth:`_broken`), replaced, or failed at its start.

        :param pool: the generation
        :ptype pool: ProcessPoolExecutor
        :return: whether it is
        :rtype: bool
        """
        with self._reaping_lock:
            return pool in self._reaping

    def _condemn(self, pool: ProcessPoolExecutor) -> None:
        """begin replacing ``pool`` when it is still the current generation: a worker of it past its bound, or dead.
        Nothing when it is not (an old generation finishing its jobs), when a replacement is already starting, or once
        the pool is closed. On a thread, never the event loop (it takes ``_lock``) and never the executor's (whose
        lock :meth:`_given` takes under ``_lock``).

        :param pool: the generation
        :ptype pool: ProcessPoolExecutor
        :return: nothing
        :rtype: None
        """
        with self._lock:
            if pool is self._pool and not self._closed:
                self._replacement()

    def _replacement(self) -> Future[None]:
        """the generation starting, begun on a thread of its own when none is (:meth:`_start_generation`): never more
        than one at a time. Called under ``_lock``.

        Why (owner's ruling 2026-12-03, 0.96.6): a worker past its bound threw its pool away and the next job started
        a fresh one, waiting for its processes: 13-147 ms a job right after a replacement on an M4 laptop against
        6-8 ms steady, more on a loaded host. The replacement now starts here, off every submitting path, and the old
        generation serves until every new worker has answered a job.

        :return: the start's future: its result once the generation is current, or what the start raised
        :rtype: Future[None]
        """
        if self._starting is not None:
            return self._starting
        starting: Future[None] = Future()
        starter = threading.Thread(
            target=self._start_generation, args=(starting,), name=f"shared-arrow-start-{self._name}"
        )
        self._starting, self._starter = starting, starter
        try:
            starter.start()
        except BaseException:
            self._starting = self._starter = None
            raise
        if self._pool is not None and self._pool is not self._condemned:
            self._condemned = self._pool
            self._replaced += 1
        return starting

    def _start_generation(self, starting: Future[None]) -> None:
        """start a generation, then make it current and retire the one it replaces (its jobs finish, then it goes):
        the starter thread's work. A pool closed meanwhile has the new generation retired instead.

        Two generations live side by side only while the new one starts and the old one finishes its jobs. They add
        no job: at most ``workers`` jobs run across both (:class:`_Turns`), and the new workers stay idle until the
        swap. So the most the pool holds then is the old workers as they are (past the bound: what tripped it) plus
        the new workers idle, fresh from the preloaded fork server; the same two lived side by side before, the old
        pool retiring while the next job started the fresh one.

        :param starting: the future the start's waiters wait on
        :ptype starting: Future[None]
        :return: nothing
        :rtype: None
        """
        began = time.monotonic()
        _STARTS_BEGUN.labels(pool=self._name).inc()
        try:
            pool, readers = self._started_generation()
        except Exception as exc:  # noqa: BLE001 -- handed to the start's waiters, and the next need begins another
            with self._lock:
                self._starting = self._starter = None
            _STARTS_FAILED.labels(pool=self._name).inc()
            # its traceback holds this frame, which holds ``starting``: handed to it with its frames let go, or the
            # two are a cycle (frames_released's WHY); where it was raised stays on it as a note, and in the log
            frames_released(exc)
            contain(exc, log=log, what=f"shared Arrow workers of {self._name!r} did not start", level="warning")
            starting.set_exception(exc)
            return
        seconds = time.monotonic() - began
        watcher = threading.Thread(target=self._watch, args=(pool, readers), name=f"shared-arrow-watch-{self._name}")
        with self._lock:
            self._starting = self._starter = None
            closed = self._closed
            old = None
            if not closed:
                old, self._pool, self._condemned = self._pool, pool, None
                # recorded and started under the lock close() reads the watchers under, so it never joins one not
                # yet started (``cannot join thread before it is started``); start() returns once the thread runs,
                # before its watch takes the lock
                with self._reaping_lock:
                    watcher.start()
                    self._watchers = self._watchers | {watcher}
        if closed:
            for reader in readers:
                reader.close()
            self._retire(pool)
        else:
            if old is not None:
                self._retire(old)
            _STARTS_READY.labels(pool=self._name).inc()
            _START_READY_SECONDS.labels(pool=self._name).observe(seconds)
            log.info(
                "shared Arrow workers ready",
                extra={
                    "extra_data": {
                        "pool": self._name,
                        "workers": self._workers,
                        "seconds": round(seconds, 3),
                        "replacing": old is not None,
                    }
                },
            )
        starting.set_result(None)

    def _started_generation(self) -> tuple[ProcessPoolExecutor, tuple[multiprocessing.connection.Connection, ...]]:
        """a generation of ``workers`` workers, every one started and through its initializer, the pool having
        answered a trivial job for each; and the read ends of its workers' lifelines (:func:`_worker_start`).

        :return: the generation and its lifelines' read ends
        :rtype: tuple[ProcessPoolExecutor, tuple[multiprocessing.connection.Connection, ...]]
        :raises Exception: what the start raised; ``TimeoutError`` past :data:`_START_SECONDS`
        """
        together = self._context.Barrier(self._workers)
        pipes = tuple(self._context.Pipe(duplex=False) for _ in range(self._workers))
        readers = tuple(reader for reader, _ in pipes)
        lifelines = tuple(lifeline for _, lifeline in pipes)
        # forked by the fork server (started with the pool), never by this process; each exits with this one
        pool = ProcessPoolExecutor(
            max_workers=self._workers,
            mp_context=self._context,
            initializer=_worker_start,
            initargs=(
                self._serving,
                self._initializer,
                self._initargs,
                self._process_name,
                together,
                lifelines,
                self._process_name or self._name,
                self._memory_report_seconds,
                self._trace_allocations,
            ),
        )
        with self._reaping_lock:
            self._shutdown_locks = self._shutdown_locks.with_entry(pool, threading.Lock())
        try:
            deadline = time.monotonic() + _START_SECONDS
            # one job a worker: no worker leaves its start before the last is forked (the barrier), so none is idle
            # while these are given, and each forks a worker
            probes = [pool.submit(_spawned) for _ in range(self._workers)]
            # each taken off the list as it is waited for: no probe whose error raises through this frame is held by it,
            # or the two are a cycle (SharedArrowPool.run's let-go)
            while probes:
                probes.pop().result(timeout=max(0.0, deadline - time.monotonic()))
        except BaseException:
            together.abort()
            for reader in readers:
                reader.close()
            self._retire(pool)
            raise
        finally:
            # the workers hold their own copies now; this process's would keep every lifeline open
            for lifeline in lifelines:
                lifeline.close()
        return pool, readers

    def _watch(self, pool: ProcessPoolExecutor, readers: tuple[multiprocessing.connection.Connection, ...]) -> None:
        """watch a generation's workers' lifelines until every one has ended, or one died. A worker that exits as
        asked says goodbye before its end (:func:`_say_goodbye`); an end with no goodbye is a death, and so is any end
        while the generation is current and the pool open (it was asked to exit by no one). A death is said, the
        generation retired and its replacement begun when it is current (:meth:`_broken`), and its other workers are
        killed here at once (:func:`~threetears.core._process_pool_internals.kill_live_workers`). The watcher's
        thread's work: a blocking wait on pipes, no polling.

        Why a death during a retirement or close counts: an idle worker waits for a job holding the executor's call
        queue's read lock, and when the dead one held it a survivor never reads its stop sentinel, so a polite
        shutdown already waiting (close()'s, or a replaced generation's reaper's) joins it for ever. Without the
        goodbye a death heard once close() began read as the close's own exits: 3 of 10 closes right after an idle
        worker's kill hung in a script, 7 of 10 in ``TestADeathDuringCloseIsADeath`` (2026-12-04). The exit
        code cannot tell them apart: the executor's thread reads the same fork server pipe, and the loser of that
        read sees 255 (13 of 100 clean exits read so).

        Why the kill is here, after :meth:`_broken`: the death is marked in ``_dead`` under ``_reaping_lock`` first,
        and :meth:`_shut_down` reads that mark under the same lock before its waiting shutdown. So a shutdown that
        read it kills the survivors itself, and one that read it before the mark (close() or a reaper already
        waiting) is released by this kill, which comes after the mark: the executor's join then returns on dead
        processes. The kill touches only the processes, never the executor's state, so it is safe beside any
        shutdown; a second kill of the same pool finds the processes dead.

        A healthy shutdown stays polite: every worker says goodbye and exits by itself, and none is killed. No
        rolling compatibility is needed: the serving process and its workers are one install (every worker is forked
        by the fork server this process started), so no worker that predates the goodbye ever ends on this watch.

        :param pool: the generation
        :ptype pool: ProcessPoolExecutor
        :param readers: its workers' lifelines' read ends
        :ptype readers: tuple[multiprocessing.connection.Connection, ...]
        :return: nothing
        :rtype: None
        """
        # function-local, never shared: the lifelines not yet ended
        left = list(readers)
        try:
            while left:
                ended = multiprocessing.connection.wait(left)
                died = False
                # the ended lifelines as the connections this watch holds (wait() names them by a wider type)
                for reader in [held for held in left if held in ended]:
                    left.remove(reader)
                    died = not _said_goodbye(reader) or died
                with self._lock:
                    current = pool is self._pool and not self._closed
                if died or current:
                    self._broken(pool)
                    kill_live_workers(pool)
                    return
        except Exception as exc:  # noqa: BLE001 -- a thread has no caller to raise to; contained, so it is counted
            contain(exc, log=log, what="a shared Arrow worker's end went unheard")
        finally:
            for reader in readers:
                reader.close()
            with self._reaping_lock:
                self._watchers = self._watchers - {threading.current_thread()}

    def _reap_if_broken(self, pool: ProcessPoolExecutor, future: Future[Any]) -> None:
        """a job's future's callback: when its worker died, say so, and sweep once
        the broken pool's processes are reaped.

        The executor fails the job's future as it hears the worker die, before it terminates and joins its
        processes; the dead worker's lock may still be held then (a forked worker's death is heard from the fork
        server once it is reaped, but a process that inherited its descriptors still holds it; a spawned one's as a
        pipe it holds closes, in no order against its other files). So the release that follows the death
        (:meth:`_Run.worker_done`) may find the dead worker's lock still held and leave its hand-off, its version
        or its result in place, and nothing else would sweep until an unrelated hand, publish or claim. Once the
        pool's processes are reaped, they hold none of their locks: a sweep then removes what they left, and what a
        process that inherited a lock still holds stays until that process lets it go (the store's release waiter
        sweeps it then). On a thread of its own: this runs on the executor's thread, which the reaping joins.

        :param pool: the pool the job was submitted to
        :ptype pool: ProcessPoolExecutor
        :param future: the job's future, done
        :ptype future: Future[Any]
        :return: nothing
        :rtype: None
        """
        if future.cancelled() or not isinstance(future.exception(), BrokenProcessPool):
            return
        self._broken(pool)

    def _broken(self, pool: ProcessPoolExecutor | None) -> None:
        """a pool one of whose workers died: said once, and retired (:meth:`_retire`), whose reaper begins its
        replacement when it is still current (:meth:`_reap`), so the replacement starts as the death is heard. Called
        by its workers' watch (:meth:`_watch`), a failed future (:meth:`_reap_if_broken`) or a submission the pool
        refused (:meth:`_given`), whichever hears the death first. Never takes ``_lock``: a failed future's callback
        runs on the executor's thread, under the executor's lock, which :meth:`_given` takes under ``_lock``.

        :param pool: the broken pool; None for none (a submission refused before a pool was made)
        :ptype pool: ProcessPoolExecutor | None
        :return: nothing
        :rtype: None
        """
        if pool is None:
            return
        with self._reaping_lock:
            said = pool in self._dead
            self._dead = self._dead.with_item(pool)
        if not said:
            log.warning("shared Arrow worker died; its pool is replaced", extra={"extra_data": {"pool": self._name}})
        self._retire(pool)

    def _retire(self, pool: ProcessPoolExecutor) -> None:
        """reap a pool that is done with -- broken, replaced, or failed at its start -- on a thread of its own, once
        (:meth:`_reap`).

        :param pool: the pool
        :ptype pool: ProcessPoolExecutor
        :return: nothing
        :rtype: None
        """
        reaper = threading.Thread(target=self._reap, args=(pool,), name=f"shared-arrow-reap-{self._name}")
        with self._reaping_lock:
            if pool in self._reaping:
                return
            self._reaping = self._reaping.with_item(pool)
            # started before it is recorded, both under the lock close() reads the reapers under, so close() never
            # joins one not yet started (``cannot join thread before it is started``: a pool closed right after a
            # worker's death); start() returns once the thread runs, before its reap takes the lock
            reaper.start()
            self._reapers = self._reapers | {reaper}

    def _reap(self, pool: ProcessPoolExecutor) -> None:
        """begin the replacement of a retired pool that is still current (it broke: :meth:`_broken`), then wait until
        its jobs are done and its processes reaped, and sweep what they left (:meth:`_reap_if_broken`).

        :param pool: the retired pool
        :ptype pool: ProcessPoolExecutor
        :return: nothing
        :rtype: None
        """
        try:
            self._condemn(pool)
        except Exception as exc:  # noqa: BLE001 -- a thread has no caller to raise to; the next job begins it again
            contain(exc, log=log, what="a dead shared Arrow worker's replacement could not begin")
        try:
            self._shut_down(pool)
            self._store.sweep()
        except Exception as exc:  # noqa: BLE001 -- a thread has no caller to raise to; contained, so it is counted
            contain(exc, log=log, what="a retired shared Arrow pool's hand-offs, versions or results went unswept")
        finally:
            with self._reaping_lock:
                self._reapers = self._reapers - {threading.current_thread()}

    async def close(self) -> None:
        """shut the workers down, waiting for them: what they map and hold goes back to the system.

        Waits, too, for a generation starting (retired once it is up, never made current) and for every pool replaced
        earlier and still being retired: for the jobs it was given, as for the current pool's, then its sweep. A job
        that never ends holds close() as long. A job asked for after it is refused.

        :return: nothing
        :rtype: None
        """
        unregister_holders(self)
        await asyncio.to_thread(self._close)

    def _close(self) -> None:
        """:meth:`close`, on a thread.

        :return: nothing
        :rtype: None
        """
        with self._lock:
            self._closed = True
            pool, self._pool = self._pool, None
            starter = self._starter
        if starter is not None:
            starter.join()
        if pool is not None:
            self._shut_down(pool)
        # a reaper may start while one is joined (the closed pool's worker died meanwhile), and each generation's
        # watch ends as its workers do: until none is left
        while True:
            with self._reaping_lock:
                threads = [*self._reapers, *self._watchers]
            if not threads:
                break
            for thread in threads:
                thread.join()
        self._store.sweep()

    def _shut_down(self, pool: ProcessPoolExecutor) -> None:
        """shut *pool* down and wait for its processes, one waiting shutdown of it at a time (its lock in
        ``_shutdown_locks``).

        a second shutdown of the same executor, after the first, finds nothing left to close.

        A pool one of whose workers died (:meth:`_broken`) has its other workers killed first, so the wait joins only
        processes already dead. Why: an idle worker waits for a job holding the executor's call queue's read lock;
        when the dead one held it, a survivor never reads its shutdown sentinel. The executor terminates the
        survivors itself (``terminate_broken``) only when it hears the death before the shutdown's wakeup; heard
        after, it joins them politely and never returns, and close(), which joins every reaper, with it. The lifeline
        (:meth:`_watch`) can be heard first: the executor hears a forked worker's death only from the fork server. 8
        of 10 immediate shutdowns after an idle worker's kill hung in a stdlib-only script; 3 and 7 of 10 reapings,
        the fork server held (stopped) meanwhile, in ``TestADeadWorkersGenerationIsReapedWhole`` (2026-12-04).

        The kill changes nothing a caller sees: the executor fails every job of a broken pool (``BrokenProcessPool``)
        and terminates its workers itself once it hears the death. It kills the processes alone
        (:func:`~threetears.core._process_pool_internals.kill_live_workers`): the executor's own ``kill_workers``
        shuts it down without waiting as well, which leaves this waiting shutdown nothing to wait for and the reaper's
        sweep running before the processes are reaped. A pool retired whole (replaced, failed at its start, or closed)
        keeps the polite shutdown: its workers may be finishing their jobs. A death heard only once that polite
        shutdown waits (a worker's end with no goodbye) is the watch's to act on: it marks the pool dead and kills
        the survivors itself, which releases this wait (:meth:`_watch`).

        :param pool: the executor
        :ptype pool: ProcessPoolExecutor
        :return: nothing
        :rtype: None
        """
        with self._reaping_lock:
            lock = self._shutdown_locks[pool]
            dead = pool in self._dead
        with lock:
            if dead:
                kill_live_workers(pool)
            pool.shutdown(wait=True)
