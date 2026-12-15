"""The two checkpoint tables as the migrations leave them, as SQLAlchemy ``Table`` objects.

A consumer that holds its database to SQLAlchemy metadata (alembic autogenerate against it) registers these with
:func:`register_checkpoint_tables` instead of copying the DDL. No collection describes the tables (the saver reads and
writes them with SQL), so they are written out here, and ``tests/integration/test_sqlalchemy_table_parity.py`` builds
the migrations in one schema and these tables in another and holds the two catalogs equal: a migration that changes a
table without this module changing with it fails there, not in a consumer's schema check.

v002's trigger (``checkpoint_customer_id``, filling ``customer_id`` from the ``thread_id`` on every write) is the
migration's alone: a ``Table`` cannot carry a trigger, and the catalogs compared are columns, constraints and indexes.

Nothing in 3tears caches a checkpoint row in an L1, so the consumer whose one metadata also builds its L1 says what an
L1 table of them is (``l1_eviction``), as it does for every table of its own.
"""

from __future__ import annotations

from typing import Final

from sqlalchemy import Column, Index, Integer, LargeBinary, MetaData, String, Table, text
from sqlalchemy.dialects.postgresql import UUID as PgUUID

from threetears.core.cache.l1_lru import L1_EVICTION_INFO
from threetears.core.eviction import Declared

__all__ = [
    "CHECKPOINT_TABLE_NAMES",
    "checkpoint_writes_table",
    "checkpoints_table",
    "register_checkpoint_tables",
]

#: the tables :func:`register_checkpoint_tables` registers
CHECKPOINT_TABLE_NAMES: Final[tuple[str, ...]] = ("checkpoints", "checkpoint_writes")

#: what both customer indexes serve, as v002 gives it: a customer's erasure reads its rows by index
_PURPOSE: Final = (
    "packages/langgraph/src/threetears/langgraph/checkpoint.py::ThreeTierCheckpointSaver.adelete_customer_threads"
)
_PLAN_TEST: Final = "packages/langgraph/tests/integration/test_checkpoint_customer.py::test_the_purge_reads_its_customer_s_rows_by_index"

#: v001's width of every text column
_WIDTH: Final = 255


def checkpoints_table(metadata: MetaData, *, l1_eviction: Declared) -> Table:
    """``checkpoints`` (v001, and v002's ``customer_id`` with its partial index) on ``metadata``.

    :param metadata: the metadata to register it on
    :ptype metadata: MetaData
    :param l1_eviction: what an L1 table of it is, the consumer's to say
    :ptype l1_eviction: Declared
    :return: the table
    :rtype: Table
    """
    table = Table(
        "checkpoints",
        metadata,
        Column("thread_id", String(_WIDTH), primary_key=True),
        Column("checkpoint_ns", String(_WIDTH), primary_key=True, server_default=text("''")),
        Column("checkpoint_id", String(_WIDTH), primary_key=True),
        Column("parent_checkpoint_id", String(_WIDTH)),
        Column("type", String(_WIDTH)),
        Column("checkpoint", LargeBinary, nullable=False),
        Column("metadata_", LargeBinary),
        Column("customer_id", PgUUID(as_uuid=True)),
        info={L1_EVICTION_INFO: l1_eviction},
    )
    Index(
        "idx_checkpoints_customer",
        table.c.customer_id,
        postgresql_where=text("customer_id IS NOT NULL"),
        info={"purpose": _PURPOSE, "plan_test": _PLAN_TEST},
    )
    return table


def checkpoint_writes_table(metadata: MetaData, *, l1_eviction: Declared) -> Table:
    """``checkpoint_writes`` (v001, and v002's ``customer_id`` with its partial index) on ``metadata``.

    :param metadata: the metadata to register it on
    :ptype metadata: MetaData
    :param l1_eviction: what an L1 table of it is, the consumer's to say
    :ptype l1_eviction: Declared
    :return: the table
    :rtype: Table
    """
    table = Table(
        "checkpoint_writes",
        metadata,
        Column("thread_id", String(_WIDTH), primary_key=True),
        Column("checkpoint_ns", String(_WIDTH), primary_key=True, server_default=text("''")),
        Column("checkpoint_id", String(_WIDTH), primary_key=True),
        Column("task_id", String(_WIDTH), primary_key=True),
        Column("task_path", String(_WIDTH), nullable=False, server_default=text("''")),
        Column("idx", Integer, primary_key=True, autoincrement=False),
        Column("channel", String(_WIDTH), nullable=False),
        Column("type", String(_WIDTH)),
        Column("blob", LargeBinary, nullable=False),
        Column("customer_id", PgUUID(as_uuid=True)),
        info={L1_EVICTION_INFO: l1_eviction},
    )
    Index(
        "idx_checkpoint_writes_customer",
        table.c.customer_id,
        postgresql_where=text("customer_id IS NOT NULL"),
        info={"purpose": _PURPOSE, "plan_test": _PLAN_TEST},
    )
    return table


def register_checkpoint_tables(metadata: MetaData, *, l1_eviction: Declared) -> dict[str, Table]:
    """register both checkpoint tables on ``metadata``.

    :param metadata: the metadata to register them on
    :ptype metadata: MetaData
    :param l1_eviction: what an L1 table of either is, the consumer's to say
    :ptype l1_eviction: Declared
    :return: each table by name
    :rtype: dict[str, Table]
    """
    return {
        "checkpoints": checkpoints_table(metadata, l1_eviction=l1_eviction),
        "checkpoint_writes": checkpoint_writes_table(metadata, l1_eviction=l1_eviction),
    }
