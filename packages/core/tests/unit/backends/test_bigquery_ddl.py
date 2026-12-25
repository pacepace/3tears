"""how the BigQuery store shapes a table from its declared schema, and what it refuses to hold."""

from __future__ import annotations

import copy
import re
import time
from typing import Any

import pytest
from google.api_core import exceptions as google_exceptions
from google.cloud import bigquery
from threetears.core.backends.bigquery.ddl import (
    BigQueryStoreFormatError,
    declared_unique,
    ensure_table,
    refuse_unstorable,
)
from threetears.core.collections.schema_backed import (
    BIGINT_TYPE,
    BOOL_TYPE,
    BYTES_TYPE,
    DATE_TYPE,
    DATETIMETZ_TYPE,
    INT_TYPE,
    JSONB_TYPE,
    NUMERIC_TYPE,
    STRING_LIST_TYPE,
    STRING_TYPE,
    TSVECTOR_TYPE,
    UUID_TYPE,
    VECTOR_TYPE,
    Column,
    Index,
    TableSchema,
    UniqueConstraint,
)
from threetears.core.ddl.row_epoch import ROW_STAMPED, row_versions

from packages.core.tests.unit.backends.bigquery_refusals import google_refusal


def _schema(*extra: Column, name: str = "things", **options: Any) -> TableSchema:
    return TableSchema(
        name=name,
        primary_key="id",
        columns=[Column("id", UUID_TYPE), Column("label", STRING_TYPE, nullable=True), *extra],
        **options,
    )


def _shape(field: bigquery.SchemaField) -> tuple[Any, ...]:
    return (field.name, field.field_type, field.mode, field.precision, field.scale, field.default_value_expression)


_SET_DEFAULT = re.compile(r"ALTER TABLE `(\w+)` ALTER COLUMN `(\w+)` SET DEFAULT (.+)")


class _Rows:
    def __init__(self, rows: list[Any], refusal: Exception | None) -> None:
        self._rows = rows
        self._refusal = refusal

    def result(self) -> list[Any]:
        if self._refusal is not None:
            raise self._refusal
        return self._rows


class _Dataset:
    """the part of ``bigquery.Client`` a table is created and checked through, over tables kept in memory."""

    def __init__(self) -> None:
        self.tables: dict[str, bigquery.Table] = {}
        self.created: list[str] = []
        self.updates: list[tuple[str, list[str]]] = []
        self.queries: list[str] = []
        #: the rows a statement answers, by a word it holds
        self.answers: dict[str, list[Any]] = {}
        #: refusals a statement holding the word meets, one a run, before it succeeds
        self.refusals: dict[str, list[Exception]] = {}
        #: how many updates of a table are refused as overtaken before one lands
        self.overtaken = 0

    def hold(self, table: bigquery.Table) -> None:
        self.tables[table.table_id] = table

    def get_table(self, reference: bigquery.TableReference) -> bigquery.Table:
        held = self.tables.get(reference.table_id)
        if held is None:
            raise google_refusal(google_exceptions.NotFound, f"no table {reference.table_id}")
        return bigquery.Table.from_api_repr(copy.deepcopy(held.to_api_repr()))

    def create_table(self, table: bigquery.Table, exists_ok: bool = False) -> bigquery.Table:
        if table.table_id in self.tables:
            if exists_ok:
                return self.tables[table.table_id]
            raise google_refusal(google_exceptions.Conflict, f"table {table.table_id} exists")
        self.created.append(table.table_id)
        self.hold(table)
        return table

    def update_table(self, table: bigquery.Table, fields: list[str]) -> bigquery.Table:
        if self.overtaken:
            self.overtaken -= 1
            raise google_refusal(google_exceptions.PreconditionFailed, "the table changed since it was read")
        self.updates.append((table.table_id, list(fields)))
        held = self.tables[table.table_id]
        if "schema" in fields:
            held.schema = table.schema
        if "labels" in fields:
            held.labels = {key: value for key, value in table.labels.items() if value is not None}
        return self.get_table(table.reference)

    def query(self, sql: str, *, job_config: Any = None, job_retry: Any = None) -> _Rows:
        self.queries.append(sql)
        for word, refusals in self.refusals.items():
            if word in sql and refusals:
                return _Rows([], refusals.pop(0))
        for word, rows in self.answers.items():
            if word in sql:
                return _Rows(rows, None)
        defaulted = _SET_DEFAULT.fullmatch(sql)
        if defaulted is not None:
            held = self.tables[defaulted.group(1)]
            held.schema = [
                bigquery.SchemaField(
                    field.name,
                    field.field_type,
                    mode=field.mode,
                    precision=field.precision,
                    scale=field.scale,
                    default_value_expression=defaulted.group(3),
                )
                if field.name == defaulted.group(2)
                else field
                for field in held.schema
            ]
        return _Rows([], None)

    def labels(self, table: str, prefix: str) -> list[str]:
        return [key for key in self.tables[table].labels if key.startswith(prefix)]

    def statements(self, *words: str) -> list[str]:
        return [sql for sql in self.queries if any(sql.startswith(word) for word in words)]


_REFERENCE = bigquery.DatasetReference("proj", "ds")
_UNIQUE = (UniqueConstraint("things_label_key", "label"),)


def _made(schema: TableSchema) -> bigquery.Table:
    """``schema``'s table as the store creates it in a dataset that lacks it."""
    dataset = _Dataset()
    ensure_table(dataset, _REFERENCE, schema.name, schema)  # type: ignore[arg-type]
    return dataset.tables[schema.name]


def _held(schema: TableSchema, *, labels: dict[str, str] | None = None, without: tuple[str, ...] = ()) -> _Dataset:
    """a dataset that holds ``schema``'s table as the store created it (less the columns ``without``, and with
    only ``labels``), and its lock table."""
    dataset = _Dataset()
    narrower = TableSchema(
        name=schema.name,
        primary_key=tuple(schema.pk_columns),
        columns=[column for column in schema.columns if column.name not in without],
    )
    ensure_table(dataset, _REFERENCE, schema.name, narrower)  # type: ignore[arg-type]
    dataset.tables[schema.name].labels = dict(labels or {})
    dataset.created.clear()
    dataset.updates.clear()
    dataset.queries.clear()
    return dataset


def _stored(*extra: bigquery.SchemaField) -> _Dataset:
    """a dataset that holds ``things`` with an id, a label and the fields ``extra``, made by another hand."""
    dataset = _Dataset()
    fields = [
        bigquery.SchemaField("id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("label", "STRING", mode="NULLABLE"),
        *extra,
    ]
    dataset.hold(bigquery.Table(_REFERENCE.table("things"), schema=fields))
    return dataset


def _checked(schema: TableSchema, *extra: bigquery.SchemaField) -> _Dataset:
    """the dataset of :func:`_stored` after the store checked its table against ``schema``."""
    dataset = _stored(*extra)
    ensure_table(dataset, _REFERENCE, "things", schema)  # type: ignore[arg-type]
    return dataset


class TestDeclaredFields:
    def test_each_column_is_a_field_of_its_type(self) -> None:
        schema = _schema(
            Column("n", INT_TYPE),
            Column("big", BIGINT_TYPE, nullable=True),
            Column("flag", BOOL_TYPE),
            Column("doc", JSONB_TYPE, nullable=True),
            Column("blob", BYTES_TYPE, nullable=True),
            Column("seen", DATETIMETZ_TYPE),
            Column("amount", NUMERIC_TYPE, precision=12, scale=2, nullable=True),
            Column("embedding", VECTOR_TYPE, vector_dim=3, nullable=True),
        )
        assert [_shape(field) for field in _made(schema).schema] == [
            ("id", "STRING", "REQUIRED", None, None, None),
            ("label", "STRING", "NULLABLE", None, None, None),
            ("n", "INTEGER", "REQUIRED", None, None, None),
            ("big", "INTEGER", "NULLABLE", None, None, None),
            ("flag", "BOOLEAN", "REQUIRED", None, None, None),
            ("doc", "JSON", "NULLABLE", None, None, None),
            ("blob", "BYTES", "NULLABLE", None, None, None),
            ("seen", "TIMESTAMP", "REQUIRED", None, None, None),
            ("amount", "NUMERIC", "NULLABLE", 12, 2, None),
            ("embedding", "FLOAT", "REPEATED", None, None, None),
        ]

    def test_a_key_column_is_required_whatever_it_declares(self) -> None:
        schema = TableSchema(
            name="things",
            primary_key=("tenant", "id"),
            columns=[Column("tenant", STRING_TYPE, nullable=True), Column("id", STRING_TYPE)],
        )
        assert [field.mode for field in _made(schema).schema] == ["REQUIRED", "REQUIRED"]


class TestDefaults:
    @pytest.mark.parametrize(
        ("column", "expected"),
        [
            (Column("c", DATETIMETZ_TYPE, server_default="now()"), "CURRENT_TIMESTAMP()"),
            (Column("c", DATETIMETZ_TYPE, server_default="CURRENT_TIMESTAMP"), "CURRENT_TIMESTAMP()"),
            (Column("c", DATETIMETZ_TYPE, server_default="clock_timestamp()"), "CURRENT_TIMESTAMP()"),
            (Column("c", BOOL_TYPE, server_default="true"), "TRUE"),
            (Column("c", BOOL_TYPE, server_default="FALSE"), "FALSE"),
            (Column("c", INT_TYPE, server_default="0"), "0"),
            (Column("c", INT_TYPE, server_default="-12"), "-12"),
            (Column("c", STRING_TYPE, server_default="'plain'"), "'plain'"),
            (Column("c", STRING_TYPE, server_default="'it''s'::text"), "'it\\'s'"),
            (Column("c", JSONB_TYPE, server_default="'{}'::jsonb"), "JSON '{}'"),
            (Column("c", STRING_TYPE, server_default="gen_random_uuid()::text"), "GENERATE_UUID()"),
            (Column("c", UUID_TYPE, server_default="gen_random_uuid()"), "GENERATE_UUID()"),
            (Column("c", STRING_TYPE), None),
            # a constant written as its typed literal, or as the store binds the type, so a row it fills compares
            # as one written with the value
            (Column("c", DATE_TYPE, server_default="'2026-11-03'::date"), "DATE '2026-11-03'"),
            (
                Column("c", DATETIMETZ_TYPE, server_default="'2026-01-02 03:04:05+00'"),
                "TIMESTAMP '2026-01-02T03:04:05+00:00'",
            ),
            (Column("c", BOOL_TYPE, server_default="'t'"), "TRUE"),
            (Column("c", BOOL_TYPE, server_default="'off'::boolean"), "FALSE"),
            (
                Column("c", UUID_TYPE, server_default="'0123456789ABCDEF0123456789ABCDEF'::uuid"),
                "'01234567-89ab-cdef-0123-456789abcdef'",
            ),
            (Column("c", INT_TYPE, server_default="'5'"), "5"),
            (Column("c", NUMERIC_TYPE, precision=12, scale=2, server_default="'1.50'"), "1.50"),
            # an array column holds the empty array in a row without one; BigQuery keeps no default on it
            (Column("c", STRING_LIST_TYPE, server_default="'{}'::text[]"), None),
        ],
    )
    def test_a_default_this_store_can_spell_is_declared_in_googlesql(
        self, column: Column, expected: str | None
    ) -> None:
        assert _made(_schema(column)).schema[-1].default_value_expression == expected


class TestRefusals:
    def test_a_plain_table_is_taken(self) -> None:
        refuse_unstorable("things", _schema())

    def test_a_qualified_name_is_refused(self) -> None:
        with pytest.raises(ValueError, match="qualified"):
            refuse_unstorable("app.things", _schema(name="app.things"))

    def test_a_name_that_is_not_plain_is_refused(self) -> None:
        with pytest.raises(ValueError, match="letters, digits and underscores"):
            refuse_unstorable("my things", _schema())

    def test_a_stamped_table_is_refused(self) -> None:
        with pytest.raises(BigQueryStoreFormatError, match="stamps its rows with an epoch"):
            refuse_unstorable("things", _schema(row_epoch=ROW_STAMPED))

    def test_a_versioned_table_is_refused(self) -> None:
        with pytest.raises(BigQueryStoreFormatError, match="keeps every version of a row"):
            refuse_unstorable("things", _schema(row_epoch=row_versions("label")))

    def test_a_table_with_moveable_columns_is_refused(self) -> None:
        schema = _schema(Column("owner", STRING_TYPE), row_epoch=ROW_STAMPED, moveable=("owner",))
        with pytest.raises(BigQueryStoreFormatError, match="declares moveable columns"):
            refuse_unstorable("things", schema)

    def test_a_text_search_column_is_refused(self) -> None:
        schema = _schema(Column("search", TSVECTOR_TYPE, immutable=True, nullable=True))
        with pytest.raises(BigQueryStoreFormatError, match="search"):
            refuse_unstorable("things", schema)

    def test_a_default_it_cannot_spell_is_refused(self) -> None:
        schema = _schema(Column("n", INT_TYPE, server_default="nextval('s')"))
        with pytest.raises(BigQueryStoreFormatError, match="nextval"):
            refuse_unstorable("things", schema)

    @pytest.mark.parametrize(
        "column",
        [
            Column("c", BOOL_TYPE, server_default="'maybe'"),
            Column("c", INT_TYPE, server_default="'many'"),
            Column("c", BYTES_TYPE, server_default="'\\x0a'::bytea"),
            Column("c", VECTOR_TYPE, vector_dim=2, server_default="'[1, 2]'"),
        ],
        ids=["no-boolean", "no-number", "bytes", "array"],
    )
    def test_a_constant_it_cannot_keep_as_its_type_is_refused(self, column: Column) -> None:
        """Flips if a constant is declared as a string BigQuery would refuse, or keep in a column of another type."""
        with pytest.raises(BigQueryStoreFormatError, match="cannot spell the default"):
            refuse_unstorable("things", _schema(column))

    def test_a_unique_index_whose_condition_has_no_googlesql_form_is_refused(self) -> None:
        schema = _schema(indexes=(Index("things_label_key", "label", unique=True, where="label::inet IS NOT NULL"),))
        with pytest.raises(BigQueryStoreFormatError, match="things_label_key"):
            refuse_unstorable("things", schema)

    def test_a_unique_constraint_and_a_partial_unique_index_are_taken(self) -> None:
        schema = _schema(
            unique_constraints=(UniqueConstraint("things_label_key", "label"),),
            indexes=(Index("things_live", "label", unique=True, where="label IS NOT NULL"),),
        )
        refuse_unstorable("things", schema)


class TestClustering:
    def test_a_table_is_clustered_by_its_key(self) -> None:
        schema = TableSchema(
            name="things",
            primary_key=("tenant", "id"),
            columns=[Column("tenant", STRING_TYPE), Column("id", UUID_TYPE), Column("label", STRING_TYPE)],
        )
        assert _made(schema).clustering_fields == ["tenant", "id"]

    def test_a_table_keyed_by_a_date_is_clustered_by_it(self) -> None:
        schema = TableSchema(
            name="things",
            primary_key=("date_due", "id"),
            columns=[Column("date_due", DATE_TYPE), Column("id", STRING_TYPE), Column("label", STRING_TYPE)],
        )
        assert _made(schema).clustering_fields == ["date_due", "id"]

    def test_no_more_than_four_columns_and_none_bigquery_cannot_cluster_by(self) -> None:
        names = ["a", "b", "c", "d", "e"]
        schema = TableSchema(
            name="things",
            primary_key=("blob", *names),
            columns=[Column("blob", BYTES_TYPE), *(Column(name, STRING_TYPE) for name in names)],
        )
        assert _made(schema).clustering_fields == ["a", "b", "c", "d"]


class TestAStoredTable:
    def test_a_table_as_declared_is_changed_in_nothing(self) -> None:
        assert _checked(_schema()).updates == []

    def test_a_new_nullable_column_is_added(self) -> None:
        dataset = _checked(_schema(Column("note", STRING_TYPE, nullable=True)))
        assert _shape(dataset.tables["things"].schema[-1]) == ("note", "STRING", "NULLABLE", None, None, None)

    def test_a_new_required_column_with_no_default_is_refused(self) -> None:
        with pytest.raises(BigQueryStoreFormatError, match=r"required and have no default.*\['note'\]"):
            _checked(_schema(Column("note", STRING_TYPE)))

    def test_a_new_defaulted_column_is_stored_nullable_with_its_default(self) -> None:
        # BigQuery adds a column only as nullable and without a default; the default is set afterwards
        schema = _schema(
            Column("tries", INT_TYPE, server_default="0"),
            Column("amount", NUMERIC_TYPE, precision=12, scale=2, nullable=True, server_default="0"),
        )
        assert [_shape(field) for field in _checked(schema).tables["things"].schema[2:]] == [
            ("tries", "INTEGER", "NULLABLE", None, None, "0"),
            ("amount", "NUMERIC", "NULLABLE", 12, 2, "0"),
        ]

    def test_a_column_stored_without_its_declared_default_is_refused(self) -> None:
        schema = _schema(Column("tries", INT_TYPE, server_default="0"))
        with pytest.raises(BigQueryStoreFormatError, match=r"without the default the schema declares: \['tries'\]"):
            _checked(schema, bigquery.SchemaField("tries", "INTEGER"))

    def test_a_column_stored_with_its_default_adds_nothing(self) -> None:
        schema = _schema(Column("tries", INT_TYPE, server_default="0"))
        dataset = _checked(schema, bigquery.SchemaField("tries", "INTEGER", default_value_expression="0"))
        assert dataset.updates == []

    def test_a_stored_column_the_schema_does_not_declare_is_refused(self) -> None:
        with pytest.raises(BigQueryStoreFormatError, match="legacy"):
            _checked(_schema(), bigquery.SchemaField("legacy", "STRING"))

    def test_a_column_stored_under_another_type_is_refused(self) -> None:
        with pytest.raises(BigQueryStoreFormatError, match="'n'"):
            _checked(_schema(Column("n", INT_TYPE, nullable=True)), bigquery.SchemaField("n", "STRING"))

    def test_a_numeric_stored_at_another_precision_is_refused(self) -> None:
        schema = _schema(Column("amount", NUMERIC_TYPE, precision=12, scale=2, nullable=True))
        with pytest.raises(BigQueryStoreFormatError, match="amount"):
            _checked(schema, bigquery.SchemaField("amount", "NUMERIC", precision=10, scale=2))

    def test_a_scalar_stored_as_an_array_is_refused(self) -> None:
        with pytest.raises(BigQueryStoreFormatError, match="'n'"):
            _checked(
                _schema(Column("n", INT_TYPE, nullable=True)), bigquery.SchemaField("n", "INTEGER", mode="REPEATED")
            )

    def test_the_type_names_bigquery_answers_with_are_the_ones_declared(self) -> None:
        schema = _schema(
            Column("n", INT_TYPE, nullable=True),
            Column("flag", BOOL_TYPE, nullable=True),
            Column("embedding", VECTOR_TYPE, vector_dim=3, nullable=True),
        )
        dataset = _checked(
            schema,
            bigquery.SchemaField("n", "INT64"),
            bigquery.SchemaField("flag", "BOOL"),
            bigquery.SchemaField("embedding", "FLOAT64", mode="REPEATED"),
        )
        assert dataset.updates == []


class TestDeclaredUnique:
    def test_a_table_declaring_nothing_unique_has_none(self) -> None:
        assert declared_unique(_schema()) == []

    def test_a_constraint_judges_every_row(self) -> None:
        schema = _schema(unique_constraints=(UniqueConstraint("things_label_key", "label"),))
        assert declared_unique(schema) == [("things_label_key", ("label",), None, False)]

    def test_a_partial_index_carries_its_condition_in_googlesql(self) -> None:
        schema = _schema(
            Column("n", INT_TYPE, nullable=True),
            indexes=(Index("things_live", "label", "n", unique=True, where="n::text <> ''"),),
        )
        assert declared_unique(schema) == [("things_live", ("label", "n"), "CAST(n AS STRING) <> ''", False)]

    def test_an_index_may_declare_nulls_not_distinct(self) -> None:
        schema = _schema(indexes=(Index("things_label_key", "label", unique=True, nulls_not_distinct=True),))
        assert declared_unique(schema) == [("things_label_key", ("label",), None, True)]

    def test_an_index_that_is_not_unique_is_not_one(self) -> None:
        assert declared_unique(_schema(indexes=(Index("things_label", "label"),))) == []


class TestEnsure:
    def test_a_table_the_dataset_lacks_is_created_as_declared_with_its_lock_table(self) -> None:
        dataset = _Dataset()
        schema = _schema(Column("seen", DATETIMETZ_TYPE, server_default="now()"), unique_constraints=_UNIQUE)
        ensure_table(dataset, _REFERENCE, "things", schema)  # type: ignore[arg-type]
        assert dataset.created == ["things", "things__tt3_lock"]
        made = dataset.tables["things"]
        assert [field.name for field in made.schema] == ["id", "label", "seen"]
        assert made.clustering_fields == ["id"]
        # an empty table holds no value twice: nothing is read to find that out
        assert len(dataset.labels("things", "tt3_unique_")) == 1
        assert dataset.statements("SELECT", "ALTER", "UPDATE") == []
        assert len(dataset.statements("INSERT `proj.ds.things__tt3_lock`")) == 1

    def test_a_table_held_as_declared_is_left_as_it_is(self) -> None:
        dataset = _held(_schema())
        ensure_table(dataset, _REFERENCE, "things", _schema())  # type: ignore[arg-type]
        assert dataset.created == []
        assert dataset.updates == []
        assert dataset.statements("SELECT", "ALTER", "UPDATE") == []

    def test_a_table_another_store_created_first_is_checked(self) -> None:
        dataset = _held(_schema())
        held = dataset.tables.pop("things")
        found = iter([None, held])

        def get_table(reference: bigquery.TableReference) -> bigquery.Table:
            if reference.table_id != "things":
                return dataset.tables[reference.table_id]
            table = next(found)
            if table is None:
                dataset.hold(held)
                raise google_refusal(google_exceptions.NotFound, "no table things")
            return table

        dataset.get_table = get_table  # type: ignore[method-assign]
        ensure_table(dataset, _REFERENCE, "things", _schema())  # type: ignore[arg-type]
        assert dataset.created == []

    def test_a_new_nullable_column_is_added(self) -> None:
        schema = _schema(Column("note", STRING_TYPE, nullable=True))
        dataset = _held(schema, without=("note",))
        ensure_table(dataset, _REFERENCE, "things", schema)  # type: ignore[arg-type]
        assert dataset.updates == [("things", ["schema", "labels"])]
        assert [field.name for field in dataset.tables["things"].schema] == ["id", "label", "note"]
        assert dataset.statements("ALTER", "UPDATE") == []
        assert dataset.labels("things", "tt3_fill_") == []

    def test_a_new_defaulted_column_is_added_then_given_its_default_then_filled(self) -> None:
        schema = _schema(Column("tries", INT_TYPE, server_default="0"))
        dataset = _held(schema, without=("tries",))
        ensure_table(dataset, _REFERENCE, "things", schema)  # type: ignore[arg-type]
        assert _shape(dataset.tables["things"].schema[-1]) == ("tries", "INTEGER", "NULLABLE", None, None, "0")
        assert dataset.statements("ALTER", "UPDATE") == [
            "ALTER TABLE `things` ALTER COLUMN `tries` SET DEFAULT 0",
            "UPDATE `things` SET `tries` = 0 WHERE `tries` IS NULL",
        ]
        # the label that the column awaited its default went on with the column and came off after the fill
        assert dataset.updates == [("things", ["schema", "labels"]), ("things", ["labels"])]
        assert dataset.labels("things", "tt3_fill_") == []

    def test_a_default_another_store_left_unfinished_is_finished(self) -> None:
        schema = _schema(Column("tries", INT_TYPE, server_default="0"))
        first = _held(schema, without=("tries",))
        first.refusals["ALTER"] = [google_refusal(google_exceptions.ServiceUnavailable, "gone")]
        with pytest.raises(google_exceptions.ServiceUnavailable):
            ensure_table(first, _REFERENCE, "things", schema)  # type: ignore[arg-type]
        assert len(first.labels("things", "tt3_fill_")) == 1
        first.queries.clear()
        ensure_table(first, _REFERENCE, "things", schema)  # type: ignore[arg-type]
        assert first.statements("ALTER", "UPDATE") == [
            "ALTER TABLE `things` ALTER COLUMN `tries` SET DEFAULT 0",
            "UPDATE `things` SET `tries` = 0 WHERE `tries` IS NULL",
        ]
        assert first.labels("things", "tt3_fill_") == []

    def test_the_fill_waits_for_the_tables_other_writers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(time, "sleep", lambda seconds: None)
        schema = _schema(Column("tries", INT_TYPE, server_default="0"))
        dataset = _held(schema, without=("tries",))
        abort = "Transaction is aborted due to concurrent update against table proj:ds.things"
        dataset.refusals["UPDATE `things` SET"] = [google_refusal(google_exceptions.BadRequest, abort)] * 2
        ensure_table(dataset, _REFERENCE, "things", schema)  # type: ignore[arg-type]
        assert len(dataset.statements("UPDATE `things` SET")) == 3
        assert dataset.labels("things", "tt3_fill_") == []

    def test_a_fill_bigquery_refuses_leaves_its_label_for_the_next_store(self) -> None:
        schema = _schema(Column("tries", INT_TYPE, server_default="0"))
        dataset = _held(schema, without=("tries",))
        dataset.refusals["UPDATE `things` SET"] = [google_refusal(google_exceptions.BadRequest, "no")]
        with pytest.raises(google_exceptions.BadRequest):
            ensure_table(dataset, _REFERENCE, "things", schema)  # type: ignore[arg-type]
        assert len(dataset.labels("things", "tt3_fill_")) == 1

    def test_a_unique_constraint_the_stored_rows_keep_is_recorded_and_read_for_once(self) -> None:
        schema = _schema(unique_constraints=_UNIQUE)
        dataset = _held(schema)
        ensure_table(dataset, _REFERENCE, "things", schema)  # type: ignore[arg-type]
        ensure_table(dataset, _REFERENCE, "things", schema)  # type: ignore[arg-type]
        assert dataset.statements("SELECT") == [
            "SELECT 1 FROM `things` WHERE `label` IS NOT NULL GROUP BY `label` HAVING COUNT(*) > 1 LIMIT 1"
        ]
        assert len(dataset.labels("things", "tt3_unique_")) == 1

    def test_a_unique_constraint_over_rows_that_share_a_value_is_refused_naming_it(self) -> None:
        schema = _schema(unique_constraints=_UNIQUE)
        dataset = _held(schema)
        dataset.answers["HAVING COUNT(*) > 1"] = [(1,)]
        with pytest.raises(BigQueryStoreFormatError, match="'things_label_key' unique in table 'things'"):
            ensure_table(dataset, _REFERENCE, "things", schema)  # type: ignore[arg-type]
        assert dataset.labels("things", "tt3_unique_") == []

    def test_a_unique_constraint_declared_anew_is_read_for_again(self) -> None:
        dataset = _held(_schema(unique_constraints=_UNIQUE))
        ensure_table(dataset, _REFERENCE, "things", _schema(unique_constraints=_UNIQUE))  # type: ignore[arg-type]
        wider = _schema(
            Column("n", INT_TYPE, nullable=True),
            unique_constraints=(UniqueConstraint("things_label_key", "label", "n"),),
        )
        ensure_table(dataset, _REFERENCE, "things", wider)  # type: ignore[arg-type]
        assert len(dataset.statements("SELECT")) == 2

    def test_a_change_another_store_overtook_is_made_on_the_table_as_it_is_now(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        schema = _schema(Column("note", STRING_TYPE, nullable=True))
        dataset = _held(schema, without=("note",))
        dataset.overtaken = 2
        with caplog.at_level("INFO"):
            ensure_table(dataset, _REFERENCE, "things", schema)  # type: ignore[arg-type]
        assert [field.name for field in dataset.tables["things"].schema] == ["id", "label", "note"]
        # each time it was overtaken is on record: a setup that waited leaves a trace
        again = [record for record in caplog.records if "read again to add its columns" in record.getMessage()]
        assert len(again) == 2

    def test_a_table_other_stores_keep_changing_is_given_up_on(self) -> None:
        schema = _schema(Column("note", STRING_TYPE, nullable=True))
        dataset = _held(schema, without=("note",))
        dataset.overtaken = 50
        with pytest.raises(google_exceptions.PreconditionFailed):
            ensure_table(dataset, _REFERENCE, "things", schema)  # type: ignore[arg-type]

    def test_a_table_held_in_another_shape_is_refused_and_not_changed(self) -> None:
        dataset = _held(_schema(Column("legacy", STRING_TYPE, nullable=True)))
        with pytest.raises(BigQueryStoreFormatError, match="legacy"):
            ensure_table(dataset, _REFERENCE, "things", _schema())  # type: ignore[arg-type]
        assert dataset.updates == []


def test_refuse_stored_duplicates_reads_the_table_once_for_a_constraint() -> None:
    """``_refuse_stored_duplicates`` groups the stored rows once for each constraint or unique index the table was
    not yet checked for, by the rows that constraint judges, and never again once the table is labelled."""
    schema = _schema(
        Column("n", INT_TYPE, nullable=True),
        unique_constraints=_UNIQUE,
        indexes=(
            Index("things_live", "label", "n", unique=True, where="n > 0"),
            Index("things_n_key", "n", unique=True, nulls_not_distinct=True),
        ),
    )
    dataset = _held(schema)
    ensure_table(dataset, _REFERENCE, "things", schema)  # type: ignore[arg-type]
    ensure_table(dataset, _REFERENCE, "things", schema)  # type: ignore[arg-type]
    assert dataset.statements("SELECT") == [
        "SELECT 1 FROM `things` WHERE `label` IS NOT NULL GROUP BY `label` HAVING COUNT(*) > 1 LIMIT 1",
        "SELECT 1 FROM `things` WHERE `label` IS NOT NULL AND `n` IS NOT NULL AND (n > 0) "
        "GROUP BY `label`, `n` HAVING COUNT(*) > 1 LIMIT 1",
        "SELECT 1 FROM `things` GROUP BY `n` HAVING COUNT(*) > 1 LIMIT 1",
    ]
    assert len(dataset.labels("things", "tt3_unique_")) == 3


def test_fill_default_writes_only_the_rows_stored_before_the_column() -> None:
    """``_fill_default`` sets the new column's default, then writes that value into the rows that hold none: the
    rows stored before the column was added, and no row a writer has since given a value."""
    schema = _schema(Column("seen", DATETIMETZ_TYPE, server_default="now()"))
    dataset = _held(schema, without=("seen",))
    ensure_table(dataset, _REFERENCE, "things", schema)  # type: ignore[arg-type]
    assert dataset.statements("ALTER", "UPDATE") == [
        "ALTER TABLE `things` ALTER COLUMN `seen` SET DEFAULT CURRENT_TIMESTAMP()",
        "UPDATE `things` SET `seen` = CURRENT_TIMESTAMP() WHERE `seen` IS NULL",
    ]
    ensure_table(dataset, _REFERENCE, "things", schema)  # type: ignore[arg-type]
    assert len(dataset.statements("UPDATE")) == 1
