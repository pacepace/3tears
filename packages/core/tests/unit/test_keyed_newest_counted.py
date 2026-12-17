"""a versioned read under a count cut reads each key's newest version that counts (``CountCut``, ``counting``; the owner's
ruling of 2026-12-13, design A of ``design-dead-write-rows-stay-out``: "a row counts for a state only once that state
has committed at the row's own write, and every reader obeys it").

The seeded table, keyed ``(state, id)``, each version its write's ``source_version``:

- ``("IL", 1)``: v 1 by write 10 (committed), then v 2 by write 50, a write that died with IL withheld: reads v 1;
- ``("IL", 2)``: v 3 by write 50 alone: no version counts, so the key reads as absent;
- ``("IL", 3)``: v 4 by write 10, under a run marker of IL that write 50 wrote: the dead clear hides nothing;
- ``("IL", 4)``: v 5 by an older writer (``source_version`` NULL): always counts;
- ``("VA", 1)``: v 6 by write 50, which committed VA: counts;
- ``("VA", 2)``: v 7 by write 90, a write still open when the read began: counts (applied again over the read).

IL's bound is 40 (the newest write that committed it); every other scope's is the floor, 60. Correctness runs on an
in-process DuckDB behind a reader naming no dialect, so the helpers take it for L3, as ``test_keyed_newest_versions``.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import duckdb
import pyarrow as pa
import pytest

from threetears.core.collections.run_markers import RUN_MARKERS_SCHEMA
from threetears.core.collections.schema_backed import BIGINT_TYPE, INT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.ddl.row_epoch import row_versions
from threetears.core.ddl.run_markers import RUN_MARKERS_EXPAND, run_marker_insert_sql, table_reset_marker_sql
from threetears.core.keyed import KeyBatch, ThreadedDuckDB, read_keyed_arrow
from threetears.core.keyed.prefix_pages import read_prefix_pages_arrow
from threetears.core.keyset import keyset_scope_pages
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.interfaces.keyed.keys import CountCut, counting, versioned_table

_TABLE = "nc_results"

_RESULTS = TableSchema(
    name=_TABLE,
    primary_key=("state", "id"),
    columns=[
        Column("state", STRING_TYPE),
        Column("id", INT_TYPE),
        Column("v", INT_TYPE),
        Column("source_version", BIGINT_TYPE, nullable=True),
    ],
    row_epoch=row_versions("state"),
    l1_eviction=TEST_L1_TABLE,
)

_CUT = CountCut(column="state", version="source_version", floor=60, bounds=(("IL", 40),), open_from=90)

_TYPES = {"state": pa.string(), "id": pa.int32(), "v": pa.int32()}

_KEYS = [("IL", 1), ("IL", 2), ("IL", 3), ("IL", 4), ("VA", 1), ("VA", 2)]


@pytest.fixture
def db() -> Iterator[duckdb.DuckDBPyConnection]:
    """the table as the module's docstring seeds it, the run marker by the writer's own statement."""
    conn = duckdb.connect()
    conn.execute(
        f"CREATE TABLE {_TABLE} (state VARCHAR, id INTEGER, v INTEGER, source_version BIGINT, epoch BIGINT, "
        "gone BOOLEAN NOT NULL DEFAULT false, PRIMARY KEY (state, id, epoch))"
    )
    # the run-marker table as an older migration made it, then the expand step
    conn.execute(
        "CREATE TABLE threetears_run_markers (table_name VARCHAR, scope VARCHAR, prefix VARCHAR, epoch BIGINT)"
    )
    conn.execute(RUN_MARKERS_EXPAND)
    conn.execute(RUN_MARKERS_EXPAND)
    conn.execute(
        f"INSERT INTO {_TABLE} (state, id, v, source_version, epoch) VALUES "
        "('IL', 1, 1, 10, 100), ('IL', 1, 2, 50, 500), ('IL', 2, 3, 50, 500), ('IL', 3, 4, 10, 100), "
        "('IL', 4, 5, NULL, 100), ('VA', 1, 6, 50, 500), ('VA', 2, 7, 90, 900)"
    )
    # the dead write's clear of IL, stamped with its version by the writer's own statement
    conn.execute(run_marker_insert_sql(["text"], 0, stamped=True), [_TABLE, 450, "IL", 50])
    yield conn
    conn.close()


class _L3:
    """an L3 reader answering from DuckDB, naming no dialect; it keeps every statement it was sent."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self._inner = ThreadedDuckDB(conn)
        self.statements: list[str] = []

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        self.statements.append(query)
        return await self._inner.fetch(query, *params)


def _read(tables: Any) -> dict[tuple[str, int], int]:
    rows = pa.concat_tables(tables).to_pylist() if tables else []
    answered: dict[tuple[str, int], int] = {}
    for row in rows:
        key = (row["state"], int(row["id"]))
        assert key not in answered, f"{key} read twice"
        answered[key] = int(row["v"])
    return answered


def _keys() -> KeyBatch:
    return KeyBatch(("state", "id"), [[k[0] for k in _KEYS], [k[1] for k in _KEYS]], ("text", "integer"))


#: what the cut reads: IL 1 its committed version, IL 2 absent, IL 3 not hidden by the dead clear, the rest as written
_COUNTED = {("IL", 1): 1, ("IL", 3): 4, ("IL", 4): 5, ("VA", 1): 6, ("VA", 2): 7}


def test_the_rule_in_python_and_sql_is_one_rule() -> None:
    """Flips if the cut's Python statement of the rule and its SQL spelling disagree on any row of the table."""
    assert [_CUT.counts(scope, version) for scope, version in [("IL", 10), ("IL", 50), ("IL", None), ("VA", 50)]] == [
        True,
        False,
        True,
        True,
    ]
    assert _CUT.counts("VA", 61) is False and _CUT.counts("VA", 90) is True
    conn = duckdb.connect()
    cases = [("IL", 10), ("IL", 50), ("IL", None), ("VA", 50), ("VA", 61), ("VA", 90), ("I'L", 50)]
    for scope, version in cases:
        sql = _CUT.condition("CAST($1 AS text)", "CAST($2 AS BIGINT)")
        answered = conn.execute(f"SELECT {sql}", [scope, version]).fetchone()
        assert answered is not None
        assert answered[0] is _CUT.counts(scope, version), (scope, version)


def test_an_unstamped_clear_is_doubted_only_when_newer_than_every_committed_row() -> None:
    """Flips if a clear no write version names is counted where it may be a dead write's (newer than every row of the
    state a write at most its bound stamped, or with no such row at all), or doubted where a committed row stamped at
    or after it proves it came before the state's last commit; or if a state whose epoch moved past its bound is not
    doubted under any unstamped clear; or if a state with no unstamped clear is doubted."""
    assert _CUT.committed_bound("IL") == 40 and _CUT.committed_bound("VA") == 60
    assert CountCut.doubts(None, None, moved_past=True) is False, "no unstamped clear: nothing to doubt"
    assert CountCut.doubts(50, 100, moved_past=False) is False, "an old committed clear below a committed row"
    assert CountCut.doubts(100, 100, moved_past=False) is False, (
        "a committed row at the clear's own stamp is not hidden"
    )
    assert CountCut.doubts(300, None, moved_past=False) is True, "a clear newer than every committed row"
    assert CountCut.doubts(50, 100, moved_past=True) is True, "the epoch moved past the bound: no row proves the order"


def test_only_a_read_under_counting_carries_the_cut() -> None:
    """Flips if the cut leaks out of its context, or a read inside it is handed the bare declaration."""
    assert versioned_table(_TABLE, l3=True) is not None
    assert versioned_table(_TABLE, l3=True).counts is None  # type: ignore[union-attr]
    with counting({_TABLE: _CUT}):
        assert versioned_table(_TABLE, l3=True).counts == _CUT  # type: ignore[union-attr]
    assert versioned_table(_TABLE, l3=True).counts is None  # type: ignore[union-attr]


async def test_a_keyed_read_reads_each_key_s_newest_version_that_counts(db: duckdb.DuckDBPyConnection) -> None:
    """Flips if a keyed batch under the cut reads a dead write's version, drops the committed one under it, lets the
    dead write's run marker hide a key, or reads a row an open write wrote as absent; and if a read outside the cut
    changes (it reads each key's newest, as before)."""
    with counting({_TABLE: _CUT}):
        assert _read(await read_keyed_arrow(_L3(db), _TABLE, keys=_keys(), types=_TYPES)) == _COUNTED
    # as before outside the cut: the newest versions, the dead clear hiding IL 3 and IL 4
    assert _read(await read_keyed_arrow(_L3(db), _TABLE, keys=_keys(), types=_TYPES)) == {
        ("IL", 1): 2,
        ("IL", 2): 3,
        ("VA", 1): 6,
        ("VA", 2): 7,
    }


async def test_a_state_s_pages_and_a_prefix_s_pages_read_under_the_cut(db: duckdb.DuckDBPyConnection) -> None:
    """Flips if a state's keyset pages (a lost part's read) or a key prefix's pages (a cleared prefix's read) read
    other than the keyed batch does under the cut."""
    reader = _L3(db)
    with counting({_TABLE: _CUT}):
        pages = [
            page
            async for page in keyset_scope_pages(
                reader,
                _TABLE,
                ("state", "id"),
                types=_TYPES,
                scope_column="state",
                scope_values=["IL", "VA"],
                scope_array="text[]",
                page_size=2,
            )
        ]
        prefixed = [
            page
            async for page in read_prefix_pages_arrow(
                reader,
                _TABLE,
                key=("state", "id"),
                prefix=KeyBatch(("state",), [pa.array(["IL"], pa.string())], ("text",)),
                types=_TYPES,
                page_size=2,
            )
        ]
    assert _read(pages) == _COUNTED
    assert _read(prefixed) == {key: v for key, v in _COUNTED.items() if key[0] == "IL"}
    reads = [sql for sql in reader.statements if _TABLE in sql]
    assert reads and all("source_version" in sql for sql in reads), "every read of the table judged the cut"


def test_the_run_marker_declaration_holds_the_write_version_nullable() -> None:
    """Flips if the run-marker table's declaration lacks the write version, or makes it required (an older writer's
    insert names four columns: its markers must still be written, read as counting)."""
    from_declaration = {column.name: column for column in RUN_MARKERS_SCHEMA.columns}
    assert from_declaration["source_version"].nullable
    assert RUN_MARKERS_SCHEMA.primary_key == ("table_name", "scope", "prefix", "epoch"), "the key is unchanged"


# -- a reset marker obeys the rule as a run marker does -------------------------------------------------------------

_RESET_TABLE = "nc_reset_results"

_RESET_RESULTS = TableSchema(
    name=_RESET_TABLE,
    primary_key=("state", "id"),
    columns=[
        Column("state", STRING_TYPE),
        Column("id", INT_TYPE),
        Column("v", INT_TYPE),
        Column("source_version", BIGINT_TYPE, nullable=True),
    ],
    row_epoch=row_versions("state"),
    l1_eviction=TEST_L1_TABLE,
)

_RESET_KEYS = [("IL", 1), ("IL", 2), ("IL", 3), ("VA", 1), ("VA", 2)]


@pytest.fixture
def reset_db() -> Iterator[duckdb.DuckDBPyConnection]:
    """a table reset twice, each reset marker by the store's own statement:

    - an older writer's reset at epoch 80 (no write version): it counts for every state, hiding ``("IL", 3)``, v 5 by
      write 10 at epoch 70;
    - a reset at epoch 450 by write 50, which committed VA and died with IL withheld (IL's bound 40, the floor 60): it
      hides VA's older rows (``("VA", 1)``, v 3 at epoch 100) and none of IL's (``("IL", 1)`` v 1 by write 10,
      ``("IL", 2)`` v 2 by an older writer, both at epoch 100); ``("VA", 2)``, v 4 at epoch 600, is newer than both.
    """
    conn = duckdb.connect()
    conn.execute(
        f"CREATE TABLE {_RESET_TABLE} (state VARCHAR, id INTEGER, v INTEGER, source_version BIGINT, epoch BIGINT, "
        "gone BOOLEAN NOT NULL DEFAULT false, PRIMARY KEY (state, id, epoch))"
    )
    conn.execute(
        "CREATE TABLE threetears_run_markers (table_name VARCHAR, scope VARCHAR, prefix VARCHAR, epoch BIGINT)"
    )
    conn.execute(RUN_MARKERS_EXPAND)
    conn.execute(
        f"INSERT INTO {_RESET_TABLE} (state, id, v, source_version, epoch) VALUES "
        "('IL', 1, 1, 10, 100), ('IL', 2, 2, NULL, 100), ('IL', 3, 5, 10, 70), ('VA', 1, 3, 10, 100), "
        "('VA', 2, 4, 55, 600)"
    )
    conn.execute(table_reset_marker_sql(), [_RESET_TABLE, 80])
    conn.execute(table_reset_marker_sql(stamped=True), [_RESET_TABLE, 450, 50])
    yield conn
    conn.close()


def _reset_keys() -> KeyBatch:
    return KeyBatch(("state", "id"), [[k[0] for k in _RESET_KEYS], [k[1] for k in _RESET_KEYS]], ("text", "integer"))


async def test_a_dead_write_s_reset_hides_no_row_of_a_state_it_did_not_commit(
    reset_db: duckdb.DuckDBPyConnection,
) -> None:
    """Flips if a reset marker stamped by a write that died with IL withheld hides IL's committed rows from a read
    under the cut (a rebuild's, a recovery's: wrong data), if it stops hiding the rows of VA, a state that write
    committed, if an older writer's unstamped reset stops counting, or if a read outside the cut changes."""
    _ = _RESET_RESULTS
    counted = {("IL", 1): 1, ("IL", 2): 2, ("VA", 2): 4}
    reader = _L3(reset_db)
    with counting({_RESET_TABLE: _CUT}):
        keyed = _read(await read_keyed_arrow(reader, _RESET_TABLE, keys=_reset_keys(), types=_TYPES))
        pages = [
            page
            async for page in keyset_scope_pages(
                reader,
                _RESET_TABLE,
                ("state", "id"),
                types=_TYPES,
                scope_column="state",
                scope_values=["IL", "VA"],
                scope_array="text[]",
                page_size=2,
            )
        ]
        prefixed = [
            page
            async for page in read_prefix_pages_arrow(
                reader,
                _RESET_TABLE,
                key=("state", "id"),
                prefix=KeyBatch(("state",), [pa.array(["IL"], pa.string())], ("text",)),
                types=_TYPES,
                page_size=2,
            )
        ]
    assert keyed == counted
    assert _read(pages) == counted
    assert _read(prefixed) == {key: v for key, v in counted.items() if key[0] == "IL"}
    # as before outside the cut: the newest reset hides every older version, whoever wrote it
    assert _read(await read_keyed_arrow(_L3(reset_db), _RESET_TABLE, keys=_reset_keys(), types=_TYPES)) == {
        ("VA", 2): 4
    }
