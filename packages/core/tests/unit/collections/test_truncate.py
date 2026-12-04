"""An operator's reset: L3 emptied with TRUNCATE alone, every cache of it dropped, other pods told by its generation.

The contract this pins:

- ``reset()`` empties the table through its store's ``truncate``, outside any transaction, naming its reason;
- its epoch record names ``reason="reset"``, so a follower reads the table again as that table's cold start;
- ``truncate()`` on a table whose epochs are recorded is refused before anything is emptied (a load clears key
  prefixes instead); on one whose are not, it empties the table as before;
- this process's L1 rows go, and its L2 entries are read past until each is read through again;
- a switched-on table's write generation advances once per call, with no row broadcast, so a pod
  following the table finds an advance it heard no row of and drops the table too;
- calling it twice in a row is safe;
- a collection that cannot keep the contract is refused before anything is emptied.
"""

from __future__ import annotations

from collections.abc import Sequence

import ast
import asyncio
import dataclasses
import inspect
import uuid
from pathlib import Path
from typing import Any, ClassVar, Literal

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import MetaData

import threetears.core

from threetears.core.backends.protocol import DurableStore, TruncatingStore
from threetears.core.cache.sqlite import SQLiteBackend
from threetears.core.collections import WRITE_GENERATION, CollectionRegistry
from threetears.core.arrow_keys import PREFIX_WIDTH
from threetears.core.collections.delta_files import read_delta_key_rows, write_delta_file
from threetears.core.collections.generation import GenerationVerdict
from threetears.core.collections.schema_backed import (
    DATETIMETZ_TYPE,
    INT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    collection_for_schema,
)
from threetears.core.collections.epoch_change import ChangedRow, EpochChange, EpochWalk, walk_by_count
from threetears.core.config import DefaultCoreConfig
from threetears.core.exceptions import DataLayerUnavailableError, GenerationUnavailableError
from threetears.core.testing.kv import FakeNatsClient
from threetears.nats import set_default_namespace
from threetears.core.testing.l1_tables import TEST_L1_KEEP

SCHEMA = TableSchema(
    name="lsf_results",
    primary_key="id",
    columns=[
        Column("id", STRING_TYPE),
        Column("votes", INT_TYPE, nullable=True),
        Column("date_created", DATETIMETZ_TYPE, immutable=True),
        Column("date_updated", DATETIMETZ_TYPE),
    ],
    l1_eviction=TEST_L1_KEEP,
)

_Results = collection_for_schema(SCHEMA)


class _SwitchedOnResults(_Results):  # type: ignore[misc,valid-type]
    write_generation = WRITE_GENERATION


class _WriteBehindResults(_Results):  # type: ignore[misc,valid-type]
    l3_write_policy: ClassVar[Literal["synchronous", "write_behind"] | None] = "write_behind"


@pytest.fixture(autouse=True)
def _namespace() -> None:
    set_default_namespace("truncateprobe")


class _TableStore(DurableStore):
    """an L3 of one table held in a dict, which a TRUNCATE empties whole."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.truncated: list[str] = []
        self.reasons: list[str | None] = []
        self.fetches = 0
        #: raised after the table is emptied, as a reply lost after the broker ran the TRUNCATE is
        self.lost_reply: BaseException | None = None

    async def fetch_one(self, table: str, pk: Any, *, conn: Any = None) -> dict[str, Any] | None:
        self.fetches += 1
        row = self.rows.get(str(pk["id"]))
        return dict(row) if row is not None else None

    async def upsert(self, table: str, row: Any, **kwargs: Any) -> int:
        self.rows[str(row["id"])] = dict(row)
        return 1

    async def delete(self, table: str, pk: Any, *, conn: Any = None) -> None:
        self.rows.pop(str(pk["id"]), None)

    async def scan(self, table: str, filters: Any = None) -> list[dict[str, Any]]:
        return [dict(row) for row in self.rows.values()]

    async def truncate(self, table: str, *, reason: str | None = None) -> None:
        self.truncated.append(table)
        self.reasons.append(reason)
        self.rows.clear()
        if self.lost_reply is not None:
            raise self.lost_reply


class _UntruncatableStore(_TableStore):
    """a durable store with no TRUNCATE: a git working tree, say."""

    truncate = None  # type: ignore[assignment]


class _CountingSource:
    """a generation source that counts its advances, and can be made to refuse them."""

    def __init__(self) -> None:
        self.changes: dict[tuple[str, str], EpochChange] = {}
        self.counts: dict[str, int] = {}
        self.failing = False

    async def current(self, table_name: str) -> str:
        return f"inc:{self.counts.get(table_name, 0)}"

    async def advance(self, table_name: str) -> str:
        if self.failing:
            raise GenerationUnavailableError(f"generation for {table_name!r} is unreachable")
        self.counts[table_name] = self.counts.get(table_name, 0) + 1
        return f"inc:{self.counts[table_name]}"

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        reason: str | None = None,
    ) -> str:
        token = await self.advance(table_name)
        self.changes[(table_name, token)] = EpochChange(
            table=table_name,
            token=token,
            whole_table=rows is None and not keys_unknown,
            keys_unknown=keys_unknown,
            rows=list(rows) if rows is not None else [],
            reason=reason,
        )
        return token

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.changes.get((table_name, token))

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Pod:
    """one registry with its own L1, on a bus and an L3 it shares with every other pod of the test."""

    def __init__(
        self,
        bus: FakeNatsClient,
        store: _TableStore,
        *,
        cls: type[Any] = _SwitchedOnResults,
        source: _CountingSource | None = None,
        **kwargs: Any,
    ) -> None:
        metadata = MetaData()
        SCHEMA.to_sqlalchemy_table(metadata)
        l1 = SQLiteBackend(db_name=f"truncate_{uuid.uuid4().hex[:8]}")
        l1.initialize(metadata)
        self.registry = CollectionRegistry()
        self.registry.configure(l1_backend=l1, l2_client=bus, l3_pool=store, kv_key_scope="truncate-principal")
        if source is not None:
            self.registry.set_generation_source(source)
        self.results = cls(self.registry, DefaultCoreConfig(), **kwargs)

    async def follow(self, source: _CountingSource) -> None:
        """follow the table and take the first mark, as a pod does once at startup."""
        self.registry.follow_generation(SCHEMA.name)
        await self.registry.catch_up_generation(SCHEMA.name, await source.current(SCHEMA.name), changes=source)


@pytest.fixture
def bus() -> FakeNatsClient:
    return FakeNatsClient()


@pytest.fixture
def store() -> _TableStore:
    return _TableStore()


@pytest.fixture
def source() -> _CountingSource:
    return _CountingSource()


async def _save(pod: _Pod, entity_id: str, votes: int) -> None:
    await pod.results.save_entity(pod.results.create({"id": entity_id, "votes": votes}))


def test_every_sql_backend_can_truncate() -> None:
    from threetears.core.backends.sql import SqlL3Backend

    assert isinstance(SqlL3Backend(object()), TruncatingStore)


async def test_reset_empties_the_table_through_its_store(bus: FakeNatsClient, store: _TableStore) -> None:
    pod = _Pod(bus, store)
    await _save(pod, "a", 1)
    await _save(pod, "b", 2)
    await pod.results.reset()
    assert store.truncated == ["lsf_results"]
    assert store.rows == {}


async def test_a_reset_drops_the_table_whole_counted_as_a_drop_never_a_slow_path(
    bus: FakeNatsClient, store: _TableStore
) -> None:
    """Flips if a reset's whole-table drop is counted on ``schema_backed.table_dropped`` (a reset is the job itself, not
    a slower way to do one: Pace, 2026-11-29), or if ``collection_whole_table_drops_total{why="reset"}`` stops counting
    it."""
    pod = _Pod(bus, store)
    await _save(pod, "a", 1)
    slow = {"site": "schema_backed.table_dropped"}
    drops = {"table": pod.results.table_name, "why": "reset"}
    slow_before = REGISTRY.get_sample_value("threetears_slow_path_total", slow) or 0.0
    drops_before = REGISTRY.get_sample_value("collection_whole_table_drops_total", drops) or 0.0
    await pod.results.reset()
    assert (REGISTRY.get_sample_value("threetears_slow_path_total", slow) or 0.0) - slow_before == 0
    assert (REGISTRY.get_sample_value("collection_whole_table_drops_total", drops) or 0.0) - drops_before == 1


async def test_this_process_s_l1_rows_leave(bus: FakeNatsClient, store: _TableStore) -> None:
    pod = _Pod(bus, store)
    await _save(pod, "a", 1)
    assert pod.results.exists_in_cache_sync("a")
    await pod.results.reset()
    assert not pod.results.exists_in_cache_sync("a")


async def test_a_live_l2_entry_is_read_past_so_no_tier_answers_a_truncated_row(
    bus: FakeNatsClient, store: _TableStore
) -> None:
    # the row is still in L2, which a pod cannot list to delete: after the truncate a read goes past
    # it to L3, which holds nothing
    pod = _Pod(bus, store)
    await _save(pod, "a", 1)
    await pod.results.reset()
    fetches = store.fetches
    assert await pod.results.ensure("a") is None
    assert store.fetches == fetches + 1


async def test_a_switched_on_table_advances_its_generation_once_and_broadcasts_no_row(
    bus: FakeNatsClient, store: _TableStore, source: _CountingSource
) -> None:
    pod = _Pod(bus, store, source=source)
    await _save(pod, "a", 1)
    published = len(bus.published)
    await pod.results.reset()
    assert source.counts["lsf_results"] == 2  # the save's advance, then the truncate's
    assert len(bus.published) == published


async def test_a_pod_following_the_table_drops_it_at_its_next_catch_up(
    bus: FakeNatsClient, store: _TableStore, source: _CountingSource
) -> None:
    writer = _Pod(bus, store, source=source)
    follower = _Pod(bus, store, source=source)
    await follower.follow(source)
    await _save(writer, "a", 1)
    # no listener runs here, so the follower catches up on the save before it reads the row
    await follower.registry.catch_up_generation("lsf_results", await source.current("lsf_results"), changes=source)
    assert (await follower.results.ensure("a")) is not None
    assert follower.results.exists_in_cache_sync("a")
    await writer.results.reset()
    # TRUNCATE leaves no write mark and no row broadcast: the advance alone tells the follower
    verdict = await follower.registry.catch_up_generation(
        "lsf_results", await source.current("lsf_results"), changes=source
    )
    assert verdict is GenerationVerdict.MISSED
    assert not follower.results.exists_in_cache_sync("a")
    assert await follower.results.ensure("a") is None


async def test_the_writer_does_not_drop_its_own_advance_again(
    bus: FakeNatsClient, store: _TableStore, source: _CountingSource
) -> None:
    pod = _Pod(bus, store, source=source)
    await pod.follow(source)
    await pod.results.reset()
    verdict = await pod.registry.catch_up_generation("lsf_results", await source.current("lsf_results"), changes=source)
    assert verdict is GenerationVerdict.CURRENT


async def test_truncating_twice_in_a_row_is_safe(
    bus: FakeNatsClient, store: _TableStore, source: _CountingSource
) -> None:
    pod = _Pod(bus, store, source=source)
    await _save(pod, "a", 1)
    await pod.results.reset()
    await pod.results.reset()
    assert store.truncated == ["lsf_results", "lsf_results"]
    assert source.counts["lsf_results"] == 3
    assert await pod.results.ensure("a") is None


async def test_a_table_saved_again_after_a_truncate_reads_the_new_row(bus: FakeNatsClient, store: _TableStore) -> None:
    pod = _Pod(bus, store)
    await _save(pod, "a", 1)
    await pod.results.reset()
    await _save(pod, "a", 7)
    row = await pod.results.ensure("a")
    assert row is not None and row["votes"] == 7


async def test_a_generation_that_cannot_advance_raises_after_the_table_is_emptied_and_dropped(
    bus: FakeNatsClient, store: _TableStore, source: _CountingSource
) -> None:
    pod = _Pod(bus, store, source=source)
    await _save(pod, "a", 1)
    source.failing = True
    with pytest.raises(GenerationUnavailableError):
        await pod.results.reset()
    assert store.rows == {}
    assert not pod.results.exists_in_cache_sync("a")


async def test_an_undeclared_table_resets_and_advances_nothing(
    bus: FakeNatsClient, store: _TableStore, source: _CountingSource
) -> None:
    pod = _Pod(bus, store, cls=_Results, source=source)
    await _save(pod, "a", 1)
    await pod.results.reset()
    assert store.rows == {}
    assert source.counts == {}
    assert not pod.results.exists_in_cache_sync("a")


async def test_a_collection_with_no_durable_store_is_refused(bus: FakeNatsClient, store: _TableStore) -> None:
    pod = _Pod(bus, store)
    pod.results.l3_pool = None
    with pytest.raises(ValueError, match="no durable store"):
        await pod.results.reset()


async def test_a_store_that_cannot_truncate_is_refused(bus: FakeNatsClient) -> None:
    store = _UntruncatableStore()
    pod = _Pod(bus, store)
    await _save(pod, "a", 1)
    with pytest.raises(ValueError, match="cannot truncate"):
        await pod.results.reset()
    assert pod.results.exists_in_cache_sync("a")


class _Buffer:
    """a write buffer: present, so a write-behind collection really defers."""


async def test_a_collection_deferring_its_l3_writes_is_refused_before_anything_is_emptied(
    bus: FakeNatsClient, store: _TableStore
) -> None:
    pod = _Pod(bus, store, cls=_WriteBehindResults, write_buffer=_Buffer())
    store.rows["a"] = {"id": "a", "votes": 1}
    with pytest.raises(ValueError, match="defers its L3 writes"):
        await pod.results.reset()
    assert store.truncated == []
    assert store.rows


async def test_a_truncate_whose_reply_is_lost_still_drops_and_advances_and_raises_its_failure(
    bus: FakeNatsClient, store: _TableStore, source: _CountingSource
) -> None:
    writer = _Pod(bus, store, source=source)
    follower = _Pod(bus, store, source=source)
    await follower.follow(source)
    await _save(writer, "a", 1)
    await follower.registry.catch_up_generation("lsf_results", await source.current("lsf_results"), changes=source)
    assert (await follower.results.ensure("a")) is not None
    store.lost_reply = DataLayerUnavailableError("l3.truncate: no reply")
    with pytest.raises(DataLayerUnavailableError, match="no reply"):
        await writer.results.reset()
    assert not writer.results.exists_in_cache_sync("a")
    assert source.counts["lsf_results"] == 2  # the save's advance, then the failed truncate's
    verdict = await follower.registry.catch_up_generation(
        "lsf_results", await source.current("lsf_results"), changes=source
    )
    assert verdict is GenerationVerdict.MISSED
    assert not follower.results.exists_in_cache_sync("a")


async def test_a_failed_truncate_s_own_failure_wins_over_a_generation_that_cannot_advance(
    bus: FakeNatsClient, store: _TableStore, source: _CountingSource
) -> None:
    pod = _Pod(bus, store, source=source)
    await _save(pod, "a", 1)
    store.lost_reply = DataLayerUnavailableError("l3.truncate: no reply")
    source.failing = True
    with pytest.raises(DataLayerUnavailableError, match="no reply"):
        await pod.results.reset()
    assert not pod.results.exists_in_cache_sync("a")


async def test_a_truncate_cancelled_after_the_broker_ran_it_drops_and_advances_then_is_cancelled_still(
    bus: FakeNatsClient, store: _TableStore, source: _CountingSource
) -> None:
    pod = _Pod(bus, store, source=source)
    await _save(pod, "a", 1)
    store.lost_reply = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await pod.results.reset()
    assert store.rows == {}
    assert not pod.results.exists_in_cache_sync("a")
    assert source.counts["lsf_results"] == 2  # the save's advance, then the cancelled truncate's


async def test_the_one_way_to_empty_a_table_whole_is_an_operator_s_reset(
    bus: FakeNatsClient, store: _TableStore, source: _CountingSource
) -> None:
    """plain truncate() is retired (coordinator 2026-11-12): a load clears by key prefix or deletes rows by key; only an
    operator's reset() empties a table whole, and its epoch says so."""
    pod = _Pod(bus, store, source=source)
    await _save(pod, "a", 1)
    assert not hasattr(pod.results, "truncate")
    await pod.results.reset()
    assert store.truncated == ["lsf_results"]
    assert store.reasons == ["reset"]


async def test_the_store_s_truncate_is_reached_only_from_an_operator_s_reset(
    bus: FakeNatsClient, store: _TableStore, source: _CountingSource
) -> None:
    """the proof of the operator_reset declarations on SqlL3Backend.truncate's TRUNCATE and on
    SchemaBackedCollection._truncate_l3's store.truncate: every write, read, delete and catch-up a pod makes leaves the
    store's truncate untouched, and reset() reaches it once, through _truncate_l3, naming the reset; nothing in the
    package source calls a store's truncate but _truncate_l3 (and SqlL3Backend.truncate handing a TRUNCATE to its
    pool)."""
    calls: list[list[str]] = []
    truncate = store.truncate

    async def recorded(table: str, *, reason: str | None = None) -> None:
        # the five callers' names, read off the frame chain: inspect.stack() would also read every frame's source
        # file from disk, which held the loop past the loop-stall guard's limit on a busy pool
        names: list[str] = []
        frame = inspect.currentframe()
        caller = frame.f_back if frame is not None else None
        while caller is not None and len(names) < 5:
            names.append(caller.f_code.co_name)
            caller = caller.f_back
        del frame, caller
        calls.append(names)
        await truncate(table, reason=reason)

    store.truncate = recorded  # type: ignore[method-assign]
    writer = _Pod(bus, store, source=source)
    follower = _Pod(bus, store, source=source)
    await follower.follow(source)
    for n in range(3):
        await _save(writer, f"k{n}", n)
    await writer.results.ensure("k1")
    await writer.results.delete("k0")
    await follower.registry.catch_up_generation("lsf_results", await source.current("lsf_results"), changes=source)
    await follower.results.ensure("k2")
    assert calls == []
    await writer.results.reset()
    assert len(calls) == 1 and calls[0][:2] == ["_truncate_l3", "reset"], calls
    assert store.reasons == ["reset"]

    callers = await asyncio.to_thread(_callers_of, "truncate")
    assert sorted(set(callers)) == ["schema_backed.py:_truncate_l3", "sql.py:truncate"], callers


async def test_a_resets_epoch_names_its_reason_and_the_store_is_told_it(
    bus: FakeNatsClient, store: _TableStore, source: _CountingSource
) -> None:
    pod = _Pod(bus, store, source=source)
    await _save(pod, "a", 1)
    await pod.results.reset()
    assert store.reasons == ["reset"]
    record = source.changes[("lsf_results", "inc:2")]
    assert record.whole_table and record.reason == "reset" and record.prefixes is None


async def test_a_follower_hears_a_reset_as_a_reset_never_as_an_older_writers_whole_record(
    bus: FakeNatsClient, store: _TableStore, source: _CountingSource
) -> None:
    writer = _Pod(bus, store, source=source)
    follower = _Pod(bus, store, source=source)
    await follower.follow(source)
    heard: list[str] = []
    follower.registry.register_derived_cache(
        "lsf_results",
        on_row=lambda message: None,
        on_table_dropped=lambda: heard.append("dropped"),
        on_partition=lambda _prefix: heard.append("slice"),
        on_table_reset=lambda _token: heard.append("reset"),
    )
    await writer.results.reset()
    await follower.registry.catch_up_generation("lsf_results", await source.current("lsf_results"), changes=source)
    assert heard == ["reset"]


def _callers_of(attr: str) -> list[str]:
    """``file:function`` of every function in threetears.core's source that calls a method named ``attr``. Run on a
    thread: parsing the whole source tree on the loop held it past the loop-stall guard's limit
    (threetears.core.testing.loop_stall)."""
    callers: list[str] = []
    source_root = Path(threetears.core.__file__).parent
    for path in sorted(source_root.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for inner in ast.walk(node):
                    if (
                        isinstance(inner, ast.Call)
                        and isinstance(inner.func, ast.Attribute)
                        and inner.func.attr == attr
                    ):
                        callers.append(f"{path.name}:{node.name}")
    return callers


# --- an opted-in table's reset names its clear-only file (study of unknown keys, 2026-12-02, cause 2) -------------


class _OptedInResults(collection_for_schema(dataclasses.replace(SCHEMA, delta_files=True))):  # type: ignore[misc]
    write_generation = WRITE_GENERATION


class _FileSource(_CountingSource):
    """a generation source that records the delta file each advance names."""

    def __init__(self) -> None:
        super().__init__()
        self.files: list[tuple[str | None, str | None]] = []

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        reason: str | None = None,
        delta_file: str | None = None,
    ) -> str:
        self.files.append((reason, delta_file))
        return await super().advance_with_change(table_name, rows, keys_unknown=keys_unknown, reason=reason)


async def test_an_opted_in_tables_reset_names_a_clear_only_file_and_a_failed_one_names_none(
    bus: FakeNatsClient, store: _TableStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if an operator's reset of a table that opts in to delta files writes a record naming no file (every copy
    then reloads the table whole), a file saying anything but the clear alone, or, when the ``TRUNCATE``'s reply is
    lost, a record naming the file: it may not have run, and a file saying "cleared" would empty copies of a table L3
    still holds."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    source = _FileSource()
    pod = _Pod(bus, store, cls=_OptedInResults, source=source)
    await pod.results.reset()
    ((reason, name),) = source.files
    assert reason == "reset" and name is not None
    read = read_delta_key_rows(tmp_path / name, state_column="id", table="lsf_results")
    assert read.prefixes.column(PREFIX_WIDTH).to_pylist() == [0] and read.rows.num_rows == 0

    store.lost_reply = DataLayerUnavailableError("l3.truncate: no reply")
    with pytest.raises(DataLayerUnavailableError, match="no reply"):
        await pod.results.reset()
    assert source.files[1:] == [("reset", None)]


class _OptedInUnswitched(collection_for_schema(dataclasses.replace(SCHEMA, delta_files=True))):  # type: ignore[misc]
    """an opted-in table keeping no write generation: its reset's advance names no epoch in this process."""


async def _hold_in_l1(pod: _Pod, bus: FakeNatsClient, store: _TableStore, rows: dict[str, int]) -> None:
    """rows of the table in L3, read through into ``pod``'s L1: an opted-in table refuses a save naming no transaction,
    so a pod of the same table that does not opt in writes them."""
    writer = _Pod(bus, store, cls=_Results)
    for entity_id, votes in rows.items():
        await _save(writer, entity_id, votes)
    for entity_id in rows:
        assert await pod.results.get(entity_id) is not None
        assert pod.results.exists_in_cache_sync(entity_id)


async def test_a_reader_hearing_a_reset_naming_its_file_keeps_exactly_the_rows_after_it(
    bus: FakeNatsClient, store: _TableStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a reader's registry, applying a reset whose record names its file (the clear, then the rows written after
    it), keeps any row of the old table in its L1, tells its copy anything but the clear and then the file's keys at the
    reset's epoch, stops counting the drop as a reset, or reads back anything but the rows after the reset. The reset
    goes through the registry's one drop (drop_table, why=reset) as a reset naming no file does: the epoch rule's
    whole-drop ledger allows that drop at the apply of a whole-table record and nowhere else."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    pod = _Pod(bus, store, cls=_OptedInResults)
    await _hold_in_l1(pod, bus, store, {"a": 1, "b": 2})
    said: list[tuple[str, Any]] = []
    pod.registry.register_derived_cache(
        SCHEMA.name,
        on_row=lambda message: said.append(("row", message.ids)),
        on_table_dropped=lambda: said.append(("dropped", None)),
        on_partition=lambda partition: said.append(("partition", dict(partition))),
        on_table_reset=lambda token: said.append(("reset", token)),
        on_file_prefixes=lambda prefixes, epoch: said.append(("cleared", ([dict(p) for p in prefixes], epoch))),
        on_keys=lambda keys, epoch: said.append(("keys", (keys.num_rows, epoch))),
    )
    # another pod's reset: L3 emptied, one row written after the clear, and the file saying exactly that
    store.rows.clear()
    await _save(_Pod(bus, store, cls=_Results), "c", 3)
    delta = pod.results.table_delta()
    delta.clears_table()
    delta.rows([{"id": "c", "votes": 3}], ["id", "votes"])
    name = write_delta_file(tmp_path, delta, "reset1")
    drops = {"table": SCHEMA.name, "why": "reset"}
    drops_before = REGISTRY.get_sample_value("collection_whole_table_drops_total", drops) or 0.0
    await pod.registry.apply_epoch_change(
        EpochChange(table=SCHEMA.name, token="inc:5", whole_table=True, reason="reset", delta_file=name)
    )
    assert said == [("cleared", ([{}], "inc:5")), ("keys", (1, "inc:5"))]
    assert (REGISTRY.get_sample_value("collection_whole_table_drops_total", drops) or 0.0) - drops_before == 1
    assert not pod.results.exists_in_cache_sync("a") and not pod.results.exists_in_cache_sync("b")
    assert await pod.results.get("a") is None and await pod.results.get("b") is None
    after = await pod.results.get("c")
    assert after is not None and after.votes == 3


async def test_a_reset_naming_its_file_with_no_epoch_here_leaves_no_old_row_in_this_process(
    bus: FakeNatsClient, store: _TableStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if an opted-in table's reset whose advance names no epoch in this process (no write generation of its
    own, no broker reply naming one) leaves a row of the old table in this process's L1: no epoch is applied here to
    drop it, so the reset's own drop must, before the advance."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    pod = _Pod(bus, store, cls=_OptedInUnswitched)
    await _hold_in_l1(pod, bus, store, {"a": 1})
    await pod.results.reset()
    assert store.rows == {}
    assert not pod.results.exists_in_cache_sync("a")
    assert await pod.results.get("a") is None
