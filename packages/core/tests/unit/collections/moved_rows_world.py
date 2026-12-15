"""The copy the moved-rows tests read and the cut-update tests write from: the set's tables, schemas, part rules and
sources, a copy at night size in a shared store (each part in key order and saying so), and the commits the
writer makes of each table. A support module under plain names: ``test_cut_updates`` builds on
``test_moved_rows``' copy, and imports it from here, never from another test module."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from typing import Any, Final

import numpy as np
import pyarrow as pa  # type: ignore[import-untyped]
import pyarrow.compute as pc  # type: ignore[import-untyped]
from threetears.core.arrow_keys import KEY_ORDER_MARK
from threetears.core.collections.copy_parts import Locator, PartRule
from threetears.core.collections.delta_files import TableDelta
from threetears.core.collections.moved_keys import MovedSource
from threetears.core.collections.moved_rows import CopyAt
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types
from threetears.core.collections.shared_copy import INDEX_PREFIXES, ruled_schema
from threetears.core.shared_arrow import Parts, SharedArrowStore

from packages.core.tests.unit.collections.moved_keys_world import CUT_RULE, RESULTS_TABLE, SCOPE_COLUMN, UNSCOPED

LSF_TABLE: Final = "newest_rows"
BINS_TABLE: Final = "bins"
RACES_TABLE: Final = "located"

RESULTS_SCHEMA: Final = pa.schema(
    [
        (SCOPE_COLUMN, pa.string()),
        ("geo_id", pa.int64()),
        ("amount", pa.int64()),
        ("upload_timestamp", pa.string()),
        ("noise", pa.string()),
    ]
)
LSF_SCHEMA: Final = pa.schema(
    [
        (SCOPE_COLUMN, pa.string()),
        ("run_id", pa.int64()),
        ("item_key", pa.string()),
        ("estimate", pa.float64()),
        ("located", pa.string()),
    ]
)
BINS_SCHEMA: Final = pa.schema([(SCOPE_COLUMN, pa.string()), ("geo_id", pa.int64()), ("amount", pa.int64())])
RACES_SCHEMA: Final = pa.schema([("item_key", pa.string()), (SCOPE_COLUMN, pa.string()), ("amount", pa.int64())])
SCHEMAS: Final = {
    RESULTS_TABLE: RESULTS_SCHEMA,
    LSF_TABLE: LSF_SCHEMA,
    BINS_TABLE: BINS_SCHEMA,
    RACES_TABLE: RACES_SCHEMA,
}

PART_RULES: Final = {
    RESULTS_TABLE: PartRule(RESULTS_TABLE, (SCOPE_COLUMN, "geo_id"), scope_column=SCOPE_COLUMN),
    LSF_TABLE: PartRule(LSF_TABLE, (SCOPE_COLUMN, "run_id", "item_key"), scope_column=SCOPE_COLUMN),
    BINS_TABLE: PartRule(BINS_TABLE, (SCOPE_COLUMN, "geo_id"), scope_column=SCOPE_COLUMN),
    # keyed by its locator value alone, which names one scope: its key's part is found through its locator
    RACES_TABLE: PartRule(RACES_TABLE, ("item_key",), scope_column=SCOPE_COLUMN, locator="item_key"),
}

#: each table of the set: the columns its files hold (in order, typed as the copy types them), its key, and its
#: merge
SET_TABLES: Final = {
    RESULTS_TABLE: (("geo_id", SCOPE_COLUMN, "upload_timestamp", "amount"), (SCOPE_COLUMN, "geo_id")),
    LSF_TABLE: ((SCOPE_COLUMN, "run_id", "item_key", "located", "estimate"), (SCOPE_COLUMN, "run_id", "item_key")),
    BINS_TABLE: ((SCOPE_COLUMN, "geo_id", "amount"), (SCOPE_COLUMN, "geo_id")),
    RACES_TABLE: (("item_key", SCOPE_COLUMN, "amount"), ("item_key",)),
}
#: each source as the pass reads it: a locator-keyed table with its locator, so a clear by located value is filed
#: under its scope's cut when the range's keys say it; the shared table's keys go to the shared cut
SOURCES: Final = {
    table: MovedSource(
        table=table,
        key=key,
        scope_column=SCOPE_COLUMN,
        shared=table == BINS_TABLE,
        locator=PART_RULES[table].locator,
        cuts=CUT_RULE,
    )
    for table, (_columns, key) in SET_TABLES.items()
}


#: a locator part's order: its value column, as the copy's writer sorts and marks it
LOCATED_KEY: Final = (Locator().located.schema.names[0],)


def key_ordered(rows: pa.Table, key: Sequence[str]) -> pa.Table:
    """rows in key order, saying so as the copy's writers do (``arrow_keys.KEY_ORDER_MARK``)."""
    ordered = rows.sort_by([(column, "ascending") for column in key]).combine_chunks()
    return ordered.replace_schema_metadata({KEY_ORDER_MARK: json.dumps(list(key)).encode()})


def order_said(schema: pa.Schema, key: Sequence[str]) -> pa.Schema:
    return schema.with_metadata({KEY_ORDER_MARK: json.dumps(list(key)).encode()})


def copy_columns(table: str) -> pa.Schema:
    """a copy table's columns as the copy's writer publishes them: in key order and saying so, and recording the rule
    its parts are cut by (``shared_copy.ruled_schema``), which a keyed read of the version reads it by."""
    rule = PART_RULES[table]
    return ruled_schema(order_said(SCHEMAS[table], rule.key), rule)


def results_part(scope: str, geo: np.ndarray) -> pa.Table:
    count = len(geo)
    return pa.table(
        {
            SCOPE_COLUMN: pa.array(np.full(count, scope), pa.string()),
            "geo_id": pa.array(geo, pa.int64()),
            "amount": pa.array(geo * 3, pa.int64()),
            "upload_timestamp": pa.repeat(pa.scalar("2026-11-03 23:00:00+00"), count),
            "noise": pa.repeat(pa.scalar("x"), count),
        },
        schema=RESULTS_SCHEMA,
    )


def lsf_part(scope: str) -> pa.Table:
    offices = [f"{scope}-G", f"{scope}-S"]
    return pa.table(
        {
            SCOPE_COLUMN: [scope] * 4,
            "run_id": pa.array([1, 1, 2, 2], pa.int64()),
            "item_key": offices * 2,
            "estimate": pa.array([0.1, 0.2, 0.3, 0.4], pa.float64()),
            # the copy's own column, computed as each row is written (``tables.with_race``)
            "located": [f"located:{office}" for office in offices * 2],
        },
        schema=LSF_SCHEMA,
    )


def races_part(scope: str, offices: Sequence[str]) -> pa.Table:
    return pa.table(
        {
            "item_key": list(offices),
            SCOPE_COLUMN: [scope] * len(offices),
            "amount": pa.array(range(len(offices)), pa.int64()),
        },
        schema=RACES_SCHEMA,
    )


class NightCopy:
    """the pod's copy: versions of a shared store, every table a part a scope, each part in key order."""

    def __init__(self, store: SharedArrowStore, night: Mapping[str, pa.Table]) -> None:
        self.store = store
        self.made = 0
        by_scope = {"VA": races_part("VA", ["VA-G", "VA-H"]), "IL": races_part("IL", ["IL-G", "MOVED"])}
        locator = Locator()
        for rows in by_scope.values():
            locator = locator.extended(PART_RULES[RACES_TABLE], rows)
        located = locator.located
        self.version = self.publish(
            {
                RESULTS_TABLE: Parts(copy_columns(RESULTS_TABLE), dict(night)),
                LSF_TABLE: Parts(
                    copy_columns(LSF_TABLE),
                    {scope: key_ordered(lsf_part(scope), PART_RULES[LSF_TABLE].key) for scope in ("VA", "IL")},
                ),
                BINS_TABLE: Parts(
                    copy_columns(BINS_TABLE),
                    {
                        UNSCOPED: key_ordered(
                            pa.table(
                                {
                                    SCOPE_COLUMN: ["US"] * 3,
                                    "geo_id": pa.array([5, 6, 7], pa.int64()),
                                    "amount": [1, 2, 3],
                                },
                                schema=BINS_SCHEMA,
                            ),
                            PART_RULES[BINS_TABLE].key,
                        )
                    },
                ),
                RACES_TABLE: Parts(
                    copy_columns(RACES_TABLE),
                    {scope: key_ordered(rows, PART_RULES[RACES_TABLE].key) for scope, rows in by_scope.items()},
                ),
                # the locator value-keyed table's locator, as the copy's writer holds it beside the table
                # (``shared_copy._write_locator``): a part a scope, its locator values in value order and saying so
                f"{INDEX_PREFIXES[0]}{RACES_TABLE}": Parts(
                    order_said(located.schema, LOCATED_KEY),
                    {
                        scope: key_ordered(located.filter(pc.equal(located["part"], pa.scalar(scope))), LOCATED_KEY)
                        for scope in ("IL", "VA")
                    },
                ),
            }
        )

    def publish(self, tables: Mapping[str, Any], base: str | None = None) -> str:
        self.made += 1
        name = f"c-{self.made}"
        self.store.publish(name, tables, base=base)
        return name

    def at(self, version: str | None = None) -> CopyAt:
        return CopyAt(root=str(self.store.root), version=version or self.version, rules=PART_RULES, schemas=SCHEMAS)


def results_delta(rows: Sequence[tuple[str, int]], *, clears: Sequence[dict[str, str]] = ()) -> TableDelta:
    """a results commit whose write set only its key columns: its rows carry nothing else."""
    columns = (Column(name=SCOPE_COLUMN, column_type=STRING_TYPE), Column(name="geo_id", column_type=BIGINT_TYPE))
    delta = TableDelta(name=RESULTS_TABLE, types=rail_arrow_types(columns), key=(SCOPE_COLUMN, "geo_id"))
    if clears:
        delta.clears(clears)
    delta.arrow(
        pa.table({SCOPE_COLUMN: [s for s, _ in rows], "geo_id": pa.array([g for _, g in rows], pa.int64())}),
        [SCOPE_COLUMN, "geo_id"],
    )
    return delta


def lsf_delta(rows: Sequence[tuple[str, int, str]], *, deletes: Sequence[tuple[str, int, str]] = ()) -> TableDelta:
    """an newest-rows commit: ``rows`` written (their key columns alone), then ``deletes`` deleted."""
    columns = (
        Column(name=SCOPE_COLUMN, column_type=STRING_TYPE),
        Column(name="run_id", column_type=BIGINT_TYPE),
        Column(name="item_key", column_type=STRING_TYPE),
    )
    delta = TableDelta(name=LSF_TABLE, types=rail_arrow_types(columns), key=(SCOPE_COLUMN, "run_id", "item_key"))
    if rows:
        delta.arrow(
            pa.table(
                {
                    SCOPE_COLUMN: [s for s, _, _ in rows],
                    "run_id": pa.array([r for _, r, _ in rows], pa.int64()),
                    "item_key": [o for _, _, o in rows],
                }
            ),
            [SCOPE_COLUMN, "run_id", "item_key"],
        )
    if deletes:
        delta.deletes(list(deletes))
    return delta


def races_delta(
    rows: Sequence[tuple[str, str]],
    *,
    clears: Sequence[dict[str, str]] = (),
    deletes: Sequence[str] = (),
    deleted_in: str | None = None,
) -> TableDelta:
    """a locator value-keyed commit (its key the locator value alone, its scope in the scope column); ``clears`` first, as a clear by locator value
    names no scope; ``deletes`` (locator values) deleted after the rows, their markers carrying ``deleted_in`` as their
    scope (decision 27)."""
    columns = (
        Column(name="item_key", column_type=STRING_TYPE),
        Column(name=SCOPE_COLUMN, column_type=STRING_TYPE),
        Column(name="amount", column_type=BIGINT_TYPE),
    )
    delta = TableDelta(name=RACES_TABLE, types=rail_arrow_types(columns), key=("item_key",), scope_column=SCOPE_COLUMN)
    if clears:
        delta.clears(clears)
    if rows:
        delta.arrow(
            pa.table(
                {
                    "item_key": [o for o, _ in rows],
                    SCOPE_COLUMN: [s for _, s in rows],
                    "amount": pa.array([0] * len(rows), pa.int64()),
                }
            ),
            ["item_key", "amount"],
        )
    if deletes:
        delta.deletes([(value,) for value in deletes], scope=deleted_in)
    return delta


def search_bound(keys: int, rows: int, columns: int) -> int:
    """3tears' bound on one part's search (``arrow_keys.rows_at_keys``)."""
    return keys * (math.ceil(math.log2(rows + 1)) + 1) * columns
