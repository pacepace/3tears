"""a commit names its ``s_min`` to its own records only: never to a write a task it spawned makes after it is done.

A transaction's settle and its ``after_commit`` steps run inside the commit's naming (``naming_commit_s_min``), so the
epoch records they write name the commit's lowest stamp. A task created inside that block copies the context; before
this, a long-lived one (the hub fence's retry task) kept naming that commit's ``s_min`` on every record of every write it
made for the rest of its life, so the log keeper's scrub flagged them as below a later mark's restore floor (dev hub, the
same ``s_min`` on records of ``nats_pod_connections`` 40 and 70 minutes younger than it). The rows themselves were
stamped fresh (``CallerTransaction.stamp_for`` with no transaction: ``next_epoch``); only the record named the stale
stamp. The commit's own records, a write nested in its settle, and a settle that runs on after its caller was cancelled
(it is shielded) still name the commit's.

A one-statement write's own stamp (``note_statement_stamp``) is scoped to that write the same way: its advance takes it
and closes it for every context holding it. Before this, ``bypassing_write`` ran its advance under ``asyncio.shield``,
in a copy of the writer's context, so the take cleared the copy only and a long-lived task (the hub fence's tend pass)
named its first stamp on every later record (cobalt dev hub 2026-12-10: 21 records, 600 s to 6,680 s below their
marks' restore floor, written by code that already held the commit-naming fix).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any, ClassVar, cast

import pytest

from threetears.core.backends.broker_generation import (
    named_commit_s_min,
    named_delta_files,
    naming_commit_s_min,
    naming_delta_files,
)
from threetears.core.collections import WRITE_GENERATION, generation
from threetears.core.collections.base import BaseCollection
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.generation import GenerationSource, advance_for_write
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.core.entities.base import BaseEntity
from threetears.core.tenancy import TENANCY_UNDECLARED
from threetears.core.testing.kv import FakeNatsClient

_TABLE = "cn_rows"


class _Conn:
    """a connection whose transaction ends as its body does; every statement answered."""

    @asynccontextmanager
    async def _transaction(self) -> Any:
        yield self

    def transaction(self, **_: Any) -> Any:
        return self._transaction()

    async def execute(self, sql: str, *params: Any) -> str:
        return "UPDATE 1"

    async def fetchrow(self, sql: str, *params: Any) -> Any:
        return {"writing": 7, "last_epoch": None}

    async def fetch(self, sql: str, *params: Any) -> Any:
        return [{"writing": 7}]


@pytest.fixture
def named(monkeypatch: pytest.MonkeyPatch) -> list[int | None]:
    """the ``s_min`` each epoch record written names, in order."""
    found: list[int | None] = []

    async def recording(source: Any, table: str, rows: Any, **fields: Any) -> str:
        found.append(fields["s_min"])
        return f"inc:{len(found)}"

    monkeypatch.setattr(generation, "advance_recording", recording)
    return found


async def _advance() -> None:
    await advance_for_write(
        cast("GenerationSource", object()), _TABLE, None, schema=None, keys_unknown=True, tenancy=TENANCY_UNDECLARED
    )


async def _own_write() -> int:
    """a one-statement stamped write on the pool, as the hub's keyed updates make: its own stamp, then its record."""
    stamp = CallerTransaction.stamp_for(None, _TABLE)
    await _advance()
    return stamp


async def test_a_task_spawned_in_an_after_commit_step_names_its_own_stamp_once_the_commit_is_done(
    named: list[int | None],
) -> None:
    later = asyncio.Event()
    spawned: list[asyncio.Task[int]] = []

    async def wait_then_write() -> int:
        await later.wait()
        return await _own_write()

    async def step() -> None:
        spawned.append(asyncio.get_running_loop().create_task(wait_then_write()))

    async with CallerTransaction(_Conn()) as transaction:
        commit_s_min = transaction.in_place_epoch()
        transaction.after_commit(step)
    later.set()
    own = await spawned[0]
    assert own > commit_s_min
    assert named == [own], "a write made after the commit was done names its own stamp, never the commit's s_min"


async def test_the_commits_own_after_commit_record_names_the_commits_s_min(named: list[int | None]) -> None:
    async with CallerTransaction(_Conn()) as transaction:
        commit_s_min = transaction.in_place_epoch()
        transaction.after_commit(_advance)
    assert named == [commit_s_min]


async def test_a_write_nested_in_the_commits_settle_names_the_commits_s_min(named: list[int | None]) -> None:
    async def step() -> None:
        # tasks the step awaits are part of the commit's settle: each names the commit
        await asyncio.gather(_advance(), _advance())

    async with CallerTransaction(_Conn()) as transaction:
        commit_s_min = transaction.in_place_epoch()
        transaction.after_commit(step)
    assert named == [commit_s_min, commit_s_min]


async def test_a_settle_that_runs_on_after_its_caller_was_cancelled_names_the_commits_s_min(
    named: list[int | None],
) -> None:
    entered = asyncio.Event()
    go_on = asyncio.Event()
    finished = asyncio.Event()
    stamps: list[int] = []

    async def step() -> None:
        entered.set()
        await go_on.wait()
        await _advance()
        finished.set()

    async def caller() -> None:
        async with CallerTransaction(_Conn()) as transaction:
            stamps.append(transaction.in_place_epoch())
            transaction.after_commit(step)

    task = asyncio.get_running_loop().create_task(caller())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # the settle is shielded: it runs on past the cancellation, and its record still names the commit
    go_on.set()
    await finished.wait()
    assert named == stamps


async def test_a_task_started_in_a_naming_block_reads_its_names_only_while_the_block_is_open() -> None:
    inside = asyncio.Event()
    closed = asyncio.Event()
    seen: list[tuple[dict[str, str], int | None]] = []

    async def reader() -> None:
        seen.append((named_delta_files(), named_commit_s_min()))
        inside.set()
        await closed.wait()
        seen.append((named_delta_files(), named_commit_s_min()))

    with naming_delta_files({_TABLE: f"{_TABLE}/w1.arrow"}), naming_commit_s_min(7):
        task = asyncio.get_running_loop().create_task(reader())
        await inside.wait()
    closed.set()
    await task
    assert seen == [({_TABLE: f"{_TABLE}/w1.arrow"}, 7), ({}, None)]


class _Row(BaseEntity):
    primary_key_field = "id"


class _Rows(BaseCollection[_Row]):
    """a switched-on collection whose L3 is never reached: the tests drive only ``bypassing_write``'s advance."""

    write_generation = WRITE_GENERATION
    datetime_columns: ClassVar[frozenset[str]] = frozenset()

    @property
    def table_name(self) -> str:
        return _TABLE

    @property
    def entity_class(self) -> type[_Row]:
        return _Row

    async def fetch_from_store(self, entity_id: Any) -> dict[str, Any] | None:
        del entity_id
        return None

    async def save_to_store(self, data: dict[str, Any], original_timestamp: Any = None, *, conn: Any = None) -> int:
        del data, original_timestamp, conn
        return 1

    async def delete_from_store(self, entity_id: Any) -> None:
        del entity_id

    def serialize(self, data: dict[str, Any]) -> bytes:
        return repr(data).encode("utf-8")

    def deserialize(self, data: bytes) -> dict[str, Any]:
        del data
        return {}


class _Source:
    """a readable generation source; the record itself is ``named``'s."""

    async def current(self, table_name: str) -> str:
        return "inc:0"

    async def advance(self, table_name: str) -> str:
        return "inc:1"


def _rows() -> _Rows:
    registry = CollectionRegistry()
    registry.configure(l3_pool=object(), kv_key_scope="cn-principal")  # type: ignore[arg-type]
    registry.set_generation_source(cast("GenerationSource", _Source()))
    return _Rows(registry, DefaultCoreConfig(collection_flush="ALWAYS", collection_flush_tables=""), FakeNatsClient())


async def _bypassing_write(rows: _Rows, key: str) -> int:
    """one keyed update on the pool, as the hub's ``note_renewal_requested``: the stamp drawn in the body, the advance
    run by ``bypassing_write`` under ``asyncio.shield`` as the body ends."""
    async with rows.bypassing_write(key):
        return CallerTransaction.stamp_for(None, _TABLE)


async def test_a_long_lived_task_s_second_bypassing_write_names_its_own_stamp(named: list[int | None]) -> None:
    rows = _rows()

    async def tend() -> list[int]:
        # one task for both writes, as the fence's tend pass runs every 10 minutes for the pod's life
        return [await _bypassing_write(rows, "k1"), await _bypassing_write(rows, "k2")]

    first, second = await asyncio.get_running_loop().create_task(tend())
    assert second > first
    assert named == [first, second], "each record names its own write's stamp, never the task's first"


async def test_concurrent_writers_never_name_each_other_s_stamps(named: list[int | None]) -> None:
    rows = _rows()
    both_drawn = asyncio.Barrier(2)

    async def writer(key: str) -> int:
        async with rows.bypassing_write(key):
            stamp = CallerTransaction.stamp_for(None, _TABLE)
            # both stamps noted before either advance runs
            await both_drawn.wait()
        return stamp

    stamps = await asyncio.gather(writer("k1"), writer("k2"))
    assert set(named) == set(stamps)
    assert len(named) == len(stamps) == len(set(stamps))


async def test_a_task_spawned_mid_write_names_its_own_stamp_once_that_write_is_done(named: list[int | None]) -> None:
    rows = _rows()
    later = asyncio.Event()
    spawned: list[asyncio.Task[int]] = []

    async def wait_then_write() -> int:
        await later.wait()
        return await _bypassing_write(rows, "k2")

    async with rows.bypassing_write("k1"):
        parent = CallerTransaction.stamp_for(None, _TABLE)
        # spawned after the stamp is noted, before the write's advance takes it: the task copies the note
        spawned.append(asyncio.get_running_loop().create_task(wait_then_write()))
    later.set()
    own = await spawned[0]
    assert own > parent
    assert named == [parent, own], "the spawned task's write names its own stamp, never the write it was spawned in"
