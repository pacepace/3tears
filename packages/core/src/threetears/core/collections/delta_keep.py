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

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, ClassVar

from threetears.core.collections.delta_files import joined_key_texts, key_text_table

try:
    import pyarrow as pa
    import pyarrow.compute as pc

    _PYARROW = True
except ImportError:  # NOSILENT: the snapshot extra is optional; kept() and kept_prefixes() refuse without it, saying so
    _PYARROW = False

__all__ = ["DeltaKeepRule", "KeptChange", "Removed", "has_per_change_form", "has_records"]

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
