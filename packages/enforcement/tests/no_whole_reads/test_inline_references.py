"""A column's inline ``REFERENCES`` is a foreign key, as Postgres makes it (#1653): named ``<table>_<column>_fkey``, or
by its ``CONSTRAINT`` name, and referencing what it names, exactly as the table-level ``FOREIGN KEY`` form is."""

from __future__ import annotations

from pathlib import Path

import pytest

from threetears.enforcement.no_whole_reads.schema import collect_schema

_PARENT = "CREATE TABLE IF NOT EXISTS parents (id UUID PRIMARY KEY, name TEXT)"


@pytest.mark.parametrize(
    ("column", "name"),
    [
        ("parent_id UUID NOT NULL REFERENCES parents (id) ON DELETE CASCADE", "children_parent_id_fkey"),
        ("parent_id UUID CONSTRAINT children_parent_fk REFERENCES parents(id)", "children_parent_fk"),
        ("parent_id UUID, FOREIGN KEY (parent_id) REFERENCES parents (id)", "children_parent_id_fkey"),
    ],
)
def test_an_inline_reference_is_a_foreign_key_named_as_postgres_names_it(
    tmp_path: Path, column: str, name: str
) -> None:
    """Flips if a column's inline ``REFERENCES`` (unnamed, or named by ``CONSTRAINT``) declares no foreign key, or one
    under another name or referencing another table than the table-level form does."""
    src = tmp_path / "src"
    src.mkdir()
    children = f"CREATE TABLE IF NOT EXISTS children (id UUID PRIMARY KEY, {column})"
    (src / "schema.py").write_text(f'PARENTS = "{_PARENT}"\nCHILDREN = "{children}"\n', encoding="utf-8")

    declared = collect_schema(tmp_path, (src,)).tables["children"]

    assert declared.foreign_keys == {name: ("parent_id",)}, declared.foreign_keys
    assert declared.references == {name: ("parents", ("id",))}, declared.references
