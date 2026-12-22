"""a deployment whose group names are labels: ``register(runner, group_names_unique=False)``.

Such a deployment identifies a group by ``group_id`` alone; its ``name`` is what a person reads, and two groups of one
scope may share it. v001 then leaves out the two group-name unique indexes and v008 leaves them out of its live-only
swap; every other statement runs as before, every step keeps the name the ledger records, and the SQLAlchemy tables
(:func:`~threetears.agent.acl.l3_tables.register_acl_tables`) declare no uniqueness the database lacks. The reads that
leaned on the uniqueness hold without it: a customer's pages break a tie on a name by ``group_id``, and a lookup by a
name two live groups share refuses to pick one.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid7

import pytest
import sqlalchemy as sa

from threetears.agent.acl import GroupCollection
from threetears.agent.acl.l3_tables import register_acl_tables
from threetears.agent.acl.migrations import register
from threetears.agent.acl.migrations.v001_create_acl_tables import ACL_TABLES_DDL, create_acl_tables
from threetears.agent.acl.migrations.v008_names_hold_live_rows_only import names_hold_live_rows_only
from threetears.core.data.migrations import MigrationRunner

from .collection_support import make_collection

#: the two indexes that make a group's name unique in its scope (v001, live-only since v008)
_GROUP_NAME_INDEXES = ("uq_groups_platform_name", "uq_groups_customer_name")

#: the role name indexes, which a label deployment keeps
_ROLE_NAME_INDEXES = ("uq_roles_platform_name", "uq_roles_customer_name")


class _RecordingStore:
    """a migration store keeping every statement; each index the catalog is asked for is already live-only.

    :ivar executed: each statement executed, in order
    :ivar asked: each index name the catalog was asked for, in order
    """

    def __init__(self) -> None:
        self.executed: list[str] = []
        self.asked: list[str] = []

    async def execute(self, sql: str, *params: Any) -> str:
        self.executed.append(sql)
        return "OK"

    async def query(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        index = str(params[0])
        self.asked.append(index)
        if index.endswith("_liveonly"):
            return []
        return [
            {
                "schema_name": "s",
                "table_name": "groups" if index.startswith("uq_groups") else "roles",
                "definition": f"CREATE UNIQUE INDEX {index} ON s.t USING btree (name) WHERE (x AND (NOT gone))",
                "predicate": "(x AND (NOT gone))",
                "is_unique": True,
                "is_primary": False,
                "is_valid": True,
                "constraint_name": None,
                "foreign_keys": None,
                "note": None,
                "stamped": True,
            }
        ]


def _creates(statement: str, index: str) -> bool:
    return f"INDEX IF NOT EXISTS {index} " in statement


def _registered(group_names_unique: bool) -> Any:
    return register(MigrationRunner(), group_names_unique=group_names_unique)


def test_every_step_keeps_its_ledger_name_either_way() -> None:
    """a database migrated with the option on runs nothing again with it off, and the other way round: the runner
    compares each applied version's recorded description with the code's, and the option changes none."""
    default = register(MigrationRunner())
    assert _registered(False).descriptions == default.descriptions
    assert _registered(True).descriptions == default.descriptions
    assert sorted(_registered(False).versions) == sorted(default.versions)


@pytest.mark.asyncio
async def test_v001_leaves_out_the_group_name_indexes_and_nothing_else() -> None:
    store = _RecordingStore()
    await _registered(False).versions[1](store)
    expected = [s for s in ACL_TABLES_DDL if not any(_creates(s, index) for index in _GROUP_NAME_INDEXES)]
    assert len(expected) == len(ACL_TABLES_DDL) - 2
    assert store.executed == expected
    assert any(_creates(s, index) for s in store.executed for index in _ROLE_NAME_INDEXES)


@pytest.mark.asyncio
async def test_v001_creates_every_statement_by_default() -> None:
    runs: tuple[Callable[[Any], Awaitable[None]], ...] = (create_acl_tables, _registered(True).versions[1])
    for run in runs:
        store = _RecordingStore()
        await run(store)
        assert store.executed == list(ACL_TABLES_DDL)


@pytest.mark.asyncio
async def test_v008_swaps_the_role_name_indexes_alone() -> None:
    store = _RecordingStore()
    await _registered(False).versions[8](store)
    asked = {index for index in store.asked if not index.endswith("_liveonly")}
    assert asked == set(_ROLE_NAME_INDEXES)


@pytest.mark.asyncio
async def test_v008_swaps_the_group_and_role_name_indexes_by_default() -> None:
    runs: tuple[Callable[[Any], Awaitable[None]], ...] = (names_hold_live_rows_only, _registered(True).versions[8])
    for run in runs:
        store = _RecordingStore()
        await run(store)
        asked = {index for index in store.asked if not index.endswith("_liveonly")}
        assert asked == {*_GROUP_NAME_INDEXES, *_ROLE_NAME_INDEXES}


def _indexes(tables: dict[str, sa.Table]) -> dict[str, set[str]]:
    return {name: {str(index.name) for index in table.indexes} for name, table in tables.items()}


def test_the_sqlalchemy_groups_declare_no_name_uniqueness_when_off() -> None:
    labelled = _indexes(register_acl_tables(sa.MetaData(), group_names_unique=False))
    default = _indexes(register_acl_tables(sa.MetaData()))
    assert set(_GROUP_NAME_INDEXES) <= default["groups"]
    assert labelled["groups"] == default["groups"] - set(_GROUP_NAME_INDEXES)
    # every other table, the roles' name indexes among them, as before
    assert {k: v for k, v in labelled.items() if k != "groups"} == {k: v for k, v in default.items() if k != "groups"}
    assert register_acl_tables(sa.MetaData(), group_names_unique=True).keys() == labelled.keys()


def _group_row(customer_id: Any, name: str) -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "row_scope": "platform" if customer_id is None else "customer",
        "group_id": uuid7(),
        "customer_id": customer_id,
        "name": name,
        "description": None,
        "date_created": now,
        "date_updated": now,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("customer_id", [None, uuid7()])
async def test_a_name_two_live_groups_share_is_refused_not_guessed(customer_id: Any) -> None:
    """with names as labels a scope may hold two live "Editors": the lookup by name says so rather than answer
    whichever row the database returned first."""
    pool = AsyncMock()
    pool.fetch.return_value = [_group_row(customer_id, "Editors"), _group_row(customer_id, "Editors")]
    coll = make_collection(GroupCollection, l3_pool=pool)
    with pytest.raises(LookupError, match="Editors"):
        await coll.get_by_name("Editors", customer_id)


@pytest.mark.asyncio
async def test_a_customers_page_breaks_a_tie_on_a_name_by_id() -> None:
    """two groups named alike straddle a page's end: the next page starts after the last one's (name, group_id), so
    the second is on it rather than skipped."""
    customer_id = uuid7()
    first, second = _group_row(customer_id, "Editors"), _group_row(customer_id, "Editors")
    pool = AsyncMock()
    pool.fetch.return_value = [first, second]
    coll = make_collection(GroupCollection, l3_pool=pool)

    page = await coll.page_by_customer(customer_id, limit=1)

    assert [e.id for e in page.entities] == [first["group_id"]]
    sql = pool.fetch.await_args.args[0]
    assert sql.endswith('ORDER BY t."name" ASC, t."group_id" ASC LIMIT 2'), sql
    pool.fetch.return_value = [second]
    await coll.page_by_customer(customer_id, limit=1, cursor=page.next_cursor)
    assert pool.fetch.await_args.args[-2:] == ("Editors", str(first["group_id"]))
