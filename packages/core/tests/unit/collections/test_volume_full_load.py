"""A full on the delta-files volume is written uncompressed, each part a state's rows each key once in key order, and
a copy on the worker backend loads it a part at a time as it is, never decoded or staged in the serving process
(0.96.2, Pace 2026-12-01).

The contract this pins (``volume_fulls``, ``shared_copy``'s as-is load):

- the writer's fold writes a part uncompressed (read off the volume, it allocates nothing: the file's own pages), its
  rows each key once and in the table's key order, and says so in the part's metadata;
- a part that says it is in key order and is not fails the load, loudly: the copy never re-sorts it silently;
- an older writer's full (zstd, its rows in any order) still loads, every row held;
- the serving process never reads a part's rows: they are the apply worker's to map;
- at 9,000,000 rows of lsf_projections' shape, the serving process's and the apply worker's private memory while the
  full loads stay about a part's, and the load's CPU, its processes' together, is within a multiple of the bare work
  for its rows, under what a load that decodes each part in the serving process costs (measured below).

Why (cobalt prod 2026-12-01): a reports pod reached 24-32 GiB and was OOMKilled. The serving process decoded each zstd
part into its own memory and held the whole table (2.6-3 GB) until its apply; the apply worker then took, cut and
sorted it again (``design-copy-memory.md`` in the reports repo).
"""

from __future__ import annotations

import asyncio
import functools
import gc
import os
import shutil
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")
pytest.importorskip("duckdb")

import numpy as np  # noqa: E402

from packages.core.tests.unit.collections import copy_hooks  # noqa: E402
from threetears.core.cache.duckdb import StagedChange  # noqa: E402
from threetears.core.collections import volume_fulls  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from threetears.core.collections.copy_stages import SharedCopyStages  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    DeltaFileUnreadableError,
    read_volume_file,
    write_volume_file,
)
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column  # noqa: E402
from threetears.core.collections.shared_copy import SharedCopyBackend  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullPart,
    FullTable,
    VolumeFulls,
    publish_full_manifest,
    read_full_part,
    write_full_part,
)
from threetears.core.shared_arrow import Parts, SharedArrowStore, private_bytes, read_version  # noqa: E402
from threetears.core.testing.calibrate import tree_cpu_seconds  # noqa: E402
from threetears.core.testing.loop_lateness import TimesApart  # noqa: E402
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402

_TABLE = "votes"
_KEY = ("state", "geo_id")
_FOLLOWED = FollowedTable(
    name=_TABLE,
    key=_KEY,
    columns=(
        Column(name="state", column_type=STRING_TYPE),
        Column(name="geo_id", column_type=BIGINT_TYPE),
        Column(name="votes", column_type=BIGINT_TYPE),
    ),
    scope=("state", "state:"),
    delta_files=True,
)


def _votes(state: str, geo_ids: list[int]) -> Any:
    return pa.table(
        {
            "state": pa.array([state] * len(geo_ids), pa.string()),
            "geo_id": pa.array(geo_ids, pa.int64()),
            "votes": pa.array([geo * 10 for geo in geo_ids], pa.int64()),
        }
    )


def _old_part(root: Path, scope: str, rows: Any, version: str) -> FullPart:
    """a part as a writer before 0.96.2 wrote it: zstd inside, its rows in the order folded (not key order), no word of
    order in its metadata."""
    file = f".fulls/parts/{_TABLE}/old-{scope.split(':')[1]}.arrow"
    (root / file).parent.mkdir(parents=True, exist_ok=True)
    held = rows.replace_schema_metadata(
        {
            b"threetears.full.table": _TABLE.encode(),
            b"threetears.full.version": version.encode(),
            b"threetears.full.scope": scope.encode(),
        }
    )
    with (root / file).open("wb") as sink:
        write_volume_file(sink, held, compression="zstd")  # every writer before 0.96.2 wrote zstd
    return FullPart(scope=scope, file=file, version=version, rows=rows.num_rows)


async def _loaded(root: Path, parts: tuple[FullPart, ...]) -> list[tuple[Any, ...]]:
    """the full of ``parts`` loaded by a copy on the worker backend, a table at a time as a start does; its rows."""
    manifest = publish_full_manifest(root, term=1, tables={_TABLE: FullTable(version="inc:9", parts=parts)})
    shared = await SharedCopy([_FOLLOWED]).started()
    try:
        copy = shared.copy

        async def apply_each(change: StagedChange) -> None:
            await copy.apply_staged([change])

        staged = await VolumeFulls(root, [_FOLLOWED]).stage(copy, manifest=manifest, apply_each=apply_each)
        assert not isinstance(staged, volume_fulls.FullAbsent)
        return await asyncio.to_thread(shared.rows, _TABLE)
    finally:
        await shared.close()


# --- what the writer writes ------------------------------------------------------------------------------------------


def test_a_full_part_is_written_uncompressed_its_rows_each_key_once_in_key_order(tmp_path: Path) -> None:
    """Flips if a full's part is written compressed (read off the volume, it is decoded into new memory), or its rows
    are written in the order folded rather than key order, or its metadata stops saying which key it is ordered by."""
    folded = _votes("TX", [3, 9, 1, 7])  # as the fold leaves them: the rows it kept, then the keys it merged
    part = write_full_part(tmp_path, _TABLE, "state:TX", folded, "inc:4", key=_KEY)
    pool = pa.default_memory_pool()
    before = pa.total_allocated_bytes()
    rows = read_volume_file(tmp_path / part.whole_file)
    allocated = pa.total_allocated_bytes() - before
    assert allocated == 0, (
        f"reading the part allocated {allocated} bytes: it was decoded, not mapped ({pool.backend_name})"
    )
    assert rows.column("geo_id").to_pylist() == [1, 3, 7, 9], "the part's rows are in key order"
    assert (rows.schema.metadata or {}).get(volume_fulls.ORDERED_METADATA) == b'["state", "geo_id"]'


def test_a_part_holding_a_key_twice_is_refused_by_the_writer(tmp_path: Path) -> None:
    """Flips if the writer writes a part naming a key twice: the copy would load both rows as the state's."""
    with pytest.raises(ValueError, match="once"):
        write_full_part(tmp_path, _TABLE, "state:TX", _votes("TX", [1, 2, 2]), "inc:4", key=_KEY)


# --- what the copy loads ---------------------------------------------------------------------------------------------


async def test_an_older_writers_zstd_full_in_any_order_still_loads_every_row(tmp_path: Path) -> None:
    """Flips if a full an older writer left on the volume (zstd, its rows in the order folded) stops loading: a writer
    folds only the states that change, so its parts stay current for a long time (expand, then contract)."""
    parts = (
        _old_part(tmp_path, "state:TX", _votes("TX", [5, 1, 3]), "inc:9"),
        _old_part(tmp_path, "state:GA", _votes("GA", [2, 1]), "inc:9"),
    )
    rows = await _loaded(tmp_path, parts)
    assert rows == [("GA", 1, 10), ("GA", 2, 20), ("TX", 1, 10), ("TX", 3, 30), ("TX", 5, 50)]


async def test_a_new_full_loads_every_row_as_written(tmp_path: Path) -> None:
    parts = (
        write_full_part(tmp_path, _TABLE, "state:TX", _votes("TX", [5, 1, 3]), "inc:9", key=_KEY),
        write_full_part(tmp_path, _TABLE, "state:GA", _votes("GA", [2, 1]), "inc:9", key=_KEY),
    )
    rows = await _loaded(tmp_path, parts)
    assert rows == [("GA", 1, 10), ("GA", 2, 20), ("TX", 1, 10), ("TX", 3, 30), ("TX", 5, 50)]


async def test_a_part_that_says_it_is_in_key_order_and_is_not_fails_the_load_loudly(tmp_path: Path) -> None:
    """Flips if the copy re-sorts a part its writer said was in key order: an order the writer broke is a bug to see,
    never one the copy hides by sorting a whole state in its apply worker."""
    good = write_full_part(tmp_path, _TABLE, "state:TX", _votes("TX", [1, 2, 3]), "inc:9", key=_KEY)
    lying = _votes("TX", [3, 1, 2]).replace_schema_metadata(
        read_volume_file(tmp_path / good.whole_file).schema.metadata
    )
    file = f".fulls/parts/{_TABLE}/lying.arrow"
    with (tmp_path / file).open("wb") as sink:
        write_volume_file(sink, lying)
    with pytest.raises(ValueError, match="key order"):
        await _loaded(tmp_path, (replace(good, file=file),))


async def test_a_damaged_part_or_one_of_other_rows_fails_the_load_in_the_apply_worker(tmp_path: Path) -> None:
    """Flips if the apply worker loads a part whose bytes fail their checksum, or one holding other than the rows its
    manifest says: checked in the serving process before 0.96.2, they are checked where the part is read now."""
    part = write_full_part(tmp_path, _TABLE, "state:TX", _votes("TX", [1, 2, 3]), "inc:9", key=_KEY)
    with pytest.raises(ValueError, match="its manifest says"):
        await _loaded(tmp_path, (replace(part, rows=4),))
    damaged = bytearray(await asyncio.to_thread((tmp_path / part.whole_file).read_bytes))
    damaged[len(damaged) // 2] ^= 0xFF
    (tmp_path / part.whole_file).write_bytes(bytes(damaged))
    with pytest.raises(DeltaFileUnreadableError):
        await _loaded(tmp_path, (part,))


async def test_the_serving_process_never_reads_a_parts_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if a start on the worker backend reads a part's rows in the serving process (0.96.1 decoded every part
    there and held the table until its apply): the apply worker maps them itself."""
    parts = (write_full_part(tmp_path, _TABLE, "state:TX", _votes("TX", [1, 2]), "inc:9", key=_KEY),)

    def refused(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the serving process read a part's rows")

    monkeypatch.setattr(volume_fulls, "read_full_part", refused)
    monkeypatch.setattr(volume_fulls, "read_volume_file", refused)
    assert await _loaded(tmp_path, parts) == [("TX", 1, 10), ("TX", 2, 20)]


# --- at election-night size ------------------------------------------------------------------------------------------

_LSF = "lsf_projections"
_DECIMAL = pa.decimal128(38, 12)
_LSF_SCHEMA = pa.schema(
    [
        ("state", pa.string()),
        ("run_id", pa.int64()),
        ("data_time", pa.timestamp("us", "UTC")),
        ("office", pa.string()),
        ("office_key", pa.string()),
        ("geo_level", pa.string()),
        ("geo_id", pa.string()),
        ("quantity", pa.string()),
        ("estimate", _DECIMAL),
        ("lower_95", _DECIMAL),
        ("upper_95", _DECIMAL),
        ("model_version", pa.string()),
        ("run_finished_at", pa.timestamp("us", "UTC")),
    ]
)
_LSF_KEY = ("state", "run_id", "office_key", "geo_level", "geo_id", "quantity")
_LSF_RULE = PartRule(_LSF, _LSF_KEY, scope_column="state", run_column="run_id")
_STATES = 51
#: lsf_projections' rows in cobalt prod (9,040,089), rounded
_ROWS = 9_000_000
#: Measured on the test pool, 2026-12-01, this test at 9,000,000 rows (1.10 GB of Arrow, 51 parts of ~22 MB):
#:
#: ======================  ==================================  ==========================================
#:                         94b42fefc (parts zstd, staged as    0.96.2 (parts uncompressed, handed by file,
#:                         rows in the serving process)        loaded as they are in the apply worker)
#: ======================  ==================================  ==========================================
#: the load               8.5 s                               1.8-2.0 s
#: serving process grew   1,399 MiB private (peak 1,593)      10 MiB private (peak 206-208)
#: apply worker peak      476 MiB private                     131-133 MiB private
#: ======================  ==================================  ==========================================
#:
#: the serving process's private memory may grow by this much while the full loads: under three parts' rows (each
#: 1/51 of the table) and the loop's own
_SERVING_BOUND = 64 << 20
#: the apply worker's peak private memory while it loads the table: its start (the fork server's copy-on-write pages,
#: most of the 131 MiB) and about a part's scratch
_WORKER_BOUND = 192 << 20
#: the most a full's load may cost in its processes' CPU against the bare work for its rows (:func:`_bare_load`),
#: each side its least over :data:`_ROUNDS` rounds run turn about.
#:
#: Why a multiple of a bare measured beside it, not seconds: the bound was 5.0 s of wall time (0.96.2 took 1.8-2.0 s on
#: the pool), and brooks-14th-mbp, a loaded laptop in the unit suite, took 6.7 s (PR #1386, 2026-12-02); a CPU burner
#: on every core of a 24-CPU Linux host took it to 5.2-6.9 s. Nor seconds of CPU: the same burners stretched the load's
#: CPU from 2.7-3.1 s to 4.0 s (cores shared), past what a load that decodes each part in the serving process costs on
#: the quiet host (5.1-5.9 s), so no figure in seconds holds both. The bare does the same bytes' plainest work on the
#: same host in the same run -- each part's checksum verified, its rows read off the volume and written into a shared
#: Arrow version -- so a host that stretches one stretches the other.
#:
#: Measured 2026-12-02 on a 24-CPU Linux host, this test: the load 1.8-2.2x its bare quiet (load 3.2 s of CPU, bare
#: 1.4-1.8 s; three runs), 2.4-2.6x with a CPU burner on every core (two runs; the load's processes stretch more than
#: the bare's one thread). A scratch edit that decodes every part in the serving process and stages its rows (the
#: backend's rows path, as 94b42fefc staged them, its parts uncompressed) read 3.6x and 4.4x quiet, 5.3x under the
#: burners, and failed each run; 94b42fefc itself, its parts zstd, took 4.3-4.7x 0.96.2's wall time on the pool. The
#: bound sits between: over the worst load seen, under the cheapest regression seen.
_BARE_MULTIPLE = 3.0
#: rounds of the load and its bare, turn about; each side is judged on its least
_ROUNDS = 3

_LSF_FOLLOWED = FollowedTable(
    name=_LSF,
    key=_LSF_KEY,
    columns=tuple(Column(name=name, column_type=STRING_TYPE) for name in _LSF_SCHEMA.names),
    scope=("state", "state:"),
    delta_files=True,
)


def _lsf_rows(state: int, rows: int) -> Any:
    """one state's rows, each key once, in key order as the writer writes a part."""
    at = np.arange(rows, dtype=np.int64)
    runs = 17_937_446_339_260 + at // 4_000
    geo = at % 4_000
    estimate = pc.cast(pa.array((at % 1_000_003) * 0.25), _DECIMAL)
    return pa.table(
        {
            "state": pa.array(np.full(rows, f"S{state:02d}")),
            "run_id": pa.array(runs),
            "data_time": pa.array(np.full(rows, 1_700_000_000_000_000), pa.timestamp("us", "UTC")),
            "office": pa.array(np.full(rows, "President")),
            "office_key": pa.array(np.full(rows, "2026-11-03-G-P")),
            "geo_level": pa.array(np.full(rows, "county")),
            "geo_id": pa.array(np.char.add("g", np.char.zfill(geo.astype("U4"), 4))),
            "quantity": pa.array(np.full(rows, "dem_share")),
            "estimate": estimate,
            "lower_95": estimate,
            "upper_95": estimate,
            "model_version": pa.array(np.full(rows, "v12")),
            "run_finished_at": pa.array(np.full(rows, 1_700_000_000_000_000), pa.timestamp("us", "UTC")),
        },
        schema=_LSF_SCHEMA,
    )


def _lsf_full(root: Path) -> tuple[FullPart, ...]:
    """the full's parts, a state at a time (the test holds one state's rows at once), as the writer writes them."""
    each = _ROWS // _STATES
    parts = []
    for state in range(_STATES):
        part = write_full_part(root, _LSF, f"state:S{state:02d}", _lsf_rows(state, each), "inc:1", key=_LSF_KEY)
        parts.append(replace(part, fingerprint=None))
    return tuple(parts)


async def _lsf_volume(root: Path) -> tuple[tuple[FullPart, ...], Any]:
    """the full written on the volume at ``root`` and its manifest published: its parts and the manifest."""
    parts = await asyncio.to_thread(_lsf_full, root)
    return parts, publish_full_manifest(root, term=1, tables={_LSF: FullTable(version="inc:1", parts=parts)})


@asynccontextmanager
async def _lsf_copy(shm: Path) -> AsyncIterator[tuple[SharedArrowStore, SharedCopyBackend, SharedCopyStages]]:
    """a copy of lsf_projections on the worker backend, started, its store at ``shm``; closed after."""
    store = SharedArrowStore(shm, max_bytes=8 << 30)
    backend = SharedCopyBackend(
        store, {_LSF: _LSF_SCHEMA}, {_LSF: _LSF_RULE}, merges=copy_hooks.MergesNone(), preload=(copy_hooks.__name__,)
    )
    copy = SharedCopyStages(backend)
    try:
        await copy.start()
        yield store, backend, copy
    finally:
        await copy.close()


async def _load(root: Path, manifest: Any, copy: SharedCopyStages) -> None:
    """the full of ``manifest`` loaded into ``copy`` a table at a time, as a start loads it."""

    async def apply_each(change: StagedChange) -> None:
        await copy.apply_staged([change])

    staged = await VolumeFulls(root, [_LSF_FOLLOWED]).stage(copy, manifest=manifest, apply_each=apply_each)
    assert not isinstance(staged, volume_fulls.FullAbsent)


def _held_rows(store: SharedArrowStore) -> int:
    """the rows of lsf_projections the store's current version holds."""
    current = store.current
    assert current is not None
    with read_version(store.root, current.name) as mapped:
        return int(mapped.tables[_LSF].num_rows)


def _bare_load(root: Path, parts: tuple[FullPart, ...], shm: Path) -> int:
    """the least a full's load can do with its rows, on one thread of this process: each part's checksum verified and
    its rows read off the volume (:func:`read_full_part`), then written into a shared Arrow version a part at a time --
    no copy, no apply worker, no key order checked, no state cut out.

    :return: the rows written
    """
    read: list[int] = []

    def rows_of(part: FullPart) -> Any:
        rows = read_full_part(root, part)
        read.append(rows.num_rows)
        return rows

    store = SharedArrowStore(shm, max_bytes=8 << 30)
    by_state = {str(part.scope).removeprefix("state:"): functools.partial(rows_of, part) for part in parts}
    store.publish("bare", {_LSF: Parts(schema=_LSF_SCHEMA, parts=by_state)})
    return sum(read)


class _PeakPrivate:
    """this process's peak private memory (``private_bytes``: Linux ``RssAnon``) sampled every 2 ms on a thread."""

    def __init__(self) -> None:
        self.peak = private_bytes()
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._sample, daemon=True)

    def _sample(self) -> None:
        while not self._done.wait(0.002):
            self.peak = max(self.peak, private_bytes())

    def __enter__(self) -> _PeakPrivate:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._done.set()
        self._thread.join()
        self.peak = max(self.peak, private_bytes())


@pytest.mark.skipif(not os.path.exists("/proc/self/status"), reason="private memory is RssAnon, Linux's alone")
async def test_a_nine_million_row_full_loads_with_about_a_part_of_private_memory_in_each_process(
    tmp_path: Path,
) -> None:
    """Flips if a full's load holds the table privately in the serving process (94b42fefc decoded every part there and
    held them until the table's apply) or in the apply worker (it took each state's rows, cut and sorted them). Its
    speed is bounded apart, against its bare (the test below)."""
    parts, manifest = await _lsf_volume(tmp_path / "volume")
    async with _lsf_copy(tmp_path / "shm") as (store, backend, copy):
        gc.collect()
        pa.default_memory_pool().release_unused()
        before = private_bytes()
        with _PeakPrivate() as serving:
            await _load(tmp_path / "volume", manifest, copy)
        worker = backend.worker_private_peak
        held = await asyncio.to_thread(_held_rows, store)
        grew = serving.peak - before
        said = (
            f"{_ROWS:,} rows: the serving process grew {grew / 2**20:.0f} MiB private (peak {serving.peak / 2**20:.0f} "
            f"MiB), the apply worker peaked at {worker / 2**20:.0f} MiB private"
        )
        print(said)
        assert held == _ROWS // _STATES * _STATES, said
        assert grew < _SERVING_BOUND, said
        assert worker < _WORKER_BOUND, said


# bounds a cost against its bare, measured beside it: run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_a_nine_million_row_full_loads_within_a_multiple_of_the_bare_work_for_its_rows(tmp_path: Path) -> None:
    """Flips if a full's load costs over :data:`_BARE_MULTIPLE` times the bare work for its rows (:func:`_bare_load`)
    in its processes' CPU (:func:`tree_cpu_seconds`: the apply worker's with the serving process's): a load that
    decodes each part in the serving process and stages its rows costs 3.6-5.3x (measured above), 94b42fefc more."""
    TimesApart.check("a full's load's and its bare's tree CPU")
    root = tmp_path / "volume"
    parts, manifest = await _lsf_volume(root)
    loads: list[float] = []
    bares: list[float] = []
    for round_ in range(_ROUNDS):
        gc.collect()
        began = tree_cpu_seconds()
        bare_rows = await asyncio.to_thread(_bare_load, root, parts, tmp_path / f"bare{round_}")
        bares.append(tree_cpu_seconds() - began)
        await asyncio.to_thread(shutil.rmtree, tmp_path / f"bare{round_}")
        async with _lsf_copy(tmp_path / f"shm{round_}") as (store, _, copy):
            gc.collect()
            began = tree_cpu_seconds()
            await _load(root, manifest, copy)
            loads.append(tree_cpu_seconds() - began)
            held = await asyncio.to_thread(_held_rows, store)
        await asyncio.to_thread(shutil.rmtree, tmp_path / f"shm{round_}")
        assert held == bare_rows == _ROWS // _STATES * _STATES, "the load and its bare did not write the same rows"
    load, bare = min(loads), min(bares)
    said = (
        f"{_ROWS:,} rows: the load {load:.2f} s of CPU, {load / bare:.1f}x its bare's {bare:.2f} s (at most "
        f"{_BARE_MULTIPLE}x); every round: loads {[round(each, 2) for each in loads]}, bares "
        f"{[round(each, 2) for each in bares]}"
    )
    print(said)
    assert load < _BARE_MULTIPLE * bare, said
