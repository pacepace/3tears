"""an inbox's lists cost a page, however many messages it has had: each is read by an index of its own."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4, uuid7

import asyncpg
import pytest
import pytest_asyncio

from threetears.conversations.requests import RequestDeliveriesCollection, register_requests
from threetears.core.collections import init_connection
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.core.data.migrations import ConnectionSession, MigrationRunner, MigrationScope
from threetears.core.testing.captured import CapturedL3
from threetears.core.testing.plans import explain_statement, plan_uses_index
from threetears.messaging import Speaker
from threetears.messaging.model import Inbox
from threetears.messaging.permissions import MessageAction
from threetears.messaging.rights import inbox_address
from threetears.messaging.service.reading import Reading, Which

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

_CUSTOMER = uuid7()
_INBOX = Inbox(
    customer_id=_CUSTOMER,
    inbox_id=uuid7(),
    space_id=uuid7(),
    name="ann/reviewer",
    workers_group_id=uuid7(),
    topic=False,
    people_added=frozenset(),
)


class _Everything:
    """the rights and the messages of a test about reading alone: everything is allowed, and no message has words."""

    async def inbox(self, _customer_id: UUID, _inbox_id: UUID) -> Inbox:
        return _INBOX

    async def holds(self, *_: object) -> bool:
        return True

    async def get(self, _customer_id: UUID, _request_id: UUID) -> None:
        return None


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def pool(db_container: str) -> AsyncIterator[asyncpg.Pool]:
    """the request tables, and two addresses of one inbox with thousands of messages each."""
    schema = f"msgreads_{uuid4().hex[:12]}"
    async with asyncpg.create_pool(
        db_container, min_size=1, max_size=2, init=init_connection, server_settings={"search_path": f'"{schema}"'}
    ) as made:
        await made.execute(f'CREATE SCHEMA "{schema}"')
        try:
            runner = MigrationRunner()
            register_requests(runner, scope=MigrationScope.PLATFORM)
            async with made.acquire() as conn:
                await runner.apply_for_platform_schema(ConnectionSession(conn))
            now = datetime.now(UTC)
            rows = [
                (
                    _CUSTOMER,
                    uuid7(),
                    f"{inbox_address(_INBOX, action)}",
                    status,
                    "agent:x" if status == "sent" else None,
                    now + timedelta(seconds=n),
                )
                for action in (MessageAction.WORK, MessageAction.APPROVE)
                for n in range(6000)
                for status in [("pending", "sent")[n % 2] if n % 500 < 2 else "read"]
            ]
            await made.executemany(
                "INSERT INTO conversation_request_deliveries (customer_id, request_id, recipient, status, taken_by,"
                " date_created, date_updated, date_sent) VALUES ($1, $2, $3, $4, $5, $6, $6, $6)",
                rows,
            )
            await made.execute("ANALYZE conversation_request_deliveries")
            yield made
        finally:
            await made.execute(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.mark.parametrize(
    ("which", "index"),
    [
        (Which.WAITING, "idx_conv_request_deliveries_waiting"),
        (Which.TAKEN, "idx_conv_request_deliveries_taken"),
        (Which.READ, "idx_conv_request_deliveries_unread"),
        (Which.APPROVALS, "idx_conv_request_deliveries_waiting"),
    ],
)
async def test_a_list_is_read_by_its_index(pool: asyncpg.Pool, which: Which, index: str) -> None:
    """Flips if ``Reading._page`` reads a list another way: among an inbox's thousands, a page is a few index entries."""
    captured: Any = CapturedL3(real=pool)
    registry = CollectionRegistry()
    registry.configure(l3_pool=captured)
    config = DefaultCoreConfig(collection_flush="ALWAYS", collection_flush_tables="")
    anything: Any = _Everything()
    reading = Reading(anything, anything, anything, RequestDeliveriesCollection(registry, config, captured), anything)
    page = await reading.messages(Speaker(_CUSTOMER, uuid7()), _INBOX.inbox_id, which, None)
    assert page["messages"] == [] and (page["next"] is not None) is (which is Which.READ)
    ((query, args),) = captured.asked
    async with pool.acquire() as conn:
        plan = await explain_statement(conn, query, *args)
    assert plan_uses_index(plan, index), json.dumps(plan.plan)[:2500]
