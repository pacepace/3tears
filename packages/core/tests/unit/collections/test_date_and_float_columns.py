"""A calendar date and a float are column types every tier reads as what they are.

The contracts. A ``date`` column holds a ``datetime.date`` and never a ``datetime``: it is written from a ``date`` or
its ISO text, a ``datetime`` is refused (the day an instant falls on depends on a zone the column does not hold), and
it reads back a ``date`` whether the tier answered a ``date``, ISO text, or the instant a transport that goes by the
column's name made of that text. A ``float`` column holds a ``float``: it is written from a ``float``, an ``int`` or
a ``Decimal`` and reads back a ``float``; a ``bool`` is refused. Neither falls to a default written for text: a date
is cast ``date`` and a float ``float8``. A date may be a key and a filter operand; a float is a value only.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
import sqlalchemy as sa

from threetears.core.backends import schema_sql
from threetears.core.backends.row_filter import RowFilter, checked
from threetears.core.collections.copy_follower import typed_text
from threetears.core.collections.schema_backed import (
    DATE_TYPE,
    FLOAT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
    rail_text,
    schema_field_types,
)

_DAY = Column("day", DATE_TYPE, nullable=True)
_RATIO = Column("ratio", FLOAT_TYPE, nullable=True)
_SCHEMA = TableSchema(
    name="readings",
    primary_key=("id",),
    columns=[Column("id", STRING_TYPE), _DAY, _RATIO],
)


class TestTheTags:
    def test_the_tags_are_the_plain_words(self) -> None:
        assert DATE_TYPE == "date"
        assert FLOAT_TYPE == "float"

    def test_a_row_holds_a_date_and_a_float(self) -> None:
        types = schema_field_types(_SCHEMA)
        assert types["day"] is date
        assert types["ratio"] is float

    def test_the_l1_table_declares_a_date_and_a_double(self) -> None:
        table = _SCHEMA.to_sqlalchemy_table(sa.MetaData())
        assert isinstance(table.c.day.type, sa.Date)
        assert isinstance(table.c.ratio.type, sa.Float)
        assert table.c.ratio.type.precision == 53


class TestCasts:
    def test_a_date_is_cast_as_a_date(self) -> None:
        assert schema_sql.sql_cast(DATE_TYPE) == "date"

    def test_a_float_is_cast_in_one_word(self) -> None:
        # one word: the SQLite store strips a cast as one word
        assert schema_sql.sql_cast(FLOAT_TYPE) == "float8"

    def test_a_date_binds_in_an_array_and_a_float_does_not(self) -> None:
        assert schema_sql.key_array_type(_SCHEMA, "day") == "date[]"
        assert schema_sql.key_array_type(_SCHEMA, "ratio") is None


class TestWritingADate:
    def test_a_date_is_kept(self) -> None:
        assert schema_sql.normalize_write_value(_DAY, date(2026, 11, 3)) == date(2026, 11, 3)

    def test_iso_text_is_read_as_its_date(self) -> None:
        written = schema_sql.normalize_write_value(_DAY, "2026-11-03")
        assert written == date(2026, 11, 3)
        assert type(written) is date

    def test_an_instant_is_refused(self) -> None:
        with pytest.raises(TypeError, match="day"):
            schema_sql.normalize_write_value(_DAY, datetime(2026, 11, 3, 12, 0, tzinfo=UTC))

    def test_text_that_is_no_date_is_refused(self) -> None:
        with pytest.raises(ValueError):
            schema_sql.normalize_write_value(_DAY, "next tuesday")

    def test_none_is_kept(self) -> None:
        assert schema_sql.normalize_write_value(_DAY, None) is None


class TestReadingADate:
    def test_a_date_is_kept(self) -> None:
        assert schema_sql.normalize_read_value(_DAY, date(2026, 11, 3)) == date(2026, 11, 3)

    def test_iso_text_reads_as_its_date(self) -> None:
        read = schema_sql.normalize_read_value(_DAY, "2026-11-03")
        assert read == date(2026, 11, 3)
        assert type(read) is date

    def test_an_instant_a_transport_made_of_it_reads_as_its_date(self) -> None:
        read = schema_sql.normalize_read_value(_DAY, datetime(2026, 11, 3, tzinfo=UTC))
        assert read == date(2026, 11, 3)
        assert type(read) is date

    def test_none_is_kept(self) -> None:
        assert schema_sql.normalize_read_value(_DAY, None) is None

    def test_the_l2_payload_reads_as_its_date(self) -> None:
        read = schema_sql.decode_l2_value(_DAY, "2026-11-03")
        assert read == date(2026, 11, 3)
        assert type(read) is date


class TestWritingAFloat:
    def test_a_float_is_kept(self) -> None:
        assert schema_sql.normalize_write_value(_RATIO, 0.25) == 0.25

    @pytest.mark.parametrize("given", [3, Decimal("3")])
    def test_a_whole_number_is_stored_as_a_float(self, given: object) -> None:
        written = schema_sql.normalize_write_value(_RATIO, given)
        assert written == 3.0
        assert type(written) is float

    def test_a_bool_is_refused(self) -> None:
        with pytest.raises(TypeError, match="ratio"):
            schema_sql.normalize_write_value(_RATIO, True)

    def test_text_is_refused(self) -> None:
        with pytest.raises(TypeError, match="ratio"):
            schema_sql.normalize_write_value(_RATIO, "0.25")

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), Decimal("NaN")])
    def test_a_float_that_is_no_finite_number_is_refused(self, value: float | Decimal) -> None:
        """Flips if a NaN or an infinity is written: the SQLite store reads a NaN back as NULL, the others keep it."""
        with pytest.raises(ValueError, match="ratio"):
            schema_sql.normalize_write_value(_RATIO, value)

    def test_none_is_kept(self) -> None:
        assert schema_sql.normalize_write_value(_RATIO, None) is None


class TestReadingAFloat:
    def test_a_whole_number_reads_as_a_float(self) -> None:
        read = schema_sql.normalize_read_value(_RATIO, 3)
        assert read == 3.0
        assert type(read) is float

    def test_the_l2_payload_reads_as_a_float(self) -> None:
        read = schema_sql.decode_l2_value(_RATIO, 3)
        assert read == 3.0
        assert type(read) is float

    def test_none_is_kept(self) -> None:
        assert schema_sql.normalize_read_value(_RATIO, None) is None


class TestTheRail:
    def test_a_date_parameter_is_left_for_the_rail_to_write(self) -> None:
        # the rail's own encoder writes a date as its ISO text, and its Arrow door sends a date column as JSON
        # text because the value is still a date here
        assert schema_sql.transport_param(date(2026, 11, 3)) == date(2026, 11, 3)

    def test_the_rail_answers_a_date_as_text_and_a_float_as_a_number(self) -> None:
        assert rail_text(DATE_TYPE) is True
        assert rail_text(FLOAT_TYPE) is False

    def test_a_reply_read_as_arrow_types_them(self) -> None:
        pa = pytest.importorskip("pyarrow")
        types = rail_arrow_types([Column("day", DATE_TYPE), Column("ratio", FLOAT_TYPE)])
        assert types == {"day": pa.string(), "ratio": pa.float64()}


class TestTextBackToAValue:
    def test_a_key_given_as_text_binds_as_its_date(self) -> None:
        assert typed_text(DATE_TYPE, "2026-11-03") == date(2026, 11, 3)

    def test_a_value_given_as_text_binds_as_its_float(self) -> None:
        bound = typed_text(FLOAT_TYPE, "3")
        assert bound == 3.0
        assert type(bound) is float


class TestFilters:
    def test_a_filter_compares_a_date(self) -> None:
        checked(
            RowFilter(equals={"day": date(2026, 11, 3)}, among={"day": [date(2026, 11, 4)]}), _SCHEMA, lambda _: None
        )

    def test_a_filter_refuses_a_float(self) -> None:
        with pytest.raises(ValueError, match="float"):
            checked(RowFilter(equals={"ratio": 0.5}), _SCHEMA, lambda _: None)
