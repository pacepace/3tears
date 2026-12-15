"""a key batch keyed by an expression of the row (``Pin.expr``), as an expression index holds it: the hub's tool
provider nodes by a batch of pods, ``(metadata->>'tool_pod_id')`` under ``idx_namespaces_tool_provider_pod``
(namespace_type, row_scope, (metadata->>'tool_pod_id')).

The expression is the one ``by={Pin.expr(...): v}`` already pins by (rendered as written, never quoted), here in
parentheses as a key column: its values ONE array a statement (a text array, or an Arrow column's one text), never a
Python object a key. The plans on PostgreSQL and YugabyteDB are the acl package's integration pass
(``test_index_plans.py::test_namespaces_tool_provider_pods_batch``).
"""

from __future__ import annotations

from typing import Any

import pyarrow as pa  # type: ignore[import-untyped]
import pytest

from threetears.core.keyed import (
    Dialect,
    Fragment,
    KeyBatch,
    Lock,
    Pin,
    Selected,
    copy_keyed_batch,
    read_keyed,
)
from threetears.core.keyed import rows as keyed_rows
from threetears.interfaces.keyed import delete_keyed_statements, read_keyed_statements
from threetears.interfaces.keyed.keys import StampedTable, register_stamped_table

#: the key the hub reads its provider nodes by
_POD = Pin.expr("metadata->>'tool_pod_id'")

#: the partition every provider node is written in, pinned ahead of the key (the index's leading columns)
_PARTITION = {"namespace_type": "tool_provider", "row_scope": "platform"}

#: what the hub reads of each node, the key among it under its own name (to group the rows by pod)
_COLUMNS: list[str | Selected] = ["namespace_id", "name", Selected("metadata->>'tool_pod_id'", "tool_pod_id")]

#: the select list :data:`_COLUMNS` renders
_SELECTED = 'SELECT t."namespace_id", t."name", metadata->>\'tool_pod_id\' AS "tool_pod_id" FROM "namespaces" AS t'


class _Pool:
    """an asyncpg pool's copy_from_query and fetch on PostgreSQL, keeping what it was asked."""

    sql_dialect = Dialect.POSTGRES
    binds_native_arrays = True

    def __init__(self) -> None:
        self.copied: list[tuple[str, tuple[Any, ...]]] = []
        self.fetched: list[tuple[str, tuple[Any, ...]]] = []

    async def copy_from_query(self, query: str, *args: Any, output: Any, **options: Any) -> str:
        self.copied.append((query, args))
        await output(b"1,x\n")
        return "COPY 1"

    async def fetch(self, query: str, *args: Any) -> list[Any]:
        self.fetched.append((query, args))
        return []


class _L3Pool:
    """an L3 pool (it names no reader's dialect): a stamped table's reads carry its live guard."""

    binds_native_arrays = True

    def __init__(self) -> None:
        self.copied: list[tuple[str, tuple[Any, ...]]] = []

    async def copy_from_query(self, query: str, *args: Any, output: Any, **options: Any) -> str:
        self.copied.append((query, args))
        await output(b"1,x\n")
        return "COPY 1"


class TestOneExpressionKey:
    def test_the_expression_is_the_key_and_its_values_one_text_array(self) -> None:
        """Flips if a Pin key is quoted as a column, or written other than in parentheses as the index holds it, or
        its values are not ONE text array, or the partition pins do not follow it."""
        statements = read_keyed_statements(
            "namespaces", keys=KeyBatch((_POD,), [["pod-1", "pod-2", "pod-1"]]), columns=_COLUMNS, by=_PARTITION
        )
        assert statements == [
            (
                f"{_SELECTED} WHERE (metadata->>'tool_pod_id') = ANY($1::text[]) "
                'AND t."namespace_type" = $2 AND t."row_scope" = $3',
                (["pod-1", "pod-2"], "tool_provider", "platform"),
            )
        ]

    def test_where_follows_the_key_and_the_pins(self) -> None:
        """Flips if a where= fragment is not renumbered past the key's array and the pins, or wraps the key."""
        statements = read_keyed_statements(
            "namespaces",
            keys=KeyBatch((_POD,), [["pod-1"]]),
            columns=_COLUMNS,
            by={"namespace_type": "tool_provider"},
            where=[Fragment('t."row_scope" = $1', ("platform",))],
        )
        assert statements == [
            (
                f"{_SELECTED} WHERE (metadata->>'tool_pod_id') = ANY($1::text[]) "
                'AND t."namespace_type" = $2 AND (t."row_scope" = $3)',
                (["pod-1"], "tool_provider", "platform"),
            )
        ]

    def test_each_batch_is_one_statement(self) -> None:
        """Flips if batch= does not cut an expression key's distinct values into statements of at most that many."""
        statements = read_keyed_statements(
            "namespaces",
            keys=KeyBatch((_POD,), [[f"pod-{n}" for n in range(5)]]),
            columns=_COLUMNS,
            by=_PARTITION,
            batch=2,
        )
        assert [params[0] for _, params in statements] == [["pod-0", "pod-1"], ["pod-2", "pod-3"], ["pod-4"]]
        assert len({sql for sql, _ in statements}) == 1

    def test_a_lock_orders_by_the_expression(self) -> None:
        """Flips if a locked read orders its rows by anything but the key as the statement names it."""
        ((sql, _),) = read_keyed_statements(
            "namespaces", keys=KeyBatch((_POD,), [["pod-1"]]), columns=["name"], by=_PARTITION, lock=Lock.UPDATE
        )
        assert sql.endswith(" ORDER BY (metadata->>'tool_pod_id') FOR UPDATE OF t"), sql

    def test_a_list_batch_names_the_expression(self) -> None:
        """Flips if a batch bound as a list (a database with no arrays) quotes the expression as a column."""
        ((sql, params),) = read_keyed_statements(
            "namespaces", keys=KeyBatch((_POD,), [["pod-1", "pod-2"]], as_list=True), columns=["name"]
        )
        assert sql == 'SELECT t."name" FROM "namespaces" AS t WHERE (metadata->>\'tool_pod_id\') IN ($1, $2)'
        assert params == ("pod-1", "pod-2")

    def test_a_null_safe_batch_pins_the_expression_null(self) -> None:
        """Flips if a null-safe batch's NULL part is pinned other than as the expression IS NULL, or its other keys
        other than by the expression's array."""
        ((sql, params),) = read_keyed_statements(
            "namespaces", keys=KeyBatch((_POD,), [["pod-1", None]], null_safe=True), columns=["name"]
        )
        assert sql == (
            'SELECT t."name" FROM "namespaces" AS t WHERE (metadata->>\'tool_pod_id\') = ANY($1::text[]) '
            'UNION ALL SELECT t."name" FROM "namespaces" AS t WHERE metadata->>\'tool_pod_id\' IS NULL'
        )
        assert params == (["pod-1"],)


class TestMixedKey:
    _KEYS = KeyBatch(("namespace_type", _POD), [["tool_provider", "tool_provider"], ["pod-1", "pod-2"]])

    def test_on_yugabyte_the_plain_column_and_the_expression_are_joined_as_rows(self) -> None:
        """Flips if a key mixing a column and an expression is not joined to the table as rows (one array each,
        unnested), hinted for YugabyteDB's batched loop, the column quoted and the expression as written."""
        ((sql, params),) = read_keyed_statements(
            "namespaces", keys=self._KEYS, columns=["name"], by={"row_scope": "platform"}, yugabyte=True
        )
        assert sql == (
            '/*+ YbBatchedNL(ANY_subquery t) */ SELECT t."name" FROM "namespaces" AS t '
            "WHERE (t.\"namespace_type\", (metadata->>'tool_pod_id')) IN "
            "(SELECT unnest($1::text[]) AS k0, unnest($2::text[]) AS k1) "
            'AND t."row_scope" = $3'
        )
        assert params == (["tool_provider", "tool_provider"], ["pod-1", "pod-2"], "platform")

    def test_on_postgresql_each_part_is_bounded_by_its_own_spelling(self) -> None:
        """Flips if PostgreSQL's bound of each key part to its distinct values names the expression other than the
        key does."""
        ((sql, params),) = read_keyed_statements(
            "namespaces", keys=self._KEYS, columns=["name"], by={"row_scope": "platform"}
        )
        assert sql.endswith(
            'AND t."row_scope" = $3 AND t."namespace_type" = ANY($4::text[]) '
            "AND (metadata->>'tool_pod_id') = ANY($5::text[])"
        ), sql
        assert params[3:] == (["tool_provider"], ["pod-1", "pod-2"])


class TestTheRunners:
    async def test_an_arrow_key_is_one_text_through_copy_keyed_batch_and_read_keyed(self) -> None:
        """Flips if an expression key handed as Arrow is bound other than as ONE text split back in SQL, or the
        keyed COPY sends other statements than read_keyed for it."""
        keys = KeyBatch((_POD,), [pa.array(["pod-1", "pod-2", "pod-1"])])
        pool = _Pool()
        text = await copy_keyed_batch(pool, "namespaces", keys=keys, columns=_COLUMNS, by=_PARTITION)
        await read_keyed(pool, "namespaces", keys=keys, columns=_COLUMNS, by=_PARTITION)
        assert text == b"1,x\n" and pool.copied == pool.fetched
        ((sql, params),) = pool.copied
        assert sql.startswith(f"{_SELECTED} WHERE (metadata->>'tool_pod_id') = ANY(string_to_array($1::text, chr("), sql
        assert isinstance(params[0], str) and params[1:] == ("tool_provider", "platform")

    async def test_with_gone_drops_only_the_live_guard(self) -> None:
        """Flips if a stamped table's keyed COPY by an expression drops its live guard read live, or keeps it read as
        stored, or the key's spelling differs between the two."""
        register_stamped_table(StampedTable(name="expression_key_stamped", gone="gone", columns=("name", "metadata")))
        keys = KeyBatch((_POD,), [["pod-1"]])
        live, stored = _L3Pool(), _L3Pool()
        await copy_keyed_batch(live, "expression_key_stamped", keys=keys, columns=["name"], by=_PARTITION)
        await copy_keyed_batch(
            stored, "expression_key_stamped", keys=keys, columns=["name"], by=_PARTITION, with_gone=True
        )
        ((stored_sql, stored_params),) = stored.copied
        ((live_sql, live_params),) = live.copied
        assert stored_sql == (
            'SELECT t."name" FROM "expression_key_stamped" AS t WHERE (metadata->>\'tool_pod_id\') = ANY($1::text[]) '
            'AND t."namespace_type" = $2 AND t."row_scope" = $3'
        )
        assert live_sql == f'{stored_sql} AND (NOT t."gone")'
        assert live_params == stored_params == (["pod-1"], "tool_provider", "platform")


class TestTheShapeMemo:
    def test_a_column_and_an_expression_of_the_same_text_are_two_shapes(self) -> None:
        """Flips if the rendered-statement memo hands an expression key the text a plain column of the same name
        rendered (a Pin is a str, equal to its text), or the reverse."""
        plain = read_keyed_statements("namespaces", keys=KeyBatch(("name",), [["a"]]), columns=["name"])
        expression = read_keyed_statements("namespaces", keys=KeyBatch((Pin.expr("name"),), [["a"]]), columns=["name"])
        again = read_keyed_statements("namespaces", keys=KeyBatch(("name",), [["a"]]), columns=["name"])
        assert plain == again == [('SELECT t."name" FROM "namespaces" AS t WHERE t."name" = ANY($1::text[])', (["a"],))]
        assert expression == [('SELECT t."name" FROM "namespaces" AS t WHERE (name) = ANY($1::text[])', (["a"],))]


class TestRefusals:
    @pytest.mark.parametrize("written", ["", "   ", "metadata->>$1", "lower($2)"])
    def test_an_empty_or_parameterised_expression_is_refused(self, written: str) -> None:
        """Flips if a key expression with no text, or binding a parameter of its own, is taken."""
        with pytest.raises(ValueError, match="pinned expression"):
            Pin.expr(written)

    def test_a_plain_text_key_is_always_a_quoted_column(self) -> None:
        """Flips if a key column given as plain text (not a Pin) is ever written as SQL: it is quoted as one
        identifier, whatever it holds."""
        ((sql, _),) = read_keyed_statements(
            "namespaces", keys=KeyBatch(("metadata->>'tool_pod_id'",), [["pod-1"]]), columns=["name"]
        )
        assert sql == 'SELECT t."name" FROM "namespaces" AS t WHERE t."metadata->>\'tool_pod_id\'" = ANY($1::text[])'

    async def test_a_versioned_table_is_refused_an_expression_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Flips if a versioned table's newest versions are read by an expression key (its newest relation is keyed
        by its declared key columns alone)."""
        monkeypatch.setattr(keyed_rows, "newest_of", lambda conn, table: object())
        with pytest.raises(ValueError, match="expression"):
            await read_keyed(_Pool(), "namespaces", keys=KeyBatch((_POD,), [["pod-1"]]), columns=["name"])

    def test_a_write_is_refused_an_expression_key(self) -> None:
        """Flips if a keyed write takes an expression key (a write names its rows by their key columns)."""
        with pytest.raises(ValueError, match="expression"):
            delete_keyed_statements("namespaces", keys=KeyBatch((_POD,), [["pod-1"]]))
