"""the service's tables: made and brought up to date by a step of its own, before a pod of the new version starts.

Pods of the version before go on working while it runs and after it: a migration only adds, and what it adds may be left
empty. Two that run at once take turns.
"""

from __future__ import annotations

import asyncio
import random
from typing import Final

import asyncpg

from threetears.agent.acl.migrations import register as register_access
from threetears.agent.audit.migrations import register as register_audit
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
from threetears.nats import NatsClient
from threetears.nats.kv import KvTimings
from threetears.observe import get_logger
from threetears.scheduled_jobs import register as register_scheduled_jobs

from threetears.messaging.migrations import register_messaging
from threetears.messaging.service.settings import ServiceSettings

__all__ = ["migrate", "open_nats", "open_pool"]

log = get_logger(__name__)

#: the pool's name, in the logs
_POOL: Final[str] = "messaging"

#: how often the schema is tried to be made while the database refuses it for what another pod does
_SCHEMA_TRIES: Final[int] = 10

#: how long one look or write in a bucket may take. What is in NATS is in the database too, or is asked for again, so
#: nothing waits long for servers that are choosing a leader or have no quorum: a call makes several such writes
_BUCKET_ANSWERS: Final[KvTimings] = KvTimings(op_timeout_seconds=1.0)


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


async def open_nats(settings: ServiceSettings, name: str) -> NatsClient:
    """a connection to NATS, in the deployment's own namespace.

    :param settings: the settings
    :ptype settings: ServiceSettings
    :param name: who connects, as NATS shows it
    :ptype name: str
    :return: the connection, which its caller shuts down
    :rtype: NatsClient
    """
    nats = settings.nats
    token = nats.token
    return await NatsClient.connect(
        nats_url=nats.urls[0],
        cluster_urls=list(nats.urls[1:]),
        nats_subject_namespace=nats.namespace,
        client_name=name,
        user_credentials=nats.credentials,
        user=nats.user,
        password=None if nats.password is None else nats.password.get_secret_value(),
        auth_token=None if token is None else token.get_secret_value,
        kv_timings=_BUCKET_ANSWERS,
    )


async def _make_schema(conn: asyncpg.Connection, schema: str) -> None:
    """make the schema where it is not there. One that is there is left alone: YugabyteDB may refuse even a statement
    that would change nothing, while another pod changes tables.

    :param conn: the connection
    :ptype conn: asyncpg.Connection
    :param schema: its name
    :ptype schema: str
    :return: nothing
    :rtype: None
    :raises asyncpg.SerializationError: when the database went on refusing it
    """
    for tried in range(1, _SCHEMA_TRIES + 1):
        if await conn.fetchval("SELECT 1 FROM pg_namespace WHERE nspname = $1", schema):
            return
        try:
            await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
            return
        except asyncpg.UniqueViolationError, asyncpg.DuplicateSchemaError:
            # two pods of a first install run this at once, and the other made it
            log.info("the messaging service's schema was made by another pod just now")
            return
        except asyncpg.SerializationError:
            # nothing was done: another pod's change was in the way
            if tried == _SCHEMA_TRIES:
                raise
            await asyncio.sleep(random.uniform(0, 0.2 * tried))  # noqa: S311 - a wait, not a secret


async def migrate(settings: ServiceSettings) -> int:
    """make the service's schema and its tables, or bring them up to date. Again, it changes nothing.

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
    register_audit(runner)
    register_scheduled_jobs(runner)
    register_messaging(runner)
    pool = await open_pool(settings)
    try:
        async with pool.acquire() as conn:
            await _make_schema(conn, settings.schema)
            ran = await runner.apply_for_platform_schema(ConnectionSession(conn))
    finally:
        await pool.close()
    log.info("the messaging service's tables are up to date", extra={"extra_data": {"ran": ran}})
    return ran
