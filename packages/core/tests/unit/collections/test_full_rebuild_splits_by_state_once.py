"""A rebuild's publish splits each table's rows by state in one pass over the table, and the parts it writes are the
same files the per-state filter wrote.

Why (run 18, 2026-12-08, a pod started with an empty folder): the whole rebuild's publish took 249 s in its worker,
lsf_projections' ~126 s of it, the worker at 7.9 GiB. Its split by state was one ``is_in`` and one whole-table
``filter`` a state: 51 passes over lsf_projections' 12.57M rows, every state's rows held at once.

The pass count is read as every Arrow compute call ``delta_fold`` makes over an array as long as the table: the same
for 3 states as for 51, never one a state. The parts are compared with what the per-state filter (the code before this
change, kept here as the reference) writes through the same ``write_full_part``: the same states, rows, fingerprints,
and the files and pieces (their sizes, batches, rows in order and metadata; byte for byte but for the column
tokens every write draws fresh), for many states, one state, no rows, and a state column holding nulls.

The pass count sees only ``pyarrow.compute`` calls; a ``take`` over a table of many chunks passes over every chunk
too (run 19, 2026-12-08: a take a state over lsf_projections' 12,613 chunks, each part ~0.85 s later). So the publish
is also timed at the real number of chunks against one chunk a state, the same rows, and must cost about the same.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import numpy as np
import pytest

pa = pytest.importorskip("pyarrow")
pa_ipc = pytest.importorskip("pyarrow.ipc")
pc = pytest.importorskip("pyarrow.compute")
pytest.importorskip("duckdb")

from packages.core.tests.copy_workers_support import as_the_pool  # noqa: E402
from threetears.core.collections import delta_fold  # noqa: E402
from threetears.core.collections.delta_files import read_volume_file  # noqa: E402
from threetears.core.collections.delta_fold import FoldedTable, Folding, rebuild_round  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, TableSchema  # noqa: E402
from threetears.core.collections.volume_fulls import FullPart, current_full_manifest, write_full_part  # noqa: E402
from threetears.core.shared_arrow import COLUMN_TOKENS_KEY  # noqa: E402
from threetears.core.testing.calibrate import best_cpu_seconds  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402

_TOKEN = "inc:7"
#: a page of the read, as the rebuild's streams hand them: rows of a few states each, the states dealt across pages
_PAGE = 37


def _runs_table() -> FoldedTable:
    """a per-run table keyed by its state (lsf_projections' shape, small): each state's part also cut into pieces."""
    schema = TableSchema(
        name="runs",
        primary_key=("state", "race", "run"),
        columns=[
            Column("state", STRING_TYPE),
            Column("race", STRING_TYPE),
            Column("run", BIGINT_TYPE),
            Column("at", BIGINT_TYPE),
            Column("votes", BIGINT_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
    )
    return FoldedTable.of(schema, scope=("state", "state:"), runs=("run", "at"))


def _results_table() -> FoldedTable:
    """AP results as reports keeps them: keyed by the race, the state in a row column outside the key, which may be
    null."""
    schema = TableSchema(
        name="results",
        primary_key=("office_key", "candidate"),
        columns=[
            Column("office_key", STRING_TYPE),
            Column("candidate", STRING_TYPE),
            Column("join_state_code", STRING_TYPE, nullable=True),
            Column("votes", BIGINT_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
        delta_scope="join_state_code",
    )
    return FoldedTable.of(schema, scope=("join_state_code", "state:"))


def _runs_rows(states: int, rows: int) -> Any:
    """``rows`` rows over ``states`` states, read as the rebuild reads them: each state's rows in key order, the states
    dealt in turn across the pages (a stream a part of the states)."""
    state = [f"S{index % states:02d}" for index in range(rows)]
    serial = [index // states for index in range(rows)]
    return pa.table(
        {
            "state": pa.array(state, pa.string()),
            "race": pa.array([f"r{number % 5}" for number in serial], pa.string()),
            "run": pa.array([number // 5 for number in serial], pa.int64()),
            "at": pa.array([1_000 + number for number in serial], pa.int64()),
            "votes": pa.array([None if number % 11 == 0 else number * 3 for number in serial], pa.int64()),
        }
    )


def _results_rows() -> Any:
    """AP results of three states and rows with no state, the null rows between the others."""
    codes = ["TX", None, "GA", "TX", None, "PA", "GA", "TX"] * 20
    return pa.table(
        {
            "office_key": pa.array([f"o{index // 4}" for index in range(len(codes))], pa.string()),
            "candidate": pa.array([f"c{index % 4}" for index in range(len(codes))], pa.string()),
            "join_state_code": pa.array(codes, pa.string()),
            "votes": pa.array(list(range(len(codes))), pa.int64()),
        }
    )


def _staged(root: Path, name: str, rows: Any) -> tuple[str, ...]:
    """the rows as a rebuild's stream files: two files, pages of :data:`_PAGE` rows (the rebuild's own file form)."""
    files = []
    half = rows.num_rows // 2
    for index, piece in enumerate((rows.slice(0, half), rows.slice(half))):
        file = f".fulls/rebuild/{name}-{index}.arrow"
        (root / file).parent.mkdir(parents=True, exist_ok=True)
        with pa.OSFile(str(root / file), "wb") as sink, pa_ipc.new_file(sink, rows.schema) as writer:
            for batch in piece.to_batches(max_chunksize=_PAGE):
                writer.write_batch(batch)
        files.append(file)
    return tuple(files)


def _rebuilt(root: Path, table: FoldedTable, rows: Any) -> tuple[FullPart, ...]:
    """the parts a rebuild round publishes of the rows."""
    files = _staged(root, table.name, rows)
    outcome = as_the_pool(
        rebuild_round,
        str(root),
        1,
        (table.plain(),),
        ((table.name, files, _TOKEN, rows.num_rows),),
        None,
        (),
        (),
        (),
        "keep",
    )
    assert outcome[0] == "rebuilt", outcome
    manifest = current_full_manifest(root)
    assert manifest is not None
    return manifest.tables[table.name].parts


def _per_state_filter(root: Path, table: FoldedTable, rows: Any) -> tuple[FullPart, ...]:
    """the parts as the publish wrote them before this change: one ``is_in`` and one whole-table ``filter`` a state,
    every state's rows held, then written in the states' order."""
    folding = Folding.of(table.plain())
    assert folding.scope_column is not None
    rows = rows.select(list(folding.columns)).replace_schema_metadata(None)
    values = rows.column(folding.scope_column)
    by_state: dict[str, list[Any]] = {}
    for value in pc.unique(values).to_pylist():
        by_state.setdefault(folding.scope_of(value), []).append(value)
    states = [
        (state, rows.filter(pc.is_in(values, value_set=pa.array(named, values.type))))
        for state, named in by_state.items()
    ]
    return tuple(
        write_full_part(
            root,
            folding.name,
            scope,
            held.select(list(folding.columns)),
            _TOKEN,
            key=folding.key,
            scope_column=folding.scope_column,
            runs=folding.runs,
            stored=folding.stored,
        )
        for scope, held in sorted(states, key=lambda state: str(state[0]))
        if held.num_rows
    )


def _assert_same_file(made: Path, was: Path, scope: str | None) -> None:
    """the same file but for its column tokens, which every write draws fresh (``shared_arrow.stamped``), so two writes
    of the same rows never match byte for byte: the same size, batches, rows in order, schema and other metadata."""
    assert made.stat().st_size == was.stat().st_size, scope
    new, old = read_volume_file(made), read_volume_file(was)
    assert [batch.num_rows for batch in new.to_batches()] == [batch.num_rows for batch in old.to_batches()], scope
    assert new.equals(old), scope
    new_meta, old_meta = dict(new.schema.metadata or {}), dict(old.schema.metadata or {})
    assert (COLUMN_TOKENS_KEY in new_meta) == (COLUMN_TOKENS_KEY in old_meta), scope
    new_meta.pop(COLUMN_TOKENS_KEY, None)
    old_meta.pop(COLUMN_TOKENS_KEY, None)
    assert new_meta == old_meta, scope


def _assert_same(new_root: Path, new: tuple[FullPart, ...], old_root: Path, old: tuple[FullPart, ...]) -> None:
    assert [part.scope for part in new] == [part.scope for part in old]
    for made, was in zip(new, old, strict=True):
        assert (made.rows, made.fingerprint, made.layout, made.part, made.version) == (
            was.rows,
            was.fingerprint,
            was.layout,
            was.part,
            was.version,
        ), made.scope
        assert made.file is not None and was.file is not None
        _assert_same_file(new_root / made.file, old_root / was.file, made.scope)
        assert len(made.pieces) == len(was.pieces), made.scope
        for piece, then in zip(made.pieces, was.pieces, strict=True):
            assert (piece.part, piece.rows, piece.first, piece.last, piece.newest, piece.bytes) == (
                then.part,
                then.rows,
                then.first,
                then.last,
                then.newest,
                then.bytes,
            ), made.scope
            _assert_same_file(new_root / piece.file, old_root / then.file, made.scope)


@pytest.mark.parametrize(("states", "rows"), [(51, 51 * 40), (1, 300)], ids=["many-states", "one-state"])
def test_the_parts_are_the_files_the_per_state_filter_wrote(tmp_path: Path, states: int, rows: int) -> None:
    """Flips if the one-pass split hands any state other rows, or its rows in another order, than the per-state
    filter did: a part's rows, fingerprint, file bytes or pieces differ from the reference's."""
    table = _runs_table()
    held = _runs_rows(states, rows)
    new = _rebuilt(tmp_path / "new", table, held)
    old = _per_state_filter(tmp_path / "old", table, held)
    assert len(new) == states and any(part.pieces for part in new)
    _assert_same(tmp_path / "new", new, tmp_path / "old", old)


def test_a_table_of_no_rows_publishes_no_part(tmp_path: Path) -> None:
    """Flips if a rebuilt table of no rows (no state at all) publishes a part, or fails."""
    table = _runs_table()
    new = _rebuilt(tmp_path / "new", table, _runs_rows(3, 0))
    assert new == ()
    assert _per_state_filter(tmp_path / "old", table, _runs_rows(3, 0)) == ()


def test_rows_of_no_state_are_one_part_as_the_filter_gave_them(tmp_path: Path) -> None:
    """Flips if rows whose state column is null (a table scoped by a row column) are lost, split apart, or put with
    another state's rows: they are the part the filter gave them (``state:None``), in the same order."""
    table = _results_table()
    held = _results_rows()
    new = _rebuilt(tmp_path / "new", table, held)
    old = _per_state_filter(tmp_path / "old", table, held)
    assert "state:None" in {part.scope for part in new}
    assert sum(part.rows for part in new) == held.num_rows
    _assert_same(tmp_path / "new", new, tmp_path / "old", old)


class _Counted:
    """``pyarrow.compute`` as ``delta_fold`` calls it, each call over an array (or table) of ``rows`` entries counted:
    one pass over the table."""

    def __init__(self, rows: int) -> None:
        self.rows = rows
        self.passes = 0

    def __getattr__(self, name: str) -> Any:
        function = getattr(pc, name)
        if not callable(function):
            return function

        def counted(*args: Any, **kwargs: Any) -> Any:
            if any(len(arg) == self.rows for arg in (*args, *kwargs.values()) if hasattr(arg, "__len__")):
                self.passes += 1
            return function(*args, **kwargs)

        return counted


def _passes(root: Path, states: int, rows: int, monkeypatch: pytest.MonkeyPatch) -> int:
    counted = _Counted(rows)
    with monkeypatch.context() as patched:
        patched.setattr(delta_fold, "pc", counted)
        parts = _rebuilt(root, _runs_table(), _runs_rows(states, rows))
    assert len(parts) == states
    return counted.passes


def test_the_split_passes_over_the_table_do_not_grow_with_its_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the publish passes over a table once a state (run 18, 2026-12-08: 51 passes over lsf_projections'
    12.57M rows, 249 s for the publish): the passes for 51 states must be those for 3, a few in all."""
    rows = 51 * 3 * 20
    few = _passes(tmp_path / "few", 3, rows, monkeypatch)
    many = _passes(tmp_path / "many", 51, rows, monkeypatch)
    assert many == few, f"the split passes over the table {many} times for 51 states, {few} for 3: one a state"
    assert many <= 5, f"the split passes over the table {many} times"


#: the chunks lsf_projections' rows are once the rebuild maps and joins its staged files (run 19, 2026-12-08): 12.57M
#: rows read in pages of 999 rows (``DEFAULT_PAGE_SIZE``: the hub announced no reply cap), each page one write of its
#: stream's file, so one chunk: 12,586 pages, and a short page where each stream's state ends. Measured on that shape
#: staged as the rebuild stages it: 12,613
_REAL_CHUNKS = 12_613
#: the streams a big table's read is split into (run 19: lsf_projections read by 49)
_STREAMS = 49
#: the states of the chunk test
_STATES = 51
#: the rows a page of the chunk test: few, so that its publish is mostly the work a chunk costs, not a row
_PAGE_ROWS = 2


def _state_runs(state: int, rows: int) -> Any:
    """one state's rows of the per-run table, in key order."""
    serial = np.arange(rows, dtype=np.int64)
    return pa.table(
        {
            "state": pa.array(np.full(rows, f"S{state:02d}"), pa.string()),
            "race": pa.array(np.full(rows, "r0"), pa.string()),
            "run": pa.array(serial),
            "at": pa.array(serial + 1_000),
            "votes": pa.array(serial * 3),
        }
    )


def _staged_by_state(root: Path, sizes: list[int], page: int) -> tuple[str, ...]:
    """rows of ``sizes[i]`` rows a state staged as a rebuild's read stages them: the states dealt in turn across
    :data:`_STREAMS` streams, each stream's file its states' rows in key order, a write (a chunk once mapped) a page of
    ``page`` rows."""
    streams: list[list[int]] = [[] for _ in range(_STREAMS)]
    for state in range(len(sizes)):
        streams[state % _STREAMS].append(state)
    schema = _state_runs(0, 0).schema
    files = []
    for number, states in enumerate(streams):
        file = f".fulls/rebuild/runs-{number}.arrow"
        (root / file).parent.mkdir(parents=True, exist_ok=True)
        with pa.OSFile(str(root / file), "wb") as sink, pa_ipc.new_file(sink, schema) as writer:
            for state in states:
                for batch in _state_runs(state, sizes[state]).to_batches(max_chunksize=page):
                    writer.write_batch(batch)
        files.append(file)
    return tuple(files)


def _chunks(root: Path, files: tuple[str, ...]) -> int:
    """the chunks the staged files are once mapped and joined, as ``rebuild_round`` maps and joins them."""
    tables = []
    for file in files:
        with pa.memory_map(str(root / file)) as source:
            tables.append(pa_ipc.open_file(source).read_all())
    return int(pa.concat_tables(tables).column("state").num_chunks)


def _staged_publishes(root: Path, page: int, publishes: int) -> list[tuple[Path, tuple[str, ...]]]:
    """``publishes`` copies of the same rows, :data:`_STATES` states of whole pages, :data:`_REAL_CHUNKS` pages of
    :data:`_PAGE_ROWS` rows in all, staged in pages of ``page`` rows: each copy a rebuild's to publish once (it deletes
    what it staged)."""
    sizes = [
        (_REAL_CHUNKS // _STATES + (1 if state < _REAL_CHUNKS % _STATES else 0)) * _PAGE_ROWS
        for state in range(_STATES)
    ]
    staged = []
    for copy in range(publishes):
        files = _staged_by_state(root / str(copy), sizes, page)
        staged.append((root / str(copy), files))
    return staged


async def _publish_cpu_seconds(staged: list[tuple[Path, tuple[str, ...]]]) -> float:
    """the CPU the fastest of the publishes of the staged copies spent (``best_cpu_seconds``: the first discarded),
    each rebuild's whole publish on a thread, as the worker's thread runs it, never on the loop."""
    table = _runs_table()
    rows = _REAL_CHUNKS * _PAGE_ROWS
    left = iter(staged)

    def publish() -> None:
        root, files = next(left)
        outcome = as_the_pool(
            rebuild_round,
            str(root),
            1,
            (table.plain(),),
            ((table.name, files, _TOKEN, rows),),
            None,
            (),
            (),
            (),
            "keep",
        )
        assert outcome[0] == "rebuilt", outcome

    async def timed() -> None:
        await asyncio.to_thread(publish)

    return await best_cpu_seconds(timed, runs=len(staged) - 1)


# times the publish on this host: run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_a_states_part_costs_no_pass_over_the_tables_chunks(tmp_path: Path) -> None:
    """Flips if publishing a rebuilt table passes over all its chunks once a state (run 19, 2026-12-08: each state's
    rows one ``take`` over the whole table, lsf_projections' 12,613 chunks, a pass over every chunk of every column a
    state; its publish 125.6 s to 157.3 s, every part ~0.85 s later whatever its rows). The same rows of 51 states,
    staged as the rebuild stages them, at the real number of chunks against one page a state: the publish must cost
    about the same. Measured 2026-12-08 (an M4 under macOS, load ~5), CPU seconds: a take a state, 12,613 chunks
    1.22-1.28 s against 51 chunks' 0.53 s; gathered by group, 0.55 s against 0.49-0.55 s."""
    runs = 4
    many = await asyncio.to_thread(_staged_publishes, tmp_path / "many", _PAGE_ROWS, runs + 1)
    few = await asyncio.to_thread(_staged_publishes, tmp_path / "few", _REAL_CHUNKS * _PAGE_ROWS, runs + 1)
    assert await asyncio.to_thread(_chunks, *many[0]) == _REAL_CHUNKS
    assert await asyncio.to_thread(_chunks, *few[0]) == _STATES
    many_seconds = await _publish_cpu_seconds(many)
    few_seconds = await _publish_cpu_seconds(few)
    said = f"published in {_REAL_CHUNKS:,} chunks {many_seconds:.3f} s, in {_STATES} chunks {few_seconds:.3f} s"
    print(said)
    assert many_seconds <= 1.5 * few_seconds + 0.05, f"a state's part passes over the table's chunks: {said}"
