"""the directory's tables as 3tears collections: customers, spaces, names, inboxes, agents, their keys, their sessions' claims,
and the conversations.

Each row carries its customer, first in its key. A space's and an inbox's id is its namespace's id. Who may do what is not
here: it is ``agent-acl``'s groups, roles and grants, which :mod:`threetears.messaging.directory` writes beside these.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Final

from threetears.core.collections.schema_backed import (
    BIGINT_TYPE,
    BOOL_TYPE,
    DATETIMETZ_TYPE,
    JSONB_TYPE,
    STRING_TYPE,
    UUID_TYPE,
    Column,
    Index,
    SchemaBackedCollection,
    TableSchema,
)
from threetears.core.entities.base import BaseEntity
from threetears.core.eviction import Declared, Policy
from threetears.core.tenancy import tenant_column

__all__ = [
    "MessageAgentKeysCollection",
    "MessageAgentsCollection",
    "MessageClaimsCollection",
    "MessageConversationsCollection",
    "MessageCustomersCollection",
    "MessageInboxesCollection",
    "MessageNamesCollection",
    "MessagePersonKeysCollection",
    "DirectoryCollection",
    "MessageSpacesCollection",
]

_L1: Final = Declared(Policy.EVICTABLE, "rows cached on a read by key; a miss reads L2/L3 and refills")


class DirectoryCollection(SchemaBackedCollection[Any]):
    """what the directory's collections share."""

    def coerced(self, rows: Iterable[Any]) -> list[dict[str, Any]]:
        """rows read from the database by a keyed read, typed as the tiers hold them. Nothing is cached.

        :param rows: the rows read
        :ptype rows: Iterable[Any]
        :return: the rows
        :rtype: list[dict[str, Any]]
        """
        return [self._coerce_row(dict(row)) for row in rows]


class _ConversationsRow(BaseEntity):
    """one ``message_conversations`` row."""

    primary_key_field: str = "conversation_id"


class _CustomersRow(BaseEntity):
    """one ``message_customers`` row."""

    primary_key_field: str = "customer_id"


class _SpacesRow(BaseEntity):
    """one ``message_spaces`` row."""

    primary_key_field: str = "space_id"


class _NamesRow(BaseEntity):
    """one ``message_names`` row."""

    primary_key_field: str = "name"


class _InboxesRow(BaseEntity):
    """one ``message_inboxes`` row."""

    primary_key_field: str = "inbox_id"


class _AgentsRow(BaseEntity):
    """one ``message_agents`` row."""

    primary_key_field: str = "agent_id"


class _AgentKeysRow(BaseEntity):
    """one ``message_agent_keys`` row."""

    primary_key_field: str = "thumbprint"


class _PersonKeysRow(BaseEntity):
    """one ``message_person_keys`` row."""

    primary_key_field: str = "thumbprint"


class _ClaimsRow(BaseEntity):
    """one ``message_claims`` row."""

    primary_key_field: str = "agent_id"


class MessageCustomersCollection(DirectoryCollection):
    """one customer's directory: where its ``system`` space is, and how many commands changed it.

    The row is the directory's one lock. Every command reads it first and saves it over the version it read, so of two
    commands of one customer at once, one runs again and checks again.
    """

    tenancy = tenant_column("customer_id")
    primary_key_column: str | tuple[str, ...] = "customer_id"
    schema = TableSchema(
        name="message_customers",
        primary_key="customer_id",
        columns=[
            Column("customer_id", UUID_TYPE),
            Column("system_space_id", UUID_TYPE, immutable=True),
            Column("commands", BIGINT_TYPE),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            Column("date_updated", DATETIMETZ_TYPE),
        ],
        cas_column="date_updated",
        l1_eviction=_L1,
    )

    @property
    def table_name(self) -> str:
        """the table.

        :return: ``"message_customers"``
        :rtype: str
        """
        return "message_customers"

    @property
    def entity_class(self) -> type[BaseEntity]:
        """the row's entity.

        :return: the row class
        :rtype: type[BaseEntity]
        """
        return _CustomersRow


class MessageSpacesCollection(DirectoryCollection):
    """the spaces: one for each person, and ``system``.

    ``date_removed`` is set when its person is removed; the row, its name and its inboxes stay.
    """

    tenancy = tenant_column("customer_id")
    primary_key_column: str | tuple[str, ...] = ("customer_id", "space_id")
    schema = TableSchema(
        name="message_spaces",
        primary_key=("customer_id", "space_id"),
        columns=[
            Column("customer_id", UUID_TYPE, partition=True),
            Column("space_id", UUID_TYPE),
            Column("kind", STRING_TYPE, immutable=True),
            Column("name", STRING_TYPE, immutable=True),
            Column("owner_user_id", UUID_TYPE, nullable=True, immutable=True),
            Column("managers_group_id", UUID_TYPE, immutable=True),
            Column("agents_group_id", UUID_TYPE, nullable=True, immutable=True),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            Column("date_updated", DATETIMETZ_TYPE),
            Column("date_removed", DATETIMETZ_TYPE, nullable=True),
        ],
        cas_column="date_updated",
        indexes=(
            Index(
                "idx_message_spaces_owner",
                "customer_id",
                "owner_user_id",
                purpose="packages/messaging/src/threetears/messaging/rows.py::person_row",
                plan_test="packages/messaging/tests/integration/test_index_plans.py::test_a_person_s_space_is_read_by_its_owner",
            ),
        ),
        l1_eviction=_L1,
    )

    @property
    def table_name(self) -> str:
        """the table.

        :return: ``"message_spaces"``
        :rtype: str
        """
        return "message_spaces"

    @property
    def entity_class(self) -> type[BaseEntity]:
        """the row's entity.

        :return: the row class
        :rtype: type[BaseEntity]
        """
        return _SpacesRow


class MessageNamesCollection(DirectoryCollection):
    """every readable name a customer has ever used, each with the space or inbox it was given to.

    Rows are only added, so a name that was freed is never given to another.
    """

    tenancy = tenant_column("customer_id")
    primary_key_column: str | tuple[str, ...] = ("customer_id", "name")
    schema = TableSchema(
        name="message_names",
        primary_key=("customer_id", "name"),
        columns=[
            Column("customer_id", UUID_TYPE, partition=True),
            Column("name", STRING_TYPE),
            Column("names_id", UUID_TYPE, immutable=True),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
        ],
        on_conflict="raise",
        l1_eviction=_L1,
    )

    @property
    def table_name(self) -> str:
        """the table.

        :return: ``"message_names"``
        :rtype: str
        """
        return "message_names"

    @property
    def entity_class(self) -> type[BaseEntity]:
        """the row's entity.

        :return: the row class
        :rtype: type[BaseEntity]
        """
        return _NamesRow


class MessageInboxesCollection(DirectoryCollection):
    """the inboxes, each in one space.

    ``people_added`` holds the people added to work the inbox themselves, who stay when their last agent leaves it.
    ``topic`` is whether a message to it goes to every agent working it unless its sender says otherwise. ``held_by`` is the
    agent that works it now, of one only one agent works at a time (``one_agent``).
    """

    tenancy = tenant_column("customer_id")
    primary_key_column: str | tuple[str, ...] = ("customer_id", "inbox_id")
    schema = TableSchema(
        name="message_inboxes",
        primary_key=("customer_id", "inbox_id"),
        columns=[
            Column("customer_id", UUID_TYPE, partition=True),
            Column("inbox_id", UUID_TYPE),
            Column("space_id", UUID_TYPE, immutable=True),
            Column("name", STRING_TYPE),
            Column("workers_group_id", UUID_TYPE, immutable=True),
            Column("topic", BOOL_TYPE),
            Column("people_added", JSONB_TYPE),
            Column("wake_on_request", BOOL_TYPE),
            Column("one_agent", BOOL_TYPE),
            Column("held_by", UUID_TYPE, nullable=True),
            Column("paused_by", UUID_TYPE, nullable=True),
            Column("date_retired", DATETIMETZ_TYPE, nullable=True),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            Column("date_updated", DATETIMETZ_TYPE),
        ],
        cas_column="date_updated",
        l1_eviction=_L1,
    )

    @property
    def table_name(self) -> str:
        """the table.

        :return: ``"message_inboxes"``
        :rtype: str
        """
        return "message_inboxes"

    @property
    def entity_class(self) -> type[BaseEntity]:
        """the row's entity.

        :return: the row class
        :rtype: type[BaseEntity]
        """
        return _InboxesRow


class MessageAgentsCollection(DirectoryCollection):
    """the agents. Whether one is a person's or the system's, and whose, is fixed when it is added."""

    tenancy = tenant_column("customer_id")
    primary_key_column: str | tuple[str, ...] = ("customer_id", "agent_id")
    schema = TableSchema(
        name="message_agents",
        primary_key=("customer_id", "agent_id"),
        columns=[
            Column("customer_id", UUID_TYPE, partition=True),
            Column("agent_id", UUID_TYPE),
            Column("kind", STRING_TYPE, immutable=True),
            Column("name", STRING_TYPE, immutable=True),
            Column("owner_user_id", UUID_TYPE, nullable=True, immutable=True),
            Column("space_id", UUID_TYPE, immutable=True),
            Column("inbox_id", UUID_TYPE, immutable=True),
            Column("paused_by", UUID_TYPE, nullable=True),
            Column("wakes_day", STRING_TYPE),
            Column("wakes", BIGINT_TYPE),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            Column("date_updated", DATETIMETZ_TYPE),
            Column("date_removed", DATETIMETZ_TYPE, nullable=True),
            Column("for_session", BOOL_TYPE, nullable=True, immutable=True),
        ],
        cas_column="date_updated",
        indexes=(
            Index(
                "idx_message_agents_owner",
                "customer_id",
                "owner_user_id",
                purpose="packages/messaging/src/threetears/messaging/directory.py::_CustomerReading.agents_of",
                plan_test="packages/messaging/tests/integration/test_index_plans.py::test_a_person_s_agents_are_read_by_their_owner",
            ),
        ),
        l1_eviction=_L1,
    )

    @property
    def table_name(self) -> str:
        """the table.

        :return: ``"message_agents"``
        :rtype: str
        """
        return "message_agents"

    @property
    def entity_class(self) -> type[BaseEntity]:
        """the row's entity.

        :return: the row class
        :rtype: type[BaseEntity]
        """
        return _AgentsRow


class MessageAgentKeysCollection(DirectoryCollection):
    """the public keys an agent proves itself with, by thumbprint. A revoked one stays, so it is never taken again."""

    tenancy = tenant_column("customer_id")
    primary_key_column: str | tuple[str, ...] = ("customer_id", "agent_id", "thumbprint")
    schema = TableSchema(
        name="message_agent_keys",
        primary_key=("customer_id", "agent_id", "thumbprint"),
        columns=[
            Column("customer_id", UUID_TYPE, partition=True),
            Column("agent_id", UUID_TYPE),
            Column("thumbprint", STRING_TYPE),
            Column("public_key", JSONB_TYPE, immutable=True),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            Column("date_updated", DATETIMETZ_TYPE),
            Column("date_revoked", DATETIMETZ_TYPE, nullable=True),
        ],
        cas_column="date_updated",
        l1_eviction=_L1,
    )

    @property
    def table_name(self) -> str:
        """the table.

        :return: ``"message_agent_keys"``
        :rtype: str
        """
        return "message_agent_keys"

    @property
    def entity_class(self) -> type[BaseEntity]:
        """the row's entity.

        :return: the row class
        :rtype: type[BaseEntity]
        """
        return _AgentKeysRow


class MessagePersonKeysCollection(DirectoryCollection):
    """the public keys a person proves themselves with, one for each machine of theirs, by thumbprint.

    ``name`` is the machine's, and ``added_by`` whoever made the code: the person, an administrator, or nobody for the
    service's own command. ``purpose`` is what it may be used for; empty is ``manage``. A revoked key stays, so it is never taken again.
    """

    tenancy = tenant_column("customer_id")
    primary_key_column: str | tuple[str, ...] = ("customer_id", "user_id", "thumbprint")
    schema = TableSchema(
        name="message_person_keys",
        primary_key=("customer_id", "user_id", "thumbprint"),
        columns=[
            Column("customer_id", UUID_TYPE, partition=True),
            Column("user_id", UUID_TYPE),
            Column("thumbprint", STRING_TYPE),
            Column("name", STRING_TYPE, immutable=True),
            Column("added_by", UUID_TYPE, nullable=True, immutable=True),
            Column("public_key", JSONB_TYPE, immutable=True),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            Column("date_updated", DATETIMETZ_TYPE),
            Column("date_revoked", DATETIMETZ_TYPE, nullable=True),
            Column("purpose", STRING_TYPE, nullable=True, immutable=True),
        ],
        cas_column="date_updated",
        l1_eviction=_L1,
    )

    @property
    def table_name(self) -> str:
        """the table.

        :return: ``"message_person_keys"``
        :rtype: str
        """
        return "message_person_keys"

    @property
    def entity_class(self) -> type[BaseEntity]:
        """the row's entity.

        :return: the row class
        :rtype: type[BaseEntity]
        """
        return _PersonKeysRow


class MessageClaimsCollection(DirectoryCollection):
    """which session is the agent now: one row an agent, its ``generation`` going up each time a session takes over."""

    tenancy = tenant_column("customer_id")
    primary_key_column: str | tuple[str, ...] = ("customer_id", "agent_id")
    schema = TableSchema(
        name="message_claims",
        primary_key=("customer_id", "agent_id"),
        columns=[
            Column("customer_id", UUID_TYPE, partition=True),
            Column("agent_id", UUID_TYPE),
            Column("generation", BIGINT_TYPE),
            Column("session", JSONB_TYPE),
            Column("expires_at", DATETIMETZ_TYPE),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            Column("date_updated", DATETIMETZ_TYPE),
        ],
        cas_column="date_updated",
        l1_eviction=_L1,
    )

    @property
    def table_name(self) -> str:
        """the table.

        :return: ``"message_claims"``
        :rtype: str
        """
        return "message_claims"

    @property
    def entity_class(self) -> type[BaseEntity]:
        """the row's entity.

        :return: the row class
        :rtype: type[BaseEntity]
        """
        return _ClaimsRow


class MessageConversationsCollection(DirectoryCollection):
    """the conversations: who is in each, whether it goes on, and the run of messages agents sent each other without a person.

    ``parties`` holds, for each inbox in it, who spoke as it and when last. A run that began in another conversation is
    counted there: ``counts_in`` names it, and is the conversation itself for most. ``messages`` only ever goes up; what has
    a number above ``allowed`` waits. ``words`` counts the same words of the run, by a digest and never as they are, since
    ``date_words``.
    """

    tenancy = tenant_column("customer_id")
    primary_key_column: str | tuple[str, ...] = ("customer_id", "conversation_id")
    schema = TableSchema(
        name="message_conversations",
        primary_key=("customer_id", "conversation_id"),
        columns=[
            Column("customer_id", UUID_TYPE, partition=True),
            Column("conversation_id", UUID_TYPE),
            Column("parties", JSONB_TYPE),
            Column("counts_in", UUID_TYPE),
            Column("messages", BIGINT_TYPE),
            Column("allowed", BIGINT_TYPE),
            Column("words", JSONB_TYPE),
            Column("date_last", DATETIMETZ_TYPE),
            Column("date_words", DATETIMETZ_TYPE, nullable=True),  # v003
            Column("paused_by", UUID_TYPE, nullable=True),
            Column("closed_by", STRING_TYPE, nullable=True),
            Column("date_closed", DATETIMETZ_TYPE, nullable=True),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            Column("date_updated", DATETIMETZ_TYPE),
        ],
        cas_column="date_updated",
        indexes=(
            # idx_message_conversations_last (v003) is left out on purpose. A keyed read names a declared index to
            # YugabyteDB, and it cannot tell that the two below serve the held and the paused better: it would read
            # every conversation for them. Undeclared, the database chooses, and it chooses rightly for each list.
            Index(
                "idx_message_conversations_paused",
                "customer_id",
                "date_last",
                "conversation_id",
                desc=("date_last", "conversation_id"),
                where="paused_by IS NOT NULL AND date_closed IS NULL",
            ),
            Index(
                "idx_message_conversations_held",
                "customer_id",
                "date_last",
                "conversation_id",
                desc=("date_last", "conversation_id"),
                where="messages > allowed AND date_closed IS NULL",
            ),
            Index("idx_message_conversations_run", "customer_id", "counts_in", "conversation_id"),
            Index(
                "idx_message_conversations_words",
                "date_words",
                "customer_id",
                "conversation_id",
                where="date_words IS NOT NULL",
                asc=("date_words",),
            ),
        ),
        l1_eviction=_L1,
    )

    @property
    def table_name(self) -> str:
        """the table.

        :return: ``"message_conversations"``
        :rtype: str
        """
        return "message_conversations"

    @property
    def entity_class(self) -> type[BaseEntity]:
        """the row's entity.

        :return: the row class
        :rtype: type[BaseEntity]
        """
        return _ConversationsRow
