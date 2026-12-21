"""A delete's run markers are ONE statement, whatever the number of prefixes, and a load's replaced prefixes are
deleted under the load's write deadline.

Prod, 2026-12-20: a load replacing 1,400 prefixes of ``lsf_feed_why_sources`` (35 states x 40 runs) wrote its run
markers as 1,400 single-row INSERTs, one after another in one transaction, about 4.5 ms each (2.2-6.4 s of database
time). The transaction had the serving read's deadline (5 s, plus the reply's 2 s grace), timed out, and the load was
abandoned. The cost of a delete's markers is one statement; the transaction's bound is the load's.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.delta_files import LoadDelta
from threetears.core.collections.schema_backed import INT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.ddl.row_epoch import row_versions, wall_clock_ms
from threetears.core.testing.l1_tables import TEST_L1_TABLE

from packages.core.tests.arrow_door_support import RecordingHub, collection_of
from packages.core.tests.unit.ddl.versioned_store_support import held, store_of

#: an LSF table as reports declares ``lsf_feed_why_sources``: its key leads with the state (the scope), then the run
_FEED = TableSchema(
    name="lsf_feed_why_sources",
    primary_key=("join_state_code", "run_id", "geo_id"),
    columns=[
        Column("join_state_code", STRING_TYPE),
        Column("run_id", INT_TYPE),
        Column("geo_id", STRING_TYPE),
        Column("value", INT_TYPE),
    ],
    row_epoch=row_versions("join_state_code"),
    l1_eviction=TEST_L1_TABLE,
)

#: a versioned table that saves delta files, its key naming its scope: a load's replaced prefixes take run markers
_STAMPED = TableSchema(
    name="stamped_results",
    primary_key=("office_key", "geo_id"),
    columns=[
        Column("office_key", STRING_TYPE),
        Column("geo_id", STRING_TYPE),
        Column("votes", INT_TYPE, nullable=True),
    ],
    row_epoch=row_versions("office_key"),
    l1_eviction=TEST_L1_TABLE,
    delta_files=True,
)


def _prefixes(states: int, runs: int) -> list[dict[str, Any]]:
    """``states`` x ``runs`` run prefixes, as a load replacing every held run of each state names them."""
    return [{"join_state_code": f"S{state:02d}", "run_id": run} for state in range(states) for run in range(runs)]


@pytest.mark.parametrize(("states", "runs"), [(1, 40), (35, 40)], ids=["40 prefixes", "1,400 prefixes"])
async def test_a_delete_s_run_markers_are_one_statement_at_40_and_at_1400_prefixes(states: int, runs: int) -> None:
    """Flips if the statements a delete's run markers send grow with its prefixes (one INSERT a prefix: 1,400 on prod
    2026-12-20, past the transaction's deadline). The count is held at two sizes: one statement at each, and the one
    statement binds every prefix."""
    conn = held(MagicMock())
    conn.execute = AsyncMock(return_value=f"INSERT 0 {states * runs}")
    conn.fetchrow = AsyncMock(return_value={"whole": None, "reach": None, "guard": "g", "noted": None})
    store = store_of(_FEED)
    epoch = (wall_clock_ms() << 15) + 3
    prefixes = _prefixes(states, runs)
    async with CallerTransaction(conn):
        marked = await store.delete_prefixes(_FEED.name, prefixes, conn=conn, epoch=epoch, source_version=9)
    inserts = [
        call.args
        for call in conn.execute.await_args_list
        if call.args[0].startswith("INSERT INTO threetears_run_markers")
    ]
    assert len(inserts) == 1, f"{len(prefixes)} prefixes sent {len(inserts)} marker statements, not one"
    [(_sql, table, bound_epoch, states_bound, runs_bound, version)] = inserts
    assert (table, bound_epoch, version) == (_FEED.name, epoch, 9)
    assert list(zip(states_bound, runs_bound, strict=True)) == [
        (prefix["join_state_code"], prefix["run_id"]) for prefix in prefixes
    ]
    assert marked == len(prefixes)


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """the delta files' directory: a load of a table that opts in to delta files saves one."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


def _delete_begin(hub: RecordingHub) -> dict[str, Any]:
    """the ``tx.begin`` of the transaction that sent the load's ``tx.delete_prefixes``."""
    begun: dict[str, Any] | None = None
    for subject, data in hub.raw:
        if subject.endswith("tx.begin"):
            begun = json.loads(data)
        elif subject.endswith("tx.delete_prefixes"):
            assert begun is not None, "the replaced prefixes' delete ran in no transaction"
            return begun
    raise AssertionError("the load sent no tx.delete_prefixes")


@pytest.mark.parametrize(("timeout_ms", "expected"), [(None, 60_000), (45_000, 45_000)])
async def test_a_load_s_replaced_prefixes_are_deleted_under_the_load_s_write_deadline(
    root: Path, timeout_ms: int | None, expected: int
) -> None:
    """Flips if the transaction deleting a load's replaced prefixes takes the connection's own deadline (a serving
    read's 5 s: prod 2026-12-20's timeout) and not the load's write deadline (its ``timeout_ms``, else
    ``LOAD_TIMEOUT_MS``)."""
    del root
    hub = RecordingHub(write_arrow=True)
    collection = collection_of(_STAMPED)
    collection.l3_pool = hub.proxy()
    assert collection.LOAD_TIMEOUT_MS == 60_000
    await collection.load_files(
        [],
        columns=["office_key", "geo_id", "votes"],
        delta=LoadDelta(rows=[], replaces=[{"office_key": "sn_NC1"}]),
        write_version=17,
        timeout_ms=timeout_ms,
    )
    assert _delete_begin(hub)["statement_timeout_ms"] == expected
