"""each group's grants are read once and cached whole: a tool check on another namespace reads nothing again.

The shape it exists for (cobalt prod 2026-11-30): a person reaching 65 groups through ``reports-bundle:14th``,
~1,120 grants. Each group's grants were read per (group, namespace) pair the cache lacked, so each of ~18 report tools'
first check per process re-read every grant of the whole group set (paged under the L3 rail's cap). Cached per group,
whole, the first check reads each group once and every later check, on any namespace, by any caller sharing the
groups, reads none; a change to one group's grants re-reads that group alone.
"""

from __future__ import annotations

from uuid import UUID, uuid4

from threetears.agent.acl import evaluate_decision
from threetears.agent.acl.access_shapes import AccessShape, access_footprint
from threetears.agent.acl.types import (
    EvaluationContext,
    Group,
    GroupMembership,
    MemberType,
    Namespace,
    Role,
    RoleAssignment,
    ScopeType,
)

from .fake_loaders import FakeBatchingStore, make_cache


class _CountingHeldStore(FakeBatchingStore):
    """a held-assignments store recording every grant-side statement and the groups each one names."""

    def __init__(self) -> None:
        super().__init__()
        self.held_reads: list[tuple[UUID, ...]] = []
        self.role_reads = 0
        self.group_reads = 0

    async def load_assignments_held_by_groups(self, group_ids: tuple[UUID, ...]) -> tuple[RoleAssignment, ...]:
        self.held_reads.append(group_ids)
        ids = set(group_ids)
        return tuple(a for a in self.assignments if a.group_id in ids)

    async def load_roles(self, role_ids: tuple[UUID, ...]) -> dict[UUID, Role]:
        self.role_reads += 1
        return await super().load_roles(role_ids)

    async def load_groups(self, group_ids: tuple[UUID, ...]) -> dict[UUID, object]:
        self.group_reads += 1
        return await super().load_groups(group_ids)

    def clear(self) -> None:
        self.held_reads.clear()
        self.role_reads = self.group_reads = 0

    @property
    def groups_read(self) -> list[UUID]:
        return [group for read in self.held_reads for group in read]


class _Tenant:
    """a bundle nested in ``states`` state groups, each granting ``tools`` tool namespaces, two people in the bundle."""

    def __init__(self, store: _CountingHeldStore, *, states: int, tools: int) -> None:
        self.customer = uuid4()
        self.alice, self.bob = uuid4(), uuid4()
        self.reader = store.add_role(Role(uuid4(), "Reader", {"tool": frozenset({"tool.call"})}, is_built_in=True))
        self.bundle = store.add_group(Group(uuid4(), "bundle", self.customer)).id
        for person in (self.alice, self.bob):
            store.add_membership(GroupMembership(self.bundle, MemberType.USER, person, self.customer))
        self.tools = [
            Namespace(
                id=uuid4(), customer_id=self.customer, namespace_type="tool", owner_agent_id=None, owner_namespace=None
            )
            for _ in range(tools)
        ]
        self.states: list[UUID] = []
        for s in range(states):
            state = store.add_group(Group(uuid4(), f"state-{s}", self.customer)).id
            self.states.append(state)
            store.add_membership(GroupMembership(state, MemberType.GROUP, self.bundle, self.customer))
            for tool in self.tools:
                store.add_assignment(
                    RoleAssignment(
                        id=uuid4(),
                        role_id=self.reader.id,
                        group_id=state,
                        scope_type=ScopeType.NAMESPACE,
                        scope_namespace_id=tool.id,
                        scope_namespace_type=None,
                        scope_customer_id=None,
                    )
                )
        self.groups = frozenset((self.bundle, *self.states))

    def check(self, person: UUID, tool: Namespace) -> EvaluationContext:
        return EvaluationContext(namespace=tool, action="tool.call", user_id=person)


class TestEachGroupIsReadOnce:
    async def test_a_second_tool_check_by_the_same_caller_reads_nothing(self) -> None:
        store = _CountingHeldStore()
        tenant = _Tenant(store, states=12, tools=4)
        cache = make_cache(store)
        assert await evaluate_decision(tenant.check(tenant.alice, tenant.tools[0]), cache=cache)
        assert sorted(store.groups_read) == sorted(tenant.groups)
        store.clear()
        assert await evaluate_decision(tenant.check(tenant.alice, tenant.tools[1]), cache=cache)
        assert (store.held_reads, store.role_reads, store.group_reads) == ([], 0, 0)

    async def test_a_second_caller_sharing_the_groups_reads_only_its_own(self) -> None:
        store = _CountingHeldStore()
        tenant = _Tenant(store, states=12, tools=4)
        own = store.add_group(Group(uuid4(), "bob-only", tenant.customer)).id
        store.add_membership(GroupMembership(own, MemberType.USER, tenant.bob, tenant.customer))
        cache = make_cache(store)
        assert await evaluate_decision(tenant.check(tenant.alice, tenant.tools[0]), cache=cache)
        store.clear()
        assert await evaluate_decision(tenant.check(tenant.bob, tenant.tools[2]), cache=cache)
        assert store.held_reads == [(own,)]

    async def test_a_second_caller_wholly_sharing_the_groups_reads_nothing(self) -> None:
        store = _CountingHeldStore()
        tenant = _Tenant(store, states=12, tools=4)
        cache = make_cache(store)
        assert await evaluate_decision(tenant.check(tenant.alice, tenant.tools[0]), cache=cache)
        store.clear()
        assert await evaluate_decision(tenant.check(tenant.bob, tenant.tools[3]), cache=cache)
        assert (store.held_reads, store.role_reads, store.group_reads) == ([], 0, 0)

    async def test_a_restart_reads_each_group_once_not_once_a_tool(self) -> None:
        store = _CountingHeldStore()
        tenant = _Tenant(store, states=12, tools=18)
        cache = make_cache(store)  # a new process: an empty cache
        for tool in tenant.tools:
            assert await evaluate_decision(tenant.check(tenant.alice, tool), cache=cache)
        assert len(store.held_reads) == 1
        assert sorted(store.groups_read) == sorted(tenant.groups)
        assert (store.role_reads, store.group_reads) == (1, 1)


class TestEvictionIsPerGroup:
    async def test_one_groups_grant_change_rereads_only_that_group(self) -> None:
        store = _CountingHeldStore()
        tenant = _Tenant(store, states=12, tools=4)
        cache = make_cache(store)
        assert await evaluate_decision(tenant.check(tenant.alice, tenant.tools[0]), cache=cache)
        changed = tenant.states[3]
        store.assignments[:] = [a for a in store.assignments if a.group_id != changed]
        cache.evict_role_assignment_row(changed)
        store.clear()
        assert await evaluate_decision(tenant.check(tenant.alice, tenant.tools[1]), cache=cache)
        assert store.held_reads == [(changed,)]

    async def test_the_change_is_seen(self) -> None:
        store = _CountingHeldStore()
        tenant = _Tenant(store, states=1, tools=2)
        cache = make_cache(store)
        assert await evaluate_decision(tenant.check(tenant.alice, tenant.tools[0]), cache=cache)
        store.assignments[:] = []
        cache.evict_role_assignment_row(tenant.states[0])
        assert not await evaluate_decision(tenant.check(tenant.alice, tenant.tools[1]), cache=cache)

    async def test_a_role_change_rereads_only_the_groups_holding_it(self) -> None:
        store = _CountingHeldStore()
        tenant = _Tenant(store, states=3, tools=2)
        other = store.add_role(Role(uuid4(), "Other", {"tool": frozenset({"read"})}, is_built_in=True))
        holder = store.add_group(Group(uuid4(), "holder", tenant.customer)).id
        store.add_membership(GroupMembership(holder, MemberType.GROUP, tenant.bundle, tenant.customer))
        store.add_assignment(
            RoleAssignment(
                id=uuid4(),
                role_id=other.id,
                group_id=holder,
                scope_type=ScopeType.NAMESPACE,
                scope_namespace_id=tenant.tools[0].id,
                scope_namespace_type=None,
                scope_customer_id=None,
            )
        )
        cache = make_cache(store)
        assert await evaluate_decision(tenant.check(tenant.alice, tenant.tools[0]), cache=cache)
        cache.evict_role_row(other.id)
        store.clear()
        assert await evaluate_decision(tenant.check(tenant.alice, tenant.tools[1]), cache=cache)
        assert store.held_reads == [(holder,)]

    async def test_a_group_row_change_rereads_only_that_group(self) -> None:
        store = _CountingHeldStore()
        tenant = _Tenant(store, states=6, tools=2)
        cache = make_cache(store)
        assert await evaluate_decision(tenant.check(tenant.alice, tenant.tools[0]), cache=cache)
        cache.evict_group_row(tenant.states[2])
        store.clear()
        assert await evaluate_decision(tenant.check(tenant.alice, tenant.tools[1]), cache=cache)
        assert store.held_reads == [(tenant.states[2],)]


class TestTheFootprintReadsThroughTheSameCache:
    async def test_a_footprint_after_a_check_reads_no_grants(self) -> None:
        store = _CountingHeldStore()
        tenant = _Tenant(store, states=6, tools=2)
        cache = make_cache(store)
        assert await evaluate_decision(tenant.check(tenant.alice, tenant.tools[0]), cache=cache)
        store.clear()
        shape = AccessShape.of(await store.load_for_user(tenant.alice))
        footprint = await access_footprint(cache, shape=shape, agent_ids=())
        assert footprint.roles == frozenset({tenant.reader.id})
        assert store.held_reads == []


class TestTheFenceGuardsTheGroupsGrants:
    async def test_an_eviction_during_the_read_keeps_every_group_out_and_still_answers(self) -> None:
        store = _CountingHeldStore()
        tenant = _Tenant(store, states=3, tools=2)
        cache = make_cache(store)
        read = store.load_assignments_held_by_groups

        async def read_then_evicted(group_ids: tuple[UUID, ...]) -> tuple[RoleAssignment, ...]:
            rows = await read(group_ids)
            cache.evict_role_assignment_row(group_ids[0])
            return rows

        store.load_assignments_held_by_groups = read_then_evicted  # type: ignore[method-assign]
        assert await evaluate_decision(tenant.check(tenant.alice, tenant.tools[0]), cache=cache)
        assert cache.group_grants_size == 0
