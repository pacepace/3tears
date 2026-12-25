"""the errors that ask for a refused unit to be run again, and the one rule about who may raise them.

``asyncpg.SerializationError`` (40001) and ``asyncpg.DeadlockDetectedError`` (40P01) say two things at once: the database
aborted the transaction, so nothing of it landed, and it may be run again whole. Both readers of an error act on that:
:func:`~threetears.core.utils.retry_serialization_conflicts` runs its unit again on them, and
:func:`~threetears.core.collections.caller_transaction.outcome_known` takes a write that raised one as never committed.

So a call that commits as it goes never raises either: the refusal ended one of its transactions, and those before it
stay committed. It runs under :func:`committing_in_parts`, which raises
:class:`~threetears.core.exceptions.DataLayerUnavailableError` instead, whichever store it runs on, and whether or not
an earlier part landed: a pod cannot tell (the hub's reply does not say), and a caller should not have to know which
store it has. Such calls are:

* a load from files, a collection's or a store's, each step of it (the delete of the prefixes it replaces is one);
* a batch run statement by statement (``execute_batch(..., transaction=False)``);
* a bulk write the SQL store sends as several statements on no transaction (``upsert_many``, ``delete_many``,
  ``delete_many_returning``, a stamped table's ``mark_gone``). Sent as one statement it keeps the database's error.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Final

import asyncpg

from threetears.core.exceptions import DataLayerUnavailableError

__all__ = ["RUN_AGAIN_ERRORS", "committing_in_parts"]

#: what a database refuses a transaction with when it asks its client to run the transaction again
RUN_AGAIN_ERRORS: Final[tuple[type[asyncpg.PostgresError], ...]] = (
    asyncpg.SerializationError,
    asyncpg.DeadlockDetectedError,
)


@contextmanager
def committing_in_parts(what: str) -> Iterator[None]:
    """a block that commits as it goes: a refusal that would read as "nothing landed, run it again" leaves it as
    :class:`~threetears.core.exceptions.DataLayerUnavailableError`, naming the refusal; every other error is untouched.

    :param what: the call, for the message
    :ptype what: str
    :return: the block's context
    :rtype: Iterator[None]
    :raises DataLayerUnavailableError: when the block raises one of :data:`RUN_AGAIN_ERRORS`, its ``__cause__``
    """
    try:
        yield
    except RUN_AGAIN_ERRORS as refused:
        raise DataLayerUnavailableError(
            f"{what} failed: {refused} (SQLSTATE {refused.sqlstate}); it commits as it goes, so any part of it that "
            f"committed before this stays: read what landed before sending it again"
        ) from refused
