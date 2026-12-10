"""The scrub's margin check judges each record against the newest keeper mark before it, reading only the marks a batch
needs.

On cobalt dev (2026-12-10) the check read every mark of the log each pass (600 and more) and compared each of up to
1,000 records with all of them: about 600,000 comparisons a catch-up pass on the hub's serving loop, a 0.05 to 0.08 s
stall once a minute. It now reads the newest mark before the batch and the marks inside it, by the marks' position
index, and finds each record's mark by bisect. The pool here answers the two marks statements as the table would, by
their bounds, order, limit and page cursor, and counts the rows it returns.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from threetears.core.collections.epoch_change import ChangedRow, EpochChange
from threetears.core.collections.log_keeper import LogKeeper
from threetears.core.ddl.keeper_marks import MARKS_TABLE
from threetears.core.ddl.row_epoch import restore_floor
from threetears.core.testing.kv import FakeNatsClient
from threetears.epoch import EpochGenerationSource

_INCARNATION = "inc-a"
_SCHEMA = "ring"


class _MarksPool:
    """the keeper's marks table: answers its keyed reads by their incarnation, ``seq`` bounds, page cursor, order and
    limit, and counts the rows each answer holds."""

    def __init__(self, marks: list[dict[str, Any]]) -> None:
        self.marks = marks
        self.rows_read = 0
        self.statements = 0

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        if MARKS_TABLE not in query:
            return []
        self.statements += 1
        held = [mark for mark in self.marks if mark["log_incarnation"] == args[0]]
        for op, index in re.findall(r't\."seq" ([<>]) \$(\d+)\)', query):
            bound = int(args[int(index) - 1])
            held = [mark for mark in held if (mark["seq"] > bound if op == ">" else mark["seq"] < bound)]
        past = re.search(r'\(t\."seq", t\."id"\) > \(\$(\d+)::text::bigint, \$(\d+)::text::uuid\)', query)
        if past is not None:
            after = (int(args[int(past.group(1)) - 1]), uuid.UUID(args[int(past.group(2)) - 1]))
            held = [mark for mark in held if (mark["seq"], mark["id"]) > after]
        held.sort(key=lambda mark: (mark["seq"], mark["id"]), reverse='"seq" DESC' in query)
        limit = re.search(r"LIMIT (\d+)", query)
        answer = held[: int(limit.group(1))] if limit is not None else held
        self.rows_read += len(answer)
        return answer

    async def execute(self, query: str, *args: Any) -> str:
        raise AssertionError(f"the margin check writes nothing: {query}")

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[Any]:
        raise AssertionError("the margin check takes no connection of its own")
        yield


def _mark(seq: int, at: datetime, number: int, incarnation: str = _INCARNATION) -> dict[str, Any]:
    return {"log_incarnation": incarnation, "seq": seq, "at": at, "id": uuid.UUID(int=number)}


def _record(seq: int, s_min: int | None) -> EpochChange:
    # each record its own table: the margin line names it, so each verdict is known by its record
    return EpochChange(
        table=f"results_{seq}_{s_min}", token=f"{_INCARNATION}:{seq}", rows=[ChangedRow(ids=["a"])], s_min=s_min
    )


def _x(at: datetime) -> int:
    return restore_floor(int(at.timestamp() * 1000))


def _old_below_floor(
    records: list[EpochChange], marks: list[dict[str, Any]]
) -> list[tuple[str, int, int, datetime, int]]:
    """the check as it was before 2026-12-10: every mark of the log, and for each record a list of every mark before
    it, the last of them its mark."""
    ordered = sorted(
        (mark for mark in marks if mark["log_incarnation"] == _INCARNATION), key=lambda one: (one["seq"], one["id"])
    )
    found: list[tuple[str, int, int, datetime, int]] = []
    for record in records:
        seq = int(record.token.rpartition(":")[2])
        before = [mark for mark in ordered if mark["seq"] < seq]
        if record.s_min is not None and before and record.s_min < _x(before[-1]["at"]):
            found.append((record.token, record.s_min, before[-1]["seq"], before[-1]["at"], _x(before[-1]["at"])))
    return found


def _judged(caplog: pytest.LogCaptureFixture) -> list[tuple[str, int, int, int]]:
    """the margin lines the check logged: each record's token and ``s_min``, its mark's position and X."""
    lines = [getattr(record, "extra_data", {}) for record in caplog.records if record.levelno == logging.ERROR]
    judged = [
        (line["epoch"], line["s_min"], int(str(line["mark"]).rpartition(":")[2]), line["floor"])
        for line in lines
        if "floor" in line
    ]
    caplog.clear()
    return judged


async def test_each_record_is_judged_against_the_same_mark_and_floor_as_over_every_mark(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Flips if any record's verdict, mark or floor differs from the check over every mark of the log: records before
    the first mark (judged by none), between marks, at a mark's own position (judged by the one before it), after two
    marks at one position (the later by id), and after the last; with ``s_min`` just below and at every mark's X, and
    none. A mark of another incarnation is never read. The whole set at once, and batches starting at, between and
    after marks."""
    caplog.set_level(logging.ERROR)
    start = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
    marks = [
        _mark(10, start, 1),
        _mark(20, start + timedelta(seconds=30), 2),
        _mark(20, start + timedelta(seconds=45), 3),
        _mark(35, start + timedelta(seconds=60), 4),
        _mark(50, start + timedelta(seconds=90), 5),
        _mark(30, start + timedelta(hours=1), 6, incarnation="inc-other"),
    ]
    stamps = sorted({_x(mark["at"]) + delta for mark in marks for delta in (-1, 0)})
    records = [_record(seq, s_min) for seq in (5, 10, 15, 20, 21, 35, 40, 50, 60) for s_min in (*stamps, None)]
    expected = _old_below_floor(records, marks)
    assert {(seq, at) for _, _, seq, at, _ in expected} == {
        (mark["seq"], mark["at"]) for mark in (marks[0], *marks[2:5])
    }, "the set exercises every mark of the log, the later of two at one position"
    keeper = LogKeeper(_MarksPool(marks), schema=_SCHEMA, log=EpochGenerationSource(FakeNatsClient()))

    assert await keeper.check_margins(_INCARNATION, records) == len(expected)
    assert _judged(caplog) == [(token, s_min, seq, floor) for token, s_min, seq, _, floor in expected]
    for first, last in ((15, 21), (20, 20), (21, 60), (51, 60), (5, 10)):
        batch = [record for record in records if first <= int(record.token.rpartition(":")[2]) <= last]
        old = _old_below_floor(batch, marks)
        assert await keeper.check_margins(_INCARNATION, batch) == len(old), (first, last)
        assert _judged(caplog) == [(token, s_min, seq, floor) for token, s_min, seq, _, floor in old], (first, last)


async def test_a_catch_up_batch_reads_only_the_marks_it_needs_at_night_size() -> None:
    """Flips if the margin check of a 1,000-record batch reads more marks than the newest one before the batch and those
    inside it, in more than two statements: on a log of 600 marks (one every 100 records, as one every 30 s across a
    window of hours) the check before 2026-12-10 read all 600 each pass, and every record was compared with each."""
    start = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
    marks = [_mark(seq * 100, start + timedelta(seconds=30 * seq), seq + 1) for seq in range(600)]
    first, last = 30_001, 31_000
    s_min = _x(start + timedelta(hours=10))
    records = [_record(seq, s_min) for seq in range(first, last + 1)]
    pool = _MarksPool(marks)
    keeper = LogKeeper(pool, schema=_SCHEMA, log=EpochGenerationSource(FakeNatsClient()))

    violations = await keeper.check_margins(_INCARNATION, records)

    # the anchor's page asks one row past its limit of one (keyset_page): two rows; then the 9 marks inside the batch
    needed = 2 + sum(1 for mark in marks if first <= mark["seq"] < last)
    assert violations == 0
    assert (pool.rows_read, pool.statements) == (needed, 2), f"read {pool.rows_read} marks of 600; {needed} needed"
