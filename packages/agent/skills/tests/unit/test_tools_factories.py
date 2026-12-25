"""Unit tests for the seven tool-factory functions in ``skills.tools``.

Uses in-memory fakes for both Collections and the registry client so
the per-tool behaviour (validation, ACL, cross-user isolation,
first-invoke-wins, prompt_mode rejection) is exercised without
spinning up Postgres. The full happy-path lifecycle (create -> list ->
introspect -> update -> delete) lands in the integration suite where
real Collections run.

Fake parity: ``FakeSkillsCollection`` and ``FakeInvocationsCollection``
declare their parity contract via subclass declaration so the canonical
fake-parity walker accepts them in ``strict`` mode.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError
from uuid_utils import uuid7

from packages.agent.skills.tests.unit.skill_fakes import (
    FakeInvocationsCollection,
    FakeRegistry,
    FakeSkillsCollection,
)
from langchain_core.tools import StructuredTool
from threetears.agent.skills.entities import AgentSkillEntity
from threetears.agent.skills.tools import (
    SkillEligibleTool,
    SkillToolIntrospect,
    TOOL_SKILLS_NOT_OFFERED,
    load_skill_create_tool,
    load_skill_delete_tool,
    load_skill_get_tool,
    load_skill_introspect_tool,
    load_skill_invoke_tool,
    load_skill_list_tool,
    load_skill_report_outcome_tool,
    load_skill_update_tool,
)


def _new_uuid() -> UUID:
    """Return a fresh UUIDv7 cast to stdlib ``UUID``."""
    return UUID(str(uuid7()))


# --- skill_create ---


class TestSkillCreate:
    """``skill_create`` validates payload, ACL, cap, name uniqueness."""

    @pytest.fixture
    def agent_id(self) -> UUID:
        return _new_uuid()

    @pytest.fixture
    def user_id(self) -> UUID:
        return _new_uuid()

    async def test_happy_path_body_only(
        self,
        agent_id: UUID,
        user_id: UUID,
    ) -> None:
        coll = FakeSkillsCollection()
        reg = FakeRegistry()
        [tool] = load_skill_create_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
        )
        out = await tool.ainvoke(
            {
                "name": "deploy",
                "summary": "Ship the service",
                "body": "Run helm install",
            }
        )
        assert isinstance(out, str)
        assert out.startswith("[skill:")
        assert "deploy" in out
        assert "Ship the service" in out
        # one row persisted
        assert len(coll.rows) == 1

    async def test_at_least_one_payload_enforced(
        self,
        agent_id: UUID,
        user_id: UUID,
    ) -> None:
        coll = FakeSkillsCollection()
        reg = FakeRegistry()
        [tool] = load_skill_create_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
        )
        # without tool skills offered, a tool is no payload the call could give, so the refusal does not name one
        with pytest.raises(
            ValidationError,
            match="none of body, tool_additions or tool_restrictions was given. "
            "Give at least one of body, tool_additions and tool_restrictions.",
        ):
            await tool.ainvoke({"name": "empty", "summary": "no payload"})
        assert len(coll.rows) == 0

    async def test_acl_rejects_unauthorized_tool(
        self,
        agent_id: UUID,
        user_id: UUID,
    ) -> None:
        coll = FakeSkillsCollection()
        reg = FakeRegistry()  # nothing permitted
        [tool] = load_skill_create_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
        )
        out = await tool.ainvoke(
            {
                "name": "shell-skill",
                "summary": "uses shell",
                "tool_additions": ["mcp.shell"],
            }
        )
        assert "[TOOL ERROR]" in out
        assert "not authorized" in out
        assert "mcp.shell" in out
        assert len(coll.rows) == 0

    async def test_acl_passes_when_permitted(
        self,
        agent_id: UUID,
        user_id: UUID,
    ) -> None:
        coll = FakeSkillsCollection()
        reg = FakeRegistry(permitted_tools={"mcp.shell"})
        [tool] = load_skill_create_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
        )
        out = await tool.ainvoke(
            {
                "name": "shell-skill",
                "summary": "uses shell",
                "tool_additions": ["mcp.shell"],
            }
        )
        assert out.startswith("[skill:")
        assert len(coll.rows) == 1

    async def test_name_uniqueness(
        self,
        agent_id: UUID,
        user_id: UUID,
    ) -> None:
        coll = FakeSkillsCollection()
        reg = FakeRegistry()
        [tool] = load_skill_create_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
        )
        await tool.ainvoke(
            {"name": "deploy", "summary": "one", "body": "first"},
        )
        out = await tool.ainvoke(
            {"name": "deploy", "summary": "two", "body": "second"},
        )
        assert "[TOOL ERROR]" in out
        assert "already exists" in out
        assert len(coll.rows) == 1

    async def test_cap_enforcement(
        self,
        agent_id: UUID,
        user_id: UUID,
    ) -> None:
        coll = FakeSkillsCollection()
        reg = FakeRegistry()
        [tool] = load_skill_create_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
            max_prose_skills_per_user=2,
        )
        await tool.ainvoke({"name": "a", "summary": "x", "body": "1"})
        await tool.ainvoke({"name": "b", "summary": "x", "body": "2"})
        out = await tool.ainvoke({"name": "c", "summary": "x", "body": "3"})
        assert "[TOOL ERROR]" in out
        assert "max 2 prose skills" in out
        assert len(coll.rows) == 2


# --- skill_list ---


class TestSkillList:
    """``skill_list`` UNIONs prose-skill rows + tool-skill registry entries."""

    async def test_empty_returns_message(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        reg = FakeRegistry()
        [tool] = load_skill_list_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
        )
        out = await tool.ainvoke({})
        assert "No skills available" in out

    async def test_union_prose_and_tool(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        # seed one prose skill
        skill_id = _new_uuid()
        coll.rows[(agent_id, skill_id)] = {
            "skill_id": skill_id,
            "agent_id": agent_id,
            "user_id": user_id,
            "name": "manual-deploy",
            "summary": "manual deploy procedure",
            "body": "steps",
            "prompt_mode": "additive",
            "tool_additions": [],
            "tool_restrictions": [],
            "trigger_keywords": "",
            "tags": [],
            "source": "manual",
            "enabled": True,
            "use_count": 0,
            "success_count": 0,
            "failure_count": 0,
            "last_used_at": None,
            "last_failure_at": None,
            "date_created": datetime.now(UTC),
            "date_updated": datetime.now(UTC),
        }
        reg = FakeRegistry(
            skill_eligible=[
                SkillEligibleTool(mcp_name="loki.query", summary="Query Loki logs"),
            ],
        )
        [tool] = load_skill_list_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
        )
        out = await tool.ainvoke({})
        assert "manual-deploy" in out
        assert "kind=prose" in out
        assert "loki.query" in out
        assert "kind=tool" in out

    async def test_kind_filter_prose_only(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        reg = FakeRegistry(
            skill_eligible=[SkillEligibleTool(mcp_name="loki.query", summary="x")],
        )
        [tool] = load_skill_list_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
        )
        out = await tool.ainvoke({"kind_filter": "prose"})
        # tool-skill suppressed
        assert "loki.query" not in out

    async def test_cross_user_isolation(self) -> None:
        """A skill belonging to a different user is hidden."""
        agent_id = _new_uuid()
        user_a = _new_uuid()
        user_b = _new_uuid()
        coll = FakeSkillsCollection()
        skill_id = _new_uuid()
        coll.rows[(agent_id, skill_id)] = {
            "skill_id": skill_id,
            "agent_id": agent_id,
            "user_id": user_b,  # different user
            "name": "secret",
            "summary": "private",
            "body": "...",
            "prompt_mode": "additive",
            "tool_additions": [],
            "tool_restrictions": [],
            "trigger_keywords": "",
            "tags": [],
            "source": "manual",
            "enabled": True,
            "use_count": 0,
            "success_count": 0,
            "failure_count": 0,
            "last_used_at": None,
            "last_failure_at": None,
            "date_created": datetime.now(UTC),
            "date_updated": datetime.now(UTC),
        }
        reg = FakeRegistry()
        [tool] = load_skill_list_tool(
            agent_id=agent_id,
            user_id=user_a,
            skills_collection=coll,
            registry=reg,
        )
        out = await tool.ainvoke({})
        assert "secret" not in out

    async def test_tool_skills_surface_when_prose_dominates(self) -> None:
        """SK-16 discoverability: prose can't saturate limit and silently hide tools.

        With ``limit=4`` and 10 eligible prose rows + 2 tool-skills,
        the merge must still surface at least one tool-skill. The
        prior implementation queried prose with the full limit then
        truncated, hiding tools entirely.
        """
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        # Seed 10 prose skills
        for i in range(10):
            sid = _new_uuid()
            coll.rows[(agent_id, sid)] = {
                "skill_id": sid,
                "agent_id": agent_id,
                "user_id": user_id,
                "name": f"prose-{i}",
                "summary": f"prose number {i}",
                "body": "x",
                "prompt_mode": "additive",
                "tool_additions": [],
                "tool_restrictions": [],
                "trigger_keywords": "",
                "tags": [],
                "source": "manual",
                "enabled": True,
                "use_count": 0,
                "success_count": 0,
                "failure_count": 0,
                "last_used_at": None,
                "last_failure_at": None,
                "date_created": datetime.now(UTC),
                "date_updated": datetime.now(UTC),
            }
        reg = FakeRegistry(
            skill_eligible=[
                SkillEligibleTool(mcp_name="loki.query", summary="Query Loki logs"),
                SkillEligibleTool(mcp_name="mcp.shell", summary="Shell access"),
            ],
        )
        [tool] = load_skill_list_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
        )
        out = await tool.ainvoke({"limit": 4})
        # Result honors limit ...
        # one header line + N entry lines; count entry lines
        entry_lines = [line for line in out.splitlines() if line.startswith("- [skill:")]
        assert len(entry_lines) == 4
        # ... AND at least one tool-skill is present
        assert "kind=tool" in out


# --- skill_get / skill_update / skill_delete ---


async def _seed_skill(
    coll: FakeSkillsCollection,
    *,
    agent_id: UUID,
    user_id: UUID,
    name: str = "example",
    body: str | None = "do the thing",
    prompt_mode: str = "additive",
    enabled: bool = True,
) -> UUID:
    skill_id = _new_uuid()
    now = datetime.now(UTC)
    coll.rows[(agent_id, skill_id)] = {
        "skill_id": skill_id,
        "agent_id": agent_id,
        "user_id": user_id,
        "name": name,
        "summary": "one-liner",
        "body": body,
        "prompt_mode": prompt_mode,
        "tool_additions": [],
        "tool_restrictions": [],
        "trigger_keywords": "",
        "tags": [],
        "source": "manual",
        "enabled": enabled,
        "use_count": 0,
        "success_count": 0,
        "failure_count": 0,
        "last_used_at": None,
        "last_failure_at": None,
        "date_created": now,
        "date_updated": now,
    }
    return skill_id


class TestSkillGet:
    async def test_happy_path(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=user_id)
        [tool] = load_skill_get_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
        )
        out = await tool.ainvoke({"skill_id": f"[skill:{skill_id}]"})
        assert f"[skill:{skill_id}]" in out
        assert "kind: prose" in out

    async def test_cross_user_returns_not_found(self) -> None:
        agent_id = _new_uuid()
        owner = _new_uuid()
        other = _new_uuid()
        coll = FakeSkillsCollection()
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=owner)
        [tool] = load_skill_get_tool(
            agent_id=agent_id,
            user_id=other,
            skills_collection=coll,
        )
        out = await tool.ainvoke({"skill_id": str(skill_id)})
        assert "[TOOL ERROR]" in out
        assert "not found" in out

    async def test_invalid_id_returns_error(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        [tool] = load_skill_get_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
        )
        out = await tool.ainvoke({"skill_id": "not-a-uuid"})
        assert "[TOOL ERROR]" in out
        assert "no skill has the id or name" in out

    async def test_a_skill_named_by_its_name_is_found(self) -> None:
        """Models name skills by name as often as by id; a name must reach the skill."""
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        await _seed_skill(coll, agent_id=agent_id, user_id=user_id, name="read_recent_timeline")
        [tool] = load_skill_get_tool(agent_id=agent_id, user_id=user_id, skills_collection=coll)
        for raw in ("read_recent_timeline", "[skill:read_recent_timeline]"):
            out = await tool.ainvoke({"skill_id": raw})
            assert "[TOOL ERROR]" not in out, raw
            assert "read_recent_timeline" in out


class TestSkillUpdate:
    async def test_partial_update(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=user_id)
        reg = FakeRegistry()
        [tool] = load_skill_update_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
        )
        out = await tool.ainvoke(
            {"skill_id": str(skill_id), "summary": "updated summary"},
        )
        assert "[TOOL ERROR]" not in out
        assert coll.rows[(agent_id, skill_id)]["summary"] == "updated summary"
        # other fields untouched
        assert coll.rows[(agent_id, skill_id)]["name"] == "example"

    async def test_cross_user_not_found(self) -> None:
        agent_id = _new_uuid()
        owner = _new_uuid()
        other = _new_uuid()
        coll = FakeSkillsCollection()
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=owner)
        reg = FakeRegistry()
        [tool] = load_skill_update_tool(
            agent_id=agent_id,
            user_id=other,
            skills_collection=coll,
            registry=reg,
        )
        out = await tool.ainvoke({"skill_id": str(skill_id), "summary": "x"})
        assert "[TOOL ERROR]" in out
        assert "not found" in out

    async def test_acl_recheck_on_tool_additions_change(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=user_id)
        reg = FakeRegistry()  # nothing permitted
        [tool] = load_skill_update_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
        )
        out = await tool.ainvoke(
            {"skill_id": str(skill_id), "tool_additions": ["mcp.shell"]},
        )
        assert "[TOOL ERROR]" in out
        assert "not authorized" in out

    async def test_removing_body_then_no_tools_rejected(self) -> None:
        """Clearing body while tool lists are empty triggers the CHECK."""
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=user_id)
        reg = FakeRegistry()
        [tool] = load_skill_update_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
        )
        out = await tool.ainvoke({"skill_id": str(skill_id), "body": ""})
        assert "[TOOL ERROR]" in out
        assert "at least one" in out


class TestSkillDelete:
    async def test_happy_path(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=user_id)
        [tool] = load_skill_delete_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
        )
        out = await tool.ainvoke({"skill_id": str(skill_id)})
        assert out.startswith("Deleted")
        assert (agent_id, skill_id) not in coll.rows

    async def test_cross_user_not_found(self) -> None:
        agent_id = _new_uuid()
        owner = _new_uuid()
        other = _new_uuid()
        coll = FakeSkillsCollection()
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=owner)
        [tool] = load_skill_delete_tool(
            agent_id=agent_id,
            user_id=other,
            skills_collection=coll,
        )
        out = await tool.ainvoke({"skill_id": str(skill_id)})
        assert "[TOOL ERROR]" in out
        # row remains
        assert (agent_id, skill_id) in coll.rows


# --- skill_invoke ---


class _ActiveState:
    """Trivial active-skill state holder used by ``skill_invoke`` tests."""

    def __init__(self) -> None:
        self.active: UUID | None = None

    def probe(self) -> UUID | None:
        return self.active

    def setter(self, skill_id: UUID) -> None:
        self.active = skill_id


class TestSkillInvoke:
    async def test_happy_path_additive(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        conv_id = _new_uuid()
        coll = FakeSkillsCollection()
        inv = FakeInvocationsCollection(coll)
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=user_id)
        state = _ActiveState()
        [tool] = load_skill_invoke_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            invocations_collection=inv,
            conversation_id_resolver=lambda: conv_id,
            active_skill_probe=state.probe,
            active_skill_setter=state.setter,
        )
        out = await tool.ainvoke({"skill_id": str(skill_id)})
        assert "[ACTIVE SKILL: example]" in out
        assert "prompt_mode: additive" in out
        assert state.active == skill_id
        latest = inv.latest()
        assert latest is not None
        assert latest["skill_id"] == skill_id
        assert latest["conversation_id"] == conv_id
        assert latest["invocation_source"] == "invoke"

    async def test_first_invoke_wins(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        conv_id = _new_uuid()
        coll = FakeSkillsCollection()
        inv = FakeInvocationsCollection(coll)
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=user_id)
        already = _new_uuid()
        state = _ActiveState()
        state.active = already
        [tool] = load_skill_invoke_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            invocations_collection=inv,
            conversation_id_resolver=lambda: conv_id,
            active_skill_probe=state.probe,
            active_skill_setter=state.setter,
        )
        out = await tool.ainvoke({"skill_id": str(skill_id)})
        assert "[TOOL ERROR]" in out
        assert "already active" in out
        assert state.active == already

    async def test_replace_mode_rejected_mid_turn(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        conv_id = _new_uuid()
        coll = FakeSkillsCollection()
        inv = FakeInvocationsCollection(coll)
        skill_id = await _seed_skill(
            coll,
            agent_id=agent_id,
            user_id=user_id,
            prompt_mode="replace",
        )
        state = _ActiveState()
        [tool] = load_skill_invoke_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            invocations_collection=inv,
            conversation_id_resolver=lambda: conv_id,
            active_skill_probe=state.probe,
            active_skill_setter=state.setter,
        )
        out = await tool.ainvoke({"skill_id": str(skill_id)})
        assert "[TOOL ERROR]" in out
        assert "replace" in out
        assert "wake" in out
        assert state.active is None

    async def test_a_tool_call_skill_is_not_activated_and_says_what_to_do(self) -> None:
        """A skill that is one tool call has no steps; activating it would change nothing."""
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=user_id, body=None)
        coll.rows[(agent_id, skill_id)]["tool"] = "threetears.current_time"
        state = _ActiveState()
        [tool] = load_skill_invoke_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            invocations_collection=FakeInvocationsCollection(),
            conversation_id_resolver=_new_uuid,
            active_skill_probe=state.probe,
            active_skill_setter=state.setter,
        )
        out = await tool.ainvoke({"skill_id": str(skill_id)})
        assert "[TOOL ERROR]" in out
        assert "threetears.current_time" in out and "wake" in out
        assert state.active is None

    async def test_disabled_rejected(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        conv_id = _new_uuid()
        coll = FakeSkillsCollection()
        inv = FakeInvocationsCollection(coll)
        skill_id = await _seed_skill(
            coll,
            agent_id=agent_id,
            user_id=user_id,
            enabled=False,
        )
        state = _ActiveState()
        [tool] = load_skill_invoke_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            invocations_collection=inv,
            conversation_id_resolver=lambda: conv_id,
            active_skill_probe=state.probe,
            active_skill_setter=state.setter,
        )
        out = await tool.ainvoke({"skill_id": str(skill_id)})
        assert "[TOOL ERROR]" in out
        assert "disabled" in out
        assert state.active is None

    async def test_no_conversation_id_rejected(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        inv = FakeInvocationsCollection(coll)
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=user_id)
        state = _ActiveState()
        [tool] = load_skill_invoke_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            invocations_collection=inv,
            conversation_id_resolver=lambda: None,
            active_skill_probe=state.probe,
            active_skill_setter=state.setter,
        )
        out = await tool.ainvoke({"skill_id": str(skill_id)})
        assert "[TOOL ERROR]" in out
        assert "conversation_id_resolver" in out
        assert state.active is None

    async def test_setter_failure_leaves_no_invocation_row(self) -> None:
        """Setter-first ordering: if the setter raises, NO invocation row persists.

        The previous order (persist-then-setter) left a row in the DB
        when the setter raised, with the in-process state unset --
        the next skill_invoke this turn would pass the probe and
        record a second row (first-invoke-wins violated at the row
        count). Reversing to setter-first means a setter raise
        short-circuits before the persist.
        """
        agent_id = _new_uuid()
        user_id = _new_uuid()
        conv_id = _new_uuid()
        coll = FakeSkillsCollection()
        inv = FakeInvocationsCollection(coll)
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=user_id)

        def boom(_: UUID) -> None:
            raise RuntimeError("setter exploded")

        [tool] = load_skill_invoke_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            invocations_collection=inv,
            conversation_id_resolver=lambda: conv_id,
            active_skill_probe=lambda: None,
            active_skill_setter=boom,
        )
        out = await tool.ainvoke({"skill_id": str(skill_id)})
        assert "[TOOL ERROR]" in out
        assert "state setter failed" in out
        # No invocation row persisted -- this is the load-bearing
        # assertion for the setter-first ordering fix.
        assert inv.latest() is None
        assert len(inv.rows) == 0


class TestSkillReportOutcome:
    async def test_happy_path_success(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        conv_id = _new_uuid()
        coll = FakeSkillsCollection()
        inv = FakeInvocationsCollection(coll)
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=user_id)
        state = _ActiveState()
        [invoke_tool] = load_skill_invoke_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            invocations_collection=inv,
            conversation_id_resolver=lambda: conv_id,
            active_skill_probe=state.probe,
            active_skill_setter=state.setter,
        )
        await invoke_tool.ainvoke({"skill_id": str(skill_id)})

        [tool] = load_skill_report_outcome_tool(
            agent_id=agent_id,
            conversation_id_resolver=lambda: conv_id,
            active_skill_probe=state.probe,
            invocations_collection=inv,
            skills_collection=coll,
        )
        out = await tool.ainvoke({"outcome": "success"})
        assert f"[skill:{skill_id}]" in out
        assert "success" in out
        latest = inv.latest()
        assert latest is not None
        assert latest["outcome"] == "success"
        assert latest["outcome_source"] == "agent_tool"
        assert coll.rows[(agent_id, skill_id)]["success_count"] == 1
        assert coll.rows[(agent_id, skill_id)]["failure_count"] == 0

    async def test_happy_path_failure_with_notes(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        conv_id = _new_uuid()
        coll = FakeSkillsCollection()
        inv = FakeInvocationsCollection(coll)
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=user_id)
        state = _ActiveState()
        [invoke_tool] = load_skill_invoke_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            invocations_collection=inv,
            conversation_id_resolver=lambda: conv_id,
            active_skill_probe=state.probe,
            active_skill_setter=state.setter,
        )
        await invoke_tool.ainvoke({"skill_id": str(skill_id)})

        [tool] = load_skill_report_outcome_tool(
            agent_id=agent_id,
            conversation_id_resolver=lambda: conv_id,
            active_skill_probe=state.probe,
            invocations_collection=inv,
            skills_collection=coll,
        )
        out = await tool.ainvoke({"outcome": "failure", "notes": "target host unreachable"})
        assert "failure" in out
        assert coll.rows[(agent_id, skill_id)]["failure_count"] == 1
        assert coll.rows[(agent_id, skill_id)]["success_count"] == 0
        # the outcome's note is kept in its own column; ``notes`` keeps the (absent) invoke reason
        latest = inv.latest()
        assert latest is not None
        assert latest["outcome_notes"] == "target host unreachable"
        assert latest["notes"] is None

    async def test_no_marker_leak_in_output(self) -> None:
        """The whole point of a tool over a text marker: no [SUCCESS]/[FAILED] leaks."""
        agent_id = _new_uuid()
        user_id = _new_uuid()
        conv_id = _new_uuid()
        coll = FakeSkillsCollection()
        inv = FakeInvocationsCollection(coll)
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=user_id)
        state = _ActiveState()
        [invoke_tool] = load_skill_invoke_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            invocations_collection=inv,
            conversation_id_resolver=lambda: conv_id,
            active_skill_probe=state.probe,
            active_skill_setter=state.setter,
        )
        await invoke_tool.ainvoke({"skill_id": str(skill_id)})
        [tool] = load_skill_report_outcome_tool(
            agent_id=agent_id,
            conversation_id_resolver=lambda: conv_id,
            active_skill_probe=state.probe,
            invocations_collection=inv,
            skills_collection=coll,
        )
        out = await tool.ainvoke({"outcome": "success"})
        assert "[SUCCESS]" not in out
        assert "[FAILED]" not in out

    async def test_no_active_skill_rejected(self) -> None:
        agent_id = _new_uuid()
        conv_id = _new_uuid()
        coll = FakeSkillsCollection()
        inv = FakeInvocationsCollection(coll)
        [tool] = load_skill_report_outcome_tool(
            agent_id=agent_id,
            conversation_id_resolver=lambda: conv_id,
            active_skill_probe=lambda: None,
            invocations_collection=inv,
            skills_collection=coll,
        )
        out = await tool.ainvoke({"outcome": "success"})
        assert "[TOOL ERROR]" in out
        assert "no skill is active" in out

    async def test_no_conversation_id_rejected(self) -> None:
        agent_id = _new_uuid()
        active_skill_id = _new_uuid()
        coll = FakeSkillsCollection()
        inv = FakeInvocationsCollection(coll)
        [tool] = load_skill_report_outcome_tool(
            agent_id=agent_id,
            conversation_id_resolver=lambda: None,
            active_skill_probe=lambda: active_skill_id,
            invocations_collection=inv,
            skills_collection=coll,
        )
        out = await tool.ainvoke({"outcome": "success"})
        assert "[TOOL ERROR]" in out
        assert "conversation_id_resolver" in out

    async def test_no_matching_invocation_rejected(self) -> None:
        """The active-skill probe says a skill is active, but no invocation row
        for it exists in this conversation (e.g. a wake-attach path that never
        recorded one) -- the tool must not attribute the outcome to the wrong row.
        """
        agent_id = _new_uuid()
        conv_id = _new_uuid()
        active_skill_id = _new_uuid()
        coll = FakeSkillsCollection()
        inv = FakeInvocationsCollection(coll)
        [tool] = load_skill_report_outcome_tool(
            agent_id=agent_id,
            conversation_id_resolver=lambda: conv_id,
            active_skill_probe=lambda: active_skill_id,
            invocations_collection=inv,
            skills_collection=coll,
        )
        out = await tool.ainvoke({"outcome": "success"})
        assert "[TOOL ERROR]" in out
        assert "no active invocation found" in out


# --- skill_introspect ---


class TestSkillIntrospect:
    async def test_prose_skill_by_uuid(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=user_id)
        reg = FakeRegistry()
        [tool] = load_skill_introspect_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
        )
        out = await tool.ainvoke({"name_or_id": str(skill_id)})
        assert f"[skill:{skill_id}]" in out
        assert "kind: prose" in out
        # minimal-token shape: NO use_count etc
        assert "use_count" not in out

    async def test_prose_skill_by_name(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        await _seed_skill(coll, agent_id=agent_id, user_id=user_id, name="manual-deploy")
        reg = FakeRegistry()
        [tool] = load_skill_introspect_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
        )
        out = await tool.ainvoke({"name_or_id": "manual-deploy"})
        assert "kind: prose" in out

    async def test_prose_body_is_shown_whole_so_it_round_trips_through_update(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        body = "Check the queue.\n\nThen deploy:\n    make deploy\n  and watch it."
        await _seed_skill(coll, agent_id=agent_id, user_id=user_id, name="manual-deploy", body=body)
        [tool] = load_skill_introspect_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=FakeRegistry(),
        )
        out = await tool.ainvoke({"name_or_id": "manual-deploy"})
        shown = "  Check the queue.\n\n  Then deploy:\n      make deploy\n    and watch it."
        assert shown in out
        assert "\n".join(line.removeprefix("  ") for line in shown.splitlines()) == body

    async def test_tool_skill_via_registry(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        reg = FakeRegistry(
            introspect_payloads={
                "loki.query": SkillToolIntrospect(
                    mcp_name="loki.query",
                    summary="Query Loki logs by container + time range",
                    args={
                        "container": "str  # container name",
                        "query": "str  # LogQL",
                    },
                    example={"container": "api", "query": 'level="ERROR"'},
                )
            }
        )
        [tool] = load_skill_introspect_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
        )
        out = await tool.ainvoke({"name_or_id": "loki.query"})
        assert "kind: tool" in out
        assert "Query Loki logs" in out
        assert "container:" in out
        assert "example:" in out

    async def test_prose_wins_on_name_collision(self) -> None:
        """Per Implementation note 7: prose-skill takes precedence."""
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        await _seed_skill(coll, agent_id=agent_id, user_id=user_id, name="loki.query")
        reg = FakeRegistry(
            introspect_payloads={
                "loki.query": SkillToolIntrospect(
                    mcp_name="loki.query",
                    summary="tool variant",
                    args={},
                    example={},
                )
            }
        )
        [tool] = load_skill_introspect_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
        )
        out = await tool.ainvoke({"name_or_id": "loki.query"})
        assert "kind: prose" in out
        assert "tool variant" not in out

    async def test_not_found(self) -> None:
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = FakeSkillsCollection()
        reg = FakeRegistry()
        [tool] = load_skill_introspect_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
        )
        out = await tool.ainvoke({"name_or_id": "ghost"})
        assert "[TOOL ERROR]" in out
        assert "no skill or tool" in out

    async def test_a_failed_lookup_is_reported_as_a_failure_not_as_no_such_skill(self) -> None:
        """failure injection: both lookups raise; the model must not be told the skill does not exist."""
        agent_id = _new_uuid()
        user_id = _new_uuid()
        coll = _DownSkills()
        reg = _DownRegistry()
        [tool] = load_skill_introspect_tool(
            agent_id=agent_id,
            user_id=user_id,
            skills_collection=coll,
            registry=reg,
        )
        out = await tool.ainvoke({"name_or_id": "real-skill"})
        assert "[TOOL ERROR]" in out
        assert "could not look up" in out and "ConnectionError" in out
        assert "no skill or tool" not in out
        assert "hunter2" not in out, "the exception message reached the model"


#: a database error whose text holds a credential, which must never reach the model
_DOWN = "pg: password=hunter2"


class _DownSkills(FakeSkillsCollection):
    """skills whose name lookup fails: the database is down."""

    async def find_by_name_for_user(self, agent_id: UUID, user_id: UUID, name: str) -> AgentSkillEntity | None:
        raise ConnectionError(_DOWN)


class _DownRegistry(FakeRegistry):
    """a registry whose reads fail: its database is down."""

    async def list_skill_eligible_tools(self, *, actor_user_id: UUID, actor_agent_id: UUID) -> list[SkillEligibleTool]:
        raise ConnectionError(_DOWN)

    async def get_tool_introspect(
        self, *, actor_user_id: UUID, actor_agent_id: UUID, mcp_name: str
    ) -> SkillToolIntrospect | None:
        raise ConnectionError(_DOWN)


class TestAgentFacingTextCarriesTheTypeNotTheMessage:
    async def test_a_failed_tool_list_names_the_type_and_keeps_the_message_out(self) -> None:
        """failure injection: the registry's database is down and its error text holds a credential."""
        reg = _DownRegistry()
        [tool] = load_skill_list_tool(
            agent_id=_new_uuid(), user_id=_new_uuid(), skills_collection=FakeSkillsCollection(), registry=reg
        )
        out = await tool.ainvoke({})
        assert "[TOOL ERROR]" in out and "tool list failed (ConnectionError)" in out
        assert "hunter2" not in out


# --- a skill that is one tool call ---


def _tool_factories(
    coll: FakeSkillsCollection,
    reg: FakeRegistry,
    *,
    agent_id: UUID,
    user_id: UUID,
) -> tuple[Any, Any, Any]:
    """Return the create, update and get tools bound to one actor."""
    [create] = load_skill_create_tool(
        agent_id=agent_id, user_id=user_id, skills_collection=coll, registry=reg, offer_tool_skills=True
    )
    [update] = load_skill_update_tool(
        agent_id=agent_id, user_id=user_id, skills_collection=coll, registry=reg, offer_tool_skills=True
    )
    [get] = load_skill_get_tool(agent_id=agent_id, user_id=user_id, skills_collection=coll)
    return create, update, get


class TestToolCallSkill:
    """``skill_create`` / ``skill_update`` write ``tool`` + ``arguments`` and refuse a row that is both kinds."""

    async def test_create_tool_only_skill(self) -> None:
        agent_id, user_id = _new_uuid(), _new_uuid()
        coll = FakeSkillsCollection()
        create, _, get = _tool_factories(
            coll, FakeRegistry(permitted_tools={"loki.query"}), agent_id=agent_id, user_id=user_id
        )
        out = await create.ainvoke(
            {"name": "errors", "summary": "last hour's errors", "tool": "loki.query", "arguments": {"q": "error"}}
        )
        assert out.startswith("[skill:")
        [row] = coll.rows.values()
        assert row["body"] is None
        assert row["tool"] == "loki.query"
        assert row["arguments"] == {"q": "error"}
        shown = await get.ainvoke({"skill_id": str(row["skill_id"])})
        assert "tool: loki.query" in shown
        assert 'arguments: {"q": "error"}' in shown

    async def test_create_with_body_and_tool_refused(self) -> None:
        agent_id, user_id = _new_uuid(), _new_uuid()
        coll = FakeSkillsCollection()
        create, _, _ = _tool_factories(
            coll, FakeRegistry(permitted_tools={"loki.query"}), agent_id=agent_id, user_id=user_id
        )
        with pytest.raises(ValidationError, match="body and tool were given together. Give body or tool, never both."):
            await create.ainvoke({"name": "both", "summary": "s", "body": "steps", "tool": "loki.query"})
        assert coll.rows == {}

    async def test_create_arguments_without_tool_refused(self) -> None:
        agent_id, user_id = _new_uuid(), _new_uuid()
        coll = FakeSkillsCollection()
        create, _, _ = _tool_factories(coll, FakeRegistry(), agent_id=agent_id, user_id=user_id)
        with pytest.raises(ValidationError, match="arguments was given without tool. Give tool with arguments."):
            await create.ainvoke({"name": "orphan", "summary": "s", "body": "steps", "arguments": {"q": 1}})
        assert coll.rows == {}

    async def test_create_tool_needs_acl(self) -> None:
        agent_id, user_id = _new_uuid(), _new_uuid()
        coll = FakeSkillsCollection()
        reg = FakeRegistry()  # nothing permitted
        create, _, _ = _tool_factories(coll, reg, agent_id=agent_id, user_id=user_id)
        out = await create.ainvoke({"name": "denied", "summary": "s", "tool": "mcp.shell"})
        assert "[TOOL ERROR]" in out
        assert "tool entry 'mcp.shell' not authorized" in out
        assert reg.acl_calls == [(user_id, agent_id, "mcp.shell")]
        assert coll.rows == {}

    async def test_create_oversized_arguments_refused(self) -> None:
        agent_id, user_id = _new_uuid(), _new_uuid()
        coll = FakeSkillsCollection()
        create, _, _ = _tool_factories(
            coll, FakeRegistry(permitted_tools={"loki.query"}), agent_id=agent_id, user_id=user_id
        )
        out = await create.ainvoke(
            {"name": "big", "summary": "s", "tool": "loki.query", "arguments": {"q": "x" * (33 * 1024)}}
        )
        assert "arguments exceed 32 KB cap" in out
        assert coll.rows == {}

    async def test_update_adding_tool_to_body_skill_refused(self) -> None:
        agent_id, user_id = _new_uuid(), _new_uuid()
        coll = FakeSkillsCollection()
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=user_id)
        _, update, _ = _tool_factories(
            coll, FakeRegistry(permitted_tools={"loki.query"}), agent_id=agent_id, user_id=user_id
        )
        out = await update.ainvoke({"skill_id": str(skill_id), "tool": "loki.query"})
        assert "not both" in out
        # and it says how to switch, since the agent came to make one
        assert 'give body as "" with the tool' in out
        assert coll.rows[(agent_id, skill_id)]["body"] == "do the thing"
        assert coll.rows[(agent_id, skill_id)].get("tool") is None

    async def test_update_turns_body_skill_into_tool_skill(self) -> None:
        agent_id, user_id = _new_uuid(), _new_uuid()
        coll = FakeSkillsCollection()
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=user_id)
        _, update, _ = _tool_factories(
            coll, FakeRegistry(permitted_tools={"loki.query"}), agent_id=agent_id, user_id=user_id
        )
        out = await update.ainvoke(
            {"skill_id": str(skill_id), "body": "", "tool": "loki.query", "arguments": {"q": "warn"}}
        )
        assert "[TOOL ERROR]" not in out
        row = coll.rows[(agent_id, skill_id)]
        assert (row["body"], row["tool"], row["arguments"]) == (None, "loki.query", {"q": "warn"})

    async def test_update_empty_tool_removes_tool_and_arguments(self) -> None:
        agent_id, user_id = _new_uuid(), _new_uuid()
        coll = FakeSkillsCollection()
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=user_id, body=None)
        coll.rows[(agent_id, skill_id)].update({"tool": "loki.query", "arguments": {"q": "x"}})
        _, update, _ = _tool_factories(coll, FakeRegistry(), agent_id=agent_id, user_id=user_id)
        out = await update.ainvoke({"skill_id": str(skill_id), "tool": "", "body": "now steps"})
        assert "[TOOL ERROR]" not in out
        row = coll.rows[(agent_id, skill_id)]
        assert (row["body"], row["tool"], row["arguments"]) == ("now steps", None, None)

    async def test_update_arguments_keep_existing_tool(self) -> None:
        agent_id, user_id = _new_uuid(), _new_uuid()
        coll = FakeSkillsCollection()
        skill_id = await _seed_skill(coll, agent_id=agent_id, user_id=user_id, body=None)
        coll.rows[(agent_id, skill_id)].update({"tool": "loki.query", "arguments": {"q": "x"}})
        reg = FakeRegistry()
        _, update, _ = _tool_factories(coll, reg, agent_id=agent_id, user_id=user_id)
        out = await update.ainvoke({"skill_id": str(skill_id), "arguments": {"q": "y"}})
        assert "[TOOL ERROR]" not in out
        row = coll.rows[(agent_id, skill_id)]
        assert (row["tool"], row["arguments"]) == ("loki.query", {"q": "y"})
        # the tool did not change, so its grant is not asked again.
        assert reg.acl_calls == []


class TestToolSkillsAreOfferedOnlyWhenTheyCanRun:
    """Without ``offer_tool_skills`` the agent never sees ``tool`` / ``arguments``, and passing them is refused."""

    async def test_the_fields_are_not_in_the_schema_by_default(self) -> None:
        agent_id, user_id = _new_uuid(), _new_uuid()
        coll = FakeSkillsCollection()
        reg = FakeRegistry(permitted_tools={"loki.query"})
        [create] = load_skill_create_tool(agent_id=agent_id, user_id=user_id, skills_collection=coll, registry=reg)
        [update] = load_skill_update_tool(agent_id=agent_id, user_id=user_id, skills_collection=coll, registry=reg)
        for tool_obj in (create, update):
            fields = tool_obj.args_schema.model_fields  # type: ignore[union-attr]
            assert "tool" not in fields and "arguments" not in fields
            assert "tool call" not in tool_obj.description

    async def test_a_tool_skill_passed_anyway_is_refused_and_nothing_is_written(self) -> None:
        agent_id, user_id = _new_uuid(), _new_uuid()
        coll = FakeSkillsCollection()
        reg = FakeRegistry(permitted_tools={"loki.query"})
        [create] = load_skill_create_tool(agent_id=agent_id, user_id=user_id, skills_collection=coll, registry=reg)
        # the coroutine itself, past the schema that no longer offers ``tool``
        assert isinstance(create, StructuredTool) and create.coroutine is not None
        out = await create.coroutine(name="errors", summary="s", tool="loki.query", arguments={"q": "error"})
        assert out == f"[TOOL ERROR] skill_create: {TOOL_SKILLS_NOT_OFFERED}"
        assert coll.rows == {}
