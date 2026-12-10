"""a commit names its ``s_min`` to its own records only: never to a write a task it spawned makes after it is done.

A transaction's settle and its ``after_commit`` steps run inside the commit's naming (``naming_commit_s_min``), so the
epoch records they write name the commit's lowest stamp. A task created inside that block copies the context; before
this, a long-lived one (the hub fence's retry task) kept naming that commit's ``s_min`` on every record of every write it
made for the rest of its life, so the log keeper's scrub flagged them as below a later mark's restore floor (dev hub, the
same ``s_min`` on records of ``nats_pod_connections`` 40 and 70 minutes younger than it). The rows themselves were
stamped fresh (``CallerTransaction.stamp_for`` with no transaction: ``next_epoch``); only the record named the stale
stamp. The commit's own records, a write nested in its settle, and a settle that runs on after its caller was cancelled
(it is shielded) still name the commit's.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any, cast

import pytest

from threetears.core.backends.broker_generation import (
    named_commit_s_min,
    named_delta_files,
    naming_commit_s_min,
    naming_delta_files,
)
from threetears.core.collections import generation
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.generation import GenerationSource, advance_for_write
from threetears.core.tenancy import TENANCY_UNDECLARED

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

    async def recording(source: Any, table: str, rows: Any, **fields: Any) -> None:
        found.append(fields["s_min"])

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
