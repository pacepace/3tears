"""integration: each conversations collection's declaration is the table its migrations build.

the request collections are held to their tables in ``test_requests_collection_store.py``; this file
holds the rest: the conversations and folders tables (the conversations package's v001-v016) and the
turn line's waiting messages (its own migration). every column, type, nullability, default and the
primary key are compared (:func:`live_tier_parity_findings`), so a declaration that drifts from what
the migration gives is a finding.
"""

from __future__ import annotations

import asyncpg
import pytest

from threetears.conversations import ConversationsCollection, FolderCollection
from threetears.conversations.migrations import register as register_conversations
from threetears.conversations.turnline import WaitingMessagesCollection, register_turn_line
from threetears.core.collections import init_connection
from threetears.core.data.migrations import MigrationRunner
from threetears.core.testing.tier_parity import live_tier_parity_findings

from .conftest import AsyncpgStore

pytestmark = pytest.mark.integration


async def test_each_collection_schema_is_its_migrated_table(pg_schema: tuple[str, str]) -> None:
    """the conversations, folder and waiting-message declarations are the tables their migrations leave."""
    # declared, so the check below compares them rather than skipping a class with no schema
    assert ConversationsCollection.schema.name == "conversations"
    assert FolderCollection.schema.name == "folders"
    assert WaitingMessagesCollection.schema.name == "conversation_waiting_messages"
    url, schema = pg_schema
    conn = await asyncpg.connect(url, server_settings={"search_path": f'"{schema}",public'})
    try:
        runner = MigrationRunner()
        register_conversations(runner)
        register_turn_line(runner)
        await runner.apply_for_agent_schema(AsyncpgStore(conn))
        await init_connection(conn)
        findings = await live_tier_parity_findings(
            conn, [ConversationsCollection, FolderCollection, WaitingMessagesCollection]
        )
    finally:
        await conn.close()
    assert not findings, "\n".join(findings)
