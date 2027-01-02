"""what the directory holds and refuses, as its callers see it."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from threetears.agent.acl import Namespace

from threetears.messaging.permissions import MESSAGE_NAMESPACE_TYPE, MessageRole, stored_name

__all__ = ["Agent", "DirectoryRefused", "Grant", "Inbox", "Person", "Refusal", "Space"]


@dataclass(frozen=True, slots=True)
class Person:
    """a person, in the customer they signed in to. Whoever builds one has checked that it is them.

    :ivar customer_id: the customer
    :ivar user_id: the person
    """

    customer_id: UUID
    user_id: UUID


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


@dataclass(frozen=True, slots=True)
class Inbox:
    """somewhere to send messages to.

    :ivar customer_id: the customer
    :ivar inbox_id: the inbox, and its namespace
    :ivar space_id: the space it is in
    :ivar name: its readable name, ``ann/reviewer``
    :ivar workers_group_id: the group that works it
    :ivar people_added: the people added to work it themselves, and not only because an agent of theirs does
    """

    customer_id: UUID
    inbox_id: UUID
    space_id: UUID
    name: str
    workers_group_id: UUID
    people_added: frozenset[UUID]

    @property
    def namespace(self) -> Namespace:
        """the namespace a grant on the inbox names.

        :return: the namespace
        :rtype: Namespace
        """
        return _namespace(self.customer_id, self.inbox_id, stored_name(self.space_id, self.inbox_id))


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
