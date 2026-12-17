"""a statement's columns decoded from ``redshift_connector``'s description: each type named as the catalogue names it,
a ``numeric``'s precision and scale and a character type's length from the row description's type modifier."""

from __future__ import annotations

import pytest
from redshift_connector.utils.oids import RedshiftOID

from threetears.datasources.drivers.statement_columns import StatementColumn, redshift_statement_columns

#: every type the catalogue names, as ``svv_columns.data_type`` spells it, against the code a result carries for it
_NAMED = [
    (RedshiftOID.BOOLEAN, "boolean"),
    (RedshiftOID.BIGINT, "bigint"),
    (RedshiftOID.SMALLINT, "smallint"),
    (RedshiftOID.INTEGER, "integer"),
    (RedshiftOID.TEXT, "text"),
    (RedshiftOID.REAL, "real"),
    (RedshiftOID.FLOAT, "double precision"),
    (RedshiftOID.BPCHAR, "character"),
    (RedshiftOID.VARCHAR, "character varying"),
    (RedshiftOID.DATE, "date"),
    (RedshiftOID.TIME, "time without time zone"),
    (RedshiftOID.TIMESTAMP, "timestamp without time zone"),
    (RedshiftOID.TIMESTAMPTZ, "timestamp with time zone"),
    (RedshiftOID.TIMETZ, "time with time zone"),
    (RedshiftOID.NUMERIC, "numeric"),
    (RedshiftOID.GEOMETRY, "geometry"),
    (RedshiftOID.SUPER, "super"),
]


@pytest.mark.parametrize(("code", "name"), _NAMED)
def test_each_type_code_is_named_as_the_catalogue_names_it(code: int, name: str) -> None:
    (column,) = redshift_statement_columns([("c", int(code), None, None, None, None, None)], [-1])
    assert column == StatementColumn(name="c", type_code=int(code), type_name=name)


def test_a_numerics_precision_and_scale_and_a_character_types_length_come_from_the_modifier() -> None:
    columns = redshift_statement_columns(
        [("n", 1700), ("v", 1043), ("c", 1042), ("bare", 1700), ("i", 23)],
        [((38 << 16) | 10) + 4, 256 + 4, 2 + 4, -1, -1],
    )
    assert [(c.precision, c.scale, c.length) for c in columns] == [
        (38, 10, None),
        (None, None, 256),
        (None, None, 2),
        (None, None, None),
        (None, None, None),
    ]


def test_a_code_it_does_not_know_is_answered_with_no_name_never_a_guess() -> None:
    (column,) = redshift_statement_columns([("x", int(RedshiftOID.INTERVAL))], None)
    assert column.type_name is None and column.type_code == int(RedshiftOID.INTERVAL)


def test_no_modifiers_leave_every_size_unknown_and_a_bytes_label_is_decoded() -> None:
    (column,) = redshift_statement_columns([(b"share", 1700)], None)
    assert column == StatementColumn(name="share", type_code=1700, type_name="numeric")


def test_modifiers_of_another_width_are_refused() -> None:
    with pytest.raises(ValueError, match="names 1 columns and the cursor's description 2"):
        redshift_statement_columns([("a", 23), ("b", 23)], [-1])
