"""coordination v008: the write-mark queue's table dropped, the contract step of v006.

v006 took every mark trigger and the mark function down and kept ``collection_write_marks``, empty, for replicas older
than 0.95 mid-roll (:mod:`threetears.core.ddl.write_marks`). By
:data:`~threetears.core.ddl.write_marks.WRITE_MARKS_CONTRACT_RELEASE` no such replica is left, so the table goes (and
its v004 index with it).

Idempotent, one statement: YugabyteDB runs no DDL in a transaction.
"""

from __future__ import annotations

from threetears.core.data.store import DataStore
from threetears.core.ddl.write_marks import WRITE_MARKS_TABLE
from threetears.core.sql_fragments import quote_identifier
from threetears.observe import get_logger

__all__ = ["drop_collection_write_marks"]

log = get_logger(__name__)


async def drop_collection_write_marks(store: DataStore) -> None:
    """drop the bound schema's ``collection_write_marks``.

    :param store: DataStore bound to the target schema via search_path, holding the run's DDL lock
    :ptype store: DataStore
    :return: nothing
    :rtype: None
    """
    await store.execute(f"DROP TABLE IF EXISTS {quote_identifier(WRITE_MARKS_TABLE)}")
    log.info("coordination v008: collection_write_marks dropped")
