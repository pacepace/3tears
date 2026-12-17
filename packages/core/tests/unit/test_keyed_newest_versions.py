"""every shared read of a versioned L3 table sees only each key's newest live version (append-only L3, chunk 3).

A versioned table (``TableSchema(row_epoch=row_versions(...))``) keeps a version of a key a write; a delete appends a
"gone" marker; a whole run deleted is one row of ``threetears_run_markers``. Each read here must answer only each key's
newest version, never an older one, never a key whose newest version is a marker, never a key under a newer run
marker. The seeded table:

- ``("CA", 1)``: three versions (epochs 10, 20, 30; ``v`` 1, 2, 3): only ``v = 3`` is read;
- ``("CA", 2)``: a version at 10, then a "gone" marker at 20: never read;
- ``("CA", 3)``: one version: read;
- ``("NV", 1)``: a version at 5 under the run marker ``NV`` at 15: never read;
- ``("NV", 2)``: a version at 25, newer than the marker: read;
- ``("TX", 1)``: a version, then a marker: the state holds no row a read sees;
- ``("OR", 1)``: a version at 10 under the two-column run marker ``(OR, 1)`` at 12: never read.

Correctness runs on an in-process DuckDB behind a reader that names no dialect, so the helpers take it for L3 (the
guard is L3's alone: a local copy keeps one row a key). The markers are written by the writer's own statement
(:func:`~threetears.core.ddl.run_markers.run_marker_insert_sql`), so the read's text of a prefix is proved to be the
write's. The plans on PostgreSQL and YugabyteDB (the probe a seek of ``(key..., epoch DESC)``) are the integration
pass's.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import duckdb
import pyarrow as pa
import pytest

from threetears.core.backends import schema_sql
from threetears.core.backends.protocol import L3_RAIL_ROW_CAP, L3AnswerCutError
from threetears.core.collections.schema_backed import INT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.ddl.row_epoch import AppendOnlyWriteError, row_versions
from threetears.core.ddl.run_markers import run_marker_insert_sql
from threetears.core.keyed import (
    AnyOf,
    Count,
    KeyBatch,
    Lock,
    Sort,
    Sum,
    ThreadedDuckDB,
    aggregate_keyed,
    count_at_most,
    counts_by,
    delete_keyed,
    delete_matching,
    empty_tables,
    holds_any,
    keyset_page,
    keyset_rows,
    Match,
    latest_per_key,
    newest_read,
    read_after,
    read_by,
    read_keyed,
    read_keyed_arrow,
    read_link_chain,
    read_past_marks,
    read_reached,
    read_row,
    read_step,
    read_value,
    scan,
    semi,
    update_keyed,
)
from threetears.core.keyed import rows as keyed_rows
from threetears.core.keyset import keyset_arrow_pages, keyset_scope_pages, keyset_scope_values, read_keyset_pages
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.interfaces.keyed.keys import (
    NEWEST_KEPT,
    NEWEST_VERSIONS,
    newest_page_statement,
    next_newest_keys,
    versioned_table,
)

_TABLE = "nv_results"
_GONE_ONLY = "nv_gone_only"

_RESULTS = TableSchema(
    name=_TABLE,
    primary_key=("state", "id"),
    columns=[Column("state", STRING_TYPE), Column("id", INT_TYPE), Column("v", INT_TYPE)],
    row_epoch=row_versions("state"),
    l1_eviction=TEST_L1_TABLE,
)

_GONE_ONLY_SCHEMA = TableSchema(
    name=_GONE_ONLY,
    primary_key=("state", "id"),
    columns=[Column("state", STRING_TYPE), Column("id", INT_TYPE), Column("v", INT_TYPE)],
    row_epoch=row_versions("state"),
    l1_eviction=TEST_L1_TABLE,
)

#: a race-keyed versioned table, its state outside the key and so declared fixed (the shape of reports'
#: latest_results_geos): no run marker names it
_RACE_KEYED = "nv_race_geos"

_RACE_KEYED_SCHEMA = TableSchema(
    name=_RACE_KEYED,
    primary_key=("office_key", "geo_id"),
    columns=[
        Column("office_key", STRING_TYPE),
        Column("geo_id", INT_TYPE),
        Column("state", STRING_TYPE),
        Column("v", INT_TYPE),
    ],
    row_epoch=row_versions("state"),
    l1_eviction=TEST_L1_TABLE,
)

#: each key's newest live version, (state, id) -> v
_NEWEST = {("CA", 1): 3, ("CA", 3): 30, ("NV", 2): 60}

#: every key the table holds a version of
_EVERY_KEY = [("CA", 1), ("CA", 2), ("CA", 3), ("NV", 1), ("NV", 2), ("TX", 1), ("OR", 1)]

_DDL = "(state VARCHAR, id INTEGER, v INTEGER, epoch BIGINT, gone BOOLEAN NOT NULL DEFAULT false, PRIMARY KEY (state, id, epoch))"

#: the most versions one newest read's statement reads (``keys``' bound a statement's keys are sized by)
_NEWEST_ROWS_A_READ = 100_000


@pytest.fixture
def db() -> Iterator[duckdb.DuckDBPyConnection]:
    """the versioned table as the module's docstring seeds it, its run markers written by the writer's statement."""
    conn = duckdb.connect()
    conn.execute(f"CREATE TABLE {_TABLE} {_DDL}")
    conn.execute(f"CREATE TABLE {_GONE_ONLY} {_DDL}")
    conn.execute(
        "CREATE TABLE threetears_run_markers (table_name VARCHAR, scope VARCHAR, prefix VARCHAR, epoch BIGINT)"
    )
    conn.execute(
        f"INSERT INTO {_TABLE} (state, id, v, epoch, gone) VALUES "
        "('CA', 1, 1, 10, false), ('CA', 1, 2, 20, false), ('CA', 1, 3, 30, false), "
        "('CA', 2, 10, 10, false), ('CA', 2, NULL, 20, true), "
        "('CA', 3, 30, 10, false), "
        "('NV', 1, 50, 5, false), ('NV', 2, 60, 25, false), "
        "('TX', 1, 70, 10, false), ('TX', 1, NULL, 20, true), "
        "('OR', 1, 80, 10, false)"
    )
    conn.execute(f"INSERT INTO {_GONE_ONLY} (state, id, v, epoch, gone) VALUES ('CA', 1, NULL, 10, true)")
    conn.execute(run_marker_insert_sql(["text"], 0), [_TABLE, 15, "NV"])
    conn.execute(run_marker_insert_sql(["text", "integer"], 0), [_TABLE, 12, "OR", 1])
    yield conn
    conn.close()


class _L3:
    """an L3 reader answering from DuckDB: it names no dialect, so every helper takes it for L3, as the rail's proxy
    or an asyncpg pool; it keeps every statement it was sent."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self._inner = ThreadedDuckDB(conn)
        self.statements: list[str] = []
        self.params: list[tuple[Any, ...]] = []

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        self.statements.append(query)
        self.params.append(params)
        return await self._inner.fetch(query, *params)

    async def execute(self, query: str, *params: Any) -> str:
        self.statements.append(query)
        return await self._inner.execute(query, *params)


def _read(rows: Any) -> dict[tuple[str, int], int]:
    """the rows read, (state, id) -> v, each key once."""
    answered: dict[tuple[str, int], int] = {}
    for row in rows:
        key = (row["state"], int(row["id"]))
        assert key not in answered, f"{key} read twice: a read answered more than its newest version"
        answered[key] = int(row["v"])
    return answered


def _every_key() -> KeyBatch:
    return KeyBatch(("state", "id"), [[k[0] for k in _EVERY_KEY], [k[1] for k in _EVERY_KEY]], ("text", "integer"))


class TestTheDeclaration:
    def test_a_versioned_schema_registers_its_key_and_run_markers(self) -> None:
        """Flips if a versioned TableSchema registers no newest read, or one whose markers cannot be found."""
        declared = versioned_table(_TABLE, l3=True)
        assert declared is not None
        assert declared.key == ("state", "id")
        assert declared.markers == "threetears_run_markers"
        assert declared.texts == ("text", "integer")
        assert versioned_table(_TABLE, l3=False) is None


class TestKeyedReads:
    async def test_read_keyed_answers_each_key_s_newest_live_version(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if an older version, a gone key or a key under a newer run marker is read."""
        rows = await read_keyed(_L3(db), _TABLE, keys=_every_key(), columns=["state", "id", "v"])
        assert _read(rows) == _NEWEST

    async def test_read_keyed_arrow_answers_each_key_s_newest_live_version(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips as read_keyed's does, for the Arrow read."""
        types = {"state": pa.string(), "id": pa.int32(), "v": pa.int32()}
        tables = await read_keyed_arrow(_L3(db), _TABLE, keys=_every_key(), types=types)
        assert _read(pa.concat_tables(tables).to_pylist()) == _NEWEST

    async def test_read_keyed_arrow_with_gone_reads_every_stored_version(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if the as-stored keyed read quiet-time cleanup makes (it reads the versions it removes) answers each
        key's newest live version alone, or anything but every version and gone marker as stored."""
        types = {"state": pa.string(), "id": pa.int32(), "epoch": pa.int64()}
        keys = KeyBatch(("state", "id"), [["CA", "CA"], [1, 2]], ("text", "integer"))
        tables = await read_keyed_arrow(_L3(db), _TABLE, keys=keys, types=types, with_gone=True)
        held = sorted((row["state"], row["id"], row["epoch"]) for row in pa.concat_tables(tables).to_pylist())
        assert held == [("CA", 1, 10), ("CA", 1, 20), ("CA", 1, 30), ("CA", 2, 10), ("CA", 2, 20)]

    async def test_a_local_copy_is_read_as_it_holds(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a read that does not go to L3 (a local copy, one row a key) is sent the newest guard."""
        rows = await read_by(ThreadedDuckDB(db), _TABLE, by={"state": "CA", "id": 1}, columns=["v"])
        assert sorted(int(row["v"]) for row in rows) == [1, 2, 3]


class TestPointReads:
    async def test_read_by_answers_a_state_s_newest_live_versions(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a state's read answers an older version or a gone key."""
        rows = await read_by(_L3(db), _TABLE, by={"state": "CA"}, columns=["state", "id", "v"])
        assert _read(rows) == {("CA", 1): 3, ("CA", 3): 30}

    async def test_read_by_skips_a_key_under_a_newer_run_marker(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a run marked gone after a key's version leaves the key readable, or hides a newer version."""
        assert _read(await read_by(_L3(db), _TABLE, by={"state": "NV"}, columns=["state", "id", "v"])) == {
            ("NV", 2): 60
        }
        assert await read_by(_L3(db), _TABLE, by={"state": "OR"}, columns=["v"]) == []

    async def test_read_row_and_read_value_answer_the_newest_or_nothing(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a point read answers an older version, or a key whose newest version is a marker."""
        reader = _L3(db)
        assert await read_value(reader, _TABLE, by={"state": "CA", "id": 1}, column="v") == 3
        assert await read_row(reader, _TABLE, by={"state": "CA", "id": 2}, columns=["v"]) is None
        assert await read_row(reader, _TABLE, by={"state": "OR", "id": 1}, columns=["v"]) is None


class TestPages:
    async def test_keyset_page_steps_past_a_cursor_by_the_key_alone(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a page answers an older version, or the cursor's key is refused as not unique (a versioned
        table's key is unique among the newest versions a read sees)."""
        reader = _L3(db)
        order = [Sort("state"), Sort("id", cast="integer")]
        read: list[dict[str, Any]] = []
        cursor = None
        while True:
            page = await keyset_page(
                reader, _TABLE, columns=["state", "id", "v"], by={}, order=order, limit=1, cursor=cursor
            )
            read += page.rows
            if page.next_cursor is None:
                break
            cursor = page.next_cursor
        assert _read(read) == _NEWEST

    async def test_keyset_rows_reads_every_newest_version(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a drain of a state answers an older version or a gone key."""
        rows = await keyset_rows(
            _L3(db),
            _TABLE,
            columns=["state", "id", "v"],
            by={"state": "CA"},
            order=[Sort("id", cast="integer")],
            page=1,
        )
        assert _read(rows) == {("CA", 1): 3, ("CA", 3): 30}

    async def test_read_keyset_pages_of_a_named_table_reads_its_newest_versions(
        self, db: duckdb.DuckDBPyConnection
    ) -> None:
        """Flips if the keyset pager of a whole read (cold start, refill) answers older versions or gone keys."""
        read = await read_keyset_pages(
            _L3(db), f"SELECT state, id, v FROM {_TABLE}", ["state", "id"], page_size=1, table=_TABLE
        )
        assert _read(read.rows) == _NEWEST

    async def test_keyset_scope_values_skips_a_state_with_no_live_row(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a state holding only markers (TX) or rows under a newer run marker (OR) reads as a state."""
        states = await keyset_scope_values(_L3(db), _TABLE, scope_column="state", scope_type=pa.string(), page_size=2)
        assert sorted(states) == ["CA", "NV"]

    async def test_keyset_scope_values_of_a_table_whose_state_is_outside_its_key(
        self, db: duckdb.DuckDBPyConnection
    ) -> None:
        """Flips if a race-keyed table (its state declared fixed, outside the key, no run markers) answers a state
        whose every key's newest version is gone, or leaves out a state with a live key: the state pinned inside the
        DISTINCT ON is exact because every version of a key holds the key's state (decision 27)."""
        declared = versioned_table(_RACE_KEYED, l3=True)
        assert declared is not None and declared.fixed == ("state",) and declared.markers is None
        db.execute(
            f"CREATE TABLE {_RACE_KEYED} (office_key VARCHAR, geo_id INTEGER, state VARCHAR, v INTEGER, epoch BIGINT, "
            "gone BOOLEAN NOT NULL DEFAULT false, PRIMARY KEY (office_key, geo_id, epoch))"
        )
        db.execute(
            f"INSERT INTO {_RACE_KEYED} (office_key, geo_id, state, v, epoch, gone) VALUES "
            "('r1', 1, 'CA', 1, 10, false), ('r1', 1, 'CA', 2, 20, false), "
            "('r1', 2, 'CA', 3, 10, false), ('r1', 2, 'CA', NULL, 20, true), "
            "('r2', 1, 'NV', 4, 10, false), "
            "('r3', 1, 'TX', 5, 10, false), ('r3', 1, 'TX', NULL, 20, true), "
            "('r3', 2, 'TX', NULL, 15, true)"
        )
        states = await keyset_scope_values(
            _L3(db), _RACE_KEYED, scope_column="state", scope_type=pa.string(), page_size=2
        )
        assert sorted(states) == ["CA", "NV"]

    @pytest.mark.parametrize(("after", "expected"), [("NV", ["NV"]), (None, ["CA", "NV"])])
    async def test_keyset_scope_values_sends_every_probe_as_one_select(
        self, db: duckdb.DuckDBPyConnection, after: str | None, expected: list[str]
    ) -> None:
        """Flips if a page of states' live probe is sent as anything but one SELECT: a page of one state was a bare
        parenthesised SELECT, a Subquery root the hub's broker admits no statement as, and every rebuild of a full
        split by states failed (replay of 2026-11-03, run 2026-11-27)."""
        reader = _L3(db)
        states = await keyset_scope_values(
            reader, _TABLE, scope_column="state", scope_type=pa.string(), page_size=2, after=after
        )
        assert sorted(states) == expected
        probes = [sql for sql in reader.statements if "UNION ALL" in sql or " LIMIT 1)" in sql]
        assert probes, reader.statements
        assert all(sql.lstrip().upper().startswith("SELECT ") for sql in probes), probes

    async def test_keyset_scope_values_probes_seek_the_run_markers_one_bound_state_a_probe(
        self, db: duckdb.DuckDBPyConnection
    ) -> None:
        """Flips if a state's live probe judges the run markers by the join (``gone_run.table_name IS NULL``) in place
        of one seek of their key a kept row (``LEFT JOIN LATERAL ... LIMIT 1``, ``gone_hit.hit IS NULL``), or the page
        of probes is not one SELECT binding one parameter a state, each pinned inside its ``DISTINCT ON`` (where the
        no-whole-reads rule sees the key and the planner seeks the state). WHY: on YugabyteDB, with bound parameters, the join
        planned as a batched nested loop anti join filtering 1,024 keys against every marker of the state before it
        answered one; the 50-state statement took 6.5-9.3 s against the hub's 5,000 ms limit (real-size local L3,
        2026-12-05), so a writer starting on a full L3 never rebuilt its fulls."""
        reader = _L3(db)
        states = await keyset_scope_values(reader, _TABLE, scope_column="state", scope_type=pa.string(), page_size=10)
        assert sorted(states) == ["CA", "NV"]
        probes = [
            (sql, params) for sql, params in zip(reader.statements, reader.params, strict=True) if "UNION ALL" in sql
        ]
        assert len(probes) == 1, reader.statements
        ((sql, params),) = probes
        walked = ["CA", "NV", "OR", "TX"]
        assert sorted(params) == walked, params
        assert sql.lstrip().startswith('SELECT u."state" FROM ('), sql
        assert sql.count('(SELECT n."state" FROM (SELECT DISTINCT ON (t."state", t."id") t.* FROM') == len(walked), sql
        for index in range(1, len(walked) + 1):
            assert sql.count(f't."state" = ${index} AND (') == 1, sql
        assert f"${len(walked) + 1}" not in sql, sql
        assert sql.count("LEFT JOIN LATERAL (SELECT 1 AS hit FROM") == len(walked), sql
        assert sql.count("gone_hit.hit IS NULL") == len(walked), sql
        assert "gone_run.table_name IS NULL" not in sql, sql

    async def test_keyset_scope_pages_reads_the_states_newest_versions(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a state's pages answer an older version, a gone key or a key under a newer run marker."""
        types = {"state": pa.string(), "id": pa.int32(), "v": pa.int32()}
        pages = [
            page
            async for page in keyset_scope_pages(
                _L3(db),
                _TABLE,
                ["state", "id"],
                types=types,
                scope_column="state",
                scope_values=["CA", "NV", "OR", "TX"],
                scope_array="text[]",
                page_size=1,
            )
        ]
        assert _read(pa.concat_tables(pages).to_pylist()) == _NEWEST


class TestCounts:
    async def test_counts_count_newest_live_versions_alone(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a count counts an older version, a marker, or a row under a newer run marker."""
        reader = _L3(db)
        assert await counts_by(reader, _TABLE, column="id", by={"state": "CA"}, cast="integer") == {1: 1, 3: 1}
        assert await counts_by(reader, _TABLE, column="state", values=AnyOf(["CA", "NV", "OR", "TX"], "text")) == {
            "CA": 2,
            "NV": 1,
        }
        assert (await count_at_most(reader, _TABLE, at_most=10, order=["state", "id"], by={"state": "CA"})).count == 2

    async def test_holds_any_is_false_for_a_state_of_markers_alone(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a state holding only a gone marker, or rows under a newer run marker, holds a row."""
        reader = _L3(db)
        assert await holds_any(reader, _TABLE, order=["state", "id"], by={"state": "CA"})
        assert not await holds_any(reader, _TABLE, order=["state", "id"], by={"state": "TX"})
        assert not await holds_any(reader, _TABLE, order=["state", "id"], by={"state": "OR"})

    async def test_empty_tables_names_a_table_of_markers_alone(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a versioned table holding only gone markers reads as holding a row."""
        assert await empty_tables(_L3(db), [_TABLE, _GONE_ONLY]) == [_GONE_ONLY]

    async def test_aggregate_keyed_sums_newest_versions_alone(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if an aggregate takes an older version or a marker into its sum or count."""
        rows = await aggregate_keyed(
            _L3(db), _TABLE, aggregates={"n": Count(), "total": Sum("t.v")}, by={"state": "CA"}
        )
        assert [(int(row["n"]), int(row["total"])) for row in rows] == [(2, 33)]


class TestStoreStatements:
    def test_the_store_s_key_reads_read_the_newest_relation(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if the store's point read or key-led read of a versioned table answers an older version or a gone
        key, or a read answers the marker flag as a column."""
        point = schema_sql.build_fetch_sql(_RESULTS)
        assert "gone" not in schema_sql.build_select_column_list(_RESULTS).split(", ")
        assert db.execute(point, ["CA", 1]).fetchall() == [("CA", 1, 3, 30)]
        assert db.execute(point, ["CA", 2]).fetchall() == []
        assert db.execute(point, ["NV", 1]).fetchall() == []
        led = schema_sql.build_led_by_select_sql(_RESULTS, ["state", "id", "v"])
        assert sorted(db.execute(led, [["CA", "NV"]]).fetchall()) == [("CA", 1, 3), ("CA", 3, 30), ("NV", 2, 60)]
        # the whole-key batch names its keys inside the newest relation (no planner pushes a join's keys into it)
        whole = schema_sql.build_whole_key_select_sql(_RESULTS)
        assert "DISTINCT ON" in whole and whole.index("unnest") < whole.index(') AS "nv_results"')


class TestSteps:
    async def test_latest_per_key_with_gone_drops_a_key_whose_newest_is_a_marker(
        self, db: duckdb.DuckDBPyConnection
    ) -> None:
        """Flips if a key whose first row in the order is a gone marker answers the version behind it."""
        step = latest_per_key(
            _TABLE,
            key=["state", "id"],
            order=[Sort("epoch", descending=True)],
            columns=["state", "id", "v"],
            gone="gone",
        )
        rows = await read_step(ThreadedDuckDB(db), step)
        # no run markers here: a step over a relation of versions judges its markers only; OR and NV 1 stay
        assert _read(rows) == {**_NEWEST, ("NV", 1): 50, ("OR", 1): 80}


class TestInPlaceWrites:
    async def test_a_keyed_update_or_delete_of_a_versioned_table_is_refused(
        self, db: duckdb.DuckDBPyConnection
    ) -> None:
        """Flips if an operator's keyed update or delete changes a version in place (measure.py's edits), a write
        naming gone rows too (with_gone) among them."""
        reader = _L3(db)
        with pytest.raises(AppendOnlyWriteError):
            await update_keyed(reader, _TABLE, values={"v": 9}, by={"state": "CA", "id": 1})
        with pytest.raises(AppendOnlyWriteError):
            await update_keyed(reader, _TABLE, values={"v": 9}, by={"state": "CA", "id": 1}, with_gone=True)
        with pytest.raises(AppendOnlyWriteError):
            await delete_keyed(reader, _TABLE, by={"state": "CA", "id": 1})
        assert reader.statements == []


class TestEngineForms:
    """the keyed batch's two forms (YugabyteDB's batched DISTINCT ON, PostgreSQL's LATERAL seek a key) answer alike;
    the in-process DuckDB answers both."""

    @pytest.mark.parametrize("yugabyte", [True, False])
    async def test_read_keyed_answers_the_newest_in_either_engine_s_form(
        self, db: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch, yugabyte: bool
    ) -> None:
        """Flips if a batch in either form answers an older version, a gone key or a key under a run marker, or
        leaves the versions count it sizes its next batch by among the row's columns."""

        async def engine(conn: Any) -> bool:
            return yugabyte

        monkeypatch.setattr(keyed_rows, "reads_yugabyte", engine)
        reader = _L3(db)
        rows = await read_keyed(reader, _TABLE, keys=_every_key(), columns=["state", "id", "v"])
        assert _read(rows) == _NEWEST
        assert all(set(row) == {"state", "id", "v"} for row in rows)
        assert ("DISTINCT ON" in reader.statements[-1]) is yugabyte
        assert ("LATERAL" in reader.statements[-1]) is not yugabyte
        types = {"state": pa.string(), "id": pa.int32(), "v": pa.int32()}
        tables = await read_keyed_arrow(reader, _TABLE, keys=_every_key(), types=types)
        assert _read(pa.concat_tables(tables).to_pylist()) == _NEWEST
        assert tables[0].column_names == ["state", "id", "v"]

    async def test_a_prefix_batch_answers_each_of_its_keys_newest(
        self, db: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Flips if a batch of a prefix of the key (states) answers one row a prefix or an older version, or is not each
        prefix's own LATERAL DISTINCT ON over the rest of the key."""

        async def postgres(conn: Any) -> bool:
            return False

        monkeypatch.setattr(keyed_rows, "reads_yugabyte", postgres)
        keys = KeyBatch(("state",), [["CA", "NV", "OR", "TX"]], ("text",))
        reader = _L3(db)
        assert _read(await read_keyed(reader, _TABLE, keys=keys, columns=["state", "id", "v"])) == _NEWEST
        assert 'LATERAL (SELECT DISTINCT ON (t."id")' in reader.statements[-1]

    def test_a_batch_is_sized_by_the_versions_its_last_read(self) -> None:
        """Flips if a batch's keys are not sized by the versions the batch before read a key."""
        assert next_newest_keys(0, 0, 5_000) == _NEWEST_ROWS_A_READ // 50
        assert next_newest_keys(5_000, 250_000, 5_000) == _NEWEST_ROWS_A_READ // 50
        assert next_newest_keys(1_000, 1_000, 5_000) == 5_000
        assert next_newest_keys(10, 10 * _NEWEST_ROWS_A_READ, 5_000) == 1


class TestFillPages:
    async def test_a_filter_past_the_key_is_judged_on_the_newest_version(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a fill's filter on a column past the key picks an older version that matched it (v = 2 is CA 1's
        middle version), or loses the newest that does, or judges it inside the page's DISTINCT ON (before the newest
        version is chosen)."""
        select = f"SELECT state, id, v FROM {_TABLE}"
        reader = _L3(db)
        older = await read_keyset_pages(reader, select, ["state", "id"], where={"v": 2}, page_size=1, table=_TABLE)
        assert older.rows == []
        page = reader.statements[-1]
        chosen = page[page.index("SELECT DISTINCT ON") : page.index(") AS n")]
        assert '"v"' not in chosen and '"v" = $1' in page
        newest = await read_keyset_pages(_L3(db), select, ["state", "id"], where={"v": 3}, page_size=1, table=_TABLE)
        assert _read(newest.rows) == {("CA", 1): 3}

    async def test_arrow_pages_step_past_keys_they_keep_none_of(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if an Arrow fill stops at a page whose keys are all gone (TX, OR), answers an older version, hands
        over its own columns, or reads its pages by anything but each range's DISTINCT ON."""
        types = {"state": pa.string(), "id": pa.int32(), "v": pa.int32()}
        reader = _L3(db)
        pages = [
            page
            async for page in keyset_arrow_pages(
                reader, f"SELECT state, id, v FROM {_TABLE}", ["state", "id"], types=types, page_size=1, table=_TABLE
            )
        ]
        assert all("DISTINCT ON" in sql for sql in reader.statements if "_newest_kept" in sql)
        assert any("_newest_kept" in sql for sql in reader.statements)
        assert all(page.column_names == ["state", "id", "v"] for page in pages)
        assert _read(pa.concat_tables(pages).to_pylist()) == _NEWEST

    async def test_a_pager_naming_a_versioned_table_without_table_is_refused(
        self, db: duckdb.DuckDBPyConnection
    ) -> None:
        """Flips if a keyset read of a versioned L3 table that does not name it (table=) pages every version."""
        with pytest.raises(ValueError, match="versioned"):
            await read_keyset_pages(_L3(db), f"SELECT state, id, v FROM {_TABLE}", ["state", "id"], page_size=1)


class TestNewlyCoveredReaders:
    async def test_read_past_marks_answers_the_newest_of_the_keys_past_the_mark(
        self, db: duckdb.DuckDBPyConnection
    ) -> None:
        """Flips if a read past a mark answers an older version, a gone key, or a key under a newer run marker."""
        read = await read_past_marks(_L3(db), _TABLE, columns=["state", "id", "v", "epoch"], marks={"epoch": 0})
        assert _read(read.rows) == _NEWEST
        moved = await read_past_marks(_L3(db), _TABLE, columns=["state", "id", "v", "epoch"], marks={"epoch": 25})
        assert _read(moved.rows) == {("CA", 1): 3}

    async def test_read_after_answers_newest_live_versions(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a read after an id answers an older version or a gone key."""
        page = await read_after(
            _L3(db), _TABLE, columns=["state", "id", "v"], id_column="id", after=0, limit=10, by={"state": "CA"}
        )
        assert _read(page.rows) == {("CA", 1): 3, ("CA", 3): 30}

    async def test_a_step_over_a_versioned_table_on_l3_is_refused_or_reads_its_newest(
        self, db: duckdb.DuckDBPyConnection
    ) -> None:
        """Flips if a step naming a versioned L3 table as a plain relation reads every version, if a step over a
        local copy is refused, or if a step over the table's newest relation answers an older version."""
        reader = _L3(db)
        with pytest.raises(ValueError, match="newest_read"):
            await read_step(reader, scan(_TABLE, ["state", "id", "v"]))
        keys = scan(_TABLE, ["state", "id"])
        with pytest.raises(ValueError, match="newest_read"):
            await read_step(reader, semi(_GONE_ONLY, keys, on=[Match("state"), Match("id")]))
        assert len(await read_step(ThreadedDuckDB(db), scan(_TABLE, ["v"]))) == 11
        rows = await read_step(reader, scan(newest_read(reader, _TABLE), ["state", "id", "v"]))
        assert _read(rows) == _NEWEST

    async def test_walks_and_chains_of_a_versioned_table_are_refused(self, db: duckdb.DuckDBPyConnection) -> None:
        """Flips if a recursive walk or link chain of a versioned L3 table runs (it would read every version)."""
        reader = _L3(db)
        with pytest.raises(ValueError, match="versioned"):
            await read_link_chain(reader, _TABLE, key="id", link="v", start=1, most=3, columns=["v"])
        with pytest.raises(ValueError, match="versioned"):
            await read_reached(reader, _TABLE, start={"state": "CA"}, on="id", to="v", columns=["v"], depth=2)
        assert reader.statements == []

    async def test_a_lock_or_a_delete_by_relation_of_a_versioned_table_is_refused(
        self, db: duckdb.DuckDBPyConnection
    ) -> None:
        """Flips if a read locks a versioned table's versions or a delete by a change relation removes them."""
        reader = _L3(db)
        with pytest.raises(ValueError, match="versioned"):
            await read_by(reader, _TABLE, by={"state": "CA"}, columns=["v"], lock=Lock.UPDATE)
        with pytest.raises(AppendOnlyWriteError):
            await delete_matching(reader, _TABLE, "other", on=[Match("id")])
        assert reader.statements == []


# -- one row a key under many run markers ------------------------------------------------------------------------------
#
# A flagged newest read (``newest_page_statement``, a keyset fill page) answers every key it reads with whether it is
# live. It judged that by a plain ``LEFT JOIN`` to the run markers, so a key under two newer markers came back twice:
# with two clears and no reload between, a 621-key national table answered 1,242 rows and a 1,000-key page 2,000, over
# the rail's 1,000-row cap, and a start-up fold recovery was cut at the cap until quiet cleanup removed the hidden rows
# (local replay, 2026-12). The rows read on PostgreSQL and YugabyteDB are ``test_newest_reads_cost_live``'s.

_NATIONAL = "nm_national"

_NATIONAL_SCHEMA = TableSchema(
    name=_NATIONAL,
    primary_key=("state", "id"),
    columns=[Column("state", STRING_TYPE), Column("id", INT_TYPE), Column("v", INT_TYPE)],
    row_epoch=row_versions("state"),
    l1_eviction=TEST_L1_TABLE,
)


#: the national tables' one state: every key of the table is under it, so a marker of it hides the whole table
_US = "US"

#: the epochs of the whole-state markers, each newer than every hidden key's version (10)
_MARKER_EPOCHS = (20, 30, 40)

#: the epoch of the keys written again after every marker: live
_REWRITTEN = 50


@pytest.fixture
def national() -> Iterator[duckdb.DuckDBPyConnection]:
    """a national table's one state (:data:`_US`), empty, beside an empty run-marker table."""
    conn = duckdb.connect()
    conn.execute(f"CREATE TABLE {_NATIONAL} {_DDL}")
    conn.execute(
        "CREATE TABLE threetears_run_markers (table_name VARCHAR, scope VARCHAR, prefix VARCHAR, epoch BIGINT)"
    )
    yield conn
    conn.close()


def _national_state_marker(conn: duckdb.DuckDBPyConnection, epoch: int) -> None:
    conn.execute(run_marker_insert_sql(["text"], 0), [_NATIONAL, epoch, _US])


def _national_key_marker(conn: duckdb.DuckDBPyConnection, epoch: int, key: int) -> None:
    conn.execute(run_marker_insert_sql(["text", "integer"], 0), [_NATIONAL, epoch, _US, key])


def _national_seed(conn: duckdb.DuckDBPyConnection, keys: int, markers: int, rewritten: int) -> None:
    """``keys`` keys of the state at epoch 10, ``markers`` whole-state markers newer than them, and the first
    ``rewritten`` keys written again after every marker (live)."""
    conn.execute(f"INSERT INTO {_NATIONAL} (state, id, v, epoch) SELECT '{_US}', i, i, 10 FROM range({keys}) AS r(i)")
    conn.execute(
        f"INSERT INTO {_NATIONAL} (state, id, v, epoch) SELECT '{_US}', i, i + 1, {_REWRITTEN} FROM range({rewritten}) AS r(i)"
    )
    for epoch in _MARKER_EPOCHS[:markers]:
        _national_state_marker(conn, epoch)


def _national_page(conn: duckdb.DuckDBPyConnection, keys: int) -> pa.Table:
    """the state's first listing page of ``keys`` keys, as ``newest_page_statement`` writes it."""
    declared = versioned_table(_NATIONAL, l3=True)
    assert declared is not None
    built = newest_page_statement(
        declared,
        _NATIONAL,
        columns=["state", "id", "v"],
        by={"state": _US},
        order=[Sort("id")],
        keys=keys,
        past=None,
        by_row=False,
    )
    assert built is not None
    sql, params = built
    return conn.execute(sql, params).fetch_arrow_table()


class _Rail:
    """an L3 reader answering from DuckDB that cuts as the rail does: a statement answering more than
    :data:`L3_RAIL_ROW_CAP` rows raises :class:`L3AnswerCutError`; it keeps each statement's row count."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self._inner = ThreadedDuckDB(conn)
        self.answered: list[int] = []

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        rows = await self._inner.fetch(query, *params)
        self.answered.append(len(rows))
        if len(rows) > L3_RAIL_ROW_CAP:
            raise L3AnswerCutError(f"{len(rows)} rows over the rail's cap", rows=L3_RAIL_ROW_CAP)
        return rows

    async def execute(self, query: str, *params: Any) -> str:
        return await self._inner.execute(query, *params)


class _YugabyteRail(_Rail):
    """the rail to YugabyteDB, whose keyed read of one key prefix is read a range of keys at a time by
    ``newest_page_statement`` (``rows._prefix_scope_arrow``, a fold recovery's read): DuckDB answers its statements.
    It names no dialect, so the helpers take it for L3, and says it answers from YugabyteDB as a reader in front of
    another does (``backends.dialect``)."""

    async def answers_from_yugabyte(self) -> bool:
        return True


class TestOneRowAKey:
    @pytest.mark.parametrize("widths", ["two_state_markers", "a_state_and_a_key_marker"])
    def test_a_key_under_two_newer_markers_answers_one_row_with_its_live_flag(
        self, national: duckdb.DuckDBPyConnection, widths: str
    ) -> None:
        """Flips if a key under two newer run markers (two of the state, or one of the state and one of the key
        itself) is answered more than once, or a key's live flag is not: hidden under the markers, live when written
        again after them, hidden when its newest version is a gone marker."""
        national.execute(
            f"INSERT INTO {_NATIONAL} (state, id, v, epoch, gone) VALUES "
            f"('{_US}', 1, 1, 10, false), ('{_US}', 2, 2, 10, false), ('{_US}', 2, 3, {_REWRITTEN}, false), "
            f"('{_US}', 3, 4, 10, false), ('{_US}', 3, NULL, {_REWRITTEN}, true)"
        )
        _national_state_marker(national, 20)
        if widths == "two_state_markers":
            _national_state_marker(national, 30)
        else:
            _national_key_marker(national, 25, 1)
        rows = _national_page(national, 10).to_pylist()
        assert [(row["id"], row[NEWEST_KEPT], row[NEWEST_VERSIONS]) for row in rows] == [
            (1, False, 1),
            (2, True, 2),
            (3, False, 2),
        ], rows
        assert rows[1]["v"] == 3

    @pytest.mark.parametrize("markers", [2, 3])
    def test_a_1000_key_page_under_markers_answers_1000_rows(
        self, national: duckdb.DuckDBPyConnection, markers: int
    ) -> None:
        """Flips if a page of 1,000 keys hidden by two or three markers answers a row a marker (2,000 or 3,000 rows,
        over the rail's cap), or loses the keys written again after them."""
        _national_seed(national, 1_200, markers, rewritten=5)
        page = _national_page(national, 1_000)
        assert page.num_rows == 1_000 <= L3_RAIL_ROW_CAP
        assert len(set(page.column("id").to_pylist())) == 1_000
        kept = page.filter(page.column(NEWEST_KEPT)).column("id").to_pylist()
        assert kept == [0, 1, 2, 3, 4]

    @pytest.mark.parametrize("markers", [2, 3])
    async def test_a_recovery_s_prefix_read_under_markers_is_not_cut_at_the_rail(
        self, national: duckdb.DuckDBPyConnection, markers: int
    ) -> None:
        """Flips if a prefix read of a state whose keys two or three markers hide (a fold recovery's read of a
        national table) answers a statement over the rail's cap, so the rail cuts it; or misses a live key."""
        _national_seed(national, 3_115, markers, rewritten=5)
        rail = _YugabyteRail(national)
        types = {"state": pa.string(), "id": pa.int32(), "v": pa.int32()}
        read = await read_keyed_arrow(
            rail, _NATIONAL, keys=KeyBatch(("state",), [[_US]], ("text",)), columns=["state", "id", "v"], types=types
        )
        assert sorted(pa.concat_tables(read).column("id").to_pylist()) == [0, 1, 2, 3, 4]
        # the state's keys read a page of keys a statement (never in one batch), each page under the cap
        assert len(rail.answered) > 1, rail.answered
        assert rail.answered and max(rail.answered) <= L3_RAIL_ROW_CAP, rail.answered

    @pytest.mark.parametrize("markers", [2, 3])
    async def test_a_keyset_fill_page_under_markers_answers_a_row_a_key(
        self, national: duckdb.DuckDBPyConnection, markers: int
    ) -> None:
        """Flips if a keyset fill page (``keyset_arrow_pages`` of a versioned table) over keys two or three markers
        hide answers a row a marker, past its own ``LIMIT`` of keys and the rail's cap; or misses a live key."""
        _national_seed(national, 3_115, markers, rewritten=5)
        rail = _Rail(national)
        types = {"state": pa.string(), "id": pa.int32(), "v": pa.int32()}
        kept: list[int] = []
        async for page in keyset_arrow_pages(
            rail,
            f"SELECT state, id, v FROM {_NATIONAL}",
            ["state", "id"],
            types=types,
            where={"state": _US},
            page_size=999,
            table=_NATIONAL,
        ):
            kept += page.column("id").to_pylist()
        assert kept == [0, 1, 2, 3, 4]
        assert rail.answered and max(rail.answered) <= L3_RAIL_ROW_CAP, rail.answered
