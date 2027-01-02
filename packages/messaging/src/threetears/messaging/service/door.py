"""who a call is from: a person by the token this service gave them for their key or by a trusted issuer's, an agent by the one
this service gave it for its own.

An agent's call also names the number of its claim, which is checked each time. Whose agent it is, and which customer's, is the
directory's to say. Nothing a caller writes in a body or a header decides it.

No token, code or proof is ever logged.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final
from uuid import UUID

from threetears.iam.tokens import SessionClaims, TokenError
from threetears.iam.trusted_issuers import TrustedIssuers

from threetears.messaging.agent_keys import AgentKeys
from threetears.messaging.claims import AgentClaims
from threetears.messaging.identity import ProvenAgent
from threetears.messaging.model import KeyPurpose, Person, Speaker
from threetears.messaging.person_keys import PersonKeys
from threetears.messaging.service.refusals import CallRefused

__all__ = ["AgentCaller", "Door"]

#: the header an agent's call names its claim's number in
_CLAIM_HEADER: Final[str] = "x-agent-claim"

#: the header a system agent's call carries the token of the person it acts for in
_ACTING_FOR_HEADER: Final[str] = "x-acting-for"

_BEARER: Final[str] = "bearer "


@dataclass(frozen=True, slots=True)
class AgentCaller:
    """an agent that called, and the claim it called under.

    :ivar proven: the agent
    :ivar generation: its claim's number, checked already; 0 for the one call that makes a claim
    :ivar acts_for: the person a system agent acts for, or ``None``
    """

    proven: ProvenAgent
    generation: int
    acts_for: UUID | None = None

    @property
    def speaker(self) -> Speaker:
        """the agent, as who sends and answers.

        :return: the speaker
        :rtype: Speaker
        """
        agent = self.proven.agent
        return Speaker(agent.customer_id, self.acts_for, agent.agent_id)


class Door:
    """finds out who calls."""

    def __init__(self, issuers: TrustedIssuers, people: PersonKeys, keys: AgentKeys, claims: AgentClaims) -> None:
        """know callers by these.

        :param issuers: who else signs people in
        :ptype issuers: TrustedIssuers
        :param people: how people prove themselves by a key
        :ptype people: PersonKeys
        :param keys: how agents prove themselves
        :ptype keys: AgentKeys
        :param claims: which session is each agent
        :ptype claims: AgentClaims
        """
        self._issuers = issuers
        self._people = people
        self._keys = keys
        self._claims = claims

    async def person(
        self, headers: Mapping[str, str], *, writes: bool, least: KeyPurpose = KeyPurpose.MANAGE
    ) -> Person:
        """the person who calls.

        :param headers: the call's headers, their names in lower case
        :ptype headers: Mapping[str, str]
        :param writes: whether the call changes something
        :ptype writes: bool
        :param least: what a key has to be for, at least
        :ptype least: KeyPurpose
        :return: the person
        :rtype: Person
        :raises CallRefused: when there is no token, or it may not do this
        :raises IdentityRefused: when the key its token was got for is over
        :raises TokenError: when the token is refused
        """
        token = _bearer(headers.get("authorization"))
        if self._people.made(token):
            person = await self._people.prove(token)
            if not person.purpose.covers(least):
                raise CallRefused(
                    "key_may_not", f"this key is for {person.purpose}, and for nothing else of its person's", 403
                )
            return person
        return _person_of(await self._issuers.verify(token), writes=writes)

    async def agent(self, headers: Mapping[str, str], *, claimed: bool = True) -> AgentCaller:
        """the agent that calls.

        :param headers: the call's headers, their names in lower case
        :ptype headers: Mapping[str, str]
        :param claimed: whether its session must be the agent already: every call but the one that claims it
        :ptype claimed: bool
        :return: the agent
        :rtype: AgentCaller
        :raises CallRefused: when there is no token, or it names no claim
        :raises IdentityRefused: when its token, its key or its claim is over
        """
        proven = await self._keys.prove(_bearer(headers.get("authorization")))
        if not claimed:
            return AgentCaller(proven, 0)
        named = headers.get(_CLAIM_HEADER, "")
        if not (named.isascii() and named.isdigit() and len(named) < 19):
            raise CallRefused(
                "claim_needed", "an agent's call names its claim's number in the X-Agent-Claim header: claim first", 409
            )
        await self._claims.check(proven, int(named))
        acting_for = headers.get(_ACTING_FOR_HEADER)
        return AgentCaller(proven, int(named), None if acting_for is None else await self._acts_for(proven, acting_for))

    async def _acts_for(self, proven: ProvenAgent, header: str) -> UUID:
        """the person a system agent acts for, named by that person's own token and never by the agent's word.

        :param proven: the agent
        :ptype proven: ProvenAgent
        :param header: the token
        :ptype header: str
        :return: the person
        :rtype: UUID
        :raises CallRefused: for an agent that is somebody's, a person of another customer, or a token got for a person's key
        """
        token = _bearer(header)
        if self._people.made(token):
            # it opens everything that is the person's, and was got on their machine: it is for no agent to hold
            raise CallRefused(
                "may_not_act_for",
                "a token got for a person's own key is that person's alone: an agent acts for somebody by a token of a"
                " trusted issuer",
                403,
            )
        person = _person_of(await self._issuers.verify(token), writes=True)
        if proven.agent.owner_user_id is not None or person.customer_id != proven.agent.customer_id:
            raise CallRefused(
                "may_not_act_for", "only a system agent acts for somebody, and only for its customer's", 403
            )
        return person.user_id

    async def either(self, headers: Mapping[str, str], *, writes: bool) -> Person | AgentCaller:
        """the person or the agent that calls.

        :param headers: the call's headers, their names in lower case
        :ptype headers: Mapping[str, str]
        :param writes: whether the call changes something
        :ptype writes: bool
        :return: who
        :rtype: Person | AgentCaller
        :raises CallRefused: as :meth:`person` and :meth:`agent` do
        """
        # an agent says so by naming its claim. One that does not is refused as a person, its token being no issuer's
        if _CLAIM_HEADER in headers:
            return await self.agent(headers)
        return await self.person(headers, writes=writes)


def _bearer(header: str | None) -> str:
    """the token in a header.

    :param header: the header, or ``None``
    :ptype header: str | None
    :return: the token
    :rtype: str
    :raises CallRefused: when there is none
    """
    if header is None or not header.lower().startswith(_BEARER):
        raise CallRefused("no_token", "this call needs a token: Authorization: Bearer <token>", 401)
    return header[len(_BEARER) :].strip()


def _person_of(claims: SessionClaims, *, writes: bool) -> Person:
    """the person a verified token is for.

    :param claims: the token's claims
    :ptype claims: SessionClaims
    :param writes: whether the call changes something
    :ptype writes: bool
    :return: the person
    :rtype: Person
    :raises CallRefused: for a token that may only look, when the call changes something
    :raises TokenError: for a token tied to a key, or whose ids are not ids
    """
    if claims.cnf is not None:
        raise TokenError("the token is tied to a key, and this service takes no proof of one from a person.")
    if claims.act_restriction is not None and writes:
        raise CallRefused("only_looking", "this sign-in may look and not change anything", 403)
    try:
        return Person(UUID(claims.customer_id), UUID(claims.sub))
    except TypeError, ValueError, AttributeError:
        raise TokenError("the token names no person and customer this service can know.") from None
