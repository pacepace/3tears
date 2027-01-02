"""the directory's rules, each on a real database: who may do what once a command ran, and who is refused.

The rules are ``docs/agent-messaging-design.md``'s, sections 6.1 and 6.3.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest

from threetears.agent.audit import AuditEvent
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.testing.tier_parity import live_tier_parity_findings
from threetears.messaging import (
    DirectoryRefused,
    Inbox,
    MessageAction,
    MessageDirectory,
    MessageRole,
    Person,
    Refusal,
    ensure_message_roles,
)
from threetears.messaging.audit import Act, Recording
from threetears.messaging.audit_record import AuditRecord

from .world import ALL, NONE, World

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

_SENDS = frozenset({MessageAction.SEND, MessageAction.ASK_APPROVAL})
_WORKS = frozenset({MessageAction.WORK})


@contextmanager
def refused(why: Refusal) -> Iterator[None]:
    """the block is refused, for that reason.

    :param why: the reason
    :ptype why: Refusal
    :return: nothing
    :rtype: Iterator[None]
    """
    with pytest.raises(DirectoryRefused) as caught:
        yield
    assert caught.value.refusal == why, caught.value


async def _refused_leaving_nothing(world: World, why: Refusal, command: Awaitable[Any]) -> None:
    """a command is refused for that reason, and no row of any table changed.

    :param world: the customer
    :ptype world: World
    :param why: the reason
    :ptype why: Refusal
    :param command: the command
    :ptype command: Awaitable[Any]
    :return: nothing
    :rtype: None
    """
    before = await world.rows()
    with refused(why):
        await command
    assert await world.rows() == before


# ---- what the service sets up


async def test_each_collection_is_the_table_the_migration_builds(world: World) -> None:
    """a column, type, default or key declared differently from the migration's is a finding."""
    t = world.tables
    declared = [type(c) for c in (t.customers, t.spaces, t.names, t.inboxes, t.agents, t.keys, t.claims)]
    async with world.pool.acquire() as conn:
        findings = await live_tier_parity_findings(conn, declared)
    assert not findings, "\n".join(findings)


async def test_a_person_is_in_charge_of_their_space_and_nobody_else_is(world: World) -> None:
    """their managers' group is Manager on the space and what is in it, later inboxes included."""
    later = await world.directory.make_inbox(world.ann, world.ann_space.space_id, "later")
    own = await world.inbox("ann/ann")
    for inbox in (own, later):
        assert await world.may(inbox, world.ann) == ALL
        assert await world.may(inbox, world.bob) == NONE
        assert await world.may(inbox, world.admin) == NONE


async def test_a_person_s_agents_message_each_other_and_later_inboxes(world: World) -> None:
    """the agents' group is Sender on the space, and agent and owner both hold it; an agent works only its own inbox."""
    one = await world.directory.add_agent(world.ann, "one")
    two = await world.directory.add_agent(world.ann, "two")
    later = await world.directory.make_inbox(world.ann, world.ann_space.space_id, "later")
    assert await world.may(await world.inbox("ann/two"), world.ann, one.agent_id) == _SENDS
    assert await world.may(later, world.ann, one.agent_id) == _SENDS
    assert await world.may(await world.inbox("ann/one"), world.ann, one.agent_id) == _SENDS | _WORKS
    assert await world.may(await world.inbox("ann/one"), world.ann, two.agent_id) == _SENDS


async def test_everything_else_is_closed_system_included_both_ways(world: World) -> None:
    """nobody reaches another person's space or ``system``, and a system agent reaches nobody, until let in."""
    mine = await world.directory.add_agent(world.ann, "mine")
    deploy = await world.directory.add_agent(world.admin, "deploy", system=True)
    system_inbox = await world.inbox("system/deploy")
    assert await world.may(await world.inbox("bob/bob"), world.ann, mine.agent_id) == NONE
    assert await world.may(system_inbox, world.ann, mine.agent_id) == NONE
    assert await world.may(system_inbox, world.ann) == NONE
    assert await world.may(await world.inbox("ann/mine"), agent=deploy.agent_id) == NONE
    assert await world.may(system_inbox, agent=deploy.agent_id) == _WORKS


async def test_an_owner_works_their_agent_s_inbox_and_a_system_agent_has_no_owner(world: World) -> None:
    """both sides must hold the right, so the owner is in the workers' group; nobody is for a system agent."""
    mine = await world.directory.add_agent(world.ann, "mine")
    deploy = await world.directory.add_agent(world.admin, "deploy", system=True)
    assert mine.owner_user_id == world.ann.user_id and deploy.owner_user_id is None
    for inbox, members in (
        (await world.inbox("ann/mine"), {mine.agent_id, world.ann.user_id}),
        (await world.inbox("system/deploy"), {deploy.agent_id}),
    ):
        rows = await world.tables.members.members_of_groups([inbox.workers_group_id])
        assert {row.member_id for row in rows} == members


async def test_no_agent_owns_an_inbox_and_every_row_has_the_customer(world: World) -> None:
    """an owning agent would hold every right with no grant; a row with no customer would be anybody's."""
    await world.directory.add_agent(world.ann, "mine")
    customer = world.ann.customer_id
    rows = await world.pool.fetch("SELECT * FROM namespaces WHERE customer_id = $1", customer)
    # a space each for system, root, ann and bob; an inbox each for root, ann, bob and the agent
    assert len(rows) == 8
    assert {(row["namespace_type"], row["owner_agent_id"], row["owner_namespace"]) for row in rows} == {
        ("message", None, None)
    }
    members = await world.pool.fetch(
        "SELECT m.customer_id FROM group_members m JOIN groups g ON g.group_id = m.group_id WHERE g.customer_id = $1",
        customer,
    )
    assert members and {row["customer_id"] for row in members} == {customer}


async def test_setting_a_customer_up_again_changes_nothing(world: World) -> None:
    """a service that starts again never puts somebody else in charge of ``system``."""
    before = await world.rows()
    again = await world.directory.set_up_customer(world.admin.customer_id, {world.bob.user_id: "robert"})
    assert again == world.system and await world.rows() == before
    with pytest.raises(ValueError, match="administrator"):
        await world.directory.set_up_customer(uuid.uuid4(), {})
    for names in (("ann", "ann"), ("system", "ann")):
        with refused(Refusal.NAME_TAKEN):
            await world.directory.set_up_customer(uuid.uuid4(), {uuid.uuid4(): name for name in names})


async def test_nothing_works_before_a_customer_is_set_up(world: World) -> None:
    """a person of a customer with no directory adds themselves to nothing."""
    await _refused_leaving_nothing(
        world, Refusal.NOT_SET_UP, world.directory.add_person(Person(uuid.uuid4(), uuid.uuid4()), "eve")
    )


async def test_a_person_added_again_has_the_space_they_had(world: World) -> None:
    """signing in twice never makes a second space."""
    assert await world.directory.add_person(world.ann, "another") == world.ann_space
    assert await world.directory.inbox_named(world.ann.customer_id, "another/another") is None


async def test_a_role_changed_by_somebody_stops_the_start(world: World) -> None:
    """a Sender that also manages would let everyone let in take over, so the service does not start on one."""
    role_id = world.roles[MessageRole.SENDER]
    async with world.pool.acquire() as conn:
        stored = await conn.fetchval("SELECT permissions FROM roles WHERE role_id = $1", role_id)
        try:
            await conn.execute(
                "UPDATE roles SET permissions = $2 WHERE role_id = $1", role_id, {"message": ["message.manage"]}
            )
            with pytest.raises(RuntimeError, match="MessageSender"):
                await ensure_message_roles(world.tables.roles)
        finally:
            await conn.execute("UPDATE roles SET permissions = $2 WHERE role_id = $1", role_id, stored)


async def test_each_role_allows_what_the_design_s_table_says(world: World) -> None:
    """design section 6.1, row by row. Working an inbox gives no approval, and nobody but a manager manages."""
    ids = await ensure_message_roles(world.tables.roles)
    stored = {role: await world.tables.roles.get(role_id) for role, role_id in ids.items()}
    allowed = {role: entity.permissions for role, entity in stored.items() if entity is not None}
    assert {role: {bucket: set(actions) for bucket, actions in held.items()} for role, held in allowed.items()} == {
        MessageRole.WORKER: {"message": {"message.work"}},
        MessageRole.SENDER: {"message": {"message.send", "message.ask_approval"}},
        MessageRole.APPROVER: {"message": {"message.approve"}},
        MessageRole.READER: {"message": {"message.read"}},
        MessageRole.MANAGER: {
            "message": {
                "message.work",
                "message.send",
                "message.ask_approval",
                "message.approve",
                "message.read",
                "message.manage",
            }
        },
    }


# ---- names


async def test_a_name_is_never_given_twice(world: World) -> None:
    """not while somebody has it, and not after a rename freed it; whose it was may have it back."""
    d, ann, space = world.directory, world.ann, world.ann_space.space_id
    inbox = await d.make_inbox(ann, space, "review")
    await _refused_leaving_nothing(world, Refusal.NAME_TAKEN, d.make_inbox(ann, space, "review"))
    renamed = await d.rename_inbox(ann, inbox.inbox_id, "checks")
    assert renamed.name == "ann/checks"
    await _refused_leaving_nothing(world, Refusal.NAME_TAKEN, d.make_inbox(ann, space, "review"))
    await _refused_leaving_nothing(world, Refusal.NAME_TAKEN, d.add_agent(ann, "review"))
    await _refused_leaving_nothing(world, Refusal.NAME_TAKEN, d.rename_inbox(ann, inbox.inbox_id, "ann"))
    assert await d.inbox_named(ann.customer_id, "ann/review") is None
    assert (await d.rename_inbox(ann, inbox.inbox_id, "review")).name == "ann/review"
    await _refused_leaving_nothing(world, Refusal.NAME_TAKEN, d.add_person(world.someone(), "ann"))


async def test_a_rename_changes_no_right(world: World) -> None:
    """access is matched on ids, so who is let in stays in."""
    inbox = await world.directory.make_inbox(world.ann, world.ann_space.space_id, "review")
    await world.directory.let_in(world.ann, who=world.bob_space.space_id, on=inbox.inbox_id, role=MessageRole.SENDER)
    renamed = await world.directory.rename_inbox(world.ann, inbox.inbox_id, "checks")
    assert renamed.namespace == inbox.namespace
    assert await world.may(renamed, world.bob) == _SENDS


@pytest.mark.parametrize("name", ["", "Ann", "a/b", "-a", "a-", "a b", "é", "a" * 65, "a\n"])
async def test_a_name_that_cannot_be_read_or_typed_is_refused(world: World, name: str) -> None:
    """a slash would put an inbox in another's space; the rest cannot be typed or told apart."""
    await _refused_leaving_nothing(world, Refusal.BAD_NAME, world.directory.add_person(world.someone(), name))
    await _refused_leaving_nothing(
        world, Refusal.BAD_NAME, world.directory.make_inbox(world.ann, world.ann_space.space_id, name)
    )


async def test_system_is_nobody_s_name(world: World) -> None:
    """a person of that name would stand where the administrators' agents do."""
    await _refused_leaving_nothing(world, Refusal.NAME_TAKEN, world.directory.add_person(world.someone(), "system"))


# ---- who may


async def test_every_command_refuses_who_is_not_in_charge(world: World) -> None:
    """Bob, in charge of his own space, changes nothing in Ann's or in ``system``, and a refusal writes nothing."""
    d, bob = world.directory, world.bob
    agent = await d.add_agent(world.ann, "mine")
    target, space = agent.inbox_id, world.ann_space.space_id
    await d.add_worker(world.ann, target, user_id=world.admin.user_id)
    mine = world.bob_space.space_id
    commands: list[Callable[[], Awaitable[Any]]] = [
        lambda: d.make_inbox(bob, space, "x"),
        lambda: d.make_inbox(bob, world.system.space_id, "x"),
        lambda: d.add_agent(bob, "x", system=True),
        lambda: d.rename_inbox(bob, target, "x"),
        lambda: d.add_worker(bob, target, user_id=bob.user_id),
        lambda: d.remove_worker(bob, target, user_id=world.admin.user_id),
        lambda: d.remove_worker(bob, target, agent_id=agent.agent_id),
        lambda: d.let_in(bob, who=mine, on=target, role=MessageRole.SENDER),
        lambda: d.let_in(bob, who=mine, on=space, role=MessageRole.SENDER),
        lambda: d.let_in(bob, who=mine, on=world.system.space_id, role=MessageRole.MANAGER),
        lambda: d.take_out(bob, who=mine, on=target),
        lambda: d.grants_made_by(bob, world.ann.user_id),
        lambda: d.remove_person(bob, world.ann.user_id),
        lambda: d.set_wake_on_request(bob, target, False),
        lambda: d.set_one_agent(bob, target, True),
        lambda: d.set_inbox_paused(bob, target, True),
        lambda: d.set_retired(bob, target),
        lambda: d.set_agent_paused(bob, agent.agent_id, True),
        lambda: d.allow_more_wakes(bob, agent.agent_id),
        lambda: d.take_over_space(bob, space),
    ]
    for command in commands:
        await _refused_leaving_nothing(world, Refusal.NOT_YOURS, command())


async def test_an_id_of_another_customer_is_an_id_of_nobody(world: World, pool: Any) -> None:
    """each command answers another customer's ids as it answers ids that do not exist, and changes neither customer."""
    from .world import open_world

    other = await open_world(pool)
    theirs = await other.directory.add_agent(other.ann, "theirs")
    mine = await world.directory.add_agent(world.ann, "mine")
    d, ann = world.directory, world.ann
    for inbox_id, space_id, agent_id, user_id in (
        (theirs.inbox_id, other.ann_space.space_id, theirs.agent_id, other.ann.user_id),
        tuple(uuid.uuid4() for _ in range(4)),
    ):
        for why, command in (
            (Refusal.NOT_YOURS, d.make_inbox(ann, space_id, "x")),
            (Refusal.NOT_YOURS, d.rename_inbox(ann, inbox_id, "x")),
            (Refusal.NOT_YOURS, d.add_worker(ann, inbox_id, agent_id=mine.agent_id)),
            (Refusal.NOT_YOURS, d.add_worker(ann, mine.inbox_id, agent_id=agent_id)),
            (Refusal.NOBODY, d.add_worker(ann, mine.inbox_id, user_id=user_id)),
            (Refusal.NOT_YOURS, d.remove_worker(ann, inbox_id, user_id=ann.user_id)),
            (Refusal.NOT_YOURS, d.let_in(ann, who=mine.inbox_id, on=inbox_id, role=MessageRole.SENDER)),
            (Refusal.NOBODY, d.let_in(ann, who=space_id, on=mine.inbox_id, role=MessageRole.SENDER)),
            (Refusal.NOBODY, d.take_out(ann, who=space_id, on=mine.inbox_id)),
            (Refusal.NOBODY, d.remove_person(world.admin, user_id)),
        ):
            await _refused_leaving_nothing(world, why, command)
    # the same person, signed in to the other customer, is in charge of nothing there
    abroad = Person(other.ann.customer_id, ann.user_id)
    await _refused_leaving_nothing(world, Refusal.NOT_YOURS, d.make_inbox(abroad, other.ann_space.space_id, "x"))


async def test_an_inbox_s_manager_manages_it_and_not_its_space(world: World) -> None:
    """Bob, made Manager of one inbox, decides who works and reaches that one, and nothing about the space."""
    d, bob = world.directory, world.bob
    inbox = await d.make_inbox(world.ann, world.ann_space.space_id, "shared")
    await d.let_in(world.ann, who=world.bob_space.space_id, on=inbox.inbox_id, role=MessageRole.MANAGER)
    await d.add_worker(bob, inbox.inbox_id, user_id=world.admin.user_id)
    await d.let_in(bob, who=(await world.inbox("root/root")).inbox_id, on=inbox.inbox_id, role=MessageRole.SENDER)
    assert (await d.rename_inbox(bob, inbox.inbox_id, "ours")).name == "ann/ours"
    for command in (
        d.make_inbox(bob, world.ann_space.space_id, "x"),
        d.let_in(bob, who=world.bob_space.space_id, on=world.ann_space.space_id, role=MessageRole.SENDER),
    ):
        await _refused_leaving_nothing(world, Refusal.NOT_YOURS, command)


async def test_managing_every_inbox_there_is_does_not_give_the_space(world: World) -> None:
    """a grant on a space reaches inboxes made later, so being in charge of today's, or of the space's own row, is not
    enough to make one."""
    people = world.bob_space.managers_group_id
    for on in (await world.inbox("ann/ann"), world.ann_space):
        await world.grant(people, MessageRole.MANAGER, on)
    await _refused_leaving_nothing(
        world,
        Refusal.NOT_YOURS,
        world.directory.let_in(
            world.bob, who=world.bob_space.space_id, on=world.ann_space.space_id, role=MessageRole.READER
        ),
    )


async def _custom_role(world: World, *actions: MessageAction) -> uuid.UUID:
    """a role of the customer's own, made by a host.

    :param world: the customer
    :ptype world: World
    :param actions: what it allows
    :ptype actions: MessageAction
    :return: its id
    :rtype: uuid.UUID
    """
    now = datetime.now(UTC)
    role = world.tables.roles.create(
        {
            "role_id": uuid.uuid4(),
            "name": f"custom-{uuid.uuid4().hex[:8]}",
            "description": "",
            "permissions": {"message": [str(action) for action in actions]},
            "is_builtin": False,
            "customer_id": world.admin.customer_id,
            "date_created": now,
            "date_updated": now,
        }
    )
    await world.tables.roles.save_entity(role)
    return uuid.UUID(f"{role.to_dict()['role_id']}")


@pytest.mark.parametrize("whole_space", [False, True])
async def test_nobody_gives_more_than_they_hold(world: World, whole_space: bool) -> None:
    """someone who manages and sends, and does not approve, lets others send and lets nobody approve, work or manage."""
    d, bob = world.directory, world.bob
    inbox = await d.make_inbox(world.ann, world.ann_space.space_id, "shared")
    role_id = await _custom_role(world, MessageAction.MANAGE, *_SENDS)
    async with world.pool.acquire() as conn, CallerTransaction(conn):
        await world.tables.assignments.grant_within(
            conn,
            group_id=world.bob_space.managers_group_id,
            role_id=role_id,
            namespace=(world.ann_space if whole_space else inbox).namespace,
            beneath=whole_space,
        )
    on = world.ann_space.space_id if whole_space else inbox.inbox_id
    root = (await world.inbox("root/root")).space_id
    await d.let_in(bob, who=root, on=on, role=MessageRole.SENDER)
    for role in (MessageRole.APPROVER, MessageRole.READER, MessageRole.MANAGER):
        await _refused_leaving_nothing(world, Refusal.BEYOND_YOURS, d.let_in(bob, who=root, on=on, role=role))
    if whole_space:
        await _refused_leaving_nothing(world, Refusal.BEYOND_YOURS, d.make_inbox(bob, on, "x"))


# ---- who works an inbox


async def test_working_an_inbox_is_working_it_and_no_more(world: World) -> None:
    """whoever helps with an inbox takes and answers its messages, and approves, reads past and manages nothing."""
    inbox = await world.inbox("ann/ann")
    await world.directory.add_worker(world.ann, inbox.inbox_id, user_id=world.bob.user_id)
    assert await world.may(inbox, world.bob) == _WORKS


async def test_another_person_s_agent_takes_both_people(world: World) -> None:
    """Ann cannot add Bob's agent, and Bob cannot until Ann added him; an agent of his then works it with him."""
    d = world.directory
    helper = await d.add_agent(world.bob, "helper")
    inbox = await d.make_inbox(world.ann, world.ann_space.space_id, "shared")
    for caller in (world.ann, world.bob, world.admin):
        await _refused_leaving_nothing(
            world, Refusal.NOT_YOURS, d.add_worker(caller, inbox.inbox_id, agent_id=helper.agent_id)
        )
    await d.add_worker(world.ann, inbox.inbox_id, user_id=world.bob.user_id)
    await _refused_leaving_nothing(
        world, Refusal.NOT_YOURS, d.add_worker(world.ann, inbox.inbox_id, agent_id=helper.agent_id)
    )
    await d.add_worker(world.bob, inbox.inbox_id, agent_id=helper.agent_id)
    assert await world.may(inbox, world.bob, helper.agent_id) == _WORKS
    # and it reaches nothing else of hers
    assert await world.may(await world.inbox("ann/ann"), world.bob, helper.agent_id) == NONE


async def test_only_an_administrator_adds_a_system_agent_to_an_inbox(world: World) -> None:
    """Ann in charge of her inbox cannot; an administrator can once she added them."""
    d = world.directory
    deploy = await d.add_agent(world.admin, "deploy", system=True)
    inbox = await d.make_inbox(world.ann, world.ann_space.space_id, "shared")
    for caller in (world.ann, world.admin):
        await _refused_leaving_nothing(
            world, Refusal.NOT_YOURS, d.add_worker(caller, inbox.inbox_id, agent_id=deploy.agent_id)
        )
    await d.add_worker(world.ann, inbox.inbox_id, user_id=world.admin.user_id)
    await d.add_worker(world.admin, inbox.inbox_id, agent_id=deploy.agent_id)
    assert await world.may(inbox, agent=deploy.agent_id) == _WORKS


async def test_a_person_leaves_with_their_last_agent_unless_added_themselves(world: World) -> None:
    """Ann works an inbox because her agents do, and stops when the last leaves; Bob was added himself, and stays."""
    d, ann, bob = world.directory, world.ann, world.bob
    one, two = await d.add_agent(ann, "one"), await d.add_agent(ann, "two")
    helper = await d.add_agent(bob, "helper")
    inbox = await d.make_inbox(ann, world.ann_space.space_id, "shared")
    await d.add_worker(ann, inbox.inbox_id, agent_id=one.agent_id)
    await d.add_worker(ann, inbox.inbox_id, agent_id=two.agent_id)
    await d.add_worker(ann, inbox.inbox_id, user_id=bob.user_id)
    await d.add_worker(bob, inbox.inbox_id, agent_id=helper.agent_id)

    async def working() -> set[uuid.UUID]:
        return {row.member_id for row in await world.tables.members.members_of_groups([inbox.workers_group_id])}

    await d.remove_worker(ann, inbox.inbox_id, agent_id=one.agent_id)
    assert await working() == {two.agent_id, ann.user_id, bob.user_id, helper.agent_id}
    await d.remove_worker(ann, inbox.inbox_id, agent_id=two.agent_id)
    assert await working() == {bob.user_id, helper.agent_id}
    await d.remove_worker(bob, inbox.inbox_id, agent_id=helper.agent_id)
    assert await working() == {bob.user_id}


async def test_a_person_stays_in_their_own_inbox_when_their_agent_leaves_it(world: World) -> None:
    """it was made for them: what its workers are let in to would go with them, and nobody would have said so."""
    d, ann = world.directory, world.ann
    own = await world.inbox("ann/ann")
    bobs = await world.inbox("bob/bob")
    await d.let_in(world.bob, who=own.inbox_id, on=bobs.inbox_id, role=MessageRole.SENDER)
    helper = await d.add_agent(ann, "helper")
    await d.add_worker(ann, own.inbox_id, agent_id=helper.agent_id)
    await d.remove_worker(ann, own.inbox_id, agent_id=helper.agent_id)
    assert own.people_added == {ann.user_id}
    assert await world.may(bobs, ann) == _SENDS
    assert (await world.inbox("ann/helper")).people_added == frozenset()


async def test_taking_out_an_agent_that_does_not_work_an_inbox_takes_nobody_out(world: World) -> None:
    """Bob works it through one agent. Naming another of his that never did changes nothing."""
    d, bob = world.directory, world.bob
    one, other = await d.add_agent(bob, "one"), await d.add_agent(bob, "other")
    first = await world.inbox("bob/one")
    await d.remove_worker(bob, first.inbox_id, agent_id=one.agent_id)
    await d.add_worker(bob, first.inbox_id, agent_id=one.agent_id)
    working = await world.tables.members.members_of_groups([first.workers_group_id])
    await d.remove_worker(bob, first.inbox_id, agent_id=other.agent_id)
    left = await world.tables.members.members_of_groups([first.workers_group_id])
    assert {row.member_id for row in left} == {row.member_id for row in working} == {one.agent_id, bob.user_id}


async def test_a_person_s_agents_leave_with_them(world: World) -> None:
    """an agent left behind would work the inbox again the day its owner was added back."""
    d, bob = world.directory, world.bob
    helper = await d.add_agent(bob, "helper")
    inbox = await d.make_inbox(world.ann, world.ann_space.space_id, "shared")
    await d.add_worker(world.ann, inbox.inbox_id, user_id=bob.user_id)
    await d.add_worker(bob, inbox.inbox_id, agent_id=helper.agent_id)
    await d.remove_worker(world.ann, inbox.inbox_id, user_id=bob.user_id)
    await d.add_worker(world.ann, inbox.inbox_id, user_id=bob.user_id)
    assert await world.may(inbox, world.bob, helper.agent_id) == NONE
    assert (await world.inbox("ann/shared")).people_added == {bob.user_id}


async def test_anybody_may_stop_working_an_inbox(world: World) -> None:
    """Bob, added by Ann, takes himself out, and only himself."""
    d, bob = world.directory, world.bob
    inbox = await world.inbox("ann/ann")
    await d.add_worker(world.ann, inbox.inbox_id, user_id=bob.user_id)
    await _refused_leaving_nothing(
        world, Refusal.NOT_YOURS, d.remove_worker(bob, inbox.inbox_id, user_id=world.ann.user_id)
    )
    await d.remove_worker(bob, inbox.inbox_id, user_id=bob.user_id)
    assert await world.may(inbox, bob) == NONE


@pytest.mark.parametrize("nested", [False, True])
async def test_adding_somebody_is_refused_when_it_would_open_an_inbox_of_another_s(world: World, nested: bool) -> None:
    """whoever works Ann's inbox may read Bob's. Ann adding a helper would hand them that, and she is not in charge of it.
    Being able to send there holds nobody up."""
    d, helper = world.directory, world.admin.user_id
    inbox = await d.make_inbox(world.ann, world.ann_space.space_id, "shared")
    bobs = await world.inbox("bob/bob")
    await d.let_in(world.bob, who=inbox.inbox_id, on=bobs.inbox_id, role=MessageRole.SENDER)
    await d.add_worker(world.ann, inbox.inbox_id, user_id=helper)
    await d.remove_worker(world.ann, inbox.inbox_id, user_id=helper)
    if nested:
        # a host put the workers in a group of its own, and that group is what reads Bob's
        outer = uuid.uuid4()
        customer, now = world.ann.customer_id, datetime.now(UTC)
        await world.tables.groups.save_entity(
            world.tables.groups.create(
                {
                    "group_id": outer,
                    "customer_id": customer,
                    "name": "outer",
                    "description": "",
                    "date_created": now,
                    "date_updated": now,
                }
            )
        )
        await world.tables.members.save_entity(
            world.tables.members.create(
                {
                    "id": uuid.uuid4(),
                    "group_id": outer,
                    "member_type": "group",
                    "member_id": inbox.workers_group_id,
                    "customer_id": customer,
                    "date_added": now,
                }
            )
        )
        await world.grant(outer, MessageRole.READER, bobs)
    else:
        await d.let_in(world.bob, who=inbox.inbox_id, on=bobs.inbox_id, role=MessageRole.READER)
    await _refused_leaving_nothing(world, Refusal.BEYOND_YOURS, d.add_worker(world.ann, inbox.inbox_id, user_id=helper))
    # put in charge of that inbox too, she may
    await d.let_in(world.bob, who=world.ann_space.space_id, on=bobs.inbox_id, role=MessageRole.MANAGER)
    await d.add_worker(world.ann, inbox.inbox_id, user_id=helper)


async def test_a_worker_is_a_person_or_an_agent(world: World) -> None:
    """neither, or both, is the caller's mistake."""
    inbox = (await world.inbox("ann/ann")).inbox_id
    for who in ({}, {"user_id": world.bob.user_id, "agent_id": uuid.uuid4()}):
        with pytest.raises(ValueError, match="either"):
            await world.directory.add_worker(world.ann, inbox, **who)
        with pytest.raises(ValueError, match="either"):
            await world.directory.remove_worker(world.ann, inbox, **who)


# ---- who may contact it


async def test_letting_somebody_in_lets_in_their_agents_later_ones_too(world: World) -> None:
    """Bob and his agents reach the one inbox, and an agent he adds afterwards does as well."""
    d = world.directory
    inbox = await world.inbox("ann/ann")
    early = await d.add_agent(world.bob, "early")
    await d.let_in(world.ann, who=world.bob_space.space_id, on=inbox.inbox_id, role=MessageRole.SENDER)
    late = await d.add_agent(world.bob, "late")
    for agent in (early, late):
        assert await world.may(inbox, world.bob, agent.agent_id) == _SENDS
        assert await world.may(await world.inbox("root/root"), world.bob, agent.agent_id) == NONE
    await d.take_out(world.ann, who=world.bob_space.space_id, on=inbox.inbox_id)
    assert await world.may(inbox, world.bob, late.agent_id) == NONE


async def test_letting_in_to_a_whole_space_reaches_later_inboxes(world: World) -> None:
    """and taking somebody out of one inbox says so, rather than leaving them in."""
    d = world.directory
    space, bob = world.ann_space.space_id, world.bob_space.space_id
    await d.let_in(world.ann, who=bob, on=space, role=MessageRole.SENDER)
    later = await d.make_inbox(world.ann, space, "later")
    assert await world.may(later, world.bob) == _SENDS
    await _refused_leaving_nothing(world, Refusal.WHOLE_SPACE, d.take_out(world.ann, who=bob, on=later.inbox_id))
    await d.take_out(world.ann, who=bob, on=space)
    assert await world.may(later, world.bob) == NONE


async def test_rights_add_up(world: World) -> None:
    """two roles given at two times are both held, and taking somebody out takes both, and leaves them working it."""
    d, inbox, bob = world.directory, await world.inbox("ann/ann"), world.bob_space.space_id
    await d.let_in(world.ann, who=bob, on=inbox.inbox_id, role=MessageRole.SENDER)
    await d.let_in(world.ann, who=bob, on=inbox.inbox_id, role=MessageRole.APPROVER)
    await d.add_worker(world.ann, inbox.inbox_id, user_id=world.bob.user_id)
    assert await world.may(inbox, world.bob) == _SENDS | _WORKS | {MessageAction.APPROVE}
    await d.take_out(world.ann, who=bob, on=inbox.inbox_id)
    assert await world.may(inbox, world.bob) == _WORKS


async def test_letting_in_an_inbox_s_workers(world: World) -> None:
    """a system agent is let in by the inbox it works, and is checked alone."""
    d, inbox = world.directory, await world.inbox("ann/ann")
    deploy = await d.add_agent(world.admin, "deploy", system=True)
    await d.let_in(world.ann, who=deploy.inbox_id, on=inbox.inbox_id, role=MessageRole.SENDER)
    assert await world.may(inbox, agent=deploy.agent_id) == _SENDS
    assert await world.may(inbox, world.admin) == NONE


async def test_approving_and_managing_are_for_people(world: World) -> None:
    """a space's agents get neither with their owner, an inbox's workers are never given them, and working is no grant."""
    d, inbox = world.directory, await world.inbox("ann/ann")
    helper = await d.add_agent(world.bob, "helper")
    for role, allowed in ((MessageRole.APPROVER, {MessageAction.APPROVE}), (MessageRole.MANAGER, ALL)):
        await d.let_in(world.ann, who=world.bob_space.space_id, on=inbox.inbox_id, role=role)
        assert await world.may(inbox, world.bob) >= frozenset(allowed)
        assert await world.may(inbox, world.bob, helper.agent_id) == NONE
        await _refused_leaving_nothing(
            world, Refusal.WRONG_ROLE, d.let_in(world.ann, who=helper.inbox_id, on=inbox.inbox_id, role=role)
        )
    await _refused_leaving_nothing(
        world,
        Refusal.WRONG_ROLE,
        d.let_in(world.ann, who=world.bob_space.space_id, on=inbox.inbox_id, role=MessageRole.WORKER),
    )


async def test_nobody_loses_what_they_have_in_their_own_space(world: World) -> None:
    """a manager Ann brought in cannot take Ann out of her own space, nor can she by mistake."""
    d, space = world.directory, world.ann_space.space_id
    await d.let_in(world.ann, who=world.bob_space.space_id, on=space, role=MessageRole.MANAGER)
    for caller in (world.bob, world.ann):
        for on in (space, (await world.inbox("ann/ann")).inbox_id):
            await _refused_leaving_nothing(world, Refusal.OWN_SPACE, d.take_out(caller, who=space, on=on))
    await d.take_out(world.ann, who=world.bob_space.space_id, on=space)
    await _refused_leaving_nothing(world, Refusal.NOT_YOURS, d.make_inbox(world.bob, space, "x"))


async def test_no_command_puts_a_group_in_a_group(world: World) -> None:
    """a workers' group inside a person's agents' group would let somebody else's agent message their whole space."""
    d, inbox = world.directory, await world.inbox("ann/ann")
    await d.add_worker(world.ann, inbox.inbox_id, user_id=world.bob.user_id)
    helper = await d.add_agent(world.bob, "helper")
    await d.add_worker(world.bob, inbox.inbox_id, agent_id=helper.agent_id)
    await d.let_in(world.ann, who=helper.inbox_id, on=inbox.inbox_id, role=MessageRole.SENDER)
    spaces = (world.ann_space, world.bob_space, world.system)
    groups = [g for space in spaces for g in (space.managers_group_id, space.agents_group_id) if g is not None]
    rows = await world.tables.members.members_of_groups([*groups, inbox.workers_group_id])
    assert {row.member_type.value for row in rows} == {"user", "agent"}


# ---- removing a person


async def test_what_a_removed_person_granted_is_decided_one_by_one(world: World) -> None:
    """the grant outlives them: an administrator is shown each, decides each, and what is kept still holds."""
    d, admin, ann = world.directory, world.admin, world.ann
    first = await world.inbox("ann/ann")
    second = await d.make_inbox(ann, world.ann_space.space_id, "second")
    root = (await world.inbox("root/root")).space_id
    await d.let_in(ann, who=(await world.inbox("bob/bob")).inbox_id, on=first.inbox_id, role=MessageRole.SENDER)
    await d.let_in(ann, who=root, on=second.inbox_id, role=MessageRole.APPROVER)
    made = {grant.on_name: grant for grant in await d.grants_made_by(admin, ann.user_id)}
    assert set(made) == {"ann/ann", "ann/second"}
    assert made["ann/second"].role_id == world.roles[MessageRole.APPROVER]
    kept, gone = made["ann/ann"].grant_id, made["ann/second"].grant_id
    for decided in (
        {},
        {"keep": [kept]},
        {"keep": [kept, gone], "take_back": [gone]},
        {"keep": [kept], "take_back": [gone, uuid.uuid4()]},
    ):
        await _refused_leaving_nothing(world, Refusal.UNDECIDED_GRANTS, d.remove_person(admin, ann.user_id, **decided))
    await d.remove_person(admin, ann.user_id, keep=[kept], take_back=[gone])
    assert await world.may(first, world.bob) == _SENDS
    assert await world.may(second, admin) == NONE


async def test_a_removed_person_and_their_agents_hold_nothing(world: World) -> None:
    """in their space or anybody's; their agents' keys are revoked, their names stay taken, and they cannot come back."""
    d, admin, bob = world.directory, world.admin, world.bob
    helper = await d.add_agent(bob, "helper")
    shared = await d.make_inbox(world.ann, world.ann_space.space_id, "shared")
    await d.add_worker(world.ann, shared.inbox_id, user_id=bob.user_id)
    await d.add_worker(bob, shared.inbox_id, agent_id=helper.agent_id)
    now = datetime.now(UTC)
    key = {"customer_id": bob.customer_id, "agent_id": helper.agent_id, "thumbprint": "t1"}
    await world.tables.keys.save_entity(
        world.tables.keys.create(
            {**key, "public_key": {"kty": "EC"}, "date_created": now, "date_updated": now, "date_revoked": None}
        )
    )
    await d.remove_person(admin, bob.user_id)
    for inbox in (shared, await world.inbox("bob/bob"), await world.inbox("bob/helper")):
        assert await world.may(inbox, bob) == NONE
        assert await world.may(inbox, agent=helper.agent_id) == NONE
    assert (await world.inbox("ann/shared")).people_added == frozenset()
    revoked = await world.pool.fetchval(
        "SELECT date_revoked FROM message_agent_keys WHERE customer_id = $1 AND agent_id = $2",
        bob.customer_id,
        helper.agent_id,
    )
    assert revoked is not None
    await _refused_leaving_nothing(world, Refusal.REMOVED, d.add_person(bob, "bob"))
    await _refused_leaving_nothing(world, Refusal.NAME_TAKEN, d.add_person(world.someone(), "bob"))
    for command in (
        d.add_worker(world.ann, shared.inbox_id, user_id=bob.user_id),
        d.let_in(world.ann, who=world.bob_space.space_id, on=shared.inbox_id, role=MessageRole.SENDER),
        d.remove_person(admin, bob.user_id),
    ):
        await _refused_leaving_nothing(world, Refusal.NOBODY, command)
    await _refused_leaving_nothing(world, Refusal.NOT_YOURS, d.add_agent(bob, "again"))


async def test_a_host_s_own_groups_are_not_touched_by_a_removal(world: World) -> None:
    """the directory takes a person out of the groups it made, and a group only named like one is not one of them."""
    now, groups = datetime.now(UTC), world.tables.groups
    group_id, customer = uuid.uuid4(), world.bob.customer_id
    lookalike = f"{world.ann_space.namespace.name}.helpers"
    row = {"group_id": group_id, "customer_id": customer, "name": lookalike, "description": ""}
    await groups.save_entity(groups.create({**row, "date_created": now, "date_updated": now}))
    member = {"id": uuid.uuid4(), "group_id": group_id, "member_type": "user", "member_id": world.bob.user_id}
    await world.tables.members.save_entity(
        world.tables.members.create({**member, "customer_id": customer, "date_added": now})
    )
    await world.directory.remove_person(world.admin, world.bob.user_id)
    left = await world.tables.members.load_for_user(world.bob.user_id)
    assert [one.group_id for one in left] == [group_id]


async def test_the_last_administrator_stays(world: World) -> None:
    """with nobody in charge of ``system`` no one could ever be again."""
    await _refused_leaving_nothing(
        world,
        Refusal.LAST_ADMINISTRATOR,
        world.directory.remove_person(world.admin, world.admin.user_id),
    )


async def test_people_let_in_to_system_as_managers_are_administrators(world: World) -> None:
    """that is how a second administrator is made, by a first."""
    d = world.directory
    await d.let_in(world.admin, who=world.bob_space.space_id, on=world.system.space_id, role=MessageRole.MANAGER)
    agent = await d.add_agent(world.bob, "deploy", system=True)
    inbox: Inbox = await world.inbox("system/deploy")
    assert agent.owner_user_id is None and inbox.space_id == world.system.space_id


async def _second_administrator(world: World) -> None:
    """Bob is let in to ``system`` by the first administrator."""
    await world.directory.let_in(
        world.admin, who=world.bob_space.space_id, on=world.system.space_id, role=MessageRole.MANAGER
    )


async def test_the_first_administrator_can_be_removed_by_a_second(world: World) -> None:
    """however the second was made; and then the second is the last, and stays."""
    d, bob = world.directory, world.bob
    await _second_administrator(world)
    (made,) = await d.grants_made_by(bob, world.admin.user_id)
    await _refused_leaving_nothing(
        world, Refusal.LAST_ADMINISTRATOR, d.remove_person(bob, world.admin.user_id, take_back=[made.grant_id])
    )
    await d.remove_person(bob, world.admin.user_id, keep=[made.grant_id])
    assert (await d.add_agent(bob, "deploy", system=True)).owner_user_id is None
    for command in (
        d.remove_person(bob, bob.user_id),
        d.take_out(bob, who=world.bob_space.space_id, on=world.system.space_id),
    ):
        await _refused_leaving_nothing(world, Refusal.LAST_ADMINISTRATOR, command)


async def test_administrators_named_at_set_up_are_people_like_any_other(world: World) -> None:
    """each has a space and an inbox from the start, so one can remove another who never signed in."""
    d, one, two = world.directory, world.someone(), world.someone()
    customer = uuid.uuid4()
    first, second = Person(customer, one.user_id), Person(customer, two.user_id)
    await d.set_up_customer(customer, {first.user_id: "one", second.user_id: "two"})
    inbox = await d.inbox_named(customer, "two/two")
    assert inbox is not None and inbox.people_added == {second.user_id}
    await d.remove_person(first, second.user_id)
    with refused(Refusal.NOT_YOURS):
        await d.add_agent(second, "x", system=True)


async def test_whoever_is_in_charge_says_whether_an_inbox_sends_to_each(world: World) -> None:
    """one copy for one agent, until they say otherwise."""
    d, inbox = world.directory, await world.inbox("ann/ann")
    assert not inbox.topic
    await _refused_leaving_nothing(world, Refusal.NOT_YOURS, d.set_topic(world.bob, inbox.inbox_id, True))
    assert (await d.set_topic(world.ann, inbox.inbox_id, True)).topic
    assert (await world.inbox("ann/ann")).topic


class _Heard:
    """keeps what the directory records."""

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    async def emit(self, event: AuditEvent) -> None:
        self.events.append(event)


async def test_every_command_is_recorded_done_or_refused_with_ids_and_no_names(world: World) -> None:
    """who asked, what it is about, and why not."""
    heard = _Heard()
    d = MessageDirectory(world.tables, world.roles, world.cache, audit=heard)
    customer, ann_id = world.ann.customer_id, world.ann.user_id
    agent = await d.add_agent(world.ann, "chatterbox")
    on, who = agent.inbox_id, world.bob_space.space_id
    await d.let_in(world.ann, who=who, on=on, role=MessageRole.SENDER)
    with refused(Refusal.NOT_YOURS):
        await d.take_out(world.bob, who=who, on=on)
    with refused(Refusal.NOT_YOURS):
        await d.grants_made_by(world.bob, ann_id)
    added, let_in, take_out, listed = heard.events
    assert [(e.event_type, e.action, e.details["refusal"]) for e in heard.events] == [
        ("messaging.done", "add_agent", None),
        ("messaging.done", "let_in", None),
        ("messaging.refused", "take_out", "not_yours"),
        ("messaging.refused", "grants_made_by", "not_yours"),
    ]
    assert {e.customer_id for e in heard.events} == {customer}
    assert (added.actor_user_id, added.details["agent_id"]) == (ann_id, str(agent.agent_id))
    assert (let_in.details["who"], let_in.details["on"], let_in.details["role"]) == (str(who), str(on), "MessageSender")
    assert take_out.actor_user_id == world.bob.user_id and listed.details["user_id"] == str(ann_id)
    assert "chatterbox" not in "".join(e.model_dump_json() for e in heard.events)


async def _recorded(world: World) -> list[tuple[str, str]]:
    """what the record holds of the test's customer: what was done or refused, the first first."""
    rows = await world.pool.fetch(
        "SELECT event_type, action FROM audit_events WHERE customer_id = $1 ORDER BY timestamp, id",
        world.ann.customer_id,
    )
    return [(row["event_type"], row["action"]) for row in rows]


async def test_the_record_is_written_with_what_it_is_about_or_neither_is(world: World) -> None:
    """once for each act, as part of it. One that cannot be written stops the act, which then left nothing."""
    d = MessageDirectory(world.tables, world.roles, world.cache, audit=AuditRecord(world.pool))
    await d.add_agent(world.ann, "first")
    with refused(Refusal.NOT_YOURS):
        await d.grants_made_by(world.bob, world.ann.user_id)
    said = [("messaging.done", "add_agent"), ("messaging.refused", "grants_made_by")]
    assert await _recorded(world) == said

    class Away(AuditRecord):
        """a record that cannot be written just now."""

        async def write(self, conn: Any, event: AuditEvent) -> None:
            await conn.execute("INSERT INTO no_such_table VALUES (1)")

    away = MessageDirectory(world.tables, world.roles, world.cache, audit=Away(world.pool))
    with pytest.raises(asyncpg.UndefinedTableError):
        await away.add_agent(world.ann, "second")
    assert [agent.name for agent in await d.agents_of(world.ann)] == ["first"] and await _recorded(world) == said


async def test_an_event_with_no_transaction_of_its_own_is_never_lost_silently(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """what it records is done already, so nothing is stopped: the log holds the whole event, as an error."""
    act = Act(name="send", customer_id=world.ann.customer_id, request_id=uuid.uuid4())
    closed = await asyncpg.create_pool("postgresql://nobody@127.0.0.1:1/none", min_size=0, timeout=1)
    with caplog.at_level("ERROR"):
        await Recording(AuditRecord(closed), act).refused("may_not_send")
    [said] = [record for record in caplog.records if "could not be written" in record.getMessage()]
    assert str(act.request_id) in str(said.__dict__) and "may_not_send" in str(said.__dict__)


async def test_old_events_go_and_newer_ones_stay(world: World) -> None:
    record = AuditRecord(world.pool)
    for name in ("old", "new"):
        await Recording(record, Act(name=name, customer_id=world.ann.customer_id)).done()
    await world.pool.execute(
        "UPDATE audit_events SET timestamp = now() - interval '91 days' WHERE action = 'old' AND customer_id = $1",
        world.ann.customer_id,
    )
    await record.forget(timedelta(days=90))
    assert await _recorded(world) == [("messaging.done", "new")]


async def test_an_administrator_takes_another_out(world: World) -> None:
    """out of ``system`` alone, or out of the directory."""
    d, system = world.directory, world.system.space_id
    await _second_administrator(world)
    await d.take_out(world.admin, who=world.bob_space.space_id, on=system)
    await _refused_leaving_nothing(world, Refusal.NOT_YOURS, d.add_agent(world.bob, "x", system=True))
    await _second_administrator(world)
    await d.remove_person(world.admin, world.bob.user_id)
    await _refused_leaving_nothing(world, Refusal.NOT_YOURS, d.add_agent(world.bob, "x", system=True))


# ---- taking over, retiring and pausing


async def test_an_administrator_takes_over_a_removed_person_s_space_and_nothing_else_they_had(world: World) -> None:
    """they may read and end what is open there. What others let the removed person in to is not theirs."""
    d, admin = world.directory, world.admin
    left, hers = await world.inbox("bob/bob"), await world.inbox("ann/ann")
    await d.let_in(world.ann, who=world.bob_space.space_id, on=hers.inbox_id, role=MessageRole.MANAGER)
    await _refused_leaving_nothing(world, Refusal.NOT_REMOVED, d.take_over_space(admin, world.bob_space.space_id))
    await d.remove_person(admin, world.bob.user_id)
    assert await world.may(left, admin) == NONE
    await _refused_leaving_nothing(world, Refusal.NOT_YOURS, d.take_over_space(world.ann, world.bob_space.space_id))
    await d.take_over_space(admin, world.bob_space.space_id)
    assert await world.may(left, admin) == ALL and await world.may(hers, admin) == NONE
    assert (await d.set_retired(admin, left.inbox_id)).retired
    root = (await world.inbox("root/root")).space_id
    await d.take_out(admin, who=root, on=world.bob_space.space_id)
    assert await world.may(left, admin) == NONE


async def test_who_is_in_charge_sets_how_an_inbox_and_an_agent_work(world: World) -> None:
    """each setting is there for whoever reads next, and no other changes with it."""
    d, ann = world.directory, world.ann
    agent = await d.add_agent(ann, "mine")
    inbox = await world.inbox("ann/mine")
    assert (inbox.wake_on_request, inbox.one_agent, inbox.paused, inbox.retired) == (True, False, False, False)
    now = replace(inbox, wake_on_request=False)
    assert await d.set_wake_on_request(ann, inbox.inbox_id, False) == now == await world.inbox("ann/mine")
    now = replace(now, one_agent=True)
    assert await d.set_one_agent(ann, inbox.inbox_id, True) == now == await world.inbox("ann/mine")
    now = replace(now, paused=True)
    assert await d.set_inbox_paused(ann, inbox.inbox_id, True) == now == await world.inbox("ann/mine")
    assert await d.set_agent_paused(world.admin, agent.agent_id, True) == replace(agent, paused=True)
    assert await d.agent(ann.customer_id, agent.agent_id) == replace(agent, paused=True)
    assert await d.set_agent_paused(ann, agent.agent_id, False) == agent
