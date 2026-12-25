"""a date or string-list column's server_default is a constant every store keeps, refused at declaration otherwise.

The SQLite store keeps a date as its ISO text and a string list as JSON text, and BigQuery keeps no default on an
array: a default only Postgres reads (``now()`` on a date, a non-empty array) would be stored where no read turns it
back. So it is refused when the column is declared, naming the column and the constant it takes.
"""

from __future__ import annotations

import pytest

from threetears.core.backends import schema_sql
from threetears.core.collections.schema_backed import DATE_TYPE, STRING_LIST_TYPE, STRING_TYPE, Column


class TestADateDefault:
    @pytest.mark.parametrize("written", ["'2026-11-03'", "'2026-11-03'::date", "NULL"])
    def test_a_quoted_iso_date_is_taken(self, written: str) -> None:
        assert Column("due", DATE_TYPE, server_default=written).server_default == written

    @pytest.mark.parametrize("written", ["now()", "CURRENT_DATE", "current_date + 1", "5", "'2026-11-3'", "'soon'"])
    def test_anything_else_is_refused_naming_the_column(self, written: str) -> None:
        """Flips if a date column takes a default some store keeps as text it cannot read back as a date."""
        with pytest.raises(ValueError, match=r"Column\(name='due'\).*quoted ISO date"):
            Column("due", DATE_TYPE, server_default=written)


class TestAStringListDefault:
    @pytest.mark.parametrize("written", ["'{}'", "'{}'::text[]", "ARRAY[]::text[]", "array[ ]::varchar[]", "NULL"])
    def test_the_empty_list_is_taken(self, written: str) -> None:
        assert Column("tags", STRING_LIST_TYPE, server_default=written).server_default == written

    @pytest.mark.parametrize("written", ["'{a,b}'", "'{a}'::text[]", "ARRAY['a']::text[]", "'[]'", "'x'"])
    def test_any_other_is_refused_naming_the_column(self, written: str) -> None:
        """Flips if a string-list column takes a default no store but Postgres can keep."""
        with pytest.raises(ValueError, match=r"Column\(name='tags'\).*the empty list"):
            Column("tags", STRING_LIST_TYPE, server_default=written)


class TestOtherColumns:
    def test_a_column_of_another_type_takes_any_expression(self) -> None:
        # Postgres reads the expression; a store that cannot spell it refuses it when the table is registered
        assert Column("token", STRING_TYPE, server_default="nextval('s')::text").server_default


class TestTheConstantAStoreKeeps:
    @pytest.mark.parametrize(
        ("written", "text"),
        [
            ("'plain'", "plain"),
            ("'it''s'::text", "it's"),
            ("-12", "-12"),
            ("0.5", "0.5"),
            ("'{}'::character varying[]", "{}"),
            ("ARRAY[]::text[]", "{}"),
            ("'abcdef'::varchar(2)", "abcdef"),
        ],
    )
    def test_a_constant_is_its_text(self, written: str, text: str) -> None:
        assert schema_sql.default_literal(written) == text

    @pytest.mark.parametrize("written", ["now()", "gen_random_uuid()", "nextval('s')", "'a' || 'b'"])
    def test_an_expression_is_no_constant(self, written: str) -> None:
        assert schema_sql.default_literal(written) is None
