"""changed rows by hash (:func:`read_changed`, :func:`row_hash_sql`): phase 1 reads the scope's keys and hashes,
phase 2 reads by key only the rows whose hash differs from the held one; on an in-process DuckDB."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

import duckdb
import pyarrow as pa
import pytest

from threetears.core.keyed import (
    ROW_HASH_COLUMN,
    ChangedRows,
    Dialect,
    Fragment,
    HashColumn,
    HashKind,
    InlineDuckDB,
    Sort,
    read_changed,
    read_keyed,
    KeyBatch,
    dialect_of,
    group_hashes,
    key_text,
    row_hash_selected,
    row_hash_sql,
    run_inline,
    update_keyed,
)
from threetears.core.testing.same_results import Seeded, assert_same_results
from threetears.interfaces.keyed import HashEncoding


_HASHED = (
    HashColumn("name"),
    HashColumn("votes", HashKind.INTEGER),
    HashColumn("share", HashKind.NUMERIC, scale=4),
    HashColumn("called", HashKind.BOOLEAN),
    HashColumn("day", HashKind.DATE),
    HashColumn("stamp", HashKind.TIMESTAMP),
)

_COLUMNS = ("state", "geo", "name", "votes", "share", "called", "day", "stamp")


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    db = duckdb.connect()
    db.execute(
        "CREATE TABLE results (state VARCHAR, geo BIGINT, name VARCHAR, votes BIGINT, share DECIMAL(9, 4), "
        "called BOOLEAN, day DATE, stamp TIMESTAMP, PRIMARY KEY (state, geo))"
    )
    db.execute(
        "INSERT INTO results SELECT CASE WHEN i % 3 = 0 THEN 'PA' ELSE 'OH' END, i, 'n' || i, i * 10, i / 1000, "
        "i % 2 = 0, DATE '2024-11-05', TIMESTAMP '2024-11-05 20:00:00' + to_microseconds(i) FROM range(60) r(i)"
    )
    yield db
    db.close()


class _Counted:
    """an inline DuckDB that counts the statements it is sent."""

    binds_native_arrays = False
    sql_dialect = Dialect.DUCKDB

    def __init__(self, db: duckdb.DuckDBPyConnection, *, rows_per_statement: int | None = None) -> None:
        self._db = InlineDuckDB(db)
        self.statements: list[str] = []
        if rows_per_statement is not None:
            # the transport's row cap, as a rail states it: a page asks one row under it
            self.rows_per_statement = rows_per_statement

        self.bytes = 0

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        self.statements.append(query)
        rows = await self._db.fetch(query, *params)
        self.bytes += len(json.dumps(rows, default=str, separators=(",", ":")))
        return rows


def _held(db: duckdb.DuckDBPyConnection, state: str) -> dict[tuple[Any, ...], str]:
    sql = f"SELECT state, geo, {row_hash_sql(_HASHED, Dialect.DUCKDB)} AS h FROM results AS t WHERE state = $1"
    return {(row[0], row[1]): row[2] for row in db.execute(sql, [state]).fetchall()}


def _changed(db: Any, held: Mapping[tuple[Any, ...], str | None], state: str = "PA", **options: Any) -> ChangedRows:
    return run_inline(
        read_changed(
            db,
            "results",
            key=["state", Sort("geo", cast="bigint")],
            columns=list(_COLUMNS),
            held=held,
            hash_columns=_HASHED,
            by={"state": state},
            **options,
        )
    )


def test_the_hash_marks_null_apart_and_never_joins_two_rows_alike(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if a NULL hashes as an empty text, if two rows whose texts only move between columns hash alike
    (``('a', 'bc')`` vs ``('ab', 'c')``), or the hash is not the md5's 128 bits: 22 characters of unpadded base64,
    or 32 lowercase hex digits spelled as hex, both the same 16 bytes."""
    columns = (HashColumn("x"), HashColumn("y"))
    rows = [("a", "bc"), ("ab", "c"), ("", None), (None, ""), (None, None), ("~", None)]
    conn.execute("CREATE TABLE pairs (x VARCHAR, y VARCHAR)")
    conn.executemany("INSERT INTO pairs VALUES (?, ?)", rows)
    both = (
        f"SELECT {row_hash_sql(columns, Dialect.DUCKDB)}, "
        f"{row_hash_sql(columns, Dialect.DUCKDB, encoding=HashEncoding.HEX)} FROM pairs AS t"
    )
    answered = conn.execute(both).fetchall()
    hashes = [h for h, _ in answered]
    assert len(set(hashes)) == len(rows), hashes
    assert all(len(h) == 32 and h == h.lower() and int(h, 16) >= 0 for _, h in answered)
    assert all(len(h) == 22 and "=" not in h for h in hashes)
    assert all(base64.b64decode(b + "==") == bytes.fromhex(h) for b, h in answered)


def test_each_kind_is_written_as_its_canonical_text(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if a kind's canonical text moves (a numeric at its column's own scale, a timestamp without its six
    fractional digits, a boolean as ``true``): the hashes stored beside rows would all differ from the next read."""
    expression = row_hash_sql(_HASHED, Dialect.DUCKDB, encoding=HashEncoding.HEX)
    assert expression.startswith("md5(") and "'~'" in expression
    text = expression.removeprefix("md5(")[:-1]
    (found,) = conn.execute(f"SELECT {text} FROM results AS t WHERE geo = 3").fetchone() or (None,)
    assert found == "2:n32:306:0.00301:f10:2024-11-0526:2024-11-05 20:00:00.000003"


def test_the_postgres_and_redshift_spellings_name_the_same_canonical_forms() -> None:
    """Flips if a dialect's spelling leaves the forms the others write (to_char's US microseconds, DECIMAL(38, s)),
    or Redshift's text is cast to a bounded VARCHAR (256 characters) that would cut a long value."""
    postgres = row_hash_sql(_HASHED, Dialect.POSTGRES)
    assert postgres == row_hash_sql(_HASHED, Dialect.YUGABYTE)
    assert "to_char(t.\"stamp\", 'YYYY-MM-DD HH24:MI:SS.US')" in postgres
    assert "to_char(t.\"day\", 'YYYY-MM-DD')" in postgres
    assert 'CAST(CAST(t."share" AS DECIMAL(38, 4)) AS VARCHAR)' in postgres
    redshift = row_hash_sql(_HASHED, Dialect.REDSHIFT)
    assert 'CAST(t."name" AS VARCHAR)' not in redshift and 'LENGTH(t."name")' in redshift
    assert row_hash_sql([HashColumn("a")], Dialect.POSTGRES, alias=None, encoding=HashEncoding.HEX) == (
        "md5(COALESCE(CAST(LENGTH(CAST(\"a\" AS VARCHAR)) AS VARCHAR) || ':' || CAST(\"a\" AS VARCHAR), '~'))"
    )
    selected = row_hash_selected(_HASHED, Dialect.POSTGRES)
    assert (selected.expression, selected.alias) == (postgres, ROW_HASH_COLUMN)


def test_a_hash_refuses_no_column_a_column_twice_and_a_numeric_without_scale() -> None:
    """Flips if a hash over nothing, a column named twice, a numeric with no scale (its text would follow each
    database's own scale) or a scale on another kind is taken."""
    with pytest.raises(ValueError, match="at least one column"):
        row_hash_sql([], Dialect.DUCKDB)
    with pytest.raises(ValueError, match="each column once"):
        row_hash_sql([HashColumn("a"), HashColumn("a", HashKind.INTEGER)], Dialect.DUCKDB)
    with pytest.raises(ValueError, match="names its scale"):
        HashColumn("a", HashKind.NUMERIC)
    with pytest.raises(ValueError, match="only a hashed numeric"):
        HashColumn("a", HashKind.INTEGER, scale=2)


def test_only_the_changed_and_new_rows_are_read_in_full_and_gone_keys_named(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if phase 2 reads a row whose hash the caller holds unchanged, misses a changed or new row, names a
    held key the scope still holds as gone, or misses one that left; a row carries its own hash."""
    held = _held(conn, "PA")
    conn.execute("UPDATE results SET votes = votes + 1 WHERE geo IN (3, 6)")
    conn.execute("UPDATE results SET called = NULL WHERE geo = 9")
    conn.execute("DELETE FROM results WHERE geo = 12")
    conn.execute("INSERT INTO results VALUES ('PA', 900, NULL, NULL, NULL, NULL, NULL, NULL)")
    conn.execute("UPDATE results SET votes = -1 WHERE geo = 1")  # OH: outside the scope
    counted = _Counted(conn)
    changed = _changed(counted, held)
    assert sorted(row["geo"] for row in changed.rows) == [3, 6, 9, 900]
    assert changed.gone_keys == [("PA", 12)]
    assert len(counted.statements) == 2
    now = _held(conn, "PA")
    assert all(row[ROW_HASH_COLUMN] == now[(row["state"], row["geo"])] for row in changed.rows)
    # phase 2 carries no hash of its own: each full row is stamped with its key's hash as phase 1 answered it
    assert "md5" not in counted.statements[1]


def test_a_scope_nothing_changed_in_is_one_statement(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if a scope whose every hash matches reads a row in full."""
    counted = _Counted(conn)
    changed = _changed(counted, _held(conn, "PA"))
    assert (changed.rows, changed.gone_keys, len(counted.statements)) == ([], [], 1)


def test_the_scope_s_filters_bound_both_phases(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if ``where=`` is dropped from either phase: a held key outside it would read as changed or gone."""
    held = {key: h for key, h in _held(conn, "PA").items() if key[1] >= 30}
    conn.execute("UPDATE results SET votes = 0")
    changed = _changed(InlineDuckDB(conn), held, where=[Fragment('t."geo" >= $1', (30,))])
    assert sorted(row["geo"] for row in changed.rows) == [geo for geo in range(30, 60) if geo % 3 == 0]
    assert changed.gone_keys == []


def test_phase_one_pages_by_the_key(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if phase 1 reads the scope in one statement past its page, or loses a key at a page's edge."""
    counted = _Counted(conn)
    changed = _changed(counted, {}, page=7)
    assert sorted(row["geo"] for row in changed.rows) == list(range(0, 60, 3))
    assert sum(" LIMIT 8" in statement for statement in counted.statements) == 3


class _Warehouse:
    """a Redshift reader's double: phase 1 answers two keys' hashes, phase 2 one row; every statement kept."""

    binds_native_arrays = False
    sql_dialect = Dialect.REDSHIFT

    def __init__(self) -> None:
        self.asked: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        self.asked.append((query, params))
        if " LIMIT " in query:
            return [
                {"state": "PA", "geo": 3, ROW_HASH_COLUMN: "a" * 32},
                {"state": "PA", "geo": 6, ROW_HASH_COLUMN: "b" * 32},
            ]
        return [{"state": "PA", "geo": 6, "name": "n6", ROW_HASH_COLUMN: "b" * 32}]


def test_a_warehouse_reads_its_hash_in_its_own_spelling_and_lists_its_changed_keys() -> None:
    """Flips if a Redshift reader's hash is spelled other than Redshift's (strftime is DuckDB's), its phase 2 binds the
    keys as arrays (it has none), or a key held with no hash (a row stored before hashes) is not read again."""
    warehouse = _Warehouse()
    changed = run_inline(
        read_changed(
            warehouse,
            "results",
            key=["state", Sort("geo", cast="bigint")],
            columns=["state", "geo", "name"],
            held={("PA", 3): "a" * 32, ("PA", 6): None},
            hash_columns=_HASHED,
            by={"state": "PA"},
        )
    )
    assert [row["geo"] for row in changed.rows] == [6] and changed.gone_keys == []
    (scope, _), (keyed, params) = warehouse.asked
    assert row_hash_sql(_HASHED, Dialect.REDSHIFT) in scope and "strftime" not in scope
    # a composite key is one scalar IN of its length-prefixed canonical text, never a tuple list (Redshift plans a
    # tuple list key by key: 4.4 s for 528 keys against 0.11 s)
    assert "unnest" not in keyed and "::text[]" not in keyed and "(($" not in keyed
    assert keyed.count(" IN (") == 1 and "IN ($1)" in keyed
    assert params[0] == "2:PA1:6" and 6 not in params


def test_the_dialect_is_the_reader_s_own() -> None:
    """Flips if a reader's named dialect is overridden, an in-process DuckDB is not DuckDB's, or a reader naming an
    engine no hash is spelled for is taken."""

    class _Named:
        sql_dialect = "snowflake"

    assert run_inline(dialect_of(_Warehouse())) is Dialect.REDSHIFT
    assert run_inline(dialect_of(InlineDuckDB(duckdb.connect()))) is Dialect.DUCKDB
    with pytest.raises(ValueError, match="snowflake"):
        run_inline(dialect_of(_Named()))


def test_the_rows_after_applying_the_changes_are_a_full_read_s(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if what a follower holds after applying read_changed's rows and gone keys to its stale copy differs
    from a plain full read of the scope, over empty, one, many, NULL and tied seeds and both tenants."""
    conn.execute(
        "CREATE TABLE seeded (tenant VARCHAR, id BIGINT, name VARCHAR, votes BIGINT, PRIMARY KEY (tenant, id))"
    )

    def row(seed: Seeded) -> dict[str, Any]:
        return {
            "tenant": f"t{seed.tenant}",
            "id": seed.index,
            "name": None if seed.null else f"n{seed.tie}",
            "votes": seed.tie,
        }

    hashed = (HashColumn("name"), HashColumn("votes", HashKind.INTEGER))
    columns = ["tenant", "id", "name", "votes"]

    async def follow(db: Any) -> Sequence[Mapping[str, Any]]:
        # the follower's stale copy: every row, a third of them held under a stale hash, and one key it holds that
        # the scope no longer does
        copy = await read_keyed(
            db,
            "seeded",
            keys=KeyBatch(columns=("tenant",), keys=[["t0"]]),
            columns=[*columns, row_hash_selected(hashed, Dialect.DUCKDB)],
        )
        held = {("t0", found["id"]): ("0" * 32 if found["id"] % 3 == 0 else found[ROW_HASH_COLUMN]) for found in copy}
        held[("t0", 10_000)] = "f" * 32
        rows = {("t0", found["id"]): found for found in copy}
        rows[("t0", 10_000)] = {"tenant": "t0", "id": 10_000, "name": "gone", "votes": 0}
        changed = await read_changed(
            db,
            "seeded",
            key=["tenant", Sort("id", cast="bigint")],
            columns=columns,
            held=held,
            hash_columns=hashed,
            by={"tenant": "t0"},
            page=5,
        )
        assert ("t0", 10_000) in changed.gone_keys
        for gone in changed.gone_keys:
            del rows[gone]
        rows.update({("t0", found["id"]): found for found in changed.rows})
        return list(rows.values())

    run_inline(
        assert_same_results(
            InlineDuckDB(conn),
            table="seeded",
            row=row,
            old_sql="SELECT tenant, id, name, votes FROM seeded WHERE tenant = $1",
            params=["t0"],
            helper=follow,
            columns=columns,
            ordered=False,
        )
    )


#: a wide row's text columns: with the key, 77 columns of about 2.4 KB of JSON, as reports' candidate rows are
_WIDE = tuple(f"c{index:02d}" for index in range(75))


def test_a_large_scope_of_wide_rows_with_few_changes_is_a_few_statements_and_a_few_percent_of_the_bytes() -> None:
    """Flips if 124,000 wide rows in scope with 3,000 changed take more than phase 1's three pages and phase 2's
    three key batches, or carry more than 10% of a full read's bytes (every column of every row)."""
    db = duckdb.connect()
    db.execute(
        f"CREATE TABLE wide (state VARCHAR, geo BIGINT, {', '.join(f'{c} VARCHAR' for c in _WIDE)}, "
        "PRIMARY KEY (state, geo))"
    )
    values = ", ".join(f"'{c}-' || lpad(CAST(i AS VARCHAR), 24, '0')" for c in _WIDE)
    db.execute(f"INSERT INTO wide SELECT 'PA', i, {values} FROM range(124000) r(i)")
    hashed = [HashColumn(c) for c in _WIDE]
    held = dict(
        (
            (("PA", geo), h)
            for geo, h in db.execute(
                f"SELECT geo, {row_hash_sql(hashed, Dialect.DUCKDB)} FROM wide AS t WHERE state = 'PA'"
            ).fetchall()
        )
    )
    db.execute("UPDATE wide SET c40 = 'moved' WHERE geo < 3000")
    counted = _Counted(db)
    changed = run_inline(
        read_changed(
            counted,
            "wide",
            key=["state", Sort("geo", cast="bigint")],
            columns=["state", "geo", *_WIDE],
            held=held,
            hash_columns=hashed,
            by={"state": "PA"},
        )
    )
    assert len(changed.rows) == 3000 and changed.gone_keys == []
    assert len(counted.statements) == 6, [statement[:80] for statement in counted.statements]
    (full,) = db.execute("SELECT sum(strlen(CAST(to_json(w) AS VARCHAR))) FROM wide w").fetchone() or (0,)
    print(f"read_changed bytes {counted.bytes:,} of a full read's {full:,}: {counted.bytes / full:.1%}")
    assert full / 124000 > 2300
    assert counted.bytes <= 0.10 * full, (counted.bytes, full)
    db.close()


def test_a_key_value_s_canonical_text_is_the_same_held_as_text_or_answered_typed() -> None:
    """Flips if a key value held in one form (text, a zoned time) and answered in another (an integer, a naive time)
    give different texts, or a value that is no value of its kind is taken."""
    assert key_text("7001", HashKind.INTEGER) == key_text(7001, HashKind.INTEGER) == "7001"
    naive = datetime(2026, 11, 3, 22, 30)  # noqa: DTZ001 - the warehouse's naive time
    for held in (
        "2026-11-03 22:30:00",
        "2026-11-03T22:30:00+00:00",
        "2026-11-03 17:30:00-05:00",
        datetime(2026, 11, 3, 17, 30, tzinfo=timezone(timedelta(hours=-5))),
    ):
        assert key_text(held, HashKind.TIMESTAMP) == key_text(naive, HashKind.TIMESTAMP) == "2026-11-03 22:30:00.000000"
    assert key_text("2024-11-05", HashKind.DATE) == key_text(date(2024, 11, 5), HashKind.DATE) == "2024-11-05"
    assert key_text("true", HashKind.BOOLEAN) == key_text(True, HashKind.BOOLEAN) == "t"
    assert key_text("1.5", HashKind.NUMERIC, 2) == key_text(Decimal("1.50"), HashKind.NUMERIC, 2) == "1.50"
    assert key_text(None, HashKind.INTEGER) is None
    for value, kind in (
        ("x", HashKind.INTEGER),
        (1.5, HashKind.INTEGER),
        ("maybe", HashKind.BOOLEAN),
        (naive, HashKind.DATE),
        ("soon", HashKind.TIMESTAMP),
    ):
        with pytest.raises(ValueError):
            key_text(value, kind)


@pytest.fixture
def typed() -> Iterator[duckdb.DuckDBPyConnection]:
    """a warehouse table keyed by an integer id and a time (no zone), holding them typed."""
    db = duckdb.connect()
    db.execute(
        "CREATE TABLE typed (state VARCHAR, cid INTEGER, stamp TIMESTAMP, name VARCHAR, PRIMARY KEY (state, cid, stamp))"
    )
    db.execute(
        "INSERT INTO typed SELECT 'PA', 7000 + i, TIMESTAMP '2026-11-03 22:30:00' + to_seconds(i), 'n' || i "
        "FROM range(6) r(i)"
    )
    yield db
    db.close()


_TYPED_HASH = (
    HashColumn("cid", HashKind.INTEGER),
    HashColumn("stamp", HashKind.TIMESTAMP),
    HashColumn("name"),
)


def _held_as_text(db: duckdb.DuckDBPyConnection) -> dict[tuple[Any, ...], str]:
    """each row's key as a follower holds it (its own text: the id's digits, the time zoned in UTC) onto its hash."""
    sql = f"SELECT state, cid, stamp, {row_hash_sql(_TYPED_HASH, Dialect.DUCKDB)} FROM typed AS t"
    return {
        (state, str(cid), f"{stamp.isoformat(sep=' ')}+00:00"): h for state, cid, stamp, h in db.execute(sql).fetchall()
    }


def _typed_changed(db: Any, held: Mapping[tuple[Any, ...], str | None], **options: Any) -> ChangedRows:
    return run_inline(
        read_changed(
            db,
            "typed",
            key=["state", "cid", "stamp"],
            columns=["state", "cid", "stamp", "name"],
            held=held,
            hash_columns=_TYPED_HASH,
            by={"state": "PA"},
            **options,
        )
    )


def test_a_typed_key_held_as_text_reads_no_false_change_and_no_false_gone(typed: duckdb.DuckDBPyConnection) -> None:
    """Flips if a key held as text (an integer id's digits, a zoned time) is compared with the warehouse's typed
    answer as it is: every row would read as changed and every held key as gone."""
    held = _held_as_text(typed)
    counted = _Counted(typed)
    changed = _typed_changed(counted, held)
    assert (changed.rows, changed.gone_keys, len(counted.statements)) == ([], [], 1)


def test_a_typed_key_s_changed_row_is_read_and_its_gone_key_named_as_held(typed: duckdb.DuckDBPyConnection) -> None:
    """Flips if a changed row under a typed key is missed or another read with it, a row that left is not named
    gone in the form it is held in, or phase 2 binds the typed key as text (an integer = text comparison)."""
    held = _held_as_text(typed)
    typed.execute("UPDATE typed SET name = 'moved' WHERE cid = 7002")
    typed.execute("DELETE FROM typed WHERE cid = 7004")
    counted = _Counted(typed)
    changed = _typed_changed(counted, held, page=2)
    assert [(row["cid"], row["name"]) for row in changed.rows] == [(7002, "moved")]
    assert changed.gone_keys == [("PA", "7004", "2026-11-03 22:30:04+00:00")]
    keyed = counted.statements[-1]
    assert "::text[]::bigint[]" in keyed and "::text[]::timestamp[]" in keyed, keyed
    assert all("::text::bigint" in statement for statement in counted.statements[1:-1]), "pages cast the cursor"


def test_a_key_the_hash_does_not_cover_is_typed_by_key_kinds(typed: duckdb.DuckDBPyConnection) -> None:
    """Flips if ``key_kinds`` does not type a key column the hash leaves out."""
    hashed = (HashColumn("name"),)
    sql = f"SELECT state, cid, stamp, {row_hash_sql(hashed, Dialect.DUCKDB)} FROM typed AS t"
    held = {(s, str(c), f"{a.isoformat(sep=' ')}+00:00"): h for s, c, a, h in typed.execute(sql).fetchall()}
    changed = run_inline(
        read_changed(
            InlineDuckDB(typed),
            "typed",
            key=["state", "cid", "stamp"],
            columns=["state", "cid", "stamp", "name"],
            held=held,
            hash_columns=hashed,
            by={"state": "PA"},
            key_kinds=[HashColumn("cid", HashKind.INTEGER), HashColumn("stamp", HashKind.TIMESTAMP)],
        )
    )
    assert (changed.rows, changed.gone_keys) == ([], [])


# --- phase 0: a group's hash (read_changed(group=...)) ---------------------------------------------------------------

_GROUPED_HASHED = (HashColumn("name"), HashColumn("votes", HashKind.INTEGER))
_GROUPED_COLUMNS = ["state", "county", "id", "name", "votes"]


@pytest.fixture
def grouped() -> Iterator[duckdb.DuckDBPyConnection]:
    """PA's six counties of ten rows each (county c0 .. c5, ids 0 .. 59), and OH's, outside the scope."""
    db = duckdb.connect()
    db.execute(
        "CREATE TABLE grouped (state VARCHAR, county VARCHAR, id BIGINT, name VARCHAR, votes BIGINT, "
        "PRIMARY KEY (state, county, id))"
    )
    db.execute(
        "INSERT INTO grouped SELECT s, 'c' || (i // 10), i, 'n' || i, i * 7 FROM range(60) r(i), "
        "(VALUES ('PA'), ('OH')) v(s)"
    )
    yield db
    db.close()


def _grouped_held(db: duckdb.DuckDBPyConnection, state: str = "PA") -> dict[tuple[Any, ...], str | None]:
    sql = (
        f"SELECT state, county, id, {row_hash_sql(_GROUPED_HASHED, Dialect.DUCKDB)} FROM grouped AS t WHERE state = $1"
    )
    return {(row[0], row[1], row[2]): row[3] for row in db.execute(sql, [state]).fetchall()}


def _grouped_changed(db: Any, held: Mapping[tuple[Any, ...], str | None], **options: Any) -> ChangedRows:
    return run_inline(
        read_changed(
            db,
            "grouped",
            key=["state", "county", Sort("id", cast="bigint")],
            columns=_GROUPED_COLUMNS,
            held=held,
            hash_columns=_GROUPED_HASHED,
            by={"state": "PA"},
            **({"group": "county"} | options),
        )
    )


def test_an_unchanged_scope_by_group_is_one_statement_of_one_row_a_group(grouped: duckdb.DuckDBPyConnection) -> None:
    """Flips if a scope whose every group hash matches reads a key's hash or a full row: one statement, a row a
    group. The held side's group hash is computed from the stored row hashes, the scope's in SQL: any difference
    between the two (a lane's slice, its sum, the modulus) reads every group as moved. The held rows in any order."""
    held = _grouped_held(grouped)
    for order in (held, dict(reversed(list(held.items())))):
        counted = _Counted(grouped)
        changed = _grouped_changed(counted, order)
        assert (changed.rows, changed.gone_keys, changed.capped) == ([], [], False)
        assert len(counted.statements) == 1 and "GROUP BY" in counted.statements[0]


def test_only_the_moved_groups_keys_are_read_and_only_the_changed_rows_in_full(
    grouped: duckdb.DuckDBPyConnection,
) -> None:
    """Flips if phase 1 reads a key of a group whose hash matches, or phase 2 a row whose hash matches; a changed, an
    added and a removed row are each found, and a held group the scope no longer has is gone whole."""
    held = _grouped_held(grouped)
    held[("PA", "c9", 900)] = "a" * 32  # a held group the warehouse no longer has
    grouped.execute("UPDATE grouped SET votes = -1 WHERE state = 'PA' AND id = 3")  # c0: one row changed
    grouped.execute("INSERT INTO grouped VALUES ('PA', 'c1', 1000, 'new', 1)")  # c1: a row added
    grouped.execute("DELETE FROM grouped WHERE state = 'PA' AND id = 25")  # c2: a row removed
    grouped.execute("INSERT INTO grouped VALUES ('PA', 'c7', 7000, 'new county', 1)")  # a group not held
    grouped.execute("UPDATE grouped SET votes = -1 WHERE state = 'OH'")  # outside the scope
    counted = _Counted(grouped)
    changed = _grouped_changed(counted, held)
    assert sorted(row["id"] for row in changed.rows) == [3, 1000, 7000]
    assert sorted(changed.gone_keys) == [("PA", "c2", 25), ("PA", "c9", 900)]
    assert sorted(key[2] for key in changed.changed_keys) == [3, 1000, 7000]
    phase_one = [
        statement for statement in counted.statements if " LIMIT " in statement and "GROUP BY" not in statement
    ]
    assert len(counted.statements) == 3 and len(phase_one) == 1
    # phase 1 named only the four moved groups: c0, c1, c2 and c7 (c3, c4, c5 matched; c9 is gone without a read)
    assert phase_one[0].count("$") - counted.statements[0].count("$") >= 4


def test_past_full_rows_at_most_the_changed_keys_are_named_and_no_full_row_is_read(
    grouped: duckdb.DuckDBPyConnection,
) -> None:
    """Flips if a move past the cap reads full rows, or names the moved keys wrong: broad is judged on keys whose
    hash moved, never on what the scope names."""
    held = _grouped_held(grouped)
    grouped.execute("UPDATE grouped SET votes = -1 WHERE state = 'PA' AND id < 15")
    counted = _Counted(grouped)
    capped = _grouped_changed(counted, held, full_rows_at_most=14)
    assert capped.capped and capped.rows == [] and capped.gone_keys == []
    assert sorted(key[2] for key in capped.changed_keys) == list(range(15))
    assert len(counted.statements) == 2, "a capped read reads no full row"
    under = _grouped_changed(InlineDuckDB(grouped), held, full_rows_at_most=15)
    assert not under.capped and sorted(row["id"] for row in under.rows) == list(range(15))
    with pytest.raises(ValueError, match="key column"):
        _grouped_changed(InlineDuckDB(grouped), held, group="name")


def test_past_group_rows_at_most_the_moved_groups_are_named_and_no_key_is_read(
    grouped: duckdb.DuckDBPyConnection,
) -> None:
    """Flips if a move whose moved groups hold more rows than the cap reads a key's hash or a full row (phase 1 or
    2), or names the moved groups wrong: broad is judged on phase 0 alone, on the rows of the groups whose hash moved,
    and a held group the scope no longer answers is named too."""
    held = _grouped_held(grouped)
    grouped.execute("UPDATE grouped SET votes = -1 WHERE state = 'PA' AND id IN (1, 11)")  # c0 and c1 moved
    held[("PA", "c9", 900)] = held[("PA", "c0", 0)]  # c9: held, answered no more
    counted = _Counted(grouped)
    capped = _grouped_changed(counted, held, group_rows_at_most=19)
    assert capped.capped and capped.rows == [] and capped.changed_keys == []
    assert sorted(capped.moved_groups) == ["c0", "c1", "c9"] and capped.moved_group_rows == 20
    assert capped.gone_keys == [("PA", "c9", 900)]
    assert len(counted.statements) == 1, "a read capped on phase 0 reads no key's hash and no full row"
    under = _grouped_changed(InlineDuckDB(grouped), held, group_rows_at_most=20)
    assert not under.capped and sorted(row["id"] for row in under.rows) == [1, 11]
    assert sorted(under.moved_groups) == ["c0", "c1", "c9"] and under.moved_group_rows == 20
    with pytest.raises(ValueError, match="group_rows_at_most"):
        _grouped_changed(InlineDuckDB(grouped), held, group=None, group_rows_at_most=5)


def test_a_group_holding_a_row_stored_with_no_hash_is_read_again(grouped: duckdb.DuckDBPyConnection) -> None:
    """Flips if a group with a row held under no hash (stored before hashes) passes phase 0 as unchanged."""
    held = _grouped_held(grouped)
    held[("PA", "c4", 44)] = None
    changed = _grouped_changed(InlineDuckDB(grouped), held)
    assert [row["id"] for row in changed.rows] == [44]


def test_phase_zero_pages_by_the_group(grouped: duckdb.DuckDBPyConnection) -> None:
    """Flips if phase 0 loses a group at a page's edge."""
    held = _grouped_held(grouped)
    grouped.execute("UPDATE grouped SET votes = -1 WHERE state = 'PA' AND id IN (5, 55)")
    # a transport answering 3 rows a statement: phase 0 asks 2 groups a page
    counted = _Counted(grouped, rows_per_statement=3)
    changed = _grouped_changed(counted, held)
    assert sorted(row["id"] for row in changed.rows) == [5, 55]
    assert sum("GROUP BY" in statement for statement in counted.statements) == 4


# --- phase 0 for many scopes at once (group_hashes, read_changed(groups=...)) --------------------------------------


def _scoped_changed(db: Any, held: Mapping[tuple[Any, ...], str | None], state: str, **options: Any) -> ChangedRows:
    return run_inline(
        read_changed(
            db,
            "grouped",
            key=["state", "county", Sort("id", cast="bigint")],
            columns=_GROUPED_COLUMNS,
            held=held,
            hash_columns=_GROUPED_HASHED,
            by={"state": state},
            **options,
        )
    )


def _scoped_hashes(db: Any, scopes: Sequence[str], **options: Any) -> dict[Any, dict[Any, Any]]:
    return run_inline(
        group_hashes(
            db, "grouped", scope="state", scopes=scopes, group="county", hash_columns=_GROUPED_HASHED, **options
        )
    )


def test_every_scope_s_group_hashes_are_one_statement_and_each_slice_is_its_own_phase_zero(
    grouped: duckdb.DuckDBPyConnection,
) -> None:
    """Flips if group_hashes reads a statement per scope, or a scope's slice differs from the phase 0 read_changed
    reads of that scope alone: handed the slice, an unchanged scope reads no statement, and a moved one reads only
    its moved groups' keys and changed rows, finding what a read with its own phase 0 finds."""
    grouped.execute("UPDATE grouped SET votes = -1 WHERE state = 'OH' AND id = 12")
    counted = _Counted(grouped)
    where = [Fragment('t."county" IN ($1, $2, $3)', ("c0", "c1", "c5"))]
    sliced = _scoped_hashes(counted, ["PA", "OH", "WV"], where=where)
    assert len(counted.statements) == 1 and "GROUP BY" in counted.statements[0]
    assert sorted(sliced) == ["OH", "PA", "WV"] and sliced["WV"] == {}
    assert sorted(sliced["PA"]) == ["c0", "c1", "c5"]
    for state in ("PA", "OH"):
        held = {key: hashed for key, hashed in _grouped_held(grouped, "PA").items() if key[1] in {"c0", "c1", "c5"}}
        held = {(state, *key[1:]): hashed for key, hashed in held.items()}  # OH holds what PA holds: id 12 moved
        own = _scoped_changed(InlineDuckDB(grouped), held, state, group="county", where=where)
        given = _Counted(grouped)
        handed = _scoped_changed(given, held, state, group="county", where=where, groups=sliced[state])
        assert (handed.rows, sorted(handed.gone_keys), handed.changed_keys) == (
            own.rows,
            sorted(own.gone_keys),
            own.changed_keys,
        )
        assert not any("GROUP BY" in statement for statement in given.statements)
        assert len(given.statements) == (0 if state == "PA" else 2)
    assert [row["id"] for row in handed.rows] == [12]
    # a scope with no row answers no group: every held key of it is gone, read no further
    gone = _scoped_changed(
        InlineDuckDB(grouped), {("WV", "c0", 1): "a" * 32}, "WV", group="county", groups=sliced["WV"]
    )
    assert gone.gone_keys == [("WV", "c0", 1)] and gone.rows == []


def test_group_hashes_page_by_scope_then_group_across_null_groups() -> None:
    """Flips if a page's edge (inside a scope, between two scopes, at a NULL group) loses or repeats a group."""
    db = duckdb.connect()
    db.execute("CREATE TABLE grouped (state VARCHAR, county VARCHAR, id BIGINT, name VARCHAR, votes BIGINT)")
    db.execute(
        "INSERT INTO grouped SELECT s, CASE WHEN i % 4 = 0 THEN NULL ELSE 'c' || (i % 4) END, i, 'n' || i, i "
        "FROM range(12) r(i), (VALUES ('OH'), ('PA'), ('WV')) v(s)"
    )
    # a transport answering 3 rows a statement: 2 groups a page; the inline connection states no cap (10,000 a page)
    counted = _Counted(db, rows_per_statement=3)
    paged = _scoped_hashes(counted, ["WV", "OH", "PA"])
    whole = _scoped_hashes(InlineDuckDB(db), ["WV", "OH", "PA"])
    assert paged == whole
    assert {state: sorted(groups, key=str) for state, groups in paged.items()} == dict.fromkeys(
        ("WV", "OH", "PA"), [None, "c1", "c2", "c3"]
    )
    assert len(counted.statements) == 7  # 12 groups, 2 a page, and the empty page that ends it
    db.close()


def test_group_hashes_need_a_scope_apart_from_the_group_and_read_nothing_for_no_scope(
    grouped: duckdb.DuckDBPyConnection,
) -> None:
    """Flips if no scope costs a statement, or a scope the same as the group, a NULL scope or groups= with no group
    is taken."""
    counted = _Counted(grouped)
    assert _scoped_hashes(counted, []) == {} and counted.statements == []
    with pytest.raises(ValueError, match="both"):
        run_inline(
            group_hashes(
                grouped, "grouped", scope="county", scopes=["c0"], group="county", hash_columns=_GROUPED_HASHED
            )
        )
    with pytest.raises(ValueError, match="NULL"):
        _scoped_hashes(InlineDuckDB(grouped), ["PA", None])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="group column"):
        _scoped_changed(InlineDuckDB(grouped), {}, "PA", groups={})


def test_the_rows_after_applying_a_grouped_read_are_a_full_read_s(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if what a follower holds after applying read_changed(group=...) (phases 0, 1 and 2) to its stale copy
    differs from a plain full read of the scope, over the harness's seeds and both tenants: a group with one row
    changed, one with a row added, one with a row removed, and a held group gone."""
    conn.execute(
        "CREATE TABLE seeded_groups (tenant VARCHAR, grp BIGINT, id BIGINT, name VARCHAR, votes BIGINT, "
        "PRIMARY KEY (tenant, grp, id))"
    )
    run_inline(assert_same_results(InlineDuckDB(conn), **grouped_same_results(Dialect.DUCKDB)))


def grouped_same_results(dialect: Dialect) -> dict[str, Any]:
    """assert_same_results' arguments for a grouped read: a stale copy with every kind of group move."""
    hashed = (HashColumn("name"), HashColumn("votes", HashKind.INTEGER))
    columns = ["tenant", "grp", "id", "name", "votes"]

    def row(seed: Seeded) -> dict[str, Any]:
        return {
            "tenant": f"t{seed.tenant}",
            "grp": seed.index % 4,
            "id": seed.index,
            "name": None if seed.null else f"n{seed.tie}",
            "votes": seed.tie,
        }

    async def follow(db: Any) -> Sequence[Mapping[str, Any]]:
        copy = await read_keyed(
            db,
            "seeded_groups",
            keys=KeyBatch(columns=("tenant",), keys=[["t0"]]),
            columns=[*columns, row_hash_selected(hashed, dialect)],
        )
        rows = {("t0", found["grp"], found["id"]): dict(found) for found in copy}
        held: dict[tuple[Any, ...], str | None] = {key: found[ROW_HASH_COLUMN] for key, found in rows.items()}
        ordered = sorted(rows)
        if ordered:
            # group of the first row: one row held stale (changed)
            held[ordered[0]] = "0" * 32
        if len(ordered) > 1:
            # one row the copy lacks (added since)
            del held[ordered[1]], rows[ordered[1]]
        # a row the copy holds that the scope no longer has (removed), in a group the scope still has
        removed = ("t0", ordered[-1][1] if ordered else 0, 10_000)
        held[removed] = "f" * 32
        rows[removed] = {"tenant": "t0", "grp": removed[1], "id": 10_000, "name": "gone", "votes": 0}
        # a whole group the scope no longer has
        held[("t0", 99, 20_000)] = "e" * 32
        rows[("t0", 99, 20_000)] = {"tenant": "t0", "grp": 99, "id": 20_000, "name": "gone", "votes": 0}
        changed = await read_changed(
            db,
            "seeded_groups",
            key=["tenant", Sort("grp", cast="bigint"), Sort("id", cast="bigint")],
            columns=columns,
            held=held,
            hash_columns=hashed,
            by={"tenant": "t0"},
            group="grp",
            page=5,
        )
        assert removed in changed.gone_keys and ("t0", 99, 20_000) in changed.gone_keys
        for gone in changed.gone_keys:
            del rows[gone]
        rows.update({("t0", found["grp"], found["id"]): dict(found) for found in changed.rows})
        return [{c: found[c] for c in columns} for found in rows.values()]

    return {
        "table": "seeded_groups",
        "row": row,
        "old_sql": "SELECT tenant, grp, id, name, votes FROM seeded_groups WHERE tenant = $1",
        "params": ["t0"],
        "helper": follow,
        "columns": columns,
        "ordered": False,
    }


# --- the hash's spelling: the md5's 128 bits as unpadded base64, a held hex hash still matching -----------------------


def _md5_base64(text: str) -> str:
    return base64.b64encode(hashlib.md5(text.encode()).digest()).decode().rstrip("=")  # noqa: S324 - a fingerprint


def test_every_dialect_answers_the_md5_s_128_bits_as_unpadded_base64(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if a dialect's hash is other than the unpadded base64 of the md5 of the row's canonical text (a cut
    hash, a padded one, hex on the wire), or Redshift's is spelled other than the form checked live against Python
    (``TO_VARCHAR`` refuses there)."""
    for dialect in Dialect:
        hexed = row_hash_sql(_HASHED, dialect, encoding=HashEncoding.HEX)
        spelled = row_hash_sql(_HASHED, dialect)
        if dialect is Dialect.REDSHIFT:
            assert spelled == f"RTRIM(FROM_VARBYTE(FROM_HEX({hexed}), 'base64'), '=')"
        elif dialect is Dialect.DUCKDB:
            assert spelled == f"rtrim(to_base64(unhex({hexed})), '=')"
        else:
            assert spelled == f"rtrim(encode(decode({hexed}, 'hex'), 'base64'), '=')"
    text = row_hash_sql(_HASHED, Dialect.DUCKDB, encoding=HashEncoding.HEX).removeprefix("md5(")[:-1]
    answered = conn.execute(
        f"SELECT {text}, {row_hash_sql(_HASHED, Dialect.DUCKDB)} FROM results AS t ORDER BY geo"
    ).fetchall()
    assert len(answered) == 60
    assert all(hashed == _md5_base64(canonical) for canonical, hashed in answered)


def _hex_held(held: Mapping[tuple[Any, ...], str | None]) -> dict[tuple[Any, ...], str | None]:
    return {key: None if hashed is None else base64.b64decode(hashed + "==").hex() for key, hashed in held.items()}


def test_a_hash_held_as_hex_matches_its_base64_and_reads_nothing_again(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if a hash stored as hex before the respelling (no stored hash is rewritten in place) reads as moved
    against the base64 the scope answers, alone or mixed with hashes stored since: every held row would be read
    again in full on the first read after the upgrade. A changed row still reads, stamped with its base64."""
    held = _held(conn, "PA")
    hexed = _hex_held(held)
    mixed = {key: hexed[key] if key[1] % 2 else hashed for key, hashed in held.items()}
    for holding in (hexed, mixed):
        counted = _Counted(conn)
        changed = _changed(counted, holding)
        assert (changed.rows, changed.gone_keys, len(counted.statements)) == ([], [], 1)
    conn.execute("UPDATE results SET votes = -1 WHERE geo IN (3, 6)")
    changed = _changed(InlineDuckDB(conn), mixed)
    assert sorted(row["geo"] for row in changed.rows) == [3, 6]
    assert all(len(row[ROW_HASH_COLUMN]) == 22 for row in changed.rows)


def test_a_group_held_as_hex_matches_the_base64_group_hash_phase_zero_answers(
    grouped: duckdb.DuckDBPyConnection,
) -> None:
    """Flips if phase 0 answers a group's hash other than as one 22-character base64 text of its four lanes (the
    lanes as numbers, padding), or if the group hash of held hex hashes, or of hex and base64 mixed, differs from it:
    every unchanged group would read as moved after the upgrade."""
    held = _grouped_held(grouped)
    hexed = _hex_held(held)
    mixed = {key: hexed[key] if key[2] % 3 else hashed for key, hashed in held.items()}
    for holding in (held, hexed, mixed):
        counted = _Counted(grouped)
        changed = _grouped_changed(counted, holding)
        assert (changed.rows, changed.gone_keys, len(counted.statements)) == ([], [], 1)
    replies: list[list[dict[str, Any]]] = []

    class _Kept(_Counted):
        async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
            rows = await super().fetch(query, *params)
            replies.append(rows)
            return rows

    _grouped_changed(_Kept(grouped), held)
    [rows] = replies
    assert len(rows) == 6
    assert all(set(row) == {"group_value", "group_rows", "group_hash"} for row in rows)
    assert all(len(row["group_hash"]) == 22 and "=" not in row["group_hash"] for row in rows)


def test_a_held_text_that_is_no_hash_in_either_spelling_is_read_again(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if a held text that spells no 16 bytes (cut, padded, not base64, not hex) matches an answered hash or
    raises: its row is read again, as a row stored with no hash is."""
    held = _held(conn, "PA")
    first, second, third, fourth = sorted(held)[:4]
    held[first] = held[first] + "=="
    held[second] = held[second][:21]
    held[third] = "!" * 22
    held[fourth] = "z" * 32
    changed = _changed(InlineDuckDB(conn), held)
    assert sorted(row["geo"] for row in changed.rows) == sorted(key[1] for key in (first, second, third, fourth))


#: lane values at and past the edges of [0, 2**32): a lane outside it would keep only LPAD's high digits
LANE_EDGES = (-1, -2, -(2**32) - 3, 0, 2**32 - 1, 2**32, 2**33 + 5, 2**40 + 2**32 + 7)


def phase_zero_lanes(statement: str) -> list[str]:
    """each lane's packing in a phase-0 statement (``LPAD(TO_HEX(...SUM(<slice>)...), 8, '0')``), its ``SUM(...)``
    replaced by ``{}``: the expression a lane value is written through, to evaluate at chosen values."""

    def closing(text: str, opening: int) -> int:
        depth = 0
        for at in range(opening, len(text)):
            depth += {"(": 1, ")": -1}.get(text[at], 0)
            if depth == 0:
                return at
        raise ValueError(f"unbalanced: {text[opening:]}")

    lanes = []
    start = statement.find("LPAD(TO_HEX(")
    while start != -1:
        lane = statement[start : closing(statement, start + len("LPAD")) + 1]
        summed = lane.index("SUM(")
        lanes.append(lane[:summed] + "{}" + lane[closing(lane, summed + len("SUM")) + 1 :])
        start = statement.find("LPAD(TO_HEX(", start + len(lane))
    return lanes


class _Phase0:
    """a reader of ``dialect`` that keeps phase 0's statement and answers no group."""

    binds_native_arrays = False

    def __init__(self, dialect: Dialect) -> None:
        self.sql_dialect = dialect
        self.statements: list[str] = []

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        self.statements.append(query)
        return []


def lane_packings(dialect: Dialect) -> list[str]:
    """the four lane packings of ``dialect``'s phase 0, as :func:`phase_zero_lanes` reads them."""
    reader = _Phase0(dialect)
    run_inline(
        group_hashes(reader, "grouped", scope="state", scopes=["PA"], group="county", hash_columns=_GROUPED_HASHED)
    )
    [statement] = reader.statements
    return phase_zero_lanes(statement)


def test_a_lane_is_its_value_mod_2_32_as_8_hex_digits_at_every_edge() -> None:
    """Flips if a lane value outside [0, 2**32) (negative, 2**32, past it) reaches TO_HEX unreduced: LPAD would cut
    its text from the right, keeping the high digits and dropping the low ones (a lost 32 bits, real collisions)
    while the engines still agreed. Each lane packs ``value mod 2**32`` as 8 hex digits, as Python does."""
    db = duckdb.connect()
    try:
        packings = lane_packings(Dialect.DUCKDB)
        assert len(packings) == 4 and len(set(packings)) == 1
        for value in LANE_EDGES:
            (found,) = db.execute(f"SELECT {packings[0].format(f'CAST({value} AS BIGINT)')}").fetchone() or (None,)
            assert str(found).lower() == f"{value % 2**32:08x}", (value, found)
    finally:
        db.close()
    for dialect in (Dialect.POSTGRES, Dialect.REDSHIFT):
        assert all(f"MOD(MOD({{}}, {2**32}) + {2**32}, {2**32})" in packing for packing in lane_packings(dialect))


#: a warehouse's composite keys of every kind the hash names, two of them texts that would join alike unprefixed
_TEXT_KEYED = (
    "CREATE TABLE keyed (a VARCHAR, b VARCHAR, n BIGINT, d DECIMAL(9, 2), f BOOLEAN, v VARCHAR, "
    "PRIMARY KEY (a, b, n, d, f))"
)


@pytest.fixture
def text_keyed() -> Iterator[duckdb.DuckDBPyConnection]:
    db = duckdb.connect()
    db.execute(_TEXT_KEYED)
    db.executemany(
        "INSERT INTO keyed VALUES (?, ?, ?, ?, ?, ?)",
        [
            ["ab", "c", 1, Decimal("1.50"), True, "one"],
            ["a", "bc", 1, Decimal("1.50"), True, "two"],
            ["1:a", "", 1, Decimal("1.50"), True, "three"],
            ["", "1:a", 1, Decimal("1.50"), True, "four"],
            ["x\x1fy", "z", -3, Decimal("-0.05"), False, "five"],
            ["Peña ✓", "選挙", 10, Decimal("0"), False, "six"],
            ["Peña ✓", "選挙", 11, Decimal("0"), False, "seven"],
        ],
    )
    yield db
    db.close()


_KEY_KINDS = (
    HashColumn("a"),
    HashColumn("b"),
    HashColumn("n", HashKind.INTEGER),
    HashColumn("d", HashKind.NUMERIC, scale=2),
    HashColumn("f", HashKind.BOOLEAN),
)

#: the canonical text of each key column over ``t``, as Redshift's phase 2 spells it (DuckDB runs the same SQL)
_KEY_TEXTS = (
    't."a"',
    't."b"',
    'CAST(t."n" AS VARCHAR)',
    'CAST(CAST(t."d" AS DECIMAL(38, 2)) AS VARCHAR)',
    """CASE WHEN t."f" THEN 't' WHEN NOT t."f" THEN 'f' END""",
)


def _texts(key: Sequence[Any]) -> tuple[str, ...]:
    return tuple(str(key_text(value, kind.kind, kind.scale)) for value, kind in zip(key, _KEY_KINDS, strict=True))


def test_a_key_batch_spelled_as_text_reads_the_rows_the_tuple_list_reads(text_keyed: duckdb.DuckDBPyConnection) -> None:
    """Flips if a text-spelled batch reads a row its keys do not name (``("ab", "c")`` against ``("a", "bc")``, a part
    holding the separator or a length mark), misses one, or binds anything but one text a key."""
    named = [("ab", "c", 1, Decimal("1.5"), True), ("", "1:a", 1, "1.50", "true"), ("x\x1fy", "z", -3, "-0.05", False)]
    named.append(("Peña ✓", "選挙", 10, 0, "f"))
    reader = _Counted(text_keyed)
    by_text = run_inline(
        read_keyed(
            reader,
            "keyed",
            keys=KeyBatch(
                ("a", "b", "n", "d", "f"),
                [list(column) for column in zip(*map(_texts, named), strict=True)],
                as_list=True,
                as_text=_KEY_TEXTS,
            ),
            columns=["a", "b", "n", "v"],
        )
    )
    (statement,) = reader.statements
    assert statement.count("$") == len(named) and "(($" not in statement
    by_tuple = run_inline(
        read_keyed(
            InlineDuckDB(text_keyed),
            "keyed",
            keys=KeyBatch(
                ("a", "b", "n", "d", "f"),
                [
                    ["ab", "", "x\x1fy", "Peña ✓"],
                    ["c", "1:a", "z", "選挙"],
                    [1, 1, -3, 10],
                    [Decimal("1.50"), Decimal("1.50"), Decimal("-0.05"), Decimal("0")],
                    [True, True, False, False],
                ],
                as_list=True,
            ),
            columns=["a", "b", "n", "v"],
        )
    )
    assert sorted(row["v"] for row in by_text) == sorted(row["v"] for row in by_tuple) == ["five", "four", "one", "six"]


def test_a_key_batch_spelled_as_text_is_a_read_s_list_of_texts_one_a_column() -> None:
    """Flips if a text-spelled batch is taken bound as arrays, with a text per column missing, with a value that is no
    text (a NULL part is pinned IS NULL, never spelled), or by a write (its texts are written over ``t``)."""
    with pytest.raises(ValueError, match="as a list"):
        KeyBatch(("a", "b"), [["x"], ["y"]], as_text=('t."a"', 't."b"'))
    with pytest.raises(ValueError, match="each of its 2 columns"):
        KeyBatch(("a", "b"), [["x"], ["y"]], as_list=True, as_text=('t."a"',))
    with pytest.raises(ValueError, match="text"):
        KeyBatch(("a", "b"), [["x"], [None]], as_list=True, as_text=('t."a"', 't."b"'))
    with pytest.raises(ValueError, match="text"):
        KeyBatch(("a", "b"), [["x"], [1]], as_list=True, as_text=('t."a"', 't."b"'))
    db = duckdb.connect()
    db.execute("CREATE TABLE w (a VARCHAR, b VARCHAR, v BIGINT)")
    with pytest.raises(ValueError, match="read"):
        run_inline(
            update_keyed(
                InlineDuckDB(db),
                "w",
                values={"v": 1},
                keys=KeyBatch(("a", "b"), [["x"], ["y"]], as_list=True, as_text=('t."a"', 't."b"')),
            )
        )
    db.close()


class _WideWarehouse(_Warehouse):
    """a Redshift reader's double holding ``keys`` composite keys, every one changed; phase 2 answers one row a key."""

    def __init__(self, keys: int) -> None:
        super().__init__()
        self._keys = [(f"office {at}", "County", "Total", f"{46000 + at}") for at in range(keys)]

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        self.asked.append((query, params))
        columns = ("office", "level", "district", "geo")
        if " LIMIT " in query:
            return [{**dict(zip(columns, key, strict=True)), ROW_HASH_COLUMN: "a" * 32} for key in self._keys]
        return [dict(zip(columns, key, strict=True)) for key in self._keys]


def test_a_warehouse_s_composite_keys_are_one_bind_a_key_in_one_scalar_in() -> None:
    """Flips if a Redshift phase 2 binds a composite key as a tuple of binds (planning grows key by key: 4.4 s of
    5.4 s for 528 keys), or its statement grows past one short bind a key; PostgreSQL's spelling unchanged."""
    keys = 528
    warehouse = _WideWarehouse(keys)
    changed = run_inline(
        read_changed(
            warehouse,
            "geos",
            key=["office", "level", "district", "geo"],
            columns=["office", "level", "district", "geo"],
            held={},
            hash_columns=(HashColumn("office"),),
        )
    )
    assert len(changed.rows) == keys
    (_, (keyed, params)) = warehouse.asked
    assert len(params) == keys and all(isinstance(param, str) for param in params)
    assert keyed.count(" IN (") == 1 and "(($" not in keyed
    # the statement: its select list and the key's text once, then one bind a key
    (head, binds) = keyed.split(" IN (")
    assert len(head) < 600 and len(binds) <= keys * len(", $528")


def test_a_warehouse_s_changed_key_holding_a_null_part_is_pinned_and_the_rest_spelled_as_text() -> None:
    """Flips if a key with a NULL part is spelled into the text (a NULL is no text), or its other parts are not
    read: the NULL part is pinned IS NULL and the rest read by their text."""

    class _Nulls(_Warehouse):
        async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
            self.asked.append((query, params))
            if " LIMIT " in query:
                return [{"a": "x", "b": None, "c": "z", ROW_HASH_COLUMN: "a" * 32}]
            return [{"a": "x", "b": None, "c": "z"}]

    warehouse = _Nulls()
    changed = run_inline(
        read_changed(warehouse, "t3", key=["a", "b", "c"], columns=["a", "b", "c"], held={}, hash_columns=_HASHED[:1])
    )
    assert [{**row, ROW_HASH_COLUMN: None} for row in changed.rows] == [
        {"a": "x", "b": None, "c": "z", ROW_HASH_COLUMN: None}
    ]
    (_, (keyed, params)) = warehouse.asked
    assert 't."b" IS NULL' in keyed and params == ("1:x1:z",)


def test_a_warehouse_s_text_kind_key_of_no_text_type_keeps_the_tuple_list() -> None:
    """Flips if a text-kind key column of a type whose text is no canonical one (a timestamp named only by its Sort)
    is spelled into the key's text: Redshift's text of it would differ from Python's and the row be missed."""
    warehouse = _Warehouse()
    run_inline(
        read_changed(
            warehouse,
            "results",
            key=["state", Sort("geo", cast="timestamp")],
            columns=["state", "geo", "name"],
            held={},
            hash_columns=_HASHED,
            by={"state": "PA"},
        )
    )
    (_, (keyed, _)) = warehouse.asked
    assert '(t."state", t."geo") IN (($1, $2), ($3, $4))' in keyed and "LENGTH" not in keyed


_ARROW_TYPES = {
    "state": pa.string(),
    "geo": pa.int64(),
    "name": pa.string(),
    "votes": pa.int64(),
    "share": pa.decimal128(9, 4),
    "called": pa.bool_(),
    "day": pa.date32(),
    "stamp": pa.timestamp("us"),
}


def test_an_arrow_read_answers_the_rows_and_hashes_the_dict_read_does(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if read_changed given types answers other changed rows, other values or other hashes than its dict read,
    or answers them as Python rows: one table, each row's hash read beside it by the database."""
    held = _held(conn, "PA")
    conn.execute("UPDATE results SET votes = votes + 1 WHERE geo IN (3, 6)")
    conn.execute("DELETE FROM results WHERE geo = 12")
    conn.execute("INSERT INTO results VALUES ('PA', 900, NULL, NULL, NULL, NULL, NULL, NULL)")

    as_dicts = _changed(InlineDuckDB(conn), held)
    as_arrow = _changed(InlineDuckDB(conn), held, types=_ARROW_TYPES)

    assert as_arrow.rows == []
    assert as_arrow.table.schema.names == [*_COLUMNS, ROW_HASH_COLUMN]
    assert sorted(as_arrow.table.to_pylist(), key=lambda row: row["geo"]) == sorted(
        as_dicts.rows, key=lambda row: row["geo"]
    )
    assert (as_arrow.gone_keys, as_arrow.changed_keys) == (as_dicts.gone_keys, as_dicts.changed_keys)


class _CountedArrow(_Counted):
    """:class:`_Counted`, answering Arrow reads too: each statement counted, and its rows' bytes as the JSON reply
    would carry them."""

    async def fetch_arrow(self, query: str, /, *params: Any, types: Mapping[str, Any] | None, **_: Any) -> Any:
        self.statements.append(query)
        table = await self._db.fetch_arrow(query, *params, types=types)
        self.bytes += len(json.dumps(table.to_pylist(), default=str, separators=(",", ":")))
        return table


def _changed_on_a_loop(db: Any, held: Mapping[tuple[Any, ...], str], **options: Any) -> ChangedRows:
    """:func:`_changed` awaited on an event loop, as a pod's read is: an Arrow read stamps its rows' hashes on a thread."""
    return asyncio.run(
        read_changed(
            db,
            "results",
            key=["state", Sort("geo", cast="bigint")],
            columns=list(_COLUMNS),
            held=held,
            hash_columns=_HASHED,
            by={"state": "PA"},
            **options,
        )
    )


def test_an_arrow_read_asks_the_statements_and_reply_bytes_of_the_dict_read(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if read_changed given types selects each changed row's hash again in its full-row read, where the dict
    read stamps the hash phase 1 answered: about 40 reply bytes a row more, which put two of the 2026-11-03 night's
    uploads over the writer before the hash diff (reports tests/pod/test_reply_bytes_night.py)."""
    held = _held(conn, "PA")
    conn.execute("UPDATE results SET votes = votes + 1 WHERE geo IN (3, 6, 9)")
    conn.execute("INSERT INTO results VALUES ('PA', 901, NULL, NULL, NULL, NULL, NULL, NULL)")
    as_dicts, as_arrow = _CountedArrow(conn), _CountedArrow(conn)

    rows = _changed_on_a_loop(as_dicts, held).rows
    table = _changed_on_a_loop(as_arrow, held, types=_ARROW_TYPES).table

    assert as_arrow.statements == as_dicts.statements
    assert as_arrow.bytes == as_dicts.bytes
    assert sorted(table.to_pylist(), key=lambda row: row["geo"]) == sorted(rows, key=lambda row: row["geo"])
    assert table.num_rows == 4 and None not in table.column(ROW_HASH_COLUMN).to_pylist()


async def test_an_arrow_read_driven_inline_on_a_loop_s_thread_does_its_work_there(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """Flips if read_changed given types hands a thread its rows to stamp, or an all-NULL key's rows to make a table,
    while ``run_inline`` drives it: nothing resumes it, so it is refused, with a loop running on the thread (here) as
    with none (the test above). It handed both over once."""
    held = _held(conn, "PA")
    conn.execute("UPDATE results SET votes = votes + 1 WHERE geo = 3")
    changed = _changed(InlineDuckDB(conn), held, types=_ARROW_TYPES)
    assert changed.table.column("geo").to_pylist() == [3]

    conn.execute("CREATE TABLE loose (k VARCHAR, v VARCHAR)")
    conn.execute("INSERT INTO loose VALUES (NULL, 'x')")
    nulled = run_inline(
        read_changed(
            InlineDuckDB(conn),
            "loose",
            key=["k"],
            columns=["k", "v"],
            held={},
            hash_columns=(HashColumn("k"), HashColumn("v")),
            types={"k": pa.string(), "v": pa.string()},
        )
    )
    assert nulled.table.select(["k", "v"]).to_pylist() == [{"k": None, "v": "x"}]


def test_an_arrow_read_of_no_change_is_an_empty_table(conn: duckdb.DuckDBPyConnection) -> None:
    changed = _changed(InlineDuckDB(conn), _held(conn, "PA"), types=_ARROW_TYPES)
    assert (changed.rows, changed.table.num_rows) == ([], 0)
