"""The keyset pager's cursor: one condition both Postgres and YugabyteDB seek by, the same rows either way."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import duckdb
import pyarrow as pa  # type: ignore[import-untyped]
import pytest

from threetears.core.backends.protocol import L3Page
from threetears.core.keyed import ThreadedDuckDB
from threetears.core.keyset import keyset_arrow_pages, keyset_scope_pages, read_keyset_pages


class _Recorded:
    """answers each page from rows held here, as Postgres would, and keeps each statement."""

    def __init__(self, rows: list[dict[str, Any]], key: tuple[str, ...]) -> None:
        self.rows = rows
        self.key = key
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    async def answers_from_yugabyte(self) -> bool:
        return False

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        self.statements.append((sql, params))
        limit = int(sql.rsplit("LIMIT ", 1)[1])
        if "> (" not in sql:
            return self.rows[:limit]
        cursor = tuple(params[-len(self.key) :])
        return [row for row in self.rows if tuple(row[c] for c in self.key) > cursor][:limit]


class TestTheCursor:
    async def test_a_multi_column_cursor_is_the_bound_the_row_comparison_and_its_expansion(self) -> None:
        """Flips if a page past its cursor on Postgres stops naming the leading bound, the row comparison Postgres seeks
        by, or the expansion."""
        rows = [{"a": a, "b": b, "c": c} for a in range(3) for b in range(3) for c in range(3)]
        recorded = _Recorded(rows, ("a", "b", "c"))

        read = await read_keyset_pages(recorded, "SELECT * FROM t", ("a", "b", "c"), page_size=10)

        assert read.rows == rows
        sql, params = recorded.statements[1]
        assert sql == (
            'SELECT * FROM t WHERE "a" >= $1 AND ("a", "b", "c") > ($1, $2, $3) '
            'AND ("a" > $1 OR ("a" = $1 AND ("b" > $2 OR ("b" = $2 AND ("c" > $3))))) '
            'ORDER BY "a", "b", "c" LIMIT 11'
        )
        assert params == (1, 0, 0)

    async def test_a_one_column_cursor_is_one_comparison(self) -> None:
        """Flips if a one-column key's cursor grows conditions it needs none of."""
        recorded = _Recorded([{"a": n, "b": 0, "c": 0} for n in range(5)], ("a",))

        await read_keyset_pages(recorded, "SELECT * FROM t", ("a",), page_size=2, where={"b": 0})

        assert 'WHERE "b" = $1 AND ("a") > ($2) ORDER BY "a" LIMIT 3' in recorded.statements[1][0]


class _ByteCapped:
    """a broker that cuts each reply at ``cap`` bytes, a row costing ``row_bytes``, and announces the cap; or, with
    ``announce`` off, an older one that says nothing of it."""

    def __init__(self, rows: list[dict[str, Any]], cap: int, row_bytes: int, *, announce: bool = True) -> None:
        self.rows = rows
        self.cap = cap
        self.announce = announce
        self.row_bytes = row_bytes
        self.asked: list[int] = []
        self.cut = 0

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        raise AssertionError("a byte-capped transport is read a page at a time")

    async def fetch_page(self, sql: str, *params: Any) -> L3Page:
        limit = int(sql.rsplit("LIMIT ", 1)[1])
        self.asked.append(limit)
        after = [row for row in self.rows if "> (" not in sql or (row["a"],) > (params[-1],)][:limit]
        fits = self.cap // self.row_bytes
        truncated = len(after) > fits
        self.cut += truncated
        answered = after[:fits]
        return L3Page(
            rows=answered,
            truncated=truncated,
            reply_bytes=len(answered) * self.row_bytes,
            reply_cap=self.cap if self.announce else None,
        )


class TestAPageSizedByBytes:
    async def test_pages_grow_to_the_budget_and_a_cut_page_loses_no_row(self) -> None:
        """Flips if a byte-capped read stays at its first page's rows, or a page the transport cut loses its tail."""
        rows = [{"a": n} for n in range(10_000)]
        # 100 bytes a row under a 50,000-byte cap: 500 fit; the first page asks for 2,000 and is cut
        transport = _ByteCapped(rows, cap=50_000, row_bytes=100)

        read = await read_keyset_pages(transport, "SELECT * FROM t", ("a",), page_size=2_000)

        assert read.rows == rows
        assert transport.cut >= 1
        # sized to 80% of the cap after the first page: 400 rows a page, never cut again
        assert transport.asked[1:3] == [401, 401]

    async def test_a_broker_that_announces_no_cap_is_paged_by_rows(self) -> None:
        """Flips if a page from an older broker, which announces no cap, is resized from its bytes."""
        rows = [{"a": n} for n in range(2_500)]
        transport = _ByteCapped(rows, cap=10**9, row_bytes=100, announce=False)

        read = await read_keyset_pages(transport, "SELECT * FROM t", ("a",), page_size=999)

        assert read.rows == rows
        assert set(transport.asked) == {1000}


class _OnYugabyte:
    """an in-process DuckDB L3 that says it is YugabyteDB, keeping each statement it was sent."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self._inner = ThreadedDuckDB(conn)
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    async def answers_from_yugabyte(self) -> bool:
        return True

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        self.statements.append((sql, params))
        return await self._inner.fetch(sql, *params)


class _Counted(_OnYugabyte):
    """the same L3, counting how often it is asked which database it is."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        super().__init__(conn)
        self.asked = 0

    async def answers_from_yugabyte(self) -> bool:
        self.asked += 1
        return True


@pytest.fixture
def feed() -> Iterator[duckdb.DuckDBPyConnection]:
    """a table keyed (s, a, b, c): two states, each 3 x 4 x 5 rows."""
    conn = duckdb.connect()
    conn.execute("CREATE TABLE t (s VARCHAR, a BIGINT, b BIGINT, c BIGINT, PRIMARY KEY (s, a, b, c))")
    conn.execute(
        "INSERT INTO t SELECT s, a, b, c FROM (VALUES ('x'), ('y')) v(s), range(3) p(a), range(4) q(b), range(5) r(c)"
    )
    yield conn
    conn.close()


def _ordered(conn: duckdb.DuckDBPyConnection, where: str = "") -> list[tuple[Any, ...]]:
    return [tuple(row) for row in conn.execute(f"SELECT s, a, b, c FROM t {where} ORDER BY s, a, b, c").fetchall()]  # noqa: S608


class TestTheCursorOnYugabyte:
    async def test_a_cursor_steps_down_the_key_an_equality_prefix_and_one_range_a_statement(
        self, feed: duckdb.DuckDBPyConnection
    ) -> None:
        """Flips if a page past a multi-column cursor on YugabyteDB (a hashed lead's walk, the lead pinned a value a
        statement) names the leading bound, the row comparison or its expansion (YugabyteDB seeks them by the leading
        bound alone, reading its value's rows again each page), or if the steps lose or repeat a row."""
        l3 = _OnYugabyte(feed)

        read = await read_keyset_pages(
            l3, "SELECT s, a, b, c FROM t", ("s", "a", "b", "c"), page_size=7, lead_array="text[]"
        )

        assert [tuple(row.values()) for row in read.rows] == _ordered(feed)
        past = [sql for sql, params in l3.statements if len(params) > 1 and not sql.startswith("SELECT DISTINCT")]
        assert past, l3.statements
        assert not [sql for sql in past if " >= " in sql or ") > (" in sql or " OR " in sql], past
        steps = ['"a" = $2 AND "b" = $3 AND "c" > $4 ORDER BY', '"a" = $2 AND "b" > $3 ORDER BY', '"a" > $2 ORDER BY']
        assert all(any(step in sql for step in steps) for sql in past), past
        assert all(any(step in sql for sql in past) for step in steps), past
        # a statement a page, and one more for each step whose page came back short: at most the key's columns more
        pages = len(read.rows) // 7 + 1
        assert len(past) <= 2 * pages + 2 * 3, (len(past), pages)

    async def test_a_read_pinned_by_equality_asks_its_engine_once_and_steps_its_cursor(
        self, feed: duckdb.DuckDBPyConnection
    ) -> None:
        """Flips if a read naming no hashed lead whose equality filter pins its lead asks which database it reads more
        than once, or pages past its cursor on YugabyteDB by any form but the steps (the three forms YugabyteDB seeks
        by the leading bound alone, reading the pinned value's rows again each page; owner ruling 2026-12-20), or
        loses or repeats a row."""
        l3 = _Counted(feed)

        read = await read_keyset_pages(
            l3, "SELECT s, a, b, c FROM t", ("s", "a", "b", "c"), page_size=7, where={"s": "y"}
        )

        assert [tuple(row.values()) for row in read.rows] == _ordered(feed, "WHERE s = 'y'")
        assert l3.asked == 1
        past = [sql for sql, params in l3.statements if len(params) > 1]
        assert past, l3.statements
        assert not [sql for sql in past if " >= " in sql or ") > (" in sql or " OR " in sql], past
        steps = ['"a" = $2 AND "b" = $3 AND "c" > $4 ORDER BY', '"a" = $2 AND "b" > $3 ORDER BY', '"a" > $2 ORDER BY']
        assert all(any(step in sql for step in steps) for sql in past), past

    async def test_a_hashed_lead_s_walk_steps_its_cursor_past_the_lead_and_reads_each_row_once(
        self, feed: duckdb.DuckDBPyConnection
    ) -> None:
        """Flips if a state's read (the lead a set filter pins, walked on YugabyteDB) pages past its cursor by any form
        but the steps, or loses or repeats a row."""
        l3 = _OnYugabyte(feed)
        types = {"s": pa.string(), "a": pa.int64(), "b": pa.int64(), "c": pa.int64()}

        pages = [
            page
            async for page in keyset_scope_pages(
                l3,
                "t",
                ("s", "a", "b", "c"),
                types=types,
                scope_column="s",
                scope_values=["x"],
                scope_array="text[]",
                page_size=7,
            )
        ]

        rows = pa.concat_tables(pages)
        assert list(zip(*(rows.column(name).to_pylist() for name in types), strict=True)) == _ordered(
            feed, "WHERE s = 'x'"
        )
        reads = [sql for sql, _ in l3.statements if "unnest" not in sql]
        assert not [sql for sql in reads if " >= " in sql or ") > (" in sql or " OR " in sql], reads
        assert any('"a" = $2 AND "b" = $3 AND "c" > $4' in sql for sql in reads), reads


class TestTheFirstPage:
    async def test_a_caller_s_first_rows_size_the_first_page_alone(self) -> None:
        """Flips if a caller's ``first_rows`` is not what the first page asks for, or sizes a page after it."""
        rows = [{"a": n} for n in range(3_000)]
        transport = _ByteCapped(rows, cap=10**9, row_bytes=100, announce=False)

        pages = [
            page
            async for page in keyset_arrow_pages(
                _Arrowed(transport),
                "SELECT * FROM t",
                ("a",),
                types={"a": pa.int64()},
                page_size=999,
                first_rows=250,
            )
        ]

        assert sum(page.num_rows for page in pages) == 3_000
        assert transport.asked[:2] == [251, 251]

    async def test_no_first_rows_starts_at_the_page(self) -> None:
        """Flips if a read naming no ``first_rows`` starts anywhere but its page."""
        transport = _ByteCapped([{"a": n} for n in range(10)], cap=10**9, row_bytes=100, announce=False)

        [
            page
            async for page in keyset_arrow_pages(
                _Arrowed(transport), "SELECT * FROM t", ("a",), types={"a": pa.int64()}, page_size=999
            )
        ]

        assert transport.asked == [1000]

    async def test_first_rows_under_one_is_refused(self) -> None:
        """Flips if a first page of no rows is taken."""
        with pytest.raises(ValueError, match="at least one row"):
            [
                page
                async for page in keyset_arrow_pages(
                    _Arrowed(_ByteCapped([], cap=1, row_bytes=1)),
                    "SELECT * FROM t",
                    ("a",),
                    types={"a": pa.int64()},
                    page_size=10,
                    first_rows=0,
                )
            ]


class _Arrowed:
    """a byte-capped broker's pages as Arrow tables (``fetch_arrow_page``)."""

    def __init__(self, inner: _ByteCapped) -> None:
        self._inner = inner

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        raise AssertionError("a paging transport is read a page at a time")

    async def fetch_arrow_page(self, sql: str, *params: Any, types: Any) -> L3Page:
        page = await self._inner.fetch_page(sql, *params)
        return L3Page(
            rows=pa.Table.from_pylist(page.rows, schema=pa.schema(list(types.items()))),
            truncated=page.truncated,
            reply_bytes=page.reply_bytes,
            reply_cap=page.reply_cap,
        )
