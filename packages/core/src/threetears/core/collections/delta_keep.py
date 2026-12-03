"""a table's keep rule: which of its folded rows a full keeps (``docs/design-pod-delta-files.md``, decision 13).

**Why.** A full on the delta-files volume (:mod:`~threetears.core.collections.volume_fulls`) holds what a pod copy
holds, never more: a table whose copy keeps only some of its rows (LSF runs thinned to every run for two hours, then
one per 15 minutes, then hourly, plus the first and newest) declares the same rule here, and the writer's fold
(:mod:`~threetears.core.collections.delta_fold`) applies it to each state it folds. Without it a full of a history
table would hold every run ever written.

**A class, not a function.** The fold runs in a worker process (:class:`~threetears.core.process_workers.
ProcessWorkers`), which is handed plain data and classes, never objects: a class crosses as its name, so the rule is
a subclass whose :meth:`DeltaKeepRule.keep` the worker calls. It is declared where the table opts in to delta files,
on its schema (:attr:`~threetears.core.collections.schema_backed.TableSchema.delta_keep`).

**Monotone.** The fold applies the rule to the old part plus the deltas since, not to every row ever written, so a
rule must keep the same rows either way: thinning what was already thinned plus what came since keeps what thinning
everything keeps. A rule that is not (one that keeps a row only while something it dropped earlier is present) makes
a full that differs from the copy.

**A rule as data** (:class:`KeepNewestUnits`, the owner's decision of 2026-12-03). A rule of one shape, "each group
keeps its units at the newest order value", is declared as data (``TableSchema.delta_keep_units``) rather than as code:
3tears then knows which units it stops keeping, so a writer can name them as copy-only drops in the commit that writes
the newer rows, and a copy keeps, beside the table, the units each group holds (``held units``, a derived table of
3tears' own: :meth:`KeepNewestUnits.held_name`). The same function decides the units let go for the fold and for that
writer (:func:`~threetears.core.collections.keep_units.units_let_go`): one implementation, never two copies. Rules of
any other shape (thinning tiers, the newest holder of each figure) stay code (:class:`DeltaKeepRule`).

This module holds the declaration alone, plain data with no Arrow, so a schema declaring one imports without pyarrow
(``tests/enforcement/test_core_imports_without_arrow.py``); the Arrow work is
:mod:`~threetears.core.collections.keep_units`'.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Final

__all__ = [
    "HELD_ORDER",
    "HELD_UNORDERED",
    "DeltaKeepRule",
    "KeepNewestUnits",
]

#: the held-units table's column holding a unit's largest order value in its group (null: none of its rows holds one)
HELD_ORDER: Final = "unit_order"

#: the held-units table's column saying a unit holds a row of the group with no order value: it is never let go
HELD_UNORDERED: Final = "unit_unordered"

#: the column types a computed group or order column may be declared as (``schema_backed``'s type tags, spelled here so
#: this module imports nothing of the schema's): text, or a 64-bit integer (an order value is one)
_COMPUTED_TYPES: Final = frozenset({"string", "bigint"})

#: the computed types an order value may be: an integer, so a tie is exact (a time as microseconds since the epoch,
#: never its text, whose spellings of one instant differ)
_ORDER_TYPES: Final = frozenset({"bigint"})

#: a plain SQL name: a computed column's
_NAME: Final = re.compile(r"^[a-z_][a-z0-9_]*$")

#: a window, which reads other rows than the row's own: refused in a computed expression
_WINDOW: Final = re.compile(r"\bover\s*\(", re.IGNORECASE)


class DeltaKeepRule:
    """the rows of one (table, state) part a full keeps after a fold; subclass it and override :meth:`keep`.

    The base keeps every row: a table that declares no rule keeps everything.
    """

    @classmethod
    def keep(cls, rows: Any) -> Any:
        """the rows the part keeps, from the folded rows: the old part with every delta since applied.

        Runs in the fold's worker process, on one state's rows at a time. Pure: the same rows in, the same rows out.

        :param rows: the folded rows, the table's columns
        :ptype rows: pyarrow.Table
        :return: the rows kept, the same columns
        :rtype: pyarrow.Table
        """
        return rows


@dataclass(frozen=True, slots=True)
class KeepNewestUnits:
    """a keep rule declared as data: each group of rows keeps its units at the newest order value.

    - **A unit** is a leading slice of the table's key (:attr:`unit`): the rows let go together, as one copy-only key
      prefix. A scoped table's unit holds its scope column, so a unit let go names its scope.
    - **A group** is the values of :attr:`group`, each a column of the row or a computed column (:attr:`computed`). A
      unit's rows may lie in more than one group; the unit is kept while any group keeps it.
    - **A unit's order value in a group** is the largest :attr:`order` value among its rows of that group.
    - **Kept:** in each group, every unit at the group's largest order value (a tie at the newest keeps every unit of
      it), and every unit holding a row of the group with no order value (a unit with no time is never let go). Every
      other unit of the group is let go, unless another group keeps it.

    **Monotone, as a code rule must be** (the module's docstring): the unit at a group's newest is always kept, so
    the rule over the rows it kept plus the rows written since keeps exactly what it keeps over every row, for writes
    that add units or rows (an LSF loader writes each run once). A write that lowers a held row's order value or
    deletes a group's newest unit is outside it, as it is for the code rules.

    **A computed column** is ``(name, type, sql)``: a SQL expression over the row's own columns, evaluated by DuckDB
    (the engine 3tears' fold and copy workers already hold) as ``CAST((sql) AS <type>)``, its type ``"string"`` or
    ``"bigint"`` (:data:`_COMPUTED_TYPES`). WHY SQL in DuckDB: Arrow compute has no one expression for a model's
    family (``split_part`` then ``coalesce``), and an expression is data, so the rule crosses to a worker process as
    text, never as code by name. Row-local only: an aggregate (one row for many) or a window (``OVER (...)``) is
    refused where the rule is checked against its table (``keep_units.check_rule``); a ``;`` is refused here.

    :ivar unit: the unit's key prefix columns, in key order
    :ivar group: the group's columns: the row's own, or computed ones by name
    :ivar order: the order column: an integer column of the row, or a computed ``"bigint"`` column
    :ivar computed: the computed columns, ``(name, type, sql)``
    """

    unit: tuple[str, ...]
    group: tuple[str, ...]
    order: str
    computed: tuple[tuple[str, str, str], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "unit", tuple(self.unit))
        object.__setattr__(self, "group", tuple(self.group))
        object.__setattr__(self, "computed", tuple(tuple(entry) for entry in self.computed))
        if not self.unit or not self.group:
            raise ValueError("a keep rule as data names its unit's key columns and its group's columns")
        names = [name for name, _, _ in self.computed]
        if (
            len(set(names)) != len(names)
            or len(set(self.unit)) != len(self.unit)
            or len(set(self.group)) != len(self.group)
        ):
            raise ValueError(
                f"a keep rule names each column once: unit {self.unit}, group {self.group}, computed {names}"
            )
        for name, kind, sql in self.computed:
            if not _NAME.match(name) or name in (HELD_ORDER, HELD_UNORDERED):
                raise ValueError(
                    f"a computed column's name is a plain SQL name, not {HELD_ORDER} or {HELD_UNORDERED}: {name!r}"
                )
            if kind not in _COMPUTED_TYPES:
                raise ValueError(
                    f"computed column {name!r}: its type is one of {sorted(_COMPUTED_TYPES)}, not {kind!r}"
                )
            if not sql.strip() or ";" in sql or _WINDOW.search(sql):
                raise ValueError(
                    f"computed column {name!r}: one row-local SQL expression, no ';' and no window: {sql!r}"
                )
        computed = set(names)
        made_unit = sorted(set(self.unit) & computed)
        if made_unit:
            raise ValueError(f"a unit is a key prefix of the row's own columns, never computed ones: {made_unit}")
        if self.order in computed and dict((n, k) for n, k, _ in self.computed)[self.order] not in _ORDER_TYPES:
            raise ValueError(f"the order column {self.order!r} is computed as an integer (bigint): a tie is then exact")
        if self.order in self.group or self.order in self.unit:
            raise ValueError(f"the order column {self.order!r} is neither a group nor a unit column")

    @property
    def held_key(self) -> tuple[str, ...]:
        """the held-units table's key: the group's columns, then the unit's not among them, so a group's held units
        are read by a key prefix (the group) and each unit is a row of it.

        :return: the columns
        :rtype: tuple[str, ...]
        """
        return (*self.group, *(column for column in self.unit if column not in self.group))

    @property
    def computed_types(self) -> dict[str, str]:
        """each computed column and its type tag.

        :return: name -> type
        :rtype: dict[str, str]
        """
        return {name: kind for name, kind, _ in self.computed}

    @staticmethod
    def held_name(table: str) -> str:
        """the name of the held-units table the copy keeps beside ``table`` (``<table>__held_units``).

        :param table: the table declaring the rule
        :ptype table: str
        :return: the held-units table's name
        :rtype: str
        """
        return f"{table}__held_units"

    def checked_against(self, key: tuple[str, ...], columns: frozenset[str], scope: str | None) -> None:
        """refuse the rule for a table it does not fit: its unit is no leading slice of the key, a column it names is
        not the table's (nor computed), or, for a table scoped by ``scope``, the unit or the group lacks it.

        :param key: the table's key columns, in order
        :ptype key: tuple[str, ...]
        :param columns: the table's columns
        :ptype columns: frozenset[str]
        :param scope: the table's scope column; None for none
        :ptype scope: str | None
        :return: nothing
        :rtype: None
        :raises ValueError: as said
        """
        if tuple(key[: len(self.unit)]) != self.unit:
            raise ValueError(f"a keep rule's unit {list(self.unit)} is a leading slice of the key {list(key)}")
        computed = set(self.computed_types)
        named = {*self.group, self.order}
        stray = sorted(column for column in named if column not in columns and column not in computed)
        if stray:
            raise ValueError(f"a keep rule names columns the table does not hold and does not compute: {stray}")
        clash = sorted(computed & columns)
        if clash:
            raise ValueError(f"a keep rule computes columns the table holds: {clash}")
        if scope is not None and (scope not in self.unit or scope not in self.group):
            raise ValueError(
                f"a scoped table's keep rule holds its scope column {scope!r} in its unit and its group (a unit let "
                f"go names its scope; a group never crosses scopes): unit {list(self.unit)}, group {list(self.group)}"
            )

    def plain(self) -> tuple[Any, ...]:
        """the rule as a worker process is handed it: text in tuples (``process_workers.require_plain``).

        :return: ``(unit, group, order, computed)``
        :rtype: tuple
        """
        return (self.unit, self.group, self.order, self.computed)

    @classmethod
    def of(cls, plain: tuple[Any, ...]) -> KeepNewestUnits:
        """the rule from :meth:`plain`'s tuple.

        :param plain: the tuple
        :ptype plain: tuple
        :return: the rule
        :rtype: KeepNewestUnits
        """
        unit, group, order, computed = plain
        return cls(tuple(unit), tuple(group), order, tuple(tuple(entry) for entry in computed))
