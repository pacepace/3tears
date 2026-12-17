"""The cut-full tests' shared world: the cut's copy tables, its spec and the caller's own made table."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

import pyarrow as pa
from threetears.core.collections.file_sets import FileSetSpec, FileSetTable

from packages.core.tests.unit.collections.moved_keys_world import RESULTS_TABLE, SCOPE_COLUMN
from packages.core.tests.unit.collections.moved_rows_world import (
    BINS_TABLE,
    LSF_TABLE,
    RACES_TABLE,
    SCHEMAS,
    SET_TABLES,
)

#: the caller's own table of the cut, made for the groups its rows name (a consumer's derived table)
MADE: Final = "made"
MADE_SCHEMA: Final = pa.schema([("item_key", pa.string()), ("seen", pa.int64())])
#: each copy table the cut holds and the column it is cut by: the shared lookup ships whole in every cut
TABLES: Final = (
    (RESULTS_TABLE, SCOPE_COLUMN),
    (LSF_TABLE, SCOPE_COLUMN),
    (BINS_TABLE, None),
    (RACES_TABLE, SCOPE_COLUMN),
)
TIMES: Final = ("upload_timestamp",)


def cut_spec(cut: str, *, made: bool = True) -> FileSetSpec:
    """a cut of the set: each copy table's columns as the copy types them, and (``made``) the caller's own table."""
    tables = {
        table: FileSetTable(
            schema=pa.schema([SCHEMAS[table].field(column) for column in columns]), key=key, kind="newest"
        )
        for table, (columns, key) in SET_TABLES.items()
    }
    if made:
        tables[MADE] = FileSetTable(schema=MADE_SCHEMA, key=("item_key",), kind="newest")
    return FileSetSpec(set_name="items", cut=cut, tables=tables)


class Made:
    """the caller's own tables: one row a group the cut's rows name; what it was given, kept."""

    def __init__(self, *, fail: bool = False) -> None:
        self.given: list[tuple[str, ...]] = []
        self.fail = fail

    async def __call__(self, groups: tuple[str, ...]) -> Mapping[str, Any]:
        self.given.append(groups)
        if self.fail:
            raise RuntimeError("the caller's recompute died part way")
        return {MADE: pa.table({"item_key": pa.array(groups, pa.string()), "seen": pa.array([1] * len(groups))})}
