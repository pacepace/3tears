"""
proving who answers.

an answer is only as good as the proof of who gave it. the broker takes a proof
-- whatever the consumer's door hands it -- and asks an :class:`AnswererVerifier`
to turn it into an :class:`Answerer` or refuse.

- a hub-style broker verifies a minted approval assertion: its own issuer, a
  short life, bound to the paused agent and the conversation. the paused agent's
  per-turn assertion carries the ordinary issuer and is refused by that pin, so
  the agent cannot approve its own pause as its user.
- an in-process consumer already knows its session's identity and uses
  :class:`SessionVerifier`, which accepts an :class:`Answerer` the consumer built
  from it.

whatever the verifier says, the broker itself refuses an agent answering its
own approval and an agent approving where agents may not
(:meth:`~threetears.conversations.requests.broker.RequestBroker.answer`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from threetears.conversations.requests.model import Address, ConversationRequest, RequestRefused

__all__ = [
    "Answerer",
    "AnswererVerifier",
    "SessionVerifier",
]


@dataclass(frozen=True)
class Answerer:
    """a proved answerer.

    :ivar address: ``user:<id>`` or ``agent:<id>``
    :ivar proved_by: a short tag for how it was proved (``session``, ``approval_assertion`` ...),
        stored with the answer
    """

    address: Address
    proved_by: str


class AnswererVerifier(Protocol):
    """turns a door's proof into an :class:`Answerer`, or refuses."""

    async def verify(self, proof: object, request: ConversationRequest) -> Answerer:
        """
        prove who answers ``request``.

        :param proof: what the door received (an assertion, a session)
        :ptype proof: object
        :param request: the request being answered, for binding checks
        :ptype request: ConversationRequest
        :return: the proved answerer
        :rtype: Answerer
        :raises RequestRefused: ``answerer_unproved`` when the proof does not hold
        """
        ...


class SessionVerifier:
    """an :class:`AnswererVerifier` for a consumer that already knows its session's identity.

    the proof is the :class:`Answerer` the consumer built from its own
    authenticated session. it is taken as given, so this verifier belongs only
    where the session is the process's own -- never behind a door a remote caller
    reaches.

    :param refuse_agents: refuse every agent answerer (an app whose asks are answered in person only)
    :ptype refuse_agents: bool
    """

    def __init__(self, *, refuse_agents: bool = False) -> None:
        """
        keep the in-person switch.

        :param refuse_agents: refuse every agent answerer
        :ptype refuse_agents: bool
        """
        self._refuse_agents = refuse_agents

    async def verify(self, proof: object, request: ConversationRequest) -> Answerer:
        """
        accept the session's :class:`Answerer`.

        :param proof: the session's answerer
        :ptype proof: object
        :param request: the request being answered (unused: the session is trusted)
        :ptype request: ConversationRequest
        :return: the answerer
        :rtype: Answerer
        :raises RequestRefused: ``answerer_unproved`` when the proof is not an :class:`Answerer`, or names an
            agent while agents are refused
        """
        if not isinstance(proof, Answerer):
            raise RequestRefused("answerer_unproved", "a session proof is the session's Answerer")
        if self._refuse_agents and proof.address.is_agent:
            raise RequestRefused("answerer_unproved", "answered in person only, never by an agent")
        return proof
