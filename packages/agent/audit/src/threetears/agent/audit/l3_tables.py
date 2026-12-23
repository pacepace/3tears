"""``audit_events`` as the migrations leave it, as a SQLAlchemy ``Table``.

A consumer that holds its database to SQLAlchemy metadata (alembic autogenerate against it) registers it with
:func:`audit_events_table` instead of copying the DDL. No collection describes the table (the persister writes it with
SQL), so it is written out here, and ``tests/integration/test_sqlalchemy_table_parity.py`` builds the migrations in one
schema and this table in another and holds the two catalogs equal: a migration that changes the table without this
module changing with it fails there, not in a consumer's schema check.

The table is the one after the held contract step (v003): v001's ``idx_audit_events_time`` and
``idx_audit_events_customer_time`` are gone, v002's ``idx_audit_events_time_asc`` is retention's index. A consumer
that has not applied v003 yet holds one index more than this.

Each index is declared inside the ``Table``, with no notes of its own: its purpose, plan test and reason are its
migration's (or the index ledger's), which the index walk applies to it by name, so they are written once.

Nothing in 3tears caches an audit row in an L1, so the consumer whose one metadata also builds its L1 says what an L1
table of it is (``l1_eviction``), as it does for every table of its own.
"""

from __future__ import annotations

from sqlalchemy import Column, DateTime, Index, MetaData, Table, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID

from threetears.core.cache.l1_lru import L1_EVICTION_INFO
from threetears.core.eviction import Declared

__all__ = ["audit_events_table"]


def audit_events_table(metadata: MetaData, *, l1_eviction: Declared) -> Table:
    """``audit_events`` (v001's columns, v002's retention index, after v003) on ``metadata``.

    :param metadata: the metadata to register it on
    :ptype metadata: MetaData
    :param l1_eviction: what an L1 table of it is, the consumer's to say
    :ptype l1_eviction: Declared
    :return: the table
    :rtype: Table
    """
    table = Table(
        "audit_events",
        metadata,
        Column("id", PgUUID(as_uuid=True), primary_key=True),
        Column("timestamp", DateTime(timezone=True), nullable=False),
        Column("event_type", Text, nullable=False),
        Column("action", Text, nullable=False),
        Column("outcome", Text, nullable=False, server_default=text("'success'")),
        Column("actor_user_id", PgUUID(as_uuid=True)),
        Column("acting_as_principal_id", PgUUID(as_uuid=True)),
        Column("calling_agent_id", PgUUID(as_uuid=True)),
        Column("owner_agent_id", PgUUID(as_uuid=True)),
        Column("customer_id", PgUUID(as_uuid=True)),
        Column("resource_namespace_id", PgUUID(as_uuid=True)),
        Column("resource_namespace_type", Text),
        Column("correlation_id", PgUUID(as_uuid=True), nullable=False),
        Column("conversation_id", PgUUID(as_uuid=True)),
        Column("details", JSONB, nullable=False, server_default=text("'{}'")),
        Column("ip_address", Text),
        # ascending in so many words: YugabyteDB hashes a column with no order declared, and the prune reads a range
        Index("idx_audit_events_time_asc", text("timestamp ASC")),
        Index("idx_audit_events_type", "event_type"),
        Index("idx_audit_events_actor", "actor_user_id"),
        info={L1_EVICTION_INFO: l1_eviction},
    )
    return table
