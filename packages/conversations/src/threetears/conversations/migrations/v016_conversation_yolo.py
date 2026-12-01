"""
conversations v016: a conversation carries its yolo switch.

adds ``yolo_by TEXT`` and ``yolo_since TIMESTAMPTZ`` to ``conversations``. yolo
lets a gated tool whose rule is ``unless_yolo`` run without asking; it is on
when ``yolo_by`` names who turned it on (an address, ``user:<id>``), and off
when both are NULL. one pair answers both "is it on" and "who turned it on",
which an auto-approval records with the call it let through.

what this migration does, and nothing else:

- ``ADD COLUMN IF NOT EXISTS yolo_by TEXT`` and ``yolo_since TIMESTAMPTZ``, both
  nullable. no backfill: yolo starts off everywhere.
- a CHECK ``conversations_yolo_set_together``: both NULL or both set, guarded by
  a ``pg_constraint`` probe scoped to ``current_schema()`` (the v009 / v011
  discipline), so replay is a no-op and a sibling schema's constraint is never
  seen.

every statement names only these columns and the check, so it applies to a
consumer's differently shaped ``conversations`` table too.

Forward-only: 3tears migrations do not declare downgrades.

Revision ID: 016
"""

from __future__ import annotations

from threetears.core.data.store import DataStore
from threetears.observe import get_logger

__all__ = [
    "add_conversation_yolo",
]

log = get_logger(__name__)

#: the CHECK that keeps the yolo pair whole.
_YOLO_CHECK_NAME = "conversations_yolo_set_together"

_ADD_YOLO_BY_SQL = "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS yolo_by TEXT"

_ADD_YOLO_SINCE_SQL = "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS yolo_since TIMESTAMPTZ"

_ADD_YOLO_CHECK_SQL = f"""
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = '{_YOLO_CHECK_NAME}'
          AND connamespace = current_schema()::regnamespace
    ) THEN
        ALTER TABLE conversations
            ADD CONSTRAINT {_YOLO_CHECK_NAME}
            CHECK ((yolo_by IS NULL) = (yolo_since IS NULL));
    END IF;
END $$
"""


async def add_conversation_yolo(store: DataStore) -> None:
    """
    add the nullable yolo pair and the both-or-neither check.

    runs in the per-agent schema set by the migration runner's ``search_path``.
    every statement is idempotent on its own.

    :param store: DataStore bound to per-agent schema via search_path
    :ptype store: DataStore
    :return: nothing
    :rtype: None
    """
    log.info("v016: adding conversations.yolo_by / yolo_since and their check")
    await store.execute(_ADD_YOLO_BY_SQL)
    await store.execute(_ADD_YOLO_SINCE_SQL)
    await store.execute(_ADD_YOLO_CHECK_SQL)
    log.info("v016: conversation yolo complete")
