"""how an agent proves who it is: a one-time code, a key of its own, and a ten-minute token for this service alone.

1. Whoever is in charge of an agent makes a **code**. It works once, and for a quarter of an hour.
2. The agent's connector makes a key pair and sends the code with a proof that it holds the key
   (:func:`~threetears.iam.dpop.validate_dpop_proof`). The key is registered. The private half never leaves its machine.
3. It sends a new proof and gets a **token**, which every later call carries.
4. **Revoking the key** ends all of it at once: no new token, and every token got with it is refused, as each call reads the
   key's row. An open connection is closed by whoever holds it (:func:`~threetears.messaging.identity.until_refused`).

- **A proof works once, at one address.** A stolen one is refused anywhere else, and where it was already used.
- **The key's row is the one place that says it is revoked,** read from the database each time and never from a cache.
  Removing a person revokes their agents' keys in that same row, in the same transaction as the rest.
- **A revoked key is never registered again.**
- **Registering a key and removing its agent take turns,** on the agent's row, so no key outlives the agent it is for.

No code, proof, token or key is ever logged or recorded. The audit trail names the agent: when a code was made, a key
registered or revoked, a token given, and when a revoked key was tried. What nobody can be named for is only logged.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID

from threetears.conversations.requests import AuditSink
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.coordination import ReplayLedger
from threetears.iam.stores import SingleUseTicketStore
from threetears.observe import get_logger

from threetears.messaging.audit import Act, audited
from threetears.messaging.directory import DirectoryTables, MessageDirectory
from threetears.messaging.identity import IdentityRefusal, IdentityRefused, ProvenAgent
from threetears.messaging.key_tokens import KeyToken, KeyTokens, bad_code, bad_token
from threetears.messaging.model import Agent, DirectoryRefused, Person, Refusal
from threetears.messaging.rows import add_row, again, agent_row, change_row, key_row, key_rows, person_key_row

__all__ = ["AgentKeys"]

log = get_logger(__name__)

#: how long a token lasts: a stolen one works no longer
_TOKEN_LASTS: Final[timedelta] = timedelta(minutes=10)

#: what a code's ticket says it is for, as its store may hold tickets of other kinds
_CODE_FOR: Final[str] = "message_agent_key"


class AgentKeys:
    """the codes, keys and tokens of a service's agents. See the module."""

    def __init__(
        self,
        directory: MessageDirectory,
        tables: DirectoryTables,
        codes: SingleUseTicketStore,
        proofs: ReplayLedger,
        *,
        secret: str,
        audience: str,
        register_url: str,
        token_url: str,
        code_lasts: timedelta = timedelta(minutes=15),
        audit: AuditSink | None = None,
    ) -> None:
        """prove agents to one service.

        :param directory: who is in charge of each agent
        :ptype directory: MessageDirectory
        :param tables: the collections
        :ptype tables: DirectoryTables
        :param codes: where codes wait, shared by every pod
        :ptype codes: SingleUseTicketStore
        :param proofs: which proofs were used, shared by every pod; the service binds it when it starts
        :ptype proofs: ReplayLedger
        :param secret: what tokens are signed with, the same on every pod and known to no other service
        :ptype secret: str
        :param audience: this service, the only one its tokens are for
        :ptype audience: str
        :param register_url: the full address a key is registered at, as a connector calls it
        :ptype register_url: str
        :param token_url: the full address a token is got at, as a connector calls it
        :ptype token_url: str
        :param code_lasts: how long a code works
        :ptype code_lasts: timedelta
        :param audit: where it is recorded, done or refused; ``None`` for nowhere
        :ptype audit: AuditSink | None
        :raises ValueError: when the secret is too short, or both addresses are the same
        """
        self._directory = directory
        self._tables = tables
        self._audit = audit
        self._tokens = KeyTokens(
            codes,
            proofs,
            code_for=_CODE_FOR,
            issuer=audience,
            audience=audience,
            secret=secret,
            register_url=register_url,
            token_url=token_url,
            code_lasts=code_lasts,
            token_lasts=_TOKEN_LASTS,
        )

    async def make_code(self, caller: Person, agent_id: UUID) -> str:
        """a code that registers one key for an agent.

        :param caller: who makes it: the agent's owner, or an administrator for a system agent
        :ptype caller: Person
        :param agent_id: the agent
        :ptype agent_id: UUID
        :return: the code, which exists nowhere else
        :rtype: str
        :raises DirectoryRefused: when they may not
        """
        async with audited(self._audit, _act("make_code", caller, agent_id)):
            await self._directory.agent_of(caller, agent_id)
            return await self._tokens.make_code(
                {"customer_id": f"{caller.customer_id}", "agent_id": f"{agent_id}", "made_by": f"{caller.user_id}"}
            )

    async def register(self, code: str, proof: str) -> Agent:
        """register the key a proof was signed with, for the agent a code is for.

        The code is used up even when the registration is refused after it. A key the agent already has is no refusal, so a
        connector that never heard the answer asks again with another code.

        :param code: the code
        :ptype code: str
        :param proof: a proof made for ``register_url``
        :ptype proof: str
        :return: the agent, whose ids the connector names from now on
        :rtype: Agent
        :raises IdentityRefused: when the code or the proof is no good, or the key was revoked
        """
        ticket, proven = await self._tokens.redeem(code, proof)
        caller = Person(UUID(ticket["customer_id"]), UUID(ticket["made_by"]))
        agent_id = UUID(ticket["agent_id"])

        async def once() -> Agent:
            row = await agent_row(self._tables.agents, caller.customer_id, agent_id)
            try:
                # asked again: whoever made the code may have lost the agent since
                agent = await self._directory.agent_of(caller, agent_id)
            except DirectoryRefused as refused:
                raise bad_code() from refused
            if row is None:
                raise bad_code()
            held = await key_row(self._tables.keys, caller.customer_id, agent_id, proven.jkt)
            if held is not None:
                if held["date_revoked"] is not None:
                    raise _bad_key()
                return agent
            # the key beside an agent is the agent's: one that is also its person's would let it act as them
            if (
                await person_key_row(self._tables.person_keys, caller.customer_id, caller.user_id, proven.jkt)
                is not None
            ):
                raise IdentityRefused(
                    IdentityRefusal.BAD_KEY, "this key is a person's own: an agent needs a key made for it alone"
                )
            async with self._tables.keys.required_l3_pool.acquire() as conn, CallerTransaction(conn):
                # over the version read above, so a removal or a registration in between has this start again
                await change_row(conn, self._tables.agents, row)
                await add_row(
                    conn,
                    self._tables.keys,
                    caller.customer_id,
                    agent_id=agent_id,
                    thumbprint=proven.jkt,
                    public_key=dict(proven.public_jwk),
                    date_revoked=None,
                )
                await recording.within(conn)
            return agent

        async with audited(self._audit, _act("register_key", caller, agent_id, by_agent=agent_id)) as recording:
            agent = await again(once)
        log.info("an agent's key was registered", extra={"extra_data": _ids(caller.customer_id, agent_id)})
        return agent

    async def token(self, customer_id: UUID, agent_id: UUID, proof: str) -> KeyToken:
        """a token for an agent, against proof that the caller holds a key of its.

        :param customer_id: the customer, as the registration answered it
        :ptype customer_id: UUID
        :param agent_id: the agent, likewise
        :ptype agent_id: UUID
        :param proof: a proof made for ``token_url``
        :ptype proof: str
        :return: the token
        :rtype: KeyToken
        :raises IdentityRefused: when the proof is no good, or its key is not one of the agent's
        """
        thumbprint = await self._tokens.thumbprint(proof)
        act = Act(name="token", customer_id=customer_id, by_agent=agent_id, agent_id=agent_id)
        # one this agent never had is somebody else's word for who they are, and no event names an agent on that
        known = await key_row(self._tables.keys, customer_id, agent_id, thumbprint) is not None
        async with audited(self._audit if known else None, act):
            await self._live(customer_id, agent_id, thumbprint)
        return self._tokens.mint(customer_id, agent_id, thumbprint)

    async def prove(self, token: str) -> ProvenAgent:
        """who a call's token says it is from, refused when its key no longer stands.

        :param token: the token
        :ptype token: str
        :return: the agent
        :rtype: ProvenAgent
        :raises IdentityRefused: when the token is not this service's or ran out, or its key was revoked
        """
        holder = self._tokens.read(token)
        if holder is None:
            log.info("an agent's token was refused")
            raise bad_token()
        agent = await self._live(holder.customer_id, holder.holder_id, holder.thumbprint)
        return ProvenAgent(agent, holder.thumbprint, holder.expires_at)

    async def still_proven(self, proven: ProvenAgent) -> None:
        """refuse an agent proven before whose token ran out or whose key no longer stands: an open connection's check.

        :param proven: the agent, as :meth:`prove` answered it
        :ptype proven: ProvenAgent
        :return: nothing
        :rtype: None
        :raises IdentityRefused: when it is to be closed
        """
        if datetime.now(UTC) >= proven.expires_at:
            raise bad_token()
        await self._live(proven.agent.customer_id, proven.agent.agent_id, proven.thumbprint)

    async def revoke(self, caller: Person, agent_id: UUID, thumbprint: str | None = None) -> None:
        """stop a key of an agent, or every key it has, from this moment. Revoking one again changes nothing.

        An administrator may do it for anybody's agent: a key that got out cannot wait for its owner.

        :param caller: who revokes it: the agent's owner, or an administrator
        :ptype caller: Person
        :param agent_id: the agent
        :ptype agent_id: UUID
        :param thumbprint: the key, or ``None`` for all of them
        :ptype thumbprint: str | None
        :return: nothing
        :rtype: None
        :raises DirectoryRefused: when they may not, or the agent never had that key
        """

        async def once() -> None:
            row = await agent_row(self._tables.agents, caller.customer_id, agent_id)
            await self._directory.agent_of(caller, agent_id, or_administrator=True)
            keys = await key_rows(self._tables.keys, caller.customer_id, agent_id)
            named = [key for key in keys if thumbprint in {None, key["thumbprint"]}]
            if row is None or (thumbprint is not None and not named):
                raise DirectoryRefused(Refusal.NOT_YOURS, "that agent has no such key")
            async with self._tables.keys.required_l3_pool.acquire() as conn, CallerTransaction(conn):
                # over the version read above, so a key registered since is seen and is one of all of them
                await change_row(conn, self._tables.agents, row)
                for key in named:
                    if key["date_revoked"] is None:
                        await change_row(conn, self._tables.keys, key, date_revoked=datetime.now(UTC))
                await recording.within(conn)

        async with audited(self._audit, _act("revoke_key", caller, agent_id)) as recording:
            await again(once)
        log.info("an agent's keys were revoked", extra={"extra_data": _ids(caller.customer_id, agent_id)})

    async def _live(self, customer_id: UUID, agent_id: UUID, thumbprint: str) -> Agent:
        """the agent a key is for, when both still stand.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param agent_id: the agent
        :ptype agent_id: UUID
        :param thumbprint: the key
        :ptype thumbprint: str
        :return: the agent
        :rtype: Agent
        :raises IdentityRefused: when the key was revoked or never registered, or the agent was removed
        """
        key = await key_row(self._tables.keys, customer_id, agent_id, thumbprint)
        agent = await self._directory.agent(customer_id, agent_id)
        if key is None or key["date_revoked"] is not None or agent is None:
            raise _bad_key()
        return agent


def _act(name: str, caller: Person, agent_id: UUID, *, by_agent: UUID | None = None) -> Act:
    """what was asked for, as the audit trail names it.

    :param name: what
    :ptype name: str
    :param caller: the person who asked, or who made the code it is asked with
    :ptype caller: Person
    :param agent_id: the agent
    :ptype agent_id: UUID
    :param by_agent: the agent when it asks itself
    :ptype by_agent: UUID | None
    :return: the act
    :rtype: Act
    """
    return Act(name=name, customer_id=caller.customer_id, by_user=caller.user_id, by_agent=by_agent, agent_id=agent_id)


def _ids(customer_id: UUID, agent_id: UUID) -> dict[str, str]:
    """what a log line names an agent by.

    :param customer_id: the customer
    :ptype customer_id: UUID
    :param agent_id: the agent
    :ptype agent_id: UUID
    :return: the ids
    :rtype: dict[str, str]
    """
    return {"customer_id": f"{customer_id}", "agent_id": f"{agent_id}"}


def _bad_key() -> IdentityRefused:
    """the refusal of a key that is not, or no longer, the agent's.

    :return: the refusal
    :rtype: IdentityRefused
    """
    return IdentityRefused(
        IdentityRefusal.BAD_KEY,
        "this key is not registered for this agent, or was revoked: add it again with a new key",
    )
