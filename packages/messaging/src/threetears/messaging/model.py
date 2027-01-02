"""what the directory holds and refuses, who speaks and what they send, as callers see it."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from threetears.agent.acl import Namespace
from threetears.conversations.requests import Address, AnswerShape, OnTimeout, RequestKind

from threetears.messaging.permissions import MESSAGE_NAMESPACE_TYPE, MessageRole, stored_name

__all__ = [
    "Agent",
    "DirectoryRefused",
    "Grant",
    "Inbox",
    "Message",
    "Person",
    "Refusal",
    "RightsUnknown",
    "Space",
    "Speaker",
]


@dataclass(frozen=True, slots=True)
class Person:
    """a person, in the customer they signed in to. Whoever builds one has checked that it is them.

    :ivar customer_id: the customer
    :ivar user_id: the person
    """

    customer_id: UUID
    user_id: UUID


@dataclass(frozen=True, slots=True)
class Speaker:
    """who sends, answers or closes: a person, or an agent. Whoever builds one has checked that it is them.

    An agent's owner is not said here: the directory knows it, so leaving it out changes nothing.

    :ivar customer_id: the customer
    :ivar user_id: the person; for a system agent, the one it acts for when a trusted issuer's token named them
    :ivar agent_id: the agent, or ``None`` for a person
    """

    customer_id: UUID
    user_id: UUID | None = None
    agent_id: UUID | None = None

    def __post_init__(self) -> None:
        """refuse a speaker that is nobody.

        :return: nothing
        :rtype: None
        :raises ValueError: when neither is named
        """
        if self.user_id is None and self.agent_id is None:
            raise ValueError("a speaker is a person or an agent")

    @property
    def address(self) -> Address:
        """who is recorded as having spoken: the agent, never the person behind it.

        :return: the address
        :rtype: Address
        """
        if self.agent_id is not None:
            return Address.agent(self.agent_id)
        assert self.user_id is not None
        return Address.user(self.user_id)


@dataclass(frozen=True, slots=True)
class Message:
    """what somebody sends. Who sends it, to where, and who may settle it are not theirs to say here.

    :ivar kind: a message, a question or an approval
    :ivar text: the words
    :ivar conversation_id: the conversation it belongs to, or ``None``
    :ivar payload: an approval's action requests
    :ivar answer_shape: what an answer looks like; by kind when ``None``
    :ivar policy: whose answers settle it, by the name of a registered policy
    :ivar policy_args: that policy's arguments
    :ivar details: fields of the sender's own
    :ivar expires_at: when it runs out, or ``None``
    :ivar on_timeout: what running out does; by kind when ``None``
    :ivar dedupe_key: one pending question with this key at a time, or ``None``
    :ivar request_id: an id of the sender's choosing, so a send tried again is one send; ``None`` for a new one
    """

    kind: RequestKind
    text: str
    conversation_id: UUID | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)
    answer_shape: AnswerShape | None = None
    policy: str = "any"
    policy_args: Mapping[str, Any] = field(default_factory=dict)
    details: Mapping[str, Any] = field(default_factory=dict)
    expires_at: datetime | None = None
    on_timeout: OnTimeout | None = None
    dedupe_key: str | None = None
    request_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class Space:
    """a set of inboxes with the same people in charge: a person's, or ``system``.

    :ivar customer_id: the customer
    :ivar space_id: the space, and its namespace
    :ivar name: its readable name, the first half of each of its inboxes'
    :ivar owner_user_id: whose it is; ``None`` for ``system``
    :ivar managers_group_id: the group in charge of it
    :ivar agents_group_id: the group every agent of the person is in; ``None`` for ``system``
    :ivar removed: whether its person was removed
    """

    customer_id: UUID
    space_id: UUID
    name: str
    owner_user_id: UUID | None
    managers_group_id: UUID
    agents_group_id: UUID | None
    removed: bool

    @property
    def namespace(self) -> Namespace:
        """the namespace a grant on the space names.

        :return: the namespace
        :rtype: Namespace
        """
        return _namespace(self.customer_id, self.space_id, stored_name(self.space_id))

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Space:
        """a space from its row.

        :param row: the row
        :ptype row: Mapping[str, Any]
        :return: the space
        :rtype: Space
        """
        return cls(
            customer_id=row["customer_id"],
            space_id=row["space_id"],
            name=row["name"],
            owner_user_id=row["owner_user_id"],
            managers_group_id=row["managers_group_id"],
            agents_group_id=row["agents_group_id"],
            removed=row["date_removed"] is not None,
        )


@dataclass(frozen=True, slots=True)
class Inbox:
    """somewhere to send messages to.

    :ivar customer_id: the customer
    :ivar inbox_id: the inbox, and its namespace
    :ivar space_id: the space it is in
    :ivar name: its readable name, ``ann/reviewer``
    :ivar workers_group_id: the group that works it
    :ivar topic: whether a message to it goes to every agent working it, in place of the one that takes it
    :ivar people_added: the people added to work it themselves, and not only because an agent of theirs does
    """

    customer_id: UUID
    inbox_id: UUID
    space_id: UUID
    name: str
    workers_group_id: UUID
    topic: bool
    people_added: frozenset[UUID]

    @property
    def namespace(self) -> Namespace:
        """the namespace a grant on the inbox names.

        :return: the namespace
        :rtype: Namespace
        """
        return _namespace(self.customer_id, self.inbox_id, stored_name(self.space_id, self.inbox_id))

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Inbox:
        """an inbox from its row.

        :param row: the row
        :ptype row: Mapping[str, Any]
        :return: the inbox
        :rtype: Inbox
        """
        return cls(
            customer_id=row["customer_id"],
            inbox_id=row["inbox_id"],
            space_id=row["space_id"],
            name=row["name"],
            workers_group_id=row["workers_group_id"],
            topic=row["topic"],
            people_added=frozenset(UUID(user_id) for user_id in row["people_added"]),
        )


@dataclass(frozen=True, slots=True)
class Agent:
    """an agent.

    :ivar customer_id: the customer
    :ivar agent_id: the agent
    :ivar name: its name, and its first inbox's within the space
    :ivar owner_user_id: whose it is; ``None`` for a system agent, which is nobody's
    :ivar space_id: the space its first inbox is in
    :ivar inbox_id: its first inbox
    :ivar removed: whether it was removed, with its person
    """

    customer_id: UUID
    agent_id: UUID
    name: str
    owner_user_id: UUID | None
    space_id: UUID
    inbox_id: UUID
    removed: bool

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Agent:
        """an agent from its row.

        :param row: the row
        :ptype row: Mapping[str, Any]
        :return: the agent
        :rtype: Agent
        """
        return cls(
            customer_id=row["customer_id"],
            agent_id=row["agent_id"],
            name=row["name"],
            owner_user_id=row["owner_user_id"],
            space_id=row["space_id"],
            inbox_id=row["inbox_id"],
            removed=row["date_removed"] is not None,
        )


@dataclass(frozen=True, slots=True)
class Grant:
    """something a person let somebody do, for whoever removes that person to keep or take back.

    :ivar grant_id: the grant
    :ivar group_id: the group it was given to
    :ivar role_id: the role it gives
    :ivar on: the inbox or space it is on
    :ivar on_name: that inbox's or space's readable name
    """

    grant_id: UUID
    group_id: UUID
    role_id: UUID
    on: UUID
    on_name: str


class Refusal(StrEnum):
    """why a command was refused. :attr:`NOT_YOURS` is also the answer for an id that is another customer's, or nobody's."""

    NOT_YOURS = "not_yours"
    BEYOND_YOURS = "beyond_yours"
    BAD_NAME = "bad_name"
    NAME_TAKEN = "name_taken"
    NOT_SET_UP = "not_set_up"
    NOBODY = "nobody"
    REMOVED = "removed"
    WRONG_ROLE = "wrong_role"
    OWN_SPACE = "own_space"
    WHOLE_SPACE = "whole_space"
    UNDECIDED_GRANTS = "undecided_grants"
    LAST_ADMINISTRATOR = "last_administrator"
    HAS_A_KEY = "has_a_key"


class RightsUnknown(Exception):
    """what somebody may do could not be read. It is not a no: nothing is taken from anyone for it."""


class DirectoryRefused(Exception):
    """a command refused; nothing was written.

    :ivar refusal: why, for a program
    """

    def __init__(self, refusal: Refusal, message: str) -> None:
        """say why.

        :param refusal: why, for a program
        :ptype refusal: Refusal
        :param message: why, for a person
        :ptype message: str
        """
        super().__init__(message)
        self.refusal = refusal

    @classmethod
    def beyond(cls, role: MessageRole, on: str) -> DirectoryRefused:
        """the refusal of a grant of more than its giver holds.

        :param role: the role they tried to give
        :ptype role: MessageRole
        :param on: the readable name of what they tried to give it on
        :ptype on: str
        :return: the refusal
        :rtype: DirectoryRefused
        """
        return cls(Refusal.BEYOND_YOURS, f"{role} on {on} allows more than you hold there")


def _namespace(customer_id: UUID, namespace_id: UUID, name: str) -> Namespace:
    """a ``message`` namespace that no agent owns.

    :param customer_id: the customer
    :ptype customer_id: UUID
    :param namespace_id: its id
    :ptype namespace_id: UUID
    :param name: its stored name
    :ptype name: str
    :return: the namespace
    :rtype: Namespace
    """
    return Namespace(
        id=namespace_id,
        customer_id=customer_id,
        namespace_type=MESSAGE_NAMESPACE_TYPE,
        owner_agent_id=None,
        owner_namespace=None,
        name=name,
    )
