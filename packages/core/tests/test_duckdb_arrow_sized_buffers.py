"""A DuckDB answer made Arrow holds buffers sized by its rows, never by a million-row batch.

DuckDB sizes every column's buffers of an Arrow batch for the rows the batch is asked for and fills only the rows the
answer has. Asked for one batch of a million rows (its default, and ``fetch_arrow``'s cap), a 50-row answer held
21.6 MB of glibc heap while Arrow said ``nbytes`` 1,325 (Linux aarch64, DuckDB 1.5.5, memray), so nothing that bounds
Arrow bytes saw it: a report's page memo and an LSF load worker, keeping such answers, held 5-16 GiB "in use". The
result is still fetched a million rows a batch (a large read costs what it did), and a batch at most half full is
copied once into buffers sized by its rows; the answers and their chunk boundaries are the old ones.
"""

from __future__ import annotations

import ctypes
import hashlib
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import MetaData

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")

from threetears.core.cache import duckdb as duckdb_cache  # noqa: E402
from threetears.core.cache.duckdb import (  # noqa: E402
    DuckDBBackend,
    fetch_arrow,
    fetch_arrow_sized,
    query_arrow,
)
from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections.volume_fulls import fingerprint_kinds, row_digests  # noqa: E402
from threetears.core.keyed import threaded  # noqa: E402

#: the rows ``fetch_arrow`` caps one batch at, and DuckDB's own default: the batch every unsized read asked for
_MILLION = 1_000_000

#: the methods DuckDB makes a result's or relation's Arrow table with
_ARROW_READS = ("to_arrow_table", "fetch_arrow_table", "arrow")

#: a statement of every shape the tests read: integers, text, an exact decimal, a timestamp, nulls every seventh row
_SHAPED = (
    "SELECT i, 'name-' || i AS s, (i * 1.25)::DECIMAL(18, 4) AS d, TIMESTAMP '2026-11-03' + to_seconds(i) AS ts, "
    "CASE WHEN i % 7 = 0 THEN NULL ELSE i * 3 END AS n, CASE WHEN i % 5 = 0 THEN NULL ELSE 'x' || i END AS t "
    "FROM range(?) AS r(i) ORDER BY i"
)

#: what a right-sized copy may take from Arrow's pool past its rows' bytes: each buffer padded to 64 bytes
_POOL_SLACK = 64 << 10


class _Spy:
    """a DuckDB result or relation as it is, every Arrow table DuckDB answers kept in ``fetched``: the buffers DuckDB
    allocated, at the capacity it was asked for."""

    def __init__(self, inner: Any, fetched: list[Any]) -> None:
        self._inner = inner
        self._fetched = fetched

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._inner, name)
        if name not in _ARROW_READS:
            return found

        def read(*args: Any, **kwargs: Any) -> Any:
            table = found(*args, **kwargs)
            self._fetched.append(table)
            return table

        return read


def _spied_run_bound(fetched: list[Any]) -> Callable[..., Any]:
    def spied(conn: Any, query: str, params: Any, answer: Callable[[Any], Any]) -> Any:
        return run_bound(conn, query, params, lambda result: answer(_Spy(result, fetched)))

    return spied


def _addresses(batch: Any) -> set[int]:
    """every buffer of a batch (children included) by its address."""
    return {
        buffer.address
        for column in batch.columns
        for buffer in column.buffers()
        if buffer is not None and buffer.size > 0
    }


def _fetched_addresses(fetched: list[Any]) -> set[int]:
    return {address for table in fetched for batch in table.to_batches() for address in _addresses(batch)}


def _before(connection: Any, sql: str, params: list[Any]) -> tuple[Any, list[str]]:
    """the table ``query_arrow`` read before, one batch sized for a million rows, and each column's DuckDB type."""

    def read(result: Any) -> tuple[Any, list[str]]:
        return fetch_arrow(result, _MILLION), [str(column[1]) for column in result.description]

    answer: tuple[Any, list[str]] = run_bound(connection, sql, params, read)
    return answer


def _assert_right_sized(answer: Any, fetched: list[Any], grown: int) -> None:
    """no buffer of the answer is one DuckDB allocated for a million rows, and the copies Arrow's pool made for it are
    about its rows' bytes."""
    shared = set().union(*(_addresses(batch) for batch in answer.to_batches())) & _fetched_addresses(fetched)
    assert not shared, f"{len(shared)} buffers of the answer are the million-row batch's own"
    assert answer.nbytes // 2 <= grown <= 2 * answer.nbytes + _POOL_SLACK, (grown, answer.nbytes)


@pytest.mark.parametrize("rows", [0, 1, 50, 5_000, 400_000])
def test_query_arrow_holds_no_million_row_buffer(rows: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if ``query_arrow`` (so ``DuckDBBackend.execute_arrow``) hands back the buffers DuckDB allocated for a
    million rows: a 50-row answer then held 21.6 MB of heap that its ``nbytes`` (1,325) never showed. Each buffer must
    be a copy from Arrow's pool sized by the rows."""
    fetched: list[Any] = []
    monkeypatch.setattr(duckdb_cache, "run_bound", _spied_run_bound(fetched))
    connection = duckdb.connect()
    before = pa.total_allocated_bytes()
    answer = query_arrow(connection, _SHAPED, [rows])
    grown = pa.total_allocated_bytes() - before
    assert answer.num_rows == rows
    assert fetched, "the answer was not read through a DuckDB Arrow read"
    _assert_right_sized(answer, fetched, grown)


@pytest.mark.parametrize(("rows", "copied"), [(600_000, []), (2_500_000, [2])])
def test_a_large_answer_keeps_its_full_batches_uncopied(
    rows: int, copied: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a batch over half full is copied (a large read would pay the copy's time and peak), or if the last,
    at most half-full batch of a large answer is not."""
    fetched: list[Any] = []
    monkeypatch.setattr(duckdb_cache, "run_bound", _spied_run_bound(fetched))
    connection = duckdb.connect()
    sql = "SELECT i, 'x' || i AS s FROM range($1) AS r(i)"
    before = pa.total_allocated_bytes()
    answer = query_arrow(connection, sql, [rows])
    grown = pa.total_allocated_bytes() - before
    fetched_batches = [batch for table in fetched for batch in table.to_batches()]
    batches = answer.to_batches()
    assert [batch.num_rows for batch in batches] == [batch.num_rows for batch in fetched_batches]
    for at, (batch, original) in enumerate(zip(batches, fetched_batches, strict=True)):
        if at in copied:
            assert not _addresses(batch) & _addresses(original), at
        else:
            assert _addresses(batch) == _addresses(original), at
    expected = sum(batches[at].nbytes for at in copied)
    assert expected // 2 <= grown <= 2 * expected + _POOL_SLACK, (grown, expected)


def test_execute_arrow_holds_no_million_row_buffer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if the backend's ``execute_arrow`` hands back a million-row batch's buffers."""
    fetched: list[Any] = []
    monkeypatch.setattr(duckdb_cache, "run_bound", _spied_run_bound(fetched))
    backend = DuckDBBackend()
    backend.initialize(MetaData())
    try:
        before = pa.total_allocated_bytes()
        answer = backend.execute_arrow(_SHAPED, (50,))
        grown = pa.total_allocated_bytes() - before
    finally:
        backend.reset()
    assert answer.num_rows == 50
    _assert_right_sized(answer, fetched, grown)


def test_a_keyed_duckdb_read_with_no_bound_holds_no_million_row_buffer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if a keyed read on DuckDB given no ``size`` (a point read's, a settle's) hands back a million-row batch's
    buffers."""
    fetched: list[Any] = []
    monkeypatch.setattr(threaded, "run_bound", _spied_run_bound(fetched))
    connection = duckdb.connect()
    before = pa.total_allocated_bytes()
    answer = threaded.duckdb_arrow(connection, "SELECT i, 'x' || i AS s FROM range($1) AS r(i)", [50], None)
    grown = pa.total_allocated_bytes() - before
    assert answer.num_rows == 50
    _assert_right_sized(answer, fetched, grown)


def test_a_copy_jobs_relation_answer_holds_no_million_row_buffer() -> None:
    """Flips if a copy job's DuckDB answer is made one table holding a million-row batch's buffers."""
    fetched: list[Any] = []
    connection = duckdb.connect()
    relation = _Spy(connection.sql("SELECT i, 'x' || i AS s FROM range(50) AS r(i)"), fetched)
    before = pa.total_allocated_bytes()
    answer = fetch_arrow_sized(relation)
    grown = pa.total_allocated_bytes() - before
    assert answer.num_rows == 50
    _assert_right_sized(answer, fetched, grown)


@pytest.mark.parametrize("rows", [0, 1, 50, 2_049, 5_000])
def test_query_arrow_answers_what_it_answered_before(rows: int) -> None:
    """The same table as before, schema and field metadata included, for every shape: empty, one row, one vector's
    part, just past a vector, several vectors of text, decimals, timestamps and nulls."""
    connection = duckdb.connect()
    answer = query_arrow(connection, _SHAPED, [rows])
    before, codes = _before(connection, _SHAPED, [rows])
    # the statement holds no 128-bit integer, so the typed answer is the fetched table, each field named its DuckDB type
    assert answer.schema.equals(before.schema, check_metadata=False)
    assert [list((field.metadata or {}).values()) for field in answer.schema] == [[code.encode()] for code in codes]
    assert answer.equals(before, check_metadata=False)


@pytest.mark.parametrize("rows", [0, 1, 50, 5_000])
@pytest.mark.parametrize("typed", [False, True])
def test_a_keyed_duckdb_read_answers_what_it_answered_before(rows: int, typed: bool) -> None:
    """``duckdb_arrow`` with no ``size`` (a point read, a settle, a load's typing): the same table as its million-row
    batch gave, with DuckDB's own types and cast to declared ones."""
    connection = duckdb.connect()
    sql = "SELECT i, 'x' || i AS s, CASE WHEN i % 3 = 0 THEN NULL ELSE i * 1.5 END AS f FROM range($1) AS r(i)"
    types = {"s": pa.large_string(), "i": pa.int64(), "f": pa.float64()} if typed else None
    answer = threaded.duckdb_arrow(connection, sql, [rows], types)
    before = run_bound(connection, sql, [rows], lambda result: fetch_arrow(result, _MILLION))
    if types is not None:
        before = before.select(list(types)).cast(pa.schema([pa.field(name, kind) for name, kind in types.items()]))
    assert answer.equals(before, check_metadata=True)


@pytest.mark.parametrize("rows", [0, 1, 50, 5_000])
def test_a_copy_jobs_answer_is_the_table_it_was_before(rows: int) -> None:
    """A copy job's DuckDB answer (``copy_reads`` makes it a table with ``fetch_arrow_sized``), a relation and an
    executed result: the table their unsized read gave."""
    connection = duckdb.connect()
    sql = f"SELECT i, 'x' || i AS s, (i * 0.01)::DECIMAL(12, 2) AS d FROM range({rows}) AS r(i) ORDER BY i"  # noqa: S608
    relation = fetch_arrow_sized(connection.sql(sql))
    assert relation.equals(connection.sql(sql).to_arrow_table(), check_metadata=True)
    executed = fetch_arrow_sized(connection.execute(sql))
    assert executed.equals(connection.execute(sql).to_arrow_table(), check_metadata=True)


@pytest.mark.parametrize("rows", [0, 1, 50, 5_000])
def test_row_digests_are_the_digests_they_were_before(rows: int) -> None:
    """``volume_fulls.row_digests``: each row's hash, in the rows' order, by its written rule, worked here without
    DuckDB: the MD5 of the row's text, each column ``<bytes>:<text>``, a NULL ``-``."""
    names = [None if i % 4 == 0 else f"n\u00e9{i}" for i in range(rows)]
    table = pa.table({"id": pa.array(range(rows), pa.int64()), "name": pa.array(names, pa.string())})
    kinds = fingerprint_kinds({name: table.schema.field(name).type for name in table.column_names})

    def text(value: str | None) -> str:
        return "-" if value is None else f"{len(value.encode())}:{value}"

    expected = [hashlib.md5((text(str(i)) + text(name)).encode()).hexdigest() for i, name in enumerate(names)]  # noqa: S324
    assert row_digests(table, kinds).to_pylist() == expected


def _chunk_rows(table: Any) -> list[list[int]]:
    return [[len(chunk) for chunk in column.chunks] for column in table.columns]


@pytest.mark.parametrize("rows", [0, 50, 2_049, 5_000, 2_500_000])
def test_an_answer_keeps_the_chunks_a_million_row_batch_gave(rows: int) -> None:
    """Flips if an answer is handed back in other chunks than before (one per 2,048 rows, say): a table published or
    written from it would hold that many batches, a shape no reader of its files was measured on. Each column's chunks
    are the old reads': one up to a million rows, then a million a chunk."""
    connection = duckdb.connect()
    sql = "SELECT i, 'x' || i AS s FROM range($1) AS r(i)"
    before = run_bound(connection, sql, [rows], lambda result: fetch_arrow(result, _MILLION))
    expected = _chunk_rows(before)
    assert _chunk_rows(query_arrow(connection, sql, [rows])) == expected
    assert _chunk_rows(threaded.duckdb_arrow(connection, sql, [rows], None)) == expected
    relation = connection.sql(f"SELECT i, 'x' || i AS s FROM range({rows}) AS r(i)")
    assert _chunk_rows(fetch_arrow_sized(relation)) == expected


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
