"""the service's tables: made and brought up to date by a step of its own, before a pod of the new version starts."""

from __future__ import annotations

from typing import Final

import asyncpg

from threetears.agent.acl.migrations import register as register_access
from threetears.agent.tools.platform_migrations import register as register_namespaces
from threetears.conversations.requests import register_requests
from threetears.core.collections import init_connection
from threetears.core.coordination.migrations import register as register_coordination
from threetears.core.data.migrations import ConnectionSession, MigrationRunner, MigrationScope
from threetears.core.utils.pg_pool_kwargs import (
    create_pool_with_startup_timeout,
    get_pg_pool_kwargs,
    log_pool_created,
)
from threetears.observe import get_logger

from threetears.messaging.migrations import register_messaging
from threetears.messaging.service.settings import ServiceSettings

__all__ = ["migrate", "open_pool"]

log = get_logger(__name__)

#: the pool's name, in the logs
_POOL: Final[str] = "messaging"


async def open_pool(settings: ServiceSettings) -> asyncpg.Pool:
    """connections to the database, with the service's schema as where its tables are.

    :param settings: the settings
    :ptype settings: ServiceSettings
    :return: the pool
    :rtype: asyncpg.Pool
    """
    dsn, kwargs = settings.database.get_secret_value(), get_pg_pool_kwargs()
    pool = await create_pool_with_startup_timeout(
        dsn,
        pool_name=_POOL,
        min_size=1,
        max_size=settings.pool_size,
        init=init_connection,
        server_settings={"search_path": f'"{settings.schema}"'},
        **kwargs,
    )
    log_pool_created(_POOL, dsn, kwargs)
    return pool


async def migrate(settings: ServiceSettings) -> int:
    """make the service's schema and tables, or bring them up to date. Running it again changes nothing.

    :param settings: the settings
    :ptype settings: ServiceSettings
    :return: how many migrations ran
    :rtype: int
    """
    runner = MigrationRunner()
    register_access(runner)
    # the access tables' namespaces carry the columns this package adds
    register_namespaces(runner, depends_on=("agent_acl",))
    register_coordination(runner)
    register_requests(runner, scope=MigrationScope.PLATFORM)
    register_messaging(runner)
    pool = await open_pool(settings)
    try:
        async with pool.acquire() as conn:
            await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{settings.schema}"')
            ran = await runner.apply_for_platform_schema(ConnectionSession(conn))
    finally:
        await pool.close()
    log.info("the messaging service's tables are up to date", extra={"extra_data": {"ran": ran}})
    return ran
