"""the evaluator's reads take every row however many there are, a page at a time under the L3 rail's row cap.

An agent pod and the registry read L3 through the NATS proxy, whose answers stop at
:data:`~threetears.core.backends.protocol.L3_RAIL_ROW_CAP` rows; an answer it cut is refused
(:class:`~threetears.core.backends.protocol.L3AnswerCutError`), never taken as every row. A caller's groups holding more
grants than that were read in one statement, cut and refused, and every tool call of that caller was denied (3tears
0.95.0, cobalt prod 2026-11-30: "authorization for tool enr.cache_index could not be decided ... L3AnswerCutError").
Each read here runs against a store that answers a keyed page as a database does and cuts any answer past the cap
as the rail does.
"""

from __future__ import annotations

import re
from itertools import count
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from threetears.agent.acl import (
    AclCache,
    CollectionGrantLoader,
    EvaluationContext,
    GroupMembership,
    GroupMemberCollection,
    MemberType,
    Namespace,
    Role,
    RoleAssignmentCollection,
    evaluate_decision,
)
from threetears.core.backends.protocol import L3_RAIL_ROW_CAP, L3AnswerCutError

from .collection_support import make_collection
from .fake_loaders import FakeStore

#: ids drawn from a counter, spread over the uuid space (a multiplier coprime to 2**128), never from entropy
_IDS = count(1)


def uuid4() -> UUID:
    """the next test id: distinct, and spread so the order of the ids is not the order they were drawn in."""
    return UUID(int=(next(_IDS) * 0x9E3779B97F4A7C15F39CC0605CEDC835) % (1 << 128))


#: more grants than one answer of the rail holds, over a few groups, one of them alone past the cap
_GRANTS = 2 * L3_RAIL_ROW_CAP + 500


class _Rail:
    """an L3 behind the NATS proxy: answers a keyed read of ``table`` from ``rows`` as PostgreSQL would (its pins, the
    page past its last row, its order, its ``LIMIT``), and refuses any answer past the rail's cap as the proxy does."""

    def __init__(self, table: str, rows: list[dict[str, Any]], pins: dict[str, str], order: tuple[str, ...]) -> None:
        self.table = table
        self.rows = rows
        #: each pinned column, its placeholder's position in the statement's parameters
        self.pins = pins
        self.order = order
        self.answered: list[int] = []

    async def answers_from_yugabyte(self) -> bool:
        return False

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        assert f'FROM "{self.table}" AS t' in sql, sql
        matched = list(self.rows)
        for column, how in self.pins.items():
            found = re.search(rf't\."{column}" (= ANY\(\$(\d+)|= \$(\d+))', sql)
            assert found is not None, (column, sql)
            value = params[int(found.group(2) or found.group(3)) - 1]
            values = {str(v) for v in value} if how == "set" else {str(value)}
            matched = [row for row in matched if str(row[column]) in values]
        past = re.search(r"\(([^()]*)\) > \(([^()]*)\)", sql)
        key = lambda row: tuple(str(row[column]) for column in self.order)  # noqa: E731
        if past is not None:
            places = [int(n) for n in re.findall(r"\$(\d+)", past.group(2))]
            bound = tuple(str(params[n - 1]) for n in places)
            matched = [row for row in matched if key(row) > bound]
        matched.sort(key=key)
        limit = re.search(r"LIMIT (\d+)$", sql)
        if limit is not None:
            matched = matched[: int(limit.group(1))]
        if len(matched) > L3_RAIL_ROW_CAP:
            raise L3AnswerCutError(f"the L3 rail cut the answer at {L3_RAIL_ROW_CAP} rows", rows=L3_RAIL_ROW_CAP)
        self.answered.append(len(matched))
        return matched


def _grant(group_id: UUID, role_id: UUID, namespace_id: UUID) -> dict[str, Any]:
    return {
        "row_scope": "customer",
        "assignment_id": uuid4(),
        "role_id": role_id,
        "group_id": group_id,
        "scope_type": "namespace",
        "scope_namespace_id": namespace_id,
        "scope_namespace_type": None,
        "scope_customer_id": None,
        "scope_namespace_name": None,
    }


def _grants(groups: list[UUID], role_id: UUID) -> list[dict[str, Any]]:
    # the first group alone holds more than the cap; the rest share what is left
    rows = [_grant(groups[0], role_id, uuid4()) for _ in range(L3_RAIL_ROW_CAP + 200)]
    rows += [_grant(groups[1 + n % (len(groups) - 1)], role_id, uuid4()) for n in range(_GRANTS - len(rows))]
    return rows


def _assignments(rows: list[dict[str, Any]]) -> tuple[RoleAssignmentCollection, _Rail]:
    rail = _Rail("role_assignments", rows, {"group_id": "set"}, ("group_id", "scope_type", "assignment_id"))
    return make_collection(RoleAssignmentCollection, l3_pool=rail), rail


class TestAGroupSetsGrants:
    @pytest.mark.asyncio
    async def test_every_grant_is_read_past_the_cap(self) -> None:
        """Flips if a group set's grants are read in one statement (the rail cuts it and the read is refused), or a
        page loses or repeats a grant."""
        groups = [uuid4() for _ in range(4)]
        rows = _grants(groups, uuid4())
        assignments, rail = _assignments(rows)

        loaded = await assignments.load_for_groups(groups)

        assert sorted(str(grant.id) for grant in loaded) == sorted(str(row["assignment_id"]) for row in rows)
        assert len(rail.answered) > 1
        assert max(rail.answered) < L3_RAIL_ROW_CAP


class TestTheAuthorizerDecides:
    @pytest.mark.asyncio
    async def test_a_caller_whose_groups_hold_more_grants_than_the_cap_is_allowed(self) -> None:
        """Flips if a caller whose groups hold more grants than one answer of the rail is not decided: the grant that
        allows the call is read past the first page, and the evaluator answers from it."""
        customer, user = uuid4(), uuid4()
        groups = [uuid4() for _ in range(3)]
        namespace = Namespace(
            id=uuid4(), customer_id=customer, namespace_type="tool", owner_agent_id=None, owner_namespace=None
        )
        other_role = Role(id=uuid4(), name="Other", permissions={"tool": frozenset({"read"})}, is_built_in=True)
        caller_role = Role(id=uuid4(), name="Caller", permissions={"tool": frozenset({"call"})}, is_built_in=True)
        rows = _grants(groups, other_role.id)
        # the one grant on this namespace sorts last of every grant the groups hold: read only past the first pages
        last = max(groups, key=str)
        rows.append({**_grant(last, caller_role.id, namespace.id), "assignment_id": UUID(int=(1 << 128) - 1)})
        assignments, _rail = _assignments(rows)
        memberships = FakeStore()
        for group in groups:
            memberships.add_membership(GroupMembership(group, MemberType.USER, user, customer))
        roles = MagicMock()
        roles.get_many = AsyncMock(return_value=[other_role, caller_role])
        named = MagicMock()
        named.get_many = AsyncMock(
            return_value=[SimpleNamespace(id=group, name=str(group), customer_id=customer) for group in groups]
        )
        cache = AclCache(
            membership_loader=memberships,
            grant_loader=CollectionGrantLoader(
                assignment_collection=assignments, role_collection=roles, group_collection=named
            ),
        )

        allowed = await evaluate_decision(
            EvaluationContext(namespace=namespace, action="call", user_id=user), cache=cache
        )

        assert allowed is True


class TestAGroupLevelsMemberships:
    @pytest.mark.asyncio
    async def test_every_membership_naming_a_level_is_read_past_the_cap(self) -> None:
        """Flips if the memberships naming a level of child groups (the evaluator's parent walk) are read in one
        statement, which the rail cuts once they pass its cap."""
        children = [uuid4() for _ in range(3)]
        rows = [
            {
                "id": uuid4(),
                "group_id": uuid4(),
                "member_type": "group",
                "member_id": children[n % len(children)],
                "customer_id": None,
            }
            for n in range(_GRANTS)
        ]
        rail = _Rail("group_members", rows, {"member_type": "one", "member_id": "set"}, ("member_id", "group_id", "id"))
        members = make_collection(GroupMemberCollection, l3_pool=rail)

        loaded = await members.load_for_groups(children)

        assert sorted(str(row.group_id) for row in loaded) == sorted(str(row["group_id"]) for row in rows)
        assert max(rail.answered) < L3_RAIL_ROW_CAP

    @pytest.mark.asyncio
    async def test_every_member_of_a_set_of_groups_is_read_past_the_cap(self) -> None:
        """Flips if a set of groups' members are read in one statement, which the rail cuts past its cap."""
        groups = [uuid4() for _ in range(2)]
        rows = [
            {
                "id": uuid4(),
                "group_id": groups[n % len(groups)],
                "member_type": "user",
                "member_id": uuid4(),
                "customer_id": None,
            }
            for n in range(_GRANTS)
        ]
        rail = _Rail("group_members", rows, {"group_id": "set"}, ("group_id", "id"))
        members = make_collection(GroupMemberCollection, l3_pool=rail)

        loaded = await members.members_of_groups(groups)

        assert sorted(str(row.member_id) for row in loaded) == sorted(str(row["member_id"]) for row in rows)
        assert max(rail.answered) < L3_RAIL_ROW_CAP
