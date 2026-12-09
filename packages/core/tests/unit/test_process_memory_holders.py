"""A process's memory report names its holders (:func:`threetears.core.process_memory.register_holder`): each registered
structure's bytes and count in the report and its log line, largest first; an owner held weakly (let go, it is neither
kept alive nor reported) and dropped at its close; a holder that raises named as failed without breaking the report;
what Arrow tables keep alive measured by their distinct root buffers (a select over a worker's reply keeps the whole
reply); and a worker pool's arguments counted while a job is out."""

from __future__ import annotations

import asyncio
import gc
import logging
import time
import weakref
from typing import Any

import pytest

from threetears.core.process_memory import (
    ArrowHeld,
    HolderSize,
    MemoryReporter,
    register_holder,
    unregister_holders,
)
from threetears.core.process_workers import ProcessWorkers

pa = pytest.importorskip("pyarrow")
pa_ipc = pytest.importorskip("pyarrow.ipc")


def _no_proc(path: str) -> str:
    """
    :param path: a ``/proc`` file
    :ptype path: str
    :return: never
    :rtype: str
    :raises FileNotFoundError: always: no ``/proc`` here, so only the holders are of interest
    """
    raise FileNotFoundError(path)


def _reporter() -> MemoryReporter:
    """
    :return: a reporter reading no ``/proc`` and no heap, its thread not started
    :rtype: MemoryReporter
    """
    return MemoryReporter("serving", read=_no_proc, heap=lambda: None)


class _Owner:
    """a structure that holds rows: its bytes and rows as its owner keeps them."""

    def __init__(self, nbytes: int, rows: int) -> None:
        self.nbytes = nbytes
        self.rows = rows

    def size(self) -> HolderSize:
        """
        :return: what it holds
        :rtype: HolderSize
        """
        return HolderSize(nbytes=self.nbytes, count=self.rows, top="votes")


def _reported(report: Any) -> dict[str, HolderSize]:
    """
    :param report: a memory report
    :ptype report: MemoryReport
    :return: its holders by name
    :rtype: dict[str, HolderSize]
    """
    return dict(report.holders)


def test_a_holder_is_reported_until_its_owner_unregisters_and_never_kept_alive() -> None:
    owner = _Owner(3 << 20, 1000)
    register_holder(owner, "test.held_rows", _Owner.size)
    assert _reported(_reporter().report())["test.held_rows"] == HolderSize(3 << 20, 1000, "votes")
    unregister_holders(owner)
    assert "test.held_rows" not in _reported(_reporter().report())
    # held weakly: an owner let go is collected, and the next report names it no more
    register_holder(owner, "test.held_rows", _Owner.size)
    gone = weakref.ref(owner)
    del owner
    gc.collect()
    assert gone() is None
    assert "test.held_rows" not in _reported(_reporter().report())


def test_the_report_lists_holders_largest_first_and_sums_one_name_over_its_owners(
    caplog: pytest.LogCaptureFixture,
) -> None:
    owners = (_Owner(1 << 20, 10), _Owner(5 << 20, 20), _Owner(2 << 20, 5))
    register_holder(owners[0], "test.small", _Owner.size)
    register_holder(owners[1], "test.big", _Owner.size)
    register_holder(owners[2], "test.big", _Owner.size)
    counted = _Owner(0, 7)
    register_holder(counted, "test.counted", lambda owner: HolderSize(nbytes=None, count=owner.rows))
    try:
        with caplog.at_level(logging.INFO, logger="threetears.core.process_memory"):
            report = _reporter().report()
        mine = [(name, size) for name, size in report.holders if name.startswith("test.")]
        # bytes largest first, the two owners of one name summed; a count-only holder last
        assert mine == [
            ("test.big", HolderSize(7 << 20, 25, "votes")),
            ("test.small", HolderSize(1 << 20, 10, "votes")),
            ("test.counted", HolderSize(None, 7)),
        ]
        [line] = [record for record in caplog.records if record.getMessage() == "process memory report"]
        holders = line.extra_data["holders"]  # type: ignore[attr-defined]
        assert holders["test.big"] == {"mib": 7.0, "count": 25, "top": "votes"}
        assert holders["test.counted"] == {"mib": None, "count": 7}
        names = [name for name in holders if name.startswith("test.")]
        assert names == ["test.big", "test.small", "test.counted"]
        assert line.extra_data["holders_read_ms"] >= 0  # type: ignore[attr-defined]
    finally:
        for owner in (*owners, counted):
            unregister_holders(owner)


def _broken(owner: _Owner) -> HolderSize:
    """
    :param owner: the owner
    :ptype owner: _Owner
    :return: never
    :rtype: HolderSize
    :raises RuntimeError: always
    """
    raise RuntimeError(f"cannot say ({owner.rows})")


def test_a_holder_that_raises_is_named_as_failed_and_the_report_goes_on(caplog: pytest.LogCaptureFixture) -> None:
    fine, broken = _Owner(1 << 20, 1), _Owner(0, 2)
    register_holder(fine, "test.fine", _Owner.size)
    register_holder(broken, "test.broken", _broken)
    try:
        with caplog.at_level(logging.INFO, logger="threetears.core.process_memory"):
            report = _reporter().report()
        assert ("test.broken", "RuntimeError: cannot say (2)") in report.holders_failed
        assert _reported(report)["test.fine"] == HolderSize(1 << 20, 1, "votes")
        [line] = [record for record in caplog.records if record.getMessage() == "process memory report"]
        assert line.extra_data["holders_failed"]["test.broken"] == "RuntimeError: cannot say (2)"  # type: ignore[attr-defined]
    finally:
        unregister_holders(fine)
        unregister_holders(broken)


def _reply(rows: int) -> bytes:
    """
    :param rows: the keys
    :ptype rows: int
    :return: a worker's reply: keys at their epochs as Arrow IPC stream bytes
    :rtype: bytes
    """
    table = pa.table(
        {
            "state": pa.array([f"S{i % 50}" for i in range(rows)]),
            "geo_id": pa.array([f"geo-{i}" for i in range(rows)]),
            "__epoch": pa.array(["inc-0123456789abcdef0123456789abcdef01234567:1"] * rows),
        }
    )
    sink = pa.BufferOutputStream()
    with pa_ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return bytes(sink.getvalue())


def test_arrow_held_counts_each_root_buffer_once_and_a_select_keeps_the_whole_reply() -> None:
    reply = _reply(4000)
    table = pa_ipc.open_stream(pa.py_buffer(reply)).read_all()
    picked = table.select(["geo_id"])
    measure = ArrowHeld()
    # the table, a select of it, and a slice of it keep one buffer alive: the reply's
    assert measure.measure([table, picked, table.slice(10, 100)]) == len(reply)
    assert measure.measure([picked]) == len(reply)
    # two replies, two roots; parts measured apart
    other = pa_ipc.open_stream(pa.py_buffer(_reply(10))).read_all()
    assert measure.measure_by([("a", [table]), ("b", [other, None])]) == {"a": len(reply), "b": len(_reply(10))}
    # a table built in this process: its own buffers
    built = pa.table({"n": pa.array(range(1000), pa.int64())})
    assert measure.measure([built]) >= 8000


def test_arrow_held_remembers_the_batches_it_saw_and_counts_one_heard_since() -> None:
    reply = _reply(4000)
    # one reply a batch, as each change heard is
    batches = [pa_ipc.open_stream(pa.py_buffer(_reply(4000))).read_all() for _ in range(200)]
    measure = ArrowHeld()
    assert measure.measure(batches) == 200 * len(reply)
    # read again (each batch a lookup now), and with one heard since and one let go
    assert measure.measure(batches) == 200 * len(reply)
    batches = [*batches[1:], pa_ipc.open_stream(pa.py_buffer(_reply(10))).read_all()]
    assert measure.measure(batches) == 199 * len(reply) + len(_reply(10))


def _held_job(blob: bytes, seconds: float) -> int:
    """a pool's job: holds its argument a while.

    :param blob: the argument
    :ptype blob: bytes
    :param seconds: how long
    :ptype seconds: float
    :return: the argument's length
    :rtype: int
    """
    time.sleep(seconds)
    return len(blob)


def test_a_worker_pools_arguments_are_counted_while_a_job_is_out() -> None:
    async def run() -> tuple[HolderSize, HolderSize]:
        workers = ProcessWorkers(workers=1, name="holders test")
        try:
            job = asyncio.ensure_future(workers.run(_held_job, b"x" * 300_000, 1.0))
            deadline = time.monotonic() + 30
            out = HolderSize(0, 0)
            while time.monotonic() < deadline and not job.done():
                report = await asyncio.to_thread(_reporter().report)
                out = _reported(report)["process_workers.holders test"]
                if out.count:
                    break
                await asyncio.sleep(0.02)
            assert await job == 300_000
            after = _reported(await asyncio.to_thread(_reporter().report))["process_workers.holders test"]
        finally:
            await workers.close()
        return out, after

    out, after = asyncio.run(run())
    assert out == HolderSize(300_000, 1)
    assert after == HolderSize(0, 0)
