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

The declaration itself is plain data with no Arrow, and this module imports pyarrow only guarded, so a schema
declaring one imports without pyarrow (``tests/enforcement/test_core_imports_without_arrow.py``); the Arrow work is
:mod:`~threetears.core.collections.keep_units`'.

**Per change** (decision 59, a full is the previous full plus what was added). :meth:`DeltaKeepRule.keep` takes a
whole state, so a fold that called it read and rewrote every row of the state: 33-45 s per million rows, 8-11 minutes
for ``lsf_projections`` at 10-12 million rows on run 15 (2026-12-07). A rule's per-change form decides from the
change and a small index of the state instead: :meth:`~DeltaKeepRule.index` builds the index once from a state's rows
(a cold start, the one-time conversion of an old-form part), :meth:`~DeltaKeepRule.settle` renews it from each change
and names the rows the change lets go, and :meth:`~DeltaKeepRule.kept` takes them out. Because the rule is monotone,
deciding from the previous full plus the change is deciding from everything, so per change the fold keeps exactly
the rows :meth:`~DeltaKeepRule.keep` keeps (the contract, :meth:`DeltaKeepRule.settle`). A per-run table whose rule
has no per-change form is refused when the fold is configured (:func:`has_per_change_form`), never folded whole.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, ClassVar, Final

from threetears.core.collections.delta_files import joined_key_texts, key_text_table

try:
    import pyarrow as pa
    import pyarrow.compute as pc

    _PYARROW = True
except ImportError:  # NOSILENT: the snapshot extra is optional; kept() and kept_prefixes() refuse without it, saying so
    _PYARROW = False

__all__ = [
    "HELD_ORDER",
    "HELD_UNORDERED",
    "DeltaKeepRule",
    "KeepNewestUnits",
    "KeptChange",
    "Removed",
    "has_per_change_form",
    "has_records",
]

#: the held-units table's column holding a unit's largest order value in its group (null: none of its rows holds one)
HELD_ORDER: Final = "unit_order"

#: the held-units table's column saying a unit holds a row of the group with no order value: it is never let go
HELD_UNORDERED: Final = "unit_unordered"

#: the column a decision names its run by (``keep_record.RUN_SCHEMA``'s ``run_id``): the first column of every key
#: prefix :meth:`DeltaKeepRule.kept_prefixes` answers
_RUN_ID = "run_id"

#: the methods a rule overrides to have a per-change form (:func:`has_per_change_form`); kept() has a default that
#: serves every rule (the rows let_go names, matched on its columns)
_PER_CHANGE = ("index", "settle")


@dataclass(frozen=True, slots=True)
class Removed:
    """what one change of a state removed, as the fold hands it to :meth:`DeltaKeepRule.settle`: one object a change.

    :ivar keys: the keys the change deleted and did not write again: the table's key columns, one row a key (a key the
        state never held may be among them)
    :ivar prefixes: the key prefixes the change cleared, as a delta file names them (each column onto its value's
        text, :func:`~threetears.core.collections.delta_files.under_prefix`): every held row under one is gone, except
        the change's own written rows, which apply after the clear
    """

    keys: Any
    prefixes: tuple[Mapping[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class KeptChange:
    """what :meth:`DeltaKeepRule.settle` decides for one change of a state.

    :ivar index: the state's index after the change and its let-go, the same rows :meth:`DeltaKeepRule.index` gives
        over the state's kept rows (in any order); None for a rule that keeps every row
    :ivar let_go: the rows the change lets go: Arrow, the table's run column plus the product's match columns, each row
        naming every row equal to it on each of its columns; None when nothing goes
    """

    index: Any
    let_go: Any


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
    """the rows of one (table, state) part a full keeps after a fold; subclass it and override :meth:`keep`, and for a
    per-run table :meth:`index` and :meth:`settle` too (its per-change form).

    The base keeps every row: a table that declares no rule keeps everything, and its per-change form is no index and
    nothing ever let go.

    :cvar young_seconds: how far behind its group's newest run a run may still be let go by the rule's thinning: the
        fold keeps runs that young in smaller pieces, since they are rewritten as they thin (for LSF projections
        120 + 15 minutes, 8,100 s; for the 30-minute window feeds, 1,800 s). None: the rule ages no runs, and every
        piece is judged settled
    :cvar version: the rule's version; 0 means the table keeps no decisions record and its rebuild reads as today. A
        rule change that can change any decision raises it; the fill then runs again (a rebuild refuses until it has)
    :cvar run_columns: the table's columns :meth:`runs_of` reads; the fill reads only these, by key

    **The decisions record** (:mod:`~threetears.core.collections.keep_record`). A rule whose :attr:`version` is above 0
    decides per run: :meth:`runs_of` names a table's runs, :meth:`decide` keeps or lets go each, and a rebuild reads
    only the rows of the kept runs (:meth:`kept_prefixes`). WHY a decision is safe even when wrong in one direction:
    the rule is monotone, so a run let go is never kept again, and a decision made over any subset of a group's runs
    that holds the run never drops a run the full set keeps. A decision made from part of the history can only keep
    too much, never drop too much. Keeping too much costs rows read at a rebuild (run 18: about 16.0M rows kept of the
    48.6M a cold start read whole), and the publish step still applies the keep rule to what was read, so the full is
    exact either way. Dropping too much would be missing data; no path can do it, because every dropped decision comes
    from real runs.
    """

    young_seconds: ClassVar[float | None] = None

    version: ClassVar[int] = 0
    """the rule's version; 0 means the table keeps no decisions record and its rebuild reads as today. A rule change
    that can change any decision raises it; the fill then runs again (a rebuild refuses until it has)."""

    run_columns: ClassVar[tuple[str, ...]] = ()
    """the table's columns runs_of reads; the fill reads only these, by key."""

    @classmethod
    def runs_of(cls, table: str, rows: Any) -> Any:
        """the distinct runs in rows, RUN_SCHEMA. rows holds at least run_columns. Raises TypeError when version is 0.

        Runs in a worker process (the load's typing of a state, the fill's pages). Pure.

        :param table: the folded table the rows are of (a decision's ``tbl``)
        :ptype table: str
        :param rows: the table's rows, at least :attr:`run_columns`
        :ptype rows: pyarrow.Table
        :return: the distinct runs, ``keep_record.RUN_SCHEMA``
        :rtype: pyarrow.Table
        :raises TypeError: when :attr:`version` is 0 (the table keeps no record), or a rule of a higher version does
            not override it
        """
        _refuse_unrecorded(cls, "runs_of")
        raise TypeError(f"{cls.__qualname__} declares version {cls.version} but does not say how to name its runs")

    @classmethod
    def decide(cls, runs: Any) -> Any:
        """each run in runs with its decision: RUN_SCHEMA plus kept (bool). runs is any subset of the groups' runs that
        holds each group's newest (contract: kept=False is final; kept=True may be too many). Raises TypeError at 0.

        Runs in a worker process. Pure. The class docstring says why a decision over part of a group's runs is safe.

        :param runs: runs, ``keep_record.RUN_SCHEMA``
        :ptype runs: pyarrow.Table
        :return: each run with its decision, ``RUN_SCHEMA`` plus ``kept``
        :rtype: pyarrow.Table
        :raises TypeError: when :attr:`version` is 0, or a rule of a higher version does not override it
        """
        _refuse_unrecorded(cls, "decide")
        raise TypeError(f"{cls.__qualname__} declares version {cls.version} but does not say how to decide its runs")

    @classmethod
    def kept_prefixes(cls, kept: Any) -> Any:
        """the key prefixes to read for one state's kept decisions (DECISION_SCHEMA rows, kept=True). Columns: run_id
        (int64), then zero or more of the table's key columns that follow run_id in its key, nullable (null: every
        value). Each run_id at most once.

        The base names each kept run whole: its ``run_id`` alone. A rule that keeps only part of some runs (reports:
        a run kept only by the needle's window keeps its 15-minute window's rows) overrides it.

        :param kept: one state's kept decisions, ``keep_record.DECISION_SCHEMA``
        :ptype kept: pyarrow.Table
        :return: the prefixes, ``run_id`` first
        :rtype: pyarrow.Table
        :raises TypeError: when :attr:`version` is 0
        :raises ImportError: without pyarrow
        """
        _refuse_unrecorded(cls, "kept_prefixes")
        if not _PYARROW:
            raise ImportError("a keep rule's kept_prefixes() needs pyarrow: install 3tears[snapshot]")
        runs = pc.unique(kept.column(_RUN_ID).combine_chunks()).cast(pa.int64())
        return pa.table({_RUN_ID: runs})

    @classmethod
    def keep(cls, rows: Any) -> Any:
        """the rows the part keeps, from the folded rows: the old part with every delta since applied.

        Runs in the fold's worker process, on one state's rows at a time. Pure: the same rows in, the same rows out.
        The whole-state form: a cold start and an old-form part's conversion keep by it, and it is the oracle the
        per-change form is tested against.

        :param rows: the folded rows, the table's columns
        :ptype rows: pyarrow.Table
        :return: the rows kept, the same columns
        :rtype: pyarrow.Table
        """
        return rows

    @classmethod
    def index(cls, rows: Any) -> Any:
        """the state's index, from all of its kept rows: what :meth:`settle` decides each later change from, without
        the state's rows. Built once a state (a cold start, an old-form part's conversion), then renewed per change.

        Runs in the fold's worker process. Pure.

        :param rows: one state's kept rows, the table's columns
        :ptype rows: pyarrow.Table
        :return: the index, Arrow; None for a rule that keeps every row (there is nothing to decide)
        :rtype: pyarrow.Table | None
        :raises TypeError: for a rule that overrides :meth:`keep` but has no per-change form: None would say it keeps
            every row, which it does not
        """
        _refuse_whole_only(cls)
        return None

    @classmethod
    def settle(cls, index: Any, written: Any, removed: Removed, held: Callable[[Any], Any]) -> KeptChange:
        """one change of a state, settled: the index renewed from the change, and the rows it lets go.

        **The contract.** Over any sequence of changes, starting from :meth:`index` of a state's kept rows, each change
        applied to the previous full (its prefixes cleared, its deleted and written keys taken out, its written rows
        put in) and then :meth:`kept` with this change's ``let_go`` gives exactly :meth:`keep` of the same rows, and
        the index returned is :meth:`index` of what is kept. It holds because the rule is monotone (the module
        docstring): what was let go before would be let go again. Over adds alone that is :meth:`keep` of every row
        ever written.

        **Bounded by the change.** It reads the change and the index, and the state's rows only through ``held``, for
        runs of the groups the change touched (a group the change removed rows from, read back to find what it still
        holds); never the state's rows otherwise.

        Runs in the fold's worker process. Pure but for ``held``.

        :param index: the state's index before the change (:meth:`index`, or the last settle's); None for a rule
            that keeps every row
        :ptype index: pyarrow.Table | None
        :param written: the change's live rows, the table's columns, one row a key, as the state holds them after it
        :ptype written: pyarrow.Table
        :param removed: the keys the change deleted and the prefixes it cleared
        :ptype removed: Removed
        :param held: a reader the fold supplies: the state's rows of the runs named (an Arrow array of run ids), as the
            change leaves them (before its let-go), read from only the pieces whose run range holds them
        :ptype held: Callable[[pyarrow.Array], pyarrow.Table]
        :return: the renewed index and the rows let go
        :rtype: KeptChange
        :raises TypeError: for a rule that overrides :meth:`keep` but has no per-change form, or when handed an index
            the base never builds
        """
        _refuse_whole_only(cls)
        if index is not None:
            raise TypeError(f"{cls.__qualname__} has no per-change form: it builds no index, yet was handed one")
        return KeptChange(index=None, let_go=None)

    @classmethod
    def kept(cls, rows: Any, let_go: Any) -> Any:
        """``rows`` without the rows ``let_go`` names: each row of ``let_go`` names every row equal to it on each of
        its columns, matched as keys are, by each value's text
        (:func:`~threetears.core.collections.delta_files.key_text_table`). The rows kept keep their order.

        Runs in the fold's worker process, on the rows the fold rewrites (the change's pieces and the let-go runs').

        :param rows: the state's rows the fold rewrites, the table's columns, the change applied
        :ptype rows: pyarrow.Table
        :param let_go: the rows let go (:attr:`KeptChange.let_go`); None when nothing goes
        :ptype let_go: pyarrow.Table | None
        :return: the rows kept, the same columns; ``rows`` itself when nothing goes
        :rtype: pyarrow.Table
        :raises ImportError: without pyarrow
        """
        if let_go is None or let_go.num_rows == 0 or rows.num_rows == 0:
            return rows
        if not _PYARROW:
            raise ImportError("a keep rule's kept() needs pyarrow: install 3tears[snapshot]")
        columns = list(let_go.column_names)
        named = joined_key_texts(key_text_table(let_go, columns), columns)
        gone = pc.is_in(joined_key_texts(key_text_table(rows, columns), columns), value_set=named)
        return rows.filter(pc.invert(pc.fill_null(gone, False)))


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
    ``"bigint"``. WHY SQL in DuckDB: Arrow compute has no one expression for a model's
    family (``split_part`` then ``coalesce``), and an expression is data, so the rule crosses to a worker process as
    text, never as code by name. Row-local only: an aggregate (one row for many) is refused where the rule is
    checked against its table (``keep_units.check_rule``), a window (``OVER (...)``) or a ``;`` here.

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


def has_per_change_form(rule: type[DeltaKeepRule] | None) -> bool:
    """whether a keep rule can be applied per change (:meth:`DeltaKeepRule.settle`): no rule, a rule that keeps every
    row, or one that overrides both :meth:`~DeltaKeepRule.index` and :meth:`~DeltaKeepRule.settle`. The fold calls it
    at configuration and refuses a per-run table whose rule has none, rather than fold that table whole.

    :param rule: the table's keep rule (:attr:`~threetears.core.collections.schema_backed.TableSchema.delta_keep`), or
        None
    :ptype rule: type[DeltaKeepRule] | None
    :return: whether it has a per-change form
    :rtype: bool
    """
    if rule is None:
        return True
    overridden = [_overrides(rule, name) for name in _PER_CHANGE]
    if all(overridden):
        return True
    return not any(overridden) and not _overrides(rule, "keep")


def has_records(rule: type[DeltaKeepRule] | None) -> bool:
    """whether a table's keep rule keeps a decisions record (:attr:`DeltaKeepRule.version` above 0), so its rebuild
    reads only the kept runs' rows (:mod:`~threetears.core.collections.keep_record`).

    :param rule: the table's keep rule, or None
    :ptype rule: type[DeltaKeepRule] | None
    :return: whether it does
    :rtype: bool
    """
    return rule is not None and rule.version > 0


def _refuse_unrecorded(rule: type[DeltaKeepRule], method: str) -> None:
    """refuse a decisions-record method of a rule whose :attr:`~DeltaKeepRule.version` is 0: its table keeps no record.

    :param rule: the rule
    :ptype rule: type[DeltaKeepRule]
    :param method: the method asked
    :ptype method: str
    :raises TypeError: when the rule's version is 0
    """
    if rule.version <= 0:
        raise TypeError(
            f"{rule.__qualname__}.{method}(): the rule's version is {rule.version}, so its table keeps no decisions "
            "record; raise version and override runs_of() and decide() to keep one"
        )


def _overrides(rule: type[DeltaKeepRule], name: str) -> bool:
    """whether ``rule`` or a base between it and :class:`DeltaKeepRule` defines ``name``.

    :param rule: the rule
    :ptype rule: type[DeltaKeepRule]
    :param name: the method
    :ptype name: str
    :return: whether it does
    :rtype: bool
    """
    return any(name in vars(base) for base in rule.__mro__ if base is not DeltaKeepRule and base is not object)


def _refuse_whole_only(rule: type[DeltaKeepRule]) -> None:
    """refuse a rule that has only its whole-state form: the base's per-change answers (no index, nothing let go) are
    true only of a rule that keeps every row.

    :param rule: the rule
    :ptype rule: type[DeltaKeepRule]
    :raises TypeError: when ``rule`` has no per-change form
    """
    if not has_per_change_form(rule):
        raise TypeError(
            f"{rule.__qualname__} has no per-change form: override index() and settle() as well as keep(), or the"
            " fold refuses its table"
        )
