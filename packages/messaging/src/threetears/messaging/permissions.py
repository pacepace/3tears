"""the ``message`` namespace type: its names, its actions, and the five roles that grant them.

An inbox is a namespace of type ``message`` named ``messages.<space>.<inbox>``, and the space it is in is one too,
``messages.<space>``, so a grant on a space and everything beneath it is ``agent-acl``'s subtree grant. Both names are made
of ids: access is matched on them, so they never clash and never change. People see the directory's readable names.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Final
from uuid import UUID

from threetears.agent.acl import RoleCollection, ensure_platform_role
from threetears.agent.acl.catalog import (
    ActionDescriptor,
    PermissionCatalog,
    ResourceTypeDescriptor,
    enforce_declared_permissions,
)
from threetears.core.namespaces import build_namespace_name

__all__ = [
    "MESSAGE_CATALOG",
    "MESSAGE_NAMESPACE_TYPE",
    "MessageAction",
    "MessageRole",
    "ensure_message_roles",
    "named_id",
    "stored_name",
]

#: the namespace type of an inbox and of a space
MESSAGE_NAMESPACE_TYPE: Final[str] = "message"

#: the first word of every such namespace's stored name
_NAME_PREFIX: Final[str] = "messages"


class MessageAction(StrEnum):
    """what a grant on an inbox can allow."""

    WORK = "message.work"
    SEND = "message.send"
    ASK_APPROVAL = "message.ask_approval"
    APPROVE = "message.approve"
    READ = "message.read"
    MANAGE = "message.manage"


class MessageRole(StrEnum):
    """the roles, by the names their rows carry: platform roles share one list of names, so each says whose it is."""

    WORKER = "MessageWorker"
    SENDER = "MessageSender"
    APPROVER = "MessageApprover"
    READER = "MessageReader"
    MANAGER = "MessageManager"


#: what each role allows
_ROLE_ACTIONS: Final[Mapping[MessageRole, tuple[MessageAction, ...]]] = MappingProxyType(
    {
        MessageRole.WORKER: (MessageAction.WORK,),
        MessageRole.SENDER: (MessageAction.SEND, MessageAction.ASK_APPROVAL),
        MessageRole.APPROVER: (MessageAction.APPROVE,),
        MessageRole.READER: (MessageAction.READ,),
        MessageRole.MANAGER: tuple(MessageAction),
    }
)

_DESCRIPTIONS: Final[Mapping[MessageRole, str]] = MappingProxyType(
    {
        MessageRole.WORKER: "Takes an inbox's messages, answers them and speaks as it.",
        MessageRole.SENDER: "Sends an inbox messages and questions, and asks it for approvals.",
        MessageRole.APPROVER: "Gives the approvals an inbox is asked for.",
        MessageRole.READER: "Reads an inbox's messages without working it.",
        MessageRole.MANAGER: "Works, reads, approves for and is in charge of an inbox: who works it and who may contact it.",
    }
)

#: the actions declared, for a host that shows or checks every application's
MESSAGE_CATALOG: Final[PermissionCatalog] = PermissionCatalog(
    entries=(
        ResourceTypeDescriptor(
            application="messaging",
            resource_type=MESSAGE_NAMESPACE_TYPE,
            label="Inbox",
            description="An inbox agents and people are messaged at, or the space a set of them is in.",
            actions=(
                ActionDescriptor(name=MessageAction.WORK, label="Take and answer its messages, and speak as it"),
                ActionDescriptor(name=MessageAction.SEND, label="Send it a message or a question"),
                ActionDescriptor(name=MessageAction.ASK_APPROVAL, label="Ask it for an approval"),
                ActionDescriptor(name=MessageAction.APPROVE, label="Give an approval it is asked for"),
                ActionDescriptor(name=MessageAction.READ, label="Read its messages"),
                ActionDescriptor(name=MessageAction.MANAGE, label="Change who works it and who may contact it"),
            ),
        ),
    )
)


def stored_name(space_id: UUID, inbox_id: UUID | None = None) -> str:
    """the namespace name of a space, or of an inbox in it.

    :param space_id: the space
    :ptype space_id: UUID
    :param inbox_id: the inbox, or ``None`` for the space itself
    :ptype inbox_id: UUID | None
    :return: ``messages.<space>`` or ``messages.<space>.<inbox>``
    :rtype: str
    """
    return build_namespace_name(_NAME_PREFIX, space_id.hex, *(() if inbox_id is None else (inbox_id.hex,)))


def named_id(name: str | None) -> UUID | None:
    """the id a stored name ends in: the inbox's, or the space's for a space's own.

    :param name: any namespace's name
    :ptype name: str | None
    :return: the id, or ``None`` for a name that is not one of these
    :rtype: UUID | None
    """
    first, _, rest = (name or "").partition(".")
    try:
        return UUID(hex=rest.rpartition(".")[2]) if first == _NAME_PREFIX else None
    except ValueError:
        # NOSILENT: a grant may name any namespace, and a name that ends in no id is none of these
        return None


async def ensure_message_roles(roles: RoleCollection) -> Mapping[MessageRole, UUID]:
    """the five roles' ids, each role made if it is not there: run when the service starts, before its first command.

    :param roles: the roles
    :ptype roles: RoleCollection
    :return: each role's id
    :rtype: Mapping[MessageRole, UUID]
    :raises RuntimeError: when a platform role already has one of the names and allows something else
    """
    ids: dict[MessageRole, UUID] = {}
    for role, actions in _ROLE_ACTIONS.items():
        permissions = {MESSAGE_NAMESPACE_TYPE: [str(action) for action in actions]}
        enforce_declared_permissions(permissions, MESSAGE_CATALOG)
        ids[role] = await ensure_platform_role(
            roles, name=role, description=_DESCRIPTIONS[role], permissions=permissions
        )
    held = {role.id: role.permissions for role in await roles.get_many(tuple(ids.values()))}
    for role, role_id in ids.items():
        expected = {MESSAGE_NAMESPACE_TYPE: frozenset(str(action) for action in _ROLE_ACTIONS[role])}
        found = {bucket: frozenset(actions) for bucket, actions in held.get(role_id, {}).items()}
        if found != expected:
            raise RuntimeError(f"the platform role {role} allows {found}, where messaging needs exactly {expected}")
    return MappingProxyType(ids)
