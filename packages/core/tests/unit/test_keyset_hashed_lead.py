"""A keyset read of a hashed lead: which database the L3 answers from decides whether the read walks the lead's values.

The walk's plans are proven on YugabyteDB (``tests/integration/test_keyset_hashed_lead_live.py``); these pin which
reads walk (YugabyteDB, a lead named hashed, no filter pinning it), that every other read keeps the cursor's form, and
what the rail's proxy is asked to tell (``hub_capabilities``: an older hub names no dialect, and is Postgres).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import duckdb
import pytest

from threetears.core.backends.dialect import known_on_yugabyte
from threetears.core.backends.protocol import L3Page
from threetears.core.keyed import ThreadedDuckDB
from threetears.core.keyset import keyset_pages, read_keyset_pages


class _Rail:
    """the rail's proxy as a pod sees it: the capabilities its broker names, and the rows each statement answers."""

    def __init__(self, capabilities: frozenset[str], rows: list[dict[str, Any]]) -> None:
        self.capabilities = capabilities
        self.rows = rows
        self.statements: list[str] = []
        self.asked = 0

    async def hub_capabilities(self) -> frozenset[str]:
        self.asked += 1
        return self.capabilities

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        self.statements.append(sql)
        limit = int(sql.rsplit("LIMIT ", 1)[1])
        if sql.startswith("SELECT DISTINCT"):
            leads = sorted({row["state"] for row in self.rows})
            if " > $" in sql or " >= $" in sql:
                past = params[-1]
                leads = [lead for lead in leads if lead > past or (" >= $" in sql and lead == past)]
            return [{"state": lead} for lead in leads[:limit]]
        order = [column.strip('"') for column in sql.rsplit("ORDER BY ", 1)[1].split(" LIMIT")[0].split(", ")]
        rows = list(self.rows)
        if '"state" = ANY($1::text[])' in sql:
            rows = [row for row in rows if row["state"] in params[0]]
        if "> (" in sql:
            used = 1 if 'WHERE "state" = $1' in sql or 'WHERE ("state" = $1)' in sql or "ANY($1" in sql else 0
            if used and "ANY($1" not in sql:
                rows = [row for row in rows if row["state"] == params[0]]
            cursor = tuple(params[used : used + len(order)])
            rows = [row for row in rows if tuple(row[column] for column in order) > cursor]
        else:
            # equalities and one range (a filter, or a stepped cursor on YugabyteDB: ``"state" = $1 AND "geo" > $2``)
            for column, op, mark in re.findall(r'"(\w+)" (=|>) \$(\d+)(?!::)', sql):
                value = params[int(mark) - 1]
                rows = [row for row in rows if (row[column] == value if op == "=" else row[column] > value)]
        return sorted(rows, key=lambda row: tuple(row[column] for column in order))[:limit]


def _rows() -> list[dict[str, Any]]:
    return [{"state": state, "geo": geo} for state in ("IL", "TX", "VA") for geo in range(7)]


class TestWhichReadsWalkTheLead:
    async def test_a_hub_on_yugabytedb_walks_a_hashed_lead_value_by_value(self) -> None:
        """Flips if a read of a lead named hashed, from a hub whose broker names ``dialect:yugabyte``, pages by the
        cursor alone, or if the walk loses, repeats or reorders a row."""
        rail = _Rail(frozenset({"dialect:yugabyte"}), _rows())

        read = await read_keyset_pages(rail, "SELECT * FROM t", ("state", "geo"), page_size=5, lead_array="text[]")

        assert read.rows == _rows()
        assert rail.statements[0].startswith('SELECT DISTINCT "state" FROM (SELECT * FROM t) AS "_leads"')
        assert not any("> (" in sql and '"state" =' not in sql for sql in rail.statements[1:]), rail.statements
        assert any('"state" = $1' in sql for sql in rail.statements), rail.statements

    async def test_an_older_hub_or_postgres_keeps_the_cursor_s_form(self) -> None:
        """Flips if a hub naming no dialect (one built before it) or ``dialect:postgres`` is walked as YugabyteDB."""
        for capabilities in (frozenset(), frozenset({"dialect:postgres"})):
            rail = _Rail(capabilities, _rows())

            read = await read_keyset_pages(rail, "SELECT * FROM t", ("state", "geo"), page_size=5, lead_array="text[]")

            assert read.rows == _rows()
            assert not any(sql.startswith("SELECT DISTINCT") for sql in rail.statements), rail.statements

    async def test_a_lead_no_one_names_hashed_or_a_filter_pins_is_never_walked_nor_asked_about(self) -> None:
        """Flips if a read whose lead is not named hashed, or whose filter pins the lead, walks; if a read whose cursor
        takes no steps (a one-column key) or that never has a cursor (one page) asks the hub what it runs on; or if a
        read of a key of more than one column with a cursor asks more than once, a reader, or keeps the three forms on
        YugabyteDB (owner ruling 2026-12-20: such a read may ask once a reader, so it steps there)."""
        one_column = _Rail(frozenset({"dialect:yugabyte"}), _rows())
        await read_keyset_pages(one_column, "SELECT * FROM t", ("geo",), page_size=5, lead_array="bigint[]")
        assert one_column.asked == 0

        one_page = _Rail(frozenset({"dialect:yugabyte"}), _rows())
        await read_keyset_pages(one_page, "SELECT * FROM t", ("state", "geo"), page_size=50)
        assert one_page.asked == 0

        rail = _Rail(frozenset({"dialect:yugabyte"}), _rows())
        unnamed = await read_keyset_pages(rail, "SELECT * FROM t", ("state", "geo"), page_size=5)
        pinned = await read_keyset_pages(
            rail, "SELECT * FROM t", ("state", "geo"), where={"state": "TX"}, page_size=5, lead_array="text[]"
        )
        again = await read_keyset_pages(rail, "SELECT * FROM t", ("state", "geo"), where={"state": "TX"}, page_size=5)

        assert unnamed.rows == _rows()
        assert pinned.rows == again.rows == [row for row in _rows() if row["state"] == "TX"]
        # one ask, the reader's, for every read through it
        assert rail.asked == 1
        assert not any(sql.startswith("SELECT DISTINCT") for sql in rail.statements), rail.statements
        # stepped past the pin: an equality prefix and one range, never the three forms' leading bound
        assert not any(" >= $" in sql for sql in rail.statements), rail.statements
        assert any('"geo" > $2' in sql and "> (" not in sql for sql in rail.statements), rail.statements

    async def test_a_walk_past_a_saved_key_reads_exactly_the_rows_after_it(self) -> None:
        """Flips if a walk resumed past a key inside a lead value skips or repeats a row."""
        rows = _rows()
        rail = _Rail(frozenset({"dialect:yugabyte"}), rows)

        read = await read_keyset_pages(
            rail, "SELECT * FROM t", ("state", "geo"), page_size=5, after=("TX", 3), lead_array="text[]"
        )

        assert read.rows == rows[rows.index({"state": "TX", "geo": 3}) + 1 :]


class _Recorded:
    """an in-process DuckDB L3 keeping each statement it was sent."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self._inner = ThreadedDuckDB(conn)
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        self.statements.append((sql, params))
        return await self._inner.fetch(sql, *params)


class _RecordedOnYugabyte(_Recorded):
    """the same L3, as a hub whose broker names ``dialect:yugabyte`` (its rows still come from DuckDB)."""

    async def hub_capabilities(self) -> frozenset[str]:
        return frozenset({"dialect:yugabyte"})


@pytest.fixture
def races() -> Iterator[duckdb.DuckDBPyConnection]:
    """a table keyed (race, geo): 12 races of 7 rows each."""
    conn = duckdb.connect()
    conn.execute("CREATE TABLE t (race VARCHAR, geo BIGINT, votes BIGINT, PRIMARY KEY (race, geo))")
    conn.execute("INSERT INTO t SELECT 'r' || lpad(r::VARCHAR, 2, '0'), g, r * g FROM range(12) a(r), range(7) b(g)")
    yield conn
    conn.close()


def _pinned(conn: duckdb.DuckDBPyConnection, values: list[str]) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in conn.execute("SELECT * FROM t WHERE list_contains(?, race) ORDER BY race, geo", [values]).fetchall()
    ]


class TestALeadASetFilterPins:
    """hub #53: on YugabyteDB, ``where_any`` naming a hashed key lead walks the filter's values, never paging the whole
    set by the cursor (which re-reads and sorts every row of the set on every page). An ordered lead pages by the
    cursor: its index answers the set in key order."""

    _VALUES = ["r09", "r02", None, "r02", "r05", "r77"]

    async def test_the_rows_come_in_key_order_each_page_pinning_its_own_values(
        self, races: duckdb.DuckDBPyConnection
    ) -> None:
        """Flips if a page past a cursor reads with the whole set (``= ANY`` of every value), or the walk loses,
        repeats or reorders a row, or reads a NULL or absent value's rows."""
        l3 = _RecordedOnYugabyte(races)

        read = await read_keyset_pages(
            l3,
            "SELECT * FROM t",
            ("race", "geo"),
            where_any={"race": ("text[]", self._VALUES)},
            page_size=5,
            lead_array="text[]",
        )

        assert [tuple(row.values()) for row in read.rows] == _pinned(races, ["r09", "r02", "r05"])
        first, *pages = l3.statements
        assert "unnest($1::text[])" in first[0] and " FROM t" not in first[0], first
        assert pages, l3.statements
        whole = [str(params[0]) for _, params in pages if params and params[0] == self._VALUES]
        assert not whole, f"a page read the whole set: {whole}"
        assert all('"race" = $1' in sql or '"race" = ANY($1::text[])' in sql for sql, _ in pages), pages

    async def test_a_pinned_read_past_a_saved_key_reads_exactly_the_rows_after_it(
        self, races: duckdb.DuckDBPyConnection
    ) -> None:
        """Flips if a set-pinned read resumed past a key inside a value skips or repeats a row."""
        ordered = _pinned(races, ["r09", "r02", "r05"])

        read = await read_keyset_pages(
            _RecordedOnYugabyte(races),
            "SELECT * FROM t",
            ("race", "geo"),
            where_any={"race": ("text[]", self._VALUES)},
            page_size=5,
            after=ordered[10][:2],
            lead_array="text[]",
        )

        assert [tuple(row.values()) for row in read.rows] == ordered[11:]

    async def test_a_set_of_no_values_is_one_empty_page(self, races: duckdb.DuckDBPyConnection) -> None:
        """Flips if a filter pinning the lead to nothing reads a row, or hands over no page."""
        read = await read_keyset_pages(
            _RecordedOnYugabyte(races),
            "SELECT * FROM t",
            ("race", "geo"),
            where_any={"race": ("text[]", [])},
            page_size=5,
            lead_array="text[]",
        )

        assert read.rows == []

    @pytest.mark.parametrize(
        ("l3", "lead_array"), [(_Recorded, "text[]"), (_RecordedOnYugabyte, None)], ids=["postgres", "ordered-lead"]
    )
    async def test_an_ordered_lead_reads_a_set_that_fits_a_page_in_one_statement(
        self, races: duckdb.DuckDBPyConnection, l3: type[_Recorded], lead_array: str | None
    ) -> None:
        """Flips if a set pinning an ordered lead (Postgres, or a lead not declared hashed) is walked: its index
        answers ``lead = ANY`` in key order, and a set that fits a page is one statement (the copy follower's batched
        prefix read), never one for the values' order and more for their rows."""
        recorded = l3(races)

        read = await read_keyset_pages(
            recorded,
            "SELECT * FROM t",
            ("race", "geo"),
            where_any={"race": ("text[]", ["r05", "r02"])},
            page_size=20,
            lead_array=lead_array,
        )

        assert [tuple(row.values()) for row in read.rows] == _pinned(races, ["r02", "r05"])
        reads = [sql for sql, _ in recorded.statements if "version()" not in sql]
        assert len(reads) == 1 and "unnest" not in reads[0], recorded.statements

    @pytest.mark.parametrize(
        ("l3", "row_seek"), [(_Recorded, True), (_RecordedOnYugabyte, False)], ids=["postgres", "yugabyte-ordered-lead"]
    )
    async def test_a_set_pinned_read_on_postgres_names_its_cursor_by_the_row_comparison_alone(
        self, races: duckdb.DuckDBPyConnection, l3: type[_Recorded], row_seek: bool
    ) -> None:
        """Flips if a set-pinned read on Postgres names its cursor three ways (beside ``lead = ANY`` the leading
        bound and the expansion shrink Postgres's estimate until it bitmap-scans and sorts every row left in the
        set: 85,019 rows scanned for 30,029 on Postgres 16), or if YugabyteDB's ordered-lead read names its cursor any
        way but stepped down the key, an equality prefix and one range a statement (it seeks the three forms by their
        leading bound alone, reading the cursor's leading value again each page). Either way every row comes once, in
        key order."""
        recorded = l3(races)

        read = await read_keyset_pages(
            recorded,
            "SELECT * FROM t",
            ("race", "geo"),
            where_any={"race": ("text[]", self._VALUES)},
            page_size=5,
        )

        assert [tuple(row.values()) for row in read.rows] == _pinned(races, ["r09", "r02", "r05"])
        # the pages past the first that step past a cursor (on Postgres some windows start past the cursor's value)
        pages = [sql for sql, params in recorded.statements[1:] if " FROM t" in sql and len(params) == 3]
        assert pages, recorded.statements
        three_ways = [sql for sql in pages if '"race" >= $2' in sql or " OR (" in sql]
        if row_seek:
            assert all('("race", "geo") > ($2, $3)' in sql for sql in pages), pages
            assert not three_ways, pages
            return
        # YugabyteDB: past the cursor the deepest step (the lead equal, the rest past it), then the step below it
        assert all('"race" = $2 AND "geo" > $3' in sql and ") > (" not in sql for sql in pages), pages
        assert not three_ways, pages
        below = [sql for sql, params in recorded.statements[1:] if " FROM t" in sql and len(params) == 2]
        assert below and all('"race" > $2 ORDER BY' in sql for sql in below), recorded.statements

    async def test_a_set_pinned_read_on_postgres_pins_each_page_past_the_first_to_a_window_of_the_values(
        self, races: duckdb.DuckDBPyConnection
    ) -> None:
        """Flips if a page past the first on Postgres names the whole set, or all the values it has not passed:
        Postgres 16 then scans the whole table once it estimates a few pages left (6,001 values of two rows in a table
        of 30,000: 189,008 rows scanned for 12,012). Each later page names a window of the values, put in order by
        statements over the values alone; every row still comes once, in key order."""
        values = [f"r{n:02d}" for n in range(11, -1, -1)]
        recorded = _Recorded(races)

        read = await read_keyset_pages(
            recorded, "SELECT * FROM t", ("race", "geo"), where_any={"race": ("text[]", values)}, page_size=5
        )

        assert [tuple(row.values()) for row in read.rows] == _pinned(races, values)
        reads = [(sql, params) for sql, params in recorded.statements if "version()" not in sql]
        (first, _), (ordering, _), *rest = reads
        assert " FROM t" in first and "unnest($1::text[])" in ordering and " FROM t" not in ordering, reads
        later = [(sql, params) for sql, params in rest if " FROM t" in sql]
        assert later, reads
        named = [list(params[0]) for _, params in later]
        assert all(len(window) < len(values) and window == sorted(window) for window in named), named

    async def test_a_window_on_postgres_names_a_few_hundred_values_at_most(
        self, races: duckdb.DuckDBPyConnection
    ) -> None:
        """Flips if a page past the first names every value it has not passed, or more than a few hundred: an index
        scan of a value costs Postgres a descent, so past a few hundred it scans the whole table (60,000 rows: 300
        values read the index, 400 the table)."""
        races.execute("CREATE TABLE many (race VARCHAR, geo BIGINT, PRIMARY KEY (race, geo))")
        races.execute("INSERT INTO many SELECT 'r' || lpad(r::VARCHAR, 4, '0'), 0 FROM range(2000) a(r)")
        values = [f"r{n:04d}" for n in range(0, 2000, 2)]
        recorded = _Recorded(races)

        read = await read_keyset_pages(
            recorded, "SELECT * FROM many", ("race", "geo"), where_any={"race": ("text[]", values)}, page_size=300
        )

        assert [row["race"] for row in read.rows] == values
        _, *later = [params for sql, params in recorded.statements if " FROM many" in sql]
        assert later, recorded.statements
        assert max(len(params[0]) for params in later) <= 200, [len(params[0]) for params in later]

    @pytest.mark.parametrize("l3", [_Recorded, _RecordedOnYugabyte], ids=["postgres", "yugabyte"])
    async def test_the_set_s_values_are_put_in_order_a_page_of_them_a_statement(
        self, races: duckdb.DuckDBPyConnection, l3: type[_Recorded]
    ) -> None:
        """Flips if one statement orders every value of the set (Postgres sorted 5,502 values in one): each statement
        over the values asks for at most a page of them, past the last taken, and every row still comes once."""
        races.execute("CREATE TABLE many (race VARCHAR, geo BIGINT, PRIMARY KEY (race, geo))")
        races.execute("INSERT INTO many SELECT 'r' || lpad(r::VARCHAR, 4, '0'), 0 FROM range(2000) a(r)")
        values = [f"r{n:04d}" for n in range(1998, -1, -2)]
        recorded = l3(races)

        read = await read_keyset_pages(
            recorded,
            "SELECT * FROM many",
            ("race", "geo"),
            where_any={"race": ("text[]", values)},
            page_size=300,
            lead_array="text[]",
        )

        assert [row["race"] for row in read.rows] == sorted(values)
        ordering = [sql for sql, _ in recorded.statements if "unnest(" in sql]
        assert len(ordering) > 1, recorded.statements
        assert all(sql.endswith("LIMIT 300") for sql in ordering), ordering


class _CappedOnYugabyte(_RecordedOnYugabyte):
    """the same L3 behind a broker that answers pages and announces a reply cap: ``row_bytes`` a row against ``cap``
    bytes, never cutting (each page fits)."""

    def __init__(self, conn: duckdb.DuckDBPyConnection, *, cap: int, row_bytes: int) -> None:
        super().__init__(conn)
        self._cap = cap
        self._row_bytes = row_bytes

    async def fetch_page(self, sql: str, *params: Any) -> L3Page:
        rows = await self.fetch(sql, *params)
        return L3Page(rows=rows, truncated=False, reply_bytes=len(rows) * self._row_bytes, reply_cap=self._cap)


class TestAWalkCarriesItsPageSize:
    """hub #61: a lead walk on a byte-capped rail sized every lead's first page at ``page_size`` again, so each race
    took two statements (1,000 rows, then the rest) where the cap held it in one; and it grouped small leads by
    ``page_size``, not by the rows the cap holds."""

    async def test_leads_after_the_first_are_read_one_statement_each_or_grouped(
        self, races: duckdb.DuckDBPyConnection
    ) -> None:
        """Flips if a lead after the first starts again at page_size (two statements a race: 24 for 12 races of 7
        rows at page_size 5), or the rows differ from the races' in key order."""
        values = sorted({row[0] for row in races.execute("SELECT race FROM t").fetchall()})
        # 10 bytes a row under a 1,000-byte cap: 80 rows a page once the first page says how wide a row is
        l3 = _CappedOnYugabyte(races, cap=1_000, row_bytes=10)

        read = await read_keyset_pages(
            l3,
            "SELECT * FROM t",
            ("race", "geo"),
            where_any={"race": ("text[]", values)},
            page_size=5,
            lead_array="text[]",
        )

        assert [tuple(row.values()) for row in read.rows] == _pinned(races, values)
        reads = [sql for sql, _ in l3.statements if " FROM t" in sql]
        # the first race in two pages (5 rows, then the rest at the cap's size); then the races grouped by the rows
        # the cap holds: one statement each group, never a second page
        assert len(reads) <= 5, reads
        assert all(sql.endswith("LIMIT 6") is (index == 0) for index, sql in enumerate(reads)), reads


class TestAReaderMayEmptyEachPage:
    """a page handed over is the reader's own: the pager reads nothing of it again, so a reader may empty it where its
    rows free best (an L2 refill empties its pages on a worker thread, ``SchemaBackedCollection``'s pages)."""

    @pytest.mark.parametrize(
        ("form", "values"),
        [
            ("cursor", None),
            ("set pinned, Postgres", ["r11", "r03", "r07", "r02", "r09"]),
            ("set walked, YugabyteDB", ["r11", "r03", "r07", "r02", "r09"]),
            ("lead walked, YugabyteDB", None),
        ],
    )
    async def test_every_row_comes_once_in_key_order(
        self, races: duckdb.DuckDBPyConnection, form: str, values: list[str] | None
    ) -> None:
        """Flips if the pager reads a page after handing it over (the set-pinned read took its cursor off its first
        page once the reader had it), so a reader that empties each page loses, repeats or fails on a row."""
        on_yugabyte = form.endswith("YugabyteDB")
        l3 = _RecordedOnYugabyte(races) if on_yugabyte else _Recorded(races)
        rows: list[tuple[Any, ...]] = []
        async for page in keyset_pages(
            l3,
            "SELECT * FROM t",
            ("race", "geo"),
            where_any=None if values is None else {"race": ("text[]", values)},
            page_size=5,
            lead_array="text[]" if on_yugabyte else None,
        ):
            rows += [tuple(row.values()) for row in page]
            page.clear()

        expected = sorted(tuple(row) for row in races.execute("SELECT * FROM t").fetchall())
        assert rows == (expected if values is None else _pinned(races, values)), form
        assert len(l3.statements) > 2, "the read was not paged"


class TestWhichDatabaseAnL3Is:
    async def test_the_rail_is_asked_its_broker_s_dialect_and_a_pool_its_version(self) -> None:
        """Flips if the rail's proxy is not asked its broker's capabilities, or a pool's ``version()`` is misread."""
        rail = _Rail(frozenset({"dialect:yugabyte"}), [])
        assert await known_on_yugabyte(rail)
        assert rail.asked == 1
        assert not rail.statements

        class _Pool:
            def __init__(self, version: str) -> None:
                self.version = version

            async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
                assert sql == "SELECT version() AS v"
                return [{"v": self.version}]

        assert await known_on_yugabyte(_Pool("PostgreSQL 15.12-YB-2026.1.0.0-b0 on aarch64"))
        assert not await known_on_yugabyte(_Pool("PostgreSQL 16.4 on aarch64-unknown-linux-gnu"))
