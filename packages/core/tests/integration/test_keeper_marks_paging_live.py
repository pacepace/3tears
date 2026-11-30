"""Integration: a restore reads every mark of a lost log past one page, on the real marks table.

The keeper's paged read of a log's marks (``LogKeeper.marks_past``, the restore's ``_marks_of`` and the scrub) binds
the last mark's place to start each page after the first. Bound as text against the marks' BIGINT position and UUID id
it was ``operator does not exist: bigint >= text`` on every page past the first 500 marks: a hub marks every 30 s, so
any hub up a few hours failed every scrub. Postgres and YugabyteDB alike.

Against the session ``db_container``; set ``THREETEARS_TEST_POSTGRES_URL`` to a YugabyteDB URL to run them there.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest

from threetears.core.collections.log_keeper import LogKeeper

pytestmark = pytest.mark.integration


class _NoLog:
    """the keeper's change log, never read by the reads under test."""

    #: names no database on its records: the keeper reads this at construction (EpochGenerationSource.database)
    database = None

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the reads under test read no change log ({name})")


class _Pool:
    """one connection as the keeper's pool."""

    def __init__(self, conn: asyncpg.Connection) -> None:
        self._conn = conn

    async def fetch(self, query: str, *args: Any) -> Any:
        return await self._conn.fetch(query, *args)

    async def execute(self, query: str, *args: Any) -> Any:
        return await self._conn.execute(query, *args)

    def acquire(self) -> Any:
        conn = self._conn

        class _Held:
            async def __aenter__(self) -> asyncpg.Connection:
                return conn

            async def __aexit__(self, *exc: object) -> None:
                return None

        return _Held()


#: the lost log's marks: past two full pages of 500, two marks a position so the id breaks ties across a page's edge
_MARKS = 1203
_MARKED_AT = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
async def keeper(db_container: str) -> AsyncIterator[tuple[LogKeeper, asyncpg.Connection, str]]:
    """a keeper over its installed marks table, holding one lost log's marks and another log's beside them."""
    schema = f"markpage_{uuid.uuid4().hex[:8]}"
    conn = await asyncpg.connect(db_container, command_timeout=600)
    try:
        await conn.execute(f"CREATE SCHEMA {schema}")
        keeper = LogKeeper(_Pool(conn), schema=schema, log=_NoLog())
        await keeper.install()
        await conn.execute(
            f"INSERT INTO {schema}.threetears_change_note_marks (log_incarnation, seq, at) "  # noqa: S608 - test identifiers
            "SELECT CASE WHEN g <= $2 THEN 'lost' ELSE 'other' END, (g % $2) / 2, "
            "$1::timestamptz + make_interval(secs => g) FROM generate_series(1, $2 + 50) g",
            _MARKED_AT,
            _MARKS,
        )
        yield keeper, conn, schema
    finally:
        await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await conn.close()


async def test_a_restore_reads_every_mark_of_a_lost_log_past_one_page(
    keeper: tuple[LogKeeper, asyncpg.Connection, str],
) -> None:
    """Flips if the read of a lost log's marks fails, or misses or repeats a mark, once the log holds more than one
    page of marks: each page after the first binds the place past the last as the marks' own column types."""
    marks, conn, schema = keeper
    expected = [
        (int(row["seq"]), row["id"])
        for row in await conn.fetch(
            f"SELECT seq, id FROM {schema}.threetears_change_note_marks "  # noqa: S608 - test identifiers
            "WHERE log_incarnation = 'lost' ORDER BY seq, id"
        )
    ]
    assert len(expected) == _MARKS
    found = await marks.marks_past("lost", None)
    assert [(int(row["seq"]), row["id"]) for row in found] == expected
    past = await marks.marks_past("lost", 100)
    assert [(int(row["seq"]), row["id"]) for row in past] == [mark for mark in expected if mark[0] > 100]
    assert len(past) > 500, "the floor still leaves more than a page"
    # what a restore and the scrub read the lost log's marks by: LogKeeper._marks_of is marks_past(incarnation, None),
    # each row as a mark, so its positions are the read above's, in its order
    assert [int(row["seq"]) for row in found] == [seq for seq, _ in expected]
