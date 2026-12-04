"""the writer names the units a keep rule lets go, from its own copy: the loader names nothing.

**Why** (the owner's decisions of 2026-12-03, "rows the settle lets go", step 3 of 4). A table declaring its keep rule
as data (:class:`~threetears.core.collections.delta_keep.KeepNewestUnits`) has its older units dropped from every copy
while L3 keeps them: copy-only drops, named in the same commit as the rows that make them obsolete
(``LoadDelta.copy_only_prefixes``, ``CallerTransaction.record_copy_only_prefixes``). Which units those are is the
rule's one decision (:func:`~threetears.core.collections.keep_units.units_let_go`) over every unit the groups a load
writes hold. :class:`WriterDrops` gathers those units and names the drops, so the product's loader declares the rule
and names nothing itself.

**Where the units come from: the writer's own copy, its note, and the load.** Never L3: nothing here sends an L3
statement (the owner's ruling: the per-group knowledge is not an L3 table read and written on the load path).

- **The copy's held units** of exactly the groups the load writes: one keyed range read of the copy's held-units table
  (``<table>__held_units``, keyed by the group then the unit) by the groups as key prefixes, in a worker
  (``shared_copy.keyed_version_prefix_rows``, the read ``keyed_prefix_rows_job`` runs), the parts that can hold each
  group searched, never read whole. Rows touched: each written group's held units (a group's units, not its rows).
- **The note**: what this writer's own earlier commits changed that its copy has not applied yet, kept in memory, one
  entry a commit token, each entry Arrow: the units a load wrote and dropped (:meth:`WriterDrops.committed`), and the
  rows the writer removed itself (:meth:`WriterDrops.removed`: the key prefixes its delete markers named, a scope it
  cleared). Applied over the copy's held units in the log's order, each commit as its delta file applies: its removals
  first, then its units, then its drops. So a unit this writer removed is not held (it outranks nothing) until its copy
  applies the removal, and a unit it wrote again in a later commit is held again. Why removals too (the owner's ruling,
  2026-12-03): until the copy applies a removal its held units still show the unit, and a load of an older unit of the
  group was named as let go, leaving the group holding neither. An entry goes once the copy holds its commit: the
  copy's mark of the table (``CopyFollower.current()``'s marks) at or past the token, and none of the entry's scopes held
  back by the copy's label (a ``PartialStamp``'s ``held``; a removal spanning every scope, the empty prefix, waits for
  none held back). From then the copy's own held units are the truth. No clock and no poll: it is pruned at the next
  call, from the position the caller hands in.
- **The load's own removals**: the key prefixes a replacing load removes in its own commit (``name(replaces=)``, the
  prefixes of its ``LoadDelta.replaces``, or of its delete markers then new rows in one commit). The load is named
  before its commit, so its removal is not in the note yet; a unit held and written is one unit at its largest order
  value of either (``keep_units.units_let_go``), so the unit's old rows would set its order value, and a replacement
  lowering it would name a unit lying between the old value and the new as let go for that load. Applied after the
  note, as a removal noted at the load's own token would be: removals first, then the load's units. A filter of the
  held units already read, no read of its own. **The caller's duty**: a replacing load passes its replaced prefixes to
  :meth:`WriterDrops.name` and the same prefixes to :meth:`WriterDrops.removed` with its commit's token once it lands.
- **The load's own units**: ``held_units_of`` over its rows, in the same worker job.

**Writes the rule's monotone note leaves out** (``KeepNewestUnits``: a write that lowers a held row's order value or
deletes a group's newest unit). Here the writer names its drops from its own copy and note, so a removal this writer
made is covered once it is handed in: a replacing load that lowers a unit's order value, when it passes ``replaces``
to :meth:`WriterDrops.name` and :meth:`WriterDrops.removed`; a deleted newest unit, when its commit is noted with
:meth:`WriterDrops.removed`. Still outside: an update that lowers a row's order value in place (no replaced prefix, no
delete marker: the copy's old value counts until it applies the commit), and any removal the caller does not hand in.

A unit let go may lie in a group the load does not write, which may keep it (a unit is kept while any of its groups
keeps it). So each unit the first decision lets go is read back from the copy's table by its key prefix (a unit is a
leading slice of the key), its groups found, and the held units of any group not yet read are read and the decision
made again over them: only a unit let go both times is named. Rows touched: the let-go units' rows, and their other
groups' held units.

**Takeover and restart** (the owner's rule, 2026-12-03). The note is in memory only: a writer that took the lease
after another writer, or restarted, does not know units written before it that its copy has not applied. So a scope (a
state) is named for only once it is **ready**: its copy's mark of the table is at or past the **takeover head** (the
table's newest epoch in the change log as it stood at the first :meth:`WriterDrops.ready` with a scope waiting, read
once from NATS through the writer's generation source, never L3, and kept), the scope is not held back by the copy's
label, and the copy's held units are derived (no whole settle due). Every commit this writer did not make is at or
before that head: the caller lets the object go whenever another writer held the lease in between (judged from its
lease record, "Tied to the writer's own holdings"), so no other writer committed after the head was read. Every later
commit is this writer's own and in its note. So a scope stays ready for this object's life, and a scope asked
while the writer keeps loading others is judged against a fixed head, never one its own loads keep moving (which
could starve it). A scope not ready is skipped that round: the caller loads the others and tries it again the next
round. Nothing blocks, nothing waits, no time rule, and the lease is kept.

**Tied to the writer's own holdings by its caller** (the owner's ruling, 2026-12-03). The object holds and checks no
lease. The caller keeps one :class:`WriterDrops` across its own takes of the table's write lease, and makes a new one
only at process start or when its lease record says another writer held the lease since its own last holding. Why:
this writer knows its own commits, they are in its note, so a lease it lets go and takes again with no one between
leaves nothing it does not know; only another writer's commits, or a restart that lost the note, need the catch-up
wait against a head read after the lease is held. It calls :meth:`WriterDrops.ready` and :meth:`WriterDrops.name` only
while holding the lease (so the takeover head is read after the lease is held: no other writer can commit after it,
the lease fencing it).

**Gauges** (metrics only; alerting is Grafana's): ``threetears_keep_units_scope_skipped`` (1 while a scope is skipped
for its copy not being ready, 0 once ready) and ``threetears_keep_units_copy_behind`` (how far behind the takeover head
the copy's mark of the table was, in log positions, at the last check of a scope not ready yet; 0 once past it), by
table and scope.

**Imports.** pyarrow, NumPy and DuckDB are optional extras of core, so the worker's half is imported guarded, as
``keep_units`` imports them: this module imports without them, and a call refuses, saying which is missing.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final, Protocol

from threetears.core.collections.delta_keep import KeepNewestUnits
from threetears.core.collections.generation import split_generation_token
from threetears.core.collections.schema_backed import rail_arrow_types
from threetears.core.frozen_state import EMPTY, with_entry, without_entries
from threetears.interfaces.errors import PicklesWhole
from threetears.observe.metrics import gauge

try:
    import pyarrow as pa
    import pyarrow.compute as pc

    from threetears.core.arrow_keys import (
        distinct_keys,
        prefix_table_schema,
        prefix_widths,
        rows_named,
        rows_not_named,
    )
    from threetears.core.collections.keep_units import held_units_of, units_let_go
    from threetears.core.collections.shared_copy import keyed_version_prefix_rows, recorded_rule
    from threetears.core.shared_arrow import version_files

    _PYARROW = True
except ImportError:  # NOSILENT: the arrow extra is optional; every call refuses without it, saying so
    _PYARROW = False

if TYPE_CHECKING:
    from threetears.core.collections.copy_parts import PartRule
    from threetears.core.collections.moved_keys import JobPool
    from threetears.core.collections.moved_rows import CopyAt
    from threetears.core.collections.schema_backed import TableSchema
    from threetears.core.shared_arrow import JobContext

__all__ = [
    "DropCounts",
    "LogHead",
    "NamedDrops",
    "ScopeNotReadyError",
    "WriterCopy",
    "WriterDrops",
]

#: the handed table of the load's rows, and of each pending commit's units and drops (``note<i>units``, ``note<i>drops``)
#: and the removals it committed (``note<i>removed``, its key prefixes; ``note<i>cleared``, its cleared scopes), each
#: handed only when the commit has it; and the key prefixes the load itself replaces (``replaces``), handed only when
#: it names some
_ROWS: Final = "rows"
_REPLACES: Final = "replaces"
_NOTE: Final = "note"
_REMOVED: Final = "removed"
_CLEARED: Final = "cleared"
#: the result's tables: the load's own units (for the note) and the units let go
_UNITS: Final = "units"
_DROPS: Final = "drops"
#: a result piece's bytes: a load's units and its drops are a few rows a group
_RESULT_PIECE_BYTES: Final = 1 << 20

_SKIPPED = gauge(
    "threetears_keep_units_scope_skipped",
    description="1 while a scope of a table keeping by a rule as data is skipped by its writer because the writer's "
    "copy is not ready for it (short of the takeover head, held back, or its held units not derived), else 0",
    label_names=("table", "scope"),
)
_BEHIND = gauge(
    "threetears_keep_units_copy_behind",
    description="how far behind the takeover head (the log's head as its writer first read it, kept) the writer's copy "
    "of a table was, in log positions, at the last check of a scope not ready yet; 0 once past it",
    label_names=("table", "scope"),
)


def _require_arrow() -> None:
    if not _PYARROW:
        raise ImportError("a writer names its drops in Arrow: install 3tears[arrow]")


class LogHead(Protocol):
    """the change log's head for a table: the writer's generation source (``GenerationSource.current``), read from the
    epoch log in NATS."""

    async def current(self, table_name: str) -> str:
        """the table's current generation, ``incarnation:sequence``: the sequence of its newest epoch in the log.

        :param table_name: the table
        :ptype table_name: str
        :return: the token
        :rtype: str
        """
        ...


class ScopeNotReadyError(PicklesWhole, ValueError):
    """a load's rows hold a scope its writer's copy is not ready for (:meth:`WriterDrops.ready` did not answer it):
    the drops of that scope cannot be named, so its rows are not loaded this round.

    :ivar table: the table
    :ivar scopes: the scopes not ready
    """

    def __init__(self, table: str, scopes: Sequence[str]) -> None:
        self.table = table
        self.scopes = tuple(scopes)
        super().__init__(
            f"{table}: the writer's copy is not ready for {list(self.scopes)}: ask WriterDrops.ready() first and load "
            "only the scopes it answers"
        )


@dataclass(frozen=True, slots=True)
class WriterCopy:
    """the writer's copy as one call reads it: a version, leased by the caller for the call, and where it stands.

    :ivar copy: the version (``CopyAt``: its store's root and the version; each table is read by the rule the version
        recorded for its parts, never ``CopyAt.rules``)
    :ivar applied: the copy's mark of the table in that version (the token it has applied through); None for none
    :ivar held: the scopes the copy's label holds at an older epoch than its mark: a ``PartialStamp``'s ``held``, a
        settled stamp's ``pending``
    :ivar derived: whether the version holds the held units it derives: False while the copy's whole settle is due
        (``SharedCopyBackend.whole_settle_due``, read before the version was pinned)
    """

    copy: CopyAt
    applied: str | None
    held: frozenset[str] = frozenset()
    derived: bool = True

    @classmethod
    def of(
        cls, copy: CopyAt, table: str, stamp: Any, marks: Mapping[str, str | None], *, settle_due: bool = False
    ) -> WriterCopy:
        """the copy as ``CopyFollower.current()`` pins it: the version (``copy``), its stamp and each table's mark.

        :param copy: the pinned version
        :ptype copy: CopyAt
        :param table: the table
        :ptype table: str
        :param stamp: the stamp the version is labelled with (a ``PartialStamp``, or the writer's settled stamp)
        :ptype stamp: Any
        :param marks: each table's mark of the change the version holds
        :ptype marks: Mapping[str, str | None]
        :param settle_due: the copy's whole settle is due (``SharedCopyBackend.whole_settle_due``, read before the pin)
        :ptype settle_due: bool
        :return: the copy
        :rtype: WriterCopy
        """
        held = getattr(stamp, "held", None)
        if not isinstance(held, frozenset):
            held = frozenset(getattr(stamp, "pending", frozenset()))
        return cls(copy=copy, applied=marks.get(table), held=held, derived=not settle_due)


@dataclass(frozen=True, slots=True)
class DropCounts:
    """what naming one load's drops cost, counted (never timed).

    :ivar groups: the groups the load writes
    :ivar held_rows_read: the copy's held-units rows read, by the groups as key prefixes
    :ivar held_parts_read: the held-units parts mapped by those reads
    :ivar unit_rows_read: the copy's rows of the units let go, read by the units as key prefixes (their groups)
    :ivar unit_parts_read: the table's parts mapped by that read
    :ivar noted_units: the note's units counted beside the copy's (those of the groups decided)
    :ivar removed_units: the held units (the copy's or the note's, of the groups decided) the note's removals and the
        load's own replaced prefixes took out: this writer's own removals its copy has not applied
        (:meth:`WriterDrops.removed`, :meth:`WriterDrops.name`'s ``replaces``), filtered from the rows already read,
        never a read of their own
    :ivar units_named: the units named as drops
    """

    groups: int = 0
    held_rows_read: int = 0
    held_parts_read: int = 0
    unit_rows_read: int = 0
    unit_parts_read: int = 0
    noted_units: int = 0
    removed_units: int = 0
    units_named: int = 0


@dataclass(frozen=True, slots=True)
class NamedDrops:
    """one load's drops: what rides its commit, and what the writer notes once it lands.

    :ivar copy_only_prefixes: each unit let go, its key prefix columns and values: ``LoadDelta(copy_only_prefixes=)``,
        ``CallerTransaction.record_copy_only_prefixes(collection, prefixes)``
    :ivar copy_only_scope: their scope for a table keyed without its scope; always None here (a scoped table's unit
        holds its scope column)
    :ivar drops: the same units, as Arrow (the unit's columns)
    :ivar units: the load's own held units, as Arrow: what :meth:`WriterDrops.committed` notes
    :ivar scopes: the scopes the load's rows hold
    :ivar counts: what naming them cost
    """

    copy_only_prefixes: tuple[Mapping[str, Any], ...]
    copy_only_scope: Any
    drops: Any
    units: Any
    scopes: frozenset[str]
    counts: DropCounts


@dataclass(frozen=True, slots=True)
class _Noted:
    """a commit of this writer its copy has not applied: what it removed (key prefixes, cleared scopes), the units it
    wrote, the units it dropped, and the scopes it touched. Applied in that order, as the commit's delta file is: its
    cleared prefixes first, then its rows, then its copy-only drops. Each table is Arrow, None where the commit has
    none.

    :ivar units: the load's held units (:meth:`WriterDrops.committed`)
    :ivar drops: the load's units let go
    :ivar scopes: the scopes the commit touched, for the copy's held-back check
    :ivar removed: the key prefixes it removed (``arrow_keys.prefix_table_schema`` of the unit's columns)
    :ivar cleared: the scopes it cleared, one column: the table's scope column
    :ivar every_scope: whether a removal spans every scope (a prefix not naming the scope column: the empty prefix)
    """

    units: Any = None
    drops: Any = None
    scopes: frozenset[str] = frozenset()
    removed: Any = None
    cleared: Any = None
    every_scope: bool = False


@dataclass(frozen=True, slots=True)
class _Answer:
    """what the worker's job answers beside its result tables (pickled back: small)."""

    prefixes: tuple[Mapping[str, Any], ...]
    scopes: tuple[str, ...]
    counts: DropCounts


def _behind(applied: str | None, head: str) -> int:
    """how far ``applied`` is behind ``head``, in log positions: 0 at or past it; the head's whole sequence for a mark
    of another log (or none)."""
    at = split_generation_token(head)
    if at is None:
        raise ValueError(f"the log's head {head!r} is not a followable token, incarnation:sequence")
    mark = None if applied is None else split_generation_token(applied)
    if mark is None or mark[0] != at[0]:
        return at[1]
    return max(at[1] - mark[1], 0)


class WriterDrops:
    """names the units a table's keep rule lets go in each load, from the writer's own copy, its note of what the copy
    has not applied, and the load's rows (the module's docstring). One a table and a writer; one load of the table at a
    time. Kept across this writer's own takes of the write lease; made anew only at process start or when the lease
    record says another writer held the lease since (this writer's own commits are in its note; another's are not).
    Ask :meth:`ready` and :meth:`name` only while holding the lease (the module's "Tied to the writer's own holdings").

    A load: :meth:`ready` (the scopes the copy is ready for; load those alone), then :meth:`name` over the load's rows
    (the drops, handed to the load: ``LoadDelta(copy_only_prefixes=named.copy_only_prefixes,
    copy_only_scope=named.copy_only_scope)``), then :meth:`committed` with the commit's token of the table
    (``load_files(on_commit=)``'s generations, ``CallerTransaction.committed_generations``) once it lands.

    **The caller's duty for removals**: every commit of this writer that removes rows of the table calls
    :meth:`removed` with the commit's token once it lands, naming what the commit's delete named: its
    ``delete_prefixes`` prefixes (a run the source let go), a load's ``LoadDelta.replaces`` (a unit's rows replaced: same
    token as its :meth:`committed`), a scope it cleared. A removal not noted outranks older loads of its group until the
    copy applies it. A load that replaces rows also hands the same prefixes to :meth:`name` before its commit
    (``name(rows, copy, replaces=delta_replaces)``): its own removal is not noted yet, and the units' old rows would
    otherwise count for this load's naming.

    :param schema: the table's schema: it declares its rule (``delta_keep_units``) and its state scope
    :ptype schema: TableSchema
    :param pool: the pod's worker pool (``ComputeWorkers.pool``), over the copy's store
    :ptype pool: JobPool
    :param head: the change log's head for the table, read from NATS (the writer's generation source): read once, the
        takeover head
    :ptype head: LogHead
    :raises ValueError: for a table declaring no rule as data, or no state scope
    """

    def __init__(self, schema: TableSchema, *, pool: JobPool, head: LogHead) -> None:
        rule = schema.delta_keep_units
        if rule is None:
            raise ValueError(f"{schema.name}: the writer names drops for a table declaring its keep rule as data")
        if schema.delta_state_scope is None:
            raise ValueError(f"{schema.name}: the writer names drops per scope: the table declares delta_state_scope")
        self._table = schema.name
        self._rule: KeepNewestUnits = rule
        self._scope: tuple[str, str] = (schema.delta_state_scope[0], schema.delta_state_scope[1])
        self._held = KeepNewestUnits.held_name(schema.name)
        self._key: tuple[str, ...] = tuple(schema.primary_key)
        #: the unit's columns as Arrow fields, typed as the copy holds them: what a removal's prefixes are typed by.
        #: Without the arrow extra, empty: :meth:`removed` refuses first
        self._unit_fields: tuple[Any, ...] = ()
        if _PYARROW:
            types = rail_arrow_types([column for column in schema.columns if column.name in rule.unit])
            self._unit_fields = tuple(pa.field(column, types[column]) for column in rule.unit)
        self._pool = pool
        self._head = head
        #: the scopes ready for this object's life (the module's "Takeover and restart")
        #: replaced whole on each change, never changed in place (``threetears.core.frozen_state``)
        self._ready: frozenset[str] = frozenset()
        #: each commit of this writer its copy has not applied, by its token of the table
        #: a read-only snapshot replaced whole on each change; its values are Arrow
        self._note: Mapping[str, _Noted] = EMPTY
        #: the log's incarnation the note and the ready scopes are of; None before the first copy seen
        self._incarnation: str | None = None
        #: the log's head as it stood when this object first had a scope waiting (the takeover head), kept: read once
        #: an object's life (again once after a restored log); None until then
        self._takeover: str | None = None

    @property
    def table(self) -> str:
        """the table.

        :return: its name
        :rtype: str
        """
        return self._table

    @property
    def noted(self) -> tuple[str, ...]:
        """the commit tokens noted and not yet applied by the copy, oldest first.

        :return: the tokens
        :rtype: tuple[str, ...]
        """
        return tuple(self._ordered())

    def scope_of(self, value: Any) -> str:
        """the scope a row whose scope column holds ``value`` belongs to, as :meth:`ready` takes it (``state:GA``).

        :param value: the scope column's value
        :ptype value: Any
        :return: the scope
        :rtype: str
        """
        return f"{self._scope[1]}{value}"

    def _ordered(self) -> list[str]:
        """the noted tokens in the log's order."""
        return sorted(self._note, key=lambda token: (split_generation_token(token) or ("", 0))[1])

    def _prune(self, copy: WriterCopy) -> None:
        """let go of each noted commit the copy holds; start again (nothing noted, nothing ready) when the copy's mark
        is of another log than the note's (a restored log: its tokens are not comparable)."""
        mark = None if copy.applied is None else split_generation_token(copy.applied)
        if mark is None:
            return
        incarnation, applied = mark
        if self._incarnation is None:
            self._incarnation = incarnation
        if incarnation != self._incarnation:
            self._note = EMPTY
            self._ready = frozenset()
            self._takeover = None
            self._incarnation = incarnation
            return
        applied_tokens = [
            token
            for token, noted in self._note.items()
            if (at := split_generation_token(token)) is not None
            and at[0] == incarnation
            and at[1] <= applied
            and not noted.scopes & copy.held
            and not (noted.every_scope and copy.held)
        ]
        if applied_tokens:
            self._note = without_entries(self._note, applied_tokens)

    async def ready(self, copy: WriterCopy, scopes: Iterable[str]) -> frozenset[str]:
        """the scopes of ``scopes`` the copy is ready for: those whose drops :meth:`name` can name. A scope not ready
        is skipped this round (load nothing of it) and asked again the next.

        Judged against the **takeover head**: the log's head read once, at the first call with a scope waiting, and
        kept. Why fixed (the owner's question, 2026-12-03: how is a waiting scope kept from stalling): what a new writer
        does not know is only what was written before it held the lease and is not yet in its copy, and every such
        commit is at or before the head as it stood at that first call (the lease is held then: no other writer
        commits after it). That first call may come from an earlier holding of the same writer, the object kept across
        its own takes of the lease; the answer stays true because a holding after another writer's uses a new object
        (the module's "Tied to the writer's own holdings"). Everything this writer commits later is its note's.
        Judged against the live head, a scope
        asked while this writer keeps loading the others would chase a head its own loads keep moving, its copy
        always a commit or more behind, and might never be loaded. So the head is read once an object's life (and once
        more after a restored log's incarnation, whose tokens are not comparable), never each round.

        :param copy: the writer's copy now
        :ptype copy: WriterCopy
        :param scopes: the scopes the caller would load (:meth:`scope_of`)
        :ptype scopes: Iterable[str]
        :return: the ready ones
        :rtype: frozenset[str]
        :raises GenerationUnavailableError: when the log's head cannot be read
        """
        self._prune(copy)
        asked = frozenset(scopes)
        waiting = sorted(asked - self._ready)
        if waiting:
            if self._takeover is None:
                # the one read of the head (NATS): every commit this writer did not make is at or before it
                self._takeover = await self._head.current(self._table)
            behind = _behind(copy.applied, self._takeover)
            for scope in waiting:
                ready = behind == 0 and copy.derived and scope not in copy.held
                _SKIPPED.labels(table=self._table, scope=scope).set(0 if ready else 1)
                _BEHIND.labels(table=self._table, scope=scope).set(behind)
                if ready:
                    self._ready = self._ready | {scope}
        return asked & self._ready

    async def name(self, rows: Any, copy: WriterCopy, *, replaces: Sequence[Mapping[str, Any]] = ()) -> NamedDrops:
        """the units the rule lets go once ``rows`` are written: read from the copy by key prefix, beside the note and
        the rows' own units, decided in one worker job. The caller holds a lease on ``copy``'s version for the call.

        A load that replaces rows (its ``LoadDelta.replaces``, or delete markers then new rows in one commit) hands
        the prefixes it replaces as ``replaces``: every unit under them is taken out of the held units (the copy's and
        the note's) before the load's own units are counted, exactly as a removal noted at the load's own token would
        be (its delta file's order: the cleared prefixes, then its rows). Why (the owner's ruling, 2026-12-03): the load
        is named before its commit, so its own removal is not in the note yet; a unit's old rows still held count as
        its order value (a unit held and written is one unit, its largest order value of either), and a replacement
        lowering that value named a unit between the old value and the new as let go for that load. The same prefixes
        go to :meth:`removed` with the commit's token once it lands, which makes the later loads right. No read of its
        own: a filter of the held units already read by the load's groups.

        :param rows: the rows the load writes of the table (every column the rule reads, as the copy holds them)
        :ptype rows: pyarrow.Table
        :param copy: the writer's copy now
        :ptype copy: WriterCopy
        :param replaces: the key prefixes the load's commit replaces, each a leading slice of the unit
            (``{"state": "GA", "run_id": 7}``; ``{}``: the whole table), as its ``LoadDelta.replaces`` names them
        :ptype replaces: Sequence[Mapping[str, Any]]
        :return: the drops, for the load's commit, and the load's units, for :meth:`committed`
        :rtype: NamedDrops
        :raises ValueError: for a load of no row; for a replaced prefix that is not a leading slice of the unit (one
            wider than the unit replaces part of a unit, whose other rows may still hold it)
        :raises ScopeNotReadyError: when the rows hold a scope :meth:`ready` has not answered
        :raises LookupError: when the copy's version holds no held-units table of the table
        """
        _require_arrow()
        if not rows.num_rows:
            raise ValueError(f"{self._table}: a load writing no row of the table names no drops")
        replaced, _, _ = self._unit_prefixes(replaces)
        self._prune(copy)
        handed: dict[str, Any] = {_ROWS: rows}
        if replaced is not None:
            handed[_REPLACES] = replaced
        order = self._ordered()
        for at, token in enumerate(order):
            noted = self._note[token]
            for part, table in ((_REMOVED, noted.removed), (_CLEARED, noted.cleared)):
                if table is not None:
                    handed[f"{_NOTE}{at}{part}"] = table
            for part, table in ((_UNITS, noted.units), (_DROPS, noted.drops)):
                if table is not None:
                    handed[f"{_NOTE}{at}{part}"] = table
        done = await self._pool.run(
            let_go_job,
            copy.copy.root,
            copy.copy.version,
            self._rule.plain(),
            self._held,
            self._table,
            self._scope,
            len(order),
            read=False,
            tables=handed,
            result_pieces=_RESULT_PIECE_BYTES,
        )
        answer: _Answer = done.value
        segment = done.segment
        if segment is None:
            raise RuntimeError(f"{self._table}: the drops' job wrote no result")
        try:
            # kept past the close, the tables keep their files (the store counts them) until the note lets them go
            units, drops = segment.tables[_UNITS], segment.tables[_DROPS]
        finally:
            segment.close()
        refused = sorted(set(answer.scopes) - self._ready)
        if refused:
            raise ScopeNotReadyError(self._table, refused)
        return NamedDrops(
            copy_only_prefixes=answer.prefixes,
            copy_only_scope=None,
            drops=drops,
            units=units,
            scopes=frozenset(answer.scopes),
            counts=answer.counts,
        )

    def committed(self, named: NamedDrops, token: str) -> None:
        """note a commit of ``named``'s load (its token of the table) until the copy applies it. A load committing in
        several requests is noted at each (or at its last, which carries the drops). A removal noted at the same token
        (:meth:`removed`, either call first) is kept and applies before the load's units, as the commit's delta file's
        cleared prefixes apply before its rows.

        :param named: the load's drops, as :meth:`name` answered
        :ptype named: NamedDrops
        :param token: the commit's generation token of the table
        :ptype token: str
        :return: nothing
        :rtype: None
        :raises ValueError: for a token that is not ``incarnation:sequence``
        """
        self._noting(token)
        noted = self._note.get(token, _Noted())
        entry = replace(noted, units=named.units, drops=named.drops, scopes=noted.scopes | named.scopes)
        self._note = with_entry(self._note, token, entry)

    def removed(self, token: str, *, prefixes: Sequence[Mapping[str, Any]] = (), scopes: Iterable[str] = ()) -> None:
        """note rows of the table this writer removed in a commit (its token of the table) until the copy applies it:
        every unit under ``prefixes``, and every unit of each scope of ``scopes``. Until then :meth:`name` counts none
        of them held: a unit this writer removed does not outrank a load of an older unit of its group. Once the copy
        holds the commit (its mark at or past the token, none of the removal's scopes held back by its label) the entry
        goes and the copy's own held units are the truth. A unit written again by a later commit of this writer is held
        again: the note applies in the log's order, and a commit's removals before its own rows (a commit that both
        removes and writes a unit, one token, holds the unit written).

        Why (the owner's ruling, 2026-12-03): the note recorded only loads, so a unit this writer deleted (a run the
        source let go, a cleared state, a unit's rows replaced) stayed held in the copy until applied, outranked an
        older load of its group, and the load was named as let go: the group held neither.

        Named from what the caller has at commit time, with no read: the prefixes its delete markers named
        (``delete_prefixes(prefixes)``, a load's ``LoadDelta.replaces``), or the scope it cleared. Each prefix is a
        leading slice of the unit (``{"state": "GA", "run_id": 7}``: every unit of that run; ``{}``: the whole table).
        A cleared scope is a filter on the scope column of the held units :meth:`name` already reads by the groups a
        load writes: no unit of the scope is read or listed, so its cost is the load's, not the scope's.

        :param token: the commit's generation token of the table
        :ptype token: str
        :param prefixes: the key prefixes the commit removed, each the unit's leading columns and their values
        :ptype prefixes: Sequence[Mapping[str, Any]]
        :param scopes: the scopes the commit cleared whole (:meth:`scope_of`, ``state:GA``)
        :ptype scopes: Iterable[str]
        :return: nothing
        :rtype: None
        :raises ValueError: for a token that is not ``incarnation:sequence``; for no prefix and no scope; for a prefix
            that is not a leading slice of the unit (one wider than the unit removes part of a unit, whose other rows
            may still hold it, and is not a unit's removal); for a scope not of this table's naming
        :raises ImportError: without the arrow extra
        :raises pyarrow.ArrowInvalid: for a prefix value the unit's column does not take
        """
        _require_arrow()
        cleared = tuple(scopes)
        if not prefixes and not cleared:
            raise ValueError(f"{self._table}: a removal names key prefixes or scopes")
        column, named = self._scope
        removed, touched, every_scope = self._unit_prefixes(prefixes)
        values: list[str] = []
        for scope in cleared:
            if not scope.startswith(named):
                raise ValueError(f"{self._table}: a cleared scope is named {named}<value> (scope_of), not {scope!r}")
            values.append(scope[len(named) :])
            touched.append(scope)
        self._noting(token)
        scope_rows = None
        if values:
            kind = self._unit_fields[self._rule.unit.index(column)].type
            scope_rows = pa.table({column: pa.array(values, pa.string()).cast(kind)})
        noted = self._note.get(token, _Noted())
        entry = replace(
            noted,
            scopes=noted.scopes | frozenset(touched),
            removed=_joined(noted.removed, removed),
            cleared=_joined(noted.cleared, scope_rows),
            every_scope=noted.every_scope or every_scope,
        )
        self._note = with_entry(self._note, token, entry)

    def _unit_prefixes(self, prefixes: Sequence[Mapping[str, Any]]) -> tuple[Any, list[str], bool]:
        """``prefixes`` as Arrow (``arrow_keys.prefix_table_schema`` of the unit's columns, typed by their declared
        types, never inferred; None for none), the scopes they name, and whether one spans every scope (narrower than
        the scope column: the empty prefix). Each must be a leading slice of the unit: one wider than the unit removes
        part of a unit, whose other rows may still hold it, and is refused. What :meth:`removed` notes and
        :meth:`name`'s ``replaces`` hands to the job.

        :param prefixes: key prefixes, each the unit's leading columns and their values
        :ptype prefixes: Sequence[Mapping[str, Any]]
        :return: the prefixes as Arrow, the scopes they name, whether one spans every scope
        :rtype: tuple[pyarrow.Table | None, list[str], bool]
        :raises ValueError: for a prefix that is not a leading slice of the unit
        :raises pyarrow.ArrowInvalid: for a prefix value the unit's column does not take
        """
        column = self._scope[0]
        unit = self._rule.unit
        # the scope column's place in the unit: a prefix as wide or wider names its scope, a narrower one spans all
        scope_at = unit.index(column)
        widths: list[int] = []
        touched: list[str] = []
        every_scope = False
        for prefix in prefixes:
            width = len(prefix)
            if set(prefix) != set(unit[:width]):
                if width > len(unit) and set(prefix) == set(self._key[:width]):
                    raise ValueError(
                        f"{self._table}: a removal of {dict(prefix)!r} is narrower than a unit {list(unit)}: the unit's "
                        "other rows may still hold it, so it is no unit's removal"
                    )
                raise ValueError(f"{self._table}: a removed prefix {dict(prefix)!r} is a leading slice of {list(unit)}")
            widths.append(width)
            if width > scope_at:
                touched.append(self.scope_of(prefix[column]))
            else:
                every_scope = True
        if not prefixes:
            return None, touched, every_scope
        # a few prefixes a commit, typed by the unit's declared columns (never inferred): the note keeps Arrow
        fields = self._unit_fields
        table = pa.Table.from_arrays(
            [
                *(pa.array([prefix.get(field.name) for prefix in prefixes], field.type) for field in fields),
                pa.array(widths, pa.int32()),
            ],
            schema=prefix_table_schema(list(fields)),
        )
        return table, touched, every_scope

    def _noting(self, token: str) -> None:
        """refuse a token not of the log; take its incarnation when none is known yet."""
        at = split_generation_token(token)
        if at is None:
            raise ValueError(f"{self._table}: a commit's token is incarnation:sequence, not {token!r}")
        if self._incarnation is None:
            self._incarnation = at[0]


def _joined(noted: Any, more: Any) -> Any:
    """a commit's removals so far and more of the same kind, one table (either may be None)."""
    if noted is None:
        return more
    if more is None:
        return noted
    return pa.concat_tables([noted, more])


# -- in a worker --------------------------------------------------------------------------------------------------------


def _held_of(root: str, version: str, rule: PartRule, groups: Any, files: Mapping[str, Any]) -> tuple[Any, int, int]:
    """the held units of ``groups`` (key prefixes of the held-units table), and the rows and parts the read touched."""
    read = keyed_version_prefix_rows(root, version, rule, groups, files=files)
    return read.rows.combine_chunks(), read.counts.taken, read.counts.parts_mapped


#: a pending commit as the job is handed it: its removed prefixes, its cleared scopes, its units, its drops (each
#: Arrow, None where it has none)
_Pending = tuple[Any, Any, Any, Any]


def _pending_of(tables: Mapping[str, Any], at: int) -> _Pending:
    """the ``at``-th pending commit's handed tables, None for each it was not handed."""
    name = f"{_NOTE}{at}"
    return (
        tables.get(f"{name}{_REMOVED}"),
        tables.get(f"{name}{_CLEARED}"),
        tables.get(f"{name}{_UNITS}"),
        tables.get(f"{name}{_DROPS}"),
    )


def _without_removed(held: Any, removed: Any, cleared: Any, scope_column: str) -> Any:
    """``held`` without the units a commit removed: those under its prefixes (each width matched on the unit's leading
    columns; the empty prefix is every unit) and those of its cleared scopes. A filter of the rows already read."""
    if removed is not None:
        for each in prefix_widths(removed):
            if not held.num_rows:
                break
            if not each.num_columns:
                return held.slice(0, 0)
            held = held.take(rows_not_named(held, each, each.column_names))
    if cleared is not None and held.num_rows:
        held = held.take(rows_not_named(held, cleared, [scope_column]))
    return held


def _pending(
    rule: KeepNewestUnits, scope_column: str, held: Any, notes: Sequence[_Pending], groups: Any
) -> tuple[Any, int, int]:
    """``held`` (the copy's units of ``groups``), then each pending commit in the log's order: the units it removed
    taken out, its units of ``groups`` added, the units it dropped taken out (its delta file's order: clears, rows,
    copy-only drops). And how many noted units were counted, and how many held units its removals took out."""
    counted = taken = 0
    names = held.schema.names
    for removed, cleared, units, drops in notes:
        before = held.num_rows
        held = _without_removed(held, removed, cleared, scope_column)
        taken += before - held.num_rows
        if units is not None:
            mine = units.take(pa.array(rows_named(units, groups, rule.group), pa.int64()))
            if mine.num_rows:
                counted += mine.num_rows
                held = pa.concat_tables([held, mine.select(names).cast(held.schema)])
        if drops is not None and drops.num_rows and held.num_rows:
            held = held.take(rows_not_named(held, drops, rule.unit))
    return held.combine_chunks(), counted, taken


def _decided(
    rule: KeepNewestUnits, scope_column: str, held: Any, notes: Sequence[_Pending], groups: Any, replaced: Any
) -> tuple[Any, int, int]:
    """:func:`_pending`, then the load's own replaced prefixes taken out (None for none): the load commits after every
    noted commit, its removals before its rows. The counts as :func:`_pending`'s, the load's removals in ``taken``."""
    held, counted, taken = _pending(rule, scope_column, held, notes, groups)
    if replaced is None:
        return held, counted, taken
    before = held.num_rows
    held = _without_removed(held, replaced, None, scope_column)
    return held.combine_chunks(), counted, taken + before - held.num_rows


def let_go_job(
    context: JobContext,
    root: str,
    version: str,
    plain: tuple[Any, ...],
    held_table: str,
    table: str,
    scope: tuple[str, str],
    notes: int,
) -> _Answer:
    """one load's drops, in a worker of the copy's ``SharedArrowPool`` (``read=False``; the caller leases ``version``).
    Handed: the load's rows, each pending commit's removals, units and drops in the log's order, and the prefixes the
    load replaces (taken out after the pending commits, before the load's units). Writes the load's own units and the
    units let go; answers the drops as prefixes, the rows' scopes and what it cost.

    The groups the load writes are read from the copy's held units by key prefix; the units the decision lets go are
    read from the copy's table by their key prefix, and any group of theirs not read yet is read and the decision made
    again over it, so a unit another group keeps is never named.

    :param context: the job's handed tables and result slot
    :ptype context: JobContext
    :param root: the copy's store's directory
    :ptype root: str
    :param version: the version, leased by the caller
    :ptype version: str
    :param plain: the rule (``KeepNewestUnits.plain``)
    :ptype plain: tuple
    :param held_table: the held-units table, read by the rule ``version`` recorded for its parts
    :ptype held_table: str
    :param table: the table, read by the rule ``version`` recorded for its parts
    :ptype table: str
    :param scope: the table's scope column and its scopes' prefix
    :ptype scope: tuple[str, str]
    :param notes: how many pending commits are handed
    :ptype notes: int
    :return: the drops as prefixes, the scopes, the counts
    :rtype: _Answer
    :raises ValueError: when the job is handed no rows or given no result slot
    :raises LookupError: when the version holds either table in no parts, or holds parts of it and records no rule for
        it (``shared_copy.recorded_rule``)
    """
    _require_arrow()
    if context.tables is None or _ROWS not in context.tables.tables or context.result is None:
        raise ValueError("a load's drops are named from its handed rows into a result slot")
    rule = KeepNewestUnits.of(plain)
    tables = context.tables.tables
    rows = tables[_ROWS]
    pending = [_pending_of(tables, at) for at in range(notes)]
    replaced = tables.get(_REPLACES)
    column, prefix = scope
    units = held_units_of(rule, rows)
    groups = distinct_keys(units, rule.group)
    # each table read by the rule its version's parts were cut by (the version's manifest once, each table's columns
    # file's footer, no part), never the copy's backend's rule of the moment, which a re-rule puts ahead of the parts
    # until the table's next change re-cuts them (``shared_copy.recorded_rule``, 2026-12-03); a table holding no part
    # and recording no rule (a consumer's first version) read as held whole by the columns asked: no unit held, no part
    # mapped (``shared_copy.recorded_rule``'s ``asked``)
    files = version_files(root, version)
    held_rule, table_rule = (
        recorded_rule(files, held_table, asked=rule.group),
        recorded_rule(files, table, asked=rule.unit),
    )
    held, held_rows, held_parts = _held_of(root, version, held_rule, groups, files)
    combined, noted, taken = _decided(rule, column, held, pending, groups, replaced)
    gone = units_let_go(rule, combined, units)
    unit_rows = unit_parts = 0
    if gone.num_rows:
        # a unit let go may lie in a group the load does not write, which may keep it: its groups found from its rows in
        # the copy (by its key prefix) and in the note, any not read yet read, and the decision made again over them
        found = keyed_version_prefix_rows(root, version, table_rule, gone, files=files)
        unit_rows, unit_parts = found.counts.taken, found.counts.parts_mapped
        theirs = [distinct_keys(held_units_of(rule, found.rows.combine_chunks()), rule.group)]
        for _, _, noted_units, _ in pending:
            if noted_units is None:
                continue
            of_gone = noted_units.take(pa.array(rows_named(noted_units, gone, rule.unit), pa.int64()))
            theirs.append(distinct_keys(of_gone, rule.group).cast(groups.schema))
        others = distinct_keys(pa.concat_tables([each.cast(groups.schema) for each in theirs]), rule.group)
        others = others.take(rows_not_named(others, groups, rule.group))
        if others.num_rows:
            more, more_rows, more_parts = _held_of(root, version, held_rule, others, files)
            held_rows, held_parts = held_rows + more_rows, held_parts + more_parts
            every = pa.concat_tables([groups, others])
            combined, noted, taken = _decided(
                rule, column, pa.concat_tables([held, more.cast(held.schema)]), pending, every, replaced
            )
            again = units_let_go(rule, combined, units)
            gone = gone.take(pa.array(rows_named(gone, again, rule.unit), pa.int64()))
    scopes = tuple(f"{prefix}{value}" for value in pc.unique(rows.column(column)).to_pylist())
    with context.result.writing() as step:
        step({_UNITS: units.combine_chunks(), _DROPS: gone.combine_chunks()})
    return _Answer(
        prefixes=tuple(gone.to_pylist()),
        scopes=scopes,
        counts=DropCounts(
            groups=groups.num_rows,
            held_rows_read=held_rows,
            held_parts_read=held_parts,
            unit_rows_read=unit_rows,
            unit_parts_read=unit_parts,
            noted_units=noted,
            removed_units=taken,
            units_named=gone.num_rows,
        ),
    )
