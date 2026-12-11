"""a statement's columns as the warehouse describes its result: never read from the catalogue.

A caller that needs a relation's columns and types (a capture writing each table's rows under its own schema) asks the
relation itself: a statement that returns no rows (``SELECT * FROM <relation> WHERE 1 = 0``) and the description the
warehouse sends with every result, its columns in the statement's order, each with its type code and type modifier.
The catalogue (Redshift's ``svv_columns``, ``information_schema.columns``) is a join over every relation the login can
see and resolves each late-binding view; on Redshift it is the read that stalls (2026-12-09: two captures and a
rehearsal cancelled at their own 300 s statement timeout while reading it; this package's Redshift driver exists
because ``information_schema.columns`` never completed over asyncpg). A statement of no rows reads no row of the
relation.

:func:`redshift_statement_columns` turns ``redshift_connector``'s description (name and type code per column) and the
type modifiers its row description carries into :class:`StatementColumn`, each type named as Redshift's catalogue
names it (``character varying``, ``timestamp without time zone``), so a caller moving off the catalogue keys on the
same names.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

__all__ = ["StatementColumn", "redshift_statement_columns"]

#: each Redshift type code (its ``pg_type`` oid, ``redshift_connector.utils.oids.RedshiftOID``) a result column may
#: carry, named as the catalogue's ``data_type`` names it (``svv_columns``, ``information_schema.columns``). A code
#: not here is answered with no name, never a guess.
_REDSHIFT_TYPE_NAMES: Final[Mapping[int, str]] = {
    16: "boolean",
    20: "bigint",
    21: "smallint",
    23: "integer",
    25: "text",
    700: "real",
    701: "double precision",
    1042: "character",
    1043: "character varying",
    1082: "date",
    1083: "time without time zone",
    1114: "timestamp without time zone",
    1184: "timestamp with time zone",
    1266: "time with time zone",
    1700: "numeric",
    3000: "geometry",
    4000: "super",
}

#: the type codes whose modifier holds a precision and a scale (``numeric(p, s)``)
_NUMERIC: Final = 1700

#: the type codes whose modifier holds a declared length (``character varying(n)``, ``character(n)``)
_CHARACTER: Final = frozenset({1042, 1043})

#: what the server adds to every type modifier it sends (Postgres' ``VARHDRSZ``, which Redshift keeps)
_MODIFIER_HEADER: Final = 4


@dataclass(frozen=True, slots=True)
class StatementColumn:
    """one column of a statement's result, as the warehouse described it.

    :ivar name: the column's name as the result labels it
    :ivar type_code: the warehouse's code for its type (Redshift: the ``pg_type`` oid)
    :ivar type_name: the type as the warehouse's catalogue names it (``character varying``); None for a code this
        module does not know, so a caller refuses it by name rather than reading a guess
    :ivar precision: a ``numeric``'s declared precision; None for any other type or a numeric declared without one
    :ivar scale: a ``numeric``'s declared scale; None as for ``precision``
    :ivar length: a character type's declared length; None for any other type or one the server sent without one
    """

    name: str
    type_code: int
    type_name: str | None
    precision: int | None = None
    scale: int | None = None
    length: int | None = None


def _column(name: Any, type_code: int, modifier: int | None) -> StatementColumn:
    """one described column, its modifier decoded as Postgres encodes it (Redshift keeps the encoding).

    :param name: the result's label (``redshift_connector`` gives bytes for a label it could not decode)
    :ptype name: Any
    :param type_code: the type's oid
    :ptype type_code: int
    :param modifier: the type modifier the row description carries, or None when the driver kept none
    :ptype modifier: int | None
    :return: the column
    :rtype: StatementColumn
    """
    declared = modifier - _MODIFIER_HEADER if modifier is not None and modifier >= _MODIFIER_HEADER else None
    numeric = type_code == _NUMERIC and declared is not None
    return StatementColumn(
        name=name.decode() if isinstance(name, bytes) else str(name),
        type_code=type_code,
        type_name=_REDSHIFT_TYPE_NAMES.get(type_code),
        precision=(declared >> 16) & 0xFFFF if numeric and declared is not None else None,
        scale=declared & 0xFFFF if numeric and declared is not None else None,
        length=declared if type_code in _CHARACTER else None,
    )


def redshift_statement_columns(
    description: Sequence[Sequence[Any]], modifiers: Sequence[int] | None
) -> tuple[StatementColumn, ...]:
    """a Redshift statement's columns, from ``redshift_connector``'s description of its result.

    :param description: the cursor's ``description``: per column, its name then its type code (DB-API's first two
        fields; ``redshift_connector`` leaves the size, precision and scale fields ``None``)
    :ptype description: Sequence[Sequence[Any]]
    :param modifiers: the type modifier of each column, in the same order, from the result's row description
        (:func:`~threetears.datasources.drivers._redshift_connector_internals.result_type_modifiers`); None when the
        driver kept none, which leaves every precision, scale and length None
    :ptype modifiers: Sequence[int] | None
    :return: the columns, in the statement's order
    :rtype: tuple[StatementColumn, ...]
    :raises ValueError: when ``modifiers`` names another number of columns than ``description``
    """
    if modifiers is not None and len(modifiers) != len(description):
        raise ValueError(
            f"the row description names {len(modifiers)} columns and the cursor's description {len(description)}"
        )
    return tuple(
        _column(entry[0], int(entry[1]), None if modifiers is None else modifiers[at])
        for at, entry in enumerate(description)
    )
