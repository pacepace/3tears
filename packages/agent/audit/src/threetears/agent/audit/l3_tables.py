"""``audit_events`` as the migrations leave it, as a SQLAlchemy ``Table``.

A consumer that holds its database to SQLAlchemy metadata (alembic autogenerate against it) registers it with
:func:`audit_events_table` instead of copying the DDL. No collection describes the table (the persister writes it with
SQL), so it is written out here, and ``tests/integration/test_sqlalchemy_table_parity.py`` builds the migrations in one
schema and this table in another and holds the two catalogs equal: a migration that changes the table without this
module changing with it fails there, not in a consumer's schema check.

The table is the one after the held contract step (v003): v001's ``idx_audit_events_time`` and
``idx_audit_events_customer_time`` are gone, v002's ``idx_audit_events_time_asc`` is retention's index. A consumer
that has not applied v003 yet holds one index more than this.

Nothing in 3tears caches an audit row in an L1, so the consumer whose one metadata also builds its L1 says what an L1
table of it is (``l1_eviction``), as it does for every table of its own.
"""

from __future__ import annotations

from typing import Final

from sqlalchemy import Column, DateTime, Index, MetaData, Table, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID

from threetears.core.cache.l1_lru import L1_EVICTION_INFO
from threetears.core.eviction import Declared

__all__ = ["audit_events_table"]

#: each index's reason, as the migrations that build them give it
_REASON: Final = (
    "audit_events carries four indexes: retention's prune, an erasure by actor, and two the hub's views read"
)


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
        info={L1_EVICTION_INFO: l1_eviction},
    )
    # ascending in so many words: YugabyteDB hashes a column with no order declared, and the prune reads a range
    Index(
        "idx_audit_events_time_asc",
        table.c.timestamp.asc(),
        info={
            "purpose": "packages/agent/audit/src/threetears/agent/audit/persist.py::prune_audit_events",
            "plan_test": "packages/agent/audit/tests/integration/test_index_plans.py::test_audit_events_time",
            "reason": _REASON,
        },
    )
    Index(
        "idx_audit_events_type",
        table.c.event_type,
        info={
            "purpose": "src/aibots/hub/admin/audit.py::AuditEventCollection.page_events",
            "plan_test": "tests/integration/test_index_plans_generated.py::test_idx_audit_events_type",
            "reason": _REASON,
        },
    )
    Index(
        "idx_audit_events_actor",
        table.c.actor_user_id,
        info={
            "purpose": "packages/agent/audit/src/threetears/agent/audit/persist.py::anonymize_audit_rows",
            "plan_test": "packages/agent/audit/tests/integration/test_index_plans.py::test_audit_events_actor",
            "reason": _REASON,
        },
    )
    return table
