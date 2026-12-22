"""A list of strings is a column type every tier reads as a list of strings.

The contract. A ``string_list`` column holds a ``list`` of ``str``, in the order written: the ids a row names, its
tags. It is written from a list or a tuple of strings; a bare string is refused (it would be read as its characters),
and so is a member that is no string. A row with no list reads back the empty list on every store: one of them
(BigQuery) stores no null array, so the empty list is the one answer all of them can give. A value column only: it is
never a key, a filter operand or a bucket hash input.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from threetears.core.backends import schema_sql
from threetears.core.backends.row_filter import RowFilter, checked
from threetears.core.collections.schema_backed import (
    STRING_LIST_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
    rail_text,
    schema_field_types,
)

_TAGS = Column("tags", STRING_LIST_TYPE, nullable=True)
_SCHEMA = TableSchema(
    name="tagged",
    primary_key=("id",),
    columns=[Column("id", STRING_TYPE), _TAGS],
)


class TestTheTag:
    def test_the_tag_is_the_plain_words(self) -> None:
        assert STRING_LIST_TYPE == "string_list"

    def test_a_row_holds_a_list(self) -> None:
        assert schema_field_types(_SCHEMA)["tags"] is list

    def test_the_l1_table_declares_an_array_of_text(self) -> None:
        table = _SCHEMA.to_sqlalchemy_table(sa.MetaData())
        assert isinstance(table.c.tags.type, sa.ARRAY)
        assert isinstance(table.c.tags.type.item_type, sa.Text)


class TestCasts:
    def test_a_string_list_is_cast_as_an_array_of_text(self) -> None:
        assert schema_sql.sql_cast(STRING_LIST_TYPE) == "text[]"

    def test_a_string_list_names_no_key(self) -> None:
        assert schema_sql.key_array_type(_SCHEMA, "tags") is None


class TestWriting:
    def test_a_list_is_kept_in_order(self) -> None:
        written = schema_sql.normalize_write_value(_TAGS, ["b", "a", "b"])
        assert written == ["b", "a", "b"]
        assert type(written) is list

    def test_a_tuple_is_stored_as_a_list(self) -> None:
        written = schema_sql.normalize_write_value(_TAGS, ("a", "b"))
        assert written == ["a", "b"]
        assert type(written) is list

    def test_the_empty_list_is_kept(self) -> None:
        assert schema_sql.normalize_write_value(_TAGS, []) == []

    def test_a_bare_string_is_refused(self) -> None:
        """Flips if a string is taken as a list: it would be stored as its characters."""
        with pytest.raises(TypeError, match="tags"):
            schema_sql.normalize_write_value(_TAGS, "abc")

    @pytest.mark.parametrize("member", [1, None, b"a", ["a"]])
    def test_a_member_that_is_no_string_is_refused(self, member: object) -> None:
        with pytest.raises(TypeError, match="tags"):
            schema_sql.normalize_write_value(_TAGS, ["a", member])

    def test_none_is_kept(self) -> None:
        assert schema_sql.normalize_write_value(_TAGS, None) is None


class TestReading:
    def test_a_list_is_kept_in_order(self) -> None:
        read = schema_sql.normalize_read_value(_TAGS, ["b", "a"])
        assert read == ["b", "a"]
        assert type(read) is list

    def test_no_list_reads_as_the_empty_list(self) -> None:
        """Flips if a store that keeps a null array answers ``None`` where one that keeps none answers ``[]``."""
        assert schema_sql.normalize_read_value(_TAGS, None) == []

    def test_the_l2_payload_reads_as_its_list(self) -> None:
        assert schema_sql.decode_l2_value(_TAGS, ["b", "a"]) == ["b", "a"]

    def test_an_l2_payload_with_no_list_reads_as_the_empty_list(self) -> None:
        assert schema_sql.decode_l2_value(_TAGS, None) == []


class TestTheRail:
    def test_the_rail_answers_a_string_list_as_no_text(self) -> None:
        assert rail_text(STRING_LIST_TYPE) is False

    def test_a_reply_read_as_arrow_has_no_type_for_it(self) -> None:
        pytest.importorskip("pyarrow")
        with pytest.raises(ValueError, match="tags"):
            rail_arrow_types([_TAGS])


class TestFilters:
    def test_a_filter_refuses_a_string_list(self) -> None:
        with pytest.raises(ValueError, match="string_list"):
            checked(RowFilter(equals={"tags": ["a"]}), _SCHEMA, lambda _: None)
