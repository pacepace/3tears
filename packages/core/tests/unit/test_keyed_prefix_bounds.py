"""the prefix-bounded reads (:mod:`threetears.core.keyed.prefix_bounds`) answer each prefix's head, or each prefix's
rows inside its own range, of a versioned L3 table: each key's newest live version, never an older one, never a key
whose newest version is a gone marker or under a newer run marker, never a row of another prefix or past a range.

Correctness runs on an in-process DuckDB behind a reader that names no dialect, so the helpers take it for L3 (as
``test_keyed_newest_versions`` does). The seeded table, key ``(state, grp, instant, run_id)``:

- ``(CA, g1)``: ``(10, 1)`` at epoch 10 (v 1); ``(20, 2)`` at 10 (v 2) and 30 (v 3): its head is ``(20, 2)``, v 3;
- ``(CA, g2)``: ``(10, 1)`` (v 5); ``(30, 3)`` (v 6), then a gone marker: its last key is gone, so no head;
- ``(NV, g1)``: ``(5, 1)`` (v 7): its head;
- ``(OR, g1)``: ``(40, 4)`` at 5 under the run marker ``OR`` at 12: no row;
- ``(TX, g1)``: no rows at all.

The statements' plans on PostgreSQL and YugabyteDB are ``integration/test_keyed_prefix_bounds_live``'s.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import duckdb
import pyarrow as pa
import pytest

from threetears.core.collections.schema_backed import BIGINT_TYPE, INT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.ddl.row_epoch import row_versions
from threetears.core.ddl.run_markers import run_marker_insert_sql
from threetears.core.keyed import KeyBatch, KeyTooWide, ThreadedDuckDB
from threetears.core.keyed.prefix_bounds import read_prefix_heads_arrow, read_prefix_ranges_arrow
from threetears.core.testing.l1_tables import TEST_L1_TABLE

_TABLE = "pb_runs"

_SCHEMA = TableSchema(
    name=_TABLE,
    primary_key=("state", "grp", "instant", "run_id"),
    columns=[
        Column("state", STRING_TYPE),
        Column("grp", STRING_TYPE),
        Column("instant", BIGINT_TYPE),
        Column("run_id", BIGINT_TYPE),
        Column("v", INT_TYPE),
    ],
    row_epoch=row_versions("state"),
    l1_eviction=TEST_L1_TABLE,
)

_TYPES = {"state": pa.string(), "grp": pa.string(), "instant": pa.int64(), "run_id": pa.int64(), "v": pa.int32()}


@pytest.fixture
def db() -> Iterator[duckdb.DuckDBPyConnection]:
    """the versioned table as the module's docstring seeds it, its run marker written by the writer's statement."""
    conn = duckdb.connect()
    conn.execute(
        f"CREATE TABLE {_TABLE} (state VARCHAR, grp VARCHAR, instant BIGINT, run_id BIGINT, v INTEGER, epoch BIGINT, "
        "gone BOOLEAN NOT NULL DEFAULT false, PRIMARY KEY (state, grp, instant, run_id, epoch))"
    )
    conn.execute(
        "CREATE TABLE threetears_run_markers (table_name VARCHAR, scope VARCHAR, prefix VARCHAR, epoch BIGINT)"
    )
    conn.execute(
        f"INSERT INTO {_TABLE} (state, grp, instant, run_id, v, epoch, gone) VALUES "
        "('CA', 'g1', 10, 1, 1, 10, false), ('CA', 'g1', 20, 2, 2, 10, false), ('CA', 'g1', 20, 2, 3, 30, false), "
        "('CA', 'g2', 10, 1, 5, 10, false), ('CA', 'g2', 30, 3, 6, 10, false), ('CA', 'g2', 30, 3, NULL, 20, true), "
        "('NV', 'g1', 5, 1, 7, 10, false), "
        "('OR', 'g1', 40, 4, 8, 5, false)"
    )
    conn.execute(run_marker_insert_sql(["text"], 0), [_TABLE, 12, "OR"])
    yield conn
    conn.close()


class _L3:
    """an L3 reader answering from DuckDB: it names no dialect, so every helper takes it for L3; it keeps every
    statement it was sent, and states the rows its transport answers a statement when given a cap."""

    def __init__(self, conn: duckdb.DuckDBPyConnection, rows_per_statement: int | None = None) -> None:
        self._inner = ThreadedDuckDB(conn)
        self.rows_per_statement = rows_per_statement
        self.statements: list[str] = []
        self.params: list[tuple[Any, ...]] = []

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        self.statements.append(query)
        self.params.append(params)
        return await self._inner.fetch(query, *params)

    async def execute(self, query: str, *params: Any) -> str:
        return await self._inner.execute(query, *params)


def _prefixes(*keys: tuple[str, str]) -> KeyBatch:
    return KeyBatch(("state", "grp"), [[key[0] for key in keys], [key[1] for key in keys]], ("text", "text"))


def _rows(table: pa.Table) -> list[tuple[str, str, int, int, int]]:
    return sorted(
        zip(*(table.column(name).to_pylist() for name in ("state", "grp", "instant", "run_id", "v")), strict=True)
    )


def _sent(reader: _L3) -> list[str]:
    """the reads' own statements (a newest read's bounds are no statement of the read)."""
    return [sql for sql in reader.statements if "LATERAL" in sql]


class TestHeads:
    async def test_one_prefix_answers_its_last_key_s_newest_version(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a head is not the prefix's last key, or is an older version of it."""
        reader = _L3(db)
        heads = await read_prefix_heads_arrow(
            reader, _TABLE, prefixes=_prefixes(("CA", "g1")), order_by=("instant", "run_id"), types=_TYPES
        )
        assert _rows(heads) == [("CA", "g1", 20, 2, 3)]
        assert heads.schema == pa.schema(list(_TYPES.items()))
        assert len(_sent(reader)) == 1

    async def test_many_prefixes_are_one_statement_one_row_a_live_head(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a batch of prefixes is more than one statement, or answers a gone last key, a key under a newer
        run marker, a row for a prefix with none, or more than one row a prefix."""
        reader = _L3(db)
        heads = await read_prefix_heads_arrow(
            reader,
            _TABLE,
            prefixes=_prefixes(("CA", "g1"), ("CA", "g2"), ("NV", "g1"), ("OR", "g1"), ("TX", "g1")),
            order_by=("instant", "run_id"),
            types=_TYPES,
        )
        assert _rows(heads) == [("CA", "g1", 20, 2, 3), ("NV", "g1", 5, 1, 7)]
        assert len(_sent(reader)) == 1

    async def test_arrow_prefixes_answer_the_same(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if prefixes that arrive as Arrow (bound in Arrow, one text a column) answer otherwise."""
        prefixes = KeyBatch(
            ("state", "grp"), [pa.array(["CA", "NV", "TX"]), pa.array(["g1", "g1", "g1"])], ("text", "text")
        )
        heads = await read_prefix_heads_arrow(
            _L3(db), _TABLE, prefixes=prefixes, order_by=("instant", "run_id"), types=_TYPES
        )
        assert _rows(heads) == [("CA", "g1", 20, 2, 3), ("NV", "g1", 5, 1, 7)]

    async def test_no_prefixes_send_no_statement(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if an empty batch sends a statement or answers anything but an empty table of the asked schema."""
        reader = _L3(db)
        heads = await read_prefix_heads_arrow(
            reader, _TABLE, prefixes=_prefixes(), order_by=("instant", "run_id"), types=_TYPES
        )
        assert heads.num_rows == 0 and heads.schema == pa.schema(list(_TYPES.items()))
        assert _sent(reader) == []

    @pytest.mark.parametrize(("cap", "statements"), [(None, 3), (1_000, 3), (100_000, 3)])
    async def test_more_prefixes_than_the_cap_are_chunked(
        self, db: duckdb.DuckDBPyConnection, cap: int | None, statements: int
    ) -> None:
        """Flips if a batch is not at most the rail's 1,000 prefixes a statement (one fewer on a transport cutting
        at 1,000, so a chunk's answer never reaches it), or a chunk loses a head."""
        many = [("CA", f"x{place}") for place in range(2_500)]
        reader = _L3(db, cap)
        heads = await read_prefix_heads_arrow(
            reader, _TABLE, prefixes=_prefixes(("CA", "g1"), *many), order_by=("instant", "run_id"), types=_TYPES
        )
        assert _rows(heads) == [("CA", "g1", 20, 2, 3)]
        sent = _sent(reader)
        assert len(sent) == statements
        sizes = [
            len(params[0]) for params, sql in zip(reader.params, reader.statements, strict=True) if "LATERAL" in sql
        ]
        assert max(sizes) == (999 if cap == 1_000 else 1_000)

    async def test_exactly_the_cap_on_the_rail_is_two_statements(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if 1,000 prefixes on a transport cutting at 1,000 are sent as one statement whose answer could reach
        the cap (and be split after it was read), rather than chunked under it up front."""
        reader = _L3(db, 1_000)
        many = [("CA", f"x{place}") for place in range(1_000)]
        await read_prefix_heads_arrow(
            reader, _TABLE, prefixes=_prefixes(*many), order_by=("instant", "run_id"), types=_TYPES
        )
        assert len(_sent(reader)) == 2

    async def test_an_unversioned_or_local_table_is_refused(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a table no versioned declaration names (or a local copy) is read as if it were one."""
        with pytest.raises(ValueError, match="versioned L3 table"):
            await read_prefix_heads_arrow(
                _L3(db), "pb_unknown", prefixes=_prefixes(("CA", "g1")), order_by=("instant", "run_id"), types=_TYPES
            )
        with pytest.raises(ValueError, match="versioned L3 table"):
            await read_prefix_heads_arrow(
                ThreadedDuckDB(db),
                _TABLE,
                prefixes=_prefixes(("CA", "g1")),
                order_by=("instant", "run_id"),
                types=_TYPES,
            )


class TestRanges:
    async def test_one_prefix_answers_its_range_alone(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a range answers a row outside it, an older version, or a row of another prefix."""
        reader = _L3(db)
        rows = await read_prefix_ranges_arrow(
            reader, _TABLE, prefixes=_prefixes(("CA", "g1")), column="instant", lo=[0], hi=[15], types=_TYPES
        )
        assert _rows(rows) == [("CA", "g1", 10, 1, 1)]
        assert len(_sent(reader)) == 1

    async def test_each_prefix_reads_its_own_range(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a prefix is read by another's bounds, a gone newest version or a key under a newer run marker is
        answered, an older version is answered, or a batch is more than one statement."""
        reader = _L3(db)
        rows = await read_prefix_ranges_arrow(
            reader,
            _TABLE,
            prefixes=_prefixes(("CA", "g1"), ("CA", "g2"), ("NV", "g1"), ("OR", "g1"), ("TX", "g1")),
            column="instant",
            lo=pa.array([15, 0, 6, 0, 0], pa.int64()),
            hi=pa.array([25, 100, 9, 100, 100], pa.int64()),
            types=_TYPES,
        )
        assert _rows(rows) == [("CA", "g1", 20, 2, 3), ("CA", "g2", 10, 1, 5)]
        assert len(_sent(reader)) == 1

    async def test_arrow_prefixes_and_bounds_stay_aligned(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if prefixes and bounds that arrive as Arrow are bound out of step (a prefix read by another's
        range)."""
        prefixes = KeyBatch(("state", "grp"), [pa.array(["NV", "CA"]), pa.array(["g1", "g1"])], ("text", "text"))
        rows = await read_prefix_ranges_arrow(
            _L3(db),
            _TABLE,
            prefixes=prefixes,
            column="instant",
            lo=pa.array([0, 11], pa.int64()),
            hi=pa.array([10, 30], pa.int64()),
            types=_TYPES,
        )
        assert _rows(rows) == [("CA", "g1", 20, 2, 3), ("NV", "g1", 5, 1, 7)]

    async def test_more_prefixes_than_the_cap_are_chunked(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a batch is more than 1,000 prefixes a statement, or a chunk loses a row."""
        many = [("CA", f"x{place}") for place in range(2_500)]
        reader = _L3(db)
        rows = await read_prefix_ranges_arrow(
            reader,
            _TABLE,
            prefixes=_prefixes(("CA", "g1"), *many),
            column="instant",
            lo=[0] * 2_501,
            hi=[100] * 2_501,
            types=_TYPES,
        )
        assert _rows(rows) == [("CA", "g1", 10, 1, 1), ("CA", "g1", 20, 2, 3)]
        assert len(_sent(reader)) == 3

    async def test_an_answer_at_the_cap_is_read_again_in_halves(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if an answer reaching the transport's cap is taken as every row, or a prefix whose range alone
        reaches it is not refused."""
        reader = _L3(db, 3)
        rows = await read_prefix_ranges_arrow(
            reader,
            _TABLE,
            prefixes=_prefixes(("CA", "g1"), ("CA", "g2")),
            column="instant",
            lo=[0, 0],
            hi=[100, 100],
            types=_TYPES,
        )
        assert _rows(rows) == [("CA", "g1", 10, 1, 1), ("CA", "g1", 20, 2, 3), ("CA", "g2", 10, 1, 5)]
        assert len(_sent(reader)) == 3
        with pytest.raises(KeyTooWide):
            await read_prefix_ranges_arrow(
                _L3(db, 2), _TABLE, prefixes=_prefixes(("CA", "g1")), column="instant", lo=[0], hi=[100], types=_TYPES
            )

    async def test_unaligned_bounds_are_refused(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if bounds that do not name one range a prefix are read."""
        with pytest.raises(ValueError, match="bounds each"):
            await read_prefix_ranges_arrow(
                _L3(db), _TABLE, prefixes=_prefixes(("CA", "g1")), column="instant", lo=[0, 1], hi=[5], types=_TYPES
            )
