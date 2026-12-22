"""integration: where group names are labels, a keyset read of ``groups`` must break its ties by ``group_id``.

A deployment migrated with ``register(runner, group_names_unique=False)`` has no unique index on a group's name, so
``(customer_id, name)`` is no key: a keyset read ordered by the name alone would skip the second of two groups named
alike at a page's end. ``register`` declares the keys from the same setting it builds the indexes from, so that read
is refused, and one whose order ends in ``group_id`` reads both.

This module declares the label setting alone: a module that also migrates with names unique declares the name keys
too, and the test plugin replays a module's declarations before each of its tests.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest

from threetears.agent.acl.migrations import register as register_acl
from threetears.agent.tools.platform_migrations import register as register_tools_platform
from threetears.core.collections import init_connection
from threetears.core.data.migrations import MigrationRunner
from threetears.core.keyed import keyset_page
from threetears.interfaces.keyed import Sort

pytestmark = pytest.mark.integration


class _Store:
    """The DataStore surface the runner drives, over one connection."""

    def __init__(self, conn: asyncpg.Connection) -> None:
        self._conn = conn

    async def execute(self, sql: str, *params: Any) -> str:
        status: str = await self._conn.execute(sql, *params)
        return status

    async def query(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in await self._conn.fetch(sql, *params)]


@pytest.fixture
async def label_pool(db_container: str) -> AsyncIterator[asyncpg.Pool]:
    """A pool on a fresh schema migrated for a deployment whose group names are labels."""
    schema = f"acl_{uuid.uuid4().hex[:12]}"
    runner = MigrationRunner()
    register_acl(runner, group_names_unique=False)
    register_tools_platform(runner, depends_on=("agent_acl",))
    conn = await asyncpg.connect(db_container)
    try:
        await conn.execute(f'CREATE SCHEMA "{schema}"')
        await conn.execute(f'SET search_path TO "{schema}"')
        assert await runner.apply_for_platform_schema(_Store(conn)) == 16
    finally:
        await conn.close()
    pool: asyncpg.Pool = await asyncpg.create_pool(
        db_container,
        min_size=1,
        max_size=4,
        init=init_connection,
        server_settings={"search_path": f'"{schema}"'},
    )
    try:
        yield pool
    finally:
        await pool.close()
        conn = await asyncpg.connect(db_container)
        try:
            await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        finally:
            await conn.close()


async def _group(pool: asyncpg.Pool, name: str, customer: uuid.UUID) -> uuid.UUID:
    group_id = uuid.uuid4()
    await pool.execute(
        "INSERT INTO groups (row_scope, group_id, customer_id, name, epoch) VALUES ('customer', $1, $2, $3, 1)",
        group_id,
        customer,
        name,
    )
    return group_id


async def test_a_keyset_read_by_name_must_break_its_ties_by_id(label_pool: asyncpg.Pool) -> None:
    """a keyset read by the name alone is refused past its first page; one ending in group_id reads both same-named groups, a row a page."""
    customer = uuid.uuid4()
    both = {await _group(label_pool, "editors", customer), await _group(label_pool, "editors", customer)}
    pins = {"row_scope": "customer", "customer_id": customer}
    by_name = [Sort("name")]
    first = await keyset_page(label_pool, "groups", columns=("group_id", "name"), by=pins, order=by_name, limit=1)
    assert first.next_cursor is not None
    # the page past the cursor is the one that would skip the second "editors"
    with pytest.raises(ValueError, match="holds none of its keys"):
        await keyset_page(
            label_pool,
            "groups",
            columns=("group_id", "name"),
            by=pins,
            order=by_name,
            limit=1,
            cursor=first.next_cursor,
        )
    seen: list[uuid.UUID] = []
    cursor: str | None = None
    for _ in range(3):
        page = await keyset_page(
            label_pool,
            "groups",
            columns=("group_id", "name"),
            by=pins,
            order=[Sort("name"), Sort("group_id", cast="uuid")],
            limit=1,
            cursor=cursor,
        )
        seen.extend(row["group_id"] for row in page.rows)
        cursor = page.next_cursor
        if cursor is None:
            break
    assert len(seen) == 2
    assert set(seen) == both
