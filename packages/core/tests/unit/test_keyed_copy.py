"""copy_keyed: a prefix's rows as COPY CSV, the statement keyset_rows reads, through asyncpg's copy_from_query."""

from __future__ import annotations

from typing import Any

import asyncpg
import pytest

from threetears.core.keyed import Selected, Sort, copy_keyed


class _Pool:
    """an asyncpg pool's copy_from_query, answering in two chunks and keeping what it was asked."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    async def copy_from_query(self, query: str, *args: Any, output: Any, **options: Any) -> str:
        self.asked.append((query, args, options))
        await output(b'"a",1\n')
        await output(b'"b",2\n')
        return "COPY 2"


async def test_the_prefix_s_rows_are_copied_in_order_as_csv_and_joined() -> None:
    """Flips if copy_keyed pages (a LIMIT), drops the prefix or its order, loses a chunk, or asks another format."""
    pool = _Pool()
    text = await copy_keyed(
        pool,
        "nats_pod_connections",
        columns=["principal_id", Selected("to_char(t.date_admitted, 'YYYY')", "date_admitted")],
        by={"principal_kind": "agent", "principal_id": "p1"},
        order=[Sort("date_admitted", cast="timestamptz"), Sort("connection_id", cast="uuid")],
        force_quote=["principal_id"],
    )
    assert text == b'"a",1\n"b",2\n'
    ((query, args, options),) = pool.asked
    assert args == ("agent", "p1") and options == {"format": "csv", "force_quote": ["principal_id"]}
    assert 'WHERE t."principal_kind" = $1 AND t."principal_id" = $2' in query
    # the pinned columns are constants on every row: never in the ORDER BY
    assert query.endswith('ORDER BY t."date_admitted" ASC, t."connection_id" ASC')
    assert "LIMIT" not in query


async def test_an_empty_order_is_refused() -> None:
    """Flips if a copy with no order is sent (its rows would come in no order)."""
    with pytest.raises(ValueError, match="names its sort"):
        await copy_keyed(_Pool(), "t", columns=["a"], by={}, order=[])


class _RestartingPool:
    """a pool whose first COPY streams a row and then meets YugabyteDB's "Restart read required" (40001) midway,
    as a tablet's read moved under it; every later COPY answers the whole read."""

    def __init__(self, *, in_transaction: bool | None = None) -> None:
        self.copies = 0
        self._in_transaction = in_transaction

    def __getattr__(self, name: str) -> Any:
        # a pool has no is_in_transaction; a connection (when in_transaction is given) answers it
        if name == "is_in_transaction" and self._in_transaction is not None:
            return lambda: self._in_transaction
        raise AttributeError(name)

    async def copy_from_query(self, query: str, *args: Any, output: Any, **options: Any) -> str:
        self.copies += 1
        if self.copies == 1:
            await output(b'"half",0\n')
            raise asyncpg.SerializationError("Restart read required")
        await output(b'"a",1\n')
        await output(b'"b",2\n')
        return "COPY 2"


async def _copy(pool: Any) -> bytes:
    return await copy_keyed(pool, "t", columns=["a", "b"], by={"a": "x"}, order=[Sort("b", cast="int")])


async def test_a_restart_read_midway_re_runs_the_copy_and_hands_on_none_of_the_failed_attempt() -> None:
    """Flips if a 40001 on the COPY read reaches the caller (no re-run), or if the failed attempt's streamed text
    is kept: the read has no side effects, so the whole read is run again and only the run that finished answers."""
    pool = _RestartingPool()
    text = await _copy(pool)
    assert pool.copies == 2
    assert text == b'"a",1\n"b",2\n'


async def test_a_restart_read_inside_the_caller_s_transaction_is_raised_once() -> None:
    """Flips if the COPY is re-run on a connection whose transaction the error aborted: the next statement there
    could only fail, so the caller hears the restart itself, once."""
    pool = _RestartingPool(in_transaction=True)
    with pytest.raises(asyncpg.SerializationError):
        await _copy(pool)
    assert pool.copies == 1


async def test_a_restart_read_outside_a_transaction_on_a_connection_is_re_run() -> None:
    """Flips if a connection in no transaction is treated as the caller's transaction."""
    pool = _RestartingPool(in_transaction=False)
    assert await _copy(pool) == b'"a",1\n"b",2\n'
    assert pool.copies == 2
