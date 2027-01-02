"""which session is an agent now: one at a time, each with a number higher than the last.

- **A session claims its agent and renews the claim** before it runs out. A second session is refused meanwhile, unless it says
  it is taking over.
- **Every claim gets the next number,** a takeover or not. What a session sends names its number, and any but the newest is
  refused (:meth:`AgentClaims.check`).
- **A late renewal never brings a claim back.** One that ran out, was ended or was taken over is refused for good, and the
  session claims again under a new number. A renewal is written only over the row it read, so one that was on its way when the
  claim ended does not land.
- **It is all in the database.** Who seems to be connected decides nothing.

The audit trail has each claim and each end of one, and every refusal. A renewal that went well is not recorded.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from threetears.conversations.requests import AuditSink
from threetears.core.collections.caller_transaction import CallerTransaction

from threetears.messaging.audit import Act, Recording, audited
from threetears.messaging.directory import DirectoryTables
from threetears.messaging.identity import IdentityRefusal, IdentityRefused, ProvenAgent
from threetears.messaging.rows import add_row, again, agent_row, change_row, claim_row

__all__ = ["AgentClaims", "Claim"]

#: when an ended claim runs out. Long past, so that it is over on a pod whose clock is behind the one that ended it
_ENDED: Final[datetime] = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class Claim:
    """a session's claim on its agent.

    :ivar generation: its number, which everything the session sends names
    :ivar expires_at: when it runs out unless it is renewed
    """

    generation: int
    expires_at: datetime


class AgentClaims:
    """the claims on a service's agents. See the module."""

    def __init__(
        self, tables: DirectoryTables, *, lasts: timedelta = timedelta(seconds=90), audit: AuditSink | None = None
    ) -> None:
        """keep claims.

        :param tables: the collections
        :ptype tables: DirectoryTables
        :param lasts: how long a claim lasts without a renewal
        :ptype lasts: timedelta
        :param audit: where it is recorded; ``None`` for nowhere
        :ptype audit: AuditSink | None
        """
        self._audit = audit
        self._tables = tables
        self._lasts = lasts

    async def claim(self, proven: ProvenAgent, session: Mapping[str, Any], *, take_over: bool = False) -> Claim:
        """be the agent from now on.

        :param proven: the agent
        :ptype proven: ProvenAgent
        :param session: facts about the session that people are shown: its machine, its account. They prove nothing
        :ptype session: Mapping[str, Any]
        :param take_over: whether to end another session's claim
        :ptype take_over: bool
        :return: the claim
        :rtype: Claim
        :raises IdentityRefused: when another session has one and this is no takeover, or the agent was removed
        """
        customer_id, agent_id = proven.agent.customer_id, proven.agent.agent_id

        async def once() -> Claim:
            agent = await agent_row(self._tables.agents, customer_id, agent_id)
            held = await claim_row(self._tables.claims, customer_id, agent_id)
            now = datetime.now(UTC)
            if agent is None or agent["date_removed"] is not None:
                raise IdentityRefused(IdentityRefusal.BAD_KEY, "this agent was removed")
            if held is not None and held["expires_at"] > now and not take_over:
                raise IdentityRefused(
                    IdentityRefusal.CLAIMED,
                    "another session is this agent now: stop it, or say that you are taking over",
                )
            to = Claim(1 if held is None else held["generation"] + 1, now + self._lasts)
            row = {"generation": to.generation, "session": dict(session), "expires_at": to.expires_at}
            async with self._tables.claims.required_l3_pool.acquire() as conn, CallerTransaction(conn):
                if held is None:
                    # there is no claim to write over, so two first ones take turns on the agent's row
                    await change_row(conn, self._tables.agents, agent)
                    await add_row(conn, self._tables.claims, customer_id, agent_id=agent_id, **row)
                else:
                    await change_row(conn, self._tables.claims, held, **row)
                await recording.within(conn)
            return to

        async with audited(self._audit, _act("take_over_claim" if take_over else "claim", proven)) as recording:
            return await again(once)

    async def renew(self, proven: ProvenAgent, generation: int, *, state: str | None = None) -> Claim:
        """keep a claim that is still this session's.

        :param proven: the agent
        :ptype proven: ProvenAgent
        :param generation: the claim's number
        :ptype generation: int
        :param state: what the session is doing, for whoever may write to it; ``None`` leaves what was said before
        :ptype state: str | None
        :return: the claim, with its new end
        :rtype: Claim
        :raises IdentityRefused: when it ran out, was ended or was taken over
        """
        async with audited(self._audit, _act("renew_claim", proven, generation), done=False):
            to = await self._change(proven, generation, lambda now: now + self._lasts, state=state)
        return Claim(generation, to)

    async def end(self, proven: ProvenAgent, generation: int) -> None:
        """give a claim up, so that the next session need not wait or take over.

        :param proven: the agent
        :ptype proven: ProvenAgent
        :param generation: the claim's number
        :ptype generation: int
        :return: nothing
        :rtype: None
        :raises IdentityRefused: when it was over already
        """
        async with audited(self._audit, _act("end_claim", proven, generation)) as recording:
            await self._change(proven, generation, lambda _now: _ENDED, recording)

    async def check(self, proven: ProvenAgent, generation: int) -> None:
        """refuse what a session sends unless it is the agent now.

        :param proven: the agent
        :ptype proven: ProvenAgent
        :param generation: the number the session named
        :ptype generation: int
        :return: nothing
        :rtype: None
        :raises IdentityRefused: when its claim ran out, was ended or was taken over
        """
        async with audited(self._audit, _act("check_claim", proven, generation), done=False):
            await self._current(proven, generation)

    async def _current(self, proven: ProvenAgent, generation: int) -> dict[str, Any]:
        """the row of a claim that stands.

        :param proven: the agent
        :ptype proven: ProvenAgent
        :param generation: the claim's number
        :ptype generation: int
        :return: the row
        :rtype: dict[str, Any]
        :raises IdentityRefused: when it does not
        """
        held = await claim_row(self._tables.claims, proven.agent.customer_id, proven.agent.agent_id)
        if held is None or held["generation"] != generation or held["expires_at"] <= datetime.now(UTC):
            raise IdentityRefused(
                IdentityRefusal.CLAIM_LOST,
                "this session is no longer this agent: its claim ran out or another took over",
            )
        return held

    async def _change(
        self,
        proven: ProvenAgent,
        generation: int,
        to: Callable[[datetime], datetime],
        recording: Recording | None = None,
        *,
        state: str | None = None,
    ) -> datetime:
        """move the end of a claim that stands.

        :param proven: the agent
        :ptype proven: ProvenAgent
        :param generation: the claim's number
        :ptype generation: int
        :param to: its new end, given the time
        :ptype to: Callable[[datetime], datetime]
        :param recording: what records it with it; ``None`` when it is not recorded
        :ptype recording: Recording | None
        :param state: what the session is doing; ``None`` leaves it
        :ptype state: str | None
        :return: its new end
        :rtype: datetime
        :raises IdentityRefused: when it does not stand
        """

        async def once() -> datetime:
            held = await self._current(proven, generation)
            expires_at = to(datetime.now(UTC))
            session = held["session"] if state is None else held["session"] | {"state": state}
            async with self._tables.claims.required_l3_pool.acquire() as conn, CallerTransaction(conn):
                await change_row(conn, self._tables.claims, held, expires_at=expires_at, session=session)
                if recording is not None:
                    await recording.within(conn)
            return expires_at

        return await again(once)


def _act(name: str, proven: ProvenAgent, generation: int | None = None) -> Act:
    """what an agent asked for, as the audit trail names it.

    :param name: what
    :ptype name: str
    :param proven: the agent
    :ptype proven: ProvenAgent
    :param generation: the claim's number, when it named one
    :ptype generation: int | None
    :return: the act
    :rtype: Act
    """
    agent = proven.agent
    return Act(
        name=name,
        customer_id=agent.customer_id,
        by_user=agent.owner_user_id,
        by_agent=agent.agent_id,
        agent_id=agent.agent_id,
        generation=generation,
    )
