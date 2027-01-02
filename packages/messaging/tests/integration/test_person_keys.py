"""a person proves who they are by a key of each machine, and nobody else gets to be them: not an agent, and not who has a lost one.

What a key's proof and a token's signature are refused for is tested with agents' keys, which are made of the same pieces.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey

from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.coordination import ReplayGuard
from threetears.core.security import CLIENT_ISSUE_TIME_FUTURE_TOLERANCE
from threetears.core.testing.kv import FakeNatsClient
from threetears.iam.dpop_client import new_holder_key, sign_dpop_proof
from threetears.iam.stores.memory import MemoryTicketStore
from threetears.messaging import (
    AgentKeys,
    DirectoryRefused,
    IdentityRefusal,
    IdentityRefused,
    Person,
    PersonKeys,
    Refusal,
)

from .world import World

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

_SERVICE = "https://messages.example"
_SECRET = "s" * 32


@contextmanager
def refused(why: IdentityRefusal | Refusal) -> Iterator[None]:
    """the block is refused, for that reason."""
    with pytest.raises((IdentityRefused, DirectoryRefused)) as caught:
        yield
    assert getattr(caught.value, "refusal", None) == why, caught.value


def _proof(key: EllipticCurvePrivateKey, path: str) -> str:
    return sign_dpop_proof(key, htm="POST", htu=f"{_SERVICE}{path}")


@dataclass
class Door:
    """people's keys and agents', made as the service makes them: one store of codes, one secret."""

    world: World
    guard: ReplayGuard
    codes: MemoryTicketStore = field(default_factory=MemoryTicketStore)

    def __post_init__(self) -> None:
        w = self.world
        same: dict[str, Any] = {"secret": _SECRET, "audience": _SERVICE}
        people: dict[str, Any] = {"register_url": f"{_SERVICE}/people/keys", "token_url": f"{_SERVICE}/people/token"}
        agents: dict[str, Any] = {"register_url": f"{_SERVICE}/agents/keys", "token_url": f"{_SERVICE}/agents/token"}
        self.people = PersonKeys(w.directory, w.tables, self.codes, self.guard, **same, **people)
        self.agents = AgentKeys(w.directory, w.tables, self.codes, self.guard, **same, **agents)

    async def machine(
        self, person: Person, name: str = "laptop", *, by: Person | None = None
    ) -> EllipticCurvePrivateKey:
        """one more machine of a person."""
        return await self.registered(await self.people.make_code(by or person, person.user_id), name)

    async def registered(self, code: str, name: str = "laptop") -> EllipticCurvePrivateKey:
        key = new_holder_key()
        await self.people.register(code, _proof(key, "/people/keys"), name)
        return key

    async def token(self, person: Person, key: EllipticCurvePrivateKey) -> str:
        return (await self.people.token(person.customer_id, person.user_id, _proof(key, "/people/token"))).token


@pytest.fixture
async def door(world: World) -> Door:
    """the door, its proofs' bucket old enough to take a proof."""
    nats = FakeNatsClient()
    (await nats.kv_bucket(name="proofs")).wipe(date_created=datetime.now(UTC) - timedelta(hours=1))
    return Door(
        world,
        ReplayGuard(
            nats, bucket_name="proofs", ttl_seconds=180, verifier_future_tolerance=CLIENT_ISSUE_TIME_FUTURE_TOLERANCE
        ),
    )


async def test_the_first_administrator_signs_in_by_the_service_s_own_code(door: Door) -> None:
    admin = door.world.admin
    code = await door.people.make_first_code(admin.customer_id, admin.user_id)
    key = new_holder_key()
    person, registered = await door.people.register(code, _proof(key, "/people/keys"), " Root's laptop ")
    assert (person, registered.name, registered.added_by) == (admin, "Root's laptop", None)
    given = await door.people.token(admin.customer_id, admin.user_id, _proof(key, "/people/token"))
    assert await door.people.prove(given.token) == admin
    assert timedelta(minutes=59) < given.expires_at - datetime.now(UTC) <= timedelta(hours=1)
    with refused(IdentityRefusal.BAD_CODE):
        await door.registered(code)
    with refused(Refusal.NOBODY):
        await door.people.make_first_code(admin.customer_id, door.world.someone().user_id)


async def test_a_lost_machine_is_cut_off_and_no_other(door: Door) -> None:
    ann = door.world.ann
    laptop, desk = await door.machine(ann), await door.machine(ann, "desk")
    lost, kept = await door.token(ann, laptop), await door.token(ann, desk)
    named = {key.name: key for key in await door.people.keys_of(ann, ann.user_id)}
    assert set(named) == {"laptop", "desk"} and named["desk"].added_by == ann.user_id
    from_the_lost_one = await door.people.make_code(ann, ann.user_id)
    await door.people.revoke(ann, ann.user_id, named["laptop"].thumbprint)
    for attempt in (door.people.prove(lost), door.token(ann, laptop)):
        with refused(IdentityRefusal.BAD_KEY):
            await attempt
    # a code made before is no way back in
    with refused(IdentityRefusal.BAD_CODE):
        await door.registered(from_the_lost_one)
    assert await door.people.prove(kept) == ann
    await door.machine(ann, "phone")
    await door.people.revoke(ann, ann.user_id, None)
    assert all(key.date_revoked for key in await door.people.keys_of(ann, ann.user_id))
    with refused(IdentityRefusal.BAD_KEY):
        await door.people.prove(kept)


async def test_a_revoked_key_is_never_registered_again(door: Door) -> None:
    ann = door.world.ann
    key = await door.machine(ann)
    await door.people.revoke(ann, ann.user_id, None)
    code = await door.people.make_code(ann, ann.user_id)
    with refused(IdentityRefusal.BAD_KEY):
        await door.people.register(code, _proof(key, "/people/keys"), "laptop")


async def test_an_administrator_signs_in_only_who_has_no_key(door: Door) -> None:
    w = door.world
    bob = w.bob
    with refused(Refusal.NOT_YOURS):
        await door.people.make_code(w.ann, bob.user_id)
    early = await door.people.make_code(w.admin, bob.user_id)
    await door.machine(bob, by=w.admin)
    [key] = await door.people.keys_of(w.admin, bob.user_id)
    assert key.added_by == w.admin.user_id
    # an administrator with a code could become somebody who is signed in
    with refused(Refusal.HAS_A_KEY):
        await door.people.make_code(w.admin, bob.user_id)
    with refused(IdentityRefusal.BAD_CODE):
        await door.registered(early)
    for call in (door.people.keys_of(w.ann, bob.user_id), door.people.revoke(w.ann, bob.user_id, None)):
        with refused(Refusal.NOT_YOURS):
            await call
    await door.people.revoke(w.admin, bob.user_id, None)
    await door.machine(bob, by=w.admin)


async def test_an_administrator_adds_somebody_and_nobody_else_does(door: Door) -> None:
    w = door.world
    new = w.someone()
    with refused(Refusal.NOT_YOURS):
        await w.directory.add_person(new, "cleo", by=w.ann)
    with refused(Refusal.NOBODY):
        await door.people.make_code(w.admin, new.user_id)
    space = await w.directory.add_person(new, "cleo", by=w.admin)
    assert space.owner_user_id == new.user_id
    assert await w.directory.person_called(new.customer_id, "cleo") == new.user_id
    assert await door.people.prove(await door.token(new, await door.machine(new, by=w.admin))) == new


async def test_an_agent_s_proof_and_a_person_s_are_never_taken_for_each_other(door: Door) -> None:
    w = door.world
    agent, own = await w.directory.add_agent(w.ann, "helper"), new_holder_key()
    await door.agents.register(await door.agents.make_code(w.ann, agent.agent_id), _proof(own, "/agents/keys"))
    agents = (await door.agents.token(agent.customer_id, agent.agent_id, _proof(own, "/agents/token"))).token
    laptop = await door.machine(w.ann)
    persons = await door.token(w.ann, laptop)
    with refused(IdentityRefusal.BAD_TOKEN):
        await door.people.prove(agents)
    with refused(IdentityRefusal.BAD_TOKEN):
        await door.agents.prove(persons)
    assert not door.people.made(agents)
    # the same key for both would let the agent be the person
    with refused(IdentityRefusal.BAD_KEY):
        await door.agents.register(await door.agents.make_code(w.ann, agent.agent_id), _proof(laptop, "/agents/keys"))
    with refused(IdentityRefusal.BAD_KEY):
        code = await door.people.make_code(w.ann, w.ann.user_id)
        await door.people.register(code, _proof(own, "/people/keys"), "box")
    # nor does either take the other's code
    with refused(IdentityRefusal.BAD_CODE):
        await door.registered(await door.agents.make_code(w.ann, agent.agent_id))
    with refused(IdentityRefusal.BAD_CODE):
        code = await door.people.make_code(w.ann, w.ann.user_id)
        await door.agents.register(code, _proof(new_holder_key(), "/agents/keys"))


async def test_removing_a_person_revokes_all_their_keys(door: Door) -> None:
    w = door.world
    first, second = await door.machine(w.bob), await door.machine(w.bob, "desk")
    token, code = await door.token(w.bob, first), await door.people.make_code(w.bob, w.bob.user_id)
    await w.directory.remove_person(w.admin, w.bob.user_id)
    left = await w.pool.fetchval(
        "SELECT count(*) FROM message_person_keys WHERE user_id = $1 AND date_revoked IS NULL", w.bob.user_id
    )
    assert left == 0
    for attempt in (door.people.prove(token), door.token(w.bob, second)):
        with refused(IdentityRefusal.BAD_KEY):
            await attempt
    with refused(IdentityRefusal.BAD_CODE):
        await door.registered(code)


@pytest.mark.parametrize("removed", [True, False])
async def test_a_key_registered_while_its_person_is_cut_off_is_refused(
    door: Door, monkeypatch: pytest.MonkeyPatch, removed: bool
) -> None:
    """removed, or a key revoked: the registration's checks passed a moment before."""
    w = door.world
    await door.machine(w.bob)
    code = await door.people.make_code(w.bob, w.bob.user_id)
    waiting = [True]

    class AfterThat(CallerTransaction):
        async def __aenter__(self) -> Any:
            if waiting:
                waiting.clear()
                if removed:
                    await w.directory.remove_person(w.admin, w.bob.user_id)
                else:
                    await door.people.revoke(w.bob, w.bob.user_id, None)
            return await super().__aenter__()

    monkeypatch.setattr("threetears.messaging.person_keys.CallerTransaction", AfterThat)
    with refused(IdentityRefusal.BAD_CODE):
        await door.registered(code)
    held = await w.pool.fetchval("SELECT count(*) FROM message_person_keys WHERE user_id = $1", w.bob.user_id)
    assert held == 1


@pytest.mark.parametrize("name", ["", "  ", "x" * 65, "two\nlines"])
async def test_a_bad_name_does_not_use_up_the_code(door: Door, name: str) -> None:
    ann = door.world.ann
    code = await door.people.make_code(ann, ann.user_id)
    with refused(Refusal.BAD_NAME):
        await door.registered(code, name)
    await door.registered(code)
