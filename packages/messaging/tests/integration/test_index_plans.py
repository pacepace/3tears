"""each of the directory's indexes serves the read its purpose names, on a table past the size a scan is cheaper at."""

from __future__ import annotations

import json
import uuid

import asyncpg
import pytest

from threetears.core.testing.plans import StatementPlan, explain_statement, plan_uses_index
from threetears.interfaces.keyed import read_by_statement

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
