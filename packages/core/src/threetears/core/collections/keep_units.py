"""a keep rule as data, worked out in Arrow: the units a group holds, and the units the rule stops keeping.

**Why** (the owner's decision of 2026-12-03, "rows a keep rule lets go"). A table declaring its keep rule as data
(:class:`~threetears.core.collections.delta_keep.KeepNewestUnits`, ``TableSchema.delta_keep_units``) lets 3tears work
out which units the rule stops keeping when new rows are written, so the writer names them as copy-only drops in the
same commit and the consumer's loader names nothing. Three callers decide it, and all three call one function,
:func:`units_let_go`, so the rule is never written twice:

- the writer's fold (``delta_fold``), over one state's folded rows: the units it keeps of a part;
- the copy's held-units table (``shared_copy``): each group's held units, kept per change by key (:func:`held_units_of`
  gives a unit's row of it from the unit's rows);
- the writer naming drops: the held units of the groups a load writes, read from its copy by key prefix, beside the
  load's own units.

**Arrow end to end.** Rows in, rows out; grouped by key codes (``arrow_keys.key_codes``) and NumPy's ``unique`` and
``maximum.at``, never Acero's ``group_by`` (``tests/enforcement/test_no_acero_tables.py``) nor a Python object a row.
A computed column (a model's family, a time as microseconds) is evaluated by DuckDB over the rows as registered
Arrow, one connection a call, one thread: blocking and CPU, so it runs where its caller's CPU work already runs (the
fold's and the copy's worker processes), never on a serving event loop.

**Imports.** pyarrow, NumPy and DuckDB are optional extras of core, so they are imported guarded, as
``volume_fulls`` imports them: this module imports without them, and a call refuses, saying which is missing.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final

from threetears.core.cache.duckdb import fetch_arrow_sized
from threetears.core.collections.delta_keep import HELD_ORDER, HELD_UNORDERED, KeepNewestUnits
from threetears.core.sql_fragments import quote_identifier

try:
    import numpy as np
    import pyarrow as pa
    import pyarrow.compute as pc

    from threetears.core.arrow_keys import key_codes

    _PYARROW = True
except ImportError:  # NOSILENT: the arrow extra is optional; every call refuses without it, saying so
    _PYARROW = False

try:
    import duckdb

    from threetears.core.utils.duckdb_module import release_default_threads

    release_default_threads()

    _DUCKDB = True
except ImportError:  # NOSILENT: the duckdb extra is optional; a rule with computed columns refuses without it
    _DUCKDB = False

__all__ = [
    "check_rule",
    "held_units_of",
    "held_units_schema",
    "units_let_go",
]

#: the column the evaluated rows carry each row's order value in (int64, null for none)
_ORDER: Final = "__keep_order"

#: the DuckDB type a computed column of each type tag is cast to
_SQL_TYPES: Final = {"string": "VARCHAR", "bigint": "BIGINT"}


def _arrow_type(kind: str) -> Any:
    """a computed type tag's Arrow type."""
    return pa.string() if kind == "string" else pa.int64()


def _require_arrow() -> None:
    if not _PYARROW:
        raise ImportError("a keep rule as data is worked out in Arrow: install 3tears[arrow]")


def held_units_schema(rule: KeepNewestUnits, source: Any) -> Any:
    """the held-units table's columns for a table of ``source``'s columns: the group's, then the unit's not among them
    (:attr:`KeepNewestUnits.held_key`, each a column of ``source`` or computed), then the unit's order value in the
    group (:data:`~threetears.core.collections.delta_keep.HELD_ORDER`, int64, null for none) and whether it holds a
    row of the group with no order value (:data:`~threetears.core.collections.delta_keep.HELD_UNORDERED`, bool).

    :param rule: the rule
    :ptype rule: KeepNewestUnits
    :param source: the table's columns, as the rows the rule is applied to hold them
    :ptype source: pyarrow.Schema
    :return: the held-units table's columns
    :rtype: pyarrow.Schema
    """
    _require_arrow()
    computed = rule.computed_types
    fields = [
        pa.field(column, _arrow_type(computed[column]), nullable=False)
        if column in computed
        else source.field(column).with_nullable(False)
        for column in rule.held_key
    ]
    return pa.schema([*fields, pa.field(HELD_ORDER, pa.int64()), pa.field(HELD_UNORDERED, pa.bool_(), nullable=False)])


def check_rule(rule: KeepNewestUnits, source: Any) -> None:
    """refuse a rule its table cannot be kept by, where it is declared, never first in a worker: each computed column
    evaluated over no rows of ``source``'s columns (a column it reads that the table does not hold, or SQL DuckDB does
    not take, fails here; so does an aggregate, which a projection refuses), and an order column of the row that is not
    an integer refused (a tie must be exact).

    :param rule: the rule
    :ptype rule: KeepNewestUnits
    :param source: the table's columns, as the rule is applied to them
    :ptype source: pyarrow.Schema
    :return: nothing
    :rtype: None
    :raises ValueError: as said
    """
    _require_arrow()
    if rule.order not in rule.computed_types and not pa.types.is_integer(source.field(rule.order).type):
        raise ValueError(
            f"a keep rule's order column {rule.order!r} is an integer ({source.field(rule.order).type} is not): "
            "compute it (a time as epoch_us(CAST(column AS TIMESTAMPTZ)))"
        )
    if rule.computed:
        if not _DUCKDB:
            raise ImportError("a keep rule's computed columns are evaluated by DuckDB: install 3tears[duckdb]")
        try:
            evaluated = _computed(rule, source.empty_table())
        except duckdb.Error as refused:
            raise ValueError(f"a keep rule's computed columns do not evaluate over the table: {refused}") from refused
        if evaluated.num_rows:
            raise ValueError("a keep rule's computed column is row-local: an aggregate answers a row for no rows")


def _computed(rule: KeepNewestUnits, rows: Any) -> Any:
    """the rule's computed columns of ``rows``, a row each, in their order: DuckDB over the rows as Arrow.

    One thread, so the rows come back in their order (a projection of one source); their count is checked."""
    if not _DUCKDB:
        raise ImportError("a keep rule's computed columns are evaluated by DuckDB: install 3tears[duckdb]")
    selected = ", ".join(
        f"CAST(({sql}) AS {_SQL_TYPES[kind]}) AS {quote_identifier(name)}" for name, kind, sql in rule.computed
    )
    connection = duckdb.connect(config={"threads": 1})
    try:
        # a projection of the rows handed, as Arrow: no table is read (volume_fulls' fingerprint evaluates so); read
        # through the sized reader, so a small answer holds no buffers sized for a million-row batch
        answer = fetch_arrow_sized(connection.from_arrow(rows).select(selected))
    finally:
        connection.close()
    if answer.num_rows != rows.num_rows and rows.num_rows:
        raise ValueError(f"a keep rule's computed columns answered {answer.num_rows} rows for {rows.num_rows}")
    return pa.table(
        {name: answer.column(name).cast(_arrow_type(kind)) for name, kind, _ in rule.computed},
        schema=pa.schema([pa.field(name, _arrow_type(kind)) for name, kind, _ in rule.computed]),
    )


def _evaluated(rule: KeepNewestUnits, rows: Any) -> Any:
    """``rows`` as the rule sees them: the held key's columns (:attr:`KeepNewestUnits.held_key`) and each row's order
    value as int64 (:data:`_ORDER`, null for none)."""
    computed = _computed(rule, rows) if rule.computed else None
    names = rule.computed_types

    def column(name: str) -> Any:
        return computed.column(name) if name in names and computed is not None else rows.column(name)

    order = column(rule.order).cast(pa.int64())
    return pa.table(
        {**{name: column(name) for name in rule.held_key}, _ORDER: order},
    )


def _combined(rows: Any, key: Sequence[str], order: Any, unordered: Any) -> Any:
    """one row a distinct ``key`` of ``rows``: its columns, its largest ``order`` value (null when no row holds one)
    and whether any row says it is unordered. Grouped by key codes and NumPy, never ``group_by``.

    :param rows: rows holding ``key``'s columns
    :ptype rows: pyarrow.Table
    :param key: the columns a row of the answer is
    :ptype key: Sequence[str]
    :param order: each row's order value, int64 (null for none)
    :ptype order: pyarrow.Array
    :param unordered: each row's flag, a NumPy bool array
    :ptype unordered: numpy.ndarray
    :return: ``key``'s columns, then :data:`HELD_ORDER` and :data:`HELD_UNORDERED`
    :rtype: pyarrow.Table
    """
    keyed = rows.select(list(key))
    if not rows.num_rows:
        return pa.table(
            {
                **{name: keyed.column(name) for name in key},
                HELD_ORDER: pa.array([], pa.int64()),
                HELD_UNORDERED: pa.array([], pa.bool_()),
            }
        )
    (codes,) = key_codes([keyed], key)
    _, first, inverse = np.unique(codes, return_index=True, return_inverse=True)
    values = pc.fill_null(order, 0).to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
    valid = ~pc.is_null(order).to_numpy(zero_copy_only=False)
    largest = np.full(len(first), np.iinfo(np.int64).min, dtype=np.int64)
    np.maximum.at(largest, inverse[valid], values[valid])
    held = np.zeros(len(first), dtype=bool)
    held[inverse[valid]] = True
    flagged = np.zeros(len(first), dtype=bool)
    flagged[inverse[unordered]] = True
    taken = keyed.take(pa.array(first, pa.int64()))
    return pa.table(
        {
            **{name: taken.column(name) for name in key},
            HELD_ORDER: pa.array(largest, pa.int64(), mask=~held),
            HELD_UNORDERED: pa.array(flagged, pa.bool_()),
        }
    )


def held_units_of(rule: KeepNewestUnits, rows: Any) -> Any:
    """the held units of ``rows``: one row a group and unit, its largest order value in the group and whether it holds
    a row of the group with no order value (:func:`held_units_schema`'s columns, ``rows``' types). The copy's held-units
    table holds exactly this of the table's rows (``shared_copy``), and a writer gives the units it writes so.

    Blocking, CPU (DuckDB for computed columns): a worker's.

    :param rule: the rule
    :ptype rule: KeepNewestUnits
    :param rows: the table's rows (every column the rule and its computed columns read)
    :ptype rows: pyarrow.Table
    :return: the held units
    :rtype: pyarrow.Table
    """
    _require_arrow()
    evaluated = _evaluated(rule, rows)
    order = evaluated.column(_ORDER).combine_chunks() if evaluated.num_rows else pa.array([], pa.int64())
    unordered = pc.is_null(order).to_numpy(zero_copy_only=False)
    return _combined(evaluated, rule.held_key, order, unordered)


def units_let_go(rule: KeepNewestUnits, held: Any, written: Any) -> Any:
    """the units the rule stops keeping: those of the groups ``held`` and ``written`` hold, neither at their group's
    newest order value nor holding a row of it with no order value, nor kept by another group. The one decision of the
    rule: the fold keeps a part by it (``held`` empty, ``written`` the part's :func:`held_units_of`), and a writer names
    copy-only drops by it.

    ``held`` and ``written`` are held units (:func:`held_units_schema`'s columns): what the copy holds of the groups a
    load writes (read by the group, a key prefix of the held-units table), and the load's own units with those it wrote
    that its copy has not applied yet. A unit in both is one unit: its largest order value of either, unordered if
    either says so (a load adds rows to a unit; the rule is monotone for that, :class:`KeepNewestUnits`). So:

    - two units of one group in one batch: the older is let go (a load may drop a unit it wrote itself);
    - a tie at the newest keeps every unit of it;
    - a unit with no order value is never let go;
    - a group nothing is held of is decided by the written units alone.

    :param rule: the rule
    :ptype rule: KeepNewestUnits
    :param held: the held units of the touched groups
    :ptype held: pyarrow.Table
    :param written: the units being written
    :ptype written: pyarrow.Table
    :return: the units let go: the unit's key prefix columns (:attr:`KeepNewestUnits.unit`, its scope column among
        them for a scoped table), a unit once, in no order
    :rtype: pyarrow.Table
    """
    _require_arrow()
    key = rule.held_key
    columns = [*key, HELD_ORDER, HELD_UNORDERED]
    if held.num_rows and written.num_rows:
        both = pa.concat_tables([held.select(columns), written.select(columns).cast(held.select(columns).schema)])
    else:
        both = (held if held.num_rows else written).select(columns)
    both = both.combine_chunks()
    pairs = _combined(
        both,
        key,
        both.column(HELD_ORDER).combine_chunks().cast(pa.int64()),
        pc.fill_null(both.column(HELD_UNORDERED), False).to_numpy(zero_copy_only=False).astype(bool),
    )
    return _let_go(rule, pairs)


def _let_go(rule: KeepNewestUnits, pairs: Any) -> Any:
    """the units of ``pairs`` (one row a group and unit, :func:`_combined`'s) no group keeps."""
    units = pairs.select(list(rule.unit))
    if not pairs.num_rows:
        return units
    order = pairs.column(HELD_ORDER).combine_chunks()
    values = pc.fill_null(order, 0).to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
    valid = ~pc.is_null(order).to_numpy(zero_copy_only=False)
    (groups,) = key_codes([pairs], rule.group)
    _, group_of = np.unique(groups, return_inverse=True)
    newest = np.full(int(group_of.max()) + 1, np.iinfo(np.int64).min, dtype=np.int64)
    np.maximum.at(newest, group_of[valid], values[valid])
    unordered = pairs.column(HELD_UNORDERED).to_numpy(zero_copy_only=False).astype(bool)
    # ties at the newest all kept; a pair with no order value (a unit of no time) always kept
    kept = unordered | ~valid | (values == newest[group_of])
    (unit_codes,) = key_codes([units], rule.unit)
    _, first, unit_of = np.unique(unit_codes, return_index=True, return_inverse=True)
    unit_kept = np.zeros(len(first), dtype=bool)
    unit_kept[unit_of[kept]] = True
    return units.take(pa.array(first[~unit_kept], pa.int64()))
