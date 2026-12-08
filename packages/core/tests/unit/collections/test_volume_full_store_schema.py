"""The writer writes each state's part in exactly the columns the copy holds (``delta_fold.FoldedTable.store``): the
L3 bookkeeping columns left out, NUMERIC text cast to the copy's decimal, the copy's own computed columns computed by
the very hook the copy runs (``FoldedTable.computed``). The copy then takes each such file as its part, byte for byte
(Pace, 2026-12-02: the writer writes the very columns the pod holds). Why: the reports wiring test saw
``parts_adopted`` 0 for every table, the fold's file never equalling the copy's schema.

The contract this pins (``volume_fulls.write_full_part``'s ``stored``, ``delta_fold._as_stored``,
``shared_copy._store_part_file``, ``SharedCopyBackend._tiered_before``):

- a state's store piece holds the copy's schema and nothing else; the copy serves it as its bytes (``parts_adopted``
  the piece count), its computed values those the copy computes itself from an older writer's full;
- a row marked gone, or a value the store's type cannot hold, fails the write;
- the fold's file, its fingerprint and the schema check the fold makes by it stay the fold's columns;
- a per-run table's pieces are taken as cut below the copy's tier floor;
- an older consumer (no store schema) writes and loads as before.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")

import numpy as np  # noqa: E402

from packages.core.tests.unit.collections import copy_computed  # noqa: E402
from packages.core.tests.unit.collections.copy_computed import (  # noqa: E402
    SNAPSHOTS_KEY,
    STORED,
    STORED_SCHEMA,
    STORED_COLUMNS,
)
from threetears.core.cache.duckdb import StagedChange  # noqa: E402
from threetears.core.collections import shared_copy, volume_fulls  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.copy_parts import (  # noqa: E402
    RUN_LIST_KEY,
    PartDeclaration,
    PartRule,
    run_list_of,
    tier_of,
)
from threetears.core.collections.delta_files import read_volume_file  # noqa: E402
from threetears.core.collections.delta_fold import FoldedTable, Folding  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    BOOL_TYPE,
    DATETIMETZ_TYPE,
    NUMERIC_TYPE,
    STRING_TYPE,
    Column,
    rail_arrow_types,
)
from threetears.core.collections.shared_copy import held_parts  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    PIECES_LAYOUT,
    STORE_LAYOUT,
    FullManifest,
    FullPart,
    FullTable,
    VolumeFulls,
    other_columns_parts,
    publish_full_manifest,
    take_segment,
    write_full_part,
)
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402

#: L3's bookkeeping columns, as every stamped table holds them
_BOOKKEEPING = (
    Column(name="source_version", column_type=STRING_TYPE),
    Column(name="date_created", column_type=DATETIMETZ_TYPE),
    Column(name="date_updated", column_type=DATETIMETZ_TYPE),
    Column(name="epoch", column_type=BIGINT_TYPE),
    Column(name="gone", column_type=BOOL_TYPE),
)
#: L3's columns of the stored snapshots: NUMERIC (text on the rail), the five bookkeeping columns
_L3 = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="office_key", column_type=STRING_TYPE),
    Column(name="candidate_id", column_type=BIGINT_TYPE),
    Column(name="upload", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=NUMERIC_TYPE, precision=12, scale=2),
    *_BOOKKEEPING,
)
#: the fold's columns as the rail types them
_FOLD = pa.schema(list(rail_arrow_types(_L3).items()))
_HOOKS = STORED_COLUMNS
#: the hooks by the name the fold's worker takes them by
_HOOKS_NAME = f"{copy_computed.__name__}:STORED_COLUMNS"
_FOLDED = FoldedTable(
    name=STORED,
    key=SNAPSHOTS_KEY,
    columns=tuple(_FOLD.names),
    scope=("state", "state:"),
    store=STORED_SCHEMA,
    computed=_HOOKS_NAME,
)
_FOLLOWED = FollowedTable(
    name=STORED,
    key=SNAPSHOTS_KEY,
    columns=(
        Column(name="state", column_type=STRING_TYPE),
        Column(name="office_key", column_type=STRING_TYPE),
        Column(name="candidate_id", column_type=BIGINT_TYPE),
        Column(name="upload", column_type=BIGINT_TYPE),
        Column(name="votes", column_type=NUMERIC_TYPE, precision=12, scale=2),
    ),
    scope=("state", "state:"),
    delta_files=True,
    l3_kinds=tuple((column.name, column.column_type) for column in _L3),
)
_TRAILER = 32 + len(b"3tsha256")


def _bookkept(rows: dict[str, Any], count: int) -> Any:
    """``rows`` with L3's bookkeeping columns beside them, each row live."""
    stamp = np.datetime64("2026-11-04T01:00:00", "us")
    return pa.table(
        {
            **rows,
            "source_version": pa.array(np.full(count, "v1"), pa.string()),
            "date_created": pa.array(np.full(count, stamp), pa.timestamp("us", tz="UTC")),
            "date_updated": pa.array(np.full(count, stamp), pa.timestamp("us", tz="UTC")),
            "epoch": pa.array(np.arange(count, dtype=np.int64)),
            "gone": pa.array(np.zeros(count, dtype=bool)),
        }
    )


def _snapshots(state: str, uploads: int = 3, candidates: int = 4) -> Any:
    """a state's uploads of its candidates, in key order, as the fold holds them."""
    candidate = np.repeat(np.arange(candidates, dtype=np.int64), uploads)
    upload = np.tile(np.arange(1, uploads + 1, dtype=np.int64), candidates)
    count = len(upload)
    return _bookkept(
        {
            "state": pa.array(np.full(count, state), pa.string()),
            "office_key": pa.array(np.full(count, "G"), pa.string()),
            "candidate_id": pa.array(candidate),
            "upload": pa.array(upload),
            "votes": pa.array(np.char.add((upload * 100 + candidate).astype(str), ".25"), pa.string()),
        },
        count,
    ).cast(_FOLD)


def _written(root: Path, state: str, rows: Any, folded: FoldedTable | None = _FOLDED) -> FullPart:
    """a state's part as the fold writes it, with ``folded``'s store schema (None: an older consumer's, none)."""
    stored = None if folded is None else folded.as_stored
    return write_full_part(
        root, STORED, f"state:{state}", rows, "inc:4", key=SNAPSHOTS_KEY, scope_column="state", stored=stored
    )


class _Applied(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.adopted: list[int] = []
        #: per change, the pieces whose run list the copy made from their own runs (an older writer's, no list)
        self.listed_from_rows: list[int] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage() == "copy applied a change":
            said = getattr(record, "extra_data", None) or {}
            self.adopted.append(int(said.get("parts_adopted", 0)))
            self.listed_from_rows.append(int(said.get("pieces_listed_from_rows", 0)))


def _copy(rules: dict[str, PartRule] | None = None, **kwargs: Any) -> SharedCopy:
    return SharedCopy(
        [kwargs.pop("followed", _FOLLOWED)],
        rules=rules or {STORED: PartRule(STORED, SNAPSHOTS_KEY, scope_column="state")},
        schemas={STORED: kwargs.pop("schema", STORED_SCHEMA)},
        columns=kwargs.pop("columns", _HOOKS),
        preload=(copy_computed.__name__,),
        **kwargs,
    )


async def _load(shared: SharedCopy, root: Path, manifest: FullManifest) -> _Applied:
    applied = _Applied()
    logger = logging.getLogger(shared_copy.__name__)
    level = logger.level
    logger.addHandler(applied)
    logger.setLevel(logging.INFO)
    try:
        copy = shared.copy

        async def apply_each(change: StagedChange) -> None:
            await copy.apply_staged([change])

        staged = await VolumeFulls(root, [_FOLLOWED]).stage(copy, manifest=manifest, apply_each=apply_each)
        assert not isinstance(staged, volume_fulls.FullAbsent)
    finally:
        logger.removeHandler(applied)
        logger.setLevel(level)
    return applied


def _served(shared: SharedCopy, table: str = STORED) -> dict[str, bytes]:
    with shared.store.lease() as version:
        return {part: path.read_bytes() for part, path in held_parts(shared.store.root, version.name, table).items()}


def _body(root: Path, file: str) -> bytes:
    return (root / file).read_bytes()[:-_TRAILER]


def _as_written(served: bytes, written: bytes, run: str) -> bool:
    """whether a served per-run part is the writer's piece as it is: one record batch, the same rows and columns, the
    same schema metadata (the writer's column tokens among it), and in its footer one thing more, the piece's run list,
    naming exactly its runs and each run's rows. Why not byte for byte (order C6): the copy writes the list an older
    writer's piece lacks into the adopted part's footer, so the copy can route its state by run list."""
    served_file = pa.ipc.open_file(pa.BufferReader(served))
    served_rows = served_file.read_all()
    written_rows = pa.ipc.open_file(pa.BufferReader(written)).read_all()
    served_said = dict(served_rows.schema.metadata or {})
    listed = run_list_of(served_said)
    served_said.pop(RUN_LIST_KEY, None)
    if listed is None or served_file.num_record_batches != 1 or served_said != dict(written_rows.schema.metadata or {}):
        return False
    runs, counts = np.unique(written_rows.column(run).to_numpy(), return_counts=True)
    return bool(
        served_rows.replace_schema_metadata(None).equals(written_rows.replace_schema_metadata(None))
        and listed.column("run").to_pylist() == runs.tolist()
        and listed.column("rows").to_pylist() == counts.tolist()
    )


# --- what the writer writes ------------------------------------------------------------------------------------------


async def test_a_state_in_the_copys_columns_is_adopted_with_the_values_the_copy_computes(tmp_path: Path) -> None:
    """Flips if the writer's part keeps a bookkeeping column, keeps NUMERIC as text, lacks a computed column, or the
    copy converts it (reads, casts, computes and writes it again) rather than taking its bytes: each state's piece
    must be the copy's schema, served byte for byte, ``parts_adopted`` the piece count; and its computed values (a
    row-local label, a within-state rank) must be those the copy computes itself from an older writer's full."""
    tx = await asyncio.to_thread(_written, tmp_path, "TX", _snapshots("TX"))
    ga = await asyncio.to_thread(_written, tmp_path, "GA", _snapshots("GA", uploads=2))
    for part in (tx, ga):
        assert part.layout == PIECES_LAYOUT and len(part.pieces) == 1 and not part.pieces[0].tier
        assert read_volume_file(tmp_path / part.pieces[0].file).schema.equals(STORED_SCHEMA)
    manifest = publish_full_manifest(tmp_path, term=1, tables={STORED: FullTable(version="inc:4", parts=(tx, ga))})
    shared = await _copy().started()
    try:
        applied = await _load(shared, tmp_path, manifest)
        served = await asyncio.to_thread(_served, shared)
        rows = await asyncio.to_thread(shared.rows, STORED)
    finally:
        await shared.close()
    assert served == {part.pieces[0].part: _body(tmp_path, part.pieces[0].file) for part in (tx, ga)}
    assert sum(applied.adopted) == 2, applied.adopted
    # the same rows as an older writer wrote them (the fold's columns): the copy converts and computes them itself
    old = tmp_path / "old"
    old_tx = await asyncio.to_thread(_written, old, "TX", _snapshots("TX"), None)
    old_ga = await asyncio.to_thread(_written, old, "GA", _snapshots("GA", uploads=2), None)
    old_manifest = publish_full_manifest(
        old, term=1, tables={STORED: FullTable(version="inc:4", parts=(old_tx, old_ga))}
    )
    converting = await _copy().started()
    try:
        old_applied = await _load(converting, old, old_manifest)
        computed = await asyncio.to_thread(converting.rows, STORED)
    finally:
        await converting.close()
    assert sum(old_applied.adopted) == 0, "the fold's columns are never the copy's: converted"
    assert rows == computed, "the writer's computed values are the copy's own"
    assert {row[STORED_SCHEMA.names.index("most_recent_ind")] for row in rows} == {1, 2, 3}


def test_a_row_marked_gone_fails_the_write(tmp_path: Path) -> None:
    """Flips if a row marked gone is written into the store's part (served as a live row) or dropped silently: a full
    holds none (the fold applies deletes as markers, the rebuild reads live rows), so one is the fold's error."""
    rows = _snapshots("TX")
    gone = rows.set_column(
        rows.schema.get_field_index("gone"), "gone", pa.array([True] + [False] * (rows.num_rows - 1))
    )
    with pytest.raises(ValueError, match="marked gone"):
        _written(tmp_path, "TX", gone)


def test_a_value_the_store_type_cannot_hold_fails_the_write(tmp_path: Path) -> None:
    """Flips if a NUMERIC text past the store's decimal is written some other way (cast unsafely, nulled, kept as
    text): the write fails, saying which column."""
    rows = _snapshots("TX")
    votes = pa.array(["1e40"] + ["1.25"] * (rows.num_rows - 1), pa.string())
    with pytest.raises(ValueError, match="votes"):
        _written(tmp_path, "TX", rows.set_column(rows.schema.get_field_index("votes"), "votes", votes))


def test_the_folds_file_and_fingerprint_stay_the_folds_columns(tmp_path: Path) -> None:
    """Flips if the store schema changes the file the fold reads back (its next round's held rows, its carry), the
    fingerprint the fold's schema check and a copy's drift check read, or makes the fold see its own parts as over
    other columns (``other_columns_parts``, which starts a table fresh)."""
    rows = _snapshots("TX")
    stored = _written(tmp_path, "TX", rows)
    plain = _written(tmp_path, "TX", rows, None)
    assert read_volume_file(tmp_path / stored.whole_file).schema.names == _FOLD.names
    assert stored.fingerprint == plain.fingerprint
    kinds = tuple((column.name, column.column_type) for column in _L3)
    assert other_columns_parts(FullTable(version="inc:4", parts=(stored,)), kinds) == ()
    assert FullPart.decode(stored.encode()) == stored


def test_an_older_consumer_writes_and_reads_as_before(tmp_path: Path) -> None:
    """Flips if a fold given no store schema (an older consumer's, or an older writer's plain table) writes anything
    but the one store-layout file it always wrote."""
    part = _written(tmp_path, "TX", _snapshots("TX"), None)
    assert part.layout == STORE_LAYOUT and not part.pieces
    assert read_volume_file(tmp_path / part.whole_file).schema.names == _FOLD.names
    older = _FOLDED.plain()
    assert Folding.of(older[:8]).store is None and Folding.of(older[:8]).stored is None
    assert Folding.of(older).store == STORED_SCHEMA


# --- a small per-run table -------------------------------------------------------------------------------------------

_RUNS_TABLE = "small_runs"
_RUNS_KEY = ("state", "run", "race")
_RUNS_FOLLOWED = FollowedTable(
    name=_RUNS_TABLE,
    key=_RUNS_KEY,
    columns=(
        Column(name="state", column_type=STRING_TYPE),
        Column(name="run", column_type=BIGINT_TYPE),
        Column(name="race", column_type=BIGINT_TYPE),
        Column(name="at", column_type=STRING_TYPE),
    ),
    scope=("state", "state:"),
    delta_files=True,
    runs=("run", "at"),
    l3_kinds=(
        ("state", STRING_TYPE),
        ("run", BIGINT_TYPE),
        ("race", BIGINT_TYPE),
        ("at", STRING_TYPE),
        *((column.name, column.column_type) for column in _BOOKKEEPING),
    ),
)
_RUNS_STORE = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run", pa.int64()),
        pa.field("race", pa.int64()),
        pa.field("at", pa.string()),
    ]
)


def _run_rows(state: str, runs: int, races: int) -> Any:
    run = np.repeat(np.arange(1, runs + 1, dtype=np.int64), races)
    race = np.tile(np.arange(races, dtype=np.int64), runs)
    count = len(run)
    return _bookkept(
        {
            "state": pa.array(np.full(count, state), pa.string()),
            "run": pa.array(run),
            "race": pa.array(race),
            "at": pa.array(np.char.add("2026-11-04T00:00:", np.char.zfill(run.astype(str), 2)), pa.string()),
        },
        count,
    )


async def test_a_small_per_run_tables_pieces_are_taken_as_cut_below_the_tier_floor(tmp_path: Path) -> None:
    """Flips if a per-run table under the copy's tier floor (``copy_parts.TIER_FLOOR_BYTES``) has the writer's pieces
    re-cut into a part a state (its rule untiered refuses tier parts): the copy holds a pieced table in tiers at any
    size and serves each piece as written, none converted (:func:`_as_written`: only its footer gains the run list the
    copy made from the piece's own runs, since order C6)."""
    rows = _run_rows("TX", runs=40, races=50)
    folded = FoldedTable(
        name=_RUNS_TABLE,
        key=_RUNS_KEY,
        columns=tuple(rows.column_names),
        scope=("state", "state:"),
        runs=("run", "at"),
        store=_RUNS_STORE,
    )
    part = await asyncio.to_thread(
        write_full_part,
        tmp_path,
        _RUNS_TABLE,
        "state:TX",
        rows,
        "inc:4",
        key=_RUNS_KEY,
        scope_column="state",
        runs=("run", "at"),
        stored=folded.as_stored,
    )
    assert part.layout == PIECES_LAYOUT and all(piece.tier for piece in part.pieces) and len(part.pieces) >= 1
    assert rows.nbytes < 16 << 20, "under the tier floor"
    declared = PartDeclaration(tables=(_RUNS_FOLLOWED,), runs={_RUNS_TABLE: "run"})
    manifest = publish_full_manifest(tmp_path, term=1, tables={_RUNS_TABLE: FullTable(version="inc:4", parts=(part,))})
    shared = await SharedCopy(
        [_RUNS_FOLLOWED], rules=dict(declared.rules()), schemas={_RUNS_TABLE: _RUNS_STORE}, declared=declared
    ).started()
    applied = _Applied()
    logger = logging.getLogger(shared_copy.__name__)
    level = logger.level
    logger.addHandler(applied)
    logger.setLevel(logging.INFO)
    left: dict[str, Any] = {}
    try:
        copy = shared.copy

        async def apply_each(change: StagedChange) -> None:
            await copy.apply_staged([change])

        async def never(_table: FollowedTable, _part: FullPart, _path: Path) -> Any:
            raise AssertionError("a pieced part is planned from its manifest")

        fulls = VolumeFulls(tmp_path, [_RUNS_FOLLOWED])
        staged = await fulls.stage(
            copy,
            manifest=manifest,
            apply_each=apply_each,
            part_runs=never,
            segment_rows=50_000,
            on_loaded=lambda name, rest: left.__setitem__(name, rest),
        )
        assert not isinstance(staged, volume_fulls.FullAbsent)
        plan = left[_RUNS_TABLE]
        while plan.num_rows:
            segment, plan = take_segment(plan, 50_000)
            change, _ = await fulls.stage_segment(copy, _RUNS_TABLE, segment)
            await copy.apply_staged([change])
        served = await asyncio.to_thread(_served, shared, _RUNS_TABLE)
    finally:
        logger.removeHandler(applied)
        logger.setLevel(level)
        await shared.close()
    assert all(tier_of(name) is not None for name in served)
    assert served.keys() == {piece.part for piece in part.pieces}
    assert all(_as_written(served[piece.part], _body(tmp_path, piece.file), "run") for piece in part.pieces)
    assert sum(applied.adopted) == len(part.pieces), applied.adopted
    assert sum(applied.listed_from_rows) == len(part.pieces), applied.listed_from_rows
