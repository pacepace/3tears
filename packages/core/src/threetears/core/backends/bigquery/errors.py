"""how the BigQuery store raises a refusal as Postgres raises it.

A caller written against the Postgres store catches ``asyncpg`` exceptions: ``UniqueViolationError`` for a key already
held, ``NotNullViolationError`` for a required column left null, ``SerializationError`` for a transaction another
writer overtook. BigQuery reports each as a ``BadRequest`` told apart only by its words, so the words are read here,
in one place.

BigQuery enforces no uniqueness. The store checks it inside the transaction that writes, and a check that finds a
duplicate stops that transaction with ``ERROR()`` carrying the text :func:`unique_violation_text` builds;
:func:`as_postgres` reads it back.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from typing import Final

import asyncpg
from google.api_core import exceptions as google_exceptions

__all__ = [
    "as_postgres",
    "blocking_job",
    "is_concurrent_abort",
    "is_table_newer_than_transaction",
    "not_null_violation",
    "transaction_expired",
    "transaction_failed",
    "unique_violation",
    "unique_violation_text",
]

_UNIQUE_SQLSTATE: Final = "23505"
_NOT_NULL_SQLSTATE: Final = "23502"
_SERIALIZATION_SQLSTATE: Final = "40001"
_FAILED_TRANSACTION_SQLSTATE: Final = "25P02"
_TRANSACTION_TIMEOUT_SQLSTATE: Final = "25P04"
#: ``Blocking job: <project>:<location>.<job id> under transaction``; a project may itself hold a colon
_BLOCKING_JOB: Final = re.compile(r"Blocking job: (\S+):([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]+) under transaction")

_MARKER_PREFIX: Final = f"3tears:{_UNIQUE_SQLSTATE}:"
_CONSTRAINT_NAME: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_MARKER: Final = re.compile(re.escape(_MARKER_PREFIX) + f"({_CONSTRAINT_NAME.pattern})")
_REQUIRED_NULL: Final = re.compile(r"Required field (\S+) cannot be null")
#: what BigQuery says when a transaction lost to another writer of a table it touched
_CONCURRENT_ABORTS: Final = (
    "Transaction is aborted due to concurrent update",
    "Could not serialize access to table",
)
#: what BigQuery says when a transaction names a table made or changed after the transaction began
_NEWER_TABLE: Final = "Invalid time travel timestamp"
#: the other thing it says of such a table, when the table was created after the transaction began
_MISSING_TABLE: Final = re.compile(r"Not found: Table \S+\.(\w+) was not found")
_LOCK_SUFFIX: Final = "__tt3_lock"


def unique_violation_text(constraint: str) -> str:
    """the text a uniqueness check stops its transaction with when ``constraint`` is already held.

    :param constraint: the constraint's or unique index's name
    :ptype constraint: str
    :return: the text for ``ERROR()``
    :rtype: str
    :raises ValueError: when the name is not one :func:`as_postgres` can read back
    """
    if _CONSTRAINT_NAME.fullmatch(constraint) is None:
        raise ValueError(
            f"constraint name {constraint!r} is not letters, digits and underscores; the BigQuery store cannot report "
            f"a violation of it"
        )
    return f"{_MARKER_PREFIX}{constraint}"


def is_concurrent_abort(exc: BaseException) -> bool:
    """whether ``exc`` is BigQuery ending a transaction another writer overtook.

    Nothing the transaction wrote is kept, so the same work may be run again.

    :param exc: the exception
    :ptype exc: BaseException
    :return: ``True`` when it is
    :rtype: bool
    """
    if not isinstance(exc, google_exceptions.GoogleAPICallError):
        return False
    message = str(exc)
    return any(words in message for words in _CONCURRENT_ABORTS)


def _postgres_error(sqlstate: str, message: str) -> Exception:
    """the ``asyncpg`` exception of ``sqlstate``.

    :param sqlstate: the SQLSTATE
    :ptype sqlstate: str
    :param message: its message
    :ptype message: str
    :return: the exception
    :rtype: Exception
    """
    error: Exception = asyncpg.PostgresError.new({"C": sqlstate, "M": message})
    return error


def unique_violation(constraint: str) -> Exception:
    """the exception Postgres raises for a value ``constraint`` already holds.

    :param constraint: the constraint's or unique index's name
    :ptype constraint: str
    :return: an ``asyncpg.UniqueViolationError``
    :rtype: Exception
    """
    return _postgres_error(_UNIQUE_SQLSTATE, f'duplicate key value violates unique constraint "{constraint}"')


def not_null_violation(column: str) -> Exception:
    """the exception Postgres raises for a null in the required column ``column``.

    :param column: the column's name
    :ptype column: str
    :return: an ``asyncpg.NotNullViolationError``
    :rtype: Exception
    """
    return _postgres_error(_NOT_NULL_SQLSTATE, f'null value in column "{column}" violates not-null constraint')


def transaction_failed() -> Exception:
    """the exception Postgres raises for a statement sent in a transaction an earlier statement failed.

    :return: an ``asyncpg.InFailedSQLTransactionError``
    :rtype: Exception
    """
    return _postgres_error(
        _FAILED_TRANSACTION_SQLSTATE,
        "current transaction is aborted, commands ignored until end of transaction block",
    )


def transaction_expired(limit: float) -> Exception:
    """the exception raised for a statement sent in a transaction that outlived the store's limit.

    :param limit: the limit, in seconds
    :ptype limit: float
    :return: an ``asyncpg`` exception of SQLSTATE 25P04 (``transaction_timeout``)
    :rtype: Exception
    """
    return _postgres_error(
        _TRANSACTION_TIMEOUT_SQLSTATE,
        f"the transaction outlived the BigQuery store's limit of {limit:g} seconds and was rolled back",
    )


def is_table_newer_than_transaction(exc: BaseException, late: Collection[str] = ()) -> bool:
    """whether ``exc`` is BigQuery refusing a transaction a table that was made or changed after it began.

    A transaction reads every table as it stood when the transaction began. Of a table younger than that BigQuery
    says either that it has no such earlier state to read, or that the table is not found; the second is this
    refusal only for a table known to be younger.

    :param exc: the exception
    :ptype exc: BaseException
    :param late: the tables stored after the transaction began
    :ptype late: Collection[str]
    :return: ``True`` when it is
    :rtype: bool
    """
    if not isinstance(exc, google_exceptions.GoogleAPICallError):
        return False
    message = str(exc)
    if _NEWER_TABLE in message:
        return True
    missing = _MISSING_TABLE.search(message)
    return missing is not None and missing.group(1).removesuffix(_LOCK_SUFFIX) in late


def blocking_job(refusal: str) -> tuple[str, str, str] | None:
    """the job BigQuery names as the one whose transaction ended another (:func:`is_concurrent_abort`).

    :param refusal: the refusal's text
    :ptype refusal: str
    :return: the job's project, location and id, or ``None`` when the text names none
    :rtype: tuple[str, str, str] | None
    """
    named = _BLOCKING_JOB.search(refusal)
    return (named.group(1), named.group(2), named.group(3)) if named is not None else None


def as_postgres(exc: BaseException) -> Exception | None:
    """the ``asyncpg`` exception Postgres raises for the refusal ``exc`` reports.

    :param exc: what the BigQuery client raised
    :ptype exc: BaseException
    :return: the exception, or ``None`` when the refusal is none Postgres has a class for here (the caller re-raises
        what BigQuery raised)
    :rtype: Exception | None
    """
    if not isinstance(exc, google_exceptions.GoogleAPICallError):
        return None
    message = str(exc)
    held = _MARKER.search(message)
    if held is not None:
        return unique_violation(held.group(1))
    required = _REQUIRED_NULL.search(message)
    if required is not None:
        return not_null_violation(required.group(1))
    if is_concurrent_abort(exc):
        return _postgres_error(_SERIALIZATION_SQLSTATE, message)
    return None
