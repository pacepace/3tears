"""A run marker carries the write that wrote it (``RUN_MARKER_VERSION``; the owner's ruling of 2026-12-13, design A of
``design-dead-write-rows-stay-out``: a dead write's clear of a run counts for no reader, ``CountCut``).

The expand step: the column is nullable, an unstamped marker's statement names the four columns as before (an older
writer, or a table the expand has not reached), and a stamped one binds the version after the prefix's values.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.ddl.row_epoch import wall_clock_ms
from threetears.core.ddl.run_markers import RUN_MARKERS_EXPAND, run_marker_insert_sql

from packages.core.tests.unit.ddl.test_append_only_writes import _PROJECTIONS, _held, _store


@pytest.fixture
def now() -> int:
    """a stamp of now, as a transaction's clock draws one, drawn when the test runs (a stale one is refused)."""
    return wall_clock_ms() << 15


def test_a_stamped_marker_binds_the_write_version_after_its_prefix_and_an_unstamped_one_is_as_before() -> None:
    """Flips if an unstamped marker's statement changes (an older table holds no version column), or a stamped one
    binds the version anywhere but after the prefix's values."""
    assert run_marker_insert_sql(["text", "integer"], 0) == (
        "INSERT INTO threetears_run_markers (table_name, scope, prefix, epoch) VALUES "
        "($1, ($3::text)::text, array_to_string(ARRAY[($3::text)::text, ($4::integer)::text], chr(31)), $2)"
    )
    assert run_marker_insert_sql(["text", "integer"], 0, stamped=True) == (
        "INSERT INTO threetears_run_markers (table_name, scope, prefix, epoch, source_version) VALUES "
        "($1, ($3::text)::text, array_to_string(ARRAY[($3::text)::text, ($4::integer)::text], chr(31)), $2, "
        "$5::bigint)"
    )
    assert RUN_MARKERS_EXPAND == (
        "ALTER TABLE threetears_run_markers ADD COLUMN IF NOT EXISTS source_version BIGINT"
    ), "nullable, no default, no index: a catalog change alone on PostgreSQL and YugabyteDB"


async def test_a_direct_store_stamps_each_run_marker_with_the_write_version(now: int) -> None:
    """Flips if a store on a direct connection drops the write's version a delete names, or stamps a marker of a
    delete that names none."""
    conn = _held(MagicMock())
    conn.execute = AsyncMock(return_value="INSERT 0 1")
    conn.fetchrow = AsyncMock(return_value={"whole": None, "reach": None, "guard": "g", "noted": None})
    store = _store(_PROJECTIONS)
    async with CallerTransaction(conn):
        await store.delete_prefixes(
            "ve_projections", [{"join_state_code": "PA", "run_id": 7}], conn=conn, epoch=now + 3, source_version=41
        )
        await store.delete_prefixes(
            "ve_projections", [{"join_state_code": "PA", "run_id": 8}], conn=conn, epoch=now + 4
        )
    inserts = [
        call.args
        for call in conn.execute.await_args_list
        if call.args[0].startswith("INSERT INTO threetears_run_markers")
    ]
    assert [args[1:] for args in inserts] == [
        ("ve_projections", now + 3, "PA", 7, 41),
        ("ve_projections", now + 4, "PA", 8),
    ]
    assert "source_version" in inserts[0][0] and "source_version" not in inserts[1][0]
