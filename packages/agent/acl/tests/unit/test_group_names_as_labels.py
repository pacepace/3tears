"""a deployment whose group names are labels: ``register(runner, group_names_unique=False)``.

Such a deployment identifies a group by ``group_id`` alone; its ``name`` is what a person reads, and two groups of one
scope may share it. v001 then leaves out the two group-name unique indexes and v008 leaves them out of its live-only
swap, building and then making live-only two indexes by name that are not unique in their place; every other statement
runs as before, every step keeps the name the ledger records, and the SQLAlchemy tables
(:func:`~threetears.agent.acl.l3_tables.register_acl_tables`) declare no uniqueness the database lacks. The reads that
leaned on the uniqueness hold without it: a customer's pages break a tie on a name by ``group_id``, and a lookup by a
name two live groups share refuses to pick one. The keys a keyset read of ``groups`` may hold follow the schema: each
run ends by declaring them from the catalog, whatever setting the migrations were registered with.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid7

import pytest
import sqlalchemy as sa

from threetears.agent.acl import GroupCollection
from threetears.agent.acl.collections import declare_group_keys_from_the_catalog, declare_group_names
from threetears.agent.acl.l3_tables import register_acl_tables
from threetears.agent.acl.migrations import register
from threetears.agent.acl.migrations.v001_create_acl_tables import ACL_TABLES_DDL, create_acl_tables
from threetears.agent.acl.migrations.v008_names_hold_live_rows_only import (
    LIVE_LABEL_INDEXES,
    names_hold_live_rows_only,
)
from threetears.core.data.migrations import MigrationRunner
from threetears.core.data.store import DataStore
from threetears.interfaces.keyed.keys import TableKey, declarations, restore_declarations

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


def _apart(build: Callable[[], Any]) -> Any:
    """``build``'s result as a process of its own would make it: the declaration it makes is put back afterwards, so
    one test can compare the two settings, which one process refuses to hold together."""
    before = declarations()
    try:
        built = build()
    finally:
        restore_declarations(before)
    return built


def _registered(group_names_unique: bool) -> Any:
    return _apart(lambda: register(MigrationRunner(), group_names_unique=group_names_unique))


def _tables(group_names_unique: bool | None = None) -> Any:
    if group_names_unique is None:
        return _apart(lambda: register_acl_tables(sa.MetaData()))
    return _apart(lambda: register_acl_tables(sa.MetaData(), group_names_unique=group_names_unique))


def test_every_step_keeps_its_ledger_name_either_way() -> None:
    """a database migrated with the option on runs nothing again with it off, and the other way round: the runner
    compares each applied version's recorded description with the code's, and the option changes none."""
    default = _apart(lambda: register(MigrationRunner()))
    assert _registered(False).descriptions == default.descriptions
    assert _registered(True).descriptions == default.descriptions
    assert sorted(_registered(False).versions) == sorted(default.versions)


@pytest.mark.asyncio
async def test_v001_leaves_out_the_group_name_indexes_and_nothing_else() -> None:
    store = _RecordingStore()
    await _registered(False).versions[1](store)
    expected = [s for s in ACL_TABLES_DDL if not any(_creates(s, index) for index in _GROUP_NAME_INDEXES)]
    assert len(expected) == len(ACL_TABLES_DDL) - 2
    assert store.executed[: len(expected)] == expected
    assert any(_creates(s, index) for s in store.executed for index in _ROLE_NAME_INDEXES)
    # then two indexes by name that are not unique, after the groups table they index: each reads its scope's rows
    # by name and refuses nothing; a customer's pages order two groups of one name by group_id
    created = [statement.rsplit("\n", 1)[-1] for statement in store.executed[len(expected) :]]
    assert [c.split()[5] for c in created] == ["groups_platform_name_id", "groups_customer_name_id"]
    assert all(c.startswith("CREATE INDEX IF NOT EXISTS groups_") for c in created), created
    assert "(name) WHERE customer_id IS NULL" in created[0], created[0]
    assert "(customer_id, name, group_id) WHERE customer_id IS NOT NULL" in created[1], created[1]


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
    # and v001's two indexes by name are replaced by live-only ones, each built before the one it replaces is dropped
    created = [s.rsplit("\n", 1)[-1] for s in store.executed if "CREATE INDEX" in s]
    assert [c.split()[5] for c in created] == list(LIVE_LABEL_INDEXES)
    assert all(c.endswith(" AND NOT gone") for c in created), created
    assert store.executed[2:] == [
        "DROP INDEX IF EXISTS groups_platform_name_id",
        "DROP INDEX IF EXISTS groups_customer_name_id",
    ]


@pytest.mark.asyncio
async def test_v008_swaps_the_group_and_role_name_indexes_by_default() -> None:
    runs: tuple[Callable[[Any], Awaitable[None]], ...] = (names_hold_live_rows_only, _registered(True).versions[8])
    for run in runs:
        store = _RecordingStore()
        await run(store)
        asked = {index for index in store.asked if not index.endswith("_liveonly")}
        assert asked == {*_GROUP_NAME_INDEXES, *_ROLE_NAME_INDEXES}
        assert not any(index in statement for statement in store.executed for index in LIVE_LABEL_INDEXES)


def _indexes(tables: dict[str, sa.Table]) -> dict[str, set[str]]:
    return {name: {str(index.name) for index in table.indexes} for name, table in tables.items()}


def test_the_sqlalchemy_groups_declare_no_name_uniqueness_when_off() -> None:
    labelled = _indexes(_tables(False))
    default = _indexes(_tables())
    assert set(_GROUP_NAME_INDEXES) <= default["groups"]
    assert not set(LIVE_LABEL_INDEXES) & default["groups"]
    assert labelled["groups"] == (default["groups"] - set(_GROUP_NAME_INDEXES)) | set(LIVE_LABEL_INDEXES)
    # every other table, the roles' name indexes among them, as before
    assert {k: v for k, v in labelled.items() if k != "groups"} == {k: v for k, v in default.items() if k != "groups"}
    assert _tables(True).keys() == labelled.keys()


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
@pytest.mark.parametrize("customer_id", [None, UUID("0199a3f2-7c1d-7b2e-9f4a-3c5d6e7f8a01")])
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


#: the key a keyset read by a platform group's name alone holds, registered only where names are unique
_NAME_KEY = TableKey(("name",), null=("customer_id",))


def _groups_keys() -> set[TableKey]:
    return {key for relation, key in declarations().keys if relation == (None, "groups")}


def test_a_process_declares_groups_one_way_and_refuses_the_other() -> None:
    """a default call after a label declaration says the process expects the other: the second declaration refuses,
    naming both settings."""
    declare_group_names(False)
    with pytest.raises(ValueError, match="group_names_unique=False.*group_names_unique=True"):
        declare_group_names(True)
    assert _NAME_KEY not in _groups_keys()


def test_a_label_declaration_after_a_unique_one_refuses() -> None:
    declare_group_names(True)
    with pytest.raises(ValueError, match="group_names_unique=True.*group_names_unique=False"):
        declare_group_names(False)


def test_the_same_declaration_twice_is_one_declaration() -> None:
    declare_group_names(False)
    declare_group_names(False)
    assert _NAME_KEY not in _groups_keys()


@pytest.mark.parametrize("group_names_unique", [True, False], ids=["unique", "labels"])
def test_a_declared_setting_registers_no_key(group_names_unique: bool) -> None:
    """Flips if a setting given by hand (or by register_acl_tables) registers the name keys: only the catalog does,
    so a setting given wrongly can never let through a read the table's indexes do not hold."""
    declare_group_names(group_names_unique)
    assert _NAME_KEY not in _groups_keys()


@pytest.mark.parametrize("built", [True, False], ids=["built-unique", "built-as-labels"])
def test_a_metadata_holding_groups_one_way_refuses_the_other_and_declares_nothing(built: bool) -> None:
    """register_acl_tables' early return for a groups already on the metadata still checks the setting: a metadata
    built one way, asked for the other in a process that has not declared either, refuses rather than hand back
    indexes the database lacks, and the refusal leaves the process undeclared, so a retry with the right setting
    passes."""
    before = declarations()
    metadata = sa.MetaData()
    register_acl_tables(metadata, group_names_unique=built)
    restore_declarations(before)
    with pytest.raises(ValueError, match=f"this metadata already declares groups with group_names_unique={built}"):
        register_acl_tables(metadata, group_names_unique=not built)
    assert declarations() == before
    register_acl_tables(metadata, group_names_unique=built)
    assert [setting for relation, _, setting in declarations().settings if relation == (None, "groups")] == [built]


def test_registering_the_migrations_declares_nothing() -> None:
    """the keys follow the schema a run reads, never the setting the migrations were registered with."""
    before = declarations()
    for group_names_unique in (True, False):
        register(MigrationRunner(), group_names_unique=group_names_unique)
        assert declarations() == before


class _CatalogStore:
    """a run's store whose catalog holds the given group name indexes, each unique or not.

    :ivar asked: the parameters each query was asked with
    """

    def __init__(self, indexes: dict[str, bool]) -> None:
        self._indexes = indexes
        self.asked: list[tuple[Any, ...]] = []

    async def execute(self, sql: str, *params: Any) -> str:
        return "OK"

    async def query(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        self.asked.append(params)
        return [
            {
                "indexname": name,
                "indexdef": f"CREATE {'UNIQUE ' if unique else ''}INDEX {name} ON s.groups USING btree (name)",
            }
            for name, unique in self._indexes.items()
        ]


async def _run_end(registered: bool, indexes: dict[str, bool]) -> None:
    """the body a run of migrations registered with ``registered`` ends with, on a catalog holding ``indexes``."""
    (body,) = register(MigrationRunner(), group_names_unique=registered).after_each_run_bodies
    # the store surface the body reads: its query alone
    await body(cast(DataStore, _CatalogStore(indexes)))


class _CatalogPool:
    """a serving process's pool whose catalog holds the given group name indexes (``fetch``, as asyncpg's)."""

    def __init__(self, indexes: dict[str, bool]) -> None:
        self._store = _CatalogStore(indexes)

    async def fetch(self, query: str, /, *params: Any) -> list[dict[str, Any]]:
        return await self._store.query(query, *params)


_CATALOGS: list[dict[str, bool]] = [{}, dict.fromkeys(_GROUP_NAME_INDEXES, True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("indexes", _CATALOGS, ids=["built-as-labels", "built-unique"])
async def test_a_serving_process_holds_the_keys_its_schema_holds(indexes: dict[str, bool]) -> None:
    """a process that never migrates builds its metadata with the schema's setting and reads the catalog at
    start-up: it declares the keys a migration run's end would, no more."""
    built = bool(indexes)
    register_acl_tables(sa.MetaData(), group_names_unique=built)
    assert _NAME_KEY not in _groups_keys()
    assert await declare_group_keys_from_the_catalog(_CatalogPool(indexes)) is built
    assert (_NAME_KEY in _groups_keys()) is built


@pytest.mark.asyncio
@pytest.mark.parametrize("indexes", _CATALOGS, ids=["built-as-labels", "built-unique"])
async def test_a_serving_process_built_the_other_way_is_refused_with_no_name_key(indexes: dict[str, bool]) -> None:
    """Flips if a process whose metadata says the other setting from its schema is let serve: its start-up catalog
    read refuses, naming both, and until then and after it holds no name key."""
    built = bool(indexes)
    register_acl_tables(sa.MetaData(), group_names_unique=not built)
    with pytest.raises(ValueError, match=f"catalog says groups has group_names_unique={built}"):
        await declare_group_keys_from_the_catalog(_CatalogPool(indexes))
    assert _NAME_KEY not in _groups_keys()


@pytest.mark.asyncio
@pytest.mark.parametrize("indexes", _CATALOGS, ids=["built-as-labels", "built-unique"])
async def test_the_run_end_and_the_start_up_read_declare_alike(indexes: dict[str, bool]) -> None:
    """one code path: a migration run's end and a serving process's start-up read leave the same declarations,
    whatever the migrations were registered with."""
    before = declarations()
    await declare_group_keys_from_the_catalog(_CatalogPool(indexes))
    served = declarations()
    for registered in (True, False):
        restore_declarations(before)
        await _run_end(registered, indexes)
        assert declarations() == served


@pytest.mark.asyncio
@pytest.mark.parametrize("registered", [True, False], ids=["registered-unique", "registered-as-labels"])
async def test_a_run_declares_the_keys_the_schema_holds_whatever_the_setting(registered: bool) -> None:
    """Flips if the keys follow the registered setting: a schema built with labels gets no name key from a default
    registration, and one built unique gets them from a label one."""
    before = declarations()
    await _run_end(registered, {})
    assert _NAME_KEY not in _groups_keys()
    restore_declarations(before)
    await _run_end(registered, dict.fromkeys(_GROUP_NAME_INDEXES, True))
    assert _NAME_KEY in _groups_keys()


@pytest.mark.asyncio
async def test_a_run_says_so_when_the_schema_was_built_the_other_way(caplog: pytest.LogCaptureFixture) -> None:
    await _run_end(True, {})
    assert [r.levelname for r in caplog.records if "group_names_unique" in r.getMessage()] == ["WARNING"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "indexes",
    [
        {"uq_groups_platform_name": True},
        {"uq_groups_customer_name": True},
        {"uq_groups_platform_name": True, "uq_groups_customer_name": False},
        {"uq_groups_platform_name": False, "uq_groups_customer_name": False},
    ],
    ids=["platform-alone", "customer-alone", "one-not-unique", "neither-unique"],
)
async def test_a_schema_built_with_neither_setting_refuses_the_run(indexes: dict[str, bool]) -> None:
    """Flips if a schema holding one unique group name index and not the other, or one by that name that is not
    unique, is read as either setting: its keys are neither's, and nothing is declared."""
    before = declarations()
    with pytest.raises(RuntimeError, match="unique group name indexes"):
        await _run_end(True, indexes)
    assert declarations() == before


@pytest.mark.asyncio
async def test_a_run_on_a_schema_built_the_other_way_from_the_metadata_refuses() -> None:
    """metadata declared with names unique meets a schema built with labels: the run's declaration refuses."""
    register_acl_tables(sa.MetaData())
    with pytest.raises(ValueError, match="group_names_unique=True.*group_names_unique=False"):
        await _run_end(True, {})
