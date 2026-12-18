"""Jobs the shared Arrow tests run in spawned worker processes: module functions, so a worker imports them by name.

Each takes the job's context first, as :class:`~threetears.core.shared_arrow.SharedArrowPool` hands it.
"""

from __future__ import annotations

import ctypes
import gc
import hashlib
import json
import os
import pickle
import random
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

from threetears.core import shared_arrow
from threetears.core.shared_arrow import HandedTables, JobContext, MappedTables, MappedVersion, Parts

#: how long a job waits on the test's signal file before it gives up
_WAIT_SECONDS = 60.0

#: the process that holds a dead worker's hand-off lock until the test's go (:func:`die_heard_before_its_lock_goes`):
#: its descriptors are inherited, so it holds the very lock the worker took; it gives up after the job's own wait
_HOLDER = """
import os, sys, time
deadline = time.monotonic() + float(sys.argv[2])
while not os.path.exists(sys.argv[1]) and time.monotonic() < deadline:
    time.sleep(0.01)
"""

#: memory a job keeps between jobs, so the worker's private memory grows
_KEPT: list[bytearray] = []

#: what :func:`churns_heap` keeps between jobs, as a compute's memo does: a few small answers, the newest kept, the
#: oldest let go; each sits on the C heap among the freed scratch of the jobs after it
_MEMO: list[bytes] = []

#: the answers :func:`churns_heap` keeps (:data:`_MEMO`)
_MEMO_KEPT = 16


class _MallInfo2(ctypes.Structure):
    """glibc's ``struct mallinfo2`` (``malloc.h``), every field a ``size_t``: read here apart from the code under test,
    so the test reads the heap the same way on the code before its fix."""

    _fields_ = [
        (name, ctypes.c_size_t)
        for name in (
            "arena",
            "ordblks",
            "smblks",
            "hblks",
            "hblkhd",
            "usmblks",
            "fsmblks",
            "uordblks",
            "fordblks",
            "keepcost",
        )
    ]


def _wait_for(path: Path) -> None:
    """wait until ``path`` exists.

    :param path: the signal file
    :ptype path: Path
    :return: nothing
    :rtype: None
    :raises TimeoutError: when it never appears
    """
    deadline = time.monotonic() + _WAIT_SECONDS
    while not path.exists():
        if time.monotonic() > deadline:
            raise TimeoutError(f"no signal at {path}")
        time.sleep(0.01)


def _version(context: JobContext) -> MappedVersion:
    """the job's mapped version, which these jobs are always run with.

    :return: the version
    :rtype: MappedVersion
    """
    assert context.version is not None
    return context.version


def column_sum(context: JobContext, table: str, column: str) -> int:
    """the sum of one column, read from the mapped Arrow.

    :return: the sum
    :rtype: int
    """
    return int(pc.sum(_version(context).tables[table].column(column)).as_py())


def duckdb_sum(context: JobContext, table: str, column: str) -> int:
    """the sum of one column, through DuckDB over the mapped Arrow, its views in schema ``s``.

    :return: the sum
    :rtype: int
    """
    connection = _version(context).connect(schema="s", config={"threads": 1})
    try:
        found = connection.execute(f'SELECT sum("{column}") FROM s."{table}"').fetchone()
    finally:
        connection.close()
    assert found is not None
    return int(found[0])


def mapping_of(path: str) -> dict[str, int]:
    """this process's resident and proportional bytes of one mapped file (Linux ``smaps``); empty elsewhere.

    :param path: the file
    :ptype path: str
    :return: ``{"rss": ..., "pss": ...}`` in bytes, or empty
    :rtype: dict[str, int]
    """
    found = {"rss": 0, "pss": 0}
    try:
        with open("/proc/self/smaps") as smaps:
            inside = False
            for line in smaps:
                fields = line.split()
                if fields and "-" in fields[0] and len(fields) >= 5:
                    inside = fields[-1] == path
                elif inside and fields[0] in ("Rss:", "Pss:"):
                    found[fields[0][:-1].lower()] += int(fields[1]) * 1024
    except OSError:
        # NOSILENT: no /proc (macOS): the caller skips the sharing check
        return {}
    return found


def shared_read(context: JobContext, table: str, column: str, signals: str, readers: int, path: str) -> dict[str, Any]:
    """read a whole column, wait until ``readers`` jobs have each read, then report this process's share of the file.

    :return: the process id, the sum, and the file's resident and proportional bytes here
    :rtype: dict[str, Any]
    """
    total = column_sum(context, table, column)
    where = Path(signals)
    (where / f"read-{os.getpid()}").touch()
    deadline = time.monotonic() + _WAIT_SECONDS
    while len(list(where.glob("read-*"))) < readers:
        if time.monotonic() > deadline:
            raise TimeoutError("the other readers never read")
        time.sleep(0.01)
    return {"pid": os.getpid(), "sum": total, **mapping_of(os.path.realpath(path))}


def read_on_signal(context: JobContext, table: str, column: str, signals: str) -> int:
    """map the version, say so, wait for the test's go, then read: a reader mid-read across a version swap.

    :return: the sum
    :rtype: int
    """
    where = Path(signals)
    (where / "started").touch()
    _wait_for(where / "go")
    return column_sum(context, table, column)


def peaks_then_frees(context: JobContext, peak: int) -> int:
    """a job whose worker's private memory reads ``peak`` until what it freed is handed back in place, and nothing
    after: a worker that peaked past its bound and gave it back. The release's first step is a full collection of
    Python's cycles, so the hand-back is seen through ``gc.callbacks``: the worker's automatic collection is off until
    that collection starts, so only an explicit ``gc.collect()`` (the release's) ends the peak. The worker's
    ``private_bytes`` is replaced in the worker, never the test's process.

    :param peak: the private bytes read until the release
    :ptype peak: int
    :return: the worker's process id
    :rtype: int
    """
    released: list[bool] = []
    shared_arrow.private_bytes = lambda: 0 if released else peak

    def collecting(phase: str, info: dict[str, int]) -> None:
        if phase == "start" and info["generation"] == 2:
            released.append(True)
            gc.callbacks.remove(collecting)
            gc.enable()

    gc.disable()
    gc.callbacks.append(collecting)
    return os.getpid()


def holds_past(context: JobContext, held: int) -> int:
    """a job after which its worker reads ``held`` private bytes for ever, what it freed handed back or not: a worker
    still past its pool's bound after the job, so its pool is replaced, while a fresh worker reads its own. The
    worker's ``private_bytes`` is replaced in the worker, never the test's process.

    :param held: the private bytes the worker reads from now on
    :ptype held: int
    :return: the worker's process id
    :rtype: int
    """
    shared_arrow.private_bytes = lambda: held
    return os.getpid()


def notes_a_release(context: JobContext, signals: str) -> int:
    """a job that notes (``released-<pid>`` in ``signals``) whether its worker's memory is released in place after it.

    The release's first step is a full collection of Python's cycles (``shared_arrow._release_private``), so it is
    seen through ``gc.callbacks``; the worker's automatic collection is off until a collection starts, so only an
    explicit ``gc.collect()`` (the release's) writes the note.

    :param signals: the test's signal directory
    :ptype signals: str
    :return: the worker's process id
    :rtype: int
    """
    note = Path(signals) / f"released-{os.getpid()}"

    def collecting(phase: str, info: dict[str, int]) -> None:
        if phase == "start" and info["generation"] == 2:
            note.touch()
            gc.callbacks.remove(collecting)
            gc.enable()

    gc.disable()
    gc.callbacks.append(collecting)
    return os.getpid()


def held_start(signals: str) -> None:
    """a pool's initializer: note the worker started (``started-<pid>`` in ``signals``), then, once the test has made
    ``hold``, keep the worker in its start until the test's ``let-start``: a generation whose start the test holds
    (its own signal, apart from the ``go`` a job waits on).

    :param signals: the test's signal directory
    :ptype signals: str
    :return: nothing
    :rtype: None
    """
    where = Path(signals)
    (where / f"started-{os.getpid()}").touch()
    if (where / "hold").exists():
        _wait_for(where / "let-start")


def process_id(context: JobContext) -> int:
    """the worker's process id.

    :return: the id
    :rtype: int
    """
    return os.getpid()


def process_name(context: JobContext) -> str:
    """the worker's name as Linux says it (``/proc/self/comm``); empty elsewhere.

    :return: the name
    :rtype: str
    """
    comm = Path("/proc/self/comm")
    return comm.read_text(encoding="utf-8").strip() if comm.exists() else ""


def process_and_parent(context: JobContext) -> tuple[int, int]:
    """the worker's process id and its parent's (the fork server's, for a pool's worker).

    :return: the ids
    :rtype: tuple[int, int]
    """
    return os.getpid(), os.getppid()


def note_start(context: JobContext, started: str, name: str) -> None:
    """append ``name`` to the file ``started`` as the job starts: the order jobs were given their workers.

    :return: nothing
    :rtype: None
    """
    with open(started, "a", encoding="utf-8") as noted:
        noted.write(f"{name}\n")


def note_start_then_wait(context: JobContext, started: str, name: str, signals: str) -> None:
    """:func:`note_start`, then hold the worker until the test's go.

    :return: nothing
    :rtype: None
    """
    note_start(context, started, name)
    _wait_for(Path(signals) / "go")


def grow(context: JobContext, nbytes: int) -> int:
    """keep ``nbytes`` of private memory past the job, touched, and answer the worker's process id.

    :return: the id
    :rtype: int
    """
    kept = bytearray(nbytes)
    for index in range(0, nbytes, 4096):
        kept[index] = 1
    _KEPT.append(kept)
    return os.getpid()


def fail(context: JobContext, message: str) -> None:
    """raise.

    :raises ValueError: always
    """
    raise ValueError(message)


def make_rows(context: JobContext, rows: int, value: int) -> str:
    """write a result: a table of ``rows`` rows of ``value``, and a small one beside it.

    :return: what it wrote, as a word
    :rtype: str
    """
    assert context.result is not None
    context.result.write(
        {
            "big": pa.table({"a": pa.array([value] * rows, pa.int64()), "s": pa.array([f"r{value}"] * rows)}),
            "small": pa.table({"n": [rows]}),
        }
    )
    return "written"


def write_one_file(context: JobContext, table: str, rows: int) -> int:
    """write a result of one table given whole, so one file: ``rows`` int64 rows (8 bytes each), built by numpy.

    :return: the rows written
    :rtype: int
    """
    assert context.result is not None
    context.result.write({table: pa.table({"a": pa.array(np.arange(rows, dtype=np.int64))})})
    return rows


def filter_version(context: JobContext, table: str, column: str, below: int) -> int:
    """write the version's rows whose ``column`` is below ``below`` as the result, through DuckDB.

    :return: the rows written
    :rtype: int
    """
    assert context.result is not None
    connection = _version(context).connect()
    try:
        kept = connection.execute(f'SELECT * FROM "{table}" WHERE "{column}" < {below}').to_arrow_table()
    finally:
        connection.close()
    context.result.write({"kept": kept})
    rows: int = kept.num_rows
    return rows


def write_then_fail(context: JobContext) -> None:
    """write a result, then raise: nobody claims it.

    :raises ValueError: always
    """
    assert context.result is not None
    context.result.write({"t": pa.table({"a": [1, 2, 3]})})
    raise ValueError("after writing")


def die_mid_write(context: JobContext) -> None:
    """die (no clean-up of any kind) half way through writing a result.

    :return: never
    :rtype: None
    """
    assert context.result is not None
    schema = pa.schema([("a", pa.int64())])

    def batches() -> Iterator[pa.RecordBatch]:
        yield pa.record_batch([pa.array(range(1000), pa.int64())], schema=schema)
        os._exit(17)

    context.result.write({"t": pa.RecordBatchReader.from_batches(schema, batches())})


def write_on_signal(context: JobContext, signals: str) -> None:
    """say it started, wait for the go, then write a result: an abandoned run's worker.

    :return: nothing
    :rtype: None
    """
    assert context.result is not None
    where = Path(signals)
    (where / "started").touch()
    _wait_for(where / "go")
    context.result.write({"t": pa.table({"a": [1]})})


def _digest(mapped: MappedTables, table: str) -> dict[str, Any]:
    """what a handed table holds, read from its mapping: its rows, a digest of its first column's values, and the bytes
    this process's Arrow pool allocated meanwhile (none, when every column is the mapped file's bytes).

    :return: ``rows``, ``sha256`` and ``allocated``
    :rtype: dict[str, Any]
    """
    before = pa.total_allocated_bytes()
    held = mapped.tables[table]
    digest = hashlib.sha256()
    for chunk in held.column(0).chunks:
        digest.update(memoryview(chunk.buffers()[1])[: len(chunk) * 8])
    return {"rows": held.num_rows, "sha256": digest.hexdigest(), "allocated": pa.total_allocated_bytes() - before}


def handed_digest(context: JobContext, table: str) -> dict[str, Any]:
    """:func:`_digest` of a table the pool handed the job.

    :return: as :func:`_digest`
    :rtype: dict[str, Any]
    """
    assert context.tables is not None
    return _digest(context.tables, table)


def digest_of_handed(handed: HandedTables, table: str) -> dict[str, Any]:
    """:func:`_digest` of a table handed to a plain executor's job, mapped here.

    :return: as :func:`_digest`
    :rtype: dict[str, Any]
    """
    with handed.mapped() as mapped:
        return _digest(mapped, table)


def hold_handed_on_signal(handed: HandedTables, signals: str) -> int:
    """map a hand-off, say so, and hold it until the test's go: a worker still reading after its hand-off is released.

    :return: the first table's rows
    :rtype: int
    """
    where = Path(signals)
    with handed.mapped() as mapped:
        (where / "mapped").touch()
        _wait_for(where / "go")
        rows: int = next(iter(mapped.tables.values())).num_rows
        return rows


def handed_on_signal(context: JobContext, signals: str) -> int:
    """say the handed tables are mapped, wait for the go, then answer their rows.

    :return: the rows
    :rtype: int
    """
    assert context.tables is not None
    where = Path(signals)
    (where / "started").touch()
    _wait_for(where / "go")
    return sum(table.num_rows for table in context.tables.tables.values())


def die_holding_handed(context: JobContext) -> None:
    """die (no clean-up of any kind) with the handed tables mapped.

    :return: never
    :rtype: None
    """
    assert context.tables is not None
    os._exit(19)


def die_heard_before_its_lock_goes(context: JobContext, root: str, signals: str) -> None:
    """die at once while a process of the job's own holds the hand-off's lock on, until the test's go: a worker whose
    death the pool hears before the lock goes.

    The pool hears a worker's death from the fork server once it has reaped the worker, after the kernel closed the
    worker's descriptors, so a dying worker alone never shows the pool its lock still held; a process holding the
    worker's own lock description (its files inherited) does, for as long as the test says.

    :param root: the store's directory
    :ptype root: str
    :param signals: the test's signal directory: ``go`` lets the lock go
    :ptype signals: str
    :return: never
    :rtype: None
    """
    assert context.tables is not None
    handoff = Path(root) / "handoffs" / context.tables.name
    files = {(found.st_dev, found.st_ino) for found in (entry.stat() for entry in os.scandir(handoff))}
    kept: list[int] = []
    for name in os.listdir("/dev/fd"):
        try:
            found = os.fstat(int(name))
        except OSError:
            # NOSILENT: the listing's own descriptor, closed once it was listed
            continue
        if (found.st_dev, found.st_ino) in files:
            kept.append(int(name))
    assert kept, "the worker maps its hand-off"
    # returns once the holder runs, its inherited descriptors open
    subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(Path(signals) / "go"), str(_WAIT_SECONDS)], pass_fds=kept, close_fds=True
    )
    os._exit(19)


def handed_rows(context: JobContext) -> int:
    """the rows of every table the job was handed.

    :return: the rows
    :rtype: int
    """
    assert context.tables is not None
    return sum(table.num_rows for table in context.tables.tables.values())


def part_rows(value: int, rows: int) -> pa.Table:
    """one part's rows: ``a`` is ``value`` in every row, a short text beside it.

    :return: the rows
    :rtype: pa.Table
    """
    return pa.table({"a": pa.array([value] * rows, pa.int64()), "s": pa.array([f"r{value}"] * rows)})


def write_parts(context: JobContext, table: str, parts: int, rows: int) -> int:
    """write a result of ``parts`` parts of ``table``, ``rows`` rows each, in one step.

    :return: the parts written
    :rtype: int
    """
    assert context.result is not None
    schema = part_rows(0, 1).schema
    with context.result.writing() as write:
        write(
            {table: Parts(schema=schema, parts={f"p{value + 1}": part_rows(value + 1, rows) for value in range(parts)})}
        )
    return parts


def hammer_version(root: str, version: str, table: str, column: str, signals: str) -> dict[str, Any]:
    """map ``version`` with no lease, again and again until ``signals``/``stop`` exists, and judge each try: a whole
    read (every row's ``column`` summed as the version holds it), a clean miss (``LookupError``), or anything else (a
    torn read). It touches ``signals``/``started`` after its first try and ``signals``/``missed`` at its first miss.

    Run in a process of its own while the serving process evicts the version: what an eviction must never give a
    reader that races it is a part of the version, or an error that is not a miss.

    :return: ``whole`` and ``missed`` counts, the ``sums`` seen, and ``torn``: each other error's text
    :rtype: dict[str, Any]
    """
    whole = 0
    missed = 0
    sums: set[int] = set()
    torn: list[str] = []
    here = Path(signals)
    while not (here / "stop").exists():
        try:
            with MappedVersion(root, version) as mapped:
                sums.add(int(pc.sum(mapped.tables[table].column(column)).as_py()))
                whole += 1
        except LookupError:
            missed += 1
            (here / "missed").touch()
        except Exception as exc:  # noqa: BLE001 -- the test's verdict: any error but a miss is a torn read
            torn.append(f"{type(exc).__name__}: {exc}")
        (here / "started").touch()
    return {"whole": whole, "missed": missed, "sums": sorted(sums), "torn": torn[:5]}


def mapped_identities(context: JobContext) -> dict[str, Any]:
    """this worker's process id, and each file of its mapped version by its identity (its manifest line) with the id of
    the table it is mapped as: the same id across two jobs is the same table object, taken over as it was, never
    mapped again.

    :return: ``pid`` and ``tables``: identity -> table id
    :rtype: dict[str, Any]
    """
    return {
        "pid": os.getpid(),
        "tables": {str(identity): id(table) for identity, table in _version(context).by_inode.items()},
    }


def identities_on_signal(context: JobContext, signals: str) -> dict[str, Any]:
    """:func:`mapped_identities`, after saying it has mapped its version (``signals``/``started``) and waiting for the
    test's go (``signals``/``go``): a worker busy on a version while the next is published.

    :return: as :func:`mapped_identities`
    :rtype: dict[str, Any]
    """
    where = Path(signals)
    (where / "started").touch()
    _wait_for(where / "go")
    return mapped_identities(context)


def allocates_through_each(_context: JobContext | None, rows: int) -> int:
    """allocate through each allocator a job's allocated figure counts (``JobCost.allocated_bytes``), and let it all
    go: NumPy (``rows`` int64s, twice), Arrow (a table of them and its sort) and Python (``rows // 10`` strings). A
    ``ProcessWorkers`` job too, given None for its context.

    :return: the rows sorted, and the strings made
    :rtype: int
    """
    numbers = np.arange(rows) % 7
    table = pa.table({"a": pa.array(numbers), "b": pa.array(np.arange(rows))})
    words = [str(index) for index in range(rows // 10)]
    return int(table.sort_by([("a", "ascending"), ("b", "descending")]).num_rows) + len(words)


def allocates_in_arrow(_context: JobContext | None, nbytes: int) -> int:
    """allocate ``nbytes`` through Arrow's default pool, and let them go.

    :return: the bytes allocated
    :rtype: int
    """
    return int(pa.allocate_buffer(nbytes).size)


def churns_heap(context: JobContext, table: str, seed: int) -> int:
    """a job shaped like a report's compute over the mapped copy: rows sliced from the mapped Arrow turned into Python
    row dicts, sorted, written as JSON text and pickled, each tens of MiB, all of it freed by the job's end but one
    small answer kept (:data:`_MEMO`). Sizes vary with ``seed``, so the C heap's freed chunks are of many sizes and the
    kept answers sit among them.

    :param table: the mapped table
    :ptype table: str
    :param seed: picks the job's sizes
    :ptype seed: int
    :return: the bytes of the job's JSON text, its largest transient
    :rtype: int
    """
    rows = _version(context).tables[table]
    pick = random.Random(seed)
    start = pick.randrange(0, rows.num_rows // 2)
    taken = rows.slice(start, pick.randrange(rows.num_rows // 8, rows.num_rows // 2)).to_pylist()
    taken.sort(key=lambda row: (row["s"], -row["a"]))
    text = json.dumps(taken)
    pickled = pickle.dumps(taken, protocol=pickle.HIGHEST_PROTOCOL)
    grouped: dict[str, list[int]] = {}
    for row in taken:
        grouped.setdefault(row["s"][:3], []).append(row["a"])
    _MEMO.append(text[: pick.randrange(4_000, 64_000)].encode())
    del _MEMO[:-_MEMO_KEPT]
    size = len(text) + len(pickled)
    del taken, text, pickled, grouped
    return size


def heap_held(context: JobContext) -> dict[str, int]:
    """this worker's C heap as glibc says it (``mallinfo2``: every arena's size, in use and free but held) and its
    private bytes as the pool judges them (``shared_arrow.private_bytes``); empty where there is no glibc.

    :return: ``arena``, ``in_use``, ``free_held``, ``mapped`` (glibc's own maps) and ``private``, bytes
    :rtype: dict[str, int]
    """
    try:
        read = ctypes.CDLL(None).mallinfo2
    except AttributeError, OSError:
        # NOSILENT: no glibc (macOS, musl): the caller skips
        return {}
    read.restype = _MallInfo2
    info = read()
    return {
        "arena": int(info.arena),
        "in_use": int(info.uordblks),
        "free_held": int(info.fordblks),
        "mapped": int(info.hblkhd),
        "private": shared_arrow.private_bytes(),
        **_anonymous_resident(),
    }


def _anonymous_resident() -> dict[str, int]:
    """this process's resident anonymous bytes (``/proc/self/smaps``' ``Anonymous``): the main heap's (``[heap]``),
    and the rest by size of map: under 2 MiB, up to 64 MiB, and larger.

    :return: ``heap_resident``, ``small_maps``, ``middle_maps``, ``large_maps``, bytes
    :rtype: dict[str, int]
    """
    found = {"heap_resident": 0, "small_maps": 0, "middle_maps": 0, "large_maps": 0}
    where = ""
    size = 0
    with open("/proc/self/smaps") as smaps:
        for line in smaps:
            fields = line.split()
            if fields and "-" in fields[0] and len(fields) >= 5:
                low, high = (int(end, 16) for end in fields[0].split("-"))
                size = high - low
                where = fields[5] if len(fields) > 5 else ""
            elif fields and fields[0] == "Anonymous:":
                held = int(fields[1]) * 1024
                if where == "[heap]":
                    found["heap_resident"] += held
                elif where == "":
                    key = "small_maps" if size < 2 << 20 else "middle_maps" if size <= 64 << 20 else "large_maps"
                    found[key] += held
    return found


def released_heap(context: JobContext) -> dict[str, int]:
    """:func:`heap_held` after this worker's release in place, step by step as ``shared_arrow._release_private`` does
    it (a full collection, Arrow's pool, glibc's trim), with each step's time and the whole's (``release_us``),
    microseconds.

    :return: as :func:`heap_held`, and ``gc_us``, ``arrow_us``, ``trim_us`` and ``release_us``
    :rtype: dict[str, int]
    """
    started = time.perf_counter()
    gc.collect()
    collected = time.perf_counter()
    pa.default_memory_pool().release_unused()
    arrow = time.perf_counter()
    ctypes.CDLL(None).malloc_trim(0)
    trimmed = time.perf_counter()
    return {
        **heap_held(context),
        "release_us": int((trimmed - started) * 1_000_000),
        "gc_us": int((collected - started) * 1_000_000),
        "arrow_us": int((arrow - collected) * 1_000_000),
        "trim_us": int((trimmed - arrow) * 1_000_000),
    }


class _Held:
    """one of what :func:`holds_start_heap` keeps: three tracked objects (itself, its attributes' dict and a list),
    shaped like a module's objects more than a bare list is, which the collector walks four times faster."""

    def __init__(self, index: int) -> None:
        self.name = f"held {index}"
        self.attributes = {"index": index, "seen": [index]}


#: what :func:`holds_start_heap` made as its worker started: kept for the worker's life, as its modules are
_START_HEAP: list[_Held] = []

#: the private bytes :func:`copies_rows` has its worker read while nothing has grown it (a test's figure, never this
#: host's): what its last release left it at
_READS_BASE = 256 << 20

#: how much more :func:`copies_rows` has its worker read after a job asked to grow it: past
#: ``shared_arrow._HAND_BACK_PAST`` (16 MiB), so the worker releases in place after that job, before it answers
_READS_GROWN = 32 << 20


class _ReadsGrown:
    """whether the worker reads as grown (:func:`copies_rows`) until its next full collection, and how many full
    collections ended a growth: each the release in place after a job (``shared_arrow._release_private``), the one
    full collection between a grown job's end and its answer."""

    def __init__(self) -> None:
        self.grown = False
        self.releases = 0
        self.installed = False
        #: how long each release in place takes past its own work, seconds (:func:`slows_release`)
        self.slow = 0.0

    def private_bytes(self) -> int:
        """the worker's private bytes as its pool reads them (``shared_arrow.private_bytes``, replaced in the worker).

        :return: bytes
        :rtype: int
        """
        return _READS_BASE + (_READS_GROWN if self.grown else 0)

    def collecting(self, phase: str, info: dict[str, int]) -> None:
        """a full collection starting lets the growth go: the release in place handed it back.

        :param phase: ``start`` or ``stop``
        :ptype phase: str
        :param info: the collection's generation among it
        :ptype info: dict[str, int]
        :return: nothing
        :rtype: None
        """
        if phase == "start" and info["generation"] == 2 and self.grown:
            self.grown = False
            self.releases += 1
            if self.slow:
                time.sleep(self.slow)


#: this worker's :class:`_ReadsGrown`
_GROWN = _ReadsGrown()


def holds_start_heap(objects: int) -> None:
    """a pool's initializer: make and keep about ``objects`` tracked objects for the worker's life, as the modules a
    preloaded fork server imports give every worker it forks (a hub broker worker held ~755,000 tracked objects).

    :param objects: how many tracked objects, about (:class:`_Held` makes three)
    :ptype objects: int
    :return: nothing
    :rtype: None
    """
    _START_HEAP.extend(_Held(index) for index in range(objects // 3))


def frozen_objects(context: JobContext) -> dict[str, int]:
    """what this worker's collector leaves out (``gc.get_freeze_count``), and what it still walks.

    :return: ``frozen`` and ``tracked``
    :rtype: dict[str, int]
    """
    return {"frozen": gc.get_freeze_count(), "tracked": len(gc.get_objects())}


def copies_rows(context: JobContext, rows: int, grow: bool) -> int:
    """a copy's work, shaped like a hub broker's 12 MB copy: ``rows`` rows as Python dicts, written as JSON text, all
    let go but its length; then, when ``grow``, the worker reads as grown past ``shared_arrow._HAND_BACK_PAST`` until
    its next full collection, so it releases in place after this job, before its value goes back. Its private bytes are
    the test's figures (:class:`_ReadsGrown`), never this host's, so the bare side never releases and the grown side
    always does. The worker's ``private_bytes`` is replaced in the worker, never the test's process.

    :param rows: the rows
    :ptype rows: int
    :param grow: whether the worker reads as grown after it
    :ptype grow: bool
    :return: the JSON text's length
    :rtype: int
    """
    if not _GROWN.installed:
        shared_arrow.private_bytes = _GROWN.private_bytes
        gc.callbacks.append(_GROWN.collecting)
        _GROWN.installed = True
    records = [{"id": index, "name": f"row {index:07d}", "value": index * 0.5} for index in range(rows)]
    text = json.dumps(records)
    del records
    _GROWN.grown = grow
    return len(text)


def slows_release(context: JobContext, seconds: float) -> None:
    """make each later release in place after a grown :func:`copies_rows` take ``seconds`` more, as a large heap's full
    collection does.

    :param seconds: the added time
    :ptype seconds: float
    :return: nothing
    :rtype: None
    """
    _GROWN.slow = seconds


def releases_seen(context: JobContext) -> int:
    """the full collections that ended a growth :func:`copies_rows` made: each a release in place.

    :return: how many
    :rtype: int
    """
    return _GROWN.releases
