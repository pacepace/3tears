"""the statements the BigQuery store reads and writes a schema-registered table with."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest

from threetears.core.backends.bigquery.writes import (
    Write,
    bulk_writes,
    delete_write,
    fetch_statement,
    ordered_write,
    scan_statement,
    upsert_write,
)
from threetears.core.collections.l2_order import L2_ORDER_COLUMNS
from threetears.core.collections.schema_backed import (
    DATETIMETZ_TYPE,
    INT_TYPE,
    STRING_TYPE,
    Column,
    Index,
    TableSchema,
    UniqueConstraint,
    l2_order_columns,
)

_T0 = datetime(2026, 1, 1, tzinfo=UTC)

_MERGE = "MERGE `things` AS tt3_t USING ("
_ON = ") AS tt3_s ON tt3_t.`id` = tt3_s.`id` "
_INSERT = "WHEN NOT MATCHED THEN INSERT (`id`, `label`, `n`) VALUES (tt3_s.`id`, tt3_s.`label`, tt3_s.`n`)"


def _schema(*extra: Column, name: str = "things", **options: Any) -> TableSchema:
    return TableSchema(
        name=name,
        primary_key="id",
        columns=[
            Column("id", STRING_TYPE),
            Column("label", STRING_TYPE, nullable=True),
            Column("n", INT_TYPE, nullable=True),
            *extra,
        ],
        **options,
    )


def _sent(write: Write) -> dict[str, Any]:
    """each parameter's value, by name."""
    return {str(parameter.name): getattr(parameter, "value", None) for parameter in write.parameters}


class TestUpsert:
    def test_an_updating_table_merges_the_columns_the_row_names(self) -> None:
        write = upsert_write(_schema(), {"id": "a", "label": "x"}, None)
        assert write.statements == (
            _MERGE
            + "SELECT @p1 AS `id`, @p2 AS `label`, @p3 AS `n`"
            + _ON
            + "WHEN MATCHED THEN UPDATE SET `label` = tt3_s.`label` "
            + _INSERT,
        )
        assert _sent(write) == {"p1": "a", "p2": "x", "p3": None}
        assert write.locked
        assert write.before == ()
        assert write.after == ()

    def test_a_row_naming_no_mutable_column_still_updates_the_held_row(self) -> None:
        write = upsert_write(_schema(), {"id": "a"}, None)
        assert "WHEN MATCHED THEN UPDATE SET `label` = tt3_t.`label` " in write.statements[0]

    def test_a_table_with_nothing_to_update_only_inserts(self) -> None:
        schema = TableSchema(name="keys", primary_key="id", columns=[Column("id", STRING_TYPE)])
        write = upsert_write(schema, {"id": "a"}, None)
        assert write.statements == (
            "MERGE `keys` AS tt3_t USING (SELECT @p1 AS `id`) AS tt3_s ON tt3_t.`id` = tt3_s.`id` "
            "WHEN NOT MATCHED THEN INSERT (`id`) VALUES (tt3_s.`id`)",
        )

    def test_an_ignoring_table_only_inserts(self) -> None:
        write = upsert_write(_schema(on_conflict="ignore"), {"id": "a", "label": "x"}, None)
        assert "WHEN MATCHED" not in write.statements[0]
        assert write.statements[0].endswith(_INSERT)

    def test_a_raising_table_inserts_after_checking_the_key_is_free(self) -> None:
        write = upsert_write(_schema(on_conflict="raise"), {"id": "a", "label": "x"}, None)
        assert write.statements == (
            "INSERT `things` (`id`, `label`, `n`) SELECT @p1 AS `id`, @p2 AS `label`, @p3 AS `n`",
        )
        assert write.before == (
            "IF EXISTS (SELECT 1 FROM `things` WHERE (`id` = @p1)) THEN "
            "RAISE USING MESSAGE = '3tears:23505:things_pkey'; END IF;",
        )

    def test_a_defaulted_column_the_row_leaves_out_is_left_to_its_default(self) -> None:
        schema = _schema(Column("seen", DATETIMETZ_TYPE, server_default="now()"))
        write = upsert_write(schema, {"id": "a"}, None)
        assert "`seen`" not in write.statements[0]

    def test_a_required_column_the_row_leaves_out_is_refused(self) -> None:
        schema = _schema(Column("must", STRING_TYPE))
        with pytest.raises(KeyError, match="must"):
            upsert_write(schema, {"id": "a"}, None)

    def test_a_composite_key_is_matched_on_every_column(self) -> None:
        schema = TableSchema(
            name="pairs",
            primary_key=("tenant", "id"),
            columns=[Column("tenant", STRING_TYPE), Column("id", STRING_TYPE), Column("v", STRING_TYPE)],
        )
        write = upsert_write(schema, {"tenant": "t", "id": "a", "v": "1"}, None)
        assert ") AS tt3_s ON tt3_t.`tenant` = tt3_s.`tenant` AND tt3_t.`id` = tt3_s.`id` WHEN" in write.statements[0]


class TestFence:
    def _fenced(self, **options: Any) -> TableSchema:
        return _schema(Column("date_updated", DATETIMETZ_TYPE, nullable=True), cas_column="date_updated", **options)

    def test_a_fence_the_caller_read_makes_the_write_an_update_only(self) -> None:
        write = upsert_write(self._fenced(), {"id": "a", "label": "x", "date_updated": _T0}, _T0)
        assert write.statements == (
            "UPDATE `things` SET `label` = @p2, `date_updated` = @p3 WHERE (`id` = @p1) AND `date_updated` = @p4",
        )
        assert not write.locked

    def test_a_fenced_update_naming_no_mutable_column_changes_nothing(self) -> None:
        write = upsert_write(self._fenced(), {"id": "a"}, _T0)
        assert write.statements == (
            "UPDATE `things` SET `date_updated` = `date_updated` WHERE (`id` = @p1) AND `date_updated` = @p2",
        )

    def test_a_fenced_update_of_a_table_with_a_unique_constraint_is_checked_in_a_transaction(self) -> None:
        schema = self._fenced(unique_constraints=(UniqueConstraint("things_label_key", "label"),))
        write = upsert_write(schema, {"id": "a", "label": "x", "date_updated": _T0}, _T0)
        assert write.locked
        assert len(write.after) == 1

    def test_a_null_safe_table_with_no_fence_read_upserts_over_a_null_fence_only(self) -> None:
        write = upsert_write(self._fenced(cas_null_safe=True), {"id": "a", "label": "x", "date_updated": _T0}, None)
        assert (
            "WHEN MATCHED AND tt3_t.`date_updated` IS NOT DISTINCT FROM @p5 "
            "THEN UPDATE SET `label` = tt3_s.`label`, `date_updated` = tt3_s.`date_updated` "
            "WHEN NOT MATCHED THEN INSERT"
        ) in write.statements[0]
        assert _sent(write)["p5"] is None
        assert write.locked

    def test_a_null_safe_upsert_that_would_not_advance_the_fence_is_refused(self) -> None:
        with pytest.raises(RuntimeError, match="cas_column"):
            upsert_write(self._fenced(cas_null_safe=True), {"id": "a", "label": "x"}, None)


class TestUnique:
    def test_each_unique_constraint_and_index_is_checked_after_the_write(self) -> None:
        schema = _schema(
            Column("tenant", STRING_TYPE, nullable=True),
            unique_constraints=(UniqueConstraint("things_label_key", "label"),),
            indexes=(
                Index("things_tenant_n", "tenant", "n", unique=True, where="n IS NOT NULL"),
                Index("things_n_all", "n", unique=True, nulls_not_distinct=True),
                Index("things_by_label", "label"),
            ),
        )
        write = upsert_write(schema, {"id": "a", "label": "x"}, None)
        assert write.after == (
            "IF EXISTS (SELECT 1 FROM `things` AS tt3_w WHERE ((`id` = @p1)) AND EXISTS ("
            "SELECT 1 FROM `things` AS tt3_o WHERE tt3_o.`label` = tt3_w.`label` "
            "AND NOT (tt3_o.`id` = tt3_w.`id`))) THEN "
            "RAISE USING MESSAGE = '3tears:23505:things_label_key'; END IF;",
            # a partial index judges a pair only when both rows meet its condition
            "IF EXISTS (SELECT 1 FROM `things` AS tt3_w WHERE ((`id` = @p1)) AND (n IS NOT NULL) AND EXISTS ("
            "SELECT 1 FROM `things` AS tt3_o WHERE tt3_o.`tenant` = tt3_w.`tenant` AND tt3_o.`n` = tt3_w.`n` "
            "AND NOT (tt3_o.`id` = tt3_w.`id`) AND (n IS NOT NULL))) THEN "
            "RAISE USING MESSAGE = '3tears:23505:things_tenant_n'; END IF;",
            # nulls not distinct: two nulls are one value
            "IF EXISTS (SELECT 1 FROM `things` AS tt3_w WHERE ((`id` = @p1)) AND EXISTS ("
            "SELECT 1 FROM `things` AS tt3_o WHERE TO_JSON_STRING(tt3_o.`n`) = TO_JSON_STRING(tt3_w.`n`) "
            "AND NOT (tt3_o.`id` = tt3_w.`id`))) THEN "
            "RAISE USING MESSAGE = '3tears:23505:things_n_all'; END IF;",
        )


class TestScript:
    def test_a_locked_write_is_one_transaction_that_takes_the_lock_first(self) -> None:
        schema = _schema(on_conflict="raise", unique_constraints=(UniqueConstraint("things_label_key", "label"),))
        write = upsert_write(schema, {"id": "a", "label": "x"}, None)
        assert write.script(transaction=True).splitlines() == [
            "DECLARE tt3_rows INT64 DEFAULT 0;",
            "BEGIN TRANSACTION;",
            "UPDATE `things__tt3_lock` SET n = n + 1 WHERE TRUE;",
            write.before[0],
            f"{write.statements[0]};",
            "SET tt3_rows = tt3_rows + @@row_count;",
            write.after[0],
            "COMMIT TRANSACTION;",
            "SELECT tt3_rows AS n;",
        ]

    def test_inside_a_callers_transaction_it_neither_begins_nor_commits(self) -> None:
        script = upsert_write(_schema(), {"id": "a"}, None).script(transaction=False)
        assert "TRANSACTION" not in script
        assert script.splitlines()[1] == "UPDATE `things__tt3_lock` SET n = n + 1 WHERE TRUE;"

    def test_a_write_that_holds_no_lock_is_one_statement(self) -> None:
        with pytest.raises(ValueError, match="one statement"):
            Write("things", ("DELETE FROM `things` WHERE TRUE", "SELECT 1"), ())


class TestOrdered:
    def test_it_lands_over_an_older_order_or_none(self) -> None:
        schema = _schema(*l2_order_columns())
        epoch, revision = L2_ORDER_COLUMNS
        write = ordered_write(schema, {"id": "a", "label": "x", epoch: _T0, revision: 5})
        assert (
            "WHEN MATCHED AND (tt3_t.`l2_epoch` IS NULL OR tt3_t.`l2_epoch` < tt3_s.`l2_epoch` OR "
            "(tt3_t.`l2_epoch` = tt3_s.`l2_epoch` AND COALESCE(tt3_t.`l2_revision`, -1) < tt3_s.`l2_revision`)) "
            "THEN UPDATE SET `label` = tt3_s.`label`, `l2_epoch` = tt3_s.`l2_epoch`, "
            "`l2_revision` = tt3_s.`l2_revision` WHEN NOT MATCHED THEN INSERT"
        ) in write.statements[0]
        assert write.locked

    def test_a_row_carrying_no_order_is_refused(self) -> None:
        with pytest.raises(RuntimeError, match="l2_epoch"):
            ordered_write(_schema(*l2_order_columns()), {"id": "a"})


class TestBulk:
    def test_no_rows_is_no_write(self) -> None:
        assert bulk_writes(_schema(), [], max_rows=16, max_bytes=1_000_000) == []

    def test_rows_are_written_a_statement_of_max_rows_at_a_time_in_one_write(self) -> None:
        rows = [{"id": str(i), "label": "x", "n": i} for i in range(5)]
        (write,) = bulk_writes(_schema(), rows, max_rows=2, max_bytes=1_000_000)
        assert len(write.statements) == 3
        assert write.statements[0] == (
            _MERGE
            + "SELECT @p1 AS `id`, @p2 AS `label`, @p3 AS `n` UNION ALL SELECT @p4 AS `id`, @p5 AS `label`, @p6 AS `n`"
            + _ON
            + "WHEN MATCHED THEN UPDATE SET `label` = tt3_s.`label`, `n` = tt3_s.`n` "
            + _INSERT
        )
        assert len(write.parameters) == 15

    def test_a_bulk_update_sets_every_mutable_column_named_by_the_row_or_not(self) -> None:
        (write,) = bulk_writes(_schema(), [{"id": "a"}], max_rows=16, max_bytes=1_000_000)
        assert "UPDATE SET `label` = tt3_s.`label`, `n` = tt3_s.`n` " in write.statements[0]

    def test_statements_are_split_by_their_bytes(self) -> None:
        rows = [{"id": str(i), "label": "x" * 400} for i in range(4)]
        (write,) = bulk_writes(_schema(), rows, max_rows=16, max_bytes=1000)
        assert len(write.statements) == 2

    def test_two_rows_of_one_key_are_written_as_the_last(self) -> None:
        rows = [{"id": "a", "label": "first"}, {"id": "b", "label": "other"}, {"id": "a", "label": "last"}]
        (write,) = bulk_writes(_schema(), rows, max_rows=16, max_bytes=1_000_000)
        assert [value for name, value in _sent(write).items() if name in ("p1", "p2", "p4", "p5")] == [
            "a",
            "last",
            "b",
            "other",
        ]

    def test_two_rows_of_one_key_keep_the_first_rows_immutable_columns(self) -> None:
        schema = _schema(Column("origin", STRING_TYPE, nullable=True, immutable=True))
        rows = [
            {"id": "a", "label": "first", "n": 1, "origin": "one"},
            {"id": "a", "label": "last", "n": 2, "origin": "two"},
        ]
        (write,) = bulk_writes(schema, rows, max_rows=16, max_bytes=1_000_000)
        assert list(_sent(write).values()) == ["a", "last", 2, "one"]

    def test_an_ignoring_table_keeps_the_first_row_of_a_key(self) -> None:
        rows = [{"id": "a", "label": "first"}, {"id": "a", "label": "last"}]
        (write,) = bulk_writes(_schema(on_conflict="ignore"), rows, max_rows=16, max_bytes=1_000_000)
        assert _sent(write)["p2"] == "first"
        assert len(write.parameters) == 3

    def test_a_raising_table_refuses_two_rows_of_one_key(self) -> None:
        rows = [{"id": "a"}, {"id": "a"}]
        with pytest.raises(asyncpg.UniqueViolationError, match="things_pkey"):
            bulk_writes(_schema(on_conflict="raise"), rows, max_rows=16, max_bytes=1_000_000)

    def test_a_raising_table_checks_every_key_is_free_then_inserts(self) -> None:
        rows = [{"id": "a"}, {"id": "b"}]
        (write,) = bulk_writes(_schema(on_conflict="raise"), rows, max_rows=16, max_bytes=1_000_000)
        assert write.before == (
            "IF EXISTS (SELECT 1 FROM `things` WHERE (`id` = @p1) OR (`id` = @p4)) THEN "
            "RAISE USING MESSAGE = '3tears:23505:things_pkey'; END IF;",
        )
        assert write.statements[0].startswith("INSERT `things` (`id`, `label`, `n`) SELECT @p1 AS `id`")

    def test_rows_that_disagree_on_their_defaulted_columns_are_refused(self) -> None:
        schema = _schema(Column("seen", DATETIMETZ_TYPE, server_default="now()"))
        with pytest.raises(ValueError, match="disagree"):
            bulk_writes(schema, [{"id": "a"}, {"id": "b", "seen": _T0}], max_rows=16, max_bytes=1_000_000)

    def test_more_rows_than_one_job_binds_are_more_than_one_write(self) -> None:
        rows = [{"id": str(i), "label": "x", "n": i} for i in range(3000)]
        writes = bulk_writes(_schema(), rows, max_rows=500, max_bytes=10_000_000)
        assert len(writes) == 2
        assert all(len(write.parameters) <= 8000 for write in writes)
        assert sum(len(write.parameters) for write in writes) == 9000


class TestReadsAndDelete:
    def test_a_delete_is_one_statement_by_key(self) -> None:
        write = delete_write(_schema(), {"id": "a"})
        assert write.statements == ("DELETE FROM `things` WHERE (`id` = @p1)",)
        assert not write.locked

    def test_a_fetch_selects_the_declared_columns_by_key(self) -> None:
        statement, parameters = fetch_statement(_schema(), {"id": "a"})
        assert statement == "SELECT `id`, `label`, `n` FROM `things` WHERE (`id` = @p1)"
        assert [parameter.name for parameter in parameters] == ["p1"]

    def test_a_scans_first_page_is_ordered_by_key(self) -> None:
        statement, parameters = scan_statement(_schema(), {}, None, 100)
        assert statement == "SELECT `id`, `label`, `n` FROM `things` ORDER BY `id` LIMIT 100"
        assert parameters == []

    def test_a_scan_filters_by_equality_and_matches_a_null(self) -> None:
        statement, _ = scan_statement(_schema(), {"label": "x", "n": None}, None, 100)
        assert " WHERE `label` = @p1 AND `n` IS NULL ORDER BY" in statement

    def test_a_scan_of_a_column_the_table_lacks_is_refused(self) -> None:
        with pytest.raises(ValueError, match="no column"):
            scan_statement(_schema(), {"nope": 1}, None, 100)

    def test_a_later_page_starts_after_the_last_key_a_column_at_a_time(self) -> None:
        schema = TableSchema(
            name="pairs",
            primary_key=("tenant", "id"),
            columns=[Column("tenant", STRING_TYPE), Column("id", STRING_TYPE), Column("v", STRING_TYPE)],
        )
        statement, parameters = scan_statement(schema, {"v": "1"}, {"tenant": "t", "id": "a"}, 50)
        assert statement == (
            "SELECT `tenant`, `id`, `v` FROM `pairs` WHERE `v` = @p1 AND "
            "((`tenant` > @p2) OR (`tenant` = @p3 AND `id` > @p4)) ORDER BY `tenant`, `id` LIMIT 50"
        )
        assert len(parameters) == 4


class TestRequiredColumns:
    """a write is held to the declaration: a column added to a stored table is stored nullable, and BigQuery
    refuses a null only where the stored column is required."""

    _REQUIRED = Column("owner", STRING_TYPE)

    def test_an_upsert_of_a_null_into_a_required_column_is_refused(self) -> None:
        with pytest.raises(asyncpg.NotNullViolationError, match='"owner"'):
            upsert_write(_schema(self._REQUIRED), {"id": "a", "owner": None}, None)

    def test_a_null_key_is_refused(self) -> None:
        with pytest.raises(asyncpg.NotNullViolationError, match='"id"'):
            upsert_write(_schema(), {"id": None, "label": "x"}, None)

    def test_a_fenced_update_of_a_null_into_a_required_column_is_refused(self) -> None:
        schema = _schema(self._REQUIRED, Column("date_updated", DATETIMETZ_TYPE), cas_column="date_updated")
        with pytest.raises(asyncpg.NotNullViolationError, match='"owner"'):
            upsert_write(schema, {"id": "a", "owner": None, "date_updated": _T0}, _T0)

    def test_a_bulk_write_of_a_null_into_a_required_column_is_refused(self) -> None:
        rows: list[dict[str, Any]] = [{"id": "a", "owner": "o"}, {"id": "b", "owner": None}]
        with pytest.raises(asyncpg.NotNullViolationError, match='"owner"'):
            bulk_writes(_schema(self._REQUIRED), rows, max_rows=10, max_bytes=1_000_000)

    def test_a_null_in_a_nullable_column_is_written(self) -> None:
        write = upsert_write(_schema(self._REQUIRED), {"id": "a", "owner": "o", "label": None}, None)
        assert _sent(write)["p2"] is None
