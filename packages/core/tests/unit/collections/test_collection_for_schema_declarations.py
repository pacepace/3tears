"""a factory-built collection carries its schema's write-generation declaration, and is the caller's class.

``collection_for_schema`` builds a class per table described as data. The class reads its
``write_generation`` from the schema whichever declaration it is (switched on, kept in L2, opted out with
its reason), and says it is defined in the module that built it, so a census of a consumer's modules
counts it as the consumer's.
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

import pytest

from threetears.core.collections.generation import (
    WRITE_GENERATION,
    NoWriteGeneration,
    UndeclaredWriteGeneration,
    WriteGenerationDeclaration,
    tables_with_write_generation,
)
from threetears.core.collections.schema_backed import (
    STRING_TYPE,
    Column,
    SchemaBackedCollection,
    TableSchema,
    collection_for_schema,
)
from threetears.core.ddl.row_epoch import ROW_STAMPED
from threetears.core.exceptions import SplitTenancyError
from threetears.core.collections.epoch_change import ChangedRow
from threetears.core.tenancy import (
    TENANCY_UNDECLARED,
    TENANT_BY_SCHEMA,
    Tenancy,
    no_tenant,
    rows_with_tenants,
    tenant_column,
    value_tenant,
)
from threetears.enforcement.collection_census.census import census
from threetears.core.testing.l1_tables import TEST_L1_TABLE


def _schema(name: str, declared: WriteGenerationDeclaration) -> TableSchema:
    return TableSchema(
        name=name,
        primary_key="id",
        columns=[Column("id", STRING_TYPE)],
        write_generation=declared,
        l1_eviction=TEST_L1_TABLE,
    )


def test_an_opt_out_with_its_reason_reaches_the_built_class() -> None:
    built = collection_for_schema(_schema("factory_opted_out", NoWriteGeneration("written every second")))
    assert built.write_generation == NoWriteGeneration("written every second")


def test_a_switched_on_schema_s_class_is_switched_on_and_registered() -> None:
    built = collection_for_schema(_schema("factory_switched_on", WRITE_GENERATION))
    assert built.write_generation is WRITE_GENERATION
    assert "factory_switched_on" in tables_with_write_generation()


def test_an_undeclared_schema_s_class_is_undeclared() -> None:
    built = collection_for_schema(
        TableSchema(
            name="factory_undeclared", primary_key="id", columns=[Column("id", STRING_TYPE)], l1_eviction=TEST_L1_TABLE
        )
    )
    assert isinstance(built.write_generation, UndeclaredWriteGeneration)


def test_the_built_class_is_the_caller_s() -> None:
    built = collection_for_schema(_schema("factory_module", WRITE_GENERATION))
    assert built.__module__ == __name__
    assert collection_for_schema(_schema("factory_named", WRITE_GENERATION), module="consumer.tables").__module__ == (
        "consumer.tables"
    )


def test_a_census_of_a_consumer_s_modules_counts_its_factory_built_classes(tmp_path: Path) -> None:
    package = tmp_path / "consumer_reports_census"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "tables.py").write_text(
        textwrap.dedent(
            """
            from threetears.core.collections.generation import NoWriteGeneration
            from threetears.core.collections.schema_backed import STRING_TYPE, Column, TableSchema, collection_for_schema

            Votes = collection_for_schema(
                TableSchema(
                    name="consumer_votes",
                    primary_key="id",
                    columns=[Column("id", STRING_TYPE)],
                    write_generation=NoWriteGeneration("reloaded whole every night"),
                )
            )
            """
        )
    )
    found = census([tmp_path])
    assert found["import_failures"] == []
    [record] = [record for record in found["classes"] if record["table"] == "consumer_votes"]
    assert record["name"].startswith("consumer_reports_census.tables.")
    assert (record["declaration"], record["reason"]) == ("opted_out", "reloaded whole every night")
    assert record["tenancy"] == "undeclared", "a table that declares no tenancy is classified, and listed"


def test_a_tenant_column_rides_with_every_changed_row_and_names_its_tenant() -> None:
    schema = TableSchema(
        name="factory_tenanted",
        primary_key="id",
        columns=[Column("id", STRING_TYPE), Column("customer_id", STRING_TYPE)],
        write_generation=WRITE_GENERATION,
        tenancy=tenant_column("customer_id"),
        l1_eviction=TEST_L1_TABLE,
    )
    built = collection_for_schema(schema)
    assert built.tenancy == tenant_column("customer_id")
    assert "customer_id" in built.invalidation_columns, "so every record and note carries it"
    stamped = rows_with_tenants(
        built.tenancy, [ChangedRow(ids=["1"], columns={"customer_id": "c-9"}), ChangedRow(ids=["2"], tenant="s-x")]
    )
    assert stamped is not None
    assert [row.tenant for row in stamped] == [value_tenant("c-9"), "s-x"], "a tenant its writer named is kept"
    assert rows_with_tenants(built.tenancy, None) is None, "a whole-table change names no tenant: _all"


def test_a_platform_wide_table_says_why_and_an_undeclared_one_is_undeclared() -> None:
    with pytest.raises(ValueError, match="reason"):
        no_tenant(" ")
    assert collection_for_schema(_schema("factory_untenanted", WRITE_GENERATION)).tenancy == TENANCY_UNDECLARED


def _tenanted_schema(name: str, tenancy: Tenancy, *, epoch: bool) -> TableSchema:
    """a table with a tenant column, declaring ``tenancy``, carrying a row epoch (a restore declaration) or not."""
    return TableSchema(
        name=name,
        primary_key="id",
        columns=[Column("id", STRING_TYPE), Column("customer_id", STRING_TYPE)],
        write_generation=WRITE_GENERATION,
        tenancy=tenancy,
        row_epoch=ROW_STAMPED if epoch else None,
        l1_eviction=TEST_L1_TABLE,
    )


def _class_over(table: TableSchema, tenancy: Tenancy | None) -> type[SchemaBackedCollection[Any]]:
    """a collection class over ``table``, declaring ``tenancy`` on the class too (``None``: only the schema)."""
    body: dict[str, Any] = {"schema": table}
    if tenancy is not None:
        body["tenancy"] = tenancy
    built: type[SchemaBackedCollection[Any]] = type(f"Over_{table.name}", (SchemaBackedCollection,), body)
    return built


_PLATFORM = no_tenant("platform-wide")


class TestAClassAndItsSchemaDeclareOneTenancy:
    """the class's tenancy keys its pod's reader and live writes; its schema's keys the restore declaration. Two that
    would key a table's changes two ways are refused at class definition."""

    @pytest.mark.parametrize(
        ("schema_says", "class_says"),
        [
            (_PLATFORM, TENANT_BY_SCHEMA),
            (TENANT_BY_SCHEMA, _PLATFORM),
            (tenant_column("customer_id"), TENANT_BY_SCHEMA),
            (tenant_column("customer_id"), tenant_column("id")),
        ],
        ids=["none-vs-schema", "schema-vs-none", "column-vs-schema", "column-vs-other-column"],
    )
    @pytest.mark.parametrize("epoch", [True, False], ids=["epoch", "no-epoch"])
    def test_two_that_disagree_are_refused(self, schema_says: Tenancy, class_says: Tenancy, epoch: bool) -> None:
        table = _tenanted_schema(f"split_{class_says.kind}_{schema_says.kind}_{epoch}", schema_says, epoch=epoch)
        with pytest.raises(SplitTenancyError, match="declare the tenancy once, on the TableSchema"):
            _class_over(table, class_says)

    def test_a_by_schema_class_over_an_epoch_table_declaring_none_is_refused(self) -> None:
        """its restore declaration names none: restored records go on _all, its pod reads s-<schema> alone."""
        table = _tenanted_schema("split_class_only_schema", TENANCY_UNDECLARED, epoch=True)
        with pytest.raises(SplitTenancyError, match="declares none"):
            _class_over(table, TENANT_BY_SCHEMA)

    @pytest.mark.parametrize(
        "tenancy", [TENANT_BY_SCHEMA, tenant_column("customer_id"), _PLATFORM], ids=["schema", "column", "none"]
    )
    @pytest.mark.parametrize("on_class", [True, False], ids=["both", "schema-only"])
    def test_one_declaration_of_each_kind_is_accepted(self, tenancy: Tenancy, on_class: bool) -> None:
        table = _tenanted_schema(f"one_{tenancy.kind}_{on_class}", tenancy, epoch=True)
        assert _class_over(table, tenancy if on_class else None).tenancy == tenancy

    def test_a_platform_reason_worded_otherwise_is_the_same_declaration(self) -> None:
        table = _tenanted_schema("one_none_reworded", _PLATFORM, epoch=True)
        assert _class_over(table, no_tenant("shared by every customer")).tenancy.kind == "none"

    @pytest.mark.parametrize("tenancy", [tenant_column("customer_id"), _PLATFORM], ids=["column", "none"])
    def test_a_class_only_tenancy_whose_reader_reads_all_is_accepted(self, tenancy: Tenancy) -> None:
        """restored on _all, which a column or platform table's reader reads too (the hub's platform tables)."""
        table = _tenanted_schema(f"class_only_{tenancy.kind}", TENANCY_UNDECLARED, epoch=True)
        assert _class_over(table, tenancy).tenancy == tenancy

    def test_a_class_only_by_schema_tenancy_over_a_table_with_no_epoch_is_accepted(self) -> None:
        """no restore declaration is written, so nothing keys the table by the schema's."""
        table = _tenanted_schema("class_only_schema_no_epoch", TENANCY_UNDECLARED, epoch=False)
        assert _class_over(table, TENANT_BY_SCHEMA).tenancy == TENANT_BY_SCHEMA
