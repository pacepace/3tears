"""agent messaging: who has which inbox, who works it and who may contact it, and sending and answering by those rules.

- :class:`MessageDirectory` -- the commands, each refused to whoever is not in charge, each all or nothing
- :class:`Messenger` -- sending, answering and closing, each checked and each refusal recorded
- :class:`MessageControl` -- what people in charge do: pause, let go on, stop, retire, hand on
- :func:`look_after` -- what the service does by itself: time limits, and telling who waits
- :class:`MessageRights` -- who may send, take, answer and approve; what the request broker asks
- :class:`DirectoryTables` -- the collections they read and write
- :class:`AgentKeys` -- how an agent proves who it is: a one-time code, a key of its own, a ten-minute token
- :class:`AgentClaims` -- which session is an agent now, and the number that refuses every earlier one
- :func:`ensure_message_roles` and :func:`register_messaging` -- the roles and the tables, made before the first command

Every right is ``agent-acl``'s: a grant to a group on a ``message`` namespace.
"""

from __future__ import annotations

from threetears.messaging.agent_keys import AgentKeys, AgentToken
from threetears.messaging.claims import AgentClaims, Claim
from threetears.messaging.control import MessageControl
from threetears.messaging.directory import DirectoryTables, MessageDirectory
from threetears.messaging.identity import IdentityRefusal, IdentityRefused, ProvenAgent, until_refused
from threetears.messaging.messenger import Messenger
from threetears.messaging.migrations import register_messaging
from threetears.messaging.model import (
    Agent,
    DirectoryRefused,
    Grant,
    Inbox,
    Limits,
    Message,
    OpenQuestion,
    Person,
    Refusal,
    RightsUnknown,
    Space,
    Speaker,
    Standing,
    Turn,
    TurnEnd,
    TurnOpener,
)
from threetears.messaging.permissions import (
    MESSAGE_CATALOG,
    MESSAGE_NAMESPACE_TYPE,
    MessageAction,
    MessageRole,
    ensure_message_roles,
    stored_name,
)
from threetears.messaging.rights import MessageRights, inbox_address
from threetears.messaging.upkeep import UPKEEP_JOB, ensure_upkeep, look_after, upkeep_dispatch

__all__ = [
    "MESSAGE_CATALOG",
    "MESSAGE_NAMESPACE_TYPE",
    "UPKEEP_JOB",
    "Agent",
    "AgentClaims",
    "AgentKeys",
    "AgentToken",
    "Claim",
    "DirectoryRefused",
    "DirectoryTables",
    "Grant",
    "IdentityRefusal",
    "IdentityRefused",
    "Inbox",
    "Limits",
    "Message",
    "MessageAction",
    "MessageControl",
    "MessageDirectory",
    "MessageRights",
    "MessageRole",
    "Messenger",
    "OpenQuestion",
    "Person",
    "ProvenAgent",
    "Refusal",
    "RightsUnknown",
    "Space",
    "Speaker",
    "Standing",
    "Turn",
    "TurnEnd",
    "TurnOpener",
    "ensure_message_roles",
    "ensure_upkeep",
    "inbox_address",
    "look_after",
    "register_messaging",
    "stored_name",
    "until_refused",
    "upkeep_dispatch",
]
