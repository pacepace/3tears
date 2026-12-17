"""DuckDB answers as Arrow: ``execute_arrow`` writes a query's rows without the interpreter lock, and ``arrow_rows``
makes the rows ``execute_query`` answers of them a piece at a time.

``execute_query`` makes a Python object of every value in one ``fetchall``, holding the interpreter lock (the event
loop's too) for as long as the answer is large; ``execute_arrow`` answers the same rows as Arrow, which DuckDB writes
with the lock let go. A caller that needs dict rows takes them through ``arrow_rows``: each value is the one
``fetchall`` answers (a ``SUM`` an ``int``, a UUID a ``uuid.UUID``, an interval a ``timedelta``, a map a ``dict``), and
no call makes more than a few hundred rows. A text ``NUMERIC`` (the rail's form) is typed in Arrow where that is exact,
storing what its dict row stores.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import tracemalloc
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import Column, MetaData, Numeric, String, Table
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_TABLE

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")

from threetears.core.cache.base import stored_decimal  # noqa: E402
from threetears.core.cache.duckdb import DuckDBBackend, arrow_rows, query_arrow, read_arrow  # noqa: E402


@pytest.fixture()
def backend() -> Any:
    metadata = MetaData()
    Table(
        "shares",
        metadata,
        Column("id", String, primary_key=True),
        Column("share", Numeric(12, 4)),
        info={L1_EVICTION_INFO: TEST_L1_TABLE},
    )
    made = DuckDBBackend()
    made.initialize(metadata)
    connection = made.get_connection()
    connection.execute("CREATE TYPE mood AS ENUM ('calm', 'busy')")
    connection.execute(
        "CREATE TABLE every_type (i BIGINT, d DECIMAL(18,3), ts TIMESTAMPTZ, tn TIMESTAMP, dt DATE, u UUID, s VARCHAR, "
        "b BLOB, iv INTERVAL, m MAP(VARCHAR, INTEGER), l INTEGER[], st STRUCT(a INTEGER), e mood, h HUGEINT, f DOUBLE)"
    )
    connection.execute(
        "INSERT INTO every_type VALUES (1, 1.5, '2026-11-03 20:00:00+00', '2026-11-03 20:00:00', '2026-11-03', "
        "'3b62f72b-81ea-4142-aeb2-33ddcae51b69', 'x', 'ab'::BLOB, INTERVAL '1 month 2 days 3 seconds', MAP {'k': 1}, "
        "[1, 2], {'a': 1}, 'calm', 5, 0.1), (NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, "
        "NULL, NULL, NULL)"
    )
    yield made
    made.reset()


def _alike(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> None:
    assert len(left) == len(right)
    for one, other in zip(left, right, strict=True):
        assert list(one) == list(other)
        for name in one:
            assert (one[name], type(one[name])) == (other[name], type(other[name])), name


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM every_type",
        # a SUM of integers is DuckDB's HUGEINT, which its Arrow writes as decimal128(38, 0)
        "SELECT s, SUM(i) AS total, COUNT(*) AS n, AVG(i) AS mean, LIST(h) AS hs FROM every_type GROUP BY s ORDER BY s",
        "SELECT 170141183460469231731687303715884105727::HUGEINT AS widest",
    ],
)
def test_arrow_rows_are_the_rows_execute_query_answers(backend: Any, sql: str) -> None:
    _alike(arrow_rows(backend.execute_arrow(sql)), backend.execute_query(sql))


def test_an_answer_names_each_columns_duckdb_type_and_a_sum_is_an_integer(backend: Any) -> None:
    table = backend.execute_arrow("SELECT SUM(i) AS total, s FROM every_type GROUP BY s")
    assert table.schema.field("total").type == pa.int64()
    assert table.schema.field("total").metadata[b"duckdb_type"] == b"HUGEINT"
    assert table.schema.field("s").metadata[b"duckdb_type"] == b"VARCHAR"


def test_a_nested_value_arrow_holds_otherwise_than_fetchall_is_refused(backend: Any) -> None:
    with pytest.raises(ValueError, match="execute_query"):
        arrow_rows(backend.execute_arrow("SELECT LIST(u) AS us FROM every_type"))


class _Pieces:
    """an answer that records the pieces it is asked for."""

    def __init__(self, table: Any) -> None:
        self.table = table
        self.schema = table.schema
        self.asked: list[int] = []

    def to_batches(self, max_chunksize: int) -> Any:
        self.asked.append(max_chunksize)
        return self.table.to_batches(max_chunksize=max_chunksize)


def test_arrow_rows_are_made_a_piece_at_a_time(backend: Any) -> None:
    answer = _Pieces(backend.execute_arrow("SELECT range AS i FROM range(1000)"))
    rows = arrow_rows(answer)
    assert [row["i"] for row in rows] == list(range(1000))
    # a few hundred rows a call, never the whole answer in one
    assert len(answer.asked) == 1 and answer.asked[0] < 1000


#: the source the query of :func:`test_execute_arrow_lets_go_of_the_interpreter_lock` reads: a process apart from
#: this interpreter that writes ``go`` into the pipe if this interpreter answers while the query waits on the pipe, or
#: ``late`` if it says nothing for the seconds it is given
_SOURCE = r"""
import select, sys
with open(sys.argv[1], "w") as pipe:
    print("open", flush=True)
    said, _, _ = select.select([sys.stdin], [], [], float(sys.argv[2]))
    pipe.write("said\n" + ("go\n" if said and sys.stdin.readline() == "go\n" else "late\n"))
sys.stdin.read()
"""


def test_execute_arrow_lets_go_of_the_interpreter_lock(tmp_path: Path) -> None:
    """DuckDB works with the lock let go, and the answer is written as Arrow without a Python object a row.

    Counted in what happens, never timed. The query reads a pipe whose writer, another process, writes ``go`` only if
    this interpreter runs Python (reads ``open`` and answers) while the query is inside ``execute_arrow``; a call
    holding the lock while it works leaves the writer unanswered, and it writes ``late``. Then the answer: a Python
    object is made only with the lock held, and ``fetchall`` makes one of every value in one call, holding the lock for
    as long as the answer is large; ``execute_arrow`` makes none of its rows (Python's own allocations stay under a
    byte a row, where ``fetchall``'s peak at some 475 a row here).

    It once compared this thread's CPU time for the two answers, which a busy host failed (markpace-mbp, 2026-12-17:
    0.097 s against 0.472 s, about 0.01 s on a quiet one): a CPU clock counts DuckDB's own work done on this thread
    with the lock let go, and a busy host leaves more of that work here.
    """
    made = DuckDBBackend()
    made.initialize(MetaData())
    pipe = tmp_path / "source"
    os.mkfifo(pipe)
    source = subprocess.Popen(  # noqa: S603  this interpreter, running _SOURCE
        [sys.executable, "-c", _SOURCE, str(pipe), "20"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    answers: list[Any] = []
    sql = f"SELECT said FROM read_csv('{pipe}', header = true, columns = {{'said': 'VARCHAR'}})"
    query = threading.Thread(target=lambda: answers.append(made.execute_arrow(sql)))
    query.start()
    assert source.stdout is not None and source.stdin is not None
    # the writer's open returns once the query has opened the pipe: the query is inside execute_arrow
    assert source.stdout.readline() == "open\n"
    source.stdin.write("go\n")
    source.stdin.close()
    query.join(30)
    assert source.wait(30) == 0
    assert not query.is_alive()
    assert answers[0].column("said").to_pylist() == ["go"]

    rows = "SELECT range AS i, range * 1.5 AS f, 'name' || range AS s FROM range({})"
    made.execute_arrow(rows.format(1))
    tracemalloc.start()
    try:
        made.execute_arrow(rows.format(300_000))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    made.reset()
    assert peak < 300_000, peak


def test_a_text_numeric_is_stored_as_its_dict_row_is(backend: Any) -> None:
    """the rail answers a NUMERIC as its digits; typed in Arrow, it stores what the same row as a dict stores."""
    rows: list[dict[str, str | None]] = [
        {"id": "a", "share": "0.5000"},
        {"id": "b", "share": "1.5"},
        {"id": "c", "share": "2.12345"},
        {"id": "d", "share": None},
    ]
    _, stored = backend.storage_arrow("shares", pa.Table.from_pylist(rows), "id")
    as_dicts = [None if row["share"] is None else stored_decimal(row["share"], 4) for row in rows]
    assert stored.column("share").to_pylist() == as_dicts
    assert stored.column("share").to_pylist() == [Decimal("0.5000"), Decimal("1.5000"), Decimal("2.1235"), None]


def test_the_last_row_of_each_key_is_stored_in_row_order(backend: Any) -> None:
    """Flips if storage_arrow keeps any row but the last of a key, or reorders the rows it keeps, as a batch of dict
    rows keeps them (by Arrow's hash kernels: threetears.core.arrow_keys.last_rows, never an Acero group_by)."""
    rows = pa.Table.from_pylist(
        [
            {"id": "a", "share": "1"},
            {"id": "b", "share": "2"},
            {"id": "a", "share": "3"},
            {"id": "c", "share": "4"},
            {"id": "b", "share": "5"},
        ]
    )
    _, stored = backend.storage_arrow("shares", rows, "id")
    assert stored.column("id").to_pylist() == ["a", "c", "b"]
    assert stored.column("share").to_pylist() == [Decimal("3.0000"), Decimal("4.0000"), Decimal("5.0000")]
    _, unique = backend.storage_arrow("shares", rows, "id", unique_keys=True)
    assert unique.num_rows == 5


def test_text_numerics_the_cast_takes_are_typed_in_arrow(backend: Any) -> None:
    rows = pa.Table.from_pylist([{"id": "a", "share": "0.5000"}, {"id": "b", "share": "1.5"}])
    _, stored = backend.storage_arrow("shares", rows, "id")
    assert stored.schema.field("share").type == pa.decimal128(38, 4)


def test_a_read_snapshots_cursor_answers_arrow_alike(backend: Any) -> None:
    sql = "SELECT * FROM every_type"
    with backend.read_snapshot() as cursor:
        answer = query_arrow(cursor, sql)
    assert answer.equals(backend.execute_arrow(sql))


class _RowsAlone:
    """a read answering rows alone (``execute_query``), no Arrow of its own: what a consumer's test doubles were."""

    def __init__(self, backend: Any) -> None:
        self._backend = backend

    def execute_query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        return list(self._backend.execute_query(sql, params))


def test_read_arrow_answers_the_reads_own_arrow(backend: Any) -> None:
    """Flips if ``read_arrow`` answers anything but the read's own ``execute_arrow`` (its parameters bound, each
    column's DuckDB type named): rows made Python dicts and back lose the types (a UUID a string, a HUGEINT's sum)."""
    sql = "SELECT * FROM every_type WHERE i = ?"
    answer = read_arrow(backend, sql, (1,))
    assert answer.equals(backend.execute_arrow(sql, (1,)))
    assert answer.num_rows == 1
    assert answer.schema.field("u").metadata == backend.execute_arrow(sql, (1,)).schema.field("u").metadata


def test_read_arrow_refuses_a_read_with_no_arrow_of_its_own(backend: Any) -> None:
    """Flips if ``read_arrow`` falls back to a read's dict rows (``execute_query`` made Arrow by ``from_pylist``):
    a read that answers no Arrow is refused, never answered another way."""
    with pytest.raises(AttributeError, match="execute_arrow"):
        read_arrow(cast(Any, _RowsAlone(backend)), "SELECT * FROM every_type")
