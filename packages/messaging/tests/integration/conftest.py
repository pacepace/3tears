"""the directory's tests' database: one schema a module, as the migrations build it, and a customer of its own each test.

A test never meets another's rows, as everything it makes is in its own customer, so the schema (slow to build on
YugabyteDB) is built once.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest_asyncio

from threetears.agent.acl.migrations import register as register_acl
from threetears.agent.audit.migrations import register as register_audit
from threetears.agent.tools.platform_migrations import register as register_tools_platform
from threetears.core.collections import init_connection
from threetears.core.data.migrations import MigrationRunner
from threetears.messaging import register_messaging
from threetears.scheduled_jobs import register as register_scheduled_jobs

from .world import FailingConnection, World, open_world

__all__ = ["directory_schema", "pool", "world"]


class _Store:
    """the migration runner's store over one connection."""

    def __init__(self, conn: asyncpg.Connection) -> None:
        self._conn = conn

    async def execute(self, sql: str, *args: Any) -> str:
        return str(await self._conn.execute(sql, *args))

    async def query(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return [dict(row) for row in await self._conn.fetch(sql, *args)]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def directory_schema(db_container: str) -> AsyncIterator[str]:
    """a schema holding the access tables and the directory's, dropped after the module."""
    schema = f"messaging_{uuid.uuid4().hex[:12]}"
    conn = await asyncpg.connect(db_container)
    try:
        await conn.execute(f'CREATE SCHEMA "{schema}"')
        await conn.execute(f'SET search_path TO "{schema}"')
        runner = MigrationRunner()
        register_acl(runner)
        register_tools_platform(runner, depends_on=("agent_acl",))
        register_messaging(runner)
        register_scheduled_jobs(runner)
        register_audit(runner)
        await runner.apply_for_platform_schema(_Store(conn))
        yield schema
    finally:
        await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await conn.close()


@pytest_asyncio.fixture(loop_scope="module")
async def pool(db_container: str, directory_schema: str) -> AsyncIterator[asyncpg.Pool]:
    """a pool on the module's schema whose connections can be told to fail at a write."""
    made = await asyncpg.create_pool(
        db_container,
        min_size=1,
        max_size=6,
        init=init_connection,
        connection_class=FailingConnection,
        server_settings={"search_path": f'"{directory_schema}"'},
    )
    FailingConnection.fail_at = None
    try:
        yield made
    finally:
        FailingConnection.fail_at = None
        await made.close()


@pytest_asyncio.fixture(loop_scope="module")
async def world(pool: asyncpg.Pool) -> World:
    """a customer set up, with an administrator and two people, Ann and Bob."""
    return await open_world(pool)
