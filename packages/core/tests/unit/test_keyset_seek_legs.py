"""YugabyteDB's resumed page (``page_statement(..., seek_legs=True)``) answers the rows the one-condition form did.

On YugabyteDB a page past a cursor is a ``UNION ALL`` of legs, each the cursor's tied prefix and one range (``c1 >= $1
AND c1 <= $1 AND c2 < $2``, then ``c1 < $1``), so no condition is left to filter after the index read and the page's
``LIMIT`` reaches storage. Run on an in-process DuckDB here, against the expansion it replaces, at every cursor
position of a table with ties, NULLs in a later sort column and mixed directions; the plan it reads on YugabyteDB is
the conversations listing's plan test (``packages/conversations/tests/integration/test_index_plans.py``).
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any

import duckdb
import pytest

from threetears.interfaces.keyed import AnyOf
from threetears.interfaces.keyed.page import Sort, next_past, page_statement

#: the page size
_LIMIT = 4


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    """rows of two tenants: a timestamp with many ties, a NULLable label, a unique id."""
    db = duckdb.connect()
    db.execute("CREATE TABLE r (tenant INTEGER, stamp TIMESTAMPTZ, label VARCHAR, id INTEGER)")
    db.execute(
        "INSERT INTO r SELECT i % 2, TIMESTAMPTZ '2026-01-01 00:00:00+00' + to_minutes(i % 7), "
        "CASE WHEN i % 3 = 0 THEN NULL ELSE 'l' || (i % 4) END, i FROM range(60) t(i)"
    )
    try:
        yield db
    finally:
        db.close()


_ORDERS: dict[str, Sequence[Sort]] = {
    "stamp desc, id desc": (
        Sort("stamp", cast="timestamptz", descending=True),
        Sort("id", cast="integer", descending=True),
    ),
    "stamp asc, id asc": (Sort("stamp", cast="timestamptz"), Sort("id", cast="integer")),
    "stamp desc, label asc nullable, id asc": (
        Sort("stamp", cast="timestamptz", descending=True),
        Sort("label", cast="text", nullable=True),
        Sort("id", cast="integer"),
    ),
    "label asc nullable, id asc": (Sort("label", cast="text", nullable=True), Sort("id", cast="integer")),
    "label desc nullable, id desc": (
        Sort("label", cast="text", descending=True, nullable=True),
        Sort("id", cast="integer", descending=True),
    ),
    "stamp asc, label desc nullable, id desc": (
        Sort("stamp", cast="timestamptz"),
        Sort("label", cast="text", descending=True, nullable=True),
        Sort("id", cast="integer", descending=True),
    ),
}


def _page(
    conn: duckdb.DuckDBPyConnection, order: Sequence[Sort], past: list[Any] | None, legs: bool
) -> list[tuple[Any, ...]]:
    sql, params = page_statement(
        "r", ["stamp", "label", "id"], {"tenant": 1}, order, _LIMIT + 1, past, False, (), (), None, seek_legs=legs
    )
    return [tuple(row) for row in conn.execute(sql, params).fetchall()]


@pytest.mark.parametrize("name", list(_ORDERS))
def test_every_resumed_page_answers_the_expansion_s_rows(conn: duckdb.DuckDBPyConnection, name: str) -> None:
    """Flips if a page past any row, by legs, answers other rows (or another order) than the expansion."""
    order = _ORDERS[name]
    sql, params = page_statement("r", ["stamp", "label", "id"], {"tenant": 1}, order, 1000, None, False, (), (), None)
    every: list[tuple[Any, ...]] = [tuple(row) for row in conn.execute(sql, params).fetchall()]
    assert len(every) == 30
    for row in every:
        past = next_past(order, dict(zip(("stamp", "label", "id"), row, strict=True)))
        legs, expansion = _page(conn, order, past, True), _page(conn, order, past, False)
        assert legs == expansion, (row, legs, expansion)
        start = every.index(row) + 1
        assert legs == every[start : start + _LIMIT + 1], row


def test_the_legs_are_ranges_with_nothing_left_to_filter() -> None:
    """Flips if a leg carries an ``OR`` (a condition YugabyteDB filters after the index read, which keeps the page's
    ``LIMIT`` from storage) or the page stops being one leg a sort column."""
    order = _ORDERS["stamp desc, id desc"]
    sql, params = page_statement(
        "r",
        ["stamp", "id"],
        {"tenant": 1},
        order,
        9,
        ["2026-01-01 00:03:00+00", "7"],
        False,
        (),
        (),
        None,
        seek_legs=True,
    )
    assert " OR " not in sql, sql
    assert sql.count("UNION ALL") == 1, sql
    assert (
        't."stamp" >= $2::text::timestamptz AND t."stamp" <= $2::text::timestamptz AND t."id" < $3::text::integer'
    ) in sql, sql
    assert 't."stamp" < $2::text::timestamptz' in sql, sql
    assert params == [1, "2026-01-01 00:03:00+00", "7"]


def test_each_leg_asks_only_what_the_legs_before_it_left_short() -> None:
    """Flips if a later leg asks a whole page again (a page past a cursor among many ties of a NULLable lead read
    ties + a page a leg on YugabyteDB, 44 rows for a page of 21 against the bound 43), or the legs stop being read in
    the sort's order."""
    order = _ORDERS["label asc nullable, id asc"]
    sql, _ = page_statement(
        "r", ["label", "id"], {"tenant": 1}, order, 9, ["l2", "7"], False, (), (), None, seek_legs=True
    )
    assert sql.startswith("WITH l0 AS ("), sql
    assert (
        't."label" >= $2::text AND t."label" <= $2::text AND t."id" > $3::text::integer' in sql.split("l1 AS (")[0]
    ), sql
    assert "LIMIT 9 - (SELECT count(*) FROM l0))" in sql, sql
    assert "LIMIT 9 - (SELECT count(*) FROM l0) - (SELECT count(*) FROM l1))" in sql, sql
    assert 't."label" IS NULL' in sql.split("l2 AS (")[1], sql


def test_a_tie_of_the_cursor_is_a_closed_range_not_an_equality() -> None:
    """Flips if a leg states the cursor's tie on an earlier sort column as an equality. ``status = $2`` makes the
    column a constant to the planner, which drops it from the leg's order, so an index that does not hold it (the
    primary key ``(agent_id, conversation_id)``) answers the order too and YugabyteDB walked it, filtering the status:
    27-65 rows read for a page of 9 (test_conv_agent_status, 3tears #86). A closed range (``status >= $2 AND status <=
    $2``) keeps the column in the order, so only an index ordered by the sort serves the leg, every condition its
    range."""
    order = _ORDERS["stamp desc, id desc"]
    sql, _ = page_statement(
        "r",
        ["stamp", "id"],
        {"tenant": 1},
        order,
        9,
        ["2026-01-01 00:03:00+00", "7"],
        False,
        (),
        (),
        None,
        seek_legs=True,
    )
    assert 't."stamp" = $' not in sql, sql
    assert 't."stamp" >= $2::text::timestamptz AND t."stamp" <= $2::text::timestamptz' in sql, sql


def test_a_sort_column_by_pins_to_one_value_has_no_leg() -> None:
    """Flips if a sort column ``by`` pins to one value still gets a leg past the cursor: ``status < $2`` beside the
    pin ``status = $1`` asks no row, yet YugabyteDB read a page's worth for it (19 rows for a page of 9,
    test_conv_agent_status's pinned page, 3tears #87). The pinned column is a constant: it orders nothing."""
    order = _ORDERS["stamp desc, id desc"]
    sql, params = page_statement(
        "r",
        ["stamp", "id"],
        {"tenant": 1, "stamp": "2026-01-01 00:03:00+00"},
        order,
        9,
        ["2026-01-01 00:03:00+00", "7"],
        False,
        (),
        (),
        None,
        seek_legs=True,
    )
    assert "UNION ALL" not in sql and 't."stamp" <' not in sql and 't."stamp" >=' not in sql, sql
    assert 't."id" < $3::text::integer' in sql, sql
    assert params == [1, "2026-01-01 00:03:00+00", "7"], params


def test_a_pinned_sort_column_s_page_answers_the_expansion_s_rows(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if dropping a pinned sort column from the page changes the rows it answers."""
    order = _ORDERS["stamp desc, id desc"]
    every = conn.execute(
        "SELECT stamp, label, id FROM r WHERE tenant = 1 AND stamp = TIMESTAMPTZ '2026-01-01 00:03:00+00' "
        "ORDER BY id DESC"
    ).fetchall()
    stamp = every[0][0]
    for index in range(len(every) - 1):
        sql, params = page_statement(
            "r",
            ["stamp", "label", "id"],
            {"tenant": 1, "stamp": stamp},
            order,
            _LIMIT + 1,
            [str(stamp), str(every[index][2])],
            False,
            (),
            (),
            None,
            seek_legs=True,
        )
        assert [tuple(row) for row in conn.execute(sql, params).fetchall()] == every[index + 1 : index + 2 + _LIMIT]


#: sorts led by the column a read's ``by`` binds to a set of keys (load_for_groups' ``group_id = ANY($1)``)
_KEYED_ORDERS: dict[str, Sequence[Sort]] = {
    "tenant, id": (Sort("tenant", cast="integer"), Sort("id", cast="integer")),
    "tenant, stamp desc, id desc": (
        Sort("tenant", cast="integer"),
        Sort("stamp", cast="timestamptz", descending=True),
        Sort("id", cast="integer", descending=True),
    ),
}

#: both tenants, as a set of keys
_TENANTS = AnyOf([0, 1], cast="integer")


@pytest.mark.parametrize("name", list(_KEYED_ORDERS))
def test_a_tie_of_a_column_by_binds_to_keys_is_an_equality(name: str) -> None:
    """Flips if a leg ties a sort column ``by`` binds to a set of keys by a closed range. YugabyteDB's index for a read
    by a set of keys is led by them as its HASH column, which takes an equality as its condition and never a range:
    ``group_id >= $2 AND group_id <= $2`` left ``(group_id HASH, scope_type)`` unusable, and load_for_groups' second
    page scanned 2,511 of 2,980 role_assignments rows through the grant id's index (cobalt dev, 2026-11-30). A later
    column ``by`` does not bind keeps its closed range (3tears #86)."""
    order = _KEYED_ORDERS[name]
    past = ["1", "7"] if len(order) == 2 else ["1", "2026-01-01 00:03:00+00", "7"]
    sql, params = page_statement(
        "r", ["tenant", "stamp", "id"], {"tenant": _TENANTS}, order, 9, past, False, (), (), None, seek_legs=True
    )
    assert 't."tenant" = $2::text::integer AND ' in sql, sql
    assert 't."tenant" >= $2' not in sql and 't."tenant" <= $2' not in sql, sql
    assert 't."tenant" > $2::text::integer' in sql, sql
    if len(order) == 3:
        assert (
            't."tenant" = $2::text::integer AND t."stamp" >= $3::text::timestamptz AND t."stamp" <= $3::text::timestamptz'
            ' AND t."id" < $4::text::integer'
        ) in sql, sql
        assert 't."tenant" = $2::text::integer AND t."stamp" < $3::text::timestamptz' in sql, sql
    else:
        assert 't."tenant" = $2::text::integer AND t."id" > $3::text::integer' in sql, sql
    assert sql.count("UNION ALL") == len(order) - 1, sql
    assert params == [[0, 1], *past], params


@pytest.mark.parametrize("name", list(_KEYED_ORDERS))
def test_every_resumed_page_by_keys_answers_the_expansion_s_rows(conn: duckdb.DuckDBPyConnection, name: str) -> None:
    """Flips if tying a column ``by`` binds to keys by an equality changes the rows a page past any row answers: every
    page, walked from the first, is the next rows of the whole read, the same as the expansion's."""
    order = _KEYED_ORDERS[name]
    columns = ["tenant", "stamp", "id"]

    def page(past: list[Any] | None, legs: bool, rows: int = _LIMIT + 1) -> list[tuple[Any, ...]]:
        sql, params = page_statement(
            "r", columns, {"tenant": _TENANTS}, order, rows, past, False, (), (), None, seek_legs=legs
        )
        return [tuple(row) for row in conn.execute(sql, params).fetchall()]

    every = page(None, False, 1000)
    assert len(every) == 60
    for row in every:
        past = next_past(order, dict(zip(columns, row, strict=True)))
        legs, expansion = page(past, True), page(past, False)
        assert legs == expansion, (row, legs, expansion)
        start = every.index(row) + 1
        assert legs == every[start : start + _LIMIT + 1], row
    # read to its end page after page, the walk answers every row once, in order
    walked: list[tuple[Any, ...]] = []
    place: list[Any] | None = None
    while True:
        answered = page(place, place is not None)
        walked.extend(answered[:_LIMIT])
        if len(answered) <= _LIMIT:
            break
        place = next_past(order, dict(zip(columns, answered[_LIMIT - 1], strict=True)))
    assert walked == every
