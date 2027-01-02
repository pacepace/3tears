"""who an agent proved to be, why one is refused, and how whoever serves it over an open connection hears that it ended."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from threetears.messaging.model import Agent

__all__ = ["IdentityRefusal", "IdentityRefused", "ProvenAgent", "until_refused"]


class IdentityRefusal(StrEnum):
    """why an agent, or a person's machine, was refused, and so what it does next.

    :cvar BAD_CODE: its person makes another code. Unknown, used and expired codes are not told apart
    :cvar BAD_PROOF: the connector signs a new proof
    :cvar BAD_KEY: the key was revoked or never registered: trying again is no use, and its person is told
    :cvar BAD_TOKEN: it gets another token
    :cvar CLAIMED: another session is the agent now
    :cvar CLAIM_LOST: this session is the agent no longer: it claims again, or stops
    :cvar TRY_AGAIN: nothing is wrong with it, and the same request works a little later
    """

    BAD_CODE = "bad_code"
    BAD_PROOF = "bad_proof"
    BAD_KEY = "bad_key"
    BAD_TOKEN = "bad_token"  # noqa: S105 - a word for a program, not a token
    CLAIMED = "claimed"
    CLAIM_LOST = "claim_lost"
    TRY_AGAIN = "try_again"


class IdentityRefused(Exception):
    """an agent refused. The text may be shown to it, and holds nothing secret.

    :ivar refusal: why, for a program
    """

    def __init__(self, refusal: IdentityRefusal, message: str) -> None:
        """say why.

        :param refusal: why, for a program
        :ptype refusal: IdentityRefusal
        :param message: why, for the agent and its person
        :ptype message: str
        """
        super().__init__(message)
        self.refusal = refusal


@dataclass(frozen=True, slots=True)
class ProvenAgent:
    """an agent that proved who it is. Only :meth:`~threetears.messaging.agent_keys.AgentKeys.prove` makes one.

    :ivar agent: the agent, its customer and its owner, as the directory has them
    :ivar thumbprint: the key it proved it holds
    :ivar expires_at: when its token runs out
    """

    agent: Agent
    thumbprint: str
    expires_at: datetime


async def until_refused(
    check: Callable[[], Awaitable[object]], *, look_every: timedelta = timedelta(seconds=1)
) -> IdentityRefused:
    """wait until a check refuses: how an open connection hears that its key was revoked or its claim taken over.

    Whoever holds the connection runs this beside it and closes the connection when it returns, **or raises**: an error
    means that nobody could tell, and a connection nobody can vouch for is closed too. ::

        await until_refused(lambda: keys.still_proven(proven))
        await until_refused(lambda: claims.check(proven, generation))

    It looks in the database, so a key revoked on any pod ends connections on all of them, with no message that can be lost.

    :param check: the check, which raises :class:`IdentityRefused` to refuse
    :ptype check: Callable[[], Awaitable[object]]
    :param look_every: how often it is asked, and so how long a connection may outlive its key
    :ptype look_every: timedelta
    :return: the refusal
    :rtype: IdentityRefused
    """
    while True:
        try:
            await check()
        except IdentityRefused as refused:
            # NOSILENT: the refusal is this function's answer
            return refused
        await asyncio.sleep(look_every.total_seconds())
