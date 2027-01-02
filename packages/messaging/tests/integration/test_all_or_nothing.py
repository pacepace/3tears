"""a command that stops half way leaves nothing, two at once never pass each other, and the shared cache hears last.

Each command is stopped after its first write, then after its second, and so on to its last, as when the service is killed
there. Every table is compared whole.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

import asyncpg
import pytest

from threetears.agent.acl import AclCache, EvaluationContext, evaluate_decision
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.exceptions import ConcurrentModificationError
from threetears.messaging import DirectoryRefused, MessageAction, MessageDirectory, MessageRole, Person, Refusal

from .world import NONE, FailingConnection, HalfWay, World, directory_on, open_world

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

type _Command = Callable[[], Awaitable[Any]]


async def _set_up(world: World) -> _Command:
    return lambda: world.directory.set_up_customer(uuid.uuid4(), {world.admin.user_id: "root"})


async def _add_person(world: World) -> _Command:
    return lambda: world.directory.add_person(world.someone(), "new")


async def _add_agent(world: World) -> _Command:
    return lambda: world.directory.add_agent(world.ann, "new")


async def _add_system_agent(world: World) -> _Command:
    return lambda: world.directory.add_agent(world.admin, "new", system=True)


async def _make_inbox(world: World) -> _Command:
    return lambda: world.directory.make_inbox(world.ann, world.ann_space.space_id, "new")


async def _rename_inbox(world: World) -> _Command:
    inbox = await world.inbox("ann/ann")
    return lambda: world.directory.rename_inbox(world.ann, inbox.inbox_id, "new")


async def _set_topic(world: World) -> _Command:
    inbox = await world.inbox("ann/ann")
    return lambda: world.directory.set_topic(world.ann, inbox.inbox_id, True)


async def _add_worker(world: World) -> _Command:
    inbox = await world.inbox("ann/ann")
    return lambda: world.directory.add_worker(world.ann, inbox.inbox_id, user_id=world.bob.user_id)


async def _remove_worker(world: World) -> _Command:
    helper, inbox = await world.directory.add_agent(world.bob, "helper"), await world.inbox("ann/ann")
    await world.directory.add_worker(world.ann, inbox.inbox_id, user_id=world.bob.user_id)
    await world.directory.add_worker(world.bob, inbox.inbox_id, agent_id=helper.agent_id)
    return lambda: world.directory.remove_worker(world.ann, inbox.inbox_id, user_id=world.bob.user_id)


async def _let_in(world: World) -> _Command:
    who, on = world.bob_space.space_id, world.ann_space.space_id
    return lambda: world.directory.let_in(world.ann, who=who, on=on, role=MessageRole.SENDER)


async def _take_out(world: World) -> _Command:
    await (await _let_in(world))()
    who, on = world.bob_space.space_id, world.ann_space.space_id
    return lambda: world.directory.take_out(world.ann, who=who, on=on)


async def _remove_person(world: World) -> _Command:
    helper, inbox = await world.directory.add_agent(world.bob, "helper"), await world.inbox("ann/ann")
    await world.directory.add_worker(world.ann, inbox.inbox_id, user_id=world.bob.user_id)
    now = datetime.now(UTC)
    key = {"customer_id": world.bob.customer_id, "agent_id": helper.agent_id, "thumbprint": "t1", "public_key": {}}
    await world.tables.keys.save_entity(
        world.tables.keys.create({**key, "date_created": now, "date_updated": now, "date_revoked": None})
    )
    who, on = world.ann_space.space_id, (await world.inbox("bob/bob")).inbox_id
    await world.directory.let_in(world.bob, who=who, on=on, role=MessageRole.APPROVER)
    made = [grant.grant_id for grant in await world.directory.grants_made_by(world.admin, world.bob.user_id)]
    return lambda: world.directory.remove_person(world.admin, world.bob.user_id, take_back=made)


async def _take_over_space(world: World) -> _Command:
    await world.directory.remove_person(world.admin, world.bob.user_id)
    return lambda: world.directory.take_over_space(world.admin, world.bob_space.space_id)


async def _pause_agent(world: World) -> _Command:
    agent = await world.directory.add_agent(world.ann, "new")
    return lambda: world.directory.set_agent_paused(world.ann, agent.agent_id, True)


@pytest.mark.parametrize(
    ("prepare", "writes"),
    [
        (_set_up, 21),
        (_add_person, 15),
        (_add_agent, 9),
        (_add_system_agent, 8),
        (_make_inbox, 6),
        (_rename_inbox, 3),
        (_set_topic, 2),
        (_add_worker, 3),
        (_remove_worker, 4),
        (_let_in, 3),
        (_take_out, 3),
        (_remove_person, 10),
        (_take_over_space, 2),
        (_pause_agent, 2),
    ],
)
async def test_a_command_stopped_after_any_write_leaves_nothing(
    world: World, prepare: Callable[[World], Awaitable[_Command]], writes: int
) -> None:
    """every table is as it was, whichever write it stopped after; not stopped, it then goes through."""
    command = await prepare(world)
    before = await world.rows()
    stopped = 0
    while True:
        FailingConnection.fail_at = stopped + 1
        try:
            await command()
        except HalfWay:
            assert await world.rows() == before, f"stopped after write {stopped + 1}"
            stopped += 1
            assert stopped < 60, "the command never went through"
        else:
            break
        finally:
            FailingConnection.fail_at = None
    # as many stops as the command has writes at the least, so none went by unseen
    assert stopped >= writes
    assert await world.rows() != before


async def test_the_shared_cache_hears_once_the_change_is_there(
    world: World, pool: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """told any earlier, it would read the old rows again and keep them. The next question is answered from the new."""
    inbox, bob = await world.inbox("ann/ann"), world.bob
    asked = EvaluationContext(namespace=inbox.namespace, action=MessageAction.SEND, user_id=bob.user_id, agent_id=None)
    assert not await evaluate_decision(asked, cache=world.cache)
    happened: list[str] = []
    forget = AclCache.invalidate_group

    class Ending(CallerTransaction):
        async def __aexit__(
            self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
        ) -> bool:
            answer = await super().__aexit__(exc_type, exc, traceback)
            happened.append("ended")
            return answer

    def told(cache: AclCache, group_id: uuid.UUID) -> None:
        if cache is world.cache:
            happened.append("told")
        forget(cache, group_id)

    monkeypatch.setattr(AclCache, "invalidate_group", told)
    monkeypatch.setattr("threetears.messaging.directory.CallerTransaction", Ending)
    who = world.bob_space.space_id
    await world.directory.let_in(world.ann, who=who, on=inbox.inbox_id, role=MessageRole.SENDER)
    assert happened[0] == "ended" and set(happened[1:]) == {"told"}
    assert await evaluate_decision(asked, cache=world.cache)
    await world.directory.take_out(world.ann, who=who, on=inbox.inbox_id)
    assert not await evaluate_decision(asked, cache=world.cache)


async def test_the_shared_cache_forgets_who_joined_and_who_left(world: World) -> None:
    """a worker added is one at once, and one removed is not one any longer."""
    inbox, bob = await world.inbox("ann/ann"), world.bob
    asked = EvaluationContext(namespace=inbox.namespace, action=MessageAction.WORK, user_id=bob.user_id, agent_id=None)
    assert not await evaluate_decision(asked, cache=world.cache)
    await world.directory.add_worker(world.ann, inbox.inbox_id, user_id=bob.user_id)
    assert await evaluate_decision(asked, cache=world.cache)
    await world.directory.remove_worker(world.ann, inbox.inbox_id, user_id=bob.user_id)
    assert not await evaluate_decision(asked, cache=world.cache)


async def test_one_name_asked_for_at_once_is_given_to_one(world: World, pool: asyncpg.Pool) -> None:
    """six people in processes of their own want one name: one has it, the others are told it is taken."""
    people = [world.someone() for _ in range(6)]
    directories = [(await directory_on(pool))[3] for _ in people]
    answers = await asyncio.gather(
        *(d.add_person(person, "same") for d, person in zip(directories, people, strict=True)), return_exceptions=True
    )
    refusals = [answer.refusal for answer in answers if isinstance(answer, DirectoryRefused)]
    assert refusals == [Refusal.NAME_TAKEN] * 5, answers


async def test_a_customer_set_up_at_once_is_set_up_once(world: World, pool: asyncpg.Pool) -> None:
    """every process of a service starts at the same time."""
    customer = uuid.uuid4()
    directories = [(await directory_on(pool))[3] for _ in range(4)]
    spaces = await asyncio.gather(*(d.set_up_customer(customer, {world.admin.user_id: "root"}) for d in directories))
    assert len({space.space_id for space in spaces}) == 1
    # the system space and the administrator's own
    assert await pool.fetchval("SELECT count(*) FROM message_spaces WHERE customer_id = $1", customer) == 2


async def test_a_right_taken_away_during_a_command_stops_it(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Bob, in charge of Ann's inbox, lets somebody in while Ann takes him out. His checks passed on what was true a moment
    before, and his command is refused all the same."""
    d, inbox = world.directory, await world.inbox("ann/ann")
    bob, root = world.bob_space.space_id, (await world.inbox("root/root")).space_id
    await d.let_in(world.ann, who=bob, on=inbox.inbox_id, role=MessageRole.MANAGER)
    waiting = [True]

    class AfterAnn(CallerTransaction):
        async def __aenter__(self) -> Any:
            if waiting:
                waiting.clear()
                await d.take_out(world.ann, who=bob, on=inbox.inbox_id)
            return await super().__aenter__()

    monkeypatch.setattr("threetears.messaging.directory.CallerTransaction", AfterAnn)
    with pytest.raises(DirectoryRefused) as refused:
        await d.let_in(world.bob, who=root, on=inbox.inbox_id, role=MessageRole.SENDER)
    assert refused.value.refusal == Refusal.NOT_YOURS
    assert await world.may(inbox, world.admin) == NONE


async def test_a_command_others_keep_beating_gives_up(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """it ends with an error and writes nothing, and never goes round for ever."""
    impatient = MessageDirectory(world.tables, world.roles, world.cache, tries=3)
    tries: list[int] = []

    class Beaten(CallerTransaction):
        async def __aenter__(self) -> Any:
            tries.append(1)
            raise ConcurrentModificationError("message_customers", world.ann.customer_id, None)

    monkeypatch.setattr("threetears.messaging.directory.CallerTransaction", Beaten)
    with pytest.raises(ConcurrentModificationError):
        await impatient.make_inbox(world.ann, world.ann_space.space_id, "x")
    assert len(tries) == 3


async def test_customers_do_not_hold_each_other_up(pool: asyncpg.Pool) -> None:
    """a command of one customer is no reason for another's to start again."""
    one, other = await open_world(pool), await open_world(pool)

    async def commands(customer: Person) -> int:
        row = await pool.fetchrow("SELECT commands FROM message_customers WHERE customer_id = $1", customer.customer_id)
        return int(row["commands"])

    before = await commands(other.ann)
    await one.directory.make_inbox(one.ann, one.ann_space.space_id, "x")
    assert await commands(other.ann) == before
