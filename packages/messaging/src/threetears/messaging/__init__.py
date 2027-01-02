"""the directory of an agent messaging service: who has which inbox, who works it, and who may contact it.

- :class:`MessageDirectory` -- the commands, each refused to whoever is not in charge, each all or nothing
- :class:`DirectoryTables` -- the collections they read and write
- :func:`ensure_message_roles` and :func:`register_messaging` -- the roles and the tables, made before the first command

Every right is ``agent-acl``'s: a grant to a group on a ``message`` namespace.
"""

from __future__ import annotations

from threetears.messaging.directory import DirectoryTables, MessageDirectory
from threetears.messaging.migrations import register_messaging
from threetears.messaging.model import Agent, DirectoryRefused, Grant, Inbox, Person, Refusal, Space
from threetears.messaging.permissions import (
    MESSAGE_CATALOG,
    MESSAGE_NAMESPACE_TYPE,
    MessageAction,
    MessageRole,
    ensure_message_roles,
    stored_name,
)

__all__ = [
    "MESSAGE_CATALOG",
    "MESSAGE_NAMESPACE_TYPE",
    "Agent",
    "DirectoryRefused",
    "DirectoryTables",
    "Grant",
    "Inbox",
    "MessageAction",
    "MessageDirectory",
    "MessageRole",
    "Person",
    "Refusal",
    "Space",
    "ensure_message_roles",
    "register_messaging",
    "stored_name",
]
