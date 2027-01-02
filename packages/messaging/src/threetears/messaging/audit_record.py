"""where the record of who did what is kept: a table in the service's own database, beside what it is about.

- An act that writes to the database writes its event in the same transaction: both are there or neither, so an event that
  cannot be written stops the act.
- What has no such transaction (a refusal, a token, a code, and what the request broker tells) is written right after. One
  that cannot be written stops nothing, and is an error in the log that holds the whole event: ids, and never words.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final

from threetears.agent.audit import AuditEvent
from threetears.agent.audit.persist import persist_audit_event, prune_audit_events
from threetears.conversations.requests import AuditSink
from threetears.observe import contain, get_logger

if TYPE_CHECKING:
    import asyncpg

__all__ = ["AuditRecord"]

log = get_logger(__name__)

#: how many old events one statement takes away
_STEP: Final[int] = 500

#: said of an event that is not in the record
_LOST: Final[str] = "the record of who did what could not be written: this entry holds what it would have said"


class AuditRecord:
    """the record. See the module."""

    def __init__(self, pool: asyncpg.Pool, *, also: AuditSink | None = None) -> None:
        """keep it in a database.

        :param pool: the database
        :ptype pool: asyncpg.Pool
        :param also: where each event goes as well, once it is written; ``None`` for nowhere else
        :ptype also: AuditSink | None
        """
        self._pool = pool
        self._also = also

    async def write(self, conn: Any, event: AuditEvent) -> None:
        """write an event in the transaction of what it is about.

        :param conn: the transaction's connection
        :ptype conn: Any
        :param event: the event
        :ptype event: AuditEvent
        :return: nothing
        :rtype: None
        :raises asyncpg.PostgresError: when it cannot be written, which ends the transaction too
        """
        await persist_audit_event(conn, event)

    async def emit(self, event: AuditEvent) -> None:
        """write an event now, unless it is written already, and hand it on. Nothing it does can fail the caller.

        :param event: the event
        :ptype event: AuditEvent
        :return: nothing
        :rtype: None
        """
        try:
            await persist_audit_event(self._pool, event)
        except asyncio.CancelledError:
            # stopped in the middle: it may be written or not, so it is said as if it were not
            log.error(_LOST, extra={"extra_data": {"event": _plain(event)}})
            raise
        except Exception as exc:  # prawduct:allow prawduct/broad-except -- what it records is done already
            contain(exc, log=log, what=_LOST, extra={"event": _plain(event)}, level="error")
        if self._also is not None:
            await self._also.emit(event)

    async def forget(self, older_than: timedelta) -> int:
        """take away what is older, a small step at a time.

        :param older_than: how long an event is kept
        :ptype older_than: timedelta
        :return: how many went
        :rtype: int
        """
        return await prune_audit_events(self._pool, older_than=older_than, batch_size=_STEP)


def _plain(event: AuditEvent) -> dict[str, Any]:
    """an event as the log holds it.

    :param event: the event
    :ptype event: AuditEvent
    :return: what it says
    :rtype: dict[str, Any]
    """
    said: dict[str, Any] = event.model_dump(mode="json", exclude_none=True)
    return said
