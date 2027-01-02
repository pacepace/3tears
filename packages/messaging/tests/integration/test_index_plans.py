"""each of the directory's indexes serves the read its purpose names, on a table past the size a scan is cheaper at."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest

from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.core.testing.captured import CapturedL3
from threetears.core.testing.plans import StatementPlan, explain_statement, plan_uses_index
from threetears.interfaces.keyed import read_by_statement

from threetears.messaging.collections import MessageConversationsCollection
from threetears.messaging.conversations import Conversations
from threetears.messaging.directory import DirectoryTables
from threetears.messaging.model import Limits, Person
from threetears.messaging.service.overview import Overview, Show

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


async def _plan_of_one_owner_s(pool: asyncpg.Pool, table: str) -> StatementPlan:
    """the plan of the read of one owner's rows of ``table``.

    :param pool: the pool
    :ptype pool: asyncpg.Pool
    :param table: the table, its rows seeded
    :ptype table: str
    :return: the plan
    :rtype: StatementPlan
    """
    async with pool.acquire() as conn:
        await conn.execute(f"ANALYZE {table}")
        row = await conn.fetchrow(f"SELECT customer_id, owner_user_id FROM {table} LIMIT 1")  # noqa: S608
        sql, params = read_by_statement(table, by=dict(row))
        return await explain_statement(conn, sql, *params)


async def test_a_person_s_space_is_read_by_its_owner(pool: asyncpg.Pool) -> None:
    """Flips if a person's space is looked for through every space of their customer."""
    await pool.execute(
        "INSERT INTO message_spaces (customer_id, space_id, kind, name, owner_user_id, managers_group_id, date_created,"
        " date_updated) SELECT $1, gen_random_uuid(), 'person', 'n' || g, gen_random_uuid(), gen_random_uuid(), now(),"
        " now() FROM generate_series(1, 5000) g",
        uuid.uuid4(),
    )
    plan = await _plan_of_one_owner_s(pool, "message_spaces")
    assert plan_uses_index(plan, "idx_message_spaces_owner"), json.dumps(plan.plan)[:2500]


async def test_a_person_s_agents_are_read_by_their_owner(pool: asyncpg.Pool) -> None:
    """Flips if a person's agents are looked for through every agent of their customer."""
    await pool.execute(
        "INSERT INTO message_agents (customer_id, agent_id, kind, name, owner_user_id, space_id, inbox_id, wakes_day,"
        " wakes, date_created, date_updated) SELECT $1, gen_random_uuid(), 'personal', 'n' || g, md5((g % 1000)::text)::uuid,"
        " gen_random_uuid(), gen_random_uuid(), '', 0, now(), now() FROM generate_series(1, 5000) g",
        uuid.uuid4(),
    )
    plan = await _plan_of_one_owner_s(pool, "message_agents")
    assert plan_uses_index(plan, "idx_message_agents_owner"), json.dumps(plan.plan)[:2500]


_CUSTOMER = uuid.UUID("00000000-0000-4000-8000-00000000c001")


class _Conversations:
    """the one table of a directory these reads are of."""

    def __init__(self, conversations: MessageConversationsCollection) -> None:
        self.conversations = conversations


class _Everybody:
    """a directory in which whoever asks is an administrator, and an overview's other parts, which an empty page needs not."""

    def __init__(self, tables: _Conversations) -> None:
        self.conversations = self
        self._rows = tables

    async def administers(self, _who: Person) -> bool:
        return True

    async def row(self, customer_id: uuid.UUID, conversation_id: uuid.UUID) -> dict[str, Any]:
        now = datetime.now(UTC)
        return {
            "customer_id": customer_id,
            "conversation_id": conversation_id,
            "counts_in": conversation_id,
            "parties": {},
            "messages": 0,
            "allowed": 1,
            "words": {},
            "paused_by": None,
            "closed_by": None,
            "date_closed": None,
            "date_created": now,
            "date_last": now,
        }

    async def of(self, *_who: Any) -> str:
        return "somebody"


async def _talks(pool: asyncpg.Pool) -> None:
    """a customer's many conversations: one in a hundred is paused, held or counted in another's run."""
    if await pool.fetchval("SELECT count(*) FROM message_conversations WHERE customer_id = $1", _CUSTOMER):
        return
    await pool.execute(
        "INSERT INTO message_conversations (customer_id, conversation_id, parties, counts_in, messages, allowed, words,"
        " date_last, date_words, paused_by, date_created, date_updated) SELECT $1, one.id, '{}', CASE WHEN one.g % 100 = 2"
        " THEN $2 ELSE one.id END, CASE WHEN one.g % 100 = 1 THEN 9 ELSE 1 END, 5, '{}', now() - one.g * interval '1 minute',"
        " CASE WHEN one.g % 100 = 3 THEN now() - one.g * interval '1 day' END,"
        " CASE WHEN one.g % 100 = 0 THEN gen_random_uuid() END, now(), now()"
        " FROM (SELECT g, md5(g::text)::uuid AS id FROM generate_series(1, 6000) g) one",
        _CUSTOMER,
        uuid.UUID(int=7),
    )
    await pool.execute("ANALYZE message_conversations")


def _captured(pool: asyncpg.Pool) -> tuple[CapturedL3, Any]:
    """the conversations over a pool that keeps what is asked of it."""
    captured = CapturedL3(real=pool)
    registry = CollectionRegistry()
    registry.configure(l3_pool=captured)
    config = DefaultCoreConfig(collection_flush="ALWAYS", collection_flush_tables="")
    return captured, _Conversations(MessageConversationsCollection(registry, config, captured))


def _overview(tables: Any) -> Overview:
    """an administrator's overview of those conversations."""
    anything: Any = _Everybody(tables)
    limits: Any = type("Rights", (), {"limits": Limits()})()
    return Overview(tables, limits, anything, anything, anything, anything)


@pytest.mark.parametrize("show", list(Show))
async def test_conversations_are_listed_by_an_index(pool: asyncpg.Pool, show: Show) -> None:
    """Flips if a page of ``Overview``'s lists reads or sorts a customer's conversations to show one page of them."""
    index = {
        Show.ALL: "idx_message_conversations_last",
        Show.OPEN: "idx_message_conversations_last",
        Show.HELD: "idx_message_conversations_held",
        Show.PAUSED: "idx_message_conversations_paused",
    }[show]
    await _talks(pool)
    captured, tables = _captured(pool)
    page = await _overview(tables).conversations(Person(_CUSTOMER, uuid.uuid4()), show, None)
    assert len(page["conversations"]) == 50 and page["next"] is not None
    query, args = captured.asked[0]
    async with pool.acquire() as conn:
        plan = await explain_statement(conn, query, *args)
    assert plan_uses_index(plan, index), json.dumps(plan.plan)[:2500]
    assert plan.rows_scanned <= 2 * (50 + 1), json.dumps(plan.plan)[:2500]


async def test_what_waits_for_another_s_run_is_read_by_an_index(pool: asyncpg.Pool) -> None:
    """Flips if ``Overview._held_with`` looks through a customer's conversations for those of one run."""
    await _talks(pool)
    async with pool.acquire() as conn:
        by = {"customer_id": _CUSTOMER, "counts_in": uuid.UUID(int=7)}
        sql, params = read_by_statement("message_conversations", by=by)
        plan = await explain_statement(conn, sql, *params)
    assert plan_uses_index(plan, "idx_message_conversations_run"), json.dumps(plan.plan)[:2500]


async def test_old_digests_are_read_by_an_index(pool: asyncpg.Pool) -> None:
    """Flips if ``Conversations.forget_words`` looks for the old ones among every conversation there is."""
    await _talks(pool)
    captured, tables = _captured(pool)
    directory: DirectoryTables = tables
    # so long ago that there is none, and the sweep only reads
    assert await Conversations(directory, Limits(), lambda: datetime.now(UTC)).forget_words(timedelta(days=90000)) == 0
    ((query, args),) = captured.asked
    async with pool.acquire() as conn:
        plan = await explain_statement(conn, query, *args)
    assert plan_uses_index(plan, "idx_message_conversations_words"), json.dumps(plan.plan)[:2500]
