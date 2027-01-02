"""an agent proves who it is, and everything that is not that proof is refused; one session is the agent at a time.

The database is real. Proofs are checked by the real replay guard over the in-memory KV double.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey

from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.agent.audit import AuditEvent
from threetears.core.coordination import ReplayGuard
from threetears.core.security import CLIENT_ISSUE_TIME_FUTURE_TOLERANCE
from threetears.core.testing.kv import FakeNatsClient
from threetears.iam.dpop_client import new_holder_key, sign_dpop_proof
from threetears.iam.stores.memory import MemoryTicketStore
from threetears.messaging import (
    Agent,
    AgentClaims,
    AgentKeys,
    Claim,
    DirectoryRefused,
    IdentityRefusal,
    IdentityRefused,
    Person,
    ProvenAgent,
    Refusal,
    until_refused,
)

from .world import World, directory_on

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

_SECRET = "s" * 32
_SERVICE = "https://messages.example"
_REGISTER = f"{_SERVICE}/v1/agents/keys"
_TOKEN = f"{_SERVICE}/v1/agents/token"


@contextmanager
def refused(why: IdentityRefusal) -> Iterator[None]:
    """the block is refused, for that reason.

    :param why: the reason
    :ptype why: IdentityRefusal
    :return: nothing
    :rtype: Iterator[None]
    """
    with pytest.raises(IdentityRefused) as caught:
        yield
    assert caught.value.refusal == why, caught.value


@dataclass
class Door:
    """a service's identity door, what its pods share, and a second by which its codes' clock is moved."""

    world: World
    nats: FakeNatsClient
    guard: ReplayGuard
    seconds: list[float] = field(default_factory=lambda: [0.0])

    def __post_init__(self) -> None:
        self.codes = MemoryTicketStore(clock=lambda: self.seconds[0])
        self.keys = self.pod()

    def pod(self, **changed: Any) -> AgentKeys:
        """a pod of the service, or of another one that shares what ``changed`` leaves as it is."""
        named = {"secret": _SECRET, "audience": _SERVICE, "register_url": _REGISTER, "token_url": _TOKEN, **changed}
        return AgentKeys(self.world.directory, self.world.tables, self.codes, self.guard, **named)

    async def registered(self, who: Person | None = None) -> tuple[Agent, EllipticCurvePrivateKey]:
        """an agent of somebody's with its key registered."""
        person = who or self.world.ann
        agent = await self.world.directory.add_agent(person, f"a{len(self.seconds)}")
        self.seconds.append(0.0)
        key = new_holder_key()
        await self.keys.register(await self.keys.make_code(person, agent.agent_id), _proof(key, _REGISTER))
        return agent, key

    async def token(self, agent: Agent, key: EllipticCurvePrivateKey) -> str:
        """a token for an agent."""
        return (await self.keys.token(agent.customer_id, agent.agent_id, _proof(key))).token

    async def proven(self) -> ProvenAgent:
        """an agent that proved itself."""
        return await self.keys.prove(await self.token(*await self.registered()))


def _proof(key: EllipticCurvePrivateKey, url: str = _TOKEN, method: str = "POST") -> str:
    """a fresh proof."""
    return sign_dpop_proof(key, htm=method, htu=url)


@pytest.fixture
async def door(world: World) -> Door:
    """the door, its proofs' bucket an hour old: a younger one refuses what was signed before it."""
    nats = FakeNatsClient()
    (await nats.kv_bucket(name="proofs")).wipe(date_created=datetime.now(UTC) - timedelta(hours=1))
    guard = ReplayGuard(
        nats,
        bucket_name="proofs",
        ttl_seconds=180,
        verifier_future_tolerance=CLIENT_ISSUE_TIME_FUTURE_TOLERANCE,
    )
    return Door(world, nats, guard)


# ---- the code


async def test_an_agent_with_a_code_and_a_key_gets_a_token_that_says_who_it_is(door: Door) -> None:
    agent, key = await door.registered()
    given = await door.keys.token(agent.customer_id, agent.agent_id, _proof(key))
    proven = await door.keys.prove(given.token)
    assert proven.agent == agent and proven.agent.owner_user_id == door.world.ann.user_id
    lasts = proven.expires_at - datetime.now(UTC)
    assert timedelta(minutes=9) < lasts <= timedelta(minutes=10)
    assert given.token not in repr(given)


async def test_the_key_registered_is_the_one_the_proof_was_signed_with(door: Door) -> None:
    agent, _ = await door.registered()
    [row] = await door.world.pool.fetch("SELECT * FROM message_agent_keys WHERE agent_id = $1", agent.agent_id)
    assert set(row["public_key"]) == {"kty", "crv", "x", "y"} and row["date_revoked"] is None


async def test_a_code_works_once(door: Door) -> None:
    agent = await door.world.directory.add_agent(door.world.ann, "helper")
    code = await door.keys.make_code(door.world.ann, agent.agent_id)
    await door.keys.register(code, _proof(new_holder_key(), _REGISTER))
    with refused(IdentityRefusal.BAD_CODE):
        await door.keys.register(code, _proof(new_holder_key(), _REGISTER))


async def test_a_code_expires(door: Door) -> None:
    agent = await door.world.directory.add_agent(door.world.ann, "helper")
    code = await door.keys.make_code(door.world.ann, agent.agent_id)
    door.seconds[0] = 15 * 60 + 1
    with refused(IdentityRefusal.BAD_CODE):
        await door.keys.register(code, _proof(new_holder_key(), _REGISTER))


async def test_a_ticket_for_something_else_is_no_code(door: Door) -> None:
    """the service may keep other tickets in the same store."""
    agent = await door.world.directory.add_agent(door.world.ann, "helper")
    ids = {"customer_id": f"{agent.customer_id}", "agent_id": f"{agent.agent_id}"}
    other = await door.codes.issue({**ids, "made_by": f"{door.world.ann.user_id}"}, ttl=timedelta(minutes=5))
    with refused(IdentityRefusal.BAD_CODE):
        await door.keys.register(other.secret, _proof(new_holder_key(), _REGISTER))


async def test_a_bad_proof_does_not_use_up_the_code(door: Door) -> None:
    agent = await door.world.directory.add_agent(door.world.ann, "helper")
    code = await door.keys.make_code(door.world.ann, agent.agent_id)
    with refused(IdentityRefusal.BAD_PROOF):
        await door.keys.register(code, "nothing")
    assert await door.keys.register(code, _proof(new_holder_key(), _REGISTER)) == agent


async def test_only_who_is_in_charge_of_an_agent_makes_it_a_code(door: Door) -> None:
    """its owner, and for a system agent an administrator. Not even an administrator for somebody else's."""
    w = door.world
    personal = await w.directory.add_agent(w.ann, "helper")
    system = await w.directory.add_agent(w.admin, "clock", system=True)
    for person, agent in ((w.bob, personal), (w.admin, personal), (w.ann, system)):
        with pytest.raises(DirectoryRefused) as caught:
            await door.keys.make_code(person, agent.agent_id)
        assert caught.value.refusal == Refusal.NOT_YOURS
    code = await door.keys.make_code(w.admin, system.agent_id)
    assert (await door.keys.register(code, _proof(new_holder_key(), _REGISTER))).owner_user_id is None


async def test_a_code_is_no_good_once_its_maker_is_gone(door: Door) -> None:
    w = door.world
    agent = await w.directory.add_agent(w.bob, "helper")
    code = await door.keys.make_code(w.bob, agent.agent_id)
    await w.directory.remove_person(w.admin, w.bob.user_id)
    with refused(IdentityRefusal.BAD_CODE):
        await door.keys.register(code, _proof(new_holder_key(), _REGISTER))


async def test_a_person_removed_while_a_key_is_registered_leaves_no_key(
    door: Door, monkeypatch: pytest.MonkeyPatch
) -> None:
    """the registration's checks passed a moment before, and it is refused all the same."""
    w = door.world
    agent = await w.directory.add_agent(w.bob, "helper")
    code = await door.keys.make_code(w.bob, agent.agent_id)
    waiting = [True]

    class AfterRemoval(CallerTransaction):
        async def __aenter__(self) -> Any:
            if waiting:
                waiting.clear()
                await w.directory.remove_person(w.admin, w.bob.user_id)
            return await super().__aenter__()

    monkeypatch.setattr("threetears.messaging.agent_keys.CallerTransaction", AfterRemoval)
    with refused(IdentityRefusal.BAD_CODE):
        await door.keys.register(code, _proof(new_holder_key(), _REGISTER))
    held = await w.pool.fetchval("SELECT count(*) FROM message_agent_keys WHERE agent_id = $1", agent.agent_id)
    assert held == 0


# ---- the proof


async def test_a_proof_works_once(door: Door) -> None:
    agent, key = await door.registered()
    proof = _proof(key)
    await door.keys.token(agent.customer_id, agent.agent_id, proof)
    with refused(IdentityRefusal.BAD_PROOF):
        await door.keys.token(agent.customer_id, agent.agent_id, proof)


@pytest.mark.parametrize(
    ("url", "method"),
    [(_REGISTER, "POST"), ("https://other.example/v1/agents/token", "POST"), (_TOKEN, "GET")],
    ids=["this service's other address", "another service's", "another method"],
)
async def test_a_proof_stolen_from_another_address_is_refused(door: Door, url: str, method: str) -> None:
    agent, key = await door.registered()
    with refused(IdentityRefusal.BAD_PROOF):
        await door.keys.token(agent.customer_id, agent.agent_id, _proof(key, url, method))


async def test_a_good_proof_of_another_key_is_refused(door: Door) -> None:
    """somebody else's agent's key, and one nobody registered."""
    agent, _ = await door.registered()
    _, other = await door.registered(door.world.bob)
    for key in (other, new_holder_key()):
        with refused(IdentityRefusal.BAD_KEY):
            await door.keys.token(agent.customer_id, agent.agent_id, _proof(key))


async def test_proofs_that_cannot_be_checked_yet_are_to_be_tried_again(door: Door) -> None:
    """NATS restarted and forgot which proofs were used, so none is taken for a minute. Nothing is wrong with the key."""
    agent, key = await door.registered()
    (await door.nats.kv_bucket(name="proofs")).wipe(date_created=datetime.now(UTC))
    with refused(IdentityRefusal.TRY_AGAIN):
        await door.keys.token(agent.customer_id, agent.agent_id, _proof(key))


# ---- the token


async def test_another_service_s_token_is_refused(door: Door) -> None:
    """signed with the very same secret, and for the same agent: it was made out to another service."""
    agent, key = await door.registered()
    other = door.pod(audience="https://other.example")
    token = (await other.token(agent.customer_id, agent.agent_id, _proof(key))).token
    with refused(IdentityRefusal.BAD_TOKEN):
        await door.keys.prove(token)
    assert (await other.prove(token)).agent == agent


async def test_a_token_signed_with_another_secret_is_refused(door: Door) -> None:
    agent, key = await door.registered()
    forged = (await door.pod(secret="t" * 32).token(agent.customer_id, agent.agent_id, _proof(key))).token
    for token in (forged, "nothing", ""):
        with refused(IdentityRefusal.BAD_TOKEN):
            await door.keys.prove(token)


@pytest.mark.parametrize("changed", [{"secret": "s" * 31}, {"register_url": _TOKEN}])
async def test_a_service_set_up_unsafely_does_not_start(door: Door, changed: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="secret|address"):
        door.pod(**changed)


# ---- revoking


async def test_a_revoked_key_gets_no_token_and_its_tokens_stop(door: Door) -> None:
    """on another pod too, which had just read the key."""
    agent, key = await door.registered()
    token = await door.token(agent, key)
    tables, _, _, directory = await directory_on(door.world.pool)
    other = AgentKeys(
        directory,
        tables,
        door.codes,
        door.guard,
        secret=_SECRET,
        audience=_SERVICE,
        register_url=_REGISTER,
        token_url=_TOKEN,
    )
    proven = await other.prove(token)
    await door.keys.revoke(door.world.ann, agent.agent_id, proven.thumbprint)
    for pod in (door.keys, other):
        with refused(IdentityRefusal.BAD_KEY):
            await pod.prove(token)
        with refused(IdentityRefusal.BAD_KEY):
            await pod.token(agent.customer_id, agent.agent_id, _proof(key))


async def test_an_open_connection_hears_that_its_key_was_revoked(door: Door) -> None:
    proven = await door.proven()
    waiting = asyncio.create_task(
        until_refused(lambda: door.keys.still_proven(proven), look_every=timedelta(milliseconds=20))
    )
    await asyncio.sleep(0.1)
    assert not waiting.done()
    await door.keys.revoke(door.world.ann, proven.agent.agent_id)
    assert (await asyncio.wait_for(waiting, 5)).refusal == IdentityRefusal.BAD_KEY


async def test_an_open_connection_ends_with_its_token(door: Door) -> None:
    """a stolen token would otherwise hold a connection open for ever."""
    proven = await door.proven()
    await door.keys.still_proven(proven)
    with refused(IdentityRefusal.BAD_TOKEN):
        await door.keys.still_proven(replace(proven, expires_at=datetime.now(UTC)))


async def test_a_connection_nobody_can_vouch_for_is_told_so() -> None:
    """the database is away: that is an error for whoever holds the connection, and not a wait that goes on."""

    async def away() -> None:
        raise ConnectionError("no database")

    with pytest.raises(ConnectionError):
        await until_refused(away)


async def test_a_removed_person_s_agents_are_refused(door: Door) -> None:
    w = door.world
    agent, key = await door.registered(w.bob)
    token = await door.token(agent, key)
    await w.directory.remove_person(w.admin, w.bob.user_id)
    with refused(IdentityRefusal.BAD_KEY):
        await door.keys.prove(token)


async def test_a_revoked_key_is_never_registered_again(door: Door) -> None:
    agent, key = await door.registered()
    await door.keys.revoke(door.world.ann, agent.agent_id)
    with refused(IdentityRefusal.BAD_KEY):
        code = await door.keys.make_code(door.world.ann, agent.agent_id)
        await door.keys.register(code, _proof(key, _REGISTER))
    with refused(IdentityRefusal.BAD_KEY):
        await door.token(agent, key)


async def test_a_key_registered_twice_is_registered(door: Door) -> None:
    """a connector that never heard the first answer. Revoking one key leaves the agent's others."""
    w = door.world
    agent, key = await door.registered()
    other = new_holder_key()
    for again in (key, other):
        code = await door.keys.make_code(w.ann, agent.agent_id)
        assert await door.keys.register(code, _proof(again, _REGISTER)) == agent
    first = await door.keys.prove(await door.token(agent, key))
    await door.keys.revoke(w.ann, agent.agent_id, first.thumbprint)
    assert (await door.keys.prove(await door.token(agent, other))).agent == agent


async def test_revoking_every_key_includes_one_registered_meanwhile(
    door: Door, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = door.world
    agent, _ = await door.registered()
    late, code = new_holder_key(), await door.keys.make_code(w.ann, agent.agent_id)
    waiting = [True]

    class AfterRegistration(CallerTransaction):
        async def __aenter__(self) -> Any:
            if waiting:
                waiting.clear()
                await door.keys.register(code, _proof(late, _REGISTER))
            return await super().__aenter__()

    monkeypatch.setattr("threetears.messaging.agent_keys.CallerTransaction", AfterRegistration)
    await door.keys.revoke(w.ann, agent.agent_id)
    with refused(IdentityRefusal.BAD_KEY):
        await door.token(agent, late)


async def test_who_may_revoke(door: Door) -> None:
    """the owner and an administrator; nobody else, and nobody a key that is not there."""
    w = door.world
    agent, key = await door.registered()
    for person, thumbprint in ((w.bob, None), (w.ann, "no such key")):
        with pytest.raises(DirectoryRefused) as caught:
            await door.keys.revoke(person, agent.agent_id, thumbprint)
        assert caught.value.refusal == Refusal.NOT_YOURS
    await door.token(agent, key)
    await door.keys.revoke(w.admin, agent.agent_id)
    await door.keys.revoke(w.ann, agent.agent_id)
    with refused(IdentityRefusal.BAD_KEY):
        await door.token(agent, key)


async def test_no_secret_is_logged(door: Door, caplog: pytest.LogCaptureFixture) -> None:
    """codes, proofs, tokens and keys, taken and refused."""
    caplog.set_level(logging.DEBUG)
    w = door.world
    agent, key = await w.directory.add_agent(w.ann, "helper"), new_holder_key()
    code, proof, other = await door.keys.make_code(w.ann, agent.agent_id), _proof(key, _REGISTER), _proof(key)
    await door.keys.register(code, proof)
    token = (await door.keys.token(agent.customer_id, agent.agent_id, other)).token
    thumbprint = (await door.keys.prove(token)).thumbprint
    for attempt in (door.keys.register(code, proof), door.keys.prove(f"{token}x")):
        with pytest.raises(IdentityRefused):
            await attempt
    await door.keys.revoke(w.ann, agent.agent_id)
    logged = "\n".join(
        f"{record.__dict__}" for record in caplog.records if record.name.startswith("threetears.messaging")
    )
    assert "was refused" in logged and "registered" in logged
    for secret in (code, proof, other, token, thumbprint, _SECRET):
        assert secret not in logged


# ---- one session at a time


async def _claimed(door: Door, *, lasts: timedelta = timedelta(seconds=90)) -> tuple[AgentClaims, ProvenAgent, Claim]:
    """an agent and a session's claim on it."""
    claims, proven = AgentClaims(door.world.tables, lasts=lasts), await door.proven()
    return claims, proven, await claims.claim(proven, {"machine": "one"})


async def test_a_second_session_is_refused_unless_it_takes_over(door: Door) -> None:
    claims, proven, first = await _claimed(door)
    with refused(IdentityRefusal.CLAIMED):
        await claims.claim(proven, {"machine": "two"})
    await claims.check(proven, first.generation)
    second = await claims.claim(proven, {"machine": "two"}, take_over=True)
    assert second.generation == first.generation + 1
    await claims.check(proven, second.generation)
    with refused(IdentityRefusal.CLAIM_LOST):
        await claims.check(proven, first.generation)
    with refused(IdentityRefusal.CLAIM_LOST):
        await claims.renew(proven, first.generation)
    with refused(IdentityRefusal.CLAIM_LOST):
        await claims.end(proven, first.generation)
    await claims.check(proven, second.generation)


async def test_a_claim_that_ran_out_is_refused_and_not_renewed(door: Door) -> None:
    """a laptop that slept: its number is refused before anybody else claims, and it goes on under a new one."""
    claims, proven, first = await _claimed(door, lasts=timedelta(milliseconds=1))
    await asyncio.sleep(0.01)
    with refused(IdentityRefusal.CLAIM_LOST):
        await claims.check(proven, first.generation)
    with refused(IdentityRefusal.CLAIM_LOST):
        await claims.renew(proven, first.generation)
    assert (await claims.claim(proven, {})).generation == first.generation + 1


async def test_an_ended_claim_is_over_and_the_next_need_not_take_over(door: Door) -> None:
    claims, proven, first = await _claimed(door)
    await claims.end(proven, first.generation)
    for refusing in (claims.check, claims.renew, claims.end):
        with refused(IdentityRefusal.CLAIM_LOST):
            await refusing(proven, first.generation)
    assert (await claims.claim(proven, {})).generation == first.generation + 1


async def test_a_renewal_keeps_the_number_and_moves_the_end(door: Door) -> None:
    claims, proven, first = await _claimed(door)
    renewed = await claims.renew(proven, first.generation)
    assert renewed.generation == first.generation and renewed.expires_at > first.expires_at
    with refused(IdentityRefusal.CLAIMED):
        await claims.claim(proven, {})


@pytest.mark.parametrize("ending", ["ended", "taken over"])
async def test_a_late_renewal_never_brings_a_claim_back(
    door: Door, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    """the renewal had read a claim that stood, and lands after it was over."""
    claims, proven, first = await _claimed(door)
    waiting = [True]

    class Late(CallerTransaction):
        async def __aenter__(self) -> Any:
            if waiting:
                waiting.clear()
                if ending == "ended":
                    await claims.end(proven, first.generation)
                else:
                    await claims.claim(proven, {"machine": "two"}, take_over=True)
            return await super().__aenter__()

    monkeypatch.setattr("threetears.messaging.claims.CallerTransaction", Late)
    with refused(IdentityRefusal.CLAIM_LOST):
        await claims.renew(proven, first.generation)
    row = await door.world.pool.fetchrow("SELECT * FROM message_claims WHERE agent_id = $1", proven.agent.agent_id)
    assert row["generation"] == first.generation + (ending == "taken over")
    assert (row["expires_at"] > datetime.now(UTC)) == (ending == "taken over")


async def test_an_agent_s_very_first_claim_is_given_once(door: Door, monkeypatch: pytest.MonkeyPatch) -> None:
    """two sessions found no claim there, and the other's landed first."""
    claims, proven = AgentClaims(door.world.tables), await door.proven()
    first: list[Claim] = []
    waiting = [True]

    class AfterAnother(CallerTransaction):
        async def __aenter__(self) -> Any:
            if waiting:
                waiting.clear()
                first.append(await claims.claim(proven, {"machine": "one"}))
            return await super().__aenter__()

    monkeypatch.setattr("threetears.messaging.claims.CallerTransaction", AfterAnother)
    with refused(IdentityRefusal.CLAIMED):
        await claims.claim(proven, {"machine": "two"})
    await claims.check(proven, first[0].generation)


async def test_sessions_that_claim_at_once_get_one_claim(door: Door, pool: asyncpg.Pool) -> None:
    """from pods of their own, and the agent's very first."""
    proven = await door.proven()
    pods = [AgentClaims((await directory_on(pool))[0]) for _ in range(6)]
    answers = await asyncio.gather(*(pod.claim(proven, {}) for pod in pods), return_exceptions=True)
    assert [one.generation for one in answers if isinstance(one, Claim)] == [1], answers
    assert [one.refusal for one in answers if isinstance(one, IdentityRefused)] == [IdentityRefusal.CLAIMED] * 5
    taking = await asyncio.gather(*(pod.claim(proven, {}, take_over=True) for pod in pods))
    assert sorted(one.generation for one in taking) == [2, 3, 4, 5, 6, 7]


async def test_a_removed_agent_is_not_claimed(door: Door) -> None:
    w = door.world
    agent, key = await door.registered(w.bob)
    proven = await door.keys.prove(await door.token(agent, key))
    await w.directory.remove_person(w.admin, w.bob.user_id)
    with refused(IdentityRefusal.BAD_KEY):
        await AgentClaims(w.tables).claim(proven, {})


# ---- the audit trail


class _Recorded:
    """keeps what is recorded."""

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    async def emit(self, event: AuditEvent) -> None:
        self.events.append(event)

    def took(self) -> list[tuple[str, str | None]]:
        """each act and its refusal, and forgets them."""
        acts = [(event.action, event.details["refusal"]) for event in self.events]
        self.events = []
        return acts


async def test_codes_keys_and_tokens_are_recorded_with_ids_and_no_secret(door: Door) -> None:
    """who made a code, which agent registered and got a token, who revoked, and a revoked key tried again."""
    heard = _Recorded()
    keys, ann = door.pod(audit=heard), door.world.ann
    agent = await door.world.directory.add_agent(ann, "helper")
    key = new_holder_key()
    with pytest.raises(DirectoryRefused):
        await keys.make_code(door.world.bob, agent.agent_id)
    code = await keys.make_code(ann, agent.agent_id)
    await keys.register(code, _proof(key, _REGISTER))
    token = (await keys.token(agent.customer_id, agent.agent_id, _proof(key))).token
    proven = await keys.prove(token)
    with refused(IdentityRefusal.BAD_KEY):  # a key the agent never had says nothing about the agent
        await keys.token(agent.customer_id, agent.agent_id, _proof(new_holder_key()))
    await keys.revoke(ann, agent.agent_id)
    with refused(IdentityRefusal.BAD_KEY):
        await keys.token(agent.customer_id, agent.agent_id, _proof(key))
    written = "".join(event.model_dump_json() for event in heard.events)
    assert not [secret for secret in (code, token, proven.thumbprint, _SECRET) if secret in written]
    assert {event.details["agent_id"] for event in heard.events} == {str(agent.agent_id)}
    assert [event.calling_agent_id for event in heard.events[2:4]] == [agent.agent_id] * 2
    assert heard.took() == [
        ("make_code", "not_yours"),
        ("make_code", None),
        ("register_key", None),
        ("token", None),
        ("revoke_key", None),
        ("token", "bad_key"),
    ]


async def test_claims_are_recorded_and_a_renewal_that_went_well_is_not(door: Door) -> None:
    """a renewal comes every half minute; what matters is who took the agent over and what was refused since."""
    heard = _Recorded()
    claims, proven = AgentClaims(door.world.tables, audit=heard), await door.proven()
    first = await claims.claim(proven, {"machine": "the secret machine"})
    await claims.renew(proven, first.generation)
    await claims.check(proven, first.generation)
    with refused(IdentityRefusal.CLAIMED):
        await claims.claim(proven, {})
    second = await claims.claim(proven, {}, take_over=True)
    for late in (claims.check, claims.renew):
        with refused(IdentityRefusal.CLAIM_LOST):
            await late(proven, first.generation)
    await claims.end(proven, second.generation)
    assert "secret" not in "".join(event.model_dump_json() for event in heard.events)
    assert [event.details["generation"] for event in heard.events][-3:] == [1, 1, 2]
    assert heard.took() == [
        ("claim", None),
        ("claim", "claimed"),
        ("take_over_claim", None),
        ("check_claim", "claim_lost"),
        ("renew_claim", "claim_lost"),
        ("end_claim", None),
    ]
