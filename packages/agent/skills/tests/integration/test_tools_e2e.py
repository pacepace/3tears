"""End-to-end integration tests for the seven skill-tool factories.

Each test:

1. Takes a database of its own with the conversations + skills migrations
   applied (the conftest's ``applied_schema``: migrated once per session,
   copied per test).
2. Binds a pool to its schema.
3. Constructs real :class:`AgentSkillCollection` /
   :class:`AgentSkillInvocationCollection` against the live pool.
4. Loads the tool factory and exercises its public surface via
   ``ainvoke``.

Covers the full happy-path lifecycle, cross-user isolation, ACL,
first-invoke-wins, and the 200-prose-skill cap. The
:class:`SkillRegistryClient` is replaced with a deterministic fake so
the tests stay decoupled from any ACL evaluator / tool registry
deployment.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import asyncpg
import pytest
from pydantic import ValidationError
from uuid_utils import uuid7

from threetears.agent.skills.collections import (
    AgentSkillCollection,
    AgentSkillInvocationCollection,
    SkillShapeError,
)
from threetears.agent.skills.tools import (
    SkillEligibleTool,
    SkillRegistryClient,
    SkillToolIntrospect,
    load_skill_create_tool,
    load_skill_delete_tool,
    load_skill_get_tool,
    load_skill_history_tool,
    load_skill_invoke_tool,
    load_skill_list_tool,
    load_skill_report_outcome_tool,
    load_skill_update_tool,
)
from threetears.core.collections import init_connection
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.core.testing.plans import on_yugabyte


pytestmark = pytest.mark.integration

#: the backends waiting, directly or behind another waiter, on a lock the given backend holds.
_WAITING_ON = """
WITH RECURSIVE waiting(pid) AS (
    SELECT pid FROM pg_stat_activity WHERE $1 = ANY(pg_blocking_pids(pid))
    UNION
    SELECT a.pid FROM pg_stat_activity a JOIN waiting w ON w.pid = ANY(pg_blocking_pids(a.pid))
)
SELECT count(*) FROM waiting
"""

#: the same count on YugabyteDB, whose ``pg_blocking_pids`` is always empty (a statement waiting on a row lock shows
#: as ``RPCWait``, no backend named): the transactions whose ungranted locks are blocked, directly or behind another
#: waiter, by the given transaction (``yb_lock_status``'s ``blocked_by``).
_WAITING_ON_YUGABYTE = """
WITH RECURSIVE waiting(txn) AS (
    SELECT transaction_id FROM yb_lock_status(NULL, NULL) WHERE NOT granted AND $1::uuid = ANY(blocked_by)
    UNION
    SELECT l.transaction_id FROM yb_lock_status(NULL, NULL) l JOIN waiting w ON w.txn = ANY(l.blocked_by)
     WHERE NOT l.granted
)
SELECT count(*) FROM waiting
"""

#: how long the lock-wait check gives the waiting statements to reach the lock before it fails.
_LOCK_WAIT_DEADLINE_SECONDS = 30.0


async def _until_waiting_on(url: str, holder: asyncpg.Connection, waiters: int) -> None:
    """return once ``waiters`` backends wait on a lock ``holder``'s open transaction holds; fail past the deadline.

    Asked on a connection of its own: the statements waiting hold the test pool's connections, and the
    holder's open transaction would read one cached snapshot of ``pg_stat_activity`` for its whole life.

    :param url: the database to ask
    :ptype url: str
    :param holder: the connection holding the lock, in its transaction
    :ptype holder: asyncpg.Connection
    :param waiters: how many waiting backends to wait for
    :ptype waiters: int
    :return: nothing
    :rtype: None
    """
    deadline = asyncio.get_running_loop().time() + _LOCK_WAIT_DEADLINE_SECONDS
    query: str = _WAITING_ON
    held: Any = holder.get_server_pid()
    if await on_yugabyte(holder):
        query, held = _WAITING_ON_YUGABYTE, await holder.fetchval("SELECT yb_get_current_transaction()")
    watcher = await asyncpg.connect(url)
    try:
        while (seen := await watcher.fetchval(query, held)) < waiters:
            assert asyncio.get_running_loop().time() < deadline, f"{seen} of {waiters} statements reached the lock"
            await asyncio.sleep(0.01)
    finally:
        await watcher.close()


def _new_uuid() -> UUID:
    """Return a fresh UUIDv7 cast to stdlib ``UUID``."""
    return UUID(str(uuid7()))


class _FakeRegistry(SkillRegistryClient):
    """In-memory implementation used across the integration tests."""

    def __init__(
        self,
        *,
        permitted_tools: set[str] | None = None,
        skill_eligible: list[SkillEligibleTool] | None = None,
        introspect_payloads: dict[str, SkillToolIntrospect] | None = None,
    ) -> None:
        self._permitted = permitted_tools or set()
        self._skill_eligible = list(skill_eligible or [])
        self._introspect = dict(introspect_payloads or {})

    async def acl_permits(
        self,
        *,
        user_id: UUID,
        agent_id: UUID,
        tool_name: str,
    ) -> bool:
        return tool_name in self._permitted

    async def list_skill_eligible_tools(
        self,
        *,
        actor_user_id: UUID,
        actor_agent_id: UUID,
    ) -> list[SkillEligibleTool]:
        return list(self._skill_eligible)

    async def get_tool_introspect(
        self,
        *,
        actor_user_id: UUID,
        actor_agent_id: UUID,
        mcp_name: str,
    ) -> SkillToolIntrospect | None:
        return self._introspect.get(mcp_name)


def _build_collections(
    pool: asyncpg.Pool,
) -> tuple[AgentSkillCollection, AgentSkillInvocationCollection]:
    """Build skills + invocations Collections bound to ``pool``."""
    registry = CollectionRegistry()
    registry.configure(l3_pool=pool)
    config = DefaultCoreConfig(
        collection_flush="ALWAYS",
        collection_flush_tables="",
    )
    skills = AgentSkillCollection(
        registry=registry,
        config=config,
        nats_client=None,
    )
    invocations = AgentSkillInvocationCollection(
        registry=registry,
        config=config,
        nats_client=None,
    )
    return skills, invocations


def _build_collections_with_l1(
    pool: asyncpg.Pool,
) -> tuple[AgentSkillCollection, AgentSkillInvocationCollection]:
    """Build skills + invocations Collections backed by an L1 SQLite cache.

    The default :func:`_build_collections` wires L3 only; a consumer that
    runs with the real three-tier cache (e.g. a consumer app via ``main.py``)
    holds entities as L1 cache proxies. Tool code that reads entity
    fields AFTER a Collection mutation (``delete``) must snapshot them
    first, because ``delete`` evicts the L1 row and subsequent proxy
    reads return ``None``. This builder reproduces that path so the
    regression is caught here, not only downstream.
    """
    from sqlalchemy import MetaData
    from threetears.agent.skills.tables import (
        agent_skill_invocations_table,
        agent_skills_table,
    )
    from threetears.core.cache.sqlite import SQLiteBackend

    metadata = MetaData()
    agent_skills_table(metadata)
    agent_skill_invocations_table(metadata)
    l1 = SQLiteBackend(db_name=f"skills_cache_{uuid7()}")
    l1.initialize(metadata)

    registry = CollectionRegistry()
    registry.configure(l1_backend=l1, l3_pool=pool)
    config = DefaultCoreConfig(
        collection_flush="ALWAYS",
        collection_flush_tables="",
    )
    skills = AgentSkillCollection(
        registry=registry,
        config=config,
        nats_client=None,
    )
    invocations = AgentSkillInvocationCollection(
        registry=registry,
        config=config,
        nats_client=None,
    )
    return skills, invocations


@pytest.fixture
async def pool_with_schema(
    applied_schema: tuple[str, str],
) -> AsyncIterator[asyncpg.Pool]:
    """Yield an ``asyncpg.Pool`` pointed at a migrated schema of the test's own (the conftest's ``applied_schema``)."""
    url, schema = applied_schema

    # ``init_connection`` is the pool hook every production consumer uses: it registers the
    # jsonb codec the ``arguments`` column binds through.
    pool: asyncpg.Pool = await asyncpg.create_pool(
        url,
        min_size=1,
        max_size=2,
        server_settings={"search_path": f"{schema}, public"},
        init=init_connection,
    )
    try:
        yield pool
    finally:
        await pool.close()


# --- skill_create + skill_get + skill_list + skill_update + skill_delete ---


class TestSkillLifecycle:
    """create -> list -> introspect -> update -> delete round-trip."""

    async def test_full_lifecycle(
        self,
        pool_with_schema: asyncpg.Pool,
    ) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        skills, _ = _build_collections(pool_with_schema)
        registry = _FakeRegistry(permitted_tools={"mcp.shell"})

        [create_tool] = load_skill_create_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=skills,
            registry=registry,
        )
        [list_tool] = load_skill_list_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=skills,
            registry=registry,
        )
        [get_tool] = load_skill_get_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=skills,
        )
        [update_tool] = load_skill_update_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=skills,
            registry=registry,
        )
        [delete_tool] = load_skill_delete_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=skills,
        )

        # Create
        create_out = await create_tool.ainvoke(
            {
                "name": "deploy",
                "summary": "Deploy via helm",
                "body": "Run helm install",
                "tool_additions": ["mcp.shell"],
            }
        )
        assert create_out.startswith("[skill:")
        # Extract the skill_id
        skill_id_str = create_out.split("[skill:")[1].split("]")[0]
        # The parse is the assertion: this raises unless the tool returned a real UUID. Bound to
        # no name because nothing below needs one, and a dead name reads like an oversight.
        UUID(skill_id_str)

        # List should surface it
        list_out = await list_tool.ainvoke({})
        assert skill_id_str in list_out
        assert "deploy" in list_out

        # Get returns full body + minimal-token shape
        get_out = await get_tool.ainvoke({"skill_id": skill_id_str})
        assert "kind: prose" in get_out
        assert "Run helm install" in get_out
        assert "use_count" not in get_out  # minimal-token shape

        # Update summary; verify persisted
        update_out = await update_tool.ainvoke(
            {"skill_id": skill_id_str, "summary": "Deploy with helm chart"},
        )
        assert "[TOOL ERROR]" not in update_out
        get_out2 = await get_tool.ainvoke({"skill_id": skill_id_str})
        assert "Deploy with helm chart" in get_out2

        # Delete
        del_out = await delete_tool.ainvoke({"skill_id": skill_id_str})
        assert del_out.startswith("Deleted")
        list_out2 = await list_tool.ainvoke({})
        assert skill_id_str not in list_out2

    async def test_at_least_one_payload_enforced_at_db_level(
        self,
        pool_with_schema: asyncpg.Pool,
    ) -> None:
        """The tool's schema refuses it before the DB CHECK constraint can."""
        agent_id = _new_uuid()
        user_id = _new_uuid()
        skills, _ = _build_collections(pool_with_schema)
        registry = _FakeRegistry()
        [create_tool] = load_skill_create_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=skills,
            registry=registry,
        )
        with pytest.raises(ValidationError, match="at least one of body, tool, tool_additions, or tool_restrictions"):
            await create_tool.ainvoke({"name": "empty", "summary": "nothing"})
        assert await skills.find_by_name_for_user(agent_id=agent_id, user_id=user_id, name="empty") is None

    async def test_delete_under_l1_cache_returns_success_message(
        self,
        pool_with_schema: asyncpg.Pool,
    ) -> None:
        """skill_delete must not read evicted entity fields post-delete.

        Regression: with a live L1 cache (the production three-tier
        path), the loaded entity is a cache proxy. ``delete`` evicts the
        L1 row, so reading ``entity.name`` / ``entity.skill_id`` AFTER
        the delete returns ``None`` and ``[skill:None]`` raises in the
        UUID coercion. The tool snapshots both fields before delete.
        """
        agent_id = _new_uuid()
        user_id = _new_uuid()
        skills, _ = _build_collections_with_l1(pool_with_schema)
        registry = _FakeRegistry()
        [create_tool] = load_skill_create_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=skills,
            registry=registry,
        )
        [delete_tool] = load_skill_delete_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=skills,
        )

        create_out = await create_tool.ainvoke(
            {"name": "ephemeral", "summary": "to be deleted", "body": "x"},
        )
        skill_id_str = create_out.split("[skill:")[1].split("]")[0]

        del_out = await delete_tool.ainvoke({"skill_id": skill_id_str})
        # The success message renders the snapshotted name + id; no crash.
        assert del_out.startswith("Deleted skill 'ephemeral'")
        assert skill_id_str in del_out


class TestCrossUserIsolation:
    """A skill belonging to one user must never surface for another."""

    async def test_user_b_cannot_get_user_a_skill(
        self,
        pool_with_schema: asyncpg.Pool,
    ) -> None:
        agent_id = _new_uuid()
        user_a = _new_uuid()
        user_b = _new_uuid()
        skills, _ = _build_collections(pool_with_schema)
        registry = _FakeRegistry()

        [create_a] = load_skill_create_tool(
            agent_id=agent_id,
            user_id=user_a,
            skills_collection=skills,
            registry=registry,
        )
        [get_b] = load_skill_get_tool(
            agent_id=agent_id,
            user_id=user_b,
            skills_collection=skills,
        )
        [list_b] = load_skill_list_tool(
            agent_id=agent_id,
            user_id=user_b,
            skills_collection=skills,
            registry=registry,
        )
        out = await create_a.ainvoke(
            {"name": "secret", "summary": "private", "body": "private body"},
        )
        skill_id_str = out.split("[skill:")[1].split("]")[0]

        list_b_out = await list_b.ainvoke({})
        assert skill_id_str not in list_b_out
        assert "secret" not in list_b_out

        get_b_out = await get_b.ainvoke({"skill_id": skill_id_str})
        assert "[TOOL ERROR]" in get_b_out
        assert "not found" in get_b_out

    async def test_user_b_cannot_update_user_a_skill(
        self,
        pool_with_schema: asyncpg.Pool,
    ) -> None:
        agent_id = _new_uuid()
        user_a = _new_uuid()
        user_b = _new_uuid()
        skills, _ = _build_collections(pool_with_schema)
        registry = _FakeRegistry()

        [create_a] = load_skill_create_tool(
            agent_id=agent_id,
            user_id=user_a,
            skills_collection=skills,
            registry=registry,
        )
        [update_b] = load_skill_update_tool(
            agent_id=agent_id,
            user_id=user_b,
            skills_collection=skills,
            registry=registry,
        )
        out = await create_a.ainvoke(
            {"name": "orig", "summary": "private", "body": "private"},
        )
        skill_id_str = out.split("[skill:")[1].split("]")[0]

        update_out = await update_b.ainvoke(
            {"skill_id": skill_id_str, "summary": "hijacked"},
        )
        assert "[TOOL ERROR]" in update_out
        assert "not found" in update_out


class TestCapEnforcement:
    """The 200-prose-skill cap (configurable) holds against the DB."""

    async def test_cap_blocks_creation(
        self,
        pool_with_schema: asyncpg.Pool,
    ) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        skills, _ = _build_collections(pool_with_schema)
        registry = _FakeRegistry()
        [create_tool] = load_skill_create_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=skills,
            registry=registry,
            max_prose_skills_per_user=3,
        )
        for i in range(3):
            out = await create_tool.ainvoke(
                {
                    "name": f"skill-{i}",
                    "summary": "s",
                    "body": "b",
                },
            )
            assert out.startswith("[skill:")
        # 4th rejected
        out = await create_tool.ainvoke(
            {"name": "skill-4", "summary": "s", "body": "b"},
        )
        assert "[TOOL ERROR]" in out
        assert "max 3 prose skills" in out


# --- skill_invoke against real schema ---


class TestSkillInvokeIntegration:
    """``skill_invoke`` writes an ``agent_skill_invocations`` row."""

    async def test_invocation_row_persisted(
        self,
        pool_with_schema: asyncpg.Pool,
    ) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        conversation_id = _new_uuid()
        skills, invocations = _build_collections(pool_with_schema)
        registry = _FakeRegistry()
        [create_tool] = load_skill_create_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=skills,
            registry=registry,
        )

        active: dict[str, UUID | None] = {"id": None}

        def _probe() -> UUID | None:
            return active["id"]

        def _setter(sid: UUID) -> None:
            active["id"] = sid

        [invoke_tool] = load_skill_invoke_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=skills,
            invocations_collection=invocations,
            conversation_id_resolver=lambda: conversation_id,
            active_skill_probe=_probe,
            active_skill_setter=_setter,
        )

        # No FK from agent_skill_invocations.conversation_id to
        # conversations (consumer-owned table; messages-style soft link
        # per shard-01 design notes).
        out = await create_tool.ainvoke(
            {"name": "test-skill", "summary": "s", "body": "do this"},
        )
        skill_id = UUID(out.split("[skill:")[1].split("]")[0])

        invoke_out = await invoke_tool.ainvoke({"skill_id": str(skill_id)})
        assert "[ACTIVE SKILL: test-skill]" in invoke_out
        assert "do this" in invoke_out
        assert active["id"] == skill_id

        # Verify invocation row landed
        rows = await pool_with_schema.fetch(
            "SELECT skill_id, invocation_source, conversation_id FROM agent_skill_invocations WHERE agent_id = $1",
            agent_id,
        )
        assert len(rows) == 1
        assert rows[0]["skill_id"] == skill_id
        assert rows[0]["invocation_source"] == "invoke"
        assert rows[0]["conversation_id"] == conversation_id


class TestSkillReportOutcomeIntegration:
    """``skill_report_outcome`` writes outcome + bumps skill counters over real pg."""

    async def test_outcome_persisted_and_counters_bumped(
        self,
        pool_with_schema: asyncpg.Pool,
    ) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        conversation_id = _new_uuid()
        skills, invocations = _build_collections(pool_with_schema)
        registry = _FakeRegistry()
        [create_tool] = load_skill_create_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=skills,
            registry=registry,
        )

        active: dict[str, UUID | None] = {"id": None}

        def _probe() -> UUID | None:
            return active["id"]

        def _setter(sid: UUID) -> None:
            active["id"] = sid

        [invoke_tool] = load_skill_invoke_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=skills,
            invocations_collection=invocations,
            conversation_id_resolver=lambda: conversation_id,
            active_skill_probe=_probe,
            active_skill_setter=_setter,
        )
        [report_tool] = load_skill_report_outcome_tool(
            agent_id=agent_id,
            conversation_id_resolver=lambda: conversation_id,
            active_skill_probe=_probe,
            invocations_collection=invocations,
            skills_collection=skills,
        )

        out = await create_tool.ainvoke(
            {"name": "test-skill", "summary": "s", "body": "do this"},
        )
        skill_id = UUID(out.split("[skill:")[1].split("]")[0])
        await invoke_tool.ainvoke({"skill_id": str(skill_id)})

        report_out = await report_tool.ainvoke({"outcome": "success"})
        assert f"[skill:{skill_id}]" in report_out
        assert "success" in report_out

        inv_rows = await pool_with_schema.fetch(
            "SELECT skill_id, outcome, outcome_source FROM agent_skill_invocations WHERE agent_id = $1",
            agent_id,
        )
        assert len(inv_rows) == 1
        assert inv_rows[0]["skill_id"] == skill_id
        assert inv_rows[0]["outcome"] == "success"
        assert inv_rows[0]["outcome_source"] == "agent_tool"

        skill_row = await pool_with_schema.fetchrow(
            "SELECT success_count, failure_count FROM agent_skills WHERE agent_id = $1 AND skill_id = $2",
            agent_id,
            skill_id,
        )
        assert skill_row is not None
        assert skill_row["success_count"] == 1
        assert skill_row["failure_count"] == 0

    async def test_no_active_skill_errors_without_writing(
        self,
        pool_with_schema: asyncpg.Pool,
    ) -> None:
        agent_id = _new_uuid()
        conversation_id = _new_uuid()
        skills, invocations = _build_collections(pool_with_schema)
        [report_tool] = load_skill_report_outcome_tool(
            agent_id=agent_id,
            conversation_id_resolver=lambda: conversation_id,
            active_skill_probe=lambda: None,
            invocations_collection=invocations,
            skills_collection=skills,
        )
        out = await report_tool.ainvoke({"outcome": "failure"})
        assert "[TOOL ERROR]" in out

        rows = await pool_with_schema.fetch(
            "SELECT 1 FROM agent_skill_invocations WHERE agent_id = $1",
            agent_id,
        )
        assert len(rows) == 0


# --- skill_list UNION with tool-skill from registry ---


class TestSkillListUnion:
    async def test_tool_skill_surfaces_via_registry(
        self,
        pool_with_schema: asyncpg.Pool,
    ) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        skills, _ = _build_collections(pool_with_schema)
        registry = _FakeRegistry(
            skill_eligible=[
                SkillEligibleTool(
                    mcp_name="loki.query",
                    summary="Query Loki logs",
                ),
            ],
        )
        [list_tool] = load_skill_list_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=skills,
            registry=registry,
        )
        out = await list_tool.ainvoke({})
        assert "loki.query" in out
        assert "kind=tool" in out


# --- a skill that is one tool call ---


def _tool_skill_row(agent_id: UUID, user_id: UUID, **fields: Any) -> dict[str, Any]:
    """Return a minimal skill row; ``fields`` override or extend it."""
    return {
        "agent_id": agent_id,
        "skill_id": _new_uuid(),
        "user_id": user_id,
        "name": f"skill-{_new_uuid()}",
        "summary": "summary",
        # ``skill_create`` writes both; ``save_entity`` stamps them only when present.
        "date_created": datetime.now(UTC),
        "date_updated": datetime.now(UTC),
    } | fields


class TestToolCallSkillPersistence:
    """``tool`` / ``arguments`` persist through the real collection, and a both-kinds row never lands."""

    @pytest.mark.parametrize("with_l1", [False, True])
    async def test_tool_only_skill_round_trips(self, pool_with_schema: asyncpg.Pool, with_l1: bool) -> None:
        """Saved through ``save_entity``, read back cold from L3 by pk and by name, arguments intact."""
        agent_id, user_id = _new_uuid(), _new_uuid()
        build = _build_collections_with_l1 if with_l1 else _build_collections
        skills, _ = build(pool_with_schema)
        arguments = {"q": "error", "limit": 5, "labels": {"app": "api"}, "tags": ["a", None]}
        entity = skills.create(_tool_skill_row(agent_id, user_id, tool="loki.query", arguments=arguments))
        await skills.save_entity(entity)

        stored = await pool_with_schema.fetchrow(
            "SELECT body, tool, arguments FROM agent_skills WHERE skill_id = $1", entity.skill_id
        )
        assert stored is not None
        assert (stored["body"], stored["tool"], stored["arguments"]) == (None, "loki.query", arguments)

        cold, _ = _build_collections(pool_with_schema)
        by_pk = await cold.get((agent_id, entity.skill_id))
        assert by_pk is not None
        assert (by_pk.body, by_pk.tool, by_pk.arguments) == (None, "loki.query", arguments)
        by_name = await cold.find_by_name_for_user(agent_id, user_id, entity.name)
        assert by_name is not None
        assert (by_name.tool, by_name.arguments) == ("loki.query", arguments)
        [listed] = await cold.list_for_user(agent_id, user_id)
        assert (listed.tool, listed.arguments) == ("loki.query", arguments)

    async def test_body_and_tool_refused_at_save(self, pool_with_schema: asyncpg.Pool) -> None:
        """The collection refuses the row with the clear error; the database never sees it."""
        agent_id, user_id = _new_uuid(), _new_uuid()
        skills, _ = _build_collections_with_l1(pool_with_schema)
        entity = skills.create(_tool_skill_row(agent_id, user_id, body="steps", tool="loki.query"))
        with pytest.raises(SkillShapeError, match="not both"):
            await skills.save_entity(entity)
        assert await pool_with_schema.fetchval("SELECT COUNT(*) FROM agent_skills") == 0
        # the working copy left L1 with the refusal: nothing serves it as stored.
        assert await skills.get((agent_id, entity.skill_id)) is None

    async def test_arguments_without_tool_refused_at_save(self, pool_with_schema: asyncpg.Pool) -> None:
        agent_id, user_id = _new_uuid(), _new_uuid()
        skills, _ = _build_collections(pool_with_schema)
        entity = skills.create(_tool_skill_row(agent_id, user_id, body="steps", arguments={"q": 1}))
        with pytest.raises(SkillShapeError, match="arguments need a tool"):
            await skills.save_entity(entity)
        assert await pool_with_schema.fetchval("SELECT COUNT(*) FROM agent_skills") == 0

    async def test_tools_create_and_convert_a_tool_skill(self, pool_with_schema: asyncpg.Pool) -> None:
        """``skill_create`` writes a tool skill; ``skill_update`` turns a body skill into one, on Postgres."""
        agent_id, user_id = _new_uuid(), _new_uuid()
        skills, _ = _build_collections_with_l1(pool_with_schema)
        registry = _FakeRegistry(permitted_tools={"loki.query"})
        [create_tool] = load_skill_create_tool(
            agent_id=agent_id, user_id=user_id, skills_collection=skills, registry=registry, offer_tool_skills=True
        )
        [update_tool] = load_skill_update_tool(
            agent_id=agent_id, user_id=user_id, skills_collection=skills, registry=registry, offer_tool_skills=True
        )

        made = await create_tool.ainvoke(
            {"name": "errors", "summary": "s", "tool": "loki.query", "arguments": {"q": "error"}}
        )
        assert made.startswith("[skill:"), made
        with pytest.raises(ValidationError, match="never both"):
            await create_tool.ainvoke({"name": "both", "summary": "s", "body": "x", "tool": "loki.query"})

        body_skill = await create_tool.ainvoke({"name": "steps", "summary": "s", "body": "do it"})
        body_id = body_skill.split("[skill:")[1].split("]")[0]
        converted = await update_tool.ainvoke(
            {"skill_id": body_id, "body": "", "tool": "loki.query", "arguments": {"q": "warn"}}
        )
        assert "[TOOL ERROR]" not in converted, converted

        rows = await pool_with_schema.fetch("SELECT name, body, tool, arguments FROM agent_skills ORDER BY name")
        assert [(r["name"], r["body"], r["tool"], r["arguments"]) for r in rows] == [
            ("errors", None, "loki.query", {"q": "error"}),
            ("steps", None, "loki.query", {"q": "warn"}),
        ]


# --- a use is counted once, its note is kept, and its history reads back ---


async def _invoked(pool: asyncpg.Pool) -> tuple[Any, Any, UUID, UUID, AgentSkillCollection, Any]:
    """A skill on real Postgres, invoked once in a conversation, and the report and history tools over it."""
    agent_id, user_id, conversation_id = _new_uuid(), _new_uuid(), _new_uuid()
    skills, invocations = _build_collections(pool)
    [create_tool] = load_skill_create_tool(
        agent_id=agent_id, user_id=user_id, skills_collection=skills, registry=_FakeRegistry()
    )
    out = await create_tool.ainvoke({"name": "tide-check", "summary": "s", "body": "read the table"})
    skill_id = UUID(out.split("[skill:")[1].split("]")[0])
    active: dict[str, Any] = {"id": None}
    [invoke_tool] = load_skill_invoke_tool(
        agent_id=agent_id,
        user_id=user_id,
        skills_collection=skills,
        invocations_collection=invocations,
        conversation_id_resolver=lambda: conversation_id,
        active_skill_probe=lambda: active["id"],
        active_skill_setter=lambda sid: active.__setitem__("id", sid),
        bindable_tools=lambda: {"web_search"},
    )
    await invoke_tool.ainvoke({"skill_id": str(skill_id), "rationale": "the person asked"})
    [report_tool] = load_skill_report_outcome_tool(
        agent_id=agent_id,
        conversation_id_resolver=lambda: conversation_id,
        active_skill_probe=lambda: active["id"],
        invocations_collection=invocations,
        skills_collection=skills,
    )
    [history_tool] = load_skill_history_tool(
        agent_id=agent_id,
        user_id=user_id,
        skills_collection=skills,
        invocations_collection=invocations,
        tz="Europe/Dublin",
    )
    return report_tool, history_tool, agent_id, skill_id, skills, invocations


async def _counts(pool: asyncpg.Pool, agent_id: UUID, skill_id: UUID) -> tuple[int, int]:
    row = await pool.fetchrow(
        "SELECT success_count, failure_count FROM agent_skills WHERE agent_id = $1 AND skill_id = $2",
        agent_id,
        skill_id,
    )
    assert row is not None
    return int(row["success_count"]), int(row["failure_count"])


class TestAUseIsCountedOnce:
    """``skill_report_outcome`` over :meth:`AgentSkillInvocationCollection.record_outcome`, on real Postgres."""

    async def test_the_note_is_stored_beside_the_reason(self, pool_with_schema: asyncpg.Pool) -> None:
        report, _, agent_id, skill_id, _, _ = await _invoked(pool_with_schema)
        out = await report.ainvoke({"outcome": "success", "notes": "low water at 04:11"})
        assert out.startswith(f'Recorded success for this use of [skill:{skill_id}] tide-check ("low water at 04:11").')
        row = await pool_with_schema.fetchrow(
            "SELECT outcome, outcome_source, notes, outcome_notes FROM agent_skill_invocations WHERE agent_id = $1",
            agent_id,
        )
        assert dict(row) == {
            "outcome": "success",
            "outcome_source": "agent_tool",
            "notes": "the person asked",
            "outcome_notes": "low water at 04:11",
        }
        assert await _counts(pool_with_schema, agent_id, skill_id) == (1, 0)

    async def test_a_second_report_of_the_same_outcome_counts_nothing(self, pool_with_schema: asyncpg.Pool) -> None:
        report, _, agent_id, skill_id, _, _ = await _invoked(pool_with_schema)
        await report.ainvoke({"outcome": "success"})
        out = await report.ainvoke({"outcome": "success"})
        assert out.startswith("[NO CHANGE] skill_report_outcome:")
        assert await _counts(pool_with_schema, agent_id, skill_id) == (1, 0)

    async def test_a_corrected_outcome_moves_one_count_and_keeps_the_note(self, pool_with_schema: asyncpg.Pool) -> None:
        report, _, agent_id, skill_id, skills, _ = await _invoked(pool_with_schema)
        await report.ainvoke({"outcome": "success", "notes": "first look"})
        out = await report.ainvoke({"outcome": "failure"})
        assert out.startswith(f"Changed this use of [skill:{skill_id}] tide-check from success to failure.")
        assert "It has worked 0 and failed 1 time(s)." in out, "the counts read back fresh, not from a stale cache"
        assert await _counts(pool_with_schema, agent_id, skill_id) == (0, 1)
        kept = await pool_with_schema.fetchval(
            "SELECT outcome_notes FROM agent_skill_invocations WHERE agent_id = $1", agent_id
        )
        assert kept == "first look"

    async def test_two_reports_at_once_count_once(
        self, pool_with_schema: asyncpg.Pool, applied_schema: tuple[str, str]
    ) -> None:
        """Both reports wait on a lock another transaction holds, then run: the second reads the first's outcome."""
        _, _, agent_id, skill_id, _, invocations = await _invoked(pool_with_schema)
        [use] = (await invocations.list_for_skill(agent_id, skill_id)).rows
        url, schema = applied_schema
        blocker = await asyncpg.connect(url, server_settings={"search_path": f"{schema}, public"})
        held = blocker.transaction()
        await held.start()
        await blocker.execute(
            "SELECT 1 FROM agent_skill_invocations WHERE invocation_id = $1 FOR UPDATE", use.invocation_id
        )
        reports = [
            asyncio.create_task(
                invocations.record_outcome(
                    agent_id, use.invocation_id, skill_id=skill_id, outcome="success", source="agent_tool"
                )
            )
            for _ in range(2)
        ]
        await _until_waiting_on(url, blocker, 2)  # both wait on the row
        assert not any(task.done() for task in reports)
        await held.commit()
        await blocker.close()
        results = await asyncio.gather(*reports)
        assert sorted(r.counted for r in results) == [False, True]
        assert await _counts(pool_with_schema, agent_id, skill_id) == (1, 0)

    async def test_a_repeated_failure_moves_nothing(self, pool_with_schema: asyncpg.Pool) -> None:
        """The same failure reported again counts nothing and leaves when the skill last failed."""
        _, _, agent_id, skill_id, _, invocations = await _invoked(pool_with_schema)
        [use] = (await invocations.list_for_skill(agent_id, skill_id)).rows

        async def report() -> Any:
            return await invocations.record_outcome(
                agent_id, use.invocation_id, skill_id=skill_id, outcome="failure", source="agent_tool"
            )

        async def last_failure() -> Any:
            return await pool_with_schema.fetchval(
                "SELECT last_failure_at FROM agent_skills WHERE agent_id = $1 AND skill_id = $2", agent_id, skill_id
            )

        first = await report()
        stamped = await last_failure()
        second = await report()
        assert (first.counted, second.counted) == (True, False)
        assert second.previous == "failure"
        assert await last_failure() == stamped
        assert await _counts(pool_with_schema, agent_id, skill_id) == (0, 1)

    async def test_a_use_of_another_skill_is_not_found_and_writes_nothing(self, pool_with_schema: asyncpg.Pool) -> None:
        _, _, agent_id, skill_id, _, invocations = await _invoked(pool_with_schema)
        [use] = (await invocations.list_for_skill(agent_id, skill_id)).rows
        result = await invocations.record_outcome(
            agent_id, use.invocation_id, skill_id=_new_uuid(), outcome="failure", source="agent_tool"
        )
        assert result.found is False
        assert await _counts(pool_with_schema, agent_id, skill_id) == (0, 0)


class TestSkillHistoryOnRealRows:
    async def test_the_use_reads_back_with_its_outcome_note_and_reason(self, pool_with_schema: asyncpg.Pool) -> None:
        report, history, agent_id, skill_id, _, _ = await _invoked(pool_with_schema)
        await report.ainvoke({"outcome": "failure", "notes": "the table was a day old"})
        out = await history.ainvoke({"skill_id": "tide-check"})
        lines = out.splitlines()
        assert lines[0] == (
            f"[skill:{skill_id}] tide-check: 1 use(s) in all; worked 0, failed 1. Uses 1-1 of 1, newest first:"
        )
        assert ", invoked: failure -- the table was a day old [conversation:" in lines[1]
        assert lines[1].split(", invoked")[0].endswith(("GMT", "IST")), "said in the reader's zone"
        assert lines[2] == "  why it was invoked: the person asked"


class TestSkillUpdateOnRealRows:
    async def test_the_change_is_said_and_saved(self, pool_with_schema: asyncpg.Pool) -> None:
        agent_id, user_id = _new_uuid(), _new_uuid()
        skills, _ = _build_collections_with_l1(pool_with_schema)
        registry = _FakeRegistry()
        [create_tool] = load_skill_create_tool(
            agent_id=agent_id, user_id=user_id, skills_collection=skills, registry=registry
        )
        [update_tool] = load_skill_update_tool(
            agent_id=agent_id, user_id=user_id, skills_collection=skills, registry=registry
        )
        out = await create_tool.ainvoke({"name": "tide-check", "summary": "s", "body": "read the table"})
        skill_id = UUID(out.split("[skill:")[1].split("]")[0])
        said = await update_tool.ainvoke({"skill_id": str(skill_id), "body": "read the table aloud"})
        assert said.splitlines()[1] == '- body: "read the table" -> "read the table aloud"'
        stored = await pool_with_schema.fetchval(
            "SELECT body FROM agent_skills WHERE agent_id = $1 AND skill_id = $2", agent_id, skill_id
        )
        assert stored == "read the table aloud"
        again = await update_tool.ainvoke({"skill_id": str(skill_id), "body": "read the table aloud"})
        assert again.startswith("[NO CHANGE] skill_update:")
