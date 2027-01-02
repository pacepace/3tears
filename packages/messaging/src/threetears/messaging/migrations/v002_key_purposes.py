"""messaging v002: what a person's key is for, and which agents a program added for sessions.

Both may be empty, as a pod of the version before leaves them. Idempotent; forward-only.
"""

from __future__ import annotations

from typing import Final

from threetears.core.data.store import DataStore
from threetears.observe import get_logger

__all__ = ["add_key_purposes"]

log = get_logger(__name__)

#: v002's statements, each safe to run twice (FROZEN)
_V002: Final[tuple[str, ...]] = (
    "ALTER TABLE message_person_keys ADD COLUMN IF NOT EXISTS purpose VARCHAR(16)",
    "ALTER TABLE message_agents ADD COLUMN IF NOT EXISTS for_session BOOLEAN",
)


async def add_key_purposes(store: DataStore) -> None:
    """add the two columns (v002).

    :param store: the store bound to the target schema by search_path
    :ptype store: DataStore
    :return: nothing
    :rtype: None
    """
    for statement in _V002:
        await store.execute(statement)
    log.info("messaging v002: people's keys have a purpose")
