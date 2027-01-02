"""agent messaging: who has which inbox, who works it and who may contact it, and sending and answering by those rules.

- :class:`MessageDirectory` -- the commands, each refused to whoever is not in charge, each all or nothing
- :class:`Messenger` -- sending, answering and closing, each checked and each refusal recorded
- :class:`MessageRights` -- who may send, take, answer and approve; what the request broker asks
- :class:`DirectoryTables` -- the collections they read and write
- :func:`ensure_message_roles` and :func:`register_messaging` -- the roles and the tables, made before the first command

Every right is ``agent-acl``'s: a grant to a group on a ``message`` namespace.
"""

from __future__ import annotations

from threetears.messaging.directory import DirectoryTables, MessageDirectory
from threetears.messaging.messenger import Messenger
from threetears.messaging.migrations import register_messaging
from threetears.messaging.model import (
    Agent,
    DirectoryRefused,
    Grant,
    Inbox,
    Message,
    Person,
    Refusal,
    RightsUnknown,
    Space,
    Speaker,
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

__all__ = [
    "MESSAGE_CATALOG",
    "MESSAGE_NAMESPACE_TYPE",
    "Agent",
    "DirectoryRefused",
    "DirectoryTables",
    "Grant",
    "Inbox",
    "Message",
    "MessageAction",
    "MessageDirectory",
    "MessageRights",
    "MessageRole",
    "Messenger",
    "Person",
    "Refusal",
    "RightsUnknown",
    "Space",
    "Speaker",
    "ensure_message_roles",
    "inbox_address",
    "register_messaging",
    "stored_name",
]
