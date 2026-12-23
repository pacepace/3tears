"""``register_table_setting``: a setting is declared for a table, or refused before anything is recorded."""

from __future__ import annotations

import pytest

from threetears.interfaces.keyed.keys import TableKey, declarations, register_table_setting


@pytest.mark.parametrize("table", ["a.b.c", "(SELECT 1)", ""], ids=["three-parts", "subquery", "blank"])
def test_a_name_that_names_no_table_is_refused_and_records_nothing(table: str) -> None:
    """Flips if a setting is recorded for a name no relation has, where no read could ever find it."""
    before = declarations()
    with pytest.raises(ValueError, match="names no table"):
        register_table_setting(table, "names_unique", True, (TableKey(("name",)),))
    assert declarations() == before
