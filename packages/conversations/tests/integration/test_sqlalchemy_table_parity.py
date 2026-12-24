"""Integration parity: ``to_sqlalchemy_table`` of the folders and conversations schemas builds what the migrations
build.

A consumer's SQLAlchemy metadata (its drift guard, its L1) is made from these two schemas, so each says the whole of
its table: lengths, defaults, the folder foreign key and the unique index it references, both pair checks, every
index. The migration chain is built in one schema and the two tables in another, and the catalogs compared
(:mod:`threetears.core.testing.catalog_parity`), after the held contract step (v014).

The request tables are held the same way, against ``register_requests``' chain: their partial indexes' predicates
(``uq_conv_requests_unclosed_dedupe``'s ``closed_by IS NULL`` among them) are compared as the catalog renders them,
which the column-level tier parity check does not read.

Excluded from CI (``-m "not integration"`` -- no docker on the runner);
run locally / in the integration lane with a docker daemon available.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from threetears.conversations.collection import ConversationsCollection
from threetears.conversations.folder_collection import FolderCollection
from threetears.conversations.migrations import register as register_conversations
from threetears.conversations.requests import (
    ConversationRequestsCollection,
    RequestAnswersCollection,
    RequestDeliveriesCollection,
    register_requests,
)
from threetears.core.data.migrations import MigrationRunner
from threetears.core.testing.catalog_parity import migrated_and_emitted

pytestmark = pytest.mark.integration


async def test_the_schemas_build_what_the_migrations_build(db_container: str) -> None:
    runner = MigrationRunner()
    register_conversations(runner, held_contract=True)
    metadata = sa.MetaData()
    # folders first: conversations' foreign key names it
    tables = [
        FolderCollection.schema.to_sqlalchemy_table(metadata),
        ConversationsCollection.schema.to_sqlalchemy_table(metadata),
    ]

    migrated, emitted = await migrated_and_emitted(db_container, runner, tables)

    assert emitted == migrated


async def test_the_request_schemas_build_what_their_migrations_build(db_container: str) -> None:
    runner = MigrationRunner()
    register_requests(runner)
    metadata = sa.MetaData()
    tables = [
        collection.schema.to_sqlalchemy_table(metadata)
        for collection in (ConversationRequestsCollection, RequestAnswersCollection, RequestDeliveriesCollection)
    ]

    migrated, emitted = await migrated_and_emitted(db_container, runner, tables)

    assert emitted == migrated
