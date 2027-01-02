"""messaging v001: the directory's tables, and the two indexes that find a person's space and their agents.

Each table is keyed on ``customer_id`` first. Ids of namespaces, groups and people are plain columns, as no foreign key
may reach a host's own tables. Idempotent; forward-only.
"""

from __future__ import annotations

from typing import Final

from threetears.core.data.store import DataStore
from threetears.observe import get_logger

__all__ = ["create_directory_tables"]

log = get_logger(__name__)

#: v001's statements, each safe to run twice (FROZEN)
_V001: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS message_customers (
        customer_id UUID NOT NULL,
        system_space_id UUID NOT NULL,
        commands BIGINT NOT NULL,
        date_created TIMESTAMPTZ NOT NULL,
        date_updated TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (customer_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS message_spaces (
        customer_id UUID NOT NULL,
        space_id UUID NOT NULL,
        kind VARCHAR(16) NOT NULL,
        name VARCHAR(64) NOT NULL,
        owner_user_id UUID,
        managers_group_id UUID NOT NULL,
        agents_group_id UUID,
        date_created TIMESTAMPTZ NOT NULL,
        date_updated TIMESTAMPTZ NOT NULL,
        date_removed TIMESTAMPTZ,
        PRIMARY KEY (customer_id, space_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS message_names (
        customer_id UUID NOT NULL,
        name VARCHAR(129) NOT NULL,
        names_id UUID NOT NULL,
        date_created TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (customer_id, name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS message_inboxes (
        customer_id UUID NOT NULL,
        inbox_id UUID NOT NULL,
        space_id UUID NOT NULL,
        name VARCHAR(129) NOT NULL,
        workers_group_id UUID NOT NULL,
        topic BOOLEAN NOT NULL,
        people_added JSONB NOT NULL,
        wake_on_request BOOLEAN NOT NULL,
        one_agent BOOLEAN NOT NULL,
        held_by UUID,
        paused_by UUID,
        date_retired TIMESTAMPTZ,
        date_created TIMESTAMPTZ NOT NULL,
        date_updated TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (customer_id, inbox_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS message_agents (
        customer_id UUID NOT NULL,
        agent_id UUID NOT NULL,
        kind VARCHAR(16) NOT NULL,
        name VARCHAR(64) NOT NULL,
        owner_user_id UUID,
        space_id UUID NOT NULL,
        inbox_id UUID NOT NULL,
        paused_by UUID,
        wakes_day VARCHAR(10) NOT NULL,
        wakes BIGINT NOT NULL,
        date_created TIMESTAMPTZ NOT NULL,
        date_updated TIMESTAMPTZ NOT NULL,
        date_removed TIMESTAMPTZ,
        PRIMARY KEY (customer_id, agent_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS message_agent_keys (
        customer_id UUID NOT NULL,
        agent_id UUID NOT NULL,
        thumbprint VARCHAR(64) NOT NULL,
        public_key JSONB NOT NULL,
        date_created TIMESTAMPTZ NOT NULL,
        date_updated TIMESTAMPTZ NOT NULL,
        date_revoked TIMESTAMPTZ,
        PRIMARY KEY (customer_id, agent_id, thumbprint)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS message_person_keys (
        customer_id UUID NOT NULL,
        user_id UUID NOT NULL,
        thumbprint VARCHAR(64) NOT NULL,
        name VARCHAR(64) NOT NULL,
        added_by UUID,
        public_key JSONB NOT NULL,
        date_created TIMESTAMPTZ NOT NULL,
        date_updated TIMESTAMPTZ NOT NULL,
        date_revoked TIMESTAMPTZ,
        PRIMARY KEY (customer_id, user_id, thumbprint)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS message_claims (
        customer_id UUID NOT NULL,
        agent_id UUID NOT NULL,
        generation BIGINT NOT NULL,
        session JSONB NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL,
        date_created TIMESTAMPTZ NOT NULL,
        date_updated TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (customer_id, agent_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS message_conversations (
        customer_id UUID NOT NULL,
        conversation_id UUID NOT NULL,
        parties JSONB NOT NULL,
        counts_in UUID NOT NULL,
        messages BIGINT NOT NULL,
        allowed BIGINT NOT NULL,
        words JSONB NOT NULL,
        date_last TIMESTAMPTZ NOT NULL,
        paused_by UUID,
        closed_by VARCHAR(64),
        date_closed TIMESTAMPTZ,
        date_created TIMESTAMPTZ NOT NULL,
        date_updated TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (customer_id, conversation_id)
    )
    """,
    "-- purpose: packages/messaging/src/threetears/messaging/directory.py::_CustomerReading.person\n"
    "-- plan_test: packages/messaging/tests/integration/test_index_plans.py::test_a_person_s_space_is_read_by_its_owner\n"
    "-- reason: every command that names a person finds their space by who they are; the key starts with the space\n"
    "CREATE INDEX IF NOT EXISTS idx_message_spaces_owner ON message_spaces (customer_id, owner_user_id)",
    "-- purpose: packages/messaging/src/threetears/messaging/directory.py::_CustomerReading.agents_of\n"
    "-- plan_test: packages/messaging/tests/integration/test_index_plans.py::test_a_person_s_agents_are_read_by_their_owner\n"
    "-- reason: removing a person, or their last agent from an inbox, reads the agents they own; the key starts with the agent\n"
    "CREATE INDEX IF NOT EXISTS idx_message_agents_owner ON message_agents (customer_id, owner_user_id)",
)


async def create_directory_tables(store: DataStore) -> None:
    """create the directory's tables and their indexes (v001).

    :param store: the store bound to the target schema by search_path
    :ptype store: DataStore
    :return: nothing
    :rtype: None
    """
    for statement in _V001:
        await store.execute(statement)
    log.info("messaging v001: the directory's tables are there")
