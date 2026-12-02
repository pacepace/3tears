"""
the ``conversation_turn_line`` migration package: the table waiting messages are kept in.

its own package, placed by the consumer, like the request tables: an app registers it in its agent schema.
it declares no ``depends_on``, and ``conversation_id`` is a plain text column, not a foreign key, so a
consumer whose conversations live elsewhere (or are keyed otherwise) can use it.

version history:

- v001 -- create ``conversation_waiting_messages``, keyed on ``customer_id`` first, plus the index a
  conversation's messages are read in sent order through. ``IF NOT EXISTS`` and search-path-relative, so
  a replay is a no-op and a multi-schema host never crosses schemas.

Forward-only: 3tears migrations do not declare downgrades.
"""

from __future__ import annotations

from threetears.core.data.migrations import MigrationRunner, MigrationScope, PackageMigrations
from threetears.core.data.store import DataStore
from threetears.observe import get_logger

__all__ = [
    "register_turn_line",
]

log = get_logger(__name__)

#: the migration package's name.
_TURN_LINE_PACKAGE_NAME = "conversation_turn_line"

# ``sent_by``, not ``by``: BY is a reserved word in SQL
_CREATE_WAITING_SQL = """
CREATE TABLE IF NOT EXISTS conversation_waiting_messages (
    customer_id UUID NOT NULL,
    conversation_id TEXT NOT NULL,
    message_id UUID NOT NULL,
    text TEXT NOT NULL,
    sent_by TEXT NOT NULL,
    metadata JSONB NOT NULL,
    date_queued TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (customer_id, conversation_id, message_id)
)
"""

_CREATE_WAITING_ORDER_IDX_SQL = (
    "-- purpose: packages/conversations/src/threetears/conversations/turnline/collections.py::"
    "WaitingMessagesCollection.read_conversation\n"
    "-- plan_test: tests/integration/test_index_plans_generated.py::test_idx_conv_waiting_messages_order\n"
    "CREATE INDEX IF NOT EXISTS idx_conv_waiting_messages_order "
    "ON conversation_waiting_messages (customer_id, conversation_id, date_queued)"
)


async def _create_waiting_messages_table(store: DataStore) -> None:
    """
    create the waiting messages table and its index.

    :param store: DataStore bound to the target schema via search_path
    :ptype store: DataStore
    :return: nothing
    :rtype: None
    """
    log.info("conversation_turn_line v001: creating the waiting messages table")
    await store.execute(_CREATE_WAITING_SQL)
    await store.execute(_CREATE_WAITING_ORDER_IDX_SQL)
    log.info("conversation_turn_line v001: complete")


def register_turn_line(runner: MigrationRunner, *, scope: MigrationScope = MigrationScope.AGENT) -> PackageMigrations:
    """
    register the waiting messages table's migrations with the runner, in the scope the consumer chooses.

    :param runner: the canonical migration runner
    :ptype runner: MigrationRunner
    :param scope: ``AGENT`` for an app's own schema (the default), ``PLATFORM`` for a shared one
    :ptype scope: MigrationScope
    :return: the populated package registration
    :rtype: PackageMigrations
    """
    pkg = PackageMigrations(name=_TURN_LINE_PACKAGE_NAME, scope=scope)
    pkg.version(1)(_create_waiting_messages_table)
    runner.register(pkg)
    return pkg
