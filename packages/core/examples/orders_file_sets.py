"""Orders: publish files from a table, read its copy by key, follow its delta files, and what recovery answers.

The runnable sample of ``docs/copies-and-file-sets.md``. Every Python block on that page is a verbatim excerpt of
this file, and ``packages/core/tests/unit/collections/test_orders_file_sets_sample.py`` runs it and holds every
line the page shows it printing.

Run it from the repo root::

    uv run --frozen python packages/core/examples/orders_file_sets.py

One table, ``orders``, keyed ``(region, customer, order_id)`` and cut into one part per region. Everything runs on
one machine under a temporary directory. Two things a pod gets from 3tears' writer and NATS are played here by small
stand-ins, each named as such: the epoch log with the writer's fold of it into the durable delta list
(:class:`SampleLog`), and the writer's answer to a named ask for a lost file (:class:`SampleAsks`). The NATS buckets
are 3tears' in-memory KV (``threetears.core.testing.kv``). Everything else is the library as a pod runs it: the copy
(``SharedCopyBackend``), the keyed reads in a worker process, the durable list reads, the file-set writer and the
update pass.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, cast

import pyarrow as pa
import pyarrow.compute as pc

from threetears.core.collections.copy_parts import PartRule
from threetears.core.collections.cut_updates import SET_POSITION_PREFIX, SetUpdate, UpdatePass, update_set
from threetears.core.collections.delta_files import TableDelta, read_delta_key_rows, write_delta_file
from threetears.core.collections.delta_list import (
    append_delta_list_job,
    delta_file_ranges_at,
    delta_list_gap,
    delta_list_position,
    position_text,
)
from threetears.core.collections.epoch_change import ChangedRow, EpochChange, EpochWalk, delta_range_keys
from threetears.core.collections.failed_cuts import FAILED_CUT_PREFIX
from threetears.core.collections.file_sets import FileSetSpec, FileSetTable, FileSetWriter
from threetears.core.collections.keyed_parts import MisshapenTableError
from threetears.core.collections.moved_keys import DELETED_COLUMN, MovedSource
from threetears.core.collections.moved_rows import CopyAt
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types
from threetears.core.collections.shared_copy import (
    KEYED_PREFIX_TABLES,
    KEYED_READ_TABLES,
    KEYS,
    ROWS,
    ChangePage,
    SharedCopyBackend,
    keyed_prefix_rows_job,
    keyed_rows_job,
)
from threetears.core.coordination import KVLease
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import SharedArrowPool, SharedArrowStore
from threetears.core.testing.delta_lists import delta_list_entry
from threetears.core.testing.kv import FakeNatsClient
from threetears.nats.kv import KvBucketLike

TABLE: Final = "orders"
KEY: Final = ("region", "customer", "order_id")
SCHEMA: Final = pa.schema(
    [("region", pa.string()), ("customer", pa.int64()), ("order_id", pa.int64()), ("amount", pa.int64())]
)
#: the copy cuts the table into one part per region, each part in key order
RULE: Final = PartRule(TABLE, KEY, scope_column="region")
REGIONS: Final = ("east", "north", "south", "west")
#: the file set: one cut per region, each cut its own files
SET: Final = "shop/orders"
#: the epoch log's incarnation: every position is ``log:<N>``
INCARNATION: Final = "log"
COLUMNS: Final = (
    Column(name="region", column_type=STRING_TYPE),
    Column(name="customer", column_type=BIGINT_TYPE),
    Column(name="order_id", column_type=BIGINT_TYPE),
    Column(name="amount", column_type=BIGINT_TYPE),
)
AT: Final = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


def orders(rows: Sequence[tuple[str, int, int, int]]) -> pa.Table:
    """``(region, customer, order_id, amount)`` tuples as the table's rows."""
    return pa.table(
        {name: [row[index] for row in rows] for index, name in enumerate(SCHEMA.names)},
        schema=SCHEMA,
    )


def keys_of(rows: Sequence[tuple[str, int, int]]) -> pa.Table:
    """``(region, customer, order_id)`` tuples as asked keys."""
    return pa.table({name: [row[index] for row in rows] for index, name in enumerate(KEY)}, schema=_KEY_SCHEMA)


_KEY_SCHEMA: Final = pa.schema([SCHEMA.field(name) for name in KEY])


class SampleLog:
    """STAND-IN for the writer's side. In a pod, 3tears' writer saves each commit's delta file, appends its record to
    the NATS epoch log, and its fold (``DeltaFolds``) writes the record into the table's durable delta list. Here one
    object does all three. It answers the two reads a consumer makes of the log (``EpochChangeReader``)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.records: dict[int, EpochChange] = {}
        self.seq = 0
        self.listed = 0

    def head(self) -> str:
        return f"{INCARNATION}:{self.seq}"

    def commit(self, rows: pa.Table | None = None, deletes: Sequence[tuple[str, int, int]] = ()) -> str:
        """one transaction's change to ``orders``: its delta file, its record, and the record listed."""
        delta = TableDelta(name=TABLE, types=rail_arrow_types(COLUMNS), key=KEY)
        if rows is not None:
            delta.arrow(rows, list(SCHEMA.names))
        if deletes:
            delta.deletes(list(deletes))
        self.seq += 1
        file = write_delta_file(self.root, delta, f"w{self.seq}")
        ids = [] if rows is None else [[str(value) for value in row.values()] for row in rows.select(KEY).to_pylist()]
        ids += [[str(value) for value in key] for key in deletes]
        record = EpochChange(table=TABLE, token=self.head(), rows=[ChangedRow(ids=one) for one in ids], delta_file=file)
        self.records[self.seq] = record
        self.listed += 1
        append_delta_list_job(
            str(self.root), TABLE, INCARNATION, f"{INCARNATION}:0", [delta_list_entry(self.listed, record)]
        )
        return record.token

    def lost_span(self) -> str:
        """a span of records the log let go before the fold heard them (the writer down past the log's retention):
        the fold lists it as a gap. Nothing durable names those records, so nothing can fill it."""
        after = self.head()
        self.seq += 1
        self.records[self.seq] = EpochChange(table=TABLE, token=self.head(), keys_unknown=True)
        self.listed += 1
        append_delta_list_job(
            str(self.root), TABLE, INCARNATION, f"{INCARNATION}:0", [delta_list_gap(self.listed, after, self.head())]
        )
        return self.head()

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        record = self.records.get(int(token.rpartition(":")[2]))
        return record if record is not None and record.table == table_name else None

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        low, high = int(after.rpartition(":")[2]), int(upto.rpartition(":")[2])
        found = (self.records.get(seq) for seq in range(low + 1, high + 1))
        return EpochWalk(changes=tuple(r for r in found if r is not None and r.table == table_name), complete=True)


class SampleAsks:
    """STAND-IN for the writer's answer to a named ask (``DeltaRecreateRequester.named_file``, which asks over NATS).
    In a pod the writer rebuilds the lost file from L3 by key, under the same name, and answers ``recreated``. Here it
    writes the file back from what the sample kept."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.kept: dict[str, bytes] = {}
        self.asked: list[str] = []

    async def named_file(self, table: str, file: str, token: str) -> str:
        self.asked.append(f"{table} {file} at {token}")
        (self.root / file).write_bytes(self.kept[file])
        return "recreated"


class Shop:
    """the pieces one process holds: the copy and its store, the workers, the volume, the buckets."""

    def __init__(self, base: Path) -> None:
        self.volume = base / "volume"
        self.volume.mkdir(parents=True)
        self.store = SharedArrowStore(base / "shm", max_bytes=1 << 30)
        self.copy = SharedCopyBackend(self.store, {TABLE: SCHEMA}, {TABLE: RULE})
        self.reads = SharedArrowPool(self.store, workers=1, private_bytes=1 << 30, name="orders-reads")
        self.files = ProcessWorkers(workers=2, name="orders-files")
        self.writer = FileSetWriter(self.volume, workers=self.files, handoff=self.store)
        self.log = SampleLog(self.volume)
        self.asks = SampleAsks(self.volume)

    def version(self) -> str:
        current = self.store.current
        assert current is not None, "the copy has published a version"
        return current.name

    async def close(self) -> None:
        await self.reads.close()
        await self.files.close()
        await self.copy.close()


# -- Publish files from your table -----------------------------------------------------------------------------------


def cut_spec(region: str) -> FileSetSpec:
    """one region's cut: the table's columns, its key, the newest row per key."""
    return FileSetSpec(set_name=SET, cut=region, tables={TABLE: FileSetTable(schema=SCHEMA, key=KEY, kind="newest")})


SOURCE: Final = MovedSource(table=TABLE, key=KEY, scope_column="region")


async def publish_first(shop: Shop, rows: pa.Table) -> None:
    """the cold start: the copy takes every row, and each cut's first file is a full."""
    token = shop.log.commit(rows)
    await shop.copy.apply([ChangePage(ROWS, TABLE, rows)], whole={TABLE})
    for region in REGIONS:
        part = rows.filter(pc.equal(rows["region"], region))
        await shop.writer.write_full(cut_spec(region), 0, {TABLE: part}, data_time=AT, reached={TABLE: token})


async def one_pass(shop: Shop, positions: KvBucketLike, leases: KvBucketLike) -> SetUpdate:
    """one pass over the whole set: what moved since the set's position, read once, written into the cuts it names."""
    version = shop.version()
    at = UpdatePass(
        pool=shop.reads,
        reader=shop.log,
        delta_root=shop.volume,
        list_workers=shop.files,
        asks=shop.asks,
        sources=(SOURCE,),
        copy=CopyAt(root=str(shop.store.root), version=version, rules=shop.copy.rules, schemas={TABLE: SCHEMA}),
        wanted={TABLE: shop.log.head()},
        data_time=AT,
    )
    lease = KVLease(None, bucket=leases, pod_id="pod-a", expire_entries=True)
    with shop.store.lease(version):
        return await update_set(
            positions,
            lease,
            shop.writer,
            at,
            [cut_spec(region) for region in REGIONS],
            concurrency=2,
            # the set's keys are the caller's: led by its lease's scope, the one its grant covers
            position_prefix=lease.stored_key(SET_POSITION_PREFIX),
            failed_prefix=lease.stored_key(FAILED_CUT_PREFIX),
        )


def said(done: SetUpdate) -> None:
    """what one pass did, cut by cut."""
    print(f"cuts named: {list(done.named)}; changes read once: {done.read_costs.delta_files_read} delta file(s)")
    for update in done.updates:
        write = update.write
        assert write is not None
        print(
            f"  {update.outcome.cut.cut}: {write.wrote}, {write.costs.rows_written} row(s) in "
            f"{write.costs.files_written} file(s), {write.costs.parts_read} copy part(s) read, "
            f"{write.costs.l3_requests} L3 request(s)"
        )
        for stuck in write.cannot_advance:
            print(f"  {stuck.table} cannot advance: {stuck.kind} ({stuck.reason}); nothing written in its place")


async def publish(shop: Shop, positions: KvBucketLike, leases: KvBucketLike) -> None:
    print("== publish files from your table")
    await publish_first(shop, orders([(r, c, o, 10 * o) for r in REGIONS for c in range(50) for o in range(20)]))
    changed = orders([("east", 7, 3, 999), ("east", 7, 30, 120), ("west", 2, 5, 55)])
    shop.log.commit(changed, deletes=[("west", 2, 6)])
    await shop.copy.apply([ChangePage(ROWS, TABLE, changed), ChangePage(KEYS, TABLE, keys_of([("west", 2, 6)]))])
    said(await one_pass(shop, positions, leases))
    live = await shop.writer.live(SET, "east")
    assert live is not None
    print(f"east's live chain: {[file['kind'] for file in live['files']]}")


# -- Read a copy by key ----------------------------------------------------------------------------------------------


async def read_by_key(shop: Shop) -> None:
    print("== read a copy by key")
    version = shop.version()
    asked = keys_of([("east", 7, 3), ("west", 2, 5), ("west", 2, 6)])
    with shop.store.lease(version):
        done = await shop.reads.run(
            keyed_rows_job,
            str(shop.store.root),
            version,
            RULE,
            None,
            read=False,
            tables={KEYED_READ_TABLES[0]: asked},
            result_bytes=1 << 20,
        )
    assert done.segment is not None
    try:
        found, absent = done.segment.tables[KEYED_READ_TABLES[1]], done.segment.tables[KEYED_READ_TABLES[2]]
        print(f"found: {found.to_pylist()}")
        print(f"absent (safe to treat as deleted): {absent.to_pylist()}")
        print(f"parts mapped: {done.value.parts_mapped} of {len(REGIONS)}; rows taken: {done.value.taken}")
    finally:
        done.segment.close()

    customer = pa.table({"region": ["east"], "customer": pa.array([7], pa.int64())})
    with shop.store.lease(version):
        group = await shop.reads.run(
            keyed_prefix_rows_job,
            str(shop.store.root),
            version,
            RULE,
            ("order_id", "amount"),
            read=False,
            tables={KEYED_PREFIX_TABLES[0]: customer},
            result_bytes=1 << 20,
        )
    assert group.segment is not None
    try:
        rows = group.segment.tables[KEYED_PREFIX_TABLES[1]]
        print(f"east customer 7: {rows.num_rows} orders, {sum(rows['amount'].to_pylist())} in all")
    finally:
        group.segment.close()


# -- Follow delta files from any position ----------------------------------------------------------------------------


async def follow(shop: Shop, since: str) -> None:
    print("== follow delta files from any position")
    place = await delta_list_position(shop.log, shop.volume, TABLE, since, workers=shop.files)
    assert place.position is not None, place.reason
    (span,) = await delta_file_ranges_at(
        shop.log, shop.volume, {TABLE: (place.position, shop.log.head())}, workers=shop.files
    )
    print(f"from {since}: {len(span.span.records)} record(s), {span.blocks_read} list block(s) read")
    reads = {}
    for record in span.span.records:
        assert record.file is not None
        # a small file read in a thread; a range of many goes through moved_keys, which reads in a worker
        reads[record.file] = await asyncio.to_thread(
            read_delta_key_rows, shop.volume / record.file, state_column="region"
        )
        moved = reads[record.file].rows
        print(f"  {record.token}: {moved.num_rows} key(s) moved, {sum(moved[DELETED_COLUMN].to_pylist())} deleted")
    assert span.reached is not None
    print(f"keys: {delta_range_keys(span.span, reads).outcome}; next read starts after {position_text(span.reached)}")


# -- Recovery --------------------------------------------------------------------------------------------------------


async def recover(shop: Shop, positions: KvBucketLike, leases: KvBucketLike) -> None:
    print("== recovery: a lost delta file")
    changed = orders([("north", 1, 1, 5)])
    shop.log.commit(changed)
    file = shop.log.records[shop.log.seq].delta_file
    assert file is not None
    shop.asks.kept[file] = (shop.volume / file).read_bytes()
    (shop.volume / file).unlink()
    await shop.copy.apply([ChangePage(ROWS, TABLE, changed)])
    first = await one_pass(shop, positions, leases)
    print(f"asked for: {shop.asks.asked}; waiting: {dict(first.read_costs.waiting)}; cuts named: {list(first.named)}")
    said(await one_pass(shop, positions, leases))

    print("== recovery: a part the keyed read refuses")
    wrong = PartRule(TABLE, KEY, scope_column="customer")
    version = shop.version()
    try:
        with shop.store.lease(version):
            await shop.reads.run(
                keyed_rows_job,
                str(shop.store.root),
                version,
                wrong,
                None,
                read=False,
                tables={KEYED_READ_TABLES[0]: keys_of([("east", 7, 3)])},
                result_bytes=1 << 20,
            )
    except MisshapenTableError as refused:
        print(f"refused, never answered absent: {type(refused).__name__} for {refused.table}")
    changed = orders([("east", 9, 9, 90)])
    shop.log.commit(changed)
    await shop.copy.apply([ChangePage(ROWS, TABLE, changed)])
    # a pass reads each table by the rule its version recorded for its parts, never the rule it is handed
    said(await one_pass(shop, positions, leases))

    print("== recovery: a gap in the list")
    shop.log.lost_span()
    changed = orders([("south", 4, 2, 77)])
    shop.log.commit(changed)
    await shop.copy.apply([ChangePage(ROWS, TABLE, changed)])
    gapped = await one_pass(shop, positions, leases)
    print(f"cannot advance: {dict(gapped.read_costs.cannot_advance)}; cuts named: {list(gapped.named)}")
    print(f"the set's position held: {gapped.reached == gapped.start}")


async def main(base: Path) -> None:
    """every task in order, under ``base``."""
    shop = Shop(base)
    try:
        positions = cast(KvBucketLike, await FakeNatsClient().kv_bucket(name="file-set-positions"))
        leases = cast(KvBucketLike, await FakeNatsClient().kv_bucket(name="leases"))
        await publish(shop, positions, leases)
        await read_by_key(shop)
        await follow(shop, f"{INCARNATION}:1")
        await recover(shop, positions, leases)
    finally:
        await shop.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as scratch:
        asyncio.run(main(Path(scratch)))
    sys.exit(0)
