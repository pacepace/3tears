"""Integration test: the epoch change log against a real broker, where its sequence is the epoch.

What a fake cannot prove:

- writers advancing one table at once each get their own epoch, none refused and none lost -- there is
  no compare-and-swap for them to lose;
- an append retried with its ``Nats-Msg-Id`` records once;
- a follower walks a table's epochs past other tables' records between them;
- a log the broker lost is put back from the change notes under a new incarnation that names the lost
  one and the floor its notes cover it from;
- a full log refuses an append loudly, and its fill is measured;
- a follower that watches before any write declared the log is pushed the first write once it is.

Uses the session-scoped ``nats_container`` fixture; a checkout without docker skips cleanly.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import aclosing, asynccontextmanager

import pytest

from threetears.core.collections.change_notes import NotedChange
from threetears.agent.knowledge.collections import ConceptCollection
from threetears.core.tenancy import PodTenants, value_tenant
from threetears.core.collections.epoch_change import ChangedRow, LogRestoring
from threetears.core.exceptions import RestoreTooLargeError, GenerationUnavailableError, L2LostError
from threetears.epoch import (
    EPOCH_CHANGES_BUCKET,
    EpochChangeRetention,
    EpochGenerationReader,
    EpochGenerationSource,
    generation_kv_key,
)
from threetears.nats import NatsClient, set_default_namespace


async def _restore(
    source: EpochGenerationSource, changes: Sequence[NotedChange], *, lost: str, covered_from: int | None
) -> str | None:
    """put a lost log back as the keeper does: declare it, then append the changes and label it."""
    restored = await source.begin_restore(lost)
    if restored is None:
        return None
    await source.finish_restore(changes, incarnation=restored, lost=lost, covered_from=covered_from)
    return restored


pytestmark = pytest.mark.integration

_TABLE = "group_members"
#: a platform table keyed by its customer column (ConceptCollection declares tenant_column("customer_id"))
_CUSTOMER_TABLE = ConceptCollection.schema.name
_OTHER = "role_assignments"


@asynccontextmanager
async def _client(url: str) -> AsyncIterator[NatsClient]:
    namespace = f"clog{uuid.uuid4().hex[:6]}"
    set_default_namespace(namespace)
    async with await NatsClient.connect(nats_url=url, nats_subject_namespace=namespace, client_name="clog") as nc:
        yield nc


def _seq(token: str) -> int:
    return int(token.rpartition(":")[2])


async def test_concurrent_writers_each_get_an_epoch_and_none_is_refused(nats_container: str) -> None:
    async with _client(nats_container) as nc:
        sources = [EpochGenerationSource(nc) for _ in range(32)]
        await sources[0].current(_TABLE)
        tokens = await asyncio.gather(
            *(
                source.advance_with_change(_TABLE, [ChangedRow(ids=[f"m{index}"])])
                for index, source in enumerate(sources)
            )
        )
        assert len({_seq(token) for token in tokens}) == 32, "two writers were given one epoch"
        walk = await EpochGenerationReader(nc).changes_after(
            _TABLE, f"{tokens[0].rpartition(':')[0]}:0", max(tokens, key=_seq)
        )
        assert walk.complete
        assert sorted(row.ids[0] for change in walk.changes for row in change.rows) == sorted(
            f"m{i}" for i in range(32)
        )


async def test_a_watch_started_before_the_log_is_declared_is_pushed_its_first_write(nats_container: str) -> None:
    async with _client(nats_container) as nc:
        assert await nc.change_log(EPOCH_CHANGES_BUCKET).state() is None
        async with aclosing(EpochGenerationReader(nc).watch(_TABLE)) as pushed:
            first = asyncio.ensure_future(anext(pushed))
            await asyncio.sleep(0.2)
            assert not first.done(), "a watch on an absent log pushed or failed instead of waiting"
            written = await EpochGenerationSource(nc).advance(_TABLE)
            assert await asyncio.wait_for(first, timeout=10) == written


async def test_a_retried_append_records_once(nats_container: str) -> None:
    async with _client(nats_container) as nc:
        await EpochGenerationSource(nc).current(_TABLE)
        log = nc.change_log(EPOCH_CHANGES_BUCKET)
        first = await log.append(generation_kv_key(_TABLE), b"{}", msg_id="the-commit")
        again = await log.append(generation_kv_key(_TABLE), b"{}", msg_id="the-commit")
        assert again == first


async def test_a_walk_skips_other_tables_records(nats_container: str) -> None:
    async with _client(nats_container) as nc:
        source = EpochGenerationSource(nc)
        start = await source.current(_TABLE)
        mine = [await source.advance_with_change(_TABLE, [ChangedRow(ids=["m1"])])]
        await source.advance_with_change(_OTHER, [ChangedRow(ids=["a1"])])
        mine.append(await source.advance_with_change(_TABLE, [ChangedRow(ids=["m2"])]))
        walk = await EpochGenerationReader(nc).changes_after(_TABLE, start, mine[-1])
        assert walk.complete
        assert [change.token for change in walk.changes] == mine


async def test_the_oldest_held_record_from_a_gone_sequence_is_the_next_one_the_stream_holds(
    nats_container: str,
) -> None:
    """Flips if the read of the window's oldest record reads only the sequence asked: the front ages out between the
    state read and this read (the owner's ruling 2026-12-15: the next record held answers, named by its own sequence)."""
    async with _client(nats_container) as nc:
        source = EpochGenerationSource(nc)
        await source.start_log()
        await source.raise_bound(rollups=True)
        gone = await source.advance_with_change(_TABLE, [ChangedRow(ids=["h0"])], tenant="s-gone")
        kept = await source.advance_with_change(_OTHER, [ChangedRow(ids=["h1"])])
        # a reset of that key alone rolls its record up (the log denies a message delete): its sequence is a hole
        head = await source.advance_with_change(_TABLE, None, reason="reset", tenant="s-gone")
        assert await source.epoch_at(_seq(gone)) is None
        held = await source.oldest_held(_seq(gone))
        assert held is not None and held.token == kept
        assert await source.oldest_held(_seq(head) + 1) is None, "none held from past the head on"


async def test_a_lost_log_is_put_back_from_notes_under_a_new_incarnation_continuing_the_lost_one(
    nats_container: str,
) -> None:
    async with _client(nats_container) as nc:
        source = EpochGenerationSource(nc)
        mark = await source.current(_TABLE)
        tokens = [await source.advance_with_change(_TABLE, [ChangedRow(ids=[f"m{i}"])]) for i in range(3)]
        reader = EpochGenerationReader(nc)
        state = await reader.log_state()
        assert state is not None and state.max_age is not None, "the log says its own retention"
        lost = tokens[-1].rpartition(":")[0]

        await nc.jetstream_context().delete_stream(f"KV_{nc.namespace}-{EPOCH_CHANGES_BUCKET}")
        assert await reader.read(_TABLE) is None
        with pytest.raises(L2LostError):
            await source.advance_continuing(_TABLE, [ChangedRow(ids=["m9"])])

        notes = [NotedChange(table=_TABLE, rows=tuple(ChangedRow(ids=[f"m{i}"]) for i in range(3)))]
        restored = await _restore(source, notes, lost=lost, covered_from=_seq(mark))
        assert restored is not None and restored != lost
        head = await reader.read(_TABLE)
        assert head is not None and head.rpartition(":")[0] == restored
        assert await reader.continues(restored) == (lost, _seq(mark)), "the stream metadata names the lost log"
        walk = await reader.changes_after(_TABLE, f"{restored}:0", head)
        assert walk.complete
        assert sorted(row.ids[0] for change in walk.changes for row in change.rows) == ["m0", "m1", "m2"]
        assert (await source.epoch_at(_seq(head))) == walk.changes[-1], "the scrub reads a record by sequence"
        assert await _restore(source, notes, lost=lost, covered_from=0) is None, (
            "a log that is there is never restored over"
        )


async def test_a_restoring_log_continues_nothing_until_its_last_append_and_is_sized_first(
    nats_container: str,
) -> None:
    async with _client(nats_container) as nc:
        source = EpochGenerationSource(nc, change_retention=EpochChangeRetention(max_bytes=8192))
        await source.current(_TABLE)
        lost = (await source.log_state()).incarnation  # type: ignore[union-attr]
        await nc.jetstream_context().delete_stream(f"KV_{nc.namespace}-{EPOCH_CHANGES_BUCKET}")
        reader = EpochGenerationReader(nc)

        restoring = await source.begin_restore(lost)
        assert restoring is not None
        state = await reader.log_state()
        assert state is not None and state.restoring == lost and state.continues is None
        assert await reader.continues(restoring) == LogRestoring(lost=lost), (
            "a follower is not carried over to it yet: the log says it is being restored, a wait"
        )
        # a write meanwhile appends to the declared log at once
        await source.advance_with_change(_TABLE, [ChangedRow(ids=["meanwhile"])])

        too_many = [NotedChange(table=f"t{i}", rows=(ChangedRow(ids=["x" * 200]),)) for i in range(60)]
        with pytest.raises(RestoreTooLargeError):
            await source.finish_restore(too_many, incarnation=restoring, lost=lost, covered_from=0)
        # the anchor written inside the declare holds the first position, ahead of the write meanwhile
        assert (await reader.log_state()).last_seq == 2, (  # type: ignore[union-attr]
            "nothing of the refused restore was appended: the log holds only the anchor and the write meanwhile"
        )

        appended = await source.finish_restore(
            [NotedChange(table=_TABLE, rows=(ChangedRow(ids=["m0"]),))],
            incarnation=restoring,
            lost=lost,
            covered_from=0,
        )
        assert appended == 1
        assert await reader.continues(restoring) == (lost, 0), "labelled only now"
        assert (await reader.log_state()).restoring is None  # type: ignore[union-attr]


async def test_a_full_log_refuses_and_its_fill_is_measured(nats_container: str) -> None:
    async with _client(nats_container) as nc:
        source = EpochGenerationSource(nc, change_retention=EpochChangeRetention(max_bytes=4096))
        await source.current(_TABLE)
        with pytest.raises(GenerationUnavailableError):
            for index in range(200):
                await source.advance_with_change(_TABLE, [ChangedRow(ids=[f"row-{index}" * 4])])
        fill = await source.observe_change_log_fill()
        assert fill is not None and fill > 0.8


async def test_a_tenant_reader_walks_and_watches_only_its_own_keys_and_all(nats_container: str) -> None:
    async with _client(nats_container) as nc:
        source = EpochGenerationSource(nc)
        start = await source.current(_CUSTOMER_TABLE)
        a, b = value_tenant("tenant-a"), value_tenant("tenant-b")
        await source.advance_with_change(_CUSTOMER_TABLE, [ChangedRow(ids=["a1"], tenant=a)])
        await source.advance_with_change(_CUSTOMER_TABLE, [ChangedRow(ids=["b1"], tenant=b)])
        whole = await source.advance_with_change(_CUSTOMER_TABLE, None)
        newest_a = await source.advance_with_change(_CUSTOMER_TABLE, [ChangedRow(ids=["a2"], tenant=a)])

        # a platform table with a customer column: a pod reads it under its customer and _all
        assert ConceptCollection.tenancy.kind == "column"
        mine = EpochGenerationReader(nc, tenants=PodTenants(customer="tenant-a"))
        head = await mine.read(_CUSTOMER_TABLE)
        assert head == newest_a
        walk = await mine.changes_after(_CUSTOMER_TABLE, start, head)
        assert walk.complete
        assert [(c.whole_table, [r.ids[0] for r in c.rows]) for c in walk.changes] == [
            (False, ["a1"]),
            (True, []),
            (False, ["a2"]),
        ], "its own records and _all's, through filtered consumers; never tenant b's"

        everyone = EpochGenerationReader(nc)
        walk = await everyone.changes_after(_CUSTOMER_TABLE, start, newest_a)
        assert len(walk.changes) == 4, "a platform reader reads every tenant through the wildcard"

        theirs = EpochGenerationReader(nc, tenants=PodTenants(customer="tenant-b"))
        assert await theirs.read(_CUSTOMER_TABLE) == newest_a.rpartition(":")[0] + ":" + whole.rpartition(":")[2], (
            "tenant b's newest is the _all record"
        )
        async with aclosing(mine.watch(_CUSTOMER_TABLE)) as tokens:
            first = await asyncio.wait_for(anext(tokens), timeout=10)
            assert first in {newest_a, whole}


async def test_change_reads_an_epochs_record_by_the_tables_keys(nats_container: str) -> None:
    """``change`` reads by key (``records_after`` from ``seq - 1``), never by sequence: on a real broker it answers the
    table's record at its epoch, and refuses another table's epoch as not the table's, never as a read that failed
    (the table's consumer delivers its later record, past ``upto``, with nothing in range)."""
    async with _client(nats_container) as nc:
        source = EpochGenerationSource(nc)
        await source.current(_CUSTOMER_TABLE)
        a = value_tenant("tenant-a")
        other = await source.advance_with_change(_OTHER, [ChangedRow(ids=["o1"])])
        mine = await source.advance_with_change(_CUSTOMER_TABLE, [ChangedRow(ids=["a1"], tenant=a)])
        await source.advance_with_change(_CUSTOMER_TABLE, None)  # a later record under _all

        record = await source.change(_CUSTOMER_TABLE, mine)
        assert record is not None and [row.ids for row in record.rows] == [["a1"]]

        with pytest.raises(GenerationUnavailableError, match="not one of"):
            await source.change(_CUSTOMER_TABLE, other)


async def test_a_tenant_readers_change_answers_its_epoch_while_its_all_key_holds_only_a_later_record(
    nats_container: str,
) -> None:
    """The ``_all`` key's consumer delivers a record past ``upto`` with nothing in range: the read is whole, never
    "ended early", and the tenant's own key answers the epoch."""
    async with _client(nats_container) as nc:
        source = EpochGenerationSource(nc)
        await source.current(_CUSTOMER_TABLE)
        a = value_tenant("tenant-a")
        mine = await source.advance_with_change(_CUSTOMER_TABLE, [ChangedRow(ids=["a1"], tenant=a)])
        await source.advance_with_change(_CUSTOMER_TABLE, None)  # a later record under _all, none before it
        reader = EpochGenerationReader(nc, tenants=PodTenants(customer="tenant-a"))
        held = await reader.change(_CUSTOMER_TABLE, mine)
        assert held is not None and [row.ids for row in held.rows] == [["a1"]]
