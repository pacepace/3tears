"""A DuckDB answer made Arrow holds buffers sized by its rows, never by a million-row batch.

DuckDB sizes every column's buffers of an Arrow batch for the rows the batch is asked for and fills only the rows the
answer has. Asked for one batch of a million rows (its default, and ``fetch_arrow``'s cap), a 50-row answer held
21.6 MB of glibc heap while Arrow said ``nbytes`` 1,325 (Linux aarch64, DuckDB 1.5.5, memray), so nothing that bounds
Arrow bytes saw it: a report's page memo and an LSF load worker, keeping such answers, held 5-16 GiB "in use". Read a
vector (2,048 rows) a piece, the same pass held 216 MiB in use where it held 5,404, in the same time (6.10 s against
6.19 s), with identical answers.
"""

from __future__ import annotations

import ctypes
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import MetaData

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")

from threetears.core.cache import duckdb as duckdb_cache  # noqa: E402
from threetears.core.cache.duckdb import (  # noqa: E402
    _ARROW_BATCH_ROWS,
    DuckDBBackend,
    _typed_answer,
    fetch_arrow,
    query_arrow,
)
from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections.copy_reads import _table_of  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    _FINGERPRINT_THREADS,
    _rendered_rows,
    fingerprint_kinds,
    row_digests,
)
from threetears.core.keyed import threaded  # noqa: E402

#: DuckDB's vector size: the most rows a sized read asks one batch for, written here apart from the code under test
VECTOR_ROWS = 2048

#: the methods DuckDB makes a result's or relation's Arrow with, each taking the rows a batch is sized for (a million
#: when not given)
_ARROW_READS = (
    "to_arrow_table",
    "fetch_arrow_table",
    "arrow",
    "to_arrow_reader",
    "fetch_record_batch",
    "fetch_arrow_reader",
    "record_batch",
)

#: a statement of every shape the tests read: integers, text, an exact decimal, a timestamp, nulls every seventh row
_SHAPED = (
    "SELECT i, 'name-' || i AS s, (i * 1.25)::DECIMAL(18, 4) AS d, TIMESTAMP '2026-11-03' + to_seconds(i) AS ts, "
    "CASE WHEN i % 7 = 0 THEN NULL ELSE i * 3 END AS n, CASE WHEN i % 5 = 0 THEN NULL ELSE 'x' || i END AS t "
    "FROM range(?) AS r(i) ORDER BY i"
)


class _Spy:
    """a DuckDB result or relation as it is, every Arrow read's batch size written down in ``asked``."""

    def __init__(self, inner: Any, asked: list[int]) -> None:
        self._inner = inner
        self._asked = asked

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._inner, name)
        if name not in _ARROW_READS:
            return found

        def read(*args: Any, **kwargs: Any) -> Any:
            size = args[0] if args else kwargs.get("batch_size", 1_000_000)
            self._asked.append(int(size))
            return found(*args, **kwargs)

        return read


def _spied_run_bound(asked: list[int]) -> Callable[..., Any]:
    def spied(conn: Any, query: str, params: Any, answer: Callable[[Any], Any]) -> Any:
        return run_bound(conn, query, params, lambda result: answer(_Spy(result, asked)))

    return spied


def _before(connection: Any, sql: str, params: list[Any]) -> Any:
    """the answer ``query_arrow`` gave before it read a vector a piece: one batch sized for a million rows, typed."""

    def typed(result: Any) -> Any:
        described = [(str(column[0]), str(column[1])) for column in result.description]
        return _typed_answer(fetch_arrow(result, _ARROW_BATCH_ROWS), described)

    return run_bound(connection, sql, params, typed)


@pytest.mark.parametrize("rows", [0, 1, 50, 5_000])
def test_query_arrow_never_asks_for_a_batch_past_a_vector(rows: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if ``query_arrow`` (so ``DuckDBBackend.execute_arrow``) asks DuckDB for one million-row batch again."""
    asked: list[int] = []
    monkeypatch.setattr(duckdb_cache, "run_bound", _spied_run_bound(asked))
    connection = duckdb.connect()
    answer = query_arrow(connection, _SHAPED, [rows])
    assert answer.num_rows == rows
    assert asked, "the answer was not read through a DuckDB Arrow read"
    assert max(asked) <= VECTOR_ROWS, asked


def test_execute_arrow_never_asks_for_a_batch_past_a_vector(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if the backend's ``execute_arrow`` sizes its answer for a million rows."""
    asked: list[int] = []
    monkeypatch.setattr(duckdb_cache, "run_bound", _spied_run_bound(asked))
    backend = DuckDBBackend()
    backend.initialize(MetaData())
    try:
        assert backend.execute_arrow(_SHAPED, (50,)).num_rows == 50
    finally:
        backend.reset()
    assert asked and max(asked) <= VECTOR_ROWS, asked


def test_a_keyed_duckdb_read_with_no_bound_never_asks_for_a_batch_past_a_vector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if a keyed read on DuckDB given no ``size`` (a point read's) sizes its answer for a million rows."""
    asked: list[int] = []
    monkeypatch.setattr(threaded, "run_bound", _spied_run_bound(asked))
    connection = duckdb.connect()
    assert threaded.duckdb_arrow(connection, "SELECT * FROM range($1) AS r(i)", [50], None).num_rows == 50
    assert asked and max(asked) <= VECTOR_ROWS, asked


def test_a_copy_jobs_relation_answer_never_asks_for_a_batch_past_a_vector() -> None:
    """Flips if a copy job's DuckDB answer is made one table through a million-row batch."""
    asked: list[int] = []
    connection = duckdb.connect()
    answer = _table_of(_Spy(connection.sql("SELECT * FROM range(50) AS r(i)"), asked))
    assert answer.num_rows == 50
    assert asked and max(asked) <= VECTOR_ROWS, asked


@pytest.mark.parametrize("rows", [0, 1, 50, 2_049, 5_000])
def test_query_arrow_answers_what_it_answered_before(rows: int) -> None:
    """The same table as before, schema and field metadata included, for every shape: empty, one row, one vector's
    part, just past a vector, several vectors of text, decimals, timestamps and nulls."""
    connection = duckdb.connect()
    answer = query_arrow(connection, _SHAPED, [rows])
    before = _before(connection, _SHAPED, [rows])
    assert answer.schema.equals(before.schema, check_metadata=True)
    assert answer.equals(before, check_metadata=True)


@pytest.mark.parametrize("rows", [0, 1, 50, 5_000])
@pytest.mark.parametrize("typed", [False, True])
def test_a_keyed_duckdb_read_answers_what_it_answered_before(rows: int, typed: bool) -> None:
    """``duckdb_arrow`` with no ``size`` (a point read, a settle, a load's typing): the same table as its million-row
    batch gave, with DuckDB's own types and cast to declared ones."""
    connection = duckdb.connect()
    sql = "SELECT i, 'x' || i AS s, CASE WHEN i % 3 = 0 THEN NULL ELSE i * 1.5 END AS f FROM range($1) AS r(i)"
    types = {"s": pa.large_string(), "i": pa.int64(), "f": pa.float64()} if typed else None
    answer = threaded.duckdb_arrow(connection, sql, [rows], types)
    before = run_bound(connection, sql, [rows], lambda result: fetch_arrow(result, _ARROW_BATCH_ROWS))
    if types is not None:
        before = before.select(list(types)).cast(pa.schema([pa.field(name, kind) for name, kind in types.items()]))
    assert answer.equals(before, check_metadata=True)


@pytest.mark.parametrize("rows", [0, 1, 50, 5_000])
def test_a_copy_jobs_answer_is_the_table_it_was_before(rows: int) -> None:
    """``copy_reads._table_of`` over a relation and over an executed result: the table their unsized read gave."""
    connection = duckdb.connect()
    sql = f"SELECT i, 'x' || i AS s, (i * 0.01)::DECIMAL(12, 2) AS d FROM range({rows}) AS r(i) ORDER BY i"  # noqa: S608
    relation = _table_of(connection.sql(sql))
    assert relation.equals(connection.sql(sql).to_arrow_table(), check_metadata=True)
    executed = _table_of(connection.execute(sql))
    assert executed.equals(connection.execute(sql).to_arrow_table(), check_metadata=True)


@pytest.mark.parametrize("rows", [0, 1, 50, 5_000])
def test_row_digests_are_the_digests_they_were_before(rows: int) -> None:
    """``volume_fulls.row_digests``: each row's hash, in the rows' order, as its unsized relation read gave them."""
    table = pa.table(
        {
            "id": pa.array(range(rows), pa.int64()),
            "name": pa.array([None if i % 4 == 0 else f"n{i}" for i in range(rows)], pa.string()),
            "share": pa.array([None if i % 6 == 0 else i * 0.25 for i in range(rows)], pa.float64()),
        }
    )
    kinds = fingerprint_kinds({name: table.schema.field(name).type for name in table.column_names})
    canonical, text = _rendered_rows(table, kinds)
    with duckdb.connect(config={"threads": _FINGERPRINT_THREADS}) as con:
        before = con.from_arrow(canonical).select(f"md5({text}) AS digest").to_arrow_table().column("digest")
    assert row_digests(table, kinds).equals(before)


def _chunk_rows(table: Any) -> list[list[int]]:
    return [[len(chunk) for chunk in column.chunks] for column in table.columns]


@pytest.mark.parametrize("rows", [0, 50, 2_049, 5_000, 2_500_000])
def test_an_answer_keeps_the_chunks_a_million_row_batch_gave(rows: int) -> None:
    """Flips if an answer read a vector a piece is handed back as one chunk per 2,048 rows: a table published or
    written from it would hold that many batches, a shape no reader of its files was measured on. Each column's chunks
    are the old reads': one up to a million rows, then a million a chunk."""
    connection = duckdb.connect()
    sql = "SELECT i, 'x' || i AS s FROM range($1) AS r(i)"
    before = run_bound(connection, sql, [rows], lambda result: fetch_arrow(result, _ARROW_BATCH_ROWS))
    expected = _chunk_rows(before)
    assert _chunk_rows(query_arrow(connection, sql, [rows])) == expected
    assert _chunk_rows(threaded.duckdb_arrow(connection, sql, [rows], None)) == expected
    assert _chunk_rows(_table_of(connection.sql(f"SELECT i, 'x' || i AS s FROM range({rows}) AS r(i)"))) == expected


def test_an_empty_answer_keeps_its_declared_schema() -> None:
    connection = duckdb.connect()
    answer = query_arrow(connection, _SHAPED, [0])
    assert answer.num_rows == 0
    assert answer.schema.names == ["i", "s", "d", "ts", "n", "t"]
    assert answer.schema.field("d").type == pa.decimal128(18, 4)


class _MallInfo2(ctypes.Structure):
    """glibc's ``struct mallinfo2`` (``malloc.h``), every field a ``size_t``: read here apart from the code under test,
    as the shared Arrow worker heap tests read it."""

    _fields_ = [
        (name, ctypes.c_size_t)
        for name in (
            "arena",
            "ordblks",
            "smblks",
            "hblks",
            "hblkhd",
            "usmblks",
            "fsmblks",
            "uordblks",
            "fordblks",
            "keepcost",
        )
    ]


def _heap_in_use() -> int | None:
    """the C heap glibc says is in use (``mallinfo2``: ``uordblks``, plus its own maps ``hblkhd``); None without
    glibc."""
    try:
        read = ctypes.CDLL(None).mallinfo2
    except AttributeError, OSError:
        # NOSILENT: no glibc (macOS, musl): the caller skips
        return None
    read.restype = _MallInfo2
    info = read()
    return int(info.uordblks) + int(info.hblkhd)


def test_a_small_answer_holds_heap_by_its_rows() -> None:
    """Flips if a 50-row ``query_arrow`` answer holds a million-row batch's buffers: ~21 MB of glibc heap in use while
    held where its rows need a few KB (Linux; a few vectors' room is the bound)."""
    if _heap_in_use() is None:
        pytest.skip("no glibc: its heap cannot be read")
    connection = duckdb.connect()
    query_arrow(connection, _SHAPED, [50])  # warm: the statement's plan and DuckDB's own first allocations
    before = _heap_in_use()
    held = [query_arrow(connection, _SHAPED, [50]) for _ in range(4)]
    after = _heap_in_use()
    assert before is not None and after is not None
    grown = (after - before) / len(held)
    assert all(answer.num_rows == 50 for answer in held)
    assert grown < 1 << 20, f"each 50-row answer held {grown / (1 << 20):.1f} MiB of C heap"
