"""A cut's full written from the copy's own parts (``FileSetWriter.write_cut_full``, ``cut_fulls``): the one whole
write of a cut, a cold start or a reset's rewrite, owned by 3tears (the reports owner's ruling, 2026-12-11 22:33Z).

The contract, counted, never timed, at night size (1,000,000 rows over 51 scope parts, as ``test_moved_rows``' copy):
a scope's full maps that scope's parts alone and holds one table's rows of the cut at once; its file is byte for byte
the full :meth:`~threetears.core.collections.file_sets.FileSetWriter.write_full` writes of the same rows; the
caller's own tables are made for the groups the cut's rows name; a call that fails part way leaves the old version
live and the next call completes it; a cut of every scope reads every part; a spec may be learnt from the caller's
own tables (evaluated after ``produce``); the copy rows written are counted; a refused write still carries what its
read did.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pytest
from threetears.core.collections.cut_fulls import CutFullSpent
from threetears.core.collections.file_set_files import (
    VersionListedOtherwiseError,
    VersionOvertakenError,
    file_set_dir,
    read_file_set_full,
)
from threetears.core.collections.file_sets import FileSetSpec, FileSetTable, FileSetWriter
from threetears.core.process_workers import JobCost, ProcessWorkers
from threetears.core.shared_arrow import SharedArrowStore, version_parts

from packages.core.tests.unit.collections.moved_keys_world import (
    NIGHT_ROWS,
    RESULTS_TABLE,
    SCOPE_COLUMN,
    SCOPES,
    UNSCOPED,
)
from packages.core.tests.unit.collections.moved_rows_world import (
    BINS_TABLE,
    LSF_TABLE,
    PART_RULES,
    RACES_TABLE,
    SCHEMAS,
    SET_TABLES,
    NightCopy,
    key_ordered,
    results_part,
)

#: the caller's own table of the cut, made for the groups its rows name (a consumer's derived table)
_MADE: Final = "made"
_MADE_SCHEMA: Final = pa.schema([("item_key", pa.string()), ("seen", pa.int64())])
#: each copy table the cut holds and the column it is cut by: the shared lookup ships whole in every cut
_TABLES: Final = (
    (RESULTS_TABLE, SCOPE_COLUMN),
    (LSF_TABLE, SCOPE_COLUMN),
    (BINS_TABLE, None),
    (RACES_TABLE, SCOPE_COLUMN),
)
_TIMES: Final = ("upload_timestamp",)
#: the results rows' one data time (``moved_rows_world.results_part``)
_RESULTS_TIME: Final = datetime(2026, 11, 3, 23, 0, tzinfo=UTC)


def _spec(cut: str, *, made: bool = True) -> FileSetSpec:
    """a cut of the set: each copy table's columns as the copy types them, and (``made``) the caller's own table."""
    tables = {
        table: FileSetTable(
            schema=pa.schema([SCHEMAS[table].field(column) for column in columns]), key=key, kind="newest"
        )
        for table, (columns, key) in SET_TABLES.items()
    }
    if made:
        tables[_MADE] = FileSetTable(schema=_MADE_SCHEMA, key=("item_key",), kind="newest")
    return FileSetSpec(set_name="items", cut=cut, tables=tables)


@pytest.fixture(scope="module")
def night_parts() -> dict[str, pa.Table]:
    """the night's results table as the copy holds it: 1,000,000 rows over 51 scope parts, in key order and saying so,
    and a few unscoped rows under ``US`` (``test_moved_rows``' night)."""
    parts = {
        scope: key_ordered(results_part(scope, np.arange(at, NIGHT_ROWS, len(SCOPES))), PART_RULES[RESULTS_TABLE].key)
        for at, scope in enumerate(SCOPES)
    }
    parts[UNSCOPED] = key_ordered(results_part(UNSCOPED, np.arange(0, 10)), PART_RULES[RESULTS_TABLE].key)
    return parts


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=4 << 30)


@pytest.fixture
def copy(store: SharedArrowStore, night_parts: dict[str, pa.Table]) -> NightCopy:
    return NightCopy(store, night_parts)


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name="cut-full-write")
    yield made
    await made.close()


class _Made:
    """the caller's own tables: one row a group the cut's rows name; what it was given, kept."""

    def __init__(self, *, fail: bool = False) -> None:
        self.given: list[tuple[str, ...]] = []
        self.fail = fail

    async def __call__(self, groups: tuple[str, ...]) -> Mapping[str, Any]:
        self.given.append(groups)
        if self.fail:
            raise RuntimeError("the caller's recompute died part way")
        return {_MADE: pa.table({"item_key": pa.array(groups, pa.string()), "seen": pa.array([1] * len(groups))})}


async def _full(writer: FileSetWriter, copy: NightCopy, cut: str, version: int, made: _Made, **given: Any) -> Any:
    with copy.store.lease(copy.version):
        return await writer.write_cut_full(
            _spec(cut),
            version,
            copy.at(),
            _TABLES,
            scope=cut,
            time_columns=_TIMES,
            group_column="item_key",
            produce=made,
            **given,
        )


def _live_version(root: Path, cut: str) -> int:
    body = json.loads((file_set_dir(root, "items", cut) / "live.json").read_text())
    return int(body["live"]["version"])


async def test_a_scopes_full_at_night_size_maps_that_scopes_parts_alone_and_holds_one_tables_rows_of_it(
    workers: ProcessWorkers, store: SharedArrowStore, copy: NightCopy, night_parts: dict[str, pa.Table], tmp_path: Path
) -> None:
    """Flips if a scope's full reads another scope's part, or holds more than one table's rows of the cut at once:
    VA's full against 1,000,000 results rows over 51 parts maps VA's part of each split table and the shared table's
    one part, four in all, reads their rows alone, and holds at most VA's results rows (1/51 of the night)."""
    writer = FileSetWriter(tmp_path / "files", workers=workers, handoff=store)
    done = await _full(writer, copy, "VA", 1, _Made())
    va = night_parts["VA"].num_rows
    # results' VA part, newest rows' VA part (4 rows), the shared bins' one part (3 rows), the races' VA part (2 rows)
    assert done.read.parts_mapped == 4
    assert done.read.rows_read == va + 4 + 3 + 2
    assert done.read.most_rows_held == va
    assert va <= NIGHT_ROWS // len(SCOPES) + 1
    written = read_file_set_full(tmp_path / "files", "items", "VA", done.record.live["files"][0]["name"])
    assert written[RESULTS_TABLE].num_rows == va
    assert pc.all(pc.equal(written[RESULTS_TABLE][SCOPE_COLUMN], "VA")).as_py()
    assert written[BINS_TABLE].num_rows == 3
    # the copy rows written are the copy tables' rows the full holds, counted after the cut's filter
    assert done.read.rows_written == sum(written[table].num_rows for table, _scope in _TABLES if table in written)
    assert done.read.rows_written == va + 4 + 3 + 2
    assert _live_version(tmp_path / "files", "VA") == 1


async def test_the_full_is_byte_for_byte_what_write_full_writes_of_the_same_rows(
    workers: ProcessWorkers, store: SharedArrowStore, copy: NightCopy, night_parts: dict[str, pa.Table], tmp_path: Path
) -> None:
    """Flips if the full written from the copy's parts differs in any byte from the full the existing path writes of
    the same rows (the cut's rows sliced by hand and given to ``write_full``), or in its data time or record."""
    writer = FileSetWriter(tmp_path / "parts", workers=workers, handoff=store)
    done = await _full(writer, copy, "VA", 1, _Made())
    spec = _spec("VA")
    by_hand: dict[str, Any] = {
        RESULTS_TABLE: night_parts["VA"].select(list(spec.tables[RESULTS_TABLE].schema.names)),
        BINS_TABLE: pa.table(
            {SCOPE_COLUMN: ["US"] * 3, "geo_id": pa.array([5, 6, 7], pa.int64()), "amount": pa.array([1, 2, 3])}
        ),
        _MADE: pa.table({"item_key": ["VA-G", "VA-H", "VA-S"], "seen": pa.array([1, 1, 1])}),
    }
    with copy.store.lease(copy.version):
        files = version_parts(copy.store.root, copy.version)
        for table in (LSF_TABLE, RACES_TABLE):
            with pa.memory_map(str(files[table].parts["VA"].path), "r") as source:
                mapped = pa.ipc.open_file(source).read_all()
            by_hand[table] = mapped.select(list(spec.tables[table].schema.names)).replace_schema_metadata(None)
    plain = FileSetWriter(tmp_path / "plain", workers=workers, handoff=store)
    expected = await plain.write_full(spec, 1, by_hand, data_time=_RESULTS_TIME)
    assert done.data_time == _RESULTS_TIME
    assert done.record.written == expected.written
    name = expected.written[0]["name"]
    ours = (file_set_dir(tmp_path / "parts", "items", "VA") / name).read_bytes()
    theirs = (file_set_dir(tmp_path / "plain", "items", "VA") / name).read_bytes()
    assert ours == theirs


async def test_the_callers_tables_are_made_for_the_groups_the_cuts_rows_name_and_never_replace_a_copy_table(
    workers: ProcessWorkers, store: SharedArrowStore, copy: NightCopy, tmp_path: Path
) -> None:
    """Flips if the caller's recompute is given groups other than the distinct group values of the cut's own rows
    (VA's newest rows name VA-G and VA-S, its races VA-G and VA-H), or if it may answer a copy table."""
    writer = FileSetWriter(tmp_path / "files", workers=workers, handoff=store)
    made = _Made()
    done = await _full(writer, copy, "VA", 1, made)
    assert made.given == [("VA-G", "VA-H", "VA-S")]
    assert done.read.groups == ("VA-G", "VA-H", "VA-S")
    written = read_file_set_full(tmp_path / "files", "items", "VA", done.record.live["files"][0]["name"])
    assert written[_MADE].num_rows == 3

    async def copies(_groups: tuple[str, ...]) -> Mapping[str, Any]:
        return {RESULTS_TABLE: pa.table({SCOPE_COLUMN: ["VA"]})}

    with pytest.raises(ValueError, match="copy tables"), copy.store.lease(copy.version):
        await writer.write_cut_full(_spec("IL"), 1, copy.at(), _TABLES, scope="IL", produce=copies)
    assert not (file_set_dir(tmp_path / "files", "items", "IL") / "live.json").exists()


async def test_a_full_that_fails_part_way_leaves_the_old_version_served_and_the_next_call_completes_it(
    workers: ProcessWorkers, store: SharedArrowStore, copy: NightCopy, tmp_path: Path
) -> None:
    """Flips if a full that dies part way moves the cut's listing, keeps its result's room, or keeps the next call
    from completing the version: a reset's rewrite at version 2 whose recompute dies leaves version 1 live, the store
    as it was, and a second call lists version 2; one whose listing never moved (died after its record) is completed
    by the next call, answered as found."""
    root = tmp_path / "files"
    writer = FileSetWriter(root, workers=workers, handoff=store)
    await _full(writer, copy, "VA", 1, _Made())
    before = store.segments()
    with pytest.raises(RuntimeError, match="died part way"):
        await _full(writer, copy, "VA", 2, _Made(fail=True))
    assert _live_version(root, "VA") == 1
    assert not (file_set_dir(root, "items", "VA") / "versions" / "2.json").exists()
    assert store.segments() == before
    done = await _full(writer, copy, "VA", 2, _Made(), last_time=_RESULTS_TIME)
    assert _live_version(root, "VA") == 2
    assert not done.record.already_existed

    # a writer that died after its record and before the listing moved: the listing still names version 2's
    # predecessor, and the next call for version 3 finds its record and moves the listing to it
    live = file_set_dir(root, "items", "VA") / "live.json"
    held = live.read_bytes()
    await _full(writer, copy, "VA", 3, _Made())
    live.write_bytes(held)
    assert _live_version(root, "VA") == 2
    again = await _full(writer, copy, "VA", 3, _Made())
    assert again.record.already_existed
    assert _live_version(root, "VA") == 3


async def test_the_data_time_is_the_rows_newest_never_before_the_cuts_last(
    workers: ProcessWorkers, store: SharedArrowStore, copy: NightCopy, tmp_path: Path
) -> None:
    """Flips if a full's data time is not its rows' newest instant, or falls before the cut's last."""
    writer = FileSetWriter(tmp_path / "files", workers=workers, handoff=store)
    later = datetime(2026, 11, 4, 2, 30, tzinfo=UTC)
    done = await _full(writer, copy, "VA", 1, _Made(), last_time=later)
    assert done.data_time == later
    assert done.record.data_time == later
    first = await _full(writer, copy, "S07", 1, _Made())
    assert first.data_time == _RESULTS_TIME


async def test_a_cut_of_every_scope_reads_every_part(
    workers: ProcessWorkers, store: SharedArrowStore, copy: NightCopy, tmp_path: Path
) -> None:
    """Flips if a cut of every scope (no scope given) leaves a part out: every part of every table is its cut."""
    writer = FileSetWriter(tmp_path / "files", workers=workers, handoff=store)
    with copy.store.lease(copy.version):
        done = await writer.write_cut_full(_spec("whole"), 1, copy.at(), _TABLES, scope=None, time_columns=_TIMES)
    # 52 results parts, 2 newest rows parts, 1 bins part, 2 races parts
    assert done.read.parts_mapped == 52 + 2 + 1 + 2
    assert done.read.rows_read == NIGHT_ROWS + 10 + 8 + 3 + 4
    assert done.read.most_rows_held == NIGHT_ROWS + 10


class _Learnt:
    """a caller that learns its own table's columns from its first recompute (the reports pod's derived tables): its
    spec names the table only once ``produce`` has run; with ``learns`` off it never does."""

    def __init__(self, *, learns: bool = True) -> None:
        self.learns = learns
        self.known = False
        self.made = _Made()

    def spec(self) -> FileSetSpec:
        return _spec("VA", made=self.known)

    async def produce(self, groups: tuple[str, ...]) -> Mapping[str, Any]:
        self.known = self.learns
        return await self.made(groups)


async def test_a_spec_learnt_from_produce_is_taken_after_it_and_one_still_missing_a_made_table_refuses_by_name(
    workers: ProcessWorkers, store: SharedArrowStore, copy: NightCopy, tmp_path: Path
) -> None:
    """Flips if a spec given as a callable is read only before ``produce`` (a fresh caller's spec names its own table
    only once it has made it: the full is refused, "declares no table"), or if a spec that still omits a made table
    writes or lists anything: it refuses naming the table, before any file is written."""
    root = tmp_path / "files"
    writer = FileSetWriter(root, workers=workers, handoff=store)
    learnt = _Learnt()
    with copy.store.lease(copy.version):
        done = await writer.write_cut_full(
            learnt.spec,
            1,
            copy.at(),
            _TABLES,
            scope="VA",
            time_columns=_TIMES,
            group_column="item_key",
            produce=learnt.produce,
        )
    written = read_file_set_full(root, "items", "VA", done.record.live["files"][0]["name"])
    assert written[_MADE].num_rows == 3
    assert _live_version(root, "VA") == 1

    never = _Learnt(learns=False)
    other = tmp_path / "never"
    with pytest.raises(ValueError, match=r"declares no table \['made'\]"), copy.store.lease(copy.version):
        await FileSetWriter(other, workers=workers, handoff=store).write_cut_full(
            never.spec,
            1,
            copy.at(),
            _TABLES,
            scope="VA",
            time_columns=_TIMES,
            group_column="item_key",
            produce=never.produce,
        )
    assert never.made.given == [("VA-G", "VA-H", "VA-S")]
    assert not file_set_dir(other, "items", "VA").exists() or not any(file_set_dir(other, "items", "VA").rglob("*"))


async def test_a_refused_write_carries_what_its_read_did(
    workers: ProcessWorkers, store: SharedArrowStore, copy: NightCopy, night_parts: dict[str, pa.Table], tmp_path: Path
) -> None:
    """Flips if a full refused because another write listed a later version (``VersionOvertakenError``) or listed this
    version under another definition (``VersionListedOtherwiseError``) loses its read's rows and cost: each refusal
    carries them (``CutFullSpent.on``), the rows read those of VA's four parts."""
    writer = FileSetWriter(tmp_path / "files", workers=workers, handoff=store)
    read = night_parts["VA"].num_rows + 4 + 3 + 2
    await _full(writer, copy, "VA", 2, _Made())
    with pytest.raises(VersionOvertakenError) as overtaken:
        await _full(writer, copy, "VA", 1, _Made())
    spent = CutFullSpent.on(overtaken.value)
    assert spent is not None and spent.read.rows_read == read and isinstance(spent.read_cost, JobCost)

    # version 3 listed by a full of another definition (no made table): a full of version 3 under this one is refused
    with copy.store.lease(copy.version):
        await writer.write_cut_full(_spec("VA", made=False), 3, copy.at(), _TABLES, scope="VA", time_columns=_TIMES)
    with pytest.raises(VersionListedOtherwiseError) as listed:
        await _full(writer, copy, "VA", 3, _Made())
    spent = CutFullSpent.on(listed.value)
    assert spent is not None and spent.read.rows_read == read and spent.read.rows_written == read
    assert CutFullSpent.on(ValueError("any other")) is None
